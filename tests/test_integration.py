"""A full rescue against a REAL terraform / tofu binary. No cloud account needed.

The stack uses only local providers (random, null, built-in terraform_data), which
still exercise every path: plain imports, a for_each module, a secret import ID,
attributes import cannot read back, non-importable resources and dependency order.

Run with:  TFR_REAL_TF=terraform uv run pytest tests/test_integration.py
(needs network once, for `init` to download the two providers).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tfstate_rescue.cli import app
from tfstate_rescue.terraform import strip_ansi

REAL = os.environ.get("TFR_REAL_TF", "")
pytestmark = pytest.mark.skipif(
    not REAL, reason="set TFR_REAL_TF=terraform (or tofu) to run against a real binary"
)

# The same stack the README demo uses: examples/local-demo/run.sh
STACK = Path(__file__).parent.parent / "examples" / "local-demo" / "stack"
DASH = "random_string.dash"
DASH_ID = "-aB3xY9z"  # an import ID that starts with "-" must not be read as a flag


def ids_of(state: dict) -> dict[str, str]:
    found = {}
    for r in state["resources"]:
        for inst in r["instances"]:
            key = inst.get("index_key")
            suffix = "" if key is None else f"[{json.dumps(key)}]"
            module = f"{r['module']}." if r.get("module") else ""
            found[f"{module}{r['type']}.{r['name']}{suffix}"] = inst["attributes"]["id"]
    return found


def test_full_rescue_against_a_real_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    real = shutil.which(REAL)
    assert real, f"{REAL} not found in PATH"
    stack = tmp_path / "stack"
    shutil.copytree(STACK, stack)
    env = {**os.environ, "TF_IN_AUTOMATION": "1", "CHECKPOINT_DISABLE": "1"}

    def tf(*args: str) -> str:
        res = subprocess.run([real, *args], cwd=stack, env=env, capture_output=True, text=True)
        assert res.returncode == 0, f"{REAL} {args[0]} failed:\n{res.stdout}\n{res.stderr}"
        return res.stdout

    # --- build the "production" we are about to lose -------------------------------
    tf("init", "-input=false")
    apply_log = tf("apply", "-auto-approve", "-input=false")
    plan_log = tf("plan", "-input=false")
    state_file = stack / "terraform.tfstate"
    golden = json.loads(state_file.read_text())
    golden_ids = ids_of(golden)
    password = next(
        r["instances"][0]["attributes"]["result"]
        for r in golden["resources"]
        if r["type"] == "random_password"
    )
    assert len(golden_ids) == 11

    # --- the incident ----------------------------------------------------------------
    state_file.unlink()
    (stack / "terraform.tfstate.backup").unlink(missing_ok=True)

    # --- the rescue: every terraform call goes through a logging shim -------------------
    calls = tmp_path / "calls.log"
    shim = tmp_path / "tf-shim"
    shim.write_text(f'#!/bin/sh\nprintf \'%s %s\\n\' "$1" "$2" >> "{calls}"\nexec "{real}" "$@"\n')
    shim.chmod(0o755)
    monkeypatch.chdir(tmp_path)  # not the stack: exercises --chdir
    monkeypatch.setenv("RESCUE_PW", password)
    monkeypatch.delenv("TFR_DIR", raising=False)
    (tmp_path / "apply.log").write_text(apply_log)
    (tmp_path / "plan.log").write_text(plan_log)
    runner = CliRunner()

    def rescue(*args: str, input: str | None = None, expect: tuple[int, ...] = (0,)):
        res = runner.invoke(
            app, ["--tf-bin", str(shim), "-C", "stack", "--dir", "private", *args], input=input
        )
        assert res.exit_code in expect, f"{args} -> exit {res.exit_code}\n{res.output}"
        return res

    rescue("doctor")
    rescue("gen", "plan.log", "p")
    rescue("gen", "apply.log", "a")
    plan_map = Path("p.tsv").read_text()
    assert plan_map == Path("a.tsv").read_text(), "plan log and apply log must give the same map"
    assert Path("p.baseline").read_text() == Path("a.baseline").read_text() == ""
    assert not Path("p.manual.tsv").exists()
    assert dict(line.split("\t") for line in plan_map.splitlines()) == golden_ids

    Path("p.tsv").write_text(
        plan_map.replace(f"{DASH}\t{golden_ids[DASH]}\n", f"{DASH}\t{DASH_ID}\n")
    )
    # A true dry run: every ID is checked by the provider, and nothing is written.
    res = rescue("preview", "p.tsv", expect=(3,))
    assert "5 of 6 import cleanly. Nothing was written." in res.output, res.output
    assert not state_file.exists()
    assert not (stack / "tfstate_rescue_preview_imports.tf").exists()

    res = rescue("import", "p.tsv")
    assert "imported: 6" in res.output, res.output
    assert "skipped: 5" in res.output, res.output
    res = rescue("secret", "random_password.db", "env:RESCUE_PW")
    assert password not in res.output

    # Import cannot read generation parameters back, so the plan wants replacements.
    res = rescue("verify", "p.baseline", expect=(1,))
    assert "STOP" in res.output

    # The demo script and the README name these attributes: keep them honest.
    drift = {
        "random_string.suffix": ["special", "upper"],
        "random_password.db": ["override_special"],
    }
    fixes = 0
    for addr, expected in drift.items():
        res = rescue("diff", addr)
        diff = json.loads(res.stdout)
        keys = [c["key"] for c in diff["changed"]]
        assert keys == expected, f"attribute drift on {addr}: {diff}"
        assert f"tfstate-rescue fix '{addr}' {' '.join(keys)}" in res.stderr
        rescue("fix", addr, *keys, input="yes\n")
        fixes += 1

    # random_pet and the sensitive keeper have everything they need; the other two wait
    # for random_pet's ID, so inject is run until nothing is left.
    res = rescue("inject", "p.tsv", input="yes\n", expect=(3,))
    assert "WAIT" in res.output, res.output
    rescue("inject", "p.tsv", input="yes\n")
    res = rescue("inject", "p.tsv")
    assert "nothing left to inject" in res.output

    res = rescue("verify", "p.baseline")
    assert "verify: 0 planned change(s), 11 addresses in state" in res.output, res.output
    # `pet` is missing from the rebuilt state. `db_password` is not: terraform import
    # writes back the outputs it can already evaluate from what it imported.
    assert "1 root output(s)" in res.output, res.output[-600:]

    # Undo works on a real backend: put the state from before the last inject back, see
    # verify complain, then return to the finished state.
    backups = sorted((tmp_path / "private" / "backups").glob("state-before-inject-*.json"))
    finished = tmp_path / "finished.json"
    finished.write_text(state_file.read_text())
    assert "saved state(s)" in rescue("restore").output
    rescue("restore", str(backups[-1]), input="yes\n")
    rescue("verify", "p.baseline", expect=(3,))  # the two injected last are missing again
    rescue("restore", str(finished), input="yes\n")
    rescue("verify", "p.baseline")

    report = rescue("report").stdout
    assert "| Imported | 6 |" in report
    assert "| Injected resources | 4 |" in report
    assert "| Restores | 2 |" in report
    assert password not in report

    # --- proof ---------------------------------------------------------------------------
    seen = calls.read_text().splitlines()
    assert not [c for c in seen if c.split()[0] in {"apply", "destroy", "init", "taint"}], seen
    assert sum(c.startswith("state push") for c in seen) == fixes + 2 + 2  # + two restores
    allowed = {"import", "plan", "show", "version", "providers schema", "state"}
    assert {c.split()[0] for c in seen} <= {a.split()[0] for a in allowed}

    out = strip_ansi(tf("apply", "-auto-approve", "-input=false"))
    assert "0 added, 0 changed, 0 destroyed" in out, out
    rebuilt = json.loads(state_file.read_text())
    assert ids_of(rebuilt) == {**golden_ids, DASH: DASH_ID}
    assert rebuilt["lineage"] != golden["lineage"]  # a new state, not a restored copy
    private = tmp_path / "private"
    assert (private.stat().st_mode & 0o777) == 0o700
    assert list((private / "backups").iterdir())
    assert not list(private.glob("work.*")), "temporary plan files must be deleted"
