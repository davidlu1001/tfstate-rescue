"""gen: turn an old plan/apply log into the files a rescue works from."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table

from tfstate_rescue.address import resource_type
from tfstate_rescue.context import (
    app,
    err,
    fail,
    guarded,
    hint,
    out,
    settings,
    write_private,
)
from tfstate_rescue.logparse import parse_log, write_baseline
from tfstate_rescue.profiles import Category

NEXT_STEP = {
    Category.AUTO: "import <prefix>.tsv",
    Category.MANUAL: "fill the IDs in <prefix>.manual.tsv, then import it",
    Category.SECRET: "secret <address> <source>",
    Category.INJECT: "inject <prefix>.tsv (after import)",
    Category.STATE_ONLY: "nothing - lives only in state",
    Category.NO_IMPORT: "cannot be imported - decide by hand",
}


@app.command()
@guarded
def gen(
    ctx: typer.Context,
    log: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, help="Old plan or apply log.")
    ],
    prefix: Annotated[str, typer.Argument(help="Output prefix, e.g. 'prod'.")],
) -> None:
    """Parse a past plan/apply log into an address -> ID map and a baseline."""
    s = settings(ctx)
    parsed = parse_log(log.read_text(encoding="utf-8", errors="replace"))
    if not parsed.resources:
        fail("no '<address>: Refreshing state... [id=...]' lines found in the log")
    rules = s.rules(list(parsed.resources))

    rows: dict[Category, list[tuple[str, str]]] = {c: [] for c in Category}
    for addr, rid in sorted(parsed.resources.items()):
        cat = rules.category(resource_type(addr))
        if cat is Category.AUTO and rid in {"", "none"}:
            cat = Category.MANUAL
        rows[cat].append((addr, rid))

    main_rows = [r for c, rs in rows.items() if c is not Category.MANUAL for r in rs]
    write_private(Path(f"{prefix}.tsv"), "".join(f"{a}\t{i}\n" for a, i in sorted(main_rows)))
    write_private(Path(f"{prefix}.baseline"), write_baseline(parsed.baseline))
    manual_path = Path(f"{prefix}.manual.tsv")
    if rows[Category.MANUAL]:
        write_private(
            manual_path,
            "# Replace TODO with the import ID, then: tfstate-rescue import "
            f"{manual_path.name}\n"
            + "".join(
                f"{a}\tTODO\t# state id: {i} | import id: {rules.hint(resource_type(a))}\n"
                for a, i in rows[Category.MANUAL]
            ),
        )
    else:
        manual_path.unlink(missing_ok=True)

    t = Table(title=f"{len(parsed.resources)} resources in the log", title_justify="left")
    t.add_column("category")
    t.add_column("count", justify="right")
    t.add_column("next step")
    for c in Category:
        if rows[c]:
            t.add_row(c.value, str(len(rows[c])), NEXT_STEP[c].replace("<prefix>", prefix))
    out.print(t)
    for c in Category:
        if c not in (Category.AUTO, Category.MANUAL):
            for a, _ in rows[c]:
                out.print(f"  [cyan]{c.value:<10}[/] {escape(a)}")
    if parsed.data_sources:
        out.print(f"[dim]{parsed.data_sources} data sources ignored (nothing to import)[/]")
    if parsed.applied:
        out.print(f"[dim]apply log: {parsed.applied} applied change(s) taken into account[/]")
    for a, ids in parsed.conflicts.items():
        err.print(
            f"[yellow]WARN[/] {escape(a)} has {len(ids)} different IDs "
            "- more than one run in the log?"
        )
    risky = sorted(a for act, a in parsed.baseline if act in {"replace", "delete"})
    if risky:
        err.print(
            f"[yellow]WARN[/] the old plan already wanted to replace/destroy {len(risky)} "
            "resource(s); verify will STOP on them until you decide:"
        )
        for a in risky:
            err.print(f"       {escape(a)}")
    out.print(
        f"wrote {prefix}.tsv, {prefix}.baseline"
        + (f", {manual_path}" if rows[Category.MANUAL] else "")
    )
    if parsed.baseline:
        out.print(f"{len(parsed.baseline)} change(s) were still pending - see {prefix}.baseline")
    hint(
        f"tfstate-rescue preview {prefix}.tsv    (true dry run: checks every ID, writes nothing)",
        f"tfstate-rescue import {prefix}.tsv",
    )
