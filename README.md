# tfstate-rescue

[![CI](https://github.com/davidlu1001/tfstate-rescue/actions/workflows/ci.yml/badge.svg)](https://github.com/davidlu1001/tfstate-rescue/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)

**Your Terraform state is gone. Your infrastructure is not. Rebuild the state - without touching production.**

`tfstate-rescue` rebuilds a lost or corrupted Terraform/OpenTofu state by importing the
resources that already exist, mapped onto **the code you already have**: your modules,
your `for_each` keys, your addresses. Then it proves the result is safe before anyone
is allowed to run `apply`.

It is **read-only towards your cloud by construction**: `apply` and `destroy` cannot be
executed, and the only state write needs a backup plus a human typing `yes`.

> Built after a real incident: four local state files (two environments, a general stack
> and an AKS stack, ~150 resources) wiped from a CI agent. All four were rebuilt with
> zero changes to cloud resources. Write-up: [davidlu1001.me](https://davidlu1001.me)

---

## Why not aztfexport / terraformer / import blocks?

Those tools **generate new code** from your cloud. Great for adopting unmanaged
resources - wrong tool when you already have working code and only lost the state:
generated code doesn't match your module structure, so you'd be rewriting your repo
in the middle of an incident.

| | generators (aztfexport, terraformer, `-generate-config-out`) | **tfstate-rescue** |
|---|---|---|
| Goal | new HCL + state for unmanaged resources | state for **your existing** HCL |
| Module / `for_each` addresses | invented | taken from your last plan log |
| Non-importable resources (`terraform_data`, `azapi_update_resource`) | skipped | rebuilt in state from the plan |
| Secrets as import IDs (`random_password`) | - | read from Key Vault / Secrets Manager, never printed |
| Proof it's safe | - | `verify` against the plan you had **before** the incident |

## The safety model (this is the product)

| Layer | Guarantee |
|---|---|
| **Allowlist** | The only Terraform commands that can run: `import`, `plan`, `show`, `version`, `providers schema`, `state list`, `state pull`. `apply`, `destroy`, `state rm/mv`, `taint`, `force-unlock` ... are rejected before a process starts. |
| **Push gate** | `state push` needs a `Confirmation` object that only exists after a backup was written **and** the operator typed exactly `yes`. There is no `--yes` flag. |
| **One exec path** | Terraform is executed in exactly one function, always as an argument list, never via a shell. Enforced by AST tests in CI. |
| **Secrets** | Secret values are never printed; diffs mask secret attributes; errors are redacted. |
| **Private files** | Snapshots, backups and temporary plan files (which contain secrets) live in `~/.tfstate-rescue` with `0700/0600`; temp plans are deleted after use. |
| **Verify, don't trust** | A rebuilt state is only "clean" when a fresh plan shows nothing but the changes the **old** plan already wanted. |

Importing still writes your state - that is the point. Run it with pipelines frozen,
and read every `REVIEW` line.

## Install

```bash
uv tool install git+https://github.com/davidlu1001/tfstate-rescue     # recommended
# or: pipx install git+https://github.com/davidlu1001/tfstate-rescue
# one-off: uvx --from git+https://github.com/davidlu1001/tfstate-rescue tfstate-rescue --help
```

Needs Python 3.11+ (uv fetches it for you, also on RHEL 8 without root) and `terraform`
or `tofu` on `PATH`. **Air-gapped CI agent?** `uv build` on a laptop, copy the wheel,
`pip install tfstate_rescue-*.whl` into any Python 3.11+.

## Rescue in 8 steps

```bash
# 0. Freeze every pipeline that can plan/apply this stack.
# 1. Check out the SAME commit that was last applied. Init with the SAME backend config.
terraform init
tfstate-rescue doctor

# 2. Find the last plan/apply log from before the incident (CI run history) and parse it.
tfstate-rescue gen last-plan.log prod
#    -> prod.tsv (address -> ID), prod.baseline (changes already pending),
#       prod.manual.tsv (only if some IDs must be supplied by you)

# 3. Import. Dry run first; the real run is idempotent and resumable.
tfstate-rescue --var-file prod.tfvars import --dry-run prod.tsv
tfstate-rescue --var-file prod.tfvars import prod.tsv

# 4. Resources whose import ID is a secret
tfstate-rescue secret module.db.random_password.admin az-kv:kv-app-prod/db-admin-password

# 5. Resources that cannot be imported (terraform_data, null_resource, azapi_update_resource)
tfstate-rescue --var-file prod.tfvars inject prod.tsv

# 6. Prove it
tfstate-rescue --var-file prod.tfvars verify prod.baseline    # exit 0 PASS / 3 REVIEW / 1 STOP

# 7. Explain and fix attribute-level drift that import cannot read back
tfstate-rescue --var-file prod.tfvars diff 'module.aks.azurerm_kubernetes_cluster.this'
tfstate-rescue --var-file prod.tfvars fix  'module.aks.azurerm_kubernetes_cluster.this' storage_profile

# 8. Back up the state, run the normal pipeline plan, unfreeze. Then move to a remote backend.
```

### Where the log comes from

Any `plan` or `apply` output that refreshed the stack: Azure DevOps, GitHub Actions,
GitLab, Atlantis, Terraform Cloud run logs, or your terminal scroll-back. Each managed
resource prints `<address>: Refreshing state... [id=<id>]`; the plan section becomes the
baseline. ANSI colours, CRLF and CI timestamps are handled. No log? Write `prod.tsv`
yourself (`address<TAB>id`) - everything else still works.

## Commands

| Command | Touches | What it does |
|---|---|---|
| `gen <log> <prefix>` | nothing | log -> `<prefix>.tsv`, `.baseline`, `.manual.tsv` |
| `import <tsv> [--dry-run]` | state (import) | imports each line; skips what needs other handling; snapshot after each import; failures -> `<tsv>.failed.tsv`, exit 2 |
| `secret <address> <source>` | state (import) | import ID read from `az-kv:`, `aws-sm:` (`#json-key`), `aws-ssm:`, `gcp-sm:`, `env:`, `prompt` |
| `inject <tsv>` | state (gated push) | builds non-importable resources from a targeted plan + original IDs |
| `verify <baseline>` | nothing | read-only plan + rules; exit `0` clean, `3` review, `1` stop |
| `diff <address>` | nothing | changed attributes for one resource; secret values withheld |
| `fix <address> <key>...` | state (gated push) | copies planned values of provider-only attributes into state |
| `doctor` / `profiles` | nothing | tool chain, backend, credentials / built-in rules |

Global options: `--var-file`, `--var`, `-C/--chdir`, `--tf-bin tofu`, `--profile`,
`--profile-file`, `--critical`, `--state-only`, `--skip` (globs), `--dir`.

### verify rules

| Planned action | Result |
|---|---|
| any `delete` / replace | **STOP** |
| any action on a critical type (databases, key vaults, KMS, clusters, `random_password` ...) | **STOP** - or REVIEW if it's an update the old plan also had |
| `create` of a state-only type (`azurecaf_name`, `time_sleep` ...) | ok |
| `create` of an injectable type | REVIEW - run `inject` |
| any other `create` | **STOP** - import missing or failed |
| `update` that the old plan also had | ok |
| `update` the old plan did not have | REVIEW - run `diff` |

### Attributes import cannot read back (use `fix`)

Provider-side settings that don't exist in the cloud API, e.g. `random_password` /
`random_string` parameters, `create_mode` and `administrator_password` on databases,
`schema_validation_enabled` on azapi, `temporary_name_for_rotation` and `storage_profile`
on AKS. `diff` shows them; `fix` copies the value your code plans into state, after a
backup, a masked diff and your `yes`.

## Profiles

Rules per resource type live in small TOML files and are auto-detected from
`.terraform.lock.hcl` and the resource types in your log.

| Profile | Status |
|---|---|
| `common` | built-ins and utility providers (terraform, null, random, time, tls, local, helm, kubernetes) |
| `azure` | **battle-tested**: azurerm 4.x + azapi 2.x + Azure Verified Modules |
| `aws` | **early**: follows the provider docs, lists types whose import ID differs from the state ID - reports welcome |

Add your own with `--profile-file my.toml`:

```toml
name = "acme"
critical = ["google_sql_*", "google_kms_crypto_key"]
state_only = ["acme_naming"]
[import_ids]
google_project_iam_member = "<project> <role> <member>"
```

## Limitations

- `plan` evaluates data sources; an `external` data source runs a local program.
- `inject` writes the default provider configuration; aliased providers need a manual edit.
- `verify` matches addresses and actions; read the plan log once for attribute details.
- Used in production with Terraform 1.11 on RHEL 8. CI runs on Linux and macOS against a fake
  `terraform` binary. OpenTofu via `--tf-bin tofu` (same CLI contract, less field-tested).

## Prevent the next one

Remote backend with versioning and soft delete, state locking, and plan logs kept
longer than your incident response window. `tfstate-rescue doctor` warns on local backends.

## Contributing

```bash
uv sync && uv run pytest && uv run ruff check . && uv run ruff format --check .
```

New profiles and real-world reports (sanitised logs, import ID formats) are the most
valuable contributions. See [SECURITY.md](SECURITY.md) - never attach real state files.

## License

[MIT](LICENSE) (c) David Lu
