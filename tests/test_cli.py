"""End-to-end through the CLI against the fake terraform binary."""

import json
import stat
from pathlib import Path

from tfstate_rescue.cli import app

from .conftest import FIXTURES


def run(runner, *args, input=None):
    return runner.invoke(app, list(args), input=input)


def gen_azure(runner):
    r = run(runner, "gen", str(FIXTURES / "azure-ado.log"), "qa")
    assert r.exit_code == 0, r.output
    return r


def test_gen_azure(fake_tf, runner):
    r = gen_azure(runner)
    assert "profiles: common, azure" in r.output
    tsv = Path("qa.tsv").read_text()
    assert "data.azurerm_client_config" not in tsv
    assert 'azurerm_kubernetes_cluster_node_pool.this["user1"]' in tsv
    assert not Path("qa.manual.tsv").exists()
    assert "update\tmodule.st.azurerm_storage_account.this" in Path("qa.baseline").read_text()
    assert fake_tf.calls() == []  # gen never runs terraform


def test_gen_aws_manual_ids(fake_tf, runner):
    r = run(runner, "gen", str(FIXTURES / "aws-gha.log"), "prod")
    assert r.exit_code == 0, r.output
    manual = Path("prod.manual.tsv").read_text()
    assert "module.vpc.aws_route_table_association.private[0]\tTODO" in manual
    assert "<subnet-id>/<route-table-id>" in manual
    assert "aws_route_table_association" not in Path("prod.tsv").read_text()
    r = run(runner, "import", "prod.manual.tsv")
    assert "todo: 2" in r.output
    assert not any(c[0] == "import" for c in fake_tf.calls())


def test_import_dry_run_then_real_then_idempotent(fake_tf, runner):
    gen_azure(runner)
    r = run(runner, "--var-file", "qa.tfvars", "import", "--dry-run", "qa.tsv")
    assert r.exit_code == 0, r.output
    assert "DRY" in r.output
    assert not any(c[0] == "import" for c in fake_tf.calls())

    r = run(runner, "--var-file", "qa.tfvars", "import", "qa.tsv")
    assert r.exit_code == 0, r.output
    assert "imported: 4" in r.output
    assert "SKIP    module.pg.random_password.admin  (secret)" in r.output
    imports = [c for c in fake_tf.calls() if c[0] == "import"]
    assert imports[0][:4] == ["import", "-var-file=qa.tfvars", "-input=false", "-lock=true"]

    private = fake_tf.root / "private"
    assert stat.S_IMODE(private.stat().st_mode) == 0o700
    snaps = list((private / "snapshots").iterdir())
    assert snaps
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in snaps)

    r = run(runner, "import", "qa.tsv")
    assert "have: 4" in r.output
    assert "imported: 0" in r.output


def test_import_failure_exit_2(fake_tf, runner):
    Path("bad.tsv").write_text("module.x.azurerm_foo.bar\tFAIL-1\n")
    r = run(runner, "import", "bad.tsv")
    assert r.exit_code == 2
    assert Path("bad.failed.tsv").read_text() == "module.x.azurerm_foo.bar\tFAIL-1\n"


def test_import_needs_init(fake_tf, runner, tmp_path, monkeypatch):
    bare = tmp_path / "bare"
    bare.mkdir()
    monkeypatch.chdir(bare)
    Path("x.tsv").write_text("a_b.c\t1\n")
    r = run(runner, "import", "x.tsv")
    assert r.exit_code == 1
    assert "terraform init" in r.output


def test_verify_exit_codes(fake_tf, runner, monkeypatch):
    gen_azure(runner)
    for plan, code in [("plan-clean.json", 0), ("plan-review.json", 3), ("plan-stop.json", 1)]:
        fake_tf.use_plan(monkeypatch, plan)
        r = run(runner, "verify", "qa.baseline")
        assert r.exit_code == code, (plan, r.output)
    assert Path("qa.verify.log").exists()
    # temporary plan files (they contain secrets) are gone
    assert not list((fake_tf.root / "private").glob("work.*"))


def test_secret_import_never_prints_value(fake_tf, runner, monkeypatch):
    monkeypatch.setenv("DB_PW", "s3cr3t-value")
    r = run(runner, "secret", "module.pg.random_password.admin", "env:DB_PW")
    assert r.exit_code == 0, r.output
    assert "s3cr3t-value" not in r.output
    assert "module.pg.random_password.admin" in fake_tf.state_list.read_text()


def test_secret_failure_is_redacted(fake_tf, runner, monkeypatch):
    monkeypatch.setenv("DB_PW", "FAIL-s3cr3t")
    r = run(runner, "secret", "module.pg.random_password.admin", "env:DB_PW")
    assert r.exit_code == 1
    log = (fake_tf.root / "private" / "secret.err").read_text()
    assert "FAIL-s3cr3t" not in log
    assert "***" in log


def test_inject_requires_typed_yes(fake_tf, runner, monkeypatch):
    gen_azure(runner)
    fake_tf.use_plan(monkeypatch, "plan-inject.json")
    for answer in ("no\n", "y\n", "\n"):
        r = run(runner, "inject", "qa.tsv", input=answer)
        assert "Not pushed" in r.output, r.output
        assert not fake_tf.pushed.exists()
    r = run(runner, "inject", "qa.tsv", input="yes\n")
    assert r.exit_code == 0, r.output
    pushed = json.loads(fake_tf.pushed.read_text())
    assert pushed["serial"] == 6
    td = next(x for x in pushed["resources"] if x["type"] == "terraform_data")
    assert td["instances"][0]["attributes"]["id"] == "11111111-2222-3333-4444-555555555555"
    assert list((fake_tf.root / "private" / "backups").glob("state-before-inject-*"))


def test_fix_copies_planned_value(fake_tf, runner, monkeypatch, tmp_path):
    plan = {
        "resource_changes": [
            {
                "address": "module.rg.azurerm_resource_group.this",
                "change": {
                    "actions": ["update"],
                    "before": {"tags": {}},
                    "after": {"tags": {"env": "qa"}},
                },
            }
        ]
    }
    p = tmp_path / "fix-plan.json"
    p.write_text(json.dumps(plan))
    monkeypatch.setenv("FAKE_PLAN_JSON", str(p))
    r = run(runner, "fix", "module.rg.azurerm_resource_group.this", "tags", input="yes\n")
    assert r.exit_code == 0, r.output
    pushed = json.loads(fake_tf.pushed.read_text())
    assert pushed["resources"][0]["instances"][0]["attributes"]["tags"] == {"env": "qa"}


def test_diff(fake_tf, runner, monkeypatch):
    r = run(runner, "diff", "module.st.azurerm_storage_account.this")
    assert r.exit_code == 0, r.output
    assert '"key": "a"' in r.output


def test_doctor_and_profiles(fake_tf, runner):
    r = run(runner, "doctor")
    assert r.exit_code == 0, r.output
    assert "Terraform v1.11.1" in r.output
    r = run(runner, "profiles")
    assert "azure" in r.output
    assert "aws" in r.output


def test_no_command_ever_reaches_apply(fake_tf, runner, monkeypatch):
    test_import_dry_run_then_real_then_idempotent(fake_tf, runner)
    for c in fake_tf.calls():
        assert c[0] in {"import", "plan", "show", "version", "providers", "state"}
        if c[0] == "state":
            assert c[1] in {"list", "pull", "push"}
