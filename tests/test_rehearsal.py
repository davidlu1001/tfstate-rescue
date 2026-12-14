"""Rehearsal mode against the fake terraform: wiring, guards and clean-up."""

import json
from pathlib import Path

import pytest

from tfstate_rescue.cli import app
from tfstate_rescue.rehearsal import (
    OVERRIDE_FILE,
    Rehearsal,
    RehearsalError,
    override_text,
    state_for_promotion,
)

from .conftest import FIXTURES

RG = "module.rg.azurerm_resource_group.this"


def run(runner, *args, input=None):
    return runner.invoke(app, list(args), input=input)


@pytest.fixture
def lab(fake_tf, monkeypatch):
    """A stack whose scratch copy has one change compared with the real state."""
    scratch = json.loads((FIXTURES / "state-min.json").read_text())
    scratch["serial"] = 7
    scratch["outputs"] = {"rehearsed": {"value": True}}
    scratch_file = fake_tf.root / "scratch-state.json"
    scratch_file.write_text(json.dumps(scratch))
    monkeypatch.setenv("FAKE_SCRATCH_STATE_JSON", str(scratch_file))
    monkeypatch.setenv("FAKE_SCRATCH_PUSHED", str(fake_tf.root / "scratch-pushed.json"))
    monkeypatch.setenv("FAKE_ENV_LOG", str(fake_tf.root / "env.log"))
    return fake_tf


def env_log(lab) -> list[dict]:
    return [json.loads(line) for line in (lab.root / "env.log").read_text().splitlines()]


def locate(lab) -> Rehearsal:
    return Rehearsal.locate(lab.root / "private", Path())


def test_start_builds_a_copy_and_binds_it_to_a_local_backend(lab, runner):
    r = run(runner, "rehearse")
    assert r.exit_code == 0, r.output
    reh = locate(lab)
    assert reh.active
    assert f'path = "{reh.state_path}"' in Path(OVERRIDE_FILE).read_text()
    assert json.loads(reh.state_path.read_text())["serial"] == 5  # seeded from the real state
    assert (reh.root.stat().st_mode & 0o777) == 0o700
    assert (reh.state_path.stat().st_mode & 0o777) == 0o600
    inits = [e for e in env_log(lab) if e["cmd"].startswith("init")]
    assert [e["data_dir"] for e in inits] == [str(reh.data_dir)]  # never the real data dir
    assert "do not commit it" in " ".join(r.output.split())

    r = run(runner, "rehearse")  # a second call only reports
    assert "a rehearsal is active here" in r.output
    assert len([e for e in env_log(lab) if e["cmd"].startswith("init")]) == 1


def test_commands_work_on_the_copy_while_a_rehearsal_is_active(lab, runner, monkeypatch, tmp_path):
    run(runner, "rehearse")
    before = len(env_log(lab))
    plan = {
        "resource_changes": [
            {
                "address": RG,
                "change": {
                    "actions": ["update"],
                    "before": {"tags": {}},
                    "after": {"tags": {"env": "qa"}},
                },
            }
        ]
    }
    (tmp_path / "p.json").write_text(json.dumps(plan))
    monkeypatch.setenv("FAKE_PLAN_JSON", str(tmp_path / "p.json"))
    r = run(runner, "fix", RG, "tags", input="yes\n")
    assert r.exit_code == 0, r.output
    assert "REHEARSAL" in r.output
    scratch_dir = str(locate(lab).data_dir)
    assert {e["data_dir"] for e in env_log(lab)[before:]} == {scratch_dir}
    assert (lab.root / "scratch-pushed.json").exists()  # the copy was written ...
    assert not lab.pushed.exists()  # ... the real state was not
    journal = (lab.root / "private" / "journal.jsonl").read_text().splitlines()
    assert json.loads(journal[-1])["rehearsal"] is True


def test_promote_pushes_once_to_the_real_backend_and_cleans_up(lab, runner):
    run(runner, "rehearse")
    reh = locate(lab)

    r = run(runner, "promote", input="no\n")
    assert "the rehearsal continues" in r.output
    assert not lab.pushed.exists()
    assert Path(OVERRIDE_FILE).exists()
    assert reh.active

    r = run(runner, "promote", input="yes\n")
    assert r.exit_code == 0, r.output
    assert "verify has not been run on this copy" in r.output
    pushed = json.loads(lab.pushed.read_text())
    assert pushed["outputs"] == {"rehearsed": {"value": True}}
    assert pushed["serial"] == 7
    assert not Path(OVERRIDE_FILE).exists()
    assert not reh.root.exists()  # the copy held the state: it is gone
    pushes = [e for e in env_log(lab) if e["cmd"] == "state push"]
    assert [e["data_dir"] for e in pushes] == [""]  # one push, to the real backend
    assert list((lab.root / "private" / "backups").glob("state-before-promote-*"))

    r = run(runner, "promote")
    assert r.exit_code == 1
    assert "no rehearsal is active" in r.output


def test_promote_is_refused_when_the_real_state_moved(lab, runner):
    run(runner, "rehearse")
    real = json.loads(lab.state_json.read_text())
    real["serial"] = 6  # someone wrote the real state during the rehearsal
    lab.state_json.write_text(json.dumps(real))
    r = run(runner, "promote", input="yes\n")
    assert r.exit_code == 1
    assert "real state changed since the rehearsal started" in " ".join(r.output.split())
    assert not lab.pushed.exists()
    assert Path(OVERRIDE_FILE).exists()  # put back: the rehearsal is intact


def test_abort_removes_every_trace_and_never_touches_the_real_state(lab, runner):
    run(runner, "rehearse")
    r = run(runner, "rehearse", "--abort")
    assert r.exit_code == 0, r.output
    assert not Path(OVERRIDE_FILE).exists()
    assert not locate(lab).root.exists()
    assert not lab.pushed.exists()
    assert "no rehearsal is active" in run(runner, "rehearse", "--abort").output


def test_start_is_undone_when_the_copy_is_not_bound_to_a_local_backend(lab, runner, monkeypatch):
    """If the override did not take effect, a 'rehearsal' would write the real state."""
    monkeypatch.setenv("FAKE_INIT_BACKEND", "azurerm")
    r = run(runner, "rehearse")
    assert r.exit_code == 1
    assert "not bound to its scratch state" in " ".join(r.output.split())
    assert not Path(OVERRIDE_FILE).exists()
    assert not locate(lab).root.exists()


def test_half_a_rehearsal_stops_every_command(lab, runner):
    run(runner, "rehearse")
    Path(OVERRIDE_FILE).unlink()  # someone deleted the override by hand
    r = run(runner, "doctor")
    assert r.exit_code == 1
    assert "rehearse --abort" in r.output
    assert run(runner, "rehearse", "--abort").exit_code == 0

    Path(OVERRIDE_FILE).write_text("# stray\n")  # an override nobody here knows about
    r = run(runner, "doctor")
    assert r.exit_code == 1
    assert "no rehearsal is recorded" in " ".join(r.output.split())


def test_non_default_workspace_is_refused(lab, runner, monkeypatch):
    monkeypatch.setenv("TF_WORKSPACE", "prod")
    r = run(runner, "rehearse")
    assert r.exit_code == 1
    assert "default workspace only" in " ".join(r.output.split())
    assert not Path(OVERRIDE_FILE).exists()


def test_override_text_is_a_literal_path():
    text = override_text(Path('/tmp/a "b" ${c}/terraform.tfstate'))
    assert 'backend "local"' in text
    assert 'path = "/tmp/a \\"b\\" $${c}/terraform.tfstate"' in text


LINEAGE = "00000000-aaaa-bbbb-cccc-000000000000"


def test_state_for_promotion_rules():
    scratch = {"lineage": LINEAGE, "serial": 9, "resources": []}
    # real state was empty when the rehearsal started and still is
    assert (
        state_for_promotion(scratch, {}, {"real_lineage": None, "real_serial": None})["serial"] == 9
    )
    # seeded: the real serial moves forward by at least one
    real = {"lineage": LINEAGE, "serial": 12}
    marker = {"real_lineage": LINEAGE, "real_serial": 12}
    assert state_for_promotion(scratch, real, marker)["serial"] == 13
    with pytest.raises(RehearsalError, match="changed since"):
        state_for_promotion(scratch, {"lineage": LINEAGE, "serial": 13}, marker)
    with pytest.raises(RehearsalError, match="changed since"):  # a state appeared meanwhile
        state_for_promotion(scratch, real, {"real_lineage": None, "real_serial": None})
    with pytest.raises(RehearsalError, match="empty"):
        state_for_promotion({}, real, marker)
    other = {"lineage": "ffffffff-0000-0000-0000-000000000000", "serial": 12}
    with pytest.raises(RehearsalError, match="different lineage"):
        state_for_promotion(scratch, other, {"real_lineage": other["lineage"], "real_serial": 12})


def test_a_local_state_file_in_the_stack_directory_is_never_rehearsed(lab, runner):
    """`terraform init` would offer to migrate (and then empty) that file."""
    state = (FIXTURES / "state-min.json").read_text()
    Path("terraform.tfstate").write_text(state)
    r = run(runner, "rehearse")
    assert r.exit_code == 1
    assert "local file in the stack directory" in " ".join(r.output.split())
    assert Path("terraform.tfstate").read_text() == state
    assert not Path(OVERRIDE_FILE).exists()
    assert not any(e["cmd"].startswith("init") for e in env_log(lab))

    Path("terraform.tfstate").write_text('{"version": 4, "resources": []}')  # empty: harmless
    assert run(runner, "rehearse").exit_code == 0


def test_an_empty_state_document_counts_as_no_state(lab, runner):
    """Some backends answer `state pull` with a blank-lineage document instead of nothing."""
    blank = {"version": 4, "serial": 0, "lineage": "", "outputs": {}, "resources": []}
    lab.state_json.write_text(json.dumps(blank))
    r = run(runner, "rehearse")
    assert r.exit_code == 0, r.output
    assert "starting empty" in r.output
    reh = locate(lab)
    assert not reh.state_path.exists()  # nothing seeded: the first import creates the state
    assert reh.marker()["real_lineage"] is None
