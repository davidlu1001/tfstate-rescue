"""Private working area for snapshots, backups and temporary plan files.

Plan files and state contain secrets (passwords, kubeconfigs), so everything here
is created with mode 0700/0600 and temporary plans are deleted after use.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def default_dir() -> Path:
    return Path(os.environ.get("TFR_DIR", Path.home() / ".tfstate-rescue"))


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")


class Workspace:
    def __init__(self, root: Path | None = None) -> None:
        # Absolute: terraform may run in another directory (--chdir) and gets paths from here.
        self.root = (root or default_dir()).expanduser().resolve()

    def ensure(self) -> Path:
        for sub in ("", "snapshots", "backups"):
            p = self.root / sub
            p.mkdir(mode=0o700, parents=True, exist_ok=True)
            p.chmod(0o700)
        return self.root

    def _write_private(self, path: Path, text: str) -> Path:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def save_json(self, kind: str, label: str, data: dict[str, Any]) -> Path:
        self.ensure()
        path = self.root / kind / f"{label}-{_stamp()}.json"
        return self._write_private(path, json.dumps(data, indent=2))

    def snapshot(self, state: dict[str, Any]) -> Path | None:
        return self.save_json("snapshots", "state", state) if state else None

    def backup(self, state: dict[str, Any], label: str) -> Path:
        return self.save_json("backups", f"state-before-{label}", state)

    def log_path(self, name: str) -> Path:
        self.ensure()
        return self.root / name

    def write_log(self, name: str, text: str) -> Path:
        path = self.log_path(name)
        path.unlink(missing_ok=True)
        return self._write_private(path, text)

    @contextmanager
    def tempdir(self) -> Iterator[Path]:
        self.ensure()
        d = Path(tempfile.mkdtemp(prefix="work.", dir=self.root))
        try:
            yield d
        finally:
            shutil.rmtree(d, ignore_errors=True)

    # --- audit trail -----------------------------------------------------------------
    @property
    def journal_path(self) -> Path:
        return self.root / "journal.jsonl"

    def journal(self, event: dict[str, Any]) -> None:
        """Append one line per state-changing action (never a secret value)."""
        self.ensure()
        fd = os.open(self.journal_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, sort_keys=True) + "\n")

    def read_journal(self) -> list[dict[str, Any]]:
        if not self.journal_path.is_file():
            return []
        events = []
        for line in self.journal_path.read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        return events

    def saved_states(self) -> list[Path]:
        """Backups and snapshots, newest first."""
        files = [f for sub in ("backups", "snapshots") for f in (self.root / sub).glob("*.json")]
        return sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)
