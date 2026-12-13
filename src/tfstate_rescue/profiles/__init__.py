"""Resource-type rules per provider family.

A profile is a small TOML file (see the built-in ones next to this module). The
merged rules decide, per resource type, how a rescue treats it:

    no_import  -> cannot be imported or rebuilt; verify STOPs on a create
    secret     -> import ID is a secret value (random_password) -> `secret` command
    inject     -> rebuilt in state from the plan (terraform_data, null_resource, random_pet,
                  azapi_update_resource)
    state_only -> lives only in state; a planned create is harmless
    manual     -> state ID != import ID (listed in [import_ids]) -> you provide the ID
    auto       -> imported with the ID from the log
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from fnmatch import fnmatchcase
from importlib import resources
from pathlib import Path

from tfstate_rescue.address import resource_type


class Category(StrEnum):
    NO_IMPORT = "no-import"
    SECRET = "secret"  # noqa: S105 - a category name, not a password
    INJECT = "inject"
    STATE_ONLY = "state-only"
    MANUAL = "manual"
    AUTO = "auto"


_LISTS = ("state_only", "inject", "secret", "no_import", "critical")


@dataclass
class Profile:
    name: str
    description: str = ""
    status: str = ""
    providers: list[str] = field(default_factory=list)
    type_prefixes: list[str] = field(default_factory=list)
    state_only: list[str] = field(default_factory=list)
    inject: list[str] = field(default_factory=list)
    secret: list[str] = field(default_factory=list)
    no_import: list[str] = field(default_factory=list)
    critical: list[str] = field(default_factory=list)
    import_ids: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_toml(cls, text: str, origin: str) -> Profile:
        data = tomllib.loads(text)
        if "name" not in data:
            raise ValueError(f"{origin}: profile needs a 'name'")
        known = set(cls.__dataclass_fields__)
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"{origin}: unknown keys {sorted(unknown)}")
        for key, value in data.items():
            if key == "import_ids":
                ok = isinstance(value, dict) and all(isinstance(v, str) for v in value.values())
            elif key in ("name", "description", "status"):
                ok = isinstance(value, str)
            else:
                ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
            if not ok:
                raise ValueError(f"{origin}: '{key}' has the wrong type")
        return cls(**data)


def builtin_names() -> list[str]:
    pkg = resources.files(__name__)
    return sorted(p.name.removesuffix(".toml") for p in pkg.iterdir() if p.name.endswith(".toml"))


def load_builtin(name: str) -> Profile:
    res = resources.files(__name__) / f"{name}.toml"
    if not res.is_file():
        raise ValueError(f"unknown profile {name!r} (built-in: {', '.join(builtin_names())})")
    return Profile.from_toml(res.read_text(encoding="utf-8"), f"profile {name}")


def load_file(path: Path) -> Profile:
    return Profile.from_toml(path.read_text(encoding="utf-8"), str(path))


def detect(addresses: Iterable[str], lock_text: str | None = None) -> list[str]:
    """Built-in profiles that match the providers in the lock file or the resource types."""
    types = {resource_type(a) for a in addresses} - {""}
    found = ["common"]
    for name in builtin_names():
        if name == "common":
            continue
        prof = load_builtin(name)
        by_lock = lock_text is not None and any(
            f'"registry.terraform.io/{p}"' in lock_text
            or f'"registry.opentofu.org/{p}"' in lock_text
            for p in prof.providers
        )
        by_type = any(t.startswith(pre) for t in types for pre in prof.type_prefixes)
        if by_lock or by_type:
            found.append(name)
    return found


class Rules:
    """Merged view of several profiles plus ad-hoc extras."""

    def __init__(self, profiles: list[Profile]) -> None:
        self.profiles = profiles
        self.lists: dict[str, list[str]] = {k: [] for k in _LISTS}
        self.import_ids: dict[str, str] = {}
        for p in profiles:
            for k in _LISTS:
                self.lists[k].extend(getattr(p, k))
            self.import_ids.update(p.import_ids)

    @property
    def names(self) -> list[str]:
        return [p.name for p in self.profiles]

    def add(self, kind: str, patterns: Iterable[str]) -> None:
        self.lists[kind].extend(patterns)

    def _match(self, kind: str, rtype: str) -> bool:
        return any(fnmatchcase(rtype, pat) for pat in self.lists[kind])

    def category(self, rtype: str) -> Category:
        if self._match("no_import", rtype):
            return Category.NO_IMPORT
        if self._match("secret", rtype):
            return Category.SECRET
        if self._match("inject", rtype):
            return Category.INJECT
        if self._match("state_only", rtype):
            return Category.STATE_ONLY
        if rtype in self.import_ids:
            return Category.MANUAL
        return Category.AUTO

    def is_critical(self, rtype: str) -> bool:
        return self._match("critical", rtype)

    def hint(self, rtype: str) -> str:
        return self.import_ids.get(rtype, "see the provider docs")


def build_rules(
    names: Iterable[str],
    files: Iterable[Path] = (),
    *,
    critical: Iterable[str] = (),
    state_only: Iterable[str] = (),
    skip: Iterable[str] = (),
) -> Rules:
    ordered = ["common", *[n for n in names if n != "common"]]
    seen: set[str] = set()
    profiles = []
    for n in ordered:
        if n not in seen:
            seen.add(n)
            profiles.append(load_builtin(n))
    profiles.extend(load_file(f) for f in files)
    rules = Rules(profiles)
    rules.add("critical", critical)
    rules.add("state_only", state_only)
    rules.add("no_import", skip)
    return rules
