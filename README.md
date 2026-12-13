# tfstate-rescue

[![CI](https://github.com/davidlu1001/tfstate-rescue/actions/workflows/ci.yml/badge.svg)](https://github.com/davidlu1001/tfstate-rescue/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)

**Your Terraform state is gone. Your infrastructure is not. Rebuild the state - without touching production.**

`tfstate-rescue` rebuilds a lost or corrupted Terraform/OpenTofu state by importing the
resources that already exist, mapped onto **the code you already have**: your modules,
your `for_each` keys, your addresses. Then it checks the result against the plan you had
before the incident, so you know whether an `apply` is safe.

It is **read-only towards your cloud by construction**: `apply` and `destroy` cannot be
executed, and the only direct state write needs a backup plus a human typing `yes`.

> **Where this comes from.** Four local state files (two environments, a general stack
> and an AKS stack, ~150 resources) were wiped from a CI agent and rebuilt with zero
> changes to cloud resources. That rescue was done with shell scripts; the method and the
> Azure rules in this tool come from it. Write-up: [davidlu1001.me](https://davidlu1001.me)
>
> **How far to trust it.** This Python tool is the rewrite of those scripts and is young.
> CI runs a complete rescue against real Terraform and OpenTofu binaries on every commit
> (local providers, no cloud). It has not yet been through a cloud incident of its own,
> so start with `--dry-run` and read every `REVIEW` line.

---

## Why not aztfexport / terraformer / import blocks?

Those tools **generate new code** from your cloud. Great for adopting unmanaged
resources - wrong tool when you already have working code and only lost the state:
generated code doesn't match your module structure, so you'd be rewriting your repo
in the middle of an incident.

| | generators (aztfexport, terraformer, `-generate-config-out`) | **tfstate-rescue** |
|---|---|---|
| Goal | new HCL + state for unmanaged resources | state for **your existing** HCL |
| Module / `for_each` addresses | invented | taken from your last plan or apply log |
| Resources without import (`terraform_data`, `null_resource`, `azapi_update_resource`) | skipped | rebuilt in state from the plan |
| Secrets as import IDs (`random_password`) | - | read from Key Vault / Secrets Manager, never printed |
| Is it safe to apply? | you read the plan | `verify` against the plan you had **before** the incident |

## The safety model (this is the product)

| Layer | Guarantee |
|---|---|
| **Allowlist** | The only Terraform commands that can run: `import`, `plan`, `show`, `version`, `providers schema`, `state list`, `state pull`. `apply`, `destroy`, `state rm/mv`, `taint`, `force-unlock` ... are rejected before a process starts. |
| **Push gate** | `state push` needs a confirmation object that only exists after a backup was written **and** the operator typed exactly `yes`. There is no `--yes` flag. If the state changed while you were reading the diff, nothing is pushed. |
| **One exec path** | Terraform is executed in exactly one function, always as an argument list, never via a shell. Enforced by AST tests in CI. |
| **No guessing** | `inject` refuses a resource whose planned values are not all known, and `fix` refuses attributes that are not in the plan - a wrong write is worse than no write. |
| **Secrets** | Secret values are never printed; diffs mask secret attributes; errors are redacted. |
| **Private files** | Snapshots, backups and temporary plan files (which contain secrets) live in `~/.tfstate-rescue` with `0700/0600`; temp plans are deleted after use. |
| **Verify, don't trust** | A rebuilt state is only "clean" when a fresh plan shows nothing but the changes the **old** plan already wanted. |

Importing still writes your state - that is the point. Run it with pipelines frozen.

## Install

```bash
uv tool install git+https://github.com/davidlu1001/tfstate-rescue     # recommended
# or: pipx install git+https://github.com/davidlu1001/tfstate-rescue
# one-off: uvx --from git+https://github.com/davidlu1001/tfstate-rescue tfstate-rescue --help
```

Needs Python 3.11+ (uv can fetch one for you, no root needed) and `terraform` or `tofu`
on `PATH`. **Air-gapped CI agent?** On a connected machine run `uv build`, then
`pip download dist/tfstate_rescue-*.whl -d wheels/` to collect the wheel and its
dependencies; copy `wheels/` over and `pip install --no-index --find-links wheels/
tfstate-rescue` into any Python 3.11+ (same OS and Python version as the download).

## Rescue in 8 steps

```bash
# 0. Freeze every pipeline that can plan/apply this stack.
# 1. Check out the SAME commit that was last applied. Init with the SAME backend config.
terraform init
tfstate-rescue doctor

# 2. Find the last plan or apply log from before the incident (CI run history) and parse it.
tfstate-rescue gen last-run.log prod
#    -> prod.tsv (address -> ID), prod.baseline (changes that were still pending),
#       prod.manual.tsv (only if some IDs must be supplied by you)

# 3. Import. Dry run first; the real run is idempotent and resumable.
tfstate-rescue import prod.tsv --var-file prod.tfvars --dry-run
tfstate-rescue import prod.tsv --var-file prod.tfvars

# 4. Resources whose import ID is a secret
tfstate-rescue secret module.db.random_password.admin az-kv:kv-app-prod/db-admin-password

# 5. See what is left. Expect STOP/REVIEW lines here - they are the to-do list.
tfstate-rescue verify prod.baseline --var-file prod.tfvars

# 6. Attributes import cannot read back: look, then copy the planned value into state
tfstate-rescue diff 'module.db.random_password.admin' --var-file prod.tfvars
tfstate-rescue fix  'module.db.random_password.admin' override_special --var-file prod.tfvars

# 7. Resources that cannot be imported. Run until it says "nothing left to inject".
tfstate-rescue inject prod.tsv --var-file prod.tfvars

# 8. Prove it: exit 0 PASS / 3 REVIEW / 1 STOP
tfstate-rescue verify prod.baseline --var-file prod.tfvars
#    Then back up the state, run the normal pipeline plan, unfreeze - and move to a
#    remote backend.
```

`--var-file` / `--var` can go before or after the command name.

### Where the log comes from

Any `plan` or `apply` output for the stack: Azure DevOps, GitHub Actions, GitLab,
Atlantis, Terraform Cloud run logs, or your terminal scroll-back.

- Each managed resource prints `<address>: Refreshing state... [id=<id>]`.
- An apply log also gives the IDs of what that run created (`Creation complete ...
  [id=<id>]`) and drops what it destroyed.
- The plan section becomes the baseline. Changes the same log then applied are no
  longer pending, so they are left out.

ANSI colours, CRLF, a BOM and CI timestamps are handled. No log at all? Write `prod.tsv`
yourself (`address<TAB>id`, one per line) and an empty `prod.baseline` - everything else
still works.

## Commands

| Command | Writes | What it does |
|---|---|---|
| `gen <log> <prefix>` | files in the current dir | log -> `<prefix>.tsv`, `.baseline`, `.manual.tsv` |
| `import <tsv> [--dry-run]` | state, via `terraform import` | imports each line; skips what needs other handling; private snapshot after each import; failures -> `<tsv>.failed.tsv`, exit 2 |
| `secret <address> <source>` | state, via `terraform import` | import ID read from `az-kv:`, `aws-sm:` (`#json-key`), `aws-ssm:`, `gcp-sm:`, `env:`, `prompt` |
| `inject <tsv>` | state, gated push | rebuilds non-importable resources from a targeted plan + their original IDs; resumable, exit 3 while some still wait for a dependency |
| `verify <baseline>` | `<prefix>.verify.log` | read-only plan + rules; exit `0` clean, `3` review, `1` stop |
| `diff <address>` | nothing | changed attributes for one resource; secret values withheld |
| `fix <address> <key>...` | state, gated push | copies planned values of provider-only attributes into state |
| `doctor` / `profiles` | nothing | tool chain, backend, credential variables / built-in rules |

Global options: `-C/--chdir`, `--tf-bin tofu`, `--profile`, `--profile-file`,
`--critical`, `--state-only`, `--skip` (globs), `--dir`.

### verify rules

| Planned action | Result |
|---|---|
| any `delete` / replace | **STOP** |
| any action on a critical type (databases, key vaults, KMS, clusters, `random_password` ...) | **STOP** - or REVIEW if it's an update the old plan also had |
| `create` of a state-only type (`azurecaf_name`, `time_sleep` ...) | ok |
| `create` of an injectable type | REVIEW - run `inject` |
| `create` the old plan also wanted (the resource never existed) | REVIEW - confirm it really doesn't exist |
| any other `create` | **STOP** - import missing or failed |
| `update` that the old plan also had | ok |
| `update` the old plan did not have | REVIEW - run `diff` |

### Attributes import cannot read back (use `fix`)

Provider-side settings that don't exist in the cloud API, e.g. `random_password` /
`random_string` parameters, `create_mode` and `administrator_password` on databases,
`schema_validation_enabled` on azapi, `temporary_name_for_rotation` and `storage_profile`
on AKS. They usually show up in `verify` as a replacement. `diff` lists them; `fix` copies
the value your code plans into state, after a backup, a masked diff and your `yes`.
`fix` only takes attributes that are in the plan with a known value.

## Profiles

Rules per resource type live in small TOML files and are auto-detected from
`.terraform.lock.hcl` and the resource types in your log.

| Profile | Status |
|---|---|
| `common` | built-ins and utility providers (terraform, null, random, time, tls, local, helm, kubernetes). Exercised by the CI rescue against real binaries. |
| `azure` | azurerm 4.x + azapi 2.x + Azure Verified Modules. Rules come from the incident above. |
| `aws` | **early**: lists the types whose import ID differs from the state ID, with formats taken from the provider docs. Not yet used in a real rescue - reports welcome. |

Add your own with `--profile-file my.toml`:

```toml
name = "acme"
critical = ["google_sql_*", "google_kms_crypto_key"]
state_only = ["acme_naming"]
[import_ids]
google_project_iam_member = "<project> <role> <member>"
```

## Limitations

- **Outputs are not rebuilt.** The next `apply` writes them back without touching any
  resource; until then, stacks that read them through `terraform_remote_state` see nothing.
- **Sensitivity marks.** Right after an import Terraform may plan an in-place update that
  changes no value, only which attributes are marked sensitive. `diff` reports these as
  `sensitivity_only`; the next apply settles them without a cloud change.
- **Secret import IDs are process arguments.** `terraform import ADDRESS ID` is the only
  CLI form, so for the moment of the import the value is visible in the process list to
  other users of the same machine.
- `plan` evaluates data sources; an `external` data source runs a local program.
- `inject` writes the default provider configuration; aliased providers need a manual edit.
- `verify` matches addresses and actions; read the plan log once for attribute details.
- Linux and macOS. CI covers the current Terraform and OpenTofu releases with local
  providers; cloud providers are covered by rules, not by CI.

## Prevent the next one

Remote backend with versioning and soft delete, state locking, and plan logs kept
longer than your incident response window. `tfstate-rescue doctor` warns on local backends.

## Contributing

```bash
uv sync && uv run pytest && uv run ruff check . && uv run ruff format --check .
TFR_REAL_TF=terraform uv run pytest tests/test_integration.py   # full rescue, real binary
```

New profiles and real-world reports (sanitised logs, import ID formats) are the most
valuable contributions. See [SECURITY.md](SECURITY.md) - never attach real state files.

## License

[MIT](LICENSE) (c) David Lu
