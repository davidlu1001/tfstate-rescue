"""Command-line entry point: global options, then the commands register themselves."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from tfstate_rescue import __version__
from tfstate_rescue.commands import (  # noqa: F401 - importing registers the commands
    check,
    doctor,
    gen,
    imports,
    preview,
    rehearse,
    repair,
    report,
    restore,
)
from tfstate_rescue.context import (
    Settings,
    VarFileOpt,
    VarOpt,
    app,
    out,
    terraform_var_args,
)
from tfstate_rescue.terraform import (
    Terraform,
)
from tfstate_rescue.workspace import Workspace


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
        tf=Terraform(binary=tf_bin, var_args=terraform_var_args(var_file, var), cwd=chdir),
        ws=Workspace(work_dir),
        chdir=chdir,
        profiles=[p for item in profile or [] for p in item.split(",") if p],
        profile_files=profile_file or [],
        critical=critical or [],
        state_only=state_only or [],
        skip=skip or [],
    )


def main() -> None:
    app()


if __name__ == "__main__":
    main()
