"""verify and diff: read-only views of what a plan would do."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table

from tfstate_rescue.address import resource_type
from tfstate_rescue.context import (
    VarFileOpt,
    VarOpt,
    app,
    guarded,
    hint,
    out,
    record,
    settings,
    target_change,
)
from tfstate_rescue.logparse import read_baseline
from tfstate_rescue.profiles import Category
from tfstate_rescue.state import (
    attribute_diff,
    output_changes,
    planned_actions,
)
from tfstate_rescue.verify import Level, evaluate, overall

LEVEL_STYLE = {Level.OK: "green", Level.REVIEW: "yellow", Level.STOP: "bold red"}


@app.command()
@guarded
def verify(
    ctx: typer.Context,
    baseline: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, help="<prefix>.baseline from gen.")
    ],
    var_file: VarFileOpt = None,
    var: VarOpt = None,
) -> None:
    """Read-only plan + safety rules. Exit 0 clean, 3 review, 1 stop."""
    s = settings(ctx, var_file, var)
    s.require_init()
    base = read_baseline(baseline.read_text(encoding="utf-8"))
    log_path = baseline.with_name(f"{baseline.name.removesuffix('.baseline')}.verify.log")
    with s.ws.tempdir() as d:
        plan_file = d / "verify.tfplan"
        log_path.write_text(s.tf.plan(plan_file))
        plan = s.tf.show_json(plan_file)
    actions = planned_actions(plan)
    state_addrs = s.tf.state_list()
    rules = s.rules([a for _, a in actions] + state_addrs + [a for _, a in base])
    findings = evaluate(actions, base, rules)

    t = Table(
        title=f"verify: {len(actions)} planned change(s), {len(state_addrs)} addresses in state",
        title_justify="left",
    )
    t.add_column("result", no_wrap=True)
    t.add_column("action", no_wrap=True)
    t.add_column("address", overflow="fold")
    t.add_column("why")
    for f in findings:
        st = LEVEL_STYLE[f.level]
        t.add_row(f"[{st}]{f.level.name}[/]", f.action, escape(f.address), f.reason)
    out.print(t)
    outputs = output_changes(plan)
    if outputs:
        out.print(
            f"[dim]{len(outputs)} root output(s) are not in the rebuilt state; the next apply "
            "writes them back (no resource change). Anything reading them through "
            "terraform_remote_state sees them only after that apply.[/]"
        )
    result = overall(findings)
    record(
        s,
        "verify",
        result=result.name,
        planned=len(actions),
        in_state=len(state_addrs),
        stop=sum(f.level is Level.STOP for f in findings),
        review=sum(f.level is Level.REVIEW for f in findings),
    )
    prefix = baseline.name.removesuffix(".baseline")
    look = [f.address for f in findings if f.level is not Level.OK and f.action != "create"]
    creates = [f for f in findings if f.level is not Level.OK and f.action == "create"]
    steps = [f"tfstate-rescue diff '{a}'" for a in look[:5]]
    if len(look) > 5:
        steps.append(f"... and {len(look) - 5} more to diff")
    if any(rules.category(resource_type(f.address)) is Category.INJECT for f in creates):
        steps.append(f"tfstate-rescue inject {prefix}.tsv")
    if any(rules.category(resource_type(f.address)) is Category.SECRET for f in creates):
        steps.append("tfstate-rescue secret '<address>' <source>")
    if steps:
        hint(*steps)
    if result is Level.STOP:
        out.print("[bold red]STOP[/] fix the items above. Nobody runs apply until verify is clean.")
    elif result is Level.REVIEW:
        out.print(
            "[yellow]REVIEW[/] nothing is destroyed, but check each REVIEW line with `diff` "
            f"(plan: {log_path})."
        )
    else:
        out.print(
            "[green]PASS[/] only state-only creates and the old plan's updates. "
            f"Read {log_path} once, then back up the state."
        )
    raise typer.Exit(int(result))


@app.command()
@guarded
def diff(
    ctx: typer.Context,
    address: Annotated[str, typer.Argument(help="Resource instance address.")],
    var_file: VarFileOpt = None,
    var: VarOpt = None,
) -> None:
    """Show which attributes would change for one resource (secret values withheld)."""
    s = settings(ctx, var_file, var)
    s.require_init()
    d = attribute_diff(target_change(s, address))
    out.print_json(json.dumps(d, default=str))
    keys = [c["key"] for c in d["changed"]] + d["changed_sensitive"]
    if d["actions"] == ["create"]:
        hint("this resource is not in state yet: import it, or inject it if it cannot be imported")
    elif keys:
        hint(
            f"tfstate-rescue fix '{address}' {' '.join(keys)}",
            "only for settings the cloud cannot return (generation parameters, create_mode ...).",
            "if the cloud really differs from the code, do not fix: change the code instead.",
        )
    elif d["sensitivity_only"]:
        hint("no value changes, only sensitivity marks: the next apply settles it, cloud untouched")
