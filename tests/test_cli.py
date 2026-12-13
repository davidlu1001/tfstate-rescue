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
    assert "aws_db_instance.main\tTODO" in manual  # v5+: the state ID is not the identifier
    assert "todo: 3" in r.output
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
    assert "-no-color" in imports[0]
    assert imports[0][-3] == "--"  # so an ID starting with "-" is never read as a flag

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


def test_var_file_is_accepted_after_the_command_too(fake_tf, runner):
    gen_azure(runner)
    r = run(runner, "import", "qa.tsv", "--var-file", "qa.tfvars", "--var", "env=qa")
    assert r.exit_code == 0, r.output
    first = next(c for c in fake_tf.calls() if c[0] == "import")
    assert first[1:3] == ["-var-file=qa.tfvars", "-var=env=qa"]


def test_chdir_with_a_relative_private_dir(fake_tf, runner, monkeypatch):
    """terraform runs in --chdir, so every path handed to it must be absolute."""
    gen_azure(runner)
    monkeypatch.delenv("TFR_DIR")
    monkeypatch.chdir(fake_tf.root)
    r = run(runner, "-C", "stack", "--dir", "rel-private", "verify", "stack/qa.baseline")
    assert r.exit_code == 0, r.output
    plan = next(c for c in fake_tf.calls() if c[0] == "plan")
    out_arg = next(a for a in plan if a.startswith("-out="))
    assert out_arg.startswith(f"-out={fake_tf.root}/rel-private/")
    assert "-no-color" in plan


def test_missing_binary_is_a_clean_error(fake_tf, runner):
    r = run(runner, "--tf-bin", "no-such-terraform", "import", "x.tsv")
    assert r.exit_code != 0  # x.tsv does not exist: usage error before anything runs
    Path("x.tsv").write_text("a_b.c\t1\n")
    r = run(runner, "--tf-bin", "no-such-terraform", "import", "x.tsv")
    assert r.exit_code == 1
    assert "not found in PATH" in r.output
    assert "Traceback" not in r.output
    r = run(runner, "--tf-bin", "no-such-terraform", "doctor")
    assert r.exit_code == 1
    assert "not usable" in r.output


def _fix_plan(tmp_path, monkeypatch, change):
    plan = {
        "resource_changes": [{"address": "module.rg.azurerm_resource_group.this", "change": change}]
    }
    p = tmp_path / "fix-plan.json"
    p.write_text(json.dumps(plan))
    monkeypatch.setenv("FAKE_PLAN_JSON", str(p))


def test_fix_refuses_keys_that_are_not_planned(fake_tf, runner, monkeypatch, tmp_path):
    """A typo must never reach the state: an unknown attribute makes it unreadable."""
    _fix_plan(
        tmp_path,
        monkeypatch,
        {
            "actions": ["update"],
            "before": {"tags": {}},
            "after": {"tags": {"env": "qa"}},
            "after_unknown": {"fqdn": True},
        },
    )
    r = run(runner, "fix", "module.rg.azurerm_resource_group.this", "tags", "tgas", input="yes\n")
    assert r.exit_code == 1
    assert "tgas (no such attribute)" in r.output
    r = run(runner, "fix", "module.rg.azurerm_resource_group.this", "fqdn", input="yes\n")
    assert r.exit_code == 1
    assert "fqdn (known only after apply)" in r.output
    assert not fake_tf.pushed.exists()


def test_fix_can_set_an_explicit_null(fake_tf, runner, monkeypatch, tmp_path):
    _fix_plan(
        tmp_path,
        monkeypatch,
        {
            "actions": ["update"],
            "before": {"tags": {}},
            "after": {"tags": None},
        },
    )
    r = run(runner, "fix", "module.rg.azurerm_resource_group.this", "tags", input="yes\n")
    assert r.exit_code == 0, r.output
    pushed = json.loads(fake_tf.pushed.read_text())
    assert pushed["resources"][0]["instances"][0]["attributes"]["tags"] is None


def test_push_is_refused_when_state_moved_during_review(fake_tf, runner, monkeypatch, tmp_path):
    _fix_plan(
        tmp_path,
        monkeypatch,
        {
            "actions": ["update"],
            "before": {"tags": {}},
            "after": {"tags": {"env": "qa"}},
        },
    )
    pulls = tmp_path / "pulls"
    pulls.write_text("0")
    monkeypatch.setenv("FAKE_BUMP_SERIAL_AFTER", str(pulls))  # 2nd pull returns a newer state
    r = run(runner, "fix", "module.rg.azurerm_resource_group.this", "tags", input="yes\n")
    assert r.exit_code == 1
    assert "state changed while you were reviewing" in r.output
    assert not fake_tf.pushed.exists()


def test_inject_is_resumable_when_inputs_are_not_known_yet(fake_tf, runner, monkeypatch):
    Path("t.tsv").write_text("random_pet.name\tsunny-cat\nnull_resource.boot\t42\n")
    fake_tf.use_plan(monkeypatch, "plan-inject-blocked.json")
    r = run(runner, "inject", "t.tsv", input="yes\n")
    assert r.exit_code == 3, r.output  # one pushed, one still waiting
    assert "WAIT" in r.output
    assert "1 resource(s) left - run inject again" in r.output
    pushed = json.loads(fake_tf.pushed.read_text())
    assert [x["type"] for x in pushed["resources"]][1:] == ["random_pet"]
    assert pushed["resources"][1]["instances"][0]["attributes"]["id"] == "sunny-cat"

    # everything already in state -> nothing to do, exit 0, no plan
    fake_tf.state_list.write_text("random_pet.name\nnull_resource.boot\n")
    before = len(fake_tf.calls())
    r = run(runner, "inject", "t.tsv")
    assert r.exit_code == 0, r.output
    assert "nothing left to inject" in r.output
    assert not any(c[0] == "plan" for c in fake_tf.calls()[before:])


def test_inject_into_an_empty_state_is_refused(fake_tf, runner, monkeypatch):
    Path("t.tsv").write_text("random_pet.name\tsunny-cat\n")
    fake_tf.state_json.write_text("")
    r = run(runner, "inject", "t.tsv", input="yes\n")
    assert r.exit_code == 1
    assert "state is empty" in r.output


def test_snapshot_failure_does_not_abort_imports(fake_tf, runner, monkeypatch):
    gen_azure(runner)
    fake_tf.state_json.write_text("{not json")
    r = run(runner, "import", "qa.tsv")
    assert r.exit_code == 0, r.output
    assert "imported: 4" in r.output
    assert "could not snapshot" in r.output


def test_verify_mentions_outputs_missing_from_the_rebuilt_state(
    fake_tf, runner, monkeypatch, tmp_path
):
    gen_azure(runner)
    plan = json.loads((FIXTURES / "plan-clean.json").read_text())
    plan["output_changes"] = {"fqdn": {"actions": ["create"]}}
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(plan))
    monkeypatch.setenv("FAKE_PLAN_JSON", str(p))
    r = run(runner, "verify", "qa.baseline")
    assert r.exit_code == 0, r.output
    assert "1 root output(s)" in r.output


def test_unknown_profile_is_a_clean_error(runner):
    r = run(runner, "profiles", "--show", "nope")
    assert r.exit_code == 1
    assert "unknown profile" in r.output


# --------------------------------------------------------------- hints / privacy
def test_gen_files_are_private_and_point_to_the_next_step(fake_tf, runner):
    r = gen_azure(runner)
    for name in ("qa.tsv", "qa.baseline"):
        assert stat.S_IMODE(Path(name).stat().st_mode) == 0o600
    assert "next: tfstate-rescue preview qa.tsv" in r.output


def test_import_tells_you_what_is_left(fake_tf, runner):
    gen_azure(runner)
    r = run(runner, "import", "qa.tsv", "--dry-run")
    assert "dry run: nothing was written and no ID was checked" in r.output
    r = run(runner, "import", "qa.tsv")
    assert "tfstate-rescue secret 'module.pg.random_password.admin' <source>" in r.output
    assert "tfstate-rescue verify qa.baseline" in r.output
    assert "tfstate-rescue inject qa.tsv" in r.output


def test_verify_stop_reasons_say_what_to_do(fake_tf, runner, monkeypatch):
    gen_azure(runner)
    fake_tf.use_plan(monkeypatch, "plan-stop.json")
    r = run(runner, "verify", "qa.baseline")
    assert r.exit_code == 1
    flat = " ".join(r.output.split())
    assert "would be REPLACED" in flat
    assert "next: tfstate-rescue diff 'module.vpc.aws_vpc.this'" in r.output


def test_diff_suggests_fix_on_stderr_only(fake_tf, runner):
    r = run(runner, "diff", "module.st.azurerm_storage_account.this")
    assert json.loads(r.stdout)["changed"] == [{"key": "a", "before": 1, "after": 2}]
    assert "tfstate-rescue fix 'module.st.azurerm_storage_account.this' a" in r.stderr


# ----------------------------------------------------------------------- preview
def test_preview_plans_import_blocks_and_writes_nothing(fake_tf, runner, monkeypatch, tmp_path):
    gen_azure(runner)
    seen = tmp_path / "seen-imports.tf"
    monkeypatch.setenv("FAKE_SEEN_IMPORTS", str(seen))
    fake_tf.use_plan(monkeypatch, "plan-preview.json")
    r = run(runner, "preview", "qa.tsv")
    assert r.exit_code == 3, r.output  # the node pool needs attention after the import
    assert "3 of 4 import cleanly. Nothing was written." in r.output
    # (the storage account update is in qa.baseline, so it counts as clean)
    blocks = seen.read_text()
    assert blocks.count("import {") == 4
    assert 'to = module.aks.azurerm_kubernetes_cluster_node_pool.this["user1"]' in blocks
    assert "random_password" not in blocks  # a secret never goes into a file
    assert not Path("tfstate_rescue_preview_imports.tf").exists()
    calls = [c[0] for c in fake_tf.calls()]
    assert "import" not in calls
    assert not fake_tf.pushed.exists()


def test_preview_cleans_up_when_the_plan_fails(fake_tf, runner, monkeypatch):
    gen_azure(runner)
    monkeypatch.setenv("FAKE_PLAN_JSON", "/nonexistent/plan.json")  # makes `show` fail
    r = run(runner, "preview", "qa.tsv")
    assert r.exit_code == 1
    assert not Path("tfstate_rescue_preview_imports.tf").exists()


def test_preview_refuses_a_leftover_file(fake_tf, runner):
    gen_azure(runner)
    Path("tfstate_rescue_preview_imports.tf").write_text("# stale\n")
    r = run(runner, "preview", "qa.tsv")
    assert r.exit_code == 1
    assert "left over from an interrupted preview" in " ".join(r.output.split())
    assert (
        Path("tfstate_rescue_preview_imports.tf").read_text() == "# stale\n"
    )  # not ours to delete


# ----------------------------------------------------------------------- restore
def _saved(fake_tf, name: str, **changes) -> Path:
    state = json.loads((FIXTURES / "state-min.json").read_text())
    state.update(changes)
    folder = fake_tf.root / "private" / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(json.dumps(state))
    return path


def test_restore_lists_and_pushes_back_through_the_gate(fake_tf, runner):
    old = _saved(fake_tf, "state-before-fix-1.json", serial=3, outputs={"marker": {"value": 1}})
    r = run(runner, "restore")
    assert r.exit_code == 0, r.output
    assert "1 saved state(s)" in r.output

    r = run(runner, "restore", str(old), input="no\n")
    assert "Not pushed" in r.output
    assert not fake_tf.pushed.exists()

    r = run(runner, "restore", str(old), input="yes\n")
    assert r.exit_code == 0, r.output
    pushed = json.loads(fake_tf.pushed.read_text())
    assert pushed["outputs"] == {"marker": {"value": 1}}
    assert pushed["serial"] == 6  # moves forward from the current 5, never back to 3


def test_restore_refuses_other_states_and_empty_files(fake_tf, runner):
    other = _saved(fake_tf, "other.json", lineage="ffffffff-0000-0000-0000-000000000000")
    r = run(runner, "restore", str(other), input="yes\n")
    assert r.exit_code == 1
    assert "different state" in r.output
    empty = fake_tf.root / "private" / "backups" / "empty.json"
    empty.write_text("{}")
    r = run(runner, "restore", str(empty), input="yes\n")
    assert r.exit_code == 1
    assert "holds no state" in r.output
    assert not fake_tf.pushed.exists()


# ------------------------------------------------------------------------ report
def test_report_is_a_record_of_what_was_written(fake_tf, runner, monkeypatch, tmp_path):
    gen_azure(runner)
    run(runner, "import", "qa.tsv")
    monkeypatch.setenv("DB_PW", "s3cr3t-value")
    run(runner, "secret", "module.pg.random_password.admin", "env:DB_PW")
    _fix_plan(
        tmp_path,
        monkeypatch,
        {
            "actions": ["update"],
            "before": {"tags": {}},
            "after": {"tags": {"env": "qa"}},
        },
    )
    run(runner, "fix", "module.rg.azurerm_resource_group.this", "tags", input="yes\n")
    fake_tf.use_plan(monkeypatch, "plan-clean.json")
    run(runner, "verify", "qa.baseline")

    r = run(runner, "report")
    assert r.exit_code == 0, r.output
    md = r.stdout
    assert md.startswith("# Terraform state rescue report")
    assert "| Imported | 4 |" in md
    assert "| Secret imports | 1 |" in md
    assert "`module.kv.azurerm_key_vault.this`" in md
    assert "| `module.rg.azurerm_resource_group.this` | tags |" in md
    assert "Last verify: **OK**" in md
    assert "s3cr3t-value" not in md
    journal = fake_tf.root / "private" / "journal.jsonl"
    assert "s3cr3t-value" not in journal.read_text()
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600


def test_report_without_history_is_a_clean_error(fake_tf, runner):
    r = run(runner, "report")
    assert r.exit_code == 1
    assert "nothing recorded" in r.output
