"""Safety rules that decide whether a rebuilt state is clean.

Input: the actions of a fresh read-only plan, and the baseline (actions the old
plan already wanted before the state was lost).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

from tfstate_rescue.address import resource_type
from tfstate_rescue.profiles import Category, Rules


class Level(IntEnum):
    OK = 0
    REVIEW = 3
    STOP = 1

    @property
    def rank(self) -> int:
        return {Level.OK: 0, Level.REVIEW: 1, Level.STOP: 2}[self]


@dataclass(frozen=True)
class Finding:
    level: Level
    action: str
    address: str
    reason: str


def evaluate(
    actions: list[tuple[str, str]], baseline: set[tuple[str, str]], rules: Rules
) -> list[Finding]:
    findings = []
    for action, addr in actions:
        rtype = resource_type(addr)
        in_baseline = (action, addr) in baseline
        cat = rules.category(rtype)
        if action == "delete":
            f = Finding(
                Level.STOP,
                action,
                addr,
                "would be DESTROYED: in state but not in the code (right commit and var-file?)",
            )
        elif "delete" in action:
            f = Finding(
                Level.STOP,
                action,
                addr,
                "would be REPLACED: often a setting import cannot read back - run `diff`, "
                "then `fix` if it is provider-only",
            )
        elif rules.is_critical(rtype):
            if action == "update" and in_baseline:
                f = Finding(
                    Level.REVIEW, action, addr, "critical; the old plan had this too - run `diff`"
                )
            else:
                f = Finding(
                    Level.STOP, action, addr, "critical resource - run `diff` before anything else"
                )
        elif action == "create":
            if cat is Category.STATE_ONLY:
                f = Finding(Level.OK, action, addr, "state-only")
            elif cat is Category.INJECT:
                f = Finding(
                    Level.REVIEW,
                    action,
                    addr,
                    "run `inject` (a create can trigger provisioners or replacements)",
                )
            elif in_baseline:
                f = Finding(
                    Level.REVIEW,
                    action,
                    addr,
                    "the old plan wanted to create this too - confirm it does not exist yet",
                )
            else:
                f = Finding(
                    Level.STOP,
                    action,
                    addr,
                    "not in state: import it (failed import, or its ID was not in the log)",
                )
        elif action == "update":
            if in_baseline:
                f = Finding(Level.OK, action, addr, "same as the old plan")
            else:
                f = Finding(Level.REVIEW, action, addr, "not in the old plan - run `diff`")
        else:
            f = Finding(Level.STOP, action, addr, "unexpected action")
        findings.append(f)
    return findings


def overall(findings: list[Finding]) -> Level:
    return max((f.level for f in findings), key=lambda lv: lv.rank, default=Level.OK)
