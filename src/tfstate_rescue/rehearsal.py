"""Rehearsal: run the whole rescue on a copy of the state, then publish it in one push.

Without a rehearsal, `import` writes to the real backend one resource at a time. With
one, every command works on a scratch local state and the real backend is not written
until `promote`, which shows the complete difference and goes through the push gate.

How the copy is wired up, using only documented Terraform behaviour:

* an override file in the stack directory replaces the backend with a local one that
  points into the private directory (a backend block in an override file always wins);
* a separate data directory (TF_DATA_DIR) holds the backend binding of the copy, so the
  stack's own `.terraform` keeps pointing at the real backend, untouched;
* the scratch data directory links to the providers and modules already installed.

While the override file exists, plain `terraform` in that directory refuses to run
("backend configuration changed"): nothing can write the real state by accident.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tfstate_rescue.preview import hcl_string

OVERRIDE_FILE = "tfstate_rescue_rehearsal_override.tf"
_HEADER = """\
# Written by `tfstate-rescue rehearse`. While this file exists, Terraform in this
# directory works on a scratch copy of the state, and plain `terraform` commands refuse
# to run. `tfstate-rescue promote` or `tfstate-rescue rehearse --abort` removes it.
# Do not commit it.
"""


class RehearsalError(ValueError):
    """A rehearsal cannot start, continue or be promoted. Nothing was changed."""


def stack_key(stack: Path) -> str:
    return hashlib.sha256(str(stack.resolve()).encode()).hexdigest()[:12]


def override_text(state_path: Path) -> str:
    body = (
        f'terraform {{\n  backend "local" {{\n    path = {hcl_string(str(state_path))}\n  }}\n}}\n'
    )
    return _HEADER + body


def current_workspace(data_dir: Path) -> str:
    env = os.environ.get("TF_WORKSPACE", "").strip()
    if env:
        return env
    marker = data_dir / "environment"
    return marker.read_text().strip() if marker.is_file() else "default"


def local_state_in(stack: Path) -> bool:
    """True if the stack directory itself holds a non-empty local state.

    `terraform init` for a new backend looks for exactly these files and wants to migrate
    them. A rehearsal must never set that in motion, so it does not start here at all.
    """
    if (stack / "terraform.tfstate.d").exists():
        return True
    default = stack / "terraform.tfstate"
    if not default.exists():
        return False
    try:
        data = json.loads(default.read_text())
    except (OSError, ValueError):
        return True  # unreadable: assume it matters
    return not isinstance(data, dict) or bool(data.get("resources"))


@dataclass
class Rehearsal:
    stack: Path  # the Terraform root module directory
    root: Path  # private scratch directory of this rehearsal

    # --- where things are --------------------------------------------------------------
    @classmethod
    def locate(cls, private_root: Path, stack: Path) -> Rehearsal:
        return cls(stack=stack, root=private_root / "rehearsals" / stack_key(stack))

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def state_path(self) -> Path:
        return self.root / "terraform.tfstate"

    @property
    def marker_path(self) -> Path:
        return self.root / "rehearsal.json"

    @property
    def override_path(self) -> Path:
        return self.stack / OVERRIDE_FILE

    @property
    def parked_override(self) -> Path:
        return self.root / "override.parked"

    @property
    def active(self) -> bool:
        return self.marker_path.is_file()

    def marker(self) -> dict[str, Any]:
        data = json.loads(self.marker_path.read_text())
        return data if isinstance(data, dict) else {}

    def check_consistent(self) -> None:
        """An active rehearsal must have its override file in place, and vice versa."""
        if self.active and not self.override_path.is_file():
            raise RehearsalError(
                f"a rehearsal is recorded for this directory but {OVERRIDE_FILE} is gone. "
                "Run `tfstate-rescue rehearse --abort` to clean up, then start again."
            )
        if not self.active and self.override_path.exists():
            raise RehearsalError(
                f"{self.override_path} exists but no rehearsal is recorded here (another "
                "user, or a deleted private directory?). Delete the file to continue."
            )

    def check_binding(self) -> None:
        """The scratch data directory must be bound to the scratch local state.

        This is what keeps a rehearsal away from the real backend, so it is checked after
        init and again before every command instead of being assumed.
        """
        binding = self.data_dir / "terraform.tfstate"
        try:
            backend = json.loads(binding.read_text()).get("backend") or {}
        except (OSError, ValueError, AttributeError):
            backend = {}
        path = (backend.get("config") or {}).get("path")
        if backend.get("type") != "local" or path != str(self.state_path):
            raise RehearsalError(
                "the rehearsal copy is not bound to its scratch state (found backend "
                f"{backend.get('type')!r}). Refusing to continue: run "
                "`tfstate-rescue rehearse --abort`."
            )

    # --- start -------------------------------------------------------------------------
    def prepare(self, real_data_dir: Path, real_state: dict[str, Any]) -> None:
        """Create the scratch area and the override file. The caller then runs init."""
        if self.active or self.override_path.exists():
            raise RehearsalError("a rehearsal is already active for this directory")
        workspace = current_workspace(real_data_dir)
        if workspace != "default":
            raise RehearsalError(
                f"workspace {workspace!r} is selected; rehearsal supports the default "
                "workspace only. Rescue this workspace without a rehearsal."
            )
        if local_state_in(self.stack):
            raise RehearsalError(
                "this stack keeps its state in a local file in the stack directory. "
                "Initialising a copy would make Terraform offer to migrate that file, so a "
                "rehearsal is not offered here. Copy terraform.tfstate somewhere safe and "
                "work on the stack directly; `restore` is your undo."
            )
        self.root.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.data_dir.mkdir(mode=0o700)
        for sub in ("providers", "modules"):
            installed = real_data_dir / sub
            if installed.exists():
                (self.data_dir / sub).symlink_to(installed.resolve(), target_is_directory=True)
        if real_state:
            self._write_private(self.state_path, json.dumps(real_state, indent=2))
        self.override_path.write_text(override_text(self.state_path))
        self._write_private(
            self.marker_path,
            json.dumps(
                {
                    "stack": str(self.stack.resolve()),
                    "started": datetime.now(UTC).isoformat(timespec="seconds"),
                    "real_lineage": real_state.get("lineage"),
                    "real_serial": real_state.get("serial"),
                }
            ),
        )

    @staticmethod
    def _write_private(path: Path, text: str) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)

    # --- switching between the copy and the real backend ---------------------------------
    def park_override(self) -> None:
        """Take the override away so that Terraform sees the real backend again."""
        if self.override_path.is_file():
            shutil.move(str(self.override_path), str(self.parked_override))

    def unpark_override(self) -> None:
        if self.parked_override.is_file():
            shutil.move(str(self.parked_override), str(self.override_path))

    # --- end ---------------------------------------------------------------------------
    def discard(self) -> None:
        """Remove the override file and the scratch copy (it contains the state)."""
        self.override_path.unlink(missing_ok=True)
        if self.root.is_dir():
            shutil.rmtree(self.root)


def state_for_promotion(
    scratch: dict[str, Any], real: dict[str, Any], marker: dict[str, Any]
) -> dict[str, Any]:
    """The state to push to the real backend, or RehearsalError if the real one moved."""
    if not scratch.get("lineage"):
        raise RehearsalError("the rehearsal state is empty - nothing to promote")
    if real.get("lineage") != marker.get("real_lineage") or real.get("serial") != marker.get(
        "real_serial"
    ):
        raise RehearsalError(
            "the real state changed since the rehearsal started (serial "
            f"{marker.get('real_serial')} -> {real.get('serial')}). Someone else wrote it: "
            "find out who, then abort and rehearse again on the current state."
        )
    if real.get("lineage") and real["lineage"] != scratch["lineage"]:
        raise RehearsalError("the rehearsal state has a different lineage than the real state")
    promoted = dict(scratch)
    # Terraform refuses an older serial; promoting is a new write on the real state.
    promoted["serial"] = max(int(scratch.get("serial", 0)), int(real.get("serial", 0)) + 1)
    return promoted
