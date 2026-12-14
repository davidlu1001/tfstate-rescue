"""rehearse and promote: do the rescue on a copy, publish it with one reviewed push."""

from __future__ import annotations

import dataclasses
from typing import Annotated

import typer
from rich.markup import escape

from tfstate_rescue.context import (
    EXPECTED_ERRORS,
    app,
    err,
    fail,
    guarded,
    hint,
    out,
    record,
    settings,
)
from tfstate_rescue.gate import guarded_push
from tfstate_rescue.rehearsal import OVERRIDE_FILE, Rehearsal, state_for_promotion


@app.command()
@guarded
def rehearse(
    ctx: typer.Context,
    abort: Annotated[
        bool, typer.Option("--abort", help="Drop the copy. The real state was never written.")
    ] = False,
) -> None:
    """Work on a copy of the state: nothing reaches the real backend until `promote`.

    After this, every command (preview, import, secret, fix, inject, verify, restore)
    works on a scratch local state seeded from the real one. Recommended when the real
    state is damaged rather than empty, or when you want one reviewed write instead of
    many. Run it again to see the status.
    """
    s = settings(ctx, enter_rehearsal=False)
    rehearsal = Rehearsal.locate(s.ws.root, s.chdir)
    if abort:
        if not rehearsal.active and not rehearsal.override_path.exists():
            out.print("no rehearsal is active here.")
            return
        rehearsal.discard()
        record(s, "rehearsal-abort")
        out.print("rehearsal dropped. The real state was not written at any point.")
        return

    rehearsal.check_consistent()
    if rehearsal.active:
        rehearsal.check_binding()
        started = rehearsal.marker().get("started")
        out.print(f"a rehearsal is active here since {started} (copy: {rehearsal.root}).")
        hint(
            "tfstate-rescue promote            (publish the copy with one reviewed push)",
            "tfstate-rescue rehearse --abort   (drop it)",
        )
        return

    s.require_init()
    real_state = s.tf.state_pull()
    s.ws.ensure()
    rehearsal.prepare(s.data_dir, real_state)
    try:
        dataclasses.replace(s.tf, data_dir=rehearsal.data_dir).init_scratch()
        rehearsal.check_binding()
    except EXPECTED_ERRORS:
        rehearsal.discard()
        raise
    record(s, "rehearsal-start", seeded=bool(real_state))
    seeded = (
        f"seeded with the current state (serial {real_state.get('serial')})"
        if real_state
        else "starting empty, like the real state"
    )
    out.print(f"[bold cyan]REHEARSAL[/] started, {seeded}.")
    out.print(
        f"From now on every command works on the copy in {escape(str(rehearsal.root))}.\n"
        f"{OVERRIDE_FILE} was added to the stack directory: do not commit it. While it is "
        f"there, plain `{escape(s.tf.binary)}` commands in that directory refuse to run."
    )
    hint(
        "carry on with the rescue: preview, import, secret, verify, fix, inject",
        "tfstate-rescue promote            (when verify is clean)",
        "tfstate-rescue rehearse --abort   (to drop the copy)",
    )


@app.command()
@guarded
def promote(ctx: typer.Context) -> None:
    """Publish the rehearsed state to the real backend: one diff, one typed 'yes'.

    Refused if the real state changed since the rehearsal started. If you answer
    anything but 'yes', the rehearsal simply continues.
    """
    s = settings(ctx)
    rehearsal = s.rehearsal
    if rehearsal is None:
        fail("no rehearsal is active here (start one with `tfstate-rescue rehearse`)")
    marker = rehearsal.marker()
    scratch_state = s.tf.state_pull()
    real = dataclasses.replace(s, tf=dataclasses.replace(s.tf, data_dir=None), rehearsal=None)

    stack = str(s.chdir.resolve())
    verifies = [
        e
        for e in s.ws.read_journal()
        if e.get("stack") == stack
        and e.get("action") == "verify"
        and e.get("rehearsal")
        and str(e.get("ts", "")) >= str(marker.get("started", ""))
    ]
    if not verifies:
        err.print("[yellow]WARN[/] verify has not been run on this copy.")
    elif verifies[-1].get("result") == "STOP":
        err.print("[bold red]WARN[/] the last verify on this copy said STOP.")
    else:
        out.print(f"last verify on this copy: {verifies[-1].get('result')} at {verifies[-1]['ts']}")

    finished = False
    backup = None
    rehearsal.park_override()  # Terraform now sees the real backend again
    try:
        real_state = real.tf.state_pull()
        promoted = state_for_promotion(scratch_state, real_state, marker)
        if {**real_state, "serial": 0} == {**promoted, "serial": 0}:
            out.print("the copy is identical to the real state - nothing to push.")
            finished = True
        else:
            out.print("[bold]This writes the REAL state.[/]")
            backup = guarded_push(real, real_state, promoted, "promote")
            finished = backup is not None
    finally:
        if not finished:
            rehearsal.unpark_override()
    if not finished:
        out.print("the rehearsal continues; nothing was written to the real backend.")
        return
    rehearsal.discard()
    record(real, "promote", backup=str(backup) if backup else None)
    out.print("rehearsal ended: the commands work on the real backend again.")
    hint("tfstate-rescue verify <prefix>.baseline    (now against the real backend)")
