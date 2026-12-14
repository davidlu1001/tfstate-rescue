# Walkthrough: rebuilding a lost state, step by step

This page follows one rescue from the first command to the change-ticket report, with
the output of every step and what to look for in it.

**About the output shown here.** It was produced by `tfstate-rescue` itself, run on the
sample log in [`examples/sample-logs/azure-devops-plan.log`](../examples/sample-logs/azure-devops-plan.log)
with Terraform simulated, so that this page can show an Azure-shaped stack without an
Azure account. Resource names and IDs are made up. To watch the same flow against a
real Terraform or OpenTofu binary on your own machine, run
[`examples/local-demo/run.sh`](../examples/local-demo/run.sh) - CI runs that script on
every commit.

The stack in this example: a resource group, a Key Vault, a storage account, an AKS
node pool, a PostgreSQL admin password (`random_password`), a naming helper
(`azurecaf_name`), and two AKS resources that cannot be imported (`terraform_data`,
`azapi_update_resource`).

## Before you start

1. **Freeze the pipelines** that can plan or apply this stack.
2. **Try to restore first.** If your backend keeps versions (S3 versioning, Azure blob
   versioning or soft delete, Terraform Cloud state versions, a `terraform.tfstate.backup`
   file), restoring the last good state is faster and safer than any rebuild.
3. **Check out the commit that was last applied**, with the same `.terraform.lock.hcl`,
   and run `terraform init` with the same backend settings as the pipeline.
4. **Use credentials that can read but not write** (see the README). The rescue only reads
   from your cloud.
5. Get the **last plan or apply log** from before the incident out of your CI history.

```console
$ tfstate-rescue doctor
```

`doctor` shows the Terraform version, the backend type, how many addresses are in state
(0 after a loss) and which credential variables are set. It warns if the backend is local.

## Optional: rehearse on a copy

Everything below can be done on a copy of the state instead of the real one:

```console
$ tfstate-rescue rehearse
```

From then on every command prints a `REHEARSAL` line and works on a scratch local state
in the private directory, seeded with whatever the real backend holds. The real backend
is written once, at the end, by `tfstate-rescue promote`, which shows the complete
difference and asks for `yes`. `tfstate-rescue rehearse --abort` drops the copy.

Use it when the state is damaged rather than gone (the copy starts from the damaged
state and you repair it there), when the backend is one you have not used this tool with
before, or when your change process prefers a single reviewed write. The steps are the
same either way.

A rehearsal adds `tfstate_rescue_rehearsal_override.tf` to the stack directory. Do not
commit it. While it is there, plain `terraform` commands in that directory refuse to run.

## 1. gen - read addresses and IDs from the old log

```console
$ tfstate-rescue gen last-run.log prod
profiles: common, azure
8 resources in the log
┏━━━━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ category   ┃ count ┃ next step                      ┃
┡━━━━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ secret     │     1 │ secret <address> <source>      │
│ inject     │     2 │ inject prod.tsv (after import) │
│ state-only │     1 │ nothing - lives only in state  │
│ auto       │     4 │ import prod.tsv                │
└────────────┴───────┴────────────────────────────────┘
  secret     module.pg.random_password.admin
  inject     module.aks.azapi_update_resource.aks_cluster_post_create[0]
  inject     module.aks.terraform_data.kubernetes_version_keeper
  state-only module.caf.azurecaf_name.st
1 data sources ignored (nothing to import)
wrote prod.tsv, prod.baseline
2 change(s) were still pending - see prod.baseline
next: tfstate-rescue preview prod.tsv    (true dry run: checks every ID, writes nothing)
      tfstate-rescue import prod.tsv
```

What to check:

- The resource count should match what you expect the stack to hold.
- Every category tells you its next step. `auto` resources are imported with the ID from
  the log; the others need a different command, listed under the table.
- `prod.baseline` holds the changes the old plan already wanted (here: an in-place update
  of the storage account and the creation of the naming helper). They are expected to
  show up again later, and `verify` will not blame the rescue for them.
- If some resource types need an import ID that differs from the ID in the log (common on
  AWS), they are written to `prod.manual.tsv` with the expected format, for you to fill in.

The three files are plain text. Open them. Nothing has been sent anywhere yet.

## 2. preview - a true dry run

```console
$ tfstate-rescue preview prod.tsv --var-file prod.tfvars
profiles: common, azure
planning 4 import(s) with temporary import blocks (no state write) ...
after import, the plan would be
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ address                                           ┃ result                                           ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ module.aks.azurerm_kubernetes_cluster_node_pool.t │ update - `diff` and maybe `fix` after the import │
│ his["user1"]                                      │                                                  │
│ module.kv.azurerm_key_vault.this                  │ clean                                            │
│ module.rg.azurerm_resource_group.this             │ clean                                            │
│ module.st.azurerm_storage_account.this            │ clean (update: the old plan wanted this too)     │
└───────────────────────────────────────────────────┴──────────────────────────────────────────────────┘
3 of 4 import cleanly. Nothing was written.
4 more planned change(s) belong to resources preview cannot import (secrets, non-importable types, or not in this file); verify covers them later.
next: tfstate-rescue import prod.tsv
```

`preview` writes temporary `import` blocks next to your code, runs `terraform plan`, and
deletes the blocks again. The provider looks up every ID, so a wrong ID, a wrong
subscription or a deleted resource fails here - before anything is written to state.

Reading the result:

- **clean**: the resource will import and the plan has nothing to change on it.
- **clean (update: the old plan wanted this too)**: it will show a change, the same one
  your pipeline was already showing before the incident.
- **update / replace**: after the import there will be a difference to look at. That is
  normal for settings the cloud does not store; step 5 deals with it.

Exit code 0 means everything is clean, 3 means some resources need attention after the
import, 1 means the plan failed. (Needs Terraform 1.5+ or OpenTofu 1.6+. On older
versions, `import --dry-run` prints the commands without checking the IDs.)

## 3. import - write the importable resources to state

```console
$ tfstate-rescue import prod.tsv --var-file prod.tfvars
profiles: common, azure
SKIP    module.aks.azapi_update_resource.aks_cluster_post_create[0]  (inject)
IMPORT  module.aks.azurerm_kubernetes_cluster_node_pool.this["user1"]
SKIP    module.aks.terraform_data.kubernetes_version_keeper  (inject)
SKIP    module.caf.azurecaf_name.st  (state-only)
IMPORT  module.kv.azurerm_key_vault.this
SKIP    module.pg.random_password.admin  (secret)
IMPORT  module.rg.azurerm_resource_group.this
IMPORT  module.st.azurerm_storage_account.this
imported: 4  have: 0  skipped: 4  todo: 0  failed: 0
next: tfstate-rescue secret 'module.pg.random_password.admin' <source>    (az-kv:VAULT/NAME, aws-sm:ID, env:VAR ...)
      tfstate-rescue verify prod.baseline    (STOP/REVIEW lines = your to-do list)
      tfstate-rescue inject prod.tsv    (after the diff/fix round)
```

Each line is one `terraform import`. After every success a private snapshot of the state
is saved. The command is safe to interrupt and run again: resources already in state are
reported as `HAVE` and skipped. Failures are collected in `prod.failed.tsv` (exit code 2)
with the last lines of Terraform's error; fix the ID there and import that file.

## 4. secret - resources whose import ID is a secret

The import ID of a `random_password` is the password. Passing it on the command line
would put it in your shell history, so `secret` reads it from where it is stored:

```console
$ tfstate-rescue secret module.pg.random_password.admin az-kv:kv-demo/pg-admin-password \
    --var-file prod.tfvars
IMPORTED module.pg.random_password.admin (value from az-kv:kv-demo/pg-admin-password, not printed)
next: tfstate-rescue verify <prefix>.baseline
      if verify then wants to change what uses this value, the imported value is not the one in use
```

Sources: `az-kv:VAULT/NAME`, `aws-sm:SECRET_ID` (or `aws-sm:SECRET_ID#json-key`),
`aws-ssm:PARAMETER`, `gcp-sm:NAME@PROJECT`, `env:VAR`, `prompt`.

Importing the wrong value does not fail by itself. You notice in the next step: `verify`
would want to update whatever uses the password (the database, a Key Vault secret).

## 5. verify - the to-do list

```console
$ tfstate-rescue verify prod.baseline --var-file prod.tfvars
profiles: common, azure
verify: 6 planned change(s), 5 addresses in state
┏━━━━━━━━┳━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ result ┃ action        ┃ address                              ┃ why                                  ┃
┡━━━━━━━━╇━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ REVIEW │ create        │ module.aks.azapi_update_resource.aks │ run `inject` (a create can trigger   │
│        │               │ _cluster_post_create[0]              │ provisioners or replacements)        │
│ REVIEW │ create        │ module.aks.terraform_data.kubernetes │ run `inject` (a create can trigger   │
│        │               │ _version_keeper                      │ provisioners or replacements)        │
│ OK     │ create        │ module.caf.azurecaf_name.st          │ state-only                           │
│ STOP   │ delete+create │ module.pg.random_password.admin      │ would be REPLACED: often a setting   │
│        │               │                                      │ import cannot read back - run        │
│        │               │                                      │ `diff`, then `fix` if it is          │
│        │               │                                      │ provider-only                        │
│ REVIEW │ update        │ module.aks.azurerm_kubernetes_cluste │ not in the old plan - run `diff`     │
│        │               │ r_node_pool.this["user1"]            │                                      │
│ OK     │ update        │ module.st.azurerm_storage_account.th │ same as the old plan                 │
│        │               │ is                                   │                                      │
└────────┴───────────────┴──────────────────────────────────────┴──────────────────────────────────────┘
1 root output(s) are not in the rebuilt state; the next apply writes them back (no resource change). Anything reading them through terraform_remote_state sees them only after that apply.
next: tfstate-rescue diff 'module.pg.random_password.admin'
      tfstate-rescue diff 'module.aks.azurerm_kubernetes_cluster_node_pool.this["user1"]'
      tfstate-rescue inject prod.tsv
STOP fix the items above. Nobody runs apply until verify is clean.
$ echo $?
1
```

`verify` runs a normal read-only `terraform plan` and sorts every planned change:

- **OK** - harmless (`azurecaf_name` exists only in state) or already pending before the
  incident (the storage account update).
- **REVIEW** - nothing is destroyed, but a person should look.
- **STOP** - do not apply. Here: Terraform wants to replace the password, because import
  could not read one of its generation settings back.

STOP on a replacement is the most alarming line and, right after an import, the most
common one. It does not mean something is wrong with your infrastructure. Look at it:

## 6. diff, then fix - settings import cannot read back

```console
$ tfstate-rescue diff module.pg.random_password.admin --var-file prod.tfvars
{
  "address": "module.pg.random_password.admin",
  "actions": [
    "delete",
    "create"
  ],
  "replace_paths": [
    [
      "override_special"
    ]
  ],
  "changed": [
    {
      "key": "override_special",
      "before": null,
      "after": "!#%*-_"
    }
  ],
  "changed_sensitive": [],
  "sensitivity_only": [],
  "unknown_after_apply": [
    "bcrypt_hash",
    "id",
    "result"
  ]
}
next: tfstate-rescue fix 'module.pg.random_password.admin' override_special
      only for settings the cloud cannot return (generation parameters, create_mode ...).
      if the cloud really differs from the code, do not fix: change the code instead.
```

One attribute differs: the code says `override_special = "!#%*-_"`, the freshly imported
state has nothing. That setting only ever existed in Terraform's state - no cloud API can
return it - so the state is what needs correcting, not the cloud:

```console
$ tfstate-rescue fix module.pg.random_password.admin override_special --var-file prod.tfvars
will set on module.pg.random_password.admin:
{
  "override_special": "!#%*-_"
}
whole-state diff (secret values masked):
--- state (before)
+++ state (after)
@@ -77,7 +77,7 @@
           "attributes": {
             "id": "none",
             "length": 24,
-            "override_special": null,
+            "override_special": "!#%*-_",
             "result": "***",
             "special": true
           },
@@ -92,7 +92,7 @@
       "type": "random_password"
     }
   ],
-  "serial": 9,
+  "serial": 10,
   "terraform_version": "1.11.1",
   "version": 4
 }
Push this state? Type yes: PUSHED. Backup: ~/.tfstate-rescue/backups/state-before-fix-20261213T102124617211Z.json
undo: tfstate-rescue restore ~/.tfstate-rescue/backups/state-before-fix-20261213T102124617211Z.json
next: tfstate-rescue verify <prefix>.baseline
```

`fix` copies the value your code plans into the state. Before it writes, it saves a
backup, shows the diff of the whole state with secret values masked, and waits for you to
type `yes`. Anything else leaves the state untouched.

**When not to use `fix`.** If the attribute is something the cloud does store (a SKU, a
size, a tag) and it differs, the cloud really differs from your code. Fixing the state
would only hide that until the next refresh. Change the code, or accept the change.

The node pool in the list above is the same story (`temporary_name_for_rotation` is a
provider-side setting): `diff`, then `fix`.

## 7. inject - resources that cannot be imported

`terraform_data`, `null_resource`, `random_pet` and `azapi_update_resource` have no
import. Letting Terraform "create" them again is not always harmless: a new
`terraform_data` keeper can trigger the replacement of whatever depends on it. `inject`
rebuilds their state entries from the plan, with the original IDs from the log:

```console
$ tfstate-rescue inject prod.tsv --var-file prod.tfvars
profiles: common, azure
read-only targeted plan for 2 resource(s) ...
entries to add
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━┓
┃ address                                      ┃ id                                           ┃ schema ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━┩
│ module.aks.azapi_update_resource.aks_cluster │ /subscriptions/00000000-0000-0000-0000-00000 │      2 │
│ _post_create[0]                              │ 0000000/resourceGroups/rg-demo/providers/Mic │        │
│                                              │ rosoft.ContainerService/managedClusters/aks- │        │
│                                              │ demo                                         │        │
│ module.aks.terraform_data.kubernetes_version │ 11111111-2222-3333-4444-555555555555         │      0 │
│ _keeper                                      │                                              │        │
└──────────────────────────────────────────────┴──────────────────────────────────────────────┴────────┘
whole-state diff (secret values masked):
   ... (the azapi_update_resource entry comes first, same shape) ...
+    {
+      "instances": [
+        {
+          "attributes": {
+            "id": "11111111-2222-3333-4444-555555555555",
+            "input": null,
+            "output": null,
+            "triggers_replace": {
+              "type": "string",
+              "value": "1.35"
+            }
+          },
+          "schema_version": 0,
+          "sensitive_attributes": []
+        }
+      ],
+      "mode": "managed",
+      "module": "module.aks",
+      "name": "kubernetes_version_keeper",
+      "provider": "provider[\"terraform.io/builtin/terraform\"]",
+      "type": "terraform_data"
     }
   ],
-  "serial": 9,
+  "serial": 10,
   "terraform_version": "1.11.1",
   "version": 4
 }
Push this state? Type yes: PUSHED. Backup: ~/.tfstate-rescue/backups/state-before-inject-20261213T102125118876Z.json
undo: tfstate-rescue restore ~/.tfstate-rescue/backups/state-before-inject-20261213T102125118876Z.json
next: tfstate-rescue verify <prefix>.baseline
```

Same gate as `fix`: backup, diff, typed `yes`. If a resource depends on a value that is
not in state yet, `inject` leaves it for the next run and exits with code 3; run it again
until it says `nothing left to inject`. It never guesses a value.

## 8. verify again - the result

```console
$ tfstate-rescue verify prod.baseline --var-file prod.tfvars
profiles: common, azure
verify: 2 planned change(s), 5 addresses in state
┏━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━┓
┃ result ┃ action ┃ address                                ┃ why                  ┃
┡━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━┩
│ OK     │ create │ module.caf.azurecaf_name.st            │ state-only           │
│ OK     │ update │ module.st.azurerm_storage_account.this │ same as the old plan │
└────────┴────────┴────────────────────────────────────────┴──────────────────────┘
1 root output(s) are not in the rebuilt state; the next apply writes them back (no resource change). Anything reading them through terraform_remote_state sees them only after that apply.
PASS only state-only creates and the old plan's updates. Read prod.verify.log once, then back up the state.
$ echo $?
0
```

PASS means the only planned changes are the ones the old plan already had. This is the
plan your pipeline would have shown the day before the incident.

Now:

1. Copy the state somewhere safe.
2. Run the pipeline's own plan and compare it with this one.
3. Unfreeze, and let the first apply go through your normal approval.
4. Move the state to a remote backend with versioning, so that next time step 2 of
   "Before you start" is all you need.

## If you need to go back

Every `fix`, `inject` and `restore` saves the state it is about to replace, and `import`
saves a snapshot after each resource:

```console
$ tfstate-rescue restore
7 saved state(s), newest first
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━┳━━━━━━━━━━━━━┓
┃ file                                                              ┃ serial ┃ resources ┃ this state? ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━╇━━━━━━━━━━━━━┩
│ ~/.tfstate-rescue/backups/state-before-inject-20261213T1021251188 │      9 │         5 │ yes         │
│ 76Z.json                                                          │        │           │             │
│ ~/.tfstate-rescue/backups/state-before-fix-20261213T102124617211Z │      9 │         5 │ yes         │
│ .json                                                             │        │           │             │
│ ~/.tfstate-rescue/snapshots/state-20261213T102123548859Z.json     │      9 │         5 │ yes         │
│ ~/.tfstate-rescue/snapshots/state-20261213T102123202888Z.json     │      9 │         5 │ yes         │
│ ~/.tfstate-rescue/snapshots/state-20261213T102123125615Z.json     │      9 │         5 │ yes         │
│ ~/.tfstate-rescue/snapshots/state-20261213T102123037496Z.json     │      9 │         5 │ yes         │
│ ~/.tfstate-rescue/snapshots/state-20261213T102122967036Z.json     │      9 │         5 │ yes         │
└───────────────────────────────────────────────────────────────────┴────────┴───────────┴─────────────┘
next: tfstate-rescue restore <file>
$ tfstate-rescue restore ~/.tfstate-rescue/backups/state-before-inject-20261213T102125....json
```

`restore` goes through the same gate (backup, diff, `yes`) and only accepts files that
belong to the same state. The cloud is not involved: at any point in a rescue the worst
case is a state you throw away and rebuild.

## The record for your change ticket

```console
$ tfstate-rescue report > rescue-report.md
```

```markdown
# Terraform state rescue report

- Stack: `/srv/infra/prod`
- Period (UTC): 2026-12-13T10:21:22+00:00 to 2026-12-13T10:21:25+00:00
- Operators: dana@build-agent-01
- tfstate-rescue: 0.4.0
- terraform: Terraform v1.11.1
- State now: serial 9, lineage `5f0c1c3e-aaaa-bbbb-cccc-0123456789ab`, 5 resource instance(s)
- State sha256 (canonical JSON): `6f383db7944a90177a8534a65f07043e70729852227474d89e2fb00a731044d7`
- Last verify: **OK** at 2026-12-13T10:21:25+00:00 (2 planned change(s): 0 stop, 0 review)

## Summary

| Action | Count |
|---|---|
| Imported | 4 |
| Failed import attempts | 0 |
| Secret imports | 1 |
| Fixes (planned values copied into state) | 1 |
| Injected resources | 2 |
| Restores | 0 |
| Verify runs | 2 |

## Imported

| Time (UTC) | Address | Import ID | By |
|---|---|---|---|
| 2026-12-13T10:21:22+00:00 | `module.aks.azurerm_kubernetes_cluster_node_pool.this["user1"]` | `/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-demo/providers/Microsoft.ContainerService/managedClusters/aks-demo/agentPools/user1` | dana |
| 2026-12-13T10:21:23+00:00 | `module.kv.azurerm_key_vault.this` | `/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-demo/providers/Microsoft.KeyVault/vaults/kv-demo` | dana |
| 2026-12-13T10:21:23+00:00 | `module.rg.azurerm_resource_group.this` | `/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-demo` | dana |
| 2026-12-13T10:21:23+00:00 | `module.st.azurerm_storage_account.this` | `/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-demo/providers/Microsoft.Storage/storageAccounts/stdemo` | dana |

## Secret imports (values are never recorded)

| Time (UTC) | Address | Source type | By |
|---|---|---|---|
| 2026-12-13T10:21:23+00:00 | `module.pg.random_password.admin` | az-kv | dana |

## Attributes copied from the plan into state (fix)

| Time (UTC) | Address | Attributes | Backup | By |
|---|---|---|---|---|
| 2026-12-13T10:21:24+00:00 | `module.pg.random_password.admin` | override_special | `~/.tfstate-rescue/backups/state-before-fix-20261213T102124617211Z.json` | dana |

## Injected (rebuilt from the plan)

| Time (UTC) | Addresses | Backup | By |
|---|---|---|---|
| 2026-12-13T10:21:25+00:00 | `module.aks.azapi_update_resource.aks_cluster_post_create[0]`<br>`module.aks.terraform_data.kubernetes_version_keeper` | `~/.tfstate-rescue/backups/state-before-inject-20261213T102125118876Z.json` | dana |
```

Secret values are never written to the journal behind this report. When the rescue is
closed, delete `~/.tfstate-rescue`: the snapshots in it contain your state.
