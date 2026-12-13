"""Turn a past `terraform plan` / `apply` log into an address -> ID inventory and a baseline.

The log is the source of truth after the state is gone: every managed resource
prints ``<address>: Refreshing state... [id=<id>]`` and the plan section lists the
changes that were already pending before the incident.
Works with raw CLI output and CI logs (Azure DevOps, GitHub Actions, GitLab): ANSI
colours, CRLF and ISO timestamp prefixes are stripped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from tfstate_rescue.address import parse

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T[0-9:.]+Z ?")
_REFRESH = ": Refreshing state... [id="
_PLAN_LINE = re.compile(
    r"^# (?P<addr>.+?)(?: \(deposed object \w+\))?(?: is tainted, so)? "
    r"(?P<phrase>will be created|will be updated in-place|must be replaced|will be destroyed"
    r"|will be read during apply|will no longer be managed by Terraform)$"
)
ACTION_OF_PHRASE = {
    "will be created": "create",
    "will be updated in-place": "update",
    "must be replaced": "replace",
    "will be destroyed": "delete",
    "will be read during apply": "read",
    "will no longer be managed by Terraform": "forget",
}


@dataclass
class ParsedLog:
    resources: dict[str, str] = field(default_factory=dict)  # address -> id
    conflicts: dict[str, set[str]] = field(default_factory=dict)  # address -> ids seen
    baseline: set[tuple[str, str]] = field(default_factory=set)  # (action, address)
    data_sources: int = 0


def clean_lines(text: str) -> list[str]:
    lines = []
    for raw in text.replace("\r", "").split("\n"):
        line = _TIMESTAMP.sub("", _ANSI.sub("", raw)).rstrip()
        lines.append(line)
    return lines


def parse_log(text: str) -> ParsedLog:
    out = ParsedLog()
    seen: dict[str, set[str]] = {}
    for line in clean_lines(text):
        body = line.strip()
        i = body.find(_REFRESH)
        if i > 0 and body.endswith("]"):
            addr = body[:i].strip()
            rid = body[i + len(_REFRESH) : -1]
            try:
                parsed = parse(addr)
            except ValueError:
                continue
            if parsed.is_data:
                out.data_sources += 1
                continue
            seen.setdefault(addr, set()).add(rid)
            out.resources[addr] = rid
            continue
        m = _PLAN_LINE.match(body)
        if m:
            out.baseline.add((ACTION_OF_PHRASE[m["phrase"]], m["addr"]))
    out.conflicts = {a: ids for a, ids in seen.items() if len(ids) > 1}
    return out


def write_baseline(baseline: set[tuple[str, str]]) -> str:
    return "".join(f"{a}\t{addr}\n" for a, addr in sorted(baseline))


def read_baseline(text: str) -> set[tuple[str, str]]:
    result = set()
    for line in text.splitlines():
        if line.strip() and not line.startswith("#"):
            action, _, addr = line.partition("\t")
            result.add((action, addr))
    return result


def read_tsv(text: str) -> list[tuple[str, str]]:
    """address<TAB>id[<TAB>comment] lines; blank lines and '#' lines are ignored."""
    rows = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        cols = line.split("\t")
        rows.append((cols[0].strip(), cols[1].strip() if len(cols) > 1 else ""))
    return rows
