import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from typer.testing import CliRunner

FIXTURES = Path(__file__).parent / "fixtures"


@dataclass
class FakeTF:
    root: Path
    workdir: Path
    log: Path
    state_list: Path
    state_json: Path
    pushed: Path

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def use_plan(self, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        monkeypatch.setenv("FAKE_PLAN_JSON", str(FIXTURES / name))


@pytest.fixture
def fake_tf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeTF:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "terraform"
    target = Path(__file__).parent / "fake_terraform.py"
    shim.write_text(
        f"#!{sys.executable}\nimport runpy, sys\n"
        f"sys.argv[0] = {str(target)!r}\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    shim.chmod(0o755)
    workdir = tmp_path / "stack"
    (workdir / ".terraform").mkdir(parents=True)
    state_json = tmp_path / "state.json"
    state_json.write_text((FIXTURES / "state-min.json").read_text())
    fake = FakeTF(
        root=tmp_path,
        workdir=workdir,
        log=tmp_path / "calls.log",
        state_list=tmp_path / "state.list",
        state_json=state_json,
        pushed=tmp_path / "pushed.json",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{Path(sys.executable).parent}:/usr/bin:/bin")
    monkeypatch.setenv("FAKE_LOG", str(fake.log))
    monkeypatch.setenv("FAKE_STATE", str(fake.state_list))
    monkeypatch.setenv("FAKE_STATE_JSON", str(fake.state_json))
    monkeypatch.setenv("FAKE_PUSHED", str(fake.pushed))
    monkeypatch.setenv("FAKE_PLAN_JSON", str(FIXTURES / "plan-clean.json"))
    monkeypatch.setenv("TFR_DIR", str(tmp_path / "private"))
    monkeypatch.chdir(workdir)
    return fake


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """On GitHub Actions, surface each failure as an annotation on the run."""
    if report.failed and os.environ.get("GITHUB_ACTIONS"):
        text = str(report.longrepr)[-3000:]  # the assertion detail is at the end
        for raw, enc in (("%", "%25"), ("\r", "%0D"), ("\n", "%0A")):
            text = text.replace(raw, enc)
        sys.__stdout__.write(f"\n::error title={report.nodeid}::{text}\n")
        sys.__stdout__.flush()
