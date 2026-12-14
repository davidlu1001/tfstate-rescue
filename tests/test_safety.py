"""The allowlist and the push gate are the product. Test them hard."""

import ast
from pathlib import Path

import pytest

from tfstate_rescue import terraform as tfmod
from tfstate_rescue.terraform import (
    BlockedCommandError,
    Confirmation,
    Terraform,
    check_allowed,
    confirm_push,
)

SRC = Path(tfmod.__file__).parent


@pytest.mark.parametrize(
    "args",
    [
        ["apply"],
        ["apply", "-auto-approve"],
        ["destroy"],
        ["state", "rm", "x"],
        ["state", "mv", "a", "b"],
        ["state", "push", "f"],
        ["state", "replace-provider"],
        ["taint", "x"],
        ["untaint", "x"],
        ["force-unlock", "1"],
        ["providers", "lock"],
        ["providers", "mirror", "d"],
        ["workspace", "delete", "w"],
        ["init"],
        ["console"],
        ["test"],
        ["refresh"],
        [],
    ],
)
def test_blocked(args):
    with pytest.raises(BlockedCommandError):
        check_allowed(args)


@pytest.mark.parametrize(
    "args",
    [
        ["import", "a", "b"],
        ["plan"],
        ["show", "-json", "p"],
        ["version"],
        ["providers", "schema", "-json"],
        ["state", "list"],
        ["state", "pull"],
    ],
)
def test_allowed(args):
    check_allowed(args)


def test_run_blocks_before_executing(fake_tf):
    with pytest.raises(BlockedCommandError):
        Terraform().run(["apply", "-auto-approve"])
    assert fake_tf.calls() == []


def test_confirmation_cannot_be_forged(tmp_path):
    with pytest.raises(BlockedCommandError):
        Confirmation(tmp_path)
    backup = tmp_path / "b.json"
    assert confirm_push("yes", backup) is None  # no backup -> no confirmation
    backup.write_text("{}")
    for typed in ("", "y", "YES", "yes please", "no"):
        assert confirm_push(typed, backup) is None
    assert isinstance(confirm_push(" yes\n", backup), Confirmation)


def test_state_push_requires_confirmation(fake_tf, tmp_path):
    with pytest.raises(BlockedCommandError):
        Terraform().state_push(tmp_path / "s.json", None)  # type: ignore[arg-type]
    assert fake_tf.calls() == []


def test_only_one_place_executes_subprocess():
    """subprocess.run is only called by Terraform._exec and the secret-store CLI helper."""
    callers = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                for sub in ast.walk(node):
                    if (
                        isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and isinstance(sub.func.value, ast.Name)
                        and sub.func.value.id == "subprocess"
                    ):
                        callers.append(f"{path.name}:{node.name}")
    assert sorted(callers) == ["secrets.py:_cli", "terraform.py:_exec"]


def test_exec_is_only_reached_through_allowlist_or_gate():
    tree = ast.parse((SRC / "terraform.py").read_text())
    users = {
        fn.name
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef)
        for sub in ast.walk(fn)
        if isinstance(sub, ast.Attribute) and sub.attr == "_exec"
    }
    assert users == {"run", "state_push", "init_scratch"}


def test_init_is_only_possible_for_a_rehearsal_scratch_directory(fake_tf, tmp_path):
    with pytest.raises(BlockedCommandError):
        check_allowed(["init"])
    with pytest.raises(BlockedCommandError):
        Terraform().init_scratch()  # no scratch data dir: this would be the real one
    assert fake_tf.calls() == []


def test_no_shell_anywhere():
    for path in SRC.rglob("*.py"):
        text = path.read_text()
        assert "shell=True" not in text, path
        assert "os.system" not in text, path
