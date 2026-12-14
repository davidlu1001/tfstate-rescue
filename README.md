# tfstate-rescue

[![CI](https://github.com/davidlu1001/tfstate-rescue/actions/workflows/ci.yml/badge.svg)](https://github.com/davidlu1001/tfstate-rescue/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)

**Recover a lost, deleted or corrupted Terraform state file - without recreating or
changing your infrastructure.**

`tfstate-rescue` is a command-line tool for Terraform and OpenTofu. When
`terraform.tfstate` is gone and there is no backup, it rebuilds the state by importing
the resources that still exist, onto **the code you already have** (your modules, your
`for_each` keys, your addresses), and then checks the result against the plan you had
before the incident.

It is read-only towards your cloud by construction: it cannot run `apply` or `destroy`,
and every direct write to the state needs a backup plus a person typing `yes`.

## Is this your situation?

- `terraform plan` suddenly says `Plan: 152 to add, 0 to change, 0 to destroy` for
  infrastructure that is already running.
- An apply failed with `A resource with the ID "..." already exists - to be managed via
  Terraform this resource needs to be imported into the State` (Azure) or
  `EntityAlreadyExists` / `BucketAlreadyOwnedByYou` (AWS).
- `terraform state list` prints `No state file was found!`
- Someone deleted the state file, the CI workspace or the storage container, and the
  backend has no older version.

**Do not run `apply`.** Your resources are fine; only Terraform's record of them is
missing. You have three ways back:

1. **Restore a previous version** of the state from your backend (S3 versioning, Azure
   blob versioning or soft delete, Terraform Cloud state versions, a local
   `terraform.tfstate.backup`). If you can, do this. It is faster and safer than anything else.
2. **Run `terraform import` by hand** for every resource: find each ID, type each address,
   then explain every difference in the plan. This works; for 100+ resources it takes days.
3. **Use this tool**, which automates option 2 from your last CI log and tells you when
   the rebuilt state is safe to apply.

## Try it in two minutes, without a cloud account

The demo builds a small stack with local providers, deletes its state, and rebuilds it.
It needs `terraform` (or `tofu`) and this tool on your `PATH`.

```bash
uv tool install git+https://github.com/davidlu1001/tfstate-rescue
git clone https://github.com/davidlu1001/tfstate-rescue && cd tfstate-rescue
examples/local-demo/run.sh            # TF_BIN=tofu examples/local-demo/run.sh for OpenTofu
```

It ends with a real `terraform apply` that reports `0 added, 0 changed, 0 destroyed`.
CI runs this exact script against the current Terraform and OpenTofu releases on every
commit. Or just look at what the first step does with a real-looking CI log:

```bash
tfstate-rescue gen examples/sample-logs/azure-devops-plan.log demo
```

## Install

```bash
uv tool install git+https://github.com/davidlu1001/tfstate-rescue     # recommended
pipx install git+https://github.com/davidlu1001/tfstate-rescue        # or with pipx
```

Needs Python 3.11+ (uv can fetch one, no root needed) and `terraform` or `tofu` on
`PATH`. For production, install a fixed version instead of the latest commit: add
`@<tag-or-commit>` to the URL (see [Releases](https://github.com/davidlu1001/tfstate-rescue/releases)),
and read the source first - it is about 3,000 lines, and the part that can write
(`terraform.py`, `gate.py`, `rehearsal.py`) is about 500.

**Air-gapped CI agent?** On a connected machine run `uv build`, then
`pip download dist/tfstate_rescue-*.whl -d wheels/`; copy `wheels/` over and
`pip install --no-index --find-links wheels/ tfstate-rescue` (same OS and Python version).

## The rescue, step by step

```bash
# Before: freeze the pipelines, check out the commit that was last applied (with its
# .terraform.lock.hcl), and init with the same backend settings as the pipeline.
terraform init
tfstate-rescue doctor

# 1. Read addresses and IDs out of the last plan or apply log from your CI history.
tfstate-rescue gen last-run.log prod

# 2. True dry run: the provider checks every ID, the plan shows what each import would
#    look like, nothing is written.
tfstate-rescue preview prod.tsv --var-file prod.tfvars

# 3. Import. Idempotent and resumable.
tfstate-rescue import prod.tsv --var-file prod.tfvars

# 4. Resources whose import ID is a secret (never printed, never in shell history).
tfstate-rescue secret module.db.random_password.admin az-kv:kv-app-prod/db-admin-password

# 5. The to-do list. STOP and REVIEW lines are expected at this point.
tfstate-rescue verify prod.baseline --var-file prod.tfvars

# 6. Settings import cannot read back: look, then copy the planned value into state.
tfstate-rescue diff 'module.db.random_password.admin' --var-file prod.tfvars
tfstate-rescue fix  'module.db.random_password.admin' override_special --var-file prod.tfvars

# 7. Resources that cannot be imported. Run until it says "nothing left to inject".
tfstate-rescue inject prod.tsv --var-file prod.tfvars

# 8. Proof: exit 0 PASS, 3 REVIEW, 1 STOP.
tfstate-rescue verify prod.baseline --var-file prod.tfvars

# After: back up the state, compare with the pipeline's own plan, unfreeze.
tfstate-rescue report > rescue-report.md        # the record for your change ticket
```

Every command ends by printing the next one to run.

### Rehearse on a copy first

By default `import` writes to your real backend, one resource at a time. If the state is
damaged rather than gone, or you simply want one reviewed write instead of many, put the
whole rescue on a copy:

```bash
tfstate-rescue rehearse             # from here on, every command works on a copy
# ... steps 2 to 8 exactly as above ...
tfstate-rescue promote              # one diff, one typed "yes", one write to the real backend
tfstate-rescue rehearse --abort     # or: drop the copy, nothing was ever written
```

The copy is a scratch local state in the private directory, seeded from the real one.
Your `.terraform` and the real backend are not touched until `promote`, and `promote` is
refused if the real state changed in the meantime. While a rehearsal is active, plain
`terraform` commands in that directory refuse to run, so nothing can write the real state
by accident. Limits: default workspace only, and not offered when the state is a
`terraform.tfstate` file inside the stack directory.

What the last step looks like:

```console
$ tfstate-rescue verify prod.baseline --var-file prod.tfvars
verify: 2 planned change(s), 5 addresses in state
┏━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━┓
┃ result ┃ action ┃ address                                ┃ why                  ┃
┡━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━┩
│ OK     │ create │ module.caf.azurecaf_name.st            │ state-only           │
│ OK     │ update │ module.st.azurerm_storage_account.this │ same as the old plan │
└────────┴────────┴────────────────────────────────────────┴──────────────────────┘
PASS only state-only creates and the old plan's updates. Read prod.verify.log once, then back up the state.
```

**More detail:**
[Walkthrough with the output of every step](docs/walkthrough.md) ·
[Troubleshooting](docs/troubleshooting.md) ·
[Runnable demo](examples/local-demo/) ·
[Sample logs](examples/sample-logs/)

### Where the log comes from

Any `plan` or `apply` output for the stack: Azure DevOps, GitHub Actions, GitLab,
Atlantis, Terraform Cloud run logs, or your terminal scroll-back.

- Each managed resource prints `<address>: Refreshing state... [id=<id>]`.
- An apply log also gives the IDs of what that run created and drops what it destroyed.
- The plan section becomes the baseline: the changes that were already pending.

ANSI colours, CRLF, a BOM and CI timestamps are handled. No log at all? Write `prod.tsv`
yourself (`address<TAB>id`, one per line) and an empty `prod.baseline`.

## Safety

### What the tool guarantees

| Layer | Guarantee |
|---|---|
| **Allowlist** | The only Terraform commands that can run: `import`, `plan`, `show`, `version`, `providers schema`, `state list`, `state pull`. `apply`, `destroy`, `state rm/mv`, `taint`, `force-unlock` are rejected before a process starts. `init` runs only for a rehearsal's scratch directory, never for yours. |
| **Push gate** | `state push` (used by `fix`, `inject`, `restore`, `promote`) needs a backup on disk **and** the operator typing exactly `yes`. There is no `--yes` flag. If the state changed while the diff was on screen, nothing is pushed. |
| **One exec path** | Terraform is executed in one function, as an argument list, never through a shell. Enforced by tests that read the source tree. |
| **No guessing** | `inject` refuses a resource whose planned values are not all known. `fix` refuses attributes that are not in the plan. |
| **Secrets** | Secret values are never printed or logged; diffs mask them; errors are redacted. |
| **Private files** | Snapshots, backups, the journal and temporary plan files live in `~/.tfstate-rescue` with `0700/0600`. Temporary plans are deleted after use. |
| **Dry run** | `preview` shows the outcome of every import before the state is touched. |
| **Rehearsal** | `rehearse` moves the whole rescue to a copy. The copy is checked to be bound to a scratch local state before every command, and the real backend gets a single gated write at `promote`. |
| **Undo** | Every state write is preceded by a backup; `restore` puts one back. |

### What you should do anyway

Do not rely on the tool alone. These hold even if it has a bug:

1. **Use read-only credentials.** `import` and `plan` only read from your cloud. Give the
   rescue an identity that cannot write (Azure: Reader plus whatever your resources need
   to be read, such as Key Vault secret read and storage key access; AWS: a read-only
   role). Do not use the pipeline's deploy identity. With read-only credentials nothing
   can change in your cloud, whatever any tool does.
2. **Freeze the pipelines** for this stack until `verify` passes.
3. **Copy whatever state you still have** before you start, even a broken one.
4. **Rehearse on a non-production environment first** if you have one with the same code.
5. **Install a fixed version** and read the diff of every `fix` and `inject` with a second
   person. Those two commands edit the state directly; they are the ones to be careful with.
6. **Let the first apply after the rescue go through your normal approval**, and compare
   the pipeline's plan with the `verify` result.

### If something goes wrong

Your cloud resources are not touched at any point, so the worst outcome is a wrong
state - and the state was already lost. `tfstate-rescue restore` lists the saved states
and pushes one back through the same gate. If in doubt, remove the state in the backend
and start again from `import`. The dangerous moment is not the rescue but an `apply` on a
state nobody verified; that is what `verify` and the frozen pipeline are for.

## Commands

| Command | Writes | What it does |
|---|---|---|
| `doctor` | nothing | Terraform version, backend, state size, credential variables |
| `gen <log> <prefix>` | three text files | log -> `<prefix>.tsv` (address -> ID), `.baseline`, `.manual.tsv` |
| `preview <tsv>` | nothing | true dry run with temporary import blocks (Terraform 1.5+ / OpenTofu 1.6+) |
| `import <tsv> [--dry-run]` | state, via `terraform import` | imports each line; snapshot after each; failures -> `<tsv>.failed.tsv`, exit 2 |
| `secret <address> <source>` | state, via `terraform import` | import ID read from `az-kv:`, `aws-sm:`, `aws-ssm:`, `gcp-sm:`, `env:`, `prompt` |
| `verify <baseline>` | `<prefix>.verify.log` | read-only plan + rules; exit `0` clean, `3` review, `1` stop |
| `diff <address>` | nothing | changed attributes of one resource as JSON; secret values withheld |
| `fix <address> <key>...` | state, gated push | copies planned values of provider-only attributes into state |
| `inject <tsv>` | state, gated push | rebuilds non-importable resources from the plan and their original IDs; resumable |
| `restore [file]` | state, gated push | lists saved states, or pushes one back |
| `rehearse [--abort]` | a private copy | switches every command to a copy of the state, or drops the copy |
| `promote` | state, gated push | publishes the rehearsed copy to the real backend |
| `report` | nothing | Markdown record of who wrote what and when |
| `profiles` | nothing | built-in rules per resource type |

`--var-file` / `--var` go before or after the command name. Global options: `-C/--chdir`,
`--tf-bin tofu`, `--profile`, `--profile-file`, `--critical`, `--state-only`, `--skip`,
`--dir`.

### How verify decides

| Planned action | Result |
|---|---|
| destroy, or replace | **STOP** |
| any action on a critical type (databases, key vaults, KMS keys, clusters, `random_password` ...) | **STOP** - REVIEW if it is an update the old plan also had |
| `create` of a type that lives only in state (`azurecaf_name`, `time_sleep` ...) | OK |
| `create` of a type that cannot be imported | REVIEW - run `inject` |
| `create` the old plan also wanted (the resource never existed) | REVIEW - confirm it does not exist |
| any other `create` | **STOP** - not imported yet |
| `update` the old plan also had | OK |
| `update` the old plan did not have | REVIEW - run `diff` |

The verdict comes from a normal `terraform plan`; the tool only sorts it. You can run
`terraform plan` yourself at any time and compare.

## Profiles

Rules per resource type live in small TOML files and are picked from
`.terraform.lock.hcl` and the resource types in your log.

| Profile | Status |
|---|---|
| `common` | terraform, null, random, time, tls, local, helm, kubernetes. Exercised in CI against real binaries. |
| `azure` | azurerm 4.x, azapi 2.x, Azure Verified Modules. Rules come from a production rescue. |
| `aws` | **early**: knows the types whose import ID differs from the state ID (formats from the provider docs). Not yet used in a real rescue. |

Other providers work without a profile: every resource is imported with the ID from the
log, and `--critical 'google_sql_*'` or a `--profile-file` adds your own rules:

```toml
name = "acme"
critical = ["google_sql_*", "google_kms_crypto_key"]
state_only = ["acme_naming"]
[import_ids]
google_project_iam_member = "<project> <role> <member>"
```

## FAQ

### How do I recover a deleted Terraform state file?

Restore a previous version from your backend if one exists. If not, the state has to be
rebuilt with `terraform import`, one resource at a time. `tfstate-rescue` reads the
addresses and IDs from your last plan or apply log, runs the imports, handles the
resources that cannot be imported, and verifies that a plan on the rebuilt state shows
only what it showed before the loss.

### Can `terraform refresh` or `terraform plan -refresh-only` rebuild a lost state?

No. Refresh updates resources that are already recorded in the state. With an empty
state there is nothing to refresh, and Terraform plans to create everything again.

### Will importing change or recreate my resources?

No. `terraform import` reads the resource from the provider and writes it to the state.
The risk comes later, if someone applies a plan on an incomplete state. That is why this
tool cannot run `apply` and why `verify` exists.

### How is this different from aztfexport, terraformer or `-generate-config-out`?

Those tools generate **new** Terraform code (and state) for resources that have none.
After a state loss you already have the code. Generated code does not match your modules
and `for_each` keys, so you would be rewriting the repository during an incident.
`tfstate-rescue` generates no code: it fills the state for the code you have.

### Why not just write `import` blocks (Terraform 1.5+)?

You can. You still need every address and ID, import blocks take effect during `apply`
together with everything else in the plan, and they do not help with resources that
cannot be imported or with settings import cannot read back. `tfstate-rescue` uses
import blocks for `preview` only, and never applies.

### Does it work with OpenTofu?

Yes: `--tf-bin tofu`. CI runs the complete rescue against both Terraform and OpenTofu.

### Does it work with remote backends (S3, azurerm, GCS, Terraform Cloud)?

It only talks to the Terraform CLI, which reads and writes whatever backend your code
configures. CI runs the complete rescue on the local backend and on a remote one (the
`http` backend, with state locking). S3, azurerm, GCS and Terraform Cloud go through the
same CLI calls but have not been exercised yet: use `rehearse` there, so that the real
backend sees one write at the end. A state lost from a backend with versioning is usually
better restored than rebuilt.

### What if I have no plan log?

Write the `address<TAB>id` file by hand (`terraform plan` on the empty state lists every
address; the IDs come from your cloud console or CLI) and an empty baseline. Everything
after `gen` works the same.

### Is it safe to run against production?

The tool cannot change cloud resources, and with read-only credentials neither can
anything else in the session. What it can do is write a wrong state, which is
recoverable (`restore`) and which `verify` is there to catch. Be most careful with `fix`
and `inject`. See [Safety](#safety) and the status below before you decide.

### How do I prevent losing the state again?

Use a remote backend with versioning and soft delete, enable state locking, and keep CI
logs longer than your incident response window. `tfstate-rescue doctor` warns about
local backends.

## Status and limitations

- **Origin.** Four local state files (two environments, a general stack and an AKS stack,
  about 150 resources) were wiped from a CI agent and rebuilt with zero changes to cloud
  resources. That was done with shell scripts; this tool is their rewrite and carries the
  method and the Azure rules over. Write-up: [davidlu1001.me](https://davidlu1001.me)
- **What is proven.** On every commit CI loses and rebuilds a real state with real
  Terraform and OpenTofu binaries and local providers, on a local and on a remote (http)
  backend, directly and through a rehearsal, then applies: no changes.
- **What is not.** This code has not yet been through a cloud incident of its own. Cloud
  providers are covered by rules, not by CI. Treat 0.x as young.
- Root outputs that depend on non-imported resources come back with the next apply;
  `verify` tells you how many are missing. Until then `terraform_remote_state` readers
  do not see them.
- Right after an import, Terraform can plan an update that changes no value, only which
  attributes are marked sensitive. `diff` reports it as `sensitivity_only`.
- A secret import ID is passed to `terraform import` as a process argument: for that
  moment it is visible in the process list to other users of the same machine.
- `plan` evaluates data sources; an `external` data source runs a local program.
- `inject` writes the default provider configuration; aliased providers need a manual edit.
- `verify` compares addresses and actions with the old plan, not attribute values. Read
  the plan log once.
- Imports run one after another. Large stacks take a while; the run is resumable.
- Rehearsal: default workspace only; not for a `terraform.tfstate` kept in the stack
  directory. When a copy is promoted into an empty remote backend, Terraform gives the real
  state a new lineage, so backups taken during that rehearsal can no longer be restored
  afterwards: undo inside the rehearsal, before you promote.
- Linux and macOS.

## Contributing

```bash
uv sync && uv run pytest && uv run ruff check . && uv run ruff format --check . && uv run mypy
TFR_REAL_TF=terraform uv run pytest tests/test_integration.py   # full rescue, real binary
```

New profiles and reports from real rescues (sanitised logs, import ID formats) are the
most useful contributions. See [SECURITY.md](SECURITY.md); never attach real state files.

Releasing: bump `version` in `pyproject.toml` and add the `CHANGELOG.md` entry. Once CI is
green on `main`, the [release workflow](.github/workflows/release.yml) tags the commit and
publishes the wheel with checksums.

## License

[MIT](LICENSE) (c) David Lu
