"""The safety core: the only place that executes Terraform (or OpenTofu).

Every call goes through an allowlist. Nothing here can create, change or delete
a cloud resource:

    allowed : import, plan, show, version, providers schema, state list, state pull
    gated   : state push - needs a Confirmation, minted only after a backup exists
              and the operator typed "yes"
              init - only for the scratch data directory of a rehearsal, never for the
              stack's own data directory
    blocked : everything else (apply, destroy, state rm/mv, taint, force-unlock, ...)

Commands are run as argument lists, never through a shell.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ALLOWED: frozenset[tuple[str, ...]] = frozenset(
    {
        ("import",),
        ("plan",),
        ("show",),
        ("version",),
        ("providers", "schema"),
        ("state", "list"),
        ("state", "pull"),
    }
)


class BlockedCommandError(RuntimeError):
    """Raised for any Terraform command outside the allowlist."""


class TerraformNotFoundError(RuntimeError):
    """The terraform / tofu binary is not on PATH."""


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


class TerraformError(RuntimeError):
    def __init__(self, args: Sequence[str], result: subprocess.CompletedProcess[str]) -> None:
        output = strip_ansi(result.stderr or result.stdout or "")
        tail = "\n".join(output.strip().splitlines()[-15:])
        super().__init__(
            f"terraform {' '.join(args[:2])} failed (exit {result.returncode}):\n{tail}"
        )
        self.result = result


_MINT = object()


class Confirmation:
    """Proof that an operator approved one state push. Only `confirm_push` can create it."""

    __slots__ = ("backup",)

    def __init__(self, backup: Path, _key: object = None) -> None:
        if _key is not _MINT:
            raise BlockedCommandError("state push needs an operator confirmation")
        self.backup = backup


def confirm_push(typed: str, backup: Path) -> Confirmation | None:
    """Return a Confirmation only if the operator typed exactly 'yes' and a backup exists."""
    if typed.strip() != "yes" or not backup.is_file() or backup.stat().st_size == 0:
        return None
    return Confirmation(backup, _MINT)


def json_object(text: str, what: str) -> dict[str, Any]:
    """Parse terraform's JSON output; anything but an object is an error, not a guess."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"unexpected {what} from terraform: not a JSON object")
    return data


def check_allowed(args: Sequence[str]) -> None:
    if not args:
        raise BlockedCommandError("empty terraform command")
    head = tuple(args[:2]) if args[0] in {"providers", "state"} else (args[0],)
    if head not in ALLOWED:
        raise BlockedCommandError(
            f"blocked: terraform {' '.join(head)} (tfstate-rescue never runs this)"
        )


@dataclass
class Terraform:
    binary: str = "terraform"
    var_args: list[str] = field(default_factory=list)  # -var / -var-file, for import and plan
    cwd: Path | None = None
    # Set during a rehearsal: Terraform then keeps its backend binding (and so its state)
    # in this scratch directory instead of the stack's own .terraform.
    data_dir: Path | None = None

    def _exec(
        self, args: Sequence[str], *, check: bool = True, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "TF_INPUT": "0", "TF_IN_AUTOMATION": "1"}
        if self.data_dir is not None:
            env["TF_DATA_DIR"] = str(self.data_dir)
        try:
            result = subprocess.run(
                [self.binary, *args],
                cwd=self.cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise TerraformNotFoundError(
                f"'{self.binary}' not found in PATH (use --tf-bin to point at terraform or tofu)"
            ) from exc
        if check and result.returncode != 0:
            raise TerraformError(args, result)
        return result

    def run(self, args: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        check_allowed(args)
        return self._exec(args, check=check)

    # --- read-only towards the cloud -------------------------------------------------
    def version(self) -> str:
        return self.run(["version"]).stdout.splitlines()[0]

    def import_resource(self, address: str, resource_id: str) -> subprocess.CompletedProcess[str]:
        # "--" ends option parsing. Without it OpenTofu reads an ID that starts with "-"
        # (possible for a generated password) as a flag, and echoes it in the error.
        flags = [*self.var_args, "-input=false", "-lock=true", "-no-color"]
        return self.run(["import", *flags, "--", address, resource_id], check=False)

    def plan(self, out: Path, targets: Sequence[str] = (), *, lock: bool = True) -> str:
        args = ["plan", *self.var_args, "-input=false", "-no-color"]
        args += [f"-lock={str(lock).lower()}", f"-out={out}"]
        args += [f"-target={t}" for t in targets]
        return self.run(args).stdout

    def show_json(self, plan_file: Path) -> dict[str, Any]:
        return json_object(self.run(["show", "-json", str(plan_file)]).stdout, "plan")

    def providers_schema(self) -> dict[str, Any]:
        result = self.run(["providers", "schema", "-json"], check=False)
        if result.returncode != 0 or not result.stdout.strip():
            return {}
        return json_object(result.stdout, "provider schema")

    def state_list(self) -> list[str]:
        result = self.run(["state", "list"], check=False)
        return (
            [s for s in result.stdout.splitlines() if s.strip()] if result.returncode == 0 else []
        )

    def state_pull(self) -> dict[str, Any]:
        """The current state, or {} when there is none.

        With no state, Terraform prints either nothing or an empty document with a blank
        lineage, depending on the backend. Both mean "no state" and both become {}: a
        blank-lineage document written back would stay blank for good.
        """
        out = self.run(["state", "pull"]).stdout
        if not out.strip():
            return {}
        state = json_object(out, "state")
        if not state.get("lineage") and not state.get("resources"):
            return {}
        return state

    # --- gated: init, for a rehearsal's scratch data directory only ----------------------
    def init_scratch(self) -> str:
        """Bind the scratch data directory to the scratch local backend."""
        if self.data_dir is None:
            raise BlockedCommandError(
                "blocked: terraform init (only a rehearsal's scratch directory is initialised)"
            )
        return self._exec(["init", "-input=false", "-no-color"]).stdout

    # --- the single gated write ------------------------------------------------------
    def state_push(self, path: Path, confirmation: Confirmation) -> None:
        if not isinstance(confirmation, Confirmation):
            raise BlockedCommandError("state push needs an operator confirmation")
        self._exec(["state", "push", str(path)])
