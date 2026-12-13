# Local demo: lose a Terraform state and rebuild it

No cloud account. The stack in [`stack/`](stack/) uses only local providers (`random`,
`null`, the built-in `terraform_data`), yet contains every awkward case of a real rescue:

| Resource | Why it is here |
|---|---|
| `random_string.suffix` | imports from the log, but import cannot read `special` / `upper` back -> `fix` |
| `random_password.db` | its import ID is the password itself -> `secret`, then `fix` |
| `module.m["a.b"]`, `module.m["c"]` | `for_each` keys, one with a dot in it |
| `random_pet.name`, `null_resource.boot`, `terraform_data.*` | cannot be imported -> `inject`, in dependency order |

```bash
./run.sh                 # terraform and tfstate-rescue from PATH
TF_BIN=tofu ./run.sh     # OpenTofu
```

The script creates the stack in a temporary directory, deletes its state, runs
`gen -> preview -> import -> secret -> verify -> diff/fix -> inject -> verify -> report`,
and finishes with a real `apply` that must report `0 added, 0 changed, 0 destroyed`.
It answers the `Type yes` prompts for you so that it can run unattended; in a real
rescue you read each diff first.

CI runs this script against the current Terraform and OpenTofu releases on every commit.
