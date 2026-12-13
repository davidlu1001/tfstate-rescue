"""Parse and format Terraform resource instance addresses.

Handles module paths, for_each keys that contain dots or brackets
(``module.a["x.y"].aws_foo.bar["k[1]"]``) and count indexes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

IndexKey = str | int | None


@dataclass(frozen=True)
class Address:
    module: str  # "" at the root, else 'module.a["x"].module.b'
    mode: str  # "managed" or "data"
    type: str
    name: str
    index: IndexKey
    raw: str

    @property
    def is_data(self) -> bool:
        return self.mode == "data"


def _split(addr: str) -> list[str]:
    """Split on dots that are outside brackets and quoted strings."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote = escaped = False
    for ch in addr:
        if in_quote:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = False
            continue
        if ch == '"':
            in_quote = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        elif ch == "." and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def _name_and_key(part: str) -> tuple[str, IndexKey]:
    if part.endswith("]") and "[" in part:
        i = part.index("[")
        raw = part[i + 1 : -1]
        key: IndexKey = json.loads(raw) if raw.startswith('"') else int(raw)
        return part[:i], key
    return part, None


def parse(addr: str) -> Address:
    """Parse a resource instance address. Raises ValueError if it is not one."""
    text = addr.strip()
    parts = _split(text)
    modules: list[str] = []
    i = 0
    while i + 1 < len(parts) and parts[i] == "module":
        modules.append(f"module.{parts[i + 1]}")
        i += 2
    mode = "managed"
    if i < len(parts) and parts[i] == "data":
        mode = "data"
        i += 1
    if len(parts) - i != 2 or not parts[i]:
        raise ValueError(f"not a resource address: {addr!r}")
    name, key = _name_and_key(parts[i + 1])
    return Address(".".join(modules), mode, parts[i], name, key, text)


def resource_type(addr: str) -> str:
    """Resource type of an address, or "" if it cannot be parsed."""
    try:
        return parse(addr).type
    except ValueError:
        return ""


def format_key(key: IndexKey) -> str:
    if key is None:
        return ""
    if isinstance(key, str):
        return f"[{json.dumps(key)}]"
    return f"[{key}]"


def instance_address(module: str, mode: str, rtype: str, name: str, key: IndexKey = None) -> str:
    prefix = f"{module}." if module else ""
    data = "data." if mode == "data" else ""
    return f"{prefix}{data}{rtype}.{name}{format_key(key)}"
