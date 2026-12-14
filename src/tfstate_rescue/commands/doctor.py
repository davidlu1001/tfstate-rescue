"""doctor and profiles: look before you start."""

from __future__ import annotations

import json
import os
from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table

from tfstate_rescue import __version__
from tfstate_rescue import profiles as prof
from tfstate_rescue.context import (
    app,
    err,
    guarded,
    out,
    settings,
)
from tfstate_rescue.terraform import (
    TerraformError,
    TerraformNotFoundError,
)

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
    if s.rehearsal:
        since = s.rehearsal.marker().get("started")
        t.add_row("rehearsal", f"active since {since}: commands work on a copy of the state")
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
