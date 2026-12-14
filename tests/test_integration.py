"""Full rescues against a REAL terraform / tofu binary. No cloud account needed.

The stack uses only local providers (random, null, built-in terraform_data), which
still exercise every path: plain imports, a for_each module, a secret import ID,
attributes import cannot read back, non-importable resources and dependency order.

Two backends: the local one, and an HTTP backend with locking served by this test, so
that the state is somewhere remote and nothing can fall back to a local file.

Run with:  TFR_REAL_TF=terraform uv run pytest tests/test_integration.py
(needs network once, for `init` to download the two providers).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from collections import Counter
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tfstate_rescue.cli import app
from tfstate_rescue.rehearsal import OVERRIDE_FILE
from tfstate_rescue.terraform import strip_ansi

REAL = os.environ.get("TFR_REAL_TF", "")
pytestmark = pytest.mark.skipif(
    not REAL, reason="set TFR_REAL_TF=terraform (or tofu) to run against a real binary"
)

# The same stack the README demo uses: examples/local-demo/run.sh
STACK = Path(__file__).parent.parent / "examples" / "local-demo" / "stack"
DASH = "random_string.dash"
DASH_ID = "-aB3xY9z"  # an import ID that starts with "-" must not be read as a flag
DRIFT = {  # what import cannot read back; the demo script and the README name these too
    "random_string.suffix": ["special", "upper"],
    "random_password.db": ["override_special"],
}


def ids_of(state: dict[str, Any]) -> dict[str, str]:
    found = {}
    for r in state["resources"]:
        for inst in r["instances"]:
            key = inst.get("index_key")
            suffix = "" if key is None else f"[{json.dumps(key)}]"
            module = f"{r['module']}." if r.get("module") else ""
            found[f"{module}{r['type']}.{r['name']}{suffix}"] = inst["attributes"]["id"]
    return found


# ----------------------------------------------------------------------------- backends
class LocalBackend:
    """Terraform's default: a terraform.tfstate file in the stack directory."""

    def __init__(self, stack: Path) -> None:
        self.file = stack / "terraform.tfstate"

    def state(self) -> dict[str, Any] | None:
        return json.loads(self.file.read_text()) if self.file.exists() else None

    def lose(self) -> None:
        self.file.unlink()
        self.file.with_name("terraform.tfstate.backup").unlink(missing_ok=True)

    def writes(self) -> int:
        return -1  # not observable for a file

    def close(self) -> None:
        pass


class _StateServer(ThreadingHTTPServer):
    state: bytes | None = None
    lock: bytes | None = None

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _StateHandler)
        self.calls: Counter[str] = Counter()


class _StateHandler(BaseHTTPRequestHandler):
    server: _StateServer

    def _reply(self, code: int, body: bytes = b"") -> None:
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def do_GET(self) -> None:
        self.server.calls["GET"] += 1
        if self.server.state is None:
            self._reply(404)
        else:
            self._reply(200, self.server.state)

    def do_POST(self) -> None:
        self.server.calls["POST"] += 1
        self.server.state = self._body()
        self._reply(200)

    def do_LOCK(self) -> None:
        self.server.calls["LOCK"] += 1
        info = self._body()
        if self.server.lock is not None:
            self._reply(423, self.server.lock)
        else:
            self.server.lock = info
            self._reply(200)

    def do_UNLOCK(self) -> None:
        self.server.calls["UNLOCK"] += 1
        self._body()
        self.server.lock = None
        self._reply(200)

    def log_message(self, format: str, *args: Any) -> None:
        pass


class HttpBackend:
    """Terraform's `http` backend, with locking, served from this process."""

    def __init__(self, stack: Path) -> None:
        self.server = _StateServer()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.server.server_address[1]}/state"
        (stack / "backend.tf").write_text(
            "terraform {\n"
            '  backend "http" {\n'
            f'    address        = "{url}"\n'
            f'    lock_address   = "{url}"\n'
            f'    unlock_address = "{url}"\n'
            "  }\n"
            "}\n"
        )
        self.stack = stack

    def state(self) -> dict[str, Any] | None:
        assert not (self.stack / "terraform.tfstate").exists(), "state leaked into a local file"
        if self.server.state is None:
            return None
        data: dict[str, Any] = json.loads(self.server.state)
        return data

    def lose(self) -> None:
        self.server.state = None

    def writes(self) -> int:
        return self.server.calls["POST"]

    def close(self) -> None:
        self.server.shutdown()
        assert self.server.lock is None, "a state lock was left behind"
        assert self.server.calls["LOCK"] == self.server.calls["UNLOCK"]


BACKENDS: dict[str, Any] = {"local": LocalBackend, "http": HttpBackend}


# ---------------------------------------------------------------------------------- lab
class Lab:
    """A stack that was applied for real, has lost its state, and is ready for a rescue."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
        real = shutil.which(REAL)
        assert real, f"{REAL} not found in PATH"
        self.real = real
        self.tmp = tmp_path
        self.stack = tmp_path / "stack"
        shutil.copytree(STACK, self.stack)
        self.backend = BACKENDS[backend](self.stack)
        self.env = {**os.environ, "TF_IN_AUTOMATION": "1", "CHECKPOINT_DISABLE": "1"}

        # build the "production" we are about to lose
        self.tf("init", "-input=false")
        apply_log = self.tf("apply", "-auto-approve", "-input=false")
        plan_log = self.tf("plan", "-input=false")
        golden = self.backend.state()
        assert golden is not None
        self.golden: dict[str, Any] = golden
        self.golden_ids = ids_of(golden)
        assert len(self.golden_ids) == 11
        self.password: str = next(
            r["instances"][0]["attributes"]["result"]
            for r in golden["resources"]
            if r["type"] == "random_password"
        )

        # the incident
        self.backend.lose()
        self.writes_at_incident: int = self.backend.writes()

        # the rescue: every terraform call goes through a shim that logs it
        self.calls = tmp_path / "calls.log"
        self.shim = tmp_path / "tf-shim"
        self.shim.write_text(
            "#!/bin/sh\n"
            f'printf \'%s %s [%s]\\n\' "$1" "$2" "$TF_DATA_DIR" >> "{self.calls}"\n'
            f'exec "{real}" "$@"\n'
        )
        self.shim.chmod(0o755)
        monkeypatch.chdir(tmp_path)  # not the stack: exercises --chdir
        monkeypatch.setenv("RESCUE_PW", self.password)
        monkeypatch.delenv("TFR_DIR", raising=False)
        (tmp_path / "apply.log").write_text(apply_log)
        (tmp_path / "plan.log").write_text(plan_log)
        self.runner = CliRunner()
        self.private = tmp_path / "private"

    def tf(self, *args: str) -> str:
        res = subprocess.run(
            [self.real, *args], cwd=self.stack, env=self.env, capture_output=True, text=True
        )
        assert res.returncode == 0, f"{REAL} {args[0]} failed:\n{res.stdout}\n{res.stderr}"
        return res.stdout

    def rescue(self, *args: str, input: str | None = None, expect: tuple[int, ...] = (0,)) -> Any:
        res = self.runner.invoke(
            app,
            ["--tf-bin", str(self.shim), "-C", "stack", "--dir", "private", *args],
            input=input,
        )
        assert res.exit_code in expect, f"{args} -> exit {res.exit_code}\n{res.output}"
        return res

    def seen(self) -> list[str]:
        return self.calls.read_text().splitlines()

    def gen(self) -> None:
        """gen from both logs, then swap one ID for one that starts with a dash."""
        self.rescue("gen", "plan.log", "p")
        self.rescue("gen", "apply.log", "a")
        plan_map = Path("p.tsv").read_text()
        assert plan_map == Path("a.tsv").read_text(), "plan and apply log must give the same map"
        assert Path("p.baseline").read_text() == Path("a.baseline").read_text() == ""
        assert not Path("p.manual.tsv").exists()
        assert dict(line.split("\t") for line in plan_map.splitlines()) == self.golden_ids
        Path("p.tsv").write_text(
            plan_map.replace(f"{DASH}\t{self.golden_ids[DASH]}\n", f"{DASH}\t{DASH_ID}\n")
        )

    def rebuild(self) -> int:
        """import -> secret -> verify -> diff/fix -> inject -> verify. Returns state pushes."""
        res = self.rescue("import", "p.tsv")
        assert "imported: 6" in res.output, res.output
        assert "skipped: 5" in res.output, res.output
        res = self.rescue("secret", "random_password.db", "env:RESCUE_PW")
        assert self.password not in res.output

        # Import cannot read generation parameters back, so the plan wants replacements.
        res = self.rescue("verify", "p.baseline", expect=(1,))
        assert "STOP" in res.output
        pushes = 0
        for addr, expected in DRIFT.items():
            res = self.rescue("diff", addr)
            diff = json.loads(res.stdout)
            keys = [c["key"] for c in diff["changed"]]
            assert keys == expected, f"attribute drift on {addr}: {diff}"
            assert f"tfstate-rescue fix '{addr}' {' '.join(keys)}" in res.stderr
            self.rescue("fix", addr, *keys, input="yes\n")
            pushes += 1

        # random_pet and the sensitive keeper have everything they need; the other two
        # wait for random_pet's ID, so inject is run until nothing is left.
        res = self.rescue("inject", "p.tsv", input="yes\n", expect=(3,))
        assert "WAIT" in res.output, res.output
        self.rescue("inject", "p.tsv", input="yes\n")
        assert "nothing left to inject" in self.rescue("inject", "p.tsv").output
        pushes += 2

        res = self.rescue("verify", "p.baseline")
        assert "verify: 0 planned change(s), 11 addresses in state" in res.output, res.output
        # `pet` is missing from the rebuilt state. `db_password` is not: terraform import
        # writes back the outputs it can already evaluate from what it imported.
        assert "1 root output(s)" in res.output, res.output[-600:]
        return pushes

    def prove(self) -> dict[str, Any]:
        """A real apply finds nothing to do, and every ID is the original one."""
        out = strip_ansi(self.tf("apply", "-auto-approve", "-input=false"))
        assert "0 added, 0 changed, 0 destroyed" in out, out
        rebuilt: dict[str, Any] | None = self.backend.state()
        assert rebuilt is not None
        assert ids_of(rebuilt) == {**self.golden_ids, DASH: DASH_ID}
        assert rebuilt["lineage"] != self.golden["lineage"]  # a new state, not a restored copy
        assert (self.private.stat().st_mode & 0o777) == 0o700
        assert list((self.private / "backups").iterdir())
        assert not list(self.private.glob("work.*")), "temporary plan files must be deleted"
        return rebuilt


@pytest.fixture
def make_lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    labs: list[Lab] = []

    def factory(backend: str) -> Lab:
        lab = Lab(tmp_path, monkeypatch, backend)
        labs.append(lab)
        return lab

    yield factory
    for lab in labs:
        lab.backend.close()


# -------------------------------------------------------------------------------- tests
@pytest.mark.parametrize("backend", ["local", "http"])
def test_full_rescue(make_lab: Any, backend: str) -> None:
    lab: Lab = make_lab(backend)
    lab.rescue("doctor")
    lab.gen()

    # A true dry run: every ID is checked by the provider, and nothing is written.
    res = lab.rescue("preview", "p.tsv", expect=(3,))
    assert "5 of 6 import cleanly. Nothing was written." in res.output, res.output
    assert lab.backend.state() is None
    assert not (lab.stack / "tfstate_rescue_preview_imports.tf").exists()

    pushes = lab.rebuild()

    # Undo works on a real backend: put the state from before the last inject back, see
    # verify complain, then return to the finished state.
    backups = sorted((lab.private / "backups").glob("state-before-inject-*.json"))
    finished = lab.tmp / "finished.json"
    finished.write_text(json.dumps(lab.backend.state()))
    assert "saved state(s)" in lab.rescue("restore").output
    lab.rescue("restore", str(backups[-1]), input="yes\n")
    lab.rescue("verify", "p.baseline", expect=(3,))  # the two injected last are missing again
    lab.rescue("restore", str(finished), input="yes\n")
    lab.rescue("verify", "p.baseline")

    report = lab.rescue("report").stdout
    assert "| Imported | 6 |" in report
    assert "| Injected resources | 4 |" in report
    assert "| Restores | 2 |" in report
    assert lab.password not in report

    seen = lab.seen()
    assert not [c for c in seen if c.split()[0] in {"apply", "destroy", "init", "taint"}], seen
    assert sum(c.startswith("state push") for c in seen) == pushes + 2  # + two restores
    used = {c.split()[0] for c in seen}
    assert used <= {"import", "plan", "show", "version", "providers", "state"}, used
    lab.prove()


@pytest.mark.parametrize("backend", ["local", "http"])
def test_rehearsal_keeps_the_real_backend_untouched_until_promote(
    make_lab: Any, backend: str
) -> None:
    lab: Lab = make_lab(backend)
    lab.gen()
    res = lab.rescue("rehearse")
    assert "REHEARSAL" in res.output
    assert (lab.stack / OVERRIDE_FILE).exists()
    # Plain terraform in the stack directory now refuses to run: nothing can write the
    # real state by accident while the override is in place.
    plain = subprocess.run(
        [lab.real, "plan", "-input=false"], cwd=lab.stack, env=lab.env, capture_output=True
    )
    assert plain.returncode != 0

    lab.rescue("preview", "p.tsv", expect=(3,))
    pushes = lab.rebuild()  # the whole rescue, on the copy
    assert lab.backend.state() is None, "the real backend was written during the rehearsal"
    assert lab.backend.writes() == lab.writes_at_incident

    # Decline once: nothing happens and the rehearsal goes on.
    res = lab.rescue("promote", input="no\n")
    assert "the rehearsal continues" in res.output
    assert lab.backend.state() is None
    assert (lab.stack / OVERRIDE_FILE).exists()

    res = lab.rescue("promote", input="yes\n")
    assert "last verify on this copy: OK" in res.output, res.output
    assert not (lab.stack / OVERRIDE_FILE).exists()
    assert not list((lab.private / "rehearsals").iterdir())  # the copy held the state
    if backend == "http":
        assert lab.backend.writes() == lab.writes_at_incident + 1  # one write: the promotion

    # Back on the real backend: verify agrees with what the rehearsal saw.
    res = lab.rescue("verify", "p.baseline")
    assert "REHEARSAL" not in res.output
    assert "verify: 0 planned change(s), 11 addresses in state" in res.output

    seen = lab.seen()
    inits = [c for c in seen if c.startswith("init")]
    assert len(inits) == 1, inits
    assert str(lab.private / "rehearsals") in inits[0]  # only the scratch dir was initialised
    real_pushes = [c for c in seen if c.startswith("state push") and c.endswith("[]")]
    assert len(real_pushes) == 1, real_pushes
    assert sum(c.startswith("state push") for c in seen) == pushes + 1
    assert not [c for c in seen if c.split()[0] in {"apply", "destroy", "taint"}], seen
    report = lab.rescue("report").stdout
    assert "| Rehearsals promoted to the real backend | 1 |" in report
    rebuilt = lab.prove()

    if backend == "local":
        # A state file in the stack directory is never rehearsed: terraform init would
        # offer to migrate it. The refusal must leave it exactly as it is.
        before = (lab.stack / "terraform.tfstate").read_bytes()
        res = lab.rescue("rehearse", expect=(1,))
        assert "local file in the stack directory" in " ".join(res.output.split())
        assert (lab.stack / "terraform.tfstate").read_bytes() == before
        assert not (lab.stack / OVERRIDE_FILE).exists()
        return

    # A second rehearsal on a state that is damaged, not lost: two resources fall out of
    # the real state (removed here with plain terraform), the copy is seeded with what is
    # left, repaired, verified, and published with one push.
    lab.tf("state", "rm", "null_resource.boot", "terraform_data.keeper")
    damaged = lab.backend.state()
    assert damaged is not None
    assert len(ids_of(damaged)) == 9
    writes = lab.backend.writes()
    res = lab.rescue("rehearse")
    assert "seeded with the current state" in res.output
    lab.rescue("verify", "p.baseline", expect=(3,))  # the copy has the same two holes
    lab.rescue("inject", "p.tsv", input="yes\n")
    res = lab.rescue("verify", "p.baseline")
    assert "verify: 0 planned change(s), 11 addresses in state" in res.output
    assert lab.backend.state() == damaged  # the real state has not moved
    assert lab.backend.writes() == writes
    lab.rescue("promote", input="yes\n")
    after = lab.backend.state()
    assert after is not None
    assert ids_of(after) == ids_of(rebuilt)
    assert after["lineage"] == damaged["lineage"]  # the same state, moved forward
    assert after["serial"] > damaged["serial"]
    assert lab.backend.writes() == writes + 1
    assert "0 added, 0 changed, 0 destroyed" in strip_ansi(
        lab.tf("apply", "-auto-approve", "-input=false")
    )
    after = lab.backend.state()

    # And a third one is dropped without a trace.
    lab.rescue("rehearse")
    lab.rescue("rehearse", "--abort")
    assert not (lab.stack / OVERRIDE_FILE).exists()
    assert lab.backend.state() == after
    lab.tf("plan", "-input=false")  # plain terraform works again
