import sys

import pytest

from tfstate_rescue.secrets import SecretSourceError, fetch, redact


def _shim(fake_tf, name: str, stdout: str, code: int = 0) -> None:
    path = fake_tf.root / "bin" / name
    path.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.write({stdout!r})\nsys.exit({code})\n"
    )
    path.chmod(0o755)


def test_env(monkeypatch):
    monkeypatch.setenv("PW", "abc")
    assert fetch("env:PW") == "abc"


def test_empty_and_unknown(monkeypatch):
    monkeypatch.setenv("PW", "")
    with pytest.raises(SecretSourceError, match="empty"):
        fetch("env:PW")
    with pytest.raises(SecretSourceError, match="unknown"):
        fetch("vault:x")


def test_azure_key_vault(fake_tf):
    _shim(fake_tf, "az", "kv-value\n")
    assert fetch("az-kv:kv-demo/db-admin") == "kv-value"


def test_aws_secrets_manager_json_key(fake_tf):
    _shim(fake_tf, "aws", '{"password": "p@ss", "user": "admin"}\n')
    assert fetch("aws-sm:prod/db#password") == "p@ss"
    with pytest.raises(SecretSourceError, match="not found"):
        fetch("aws-sm:prod/db#nope")


def test_cli_failure_and_missing_cli(fake_tf, monkeypatch):
    _shim(fake_tf, "aws", "", code=255)
    with pytest.raises(SecretSourceError, match="aws failed"):
        fetch("aws-ssm:/prod/db")
    monkeypatch.setenv("PATH", str(fake_tf.root / "bin"))
    with pytest.raises(SecretSourceError, match="not found in PATH"):
        fetch("gcp-sm:db@proj")


def test_redact():
    assert redact("id=s3cr3t failed", "s3cr3t") == "id=*** failed"
    assert redact("x", "") == "x"
