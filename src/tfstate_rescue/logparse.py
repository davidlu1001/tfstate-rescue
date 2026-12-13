"""Turn a past `terraform plan` / `apply` log into an address -> ID inventory and a baseline.

The log is the source of truth after the state is gone:

* every managed resource prints ``<address>: Refreshing state... [id=<id>]``
* an apply also prints ``Creation complete after 3s [id=<id>]`` for what it created
  and ``Destruction complete`` for what it removed
* the plan section lists the changes that were pending before the incident; the
  ones the same log then applied are no longer pending and are dropped

Works with raw CLI output and CI logs (Azure DevOps, GitHub Actions, GitLab): ANSI
colours, CRLF, a UTF-8 BOM and ISO timestamp prefixes are stripped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from tfstate_rescue.address import parse

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T[0-9:.]+Z ?")
_EVENT = re.compile(
    r"^(?P<addr>\S.*?)(?P<deposed> \(deposed object \w+\))?: "
    r"(?P<what>Refreshing state\.\.\.|Creation complete after \S+"
    r"|Modifications complete after \S+|Import complete|Destruction complete after \S+)"
    r"(?: \[id=(?P<id>.*)\])?$"
)
_PLAN_LINE = re.compile(
    r"^# (?P<addr>.+?)(?: \(deposed object \w+\))?(?: is tainted, so)? "
    r"(?P<phrase>will be created|will be updated in-place|must be replaced"
    r"|will be replaced|will be destroyed|will be read during apply"
    r"|will no longer be managed by (?:Terraform|OpenTofu))(?:[, ].*)?$"
)
_ACTION_OF_PHRASE = {
    "will be created": "create",
    "will be updated in-place": "update",
    "must be replaced": "replace",
    "will be replaced": "replace",
    "will be destroyed": "delete",
    "will be read during apply": "read",
    "will no longer be managed by": "forget",
}
# apply event -> the pending plan actions it completes
_DONE = {
    "Creation": ("create", "replace"),
    "Modifications": ("update",),
    "Destruction": ("delete",),
}


@dataclass
class ParsedLog:
    resources: dict[str, str] = field(default_factory=dict)  # address -> id
    conflicts: dict[str, set[str]] = field(default_factory=dict)  # address -> ids seen
    baseline: set[tuple[str, str]] = field(default_factory=set)  # (action, address) still pending
    data_sources: int = 0
    applied: int = 0  # resource changes the log itself applied


def clean_lines(text: str) -> list[str]:
    lines = []
    for raw in text.lstrip("﻿").replace("\r", "").split("\n"):
        lines.append(_TIMESTAMP.sub("", _ANSI.sub("", raw)).rstrip())
    return lines


def _action(phrase: str) -> str:
    return next(a for p, a in _ACTION_OF_PHRASE.items() if phrase.startswith(p))


def parse_log(text: str) -> ParsedLog:
    out = ParsedLog()
    refreshed: dict[str, set[str]] = {}
    for line in clean_lines(text):
        body = line.strip()
        plan_line = _PLAN_LINE.match(body)
        if plan_line:
            out.baseline.add((_action(plan_line["phrase"]), plan_line["addr"]))
            continue
        event = _EVENT.match(body)
        if not event:
            continue
        addr, what, rid = event["addr"], event["what"].split(" ")[0], event["id"]
        try:
            parsed = parse(addr)
        except ValueError:
            continue
        if parsed.is_data:
            out.data_sources += 1
            continue
        if event["deposed"]:
            continue  # the old object of a create-before-destroy replacement
        if what == "Refreshing":
            if rid is not None:
                refreshed.setdefault(addr, set()).add(rid)
                out.resources[addr] = rid
            continue
        out.applied += 1
        for action in _DONE.get(what, ()):
            out.baseline.discard((action, addr))
        if what == "Destruction":
            out.resources.pop(addr, None)
        elif rid is not None:
            out.resources[addr] = rid
    out.conflicts = {a: ids for a, ids in refreshed.items() if len(ids) > 1}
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
