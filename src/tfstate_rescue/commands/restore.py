"""restore: undo, through the same gate."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.table import Table

from tfstate_rescue.context import (
    EXPECTED_ERRORS,
    app,
    fail,
    guarded,
    hint,
    out,
    record,
    settings,
)
from tfstate_rescue.gate import guarded_push


def _state_summary(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@app.command()
@guarded
def restore(
    ctx: typer.Context,
    file: Annotated[
        Path | None,
        typer.Argument(exists=True, dir_okay=False, help="Backup or snapshot. Omit to list."),
    ] = None,
) -> None:
    """Undo: list the private backups and snapshots, or push one back.

    Goes through the same gate as fix and inject: backup of the current state, masked
    diff, typed 'yes'. Only files of the same state (same lineage) are accepted.
    """
    s = settings(ctx)
    if file is None:
        try:
            lineage = s.tf.state_pull().get("lineage") if s.data_dir.is_dir() else None
        except EXPECTED_ERRORS:
            lineage = None
        saved = s.ws.saved_states() if s.ws.root.is_dir() else []
        if not saved:
            out.print(f"no backups or snapshots in {s.ws.root} yet.")
            return
        t = Table(title=f"{len(saved)} saved state(s), newest first", title_justify="left")
        t.add_column("file", overflow="fold")
        t.add_column("serial", justify="right")
        t.add_column("resources", justify="right")
        t.add_column("this state?")
        for f in saved[:30]:
            data = _state_summary(f)
            if not data or not data.get("lineage"):
                t.add_row(str(f), "-", "-", "empty state")
                continue
            same = "yes" if data["lineage"] == lineage else "no"
            t.add_row(str(f), str(data.get("serial")), str(len(data.get("resources", []))), same)
        out.print(t)
        if len(saved) > 30:
            out.print(f"[dim]... {len(saved) - 30} older file(s) not shown[/]")
        hint("tfstate-rescue restore <file>")
        return

    s.require_init()
    saved_state = _state_summary(file)
    if not saved_state or not saved_state.get("lineage"):
        fail(
            f"{file} holds no state (it was taken before the first import). To go back to "
            "an empty state, remove the state in your backend by hand."
        )
    current = s.tf.state_pull()
    if current.get("lineage") and current["lineage"] != saved_state["lineage"]:
        fail(
            f"{file} belongs to a different state (lineage {saved_state['lineage']}, "
            f"current {current['lineage']}) - not restoring it here"
        )
    after = copy.deepcopy(saved_state)
    # Terraform refuses to push an older serial: restoring is a new write, so it moves forward.
    after["serial"] = max(int(saved_state.get("serial", 0)), int(current.get("serial", 0)) + 1)
    if {**current, "serial": 0} == {**after, "serial": 0}:
        out.print("the state already matches this file - nothing to do.")
        return
    backup = guarded_push(s, current, after, "restore")
    if backup:
        record(s, "restore", file=str(file), backup=str(backup))
        hint("tfstate-rescue verify <prefix>.baseline")
