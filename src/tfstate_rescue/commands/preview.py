"""preview: a true dry run of the imports."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table

from tfstate_rescue.address import resource_type
from tfstate_rescue.context import (
    EXIT_REVIEW,
    VarFileOpt,
    VarOpt,
    app,
    fail,
    guarded,
    hint,
    out,
    record,
    settings,
)
from tfstate_rescue.logparse import read_baseline, read_tsv
from tfstate_rescue.preview import PREVIEW_FILE, import_outcomes, render_import_blocks
from tfstate_rescue.profiles import Category
from tfstate_rescue.state import (
    planned_actions,
)
from tfstate_rescue.terraform import (
    TerraformError,
)


@app.command()
@guarded
def preview(
    ctx: typer.Context,
    tsv: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="address<TAB>id file.")],
    var_file: VarFileOpt = None,
    var: VarOpt = None,
) -> None:
    """True dry run: check every ID and show the plan after import. Writes no state.

    Puts temporary `import` blocks next to your code, runs a plan and removes them again.
    Needs Terraform 1.5+ or OpenTofu 1.6+. Exit 0 all clean, 3 some need attention after
    the import, 1 the plan failed (for example an ID that does not exist).
    """
    s = settings(ctx, var_file, var)
    s.require_init()
    rows = read_tsv(tsv.read_text(encoding="utf-8"))
    rules = s.rules([a for a, _ in rows])
    existing = set(s.tf.state_list())
    todo = [
        (a, rid)
        for a, rid in rows
        if rules.category(resource_type(a)) in (Category.AUTO, Category.MANUAL)
        and rid not in {"", "TODO", "none"}
        and a not in existing
    ]
    if not todo:
        out.print("nothing to preview: every importable line is already in state or has no ID.")
        return
    target = s.chdir / PREVIEW_FILE
    if target.exists():
        fail(f"{target} is left over from an interrupted preview - delete it and run again")
    out.print(f"planning {len(todo)} import(s) with temporary import blocks (no state write) ...")
    try:
        target.write_text(render_import_blocks(todo))
        with s.ws.tempdir() as d:
            plan_file = d / "preview.tfplan"
            try:
                s.tf.plan(plan_file)
            except TerraformError as exc:
                if "Unsupported block type" in str(exc):
                    fail(
                        "preview needs import blocks (Terraform 1.5+ / OpenTofu 1.6+). "
                        "On older versions use `import --dry-run`."
                    )
                raise
            plan = s.tf.show_json(plan_file)
    finally:
        target.unlink(missing_ok=True)

    outcomes = import_outcomes(plan, {a for a, _ in todo})
    prefix = tsv.name.removesuffix(".tsv").removesuffix(".manual").removesuffix(".failed")
    base_file = tsv.with_name(f"{prefix}.baseline")
    base = read_baseline(base_file.read_text(encoding="utf-8")) if base_file.is_file() else set()
    t = Table(title="after import, the plan would be", title_justify="left")
    t.add_column("address", overflow="fold")
    t.add_column("result")
    attention = []
    for addr, _ in todo:
        action = outcomes.get(addr, "missing from the plan")
        if action == "no-op":
            t.add_row(escape(addr), "[green]clean[/]")
        elif (action, addr) in base:
            t.add_row(escape(addr), f"[green]clean[/] ({action}: the old plan wanted this too)")
        else:
            attention.append(addr)
            what = "replace" if "delete" in action else action
            t.add_row(escape(addr), f"[yellow]{what}[/] - `diff` and maybe `fix` after the import")
    out.print(t)
    changed_here = sum(1 for a, _ in todo if outcomes.get(a, "no-op") != "no-op")
    others = len(planned_actions(plan)) - changed_here
    out.print(f"{len(todo) - len(attention)} of {len(todo)} import cleanly. Nothing was written.")
    if others > 0:
        out.print(
            f"[dim]{others} more planned change(s) belong to resources preview cannot import "
            "(secrets, non-importable types, or not in this file); verify covers them later.[/]"
        )
    record(s, "preview", previewed=len(todo), clean=len(todo) - len(attention))
    hint(f"tfstate-rescue import {tsv}")
    if attention:
        raise typer.Exit(EXIT_REVIEW)
