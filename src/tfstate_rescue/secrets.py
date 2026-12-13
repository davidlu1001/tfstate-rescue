"""Read a secret value from a secret store without echoing it.

Sources:
    az-kv:<vault>/<name>            Azure Key Vault (az CLI)
    aws-sm:<secret-id>[#json-key]   AWS Secrets Manager (aws CLI)
    aws-ssm:<parameter-name>        AWS SSM Parameter Store, decrypted
    gcp-sm:<name>[@project]         Google Secret Manager (gcloud), latest version
    env:<VAR>                       environment variable
    prompt                          typed in, hidden
"""

from __future__ import annotations

import getpass
import json
import os
import shutil
import subprocess


class SecretSourceError(RuntimeError):
    pass


def _cli(args: list[str]) -> str:
    if shutil.which(args[0]) is None:
        raise SecretSourceError(f"'{args[0]}' not found in PATH")
    result = subprocess.run(
        args, capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL
    )
    if result.returncode != 0:
        raise SecretSourceError(f"{args[0]} failed: {result.stderr.strip()[-300:]}")
    return result.stdout.rstrip("\n")


def fetch(source: str) -> str:
    kind, _, ref = source.partition(":")
    if kind == "az-kv" and "/" in ref:
        vault, name = ref.split("/", 1)
        value = _cli(
            [
                "az",
                "keyvault",
                "secret",
                "show",
                "--vault-name",
                vault,
                "-n",
                name,
                "--query",
                "value",
                "-o",
                "tsv",
            ]
        )
    elif kind == "aws-sm" and ref:
        sid, _, key = ref.partition("#")
        raw = _cli(
            [
                "aws",
                "secretsmanager",
                "get-secret-value",
                "--secret-id",
                sid,
                "--query",
                "SecretString",
                "--output",
                "text",
            ]
        )
        if key:
            try:
                value = str(json.loads(raw)[key])
            except (ValueError, KeyError, TypeError) as exc:
                raise SecretSourceError(f"key {key!r} not found in secret {sid}") from exc
        else:
            value = raw
    elif kind == "aws-ssm" and ref:
        value = _cli(
            [
                "aws",
                "ssm",
                "get-parameter",
                "--with-decryption",
                "--name",
                ref,
                "--query",
                "Parameter.Value",
                "--output",
                "text",
            ]
        )
    elif kind == "gcp-sm" and ref:
        name, _, project = ref.partition("@")
        args = ["gcloud", "secrets", "versions", "access", "latest", f"--secret={name}"]
        value = _cli([*args, f"--project={project}"] if project else args)
    elif kind == "env" and ref:
        value = os.environ.get(ref, "")
    elif source == "prompt":
        value = getpass.getpass("Secret value (hidden): ")
    else:
        raise SecretSourceError(f"unknown secret source: {source!r}")
    if not value:
        raise SecretSourceError(f"secret from {source} is empty")
    return value


def redact(text: str, secret: str) -> str:
    return text.replace(secret, "***") if secret else text
