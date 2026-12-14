"""What every command shares: the Typer app, consoles, settings and small helpers."""

from __future__ import annotations

import functools
import getpass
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

from tfstate_rescue import __version__
from tfstate_rescue import profiles as prof
from tfstate_rescue.profiles import Rules
from tfstate_rescue.rehearsal import Rehearsal
from tfstate_rescue.secrets import SecretSourceError
from tfstate_rescue.state import (
    resource_change,
)
from tfstate_rescue.terraform import (
    BlockedCommandError,
    Terraform,
    TerraformError,
    TerraformNotFoundError,
)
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
    rehearsal: Rehearsal | None = None  # set while the commands work on a copy of the state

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
        """Terraform's working data directory: the rehearsal's, else .terraform / TF_DATA_DIR."""
        if self.tf.data_dir is not None:
            return self.tf.data_dir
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
        **({"rehearsal": True} if s.rehearsal else {}),
        **fields,
    }
    try:
        s.ws.journal(event)
    except OSError as exc:
        err.print(f"[yellow]WARN[/] could not write the journal: {escape(str(exc))}")


def write_private(path: Path, text: str) -> None:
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
    ctx: typer.Context,
    var_file: list[str] | None = None,
    var: list[str] | None = None,
    *,
    enter_rehearsal: bool = True,
) -> Settings:
    """The settings of this invocation. If a rehearsal is active here, switch to its copy."""
    s = ctx.ensure_object(Settings)
    s.tf.var_args += terraform_var_args(var_file, var)
    if enter_rehearsal:
        rehearsal = Rehearsal.locate(s.ws.root, s.chdir)
        rehearsal.check_consistent()
        if rehearsal.active:
            rehearsal.check_binding()
            s.rehearsal = rehearsal
            s.tf.data_dir = rehearsal.data_dir
            err.print(
                "[bold cyan]REHEARSAL[/] working on a copy of the state. The real backend is "
                "not written until `tfstate-rescue promote`."
            )
    return s


def terraform_var_args(var_file: list[str] | None, var: list[str] | None) -> list[str]:
    return [f"-var-file={f}" for f in var_file or []] + [f"-var={v}" for v in var or []]


def target_change(s: Settings, address: str) -> dict[str, Any]:
    with s.ws.tempdir() as d:
        plan_file = d / "target.tfplan"
        s.tf.plan(plan_file, targets=[address], lock=False)
        plan = s.tf.show_json(plan_file)
    rc = resource_change(plan, address)
    if rc is None:
        fail(f"{address} is not in the plan (wrong address?)")
    return rc
