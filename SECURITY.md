# Security

## Reporting a vulnerability

Please report security issues privately through
[GitHub Security Advisories](https://github.com/davidlu1001/tfstate-rescue/security/advisories/new),
not in public issues. A safety bypass (any path that runs a Terraform command outside
the allowlist, pushes state without a typed confirmation, or prints a secret) is
treated as a vulnerability.

## Handling state files

Terraform state and plan files contain secrets (database passwords, kubeconfigs,
access keys). When you use this tool or report a problem:

- Never attach real state, plan files or unredacted logs to an issue.
- Keep `~/.tfstate-rescue` (snapshots and backups) private; delete it once the
  rebuilt state is safely in your backend.
- Rotate any credential that was exported in your shell for the rescue if it was
  shared more widely than usual.

## Running it safely

- Give the rescue credentials that can read but not write. `import` and `plan` do not
  need more, and then nothing in the session can change your cloud.
- Install a fixed version (`...@<tag-or-commit>`), not the latest commit.
- The journal behind `tfstate-rescue report` records addresses, import IDs and attribute
  names. It never records secret values, but it is still your infrastructure inventory:
  it lives in the same private directory and should be deleted with it.
