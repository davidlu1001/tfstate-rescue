# Troubleshooting

Symptoms seen during real state rebuilds, what causes them and what to do. If yours is
not here, `tfstate-rescue diff '<address>'` and the plan log that `verify` writes
(`<prefix>.verify.log`) are the two places to look first.

## Before the rescue

| Symptom | Cause | What to do |
|---|---|---|
| `terraform plan` says `Plan: N to add, 0 to change, 0 to destroy` for things that already exist | Terraform has no state, so it believes nothing exists | Do **not** apply. Freeze the pipeline and start with `gen`. |
| `Error: A resource with the ID "..." already exists - to be managed via Terraform this resource needs to be imported into the State` (Azure), `EntityAlreadyExists`, `BucketAlreadyOwnedByYou` (AWS) | Someone applied without state and the cloud refused the duplicate | Stop applying. Check what that apply did create before it failed, then start with `gen`. |
| `terraform init` fails with provider or module version conflicts | The working directory is not at the versions that were last applied: no `.terraform.lock.hcl`, or modules without a pinned version moved on | Use the lock file from the last good run. Pin module versions. Init must succeed with the old versions before you import anything. |
| `terraform init` cannot download providers or modules (TLS or proxy errors on a locked-down agent) | The agent cannot reach the registry | Copy `.terraform/providers`, `.terraform/modules` and `.terraform.lock.hcl` from a machine where init works, or use a filesystem mirror. Raise the network problem separately. |
| `gen`: `no '<address>: Refreshing state... [id=...]' lines found` | The log is not a plan/apply log of this stack, or the run used `-refresh=false` | Use another run. Without any log, write `<prefix>.tsv` by hand: `address<TAB>id` per line. |
| `gen` warns that an address has several different IDs | The log file holds more than one run | Cut the log down to the last run. |

## preview and import

| Symptom | Cause | What to do |
|---|---|---|
| `preview` fails with `Unsupported block type` | Terraform older than 1.5 has no import blocks | Use `import --dry-run`, or run the preview with a newer binary (`--tf-bin`). |
| `preview` says a file is left over from an interrupted preview | A previous preview was killed before it could clean up | Delete `tfstate_rescue_preview_imports.tf` from the stack directory. |
| `Cannot import non-existent remote object` | Wrong ID, wrong subscription/account/region, or the resource was deleted | Check the credentials point at the right place. Correct the ID in `<prefix>.failed.tsv` and import that file. |
| Import fails although the ID from the log looks right (mostly AWS) | For some types the ID Terraform prints is not the import ID | `gen` lists the known ones in `<prefix>.manual.tsv` with the format. For others, see the "Import" section of the resource's documentation. |
| `Resource already managed by Terraform` | It is already in state | Nothing to do. `import` normally skips these as `HAVE`. |
| `Error acquiring the state lock` | Another run holds the lock | Find and stop that run. The tool cannot `force-unlock`, on purpose. |
| Import is slow | Each import is a separate Terraform run that starts the providers | Expected. It is resumable: interrupt and continue whenever you like. |

## verify

| Symptom | Cause | What to do |
|---|---|---|
| STOP `would be REPLACED` on `random_password`, `random_string`, a database, a node pool right after import | Import cannot read provider-side settings back (generation parameters, `create_mode`, `temporary_name_for_rotation` ...) | `diff` the address. If the changed attributes only exist in Terraform, `fix` them. |
| STOP `would be REPLACED` and `diff` shows a real property (name, location, SKU, size) | The code does not describe the resource that exists: wrong commit, wrong var-file, or it was changed by hand | Do not `fix`. Find the right commit or variables, or update the code to match. |
| STOP `would be DESTROYED` | The address is in state but not in the code | Same as above: wrong commit or var-file. |
| STOP `not in state` | The import failed, or the ID was not in the log | Add `address<TAB>id` to the tsv and run `import` again. |
| After `secret`, `verify` wants to update a database password or a Key Vault secret | The value you imported is not the one in use | Find the real value. `tfstate-rescue restore` the snapshot taken just before that import (or run `terraform state rm '<address>'` yourself: the tool never does), then run `secret` again. |
| REVIEW `update` and `diff` shows no changed values, only `sensitivity_only` | Import does not record which attributes your code marks as sensitive | Harmless. The next apply settles it without calling the cloud. |
| REVIEW `update` on tags that your code does not set | A policy (Azure Policy, AWS tag policy) adds them | Not caused by the rescue. Add the tags to the code or ignore them with `lifecycle { ignore_changes = [tags] }`. |
| REVIEW `create` on `terraform_data`, `null_resource`, `azapi_update_resource` | They cannot be imported | `inject`. |
| The same in-place update appears on every plan, before and after the rescue | A perpetual diff (an API that normalises a value, a version like `1.35` reported as `1.35.9`) | It is in your baseline, so `verify` accepts it. Fix it in the code when the rescue is over. |

## inject and fix

| Symptom | Cause | What to do |
|---|---|---|
| `inject` prints `WAIT ... not known yet` and exits 3 | The resource depends on something that is not in state yet | Import or inject that first. Run `inject` again until it says nothing is left. |
| `inject`: `no provider schema for ...` | `terraform init` did not complete, so the schema version is unknown | Fix init. `inject` will not guess a schema version. |
| `fix`: `no such attribute` / `known only after apply` | A typo, or the value cannot be known from the plan | Take the attribute names from `diff`. |
| `the state changed while you were reviewing - nothing pushed` | Something else wrote the state between the diff and your `yes` | Check that the pipelines are really frozen, then run the command again. |

## Going back

| Symptom | Cause | What to do |
|---|---|---|
| A `fix` or `inject` was a mistake | - | `tfstate-rescue restore` lists the backups; `restore <file>` pushes one back through the same gate. |
| `restore`: `belongs to a different state` | The private directory is shared by all your stacks and the file is from another one | Pick a file marked `yes` in the `this state?` column. |
| Everything is a mess | - | The state was lost anyway: remove it in the backend and start again from `import`. Your cloud resources have not been touched at any point. |

## Rehearsal

| Symptom | Cause | What to do |
|---|---|---|
| Plain `terraform` commands fail with a backend initialisation error | A rehearsal is active: its override file points Terraform at the copy | Intended. Use `tfstate-rescue` commands, or end the rehearsal with `promote` or `rehearse --abort`. |
| `a rehearsal is recorded for this directory but ... is gone` | The override file was deleted by hand | `tfstate-rescue rehearse --abort`, then start again. |
| `... exists but no rehearsal is recorded here` | The override file was committed or copied from elsewhere, or the private directory was deleted | Delete `tfstate_rescue_rehearsal_override.tf`. |
| `rehearse`: `this stack keeps its state in a local file in the stack directory` | `terraform init` for the copy would offer to migrate that file | Work without a rehearsal: copy `terraform.tfstate` somewhere safe first; `restore` is the undo. |
| `rehearse`: `workspace ... is selected` | Only the default workspace can be rehearsed | Rescue that workspace directly. |
| `promote`: `the real state changed since the rehearsal started` | Something wrote the real backend during the rehearsal | Find out what (a pipeline that was not frozen?). Then `rehearse --abort` and rehearse again on the current state. |
| After `promote`, `restore` refuses a backup from the rehearsal with `belongs to a different state` | The copy was promoted into an empty remote backend, and Terraform gave the real state a new lineage | Expected. Undo inside a rehearsal before promoting; afterwards, repair forward. |
| `the rehearsal copy is not bound to its scratch state` | The safety check found the copy pointing somewhere else | `tfstate-rescue rehearse --abort`. Nothing was written. Please report it. |
