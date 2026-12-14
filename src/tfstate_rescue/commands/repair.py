"""fix and inject: the two commands that edit the state directly."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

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
    target_change,
)
from tfstate_rescue.gate import guarded_push
from tfstate_rescue.logparse import read_tsv
from tfstate_rescue.profiles import Category
from tfstate_rescue.state import (
    build_entry,
    mask,
    merge_entries,
    set_attributes,
    unknown_blockers,
)


@app.command()
@guarded
def fix(
    ctx: typer.Context,
    address: Annotated[str, typer.Argument(help="Resource instance address.")],
    keys: Annotated[list[str], typer.Argument(help="Top-level attributes to copy from the plan.")],
    var_file: VarFileOpt = None,
    var: VarOpt = None,
) -> None:
    """Copy planned values of attributes the cloud cannot return into state.

    For provider-only settings that import cannot read back (random_* parameters,
    create_mode, schema_validation_enabled, temporary_name_for_rotation, ...).
    Backup + diff + typed 'yes' before anything is written.
    """
    s = settings(ctx, var_file, var)
    s.require_init()
    change = target_change(s, address).get("change", {})
    planned = change.get("after") or {}
    unknown = change.get("after_unknown") or {}
    not_planned = [k for k in keys if k not in planned]
    if not_planned:
        # Writing an attribute the schema does not have would make the state unreadable.
        why = [
            f"{k} ({'known only after apply' if unknown.get(k) else 'no such attribute'})"
            for k in not_planned
        ]
        fail(f"cannot fix {', '.join(why)} on {address} - check the keys with `diff`")
    values = {k: planned[k] for k in keys}
    marked = change.get("after_sensitive") or {}
    shown = {k: ("***" if marked.get(k) and v is not None else v) for k, v in mask(values).items()}
    out.print(f"will set on {escape(address)}:")
    out.print_json(json.dumps(shown, default=str))
    before = s.tf.state_pull()
    backup = guarded_push(s, before, set_attributes(before, address, values), "fix")
    if backup:
        record(s, "fix", address=address, keys=keys, backup=str(backup))
        hint("tfstate-rescue verify <prefix>.baseline")


@app.command()
@guarded
def inject(
    ctx: typer.Context,
    tsv: Annotated[
        Path,
        typer.Argument(exists=True, dir_okay=False, help="<prefix>.tsv from gen (original IDs)."),
    ],
    var_file: VarFileOpt = None,
    var: VarOpt = None,
) -> None:
    """Write resources that cannot be imported into state, rebuilt from the plan.

    Covers terraform_data, null_resource, random_pet and azapi_update_resource. A resource
    whose inputs depend on something that is not in state yet is left for the next run:
    run inject again until it reports nothing left (exit 3 means more remain).
    """
    s = settings(ctx, var_file, var)
    s.require_init()
    ids = dict(read_tsv(tsv.read_text(encoding="utf-8")))
    rules = s.rules(list(ids))
    candidates = [a for a in ids if rules.category(resource_type(a)) is Category.INJECT]
    if not candidates:
        fail(f"no injectable resources in {tsv}")
    in_state = set(s.tf.state_list())
    todo = [a for a in candidates if a not in in_state]
    for a in candidates:
        if a in in_state:
            out.print(f"[dim]HAVE    {escape(a)}[/]")
    if not todo:
        out.print("nothing left to inject.")
        return
    before = s.tf.state_pull()
    if not before.get("lineage"):
        fail("the state is empty - import at least one resource first, then inject")

    with s.ws.tempdir() as d:
        plan_file = d / "inject.tfplan"
        out.print(f"read-only targeted plan for {len(todo)} resource(s) ...")
        s.tf.plan(plan_file, targets=todo, lock=False)
        plan = s.tf.show_json(plan_file)
    schema = s.tf.providers_schema()
    changes = {rc["address"]: rc for rc in plan.get("resource_changes", [])}
    ready: list[str] = []
    entries: list[dict[str, Any]] = []
    blocked: dict[str, list[str]] = {}
    for addr in todo:
        rc = changes.get(addr)
        if rc is None:
            fail(f"{addr} is not in the plan - was it removed from the configuration?")
        actions = rc.get("change", {}).get("actions")
        if actions != ["create"]:
            fail(f"{addr}: expected a planned create, got {actions}")
        waiting = unknown_blockers(rc)
        if waiting:
            blocked[addr] = waiting
        else:
            entries.append(build_entry(rc, ids, schema))
            ready.append(addr)

    for addr, waiting in blocked.items():
        out.print(
            f"[yellow]WAIT[/]    {escape(addr)}  ({', '.join(waiting)} not known yet - "
            "depends on something that is not in state)"
        )
    if not entries:
        fail("nothing can be injected yet: import or inject what these depend on first")

    t = Table(title="entries to add", title_justify="left")
    t.add_column("address", overflow="fold")
    t.add_column("id", overflow="fold")
    t.add_column("schema", justify="right")
    for addr, e in zip(ready, entries, strict=True):
        inst = e["instances"][0]
        t.add_row(escape(addr), escape(str(inst["attributes"]["id"])), str(inst["schema_version"]))
    out.print(t)
    pushed = guarded_push(s, before, merge_entries(before, entries), "inject")
    if pushed:
        record(s, "inject", addresses=ready, backup=str(pushed))
    if blocked:
        if pushed:
            out.print(f"{len(blocked)} resource(s) left - run inject again.")
            hint(f"tfstate-rescue inject {tsv}")
        raise typer.Exit(EXIT_REVIEW)
    if pushed:
        hint("tfstate-rescue verify <prefix>.baseline")
