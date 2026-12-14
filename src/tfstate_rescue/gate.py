"""The push gate: the only route from this tool to `terraform state push`.

Backup first, masked diff on screen, the operator types `yes`, and the state must not
have moved in the meantime.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape
from rich.syntax import Syntax

from tfstate_rescue.context import EXPECTED_ERRORS, Settings, err, fail, out
from tfstate_rescue.state import (
    masked_diff,
)
from tfstate_rescue.terraform import (
    confirm_push,
)


def snapshot(s: Settings) -> None:
    """Keep a private copy of the state after a write. Never fails the command."""
    try:
        s.ws.snapshot(s.tf.state_pull())
    except EXPECTED_ERRORS as exc:
        err.print(f"[yellow]WARN[/] could not snapshot the state: {escape(str(exc)[:200])}")


def guarded_push(
    s: Settings, before: dict[str, Any], after: dict[str, Any], label: str
) -> Path | None:
    """The only path to `state push`: backup, masked diff, typed 'yes', unchanged state.

    Returns the backup path when the state was pushed, else None.
    """
    backup = s.ws.backup(before, label)
    out.print("whole-state diff (secret values masked):")
    out.print(Syntax(masked_diff(before, after) or "(no change)", "diff", theme="ansi_dark"))
    try:
        typed = typer.prompt("Push this state? Type yes", default="", show_default=False)
    except typer.Abort:
        typed = ""
    confirmation = confirm_push(typed, backup)
    if confirmation is None:
        out.print(f"Not pushed. Backup kept: {backup}")
        return None
    if s.tf.state_pull() != before:
        fail("the state changed while you were reviewing - nothing pushed. Run the command again.")
    with s.ws.tempdir() as d:
        path = d / "state.json"
        path.write_text(json.dumps(after, indent=2))
        path.chmod(0o600)
        s.tf.state_push(path, confirmation)
    out.print(f"[green]PUSHED[/]. Backup: {backup}")
    out.print(f"[dim]undo: tfstate-rescue restore {backup}[/]")
    return backup
