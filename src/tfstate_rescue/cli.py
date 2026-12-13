"""Command-line interface."""

from __future__ import annotations

import copy
import functools
import getpass
import hashlib
import json
import os
import socket
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, NoReturn, TypeVar

import typer
from rich.console import Console
from rich.markup import escape
from rich.syntax import Syntax
from rich.table import Table

from tfstate_rescue import __version__
from tfstate_rescue import profiles as prof
from tfstate_rescue.address import resource_type
from tfstate_rescue.logparse import parse_log, read_baseline, read_tsv, write_baseline
from tfstate_rescue.preview import PREVIEW_FILE, import_outcomes, render_import_blocks
from tfstate_rescue.profiles import Category, Rules
from tfstate_rescue.secrets import SecretSourceError, fetch, redact
from tfstate_rescue.state import (
    attribute_diff,
    build_entry,
    mask,
    masked_diff,
    merge_entries,
    output_changes,
    planned_actions,
    resource_change,
    set_attributes,
    unknown_blockers,
)
from tfstate_rescue.terraform import (
    BlockedCommandError,
    Terraform,
    TerraformError,
    TerraformNotFoundError,
    confirm_push,
    strip_ansi,
)
from tfstate_rescue.verify import Level, evaluate, overall
from tfstate_rescue.workspace import Workspace

app = typer.Typer(
    name="tfstate-rescue",
    help=(
        "Rebuild a lost or corrupted Terraform state by importing what already exists.\n\n"
        "Read-only towards your cloud: apply and destroy are impossible to run, and the "
        "only direct state write (fix / inject) needs a backup and a typed 'yes'."
    ),
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode="rich",
    context_settings={"help_option_names": ["-h", "--help"]},
)
out = Console(highlight=False, soft_wrap=True)
err = Console(stderr=True, highlight=False, soft_wrap=True)

EXIT_STOP, EXIT_IMPORT_FAILED, EXIT_REVIEW = 1, 2, 3
F = TypeVar("F", bound=Callable[..., Any])
EXPECTED_ERRORS = (
    TerraformError,
    TerraformNotFoundError,
    BlockedCommandError,
    SecretSourceError,
    ValueError,
    OSError,
)

# Accepted before or after the command name: `tfstate-rescue --var-file x import ...`
# and `tfstate-rescue import ... --var-file x` both work.
VarFileOpt = Annotated[
    list[str] | None,
    typer.Option("--var-file", help="Passed to terraform plan/import. Repeatable."),
]
VarOpt = Annotated[
    list[str] | None,
    typer.Option("--var", help="name=value, passed to terraform plan/import. Repeatable."),
]


@dataclass
class Settings:
    tf: Terraform
    ws: Workspace
    chdir: Path
    profiles: list[str] = field(default_factory=list)
    profile_files: list[Path] = field(default_factory=list)
    critical: list[str] = field(default_factory=list)
    state_only: list[str] = field(default_factory=list)
    skip: list[str] = field(default_factory=list)

    def rules(self, addresses: list[str]) -> Rules:
        lock = self.chdir / ".terraform.lock.hcl"
        names = self.profiles or prof.detect(
            addresses, lock.read_text(encoding="utf-8") if lock.is_file() else None
        )
        rules = prof.build_rules(
            names,
            self.profile_files,
            critical=self.critical,
            state_only=self.state_only,
            skip=self.skip,
        )
        err.print(f"[dim]profiles: {', '.join(rules.names)}[/]")
        return rules

    @property
    def data_dir(self) -> Path:
        """Terraform's working data directory (.terraform, or TF_DATA_DIR)."""
        return self.chdir / os.environ.get("TF_DATA_DIR", ".terraform")

    def require_init(self) -> None:
        if not self.data_dir.is_dir():
            fail(
                f"run '{self.tf.binary} init' in {self.chdir.resolve()} first, "
                "with the SAME backend as your pipeline"
            )


def fail(msg: str, code: int = 1) -> NoReturn:
    err.print(f"[bold red]ERROR[/] {escape(msg)}")
    raise typer.Exit(code)


def hint(*lines: str) -> None:
    """What to do next. Goes to stderr so stdout stays clean for pipes."""
    for i, line in enumerate(lines):
        err.print(f"[dim]{'next:' if i == 0 else '     '}[/] {escape(line)}")


def _whoami() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return str(os.getuid())


def record(s: Settings, action: str, **fields: Any) -> None:
    """Append to the private journal that `report` reads. Never fails a command."""
    event = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "user": _whoami(),
        "host": socket.gethostname(),
        "stack": str(s.chdir.resolve()),
        "version": __version__,
        "action": action,
        **fields,
    }
    try:
        s.ws.journal(event)
    except OSError as exc:
        err.print(f"[yellow]WARN[/] could not write the journal: {escape(str(exc))}")


def _write_private(path: Path, text: str) -> None:
    """Rescue files can hold generated values (random_string IDs): owner-only."""
    path.write_text(text)
    path.chmod(0o600)


def guarded(fn: F) -> F:
    """Turn expected errors into a clean message and exit code 1."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except EXPECTED_ERRORS as exc:
            fail(str(exc))

    return wrapper  # type: ignore[return-value]


def settings(
    ctx: typer.Context, var_file: list[str] | None = None, var: list[str] | None = None
) -> Settings:
    s = ctx.ensure_object(Settings)
    s.tf.var_args += _var_args(var_file, var)
    return s


def _var_args(var_file: list[str] | None, var: list[str] | None) -> list[str]:
    return [f"-var-file={f}" for f in var_file or []] + [f"-var={v}" for v in var or []]


def _version(value: bool) -> None:
    if value:
        out.print(f"tfstate-rescue {__version__}")
        raise typer.Exit()


@app.callback()
def main_options(
    ctx: typer.Context,
    var_file: VarFileOpt = None,
    var: VarOpt = None,
    chdir: Annotated[
        Path, typer.Option("--chdir", "-C", help="Terraform root module directory.")
    ] = Path(),
    tf_bin: Annotated[
        str, typer.Option("--tf-bin", envvar="TFR_TF_BIN", help="terraform or tofu.")
    ] = "terraform",
    profile: Annotated[
        list[str] | None,
        typer.Option("--profile", "-p", help="Force profiles (default: auto-detect)."),
    ] = None,
    profile_file: Annotated[
        list[Path] | None, typer.Option("--profile-file", help="Extra profile TOML.")
    ] = None,
    critical: Annotated[
        list[str] | None, typer.Option("--critical", help="Extra critical type (glob).")
    ] = None,
    state_only: Annotated[
        list[str] | None, typer.Option("--state-only", help="Extra state-only type (glob).")
    ] = None,
    skip: Annotated[
        list[str] | None, typer.Option("--skip", help="Extra type never imported (glob).")
    ] = None,
    work_dir: Annotated[
        Path | None,
        typer.Option(
            "--dir",
            envvar="TFR_DIR",
            help="Private dir for snapshots/backups (default ~/.tfstate-rescue).",
        ),
    ] = None,
    version: Annotated[
        bool, typer.Option("--version", callback=_version, is_eager=True, help="Show version.")
    ] = False,
) -> None:
    ctx.obj = Settings(
        tf=Terraform(binary=tf_bin, var_args=_var_args(var_file, var), cwd=chdir),
        ws=Workspace(work_dir),
        chdir=chdir,
        profiles=[p for item in profile or [] for p in item.split(",") if p],
        profile_files=profile_file or [],
        critical=critical or [],
        state_only=state_only or [],
        skip=skip or [],
    )


# --------------------------------------------------------------------------- gen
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
    _write_private(Path(f"{prefix}.tsv"), "".join(f"{a}\t{i}\n" for a, i in sorted(main_rows)))
    _write_private(Path(f"{prefix}.baseline"), write_baseline(parsed.baseline))
    manual_path = Path(f"{prefix}.manual.tsv")
    if rows[Category.MANUAL]:
        _write_private(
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


# ------------------------------------------------------------------------ import
def _snapshot(s: Settings) -> None:
    """Keep a private copy of the state after a write. Never fails the command."""
    try:
        s.ws.snapshot(s.tf.state_pull())
    except EXPECTED_ERRORS as exc:
        err.print(f"[yellow]WARN[/] could not snapshot the state: {escape(str(exc)[:200])}")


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
                _snapshot(s)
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


# ------------------------------------------------------------------------ secret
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
    _snapshot(s)
    out.print(f"[green]IMPORTED[/] {escape(address)} (value from {escape(source)}, not printed)")
    hint(
        "tfstate-rescue verify <prefix>.baseline",
        "if verify then wants to change what uses this value, the imported value is not "
        "the one in use",
    )


# ------------------------------------------------------------------------ verify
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


# -------------------------------------------------------------------- diff / fix
def _target_change(s: Settings, address: str) -> dict[str, Any]:
    with s.ws.tempdir() as d:
        plan_file = d / "target.tfplan"
        s.tf.plan(plan_file, targets=[address], lock=False)
        plan = s.tf.show_json(plan_file)
    rc = resource_change(plan, address)
    if rc is None:
        fail(f"{address} is not in the plan (wrong address?)")
    return rc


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
    d = attribute_diff(_target_change(s, address))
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
    change = _target_change(s, address).get("change", {})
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


# ------------------------------------------------------------------------ inject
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


# ----------------------------------------------------------------------- preview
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


# ----------------------------------------------------------------------- restore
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


# ------------------------------------------------------------------------ report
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
    lines += ["", "## Summary", ""]
    counts = [
        ["Imported", str(len(of("import")))],
        ["Failed import attempts", str(len(of("import-failed")))],
        ["Secret imports", str(len(of("secret-import")))],
        ["Fixes (planned values copied into state)", str(len(of("fix")))],
        ["Injected resources", str(sum(len(e.get("addresses", [])) for e in of("inject")))],
        ["Restores", str(len(of("restore")))],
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


# ------------------------------------------------------------------- doctor etc.
CREDENTIAL_VARS = (
    "ARM_CLIENT_ID",
    "ARM_SUBSCRIPTION_ID",
    "ARM_USE_MSI",
    "ARM_USE_OIDC",
    "AWS_PROFILE",
    "AWS_ACCESS_KEY_ID",
    "AWS_ROLE_ARN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CREDENTIALS",
)


@app.command()
@guarded
def doctor(ctx: typer.Context) -> None:
    """Check the tool chain, backend, profiles and credential variables before a rescue."""
    s = settings(ctx)
    t = Table(show_header=False)
    t.add_column(style="bold")
    t.add_column(overflow="fold")
    t.add_row("tfstate-rescue", __version__)
    usable = True
    try:
        t.add_row(s.tf.binary, s.tf.version())
    except (TerraformNotFoundError, TerraformError, OSError) as exc:
        usable = False
        t.add_row(s.tf.binary, f"[red]not usable: {escape(str(exc))}[/]")
    initialised = s.data_dir.is_dir()
    meta = s.data_dir / "terraform.tfstate"
    if meta.is_file():
        backend = (json.loads(meta.read_text()).get("backend") or {}).get("type", "local")
    else:
        backend = "local (default)" if initialised else "not initialised - run init first"
    t.add_row("backend", backend)
    state_addrs = s.tf.state_list() if usable and initialised else []
    t.add_row("state", f"{len(state_addrs)} addresses")
    t.add_row("profiles", ", ".join(s.rules(state_addrs).names))
    names = [v for v in CREDENTIAL_VARS if os.environ.get(v)]
    names += sorted(v for v in os.environ if v.startswith("TF_VAR_"))
    t.add_row("env (names only)", ", ".join(names) or "no credential variables set")
    t.add_row("private dir", f"{s.ws.ensure()} (0700)")
    out.print(t)
    if backend.startswith("local"):
        err.print(
            "[yellow]WARN[/] local backend: the state lives on one disk. After the rescue, "
            "move it to a remote backend with versioning and soft delete."
        )
    if not usable:
        raise typer.Exit(1)


@app.command("profiles")
@guarded
def profiles_cmd(
    show: Annotated[str | None, typer.Option("--show", help="Print one built-in profile.")] = None,
) -> None:
    """List the built-in resource-type profiles."""
    if show:
        out.print_json(json.dumps(prof.load_builtin(show).__dict__))
        return
    t = Table()
    for col in ("profile", "description", "status"):
        t.add_column(col)
    for name in prof.builtin_names():
        p = prof.load_builtin(name)
        t.add_row(p.name, p.description, p.status)
    out.print(t)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
