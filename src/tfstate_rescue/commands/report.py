"""report: the record of a rescue."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import typer

from tfstate_rescue.context import (
    EXPECTED_ERRORS,
    app,
    fail,
    guarded,
    settings,
)


def _md_table(header: list[str], rows: list[list[str]]) -> list[str]:
    if not rows:
        return ["_none_", ""]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(c.replace("|", "\\|") for c in row) + " |" for row in rows]
    return [*lines, ""]


@app.command()
@guarded
def report(ctx: typer.Context) -> None:
    """Markdown record of the rescue in this directory, for your change ticket.

    Who ran what and when, every address written to state, and the last verify result.
    Read from the private journal; secret values are never recorded.
    """
    s = settings(ctx)
    stack = str(s.chdir.resolve())
    events = [e for e in s.ws.read_journal() if e.get("stack") == stack]
    if not events:
        fail(f"nothing recorded for {stack} in {s.ws.journal_path}")

    def of(action: str) -> list[dict[str, Any]]:
        return [e for e in events if e.get("action") == action]

    who = sorted({f"{e.get('user')}@{e.get('host')}" for e in events})
    lines = [
        "# Terraform state rescue report",
        "",
        f"- Stack: `{stack}`",
        f"- Period (UTC): {events[0]['ts']} to {events[-1]['ts']}",
        f"- Operators: {', '.join(who)}",
        f"- tfstate-rescue: {', '.join(sorted({str(e.get('version')) for e in events}))}",
    ]
    try:
        lines.append(f"- {s.tf.binary}: {s.tf.version()}")
        state = s.tf.state_pull() if s.data_dir.is_dir() else {}
    except EXPECTED_ERRORS:
        state = {}
    if state.get("lineage"):
        digest = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
        instances = sum(len(r.get("instances", [])) for r in state.get("resources", []))
        lines += [
            f"- State now: serial {state.get('serial')}, lineage `{state['lineage']}`, "
            f"{instances} resource instance(s)",
            f"- State sha256 (canonical JSON): `{digest}`",
        ]
    verifies = of("verify")
    if verifies:
        v = verifies[-1]
        lines.append(
            f"- Last verify: **{v.get('result')}** at {v['ts']} ({v.get('planned')} planned "
            f"change(s): {v.get('stop')} stop, {v.get('review')} review)"
        )
    else:
        lines.append("- Last verify: **not run**")
    rehearsed = sum(1 for e in events if e.get("rehearsal"))
    if rehearsed:
        promoted = [e["ts"] for e in of("promote")]
        lines.append(
            f"- Rehearsal: {rehearsed} of the recorded actions ran on a copy of the state; "
            + (f"promoted at {promoted[-1]}" if promoted else "**not promoted**")
        )
    lines += ["", "## Summary", ""]
    counts = [
        ["Imported", str(len(of("import")))],
        ["Failed import attempts", str(len(of("import-failed")))],
        ["Secret imports", str(len(of("secret-import")))],
        ["Fixes (planned values copied into state)", str(len(of("fix")))],
        ["Injected resources", str(sum(len(e.get("addresses", [])) for e in of("inject")))],
        ["Restores", str(len(of("restore")))],
        ["Rehearsals promoted to the real backend", str(len(of("promote")))],
        ["Verify runs", str(len(verifies))],
    ]
    lines += _md_table(["Action", "Count"], counts)
    lines += ["## Imported", ""]
    lines += _md_table(
        ["Time (UTC)", "Address", "Import ID", "By"],
        [
            [e["ts"], f"`{e.get('address')}`", f"`{e.get('id')}`", str(e.get("user"))]
            for e in of("import")
        ],
    )
    lines += ["## Secret imports (values are never recorded)", ""]
    lines += _md_table(
        ["Time (UTC)", "Address", "Source type", "By"],
        [
            [e["ts"], f"`{e.get('address')}`", str(e.get("source")), str(e.get("user"))]
            for e in of("secret-import")
        ],
    )
    lines += ["## Attributes copied from the plan into state (fix)", ""]
    lines += _md_table(
        ["Time (UTC)", "Address", "Attributes", "Backup", "By"],
        [
            [
                e["ts"],
                f"`{e.get('address')}`",
                ", ".join(e.get("keys", [])),
                f"`{e.get('backup')}`",
                str(e.get("user")),
            ]
            for e in of("fix")
        ],
    )
    lines += ["## Injected (rebuilt from the plan)", ""]
    lines += _md_table(
        ["Time (UTC)", "Addresses", "Backup", "By"],
        [
            [
                e["ts"],
                "<br>".join(f"`{a}`" for a in e.get("addresses", [])),
                f"`{e.get('backup')}`",
                str(e.get("user")),
            ]
            for e in of("inject")
        ],
    )
    if of("restore"):
        lines += ["## Restores", ""]
        lines += _md_table(
            ["Time (UTC)", "Restored file", "By"],
            [[e["ts"], f"`{e.get('file')}`", str(e.get("user"))] for e in of("restore")],
        )
    typer.echo("\n".join(lines))
