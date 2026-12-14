"""import and secret: the commands that run `terraform import`."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from tfstate_rescue.address import resource_type
from tfstate_rescue.context import (
    EXIT_IMPORT_FAILED,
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
from tfstate_rescue.gate import snapshot
from tfstate_rescue.logparse import read_tsv
from tfstate_rescue.profiles import Category
from tfstate_rescue.secrets import fetch, redact
from tfstate_rescue.terraform import (
    strip_ansi,
)


@app.command("import")
@guarded
def import_cmd(
    ctx: typer.Context,
    tsv: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="address<TAB>id file.")],
    dry_run: Annotated[
        bool, typer.Option("--dry-run", "-n", help="Print the commands, run nothing.")
    ] = False,
    var_file: VarFileOpt = None,
    var: VarOpt = None,
) -> None:
    """terraform import every line (idempotent and resumable)."""
    s = settings(ctx, var_file, var)
    s.require_init()
    rows = read_tsv(tsv.read_text(encoding="utf-8"))
    rules = s.rules([a for a, _ in rows])
    existing = set(s.tf.state_list())
    failed: list[tuple[str, str]] = []
    n = dict.fromkeys(("imported", "have", "skipped", "todo", "failed"), 0)

    for addr, rid in rows:
        cat = rules.category(resource_type(addr))
        label = escape(addr)
        if cat not in (Category.AUTO, Category.MANUAL):
            out.print(f"[dim]SKIP    {label}  ({cat.value})[/]")
            n["skipped"] += 1
        elif rid in {"", "TODO", "none"}:
            out.print(f"[yellow]TODO[/]    {label}  (no import ID)")
            n["todo"] += 1
        elif addr in existing:
            out.print(f"[dim]HAVE    {label}[/]")
            n["have"] += 1
        elif dry_run:
            cmd = " ".join([s.tf.binary, "import", *s.tf.var_args, "-input=false", "-lock=true"])
            out.print(f"DRY     {escape(cmd)} -- '{label}' '{escape(rid)}'")
        else:
            res = s.tf.import_resource(addr, rid)
            s.ws.write_log("last_import.log", res.stdout + res.stderr)
            if res.returncode == 0:
                out.print(f"[green]IMPORT[/]  {label}")
                n["imported"] += 1
                existing.add(addr)
                record(s, "import", address=addr, id=rid)
                snapshot(s)
            else:
                out.print(f"[red]FAILED[/]  {label}")
                tail = strip_ansi(res.stderr or res.stdout).strip().splitlines()[-6:]
                for line in tail:
                    out.print(f"        [dim]{escape(line)}[/]")
                failed.append((addr, rid))
                n["failed"] += 1
                record(s, "import-failed", address=addr)

    out.print("  ".join(f"{k}: {v}" for k, v in n.items()))
    failed_path = tsv.with_name(f"{tsv.name.removesuffix('.tsv')}.failed.tsv")
    if failed:
        failed_path.write_text("".join(f"{a}\t{i}\n" for a, i in failed))
        out.print(f"fix the IDs in {failed_path}, then: tfstate-rescue import {failed_path}")
        hint(f"the full error of the last attempt is in {s.ws.log_path('last_import.log')}")
        raise typer.Exit(EXIT_IMPORT_FAILED)
    failed_path.unlink(missing_ok=True)
    if dry_run:
        hint(
            "dry run: nothing was written and no ID was checked.",
            f"tfstate-rescue preview {tsv}    (asks the provider about every ID, writes nothing)",
            f"tfstate-rescue import {tsv}",
        )
        return
    prefix = tsv.name.removesuffix(".tsv").removesuffix(".manual").removesuffix(".failed")
    steps = []
    by_cat = {c: [a for a, _ in rows if rules.category(resource_type(a)) is c] for c in Category}
    if n["todo"]:
        steps.append(f"fill in the {n['todo']} TODO ID(s) in {tsv}, then run import again")
    steps += [
        f"tfstate-rescue secret '{a}' <source>    (az-kv:VAULT/NAME, aws-sm:ID, env:VAR ...)"
        for a in by_cat[Category.SECRET]
        if a not in existing
    ]
    steps.append(
        f"tfstate-rescue verify {prefix}.baseline    (STOP/REVIEW lines = your to-do list)"
    )
    if any(a not in existing for a in by_cat[Category.INJECT]):
        steps.append(f"tfstate-rescue inject {tsv}    (after the diff/fix round)")
    hint(*steps)


@app.command()
@guarded
def secret(
    ctx: typer.Context,
    address: Annotated[str, typer.Argument(help="e.g. module.db.random_password.admin")],
    source: Annotated[str, typer.Argument(help="Where to read the value (sources listed above).")],
    var_file: VarFileOpt = None,
    var: VarOpt = None,
) -> None:
    """Import a resource whose import ID is a secret value (never printed).

    Sources: az-kv:VAULT/NAME, aws-sm:SECRET_ID or aws-sm:SECRET_ID#JSON_KEY,
    aws-ssm:PARAMETER, gcp-sm:NAME or gcp-sm:NAME@PROJECT, env:VAR, prompt.
    """
    s = settings(ctx, var_file, var)
    s.require_init()
    if address in s.tf.state_list():
        out.print(f"[dim]HAVE    {escape(address)}[/]")
        return
    value = fetch(source)
    res = s.tf.import_resource(address, value)
    if res.returncode != 0:
        path = s.ws.write_log("secret.err", redact(strip_ansi(res.stderr + res.stdout), value))
        fail(f"import failed, details (secret redacted) in {path}")
    record(s, "secret-import", address=address, source=source.split(":", 1)[0])
    snapshot(s)
    out.print(f"[green]IMPORTED[/] {escape(address)} (value from {escape(source)}, not printed)")
    hint(
        "tfstate-rescue verify <prefix>.baseline",
        "if verify then wants to change what uses this value, the imported value is not "
        "the one in use",
    )
