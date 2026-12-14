# Changelog

## 0.4.0 - 2026-12-14

### Added
- `rehearse` / `promote`: do the whole rescue on a copy of the state (a scratch local
  backend in a separate data directory) and publish it with one gated push. The real
  backend is not written before `promote`, and `promote` is refused if the real state
  moved. `rehearse --abort` drops the copy.
- CI runs the full rescue on a remote backend too (`http`, with locking), directly and
  through a rehearsal, including the repair of a damaged state.
- Strict type checking (mypy) in CI.

### Fixed
- With no state, some backends answer `state pull` with a blank-lineage document instead
  of nothing. It was treated as a state; it now means "no state" everywhere.

### Changed
- The 1,100-line `cli.py` is split into a `commands` package, a shared `context` and
  `gate.py`, the single route to `state push`.
- Terraform's JSON output is validated to be an object before it is used.
- `init` joins the allowlist as a gated command: only for a rehearsal's scratch
  directory, never for the stack's own data directory.

## 0.3.0 - 2026-12-13

Written from the point of view of someone who finds this tool during an incident.

### Added
- `preview`: a true dry run. Temporary import blocks plus a plan: the provider checks
  every ID and you see the plan after import, before the state is touched.
- `restore`: lists the private backups and snapshots, or pushes one back through the
  same gate as `fix` and `inject`. Every push now prints its undo command.
- `report`: a Markdown record of the rescue (who, when, every address written, last
  verify result) from a private journal. Secret values are never recorded.
- Every command ends with the next one to run. `diff` prints the matching `fix` command.
- `verify` reasons say what to do: a replacement right after import points to `diff` and `fix`.
- `examples/local-demo`: lose and rebuild a state on your own machine with no cloud
  account. CI runs it against real Terraform and OpenTofu.
- `docs/walkthrough.md` with the output of every step, and `docs/troubleshooting.md`.
- Release workflow: when CI is green on main and the version in `pyproject.toml` has no
  release yet, it tags the commit and publishes the wheel with checksums. PyPI is opt-in.

### Changed
- The review diff of `fix` / `inject` shows injected values (it used to mask every
  attribute named `value`) and hides what the state marks as sensitive.
- `preview` and `gen` output files are owner-only (`0600`).
- README rewritten around the questions people ask during a state loss; states that
  restoring a backend version comes first, and what to do besides trusting the tool
  (read-only credentials, fixed version, rehearsal).

## 0.2.0 - 2026-12-13

Review pass, and the first version tested against real binaries.

### Fixed
- `import` / `secret`: an import ID that starts with `-` (possible for a generated
  password) was read as a flag by OpenTofu. Option parsing now ends before the address.
- `fix` wrote `null` for a mistyped or not-yet-known attribute, which can make a state
  unreadable. Such keys are now refused.
- `inject` wrote schema version 0 when the provider schema was unavailable, and wrote
  `null` for inputs that were unknown in the plan. Both are now refused.
- `--chdir` with a relative `--dir` handed Terraform a plan path it could not find.
- `random_string` was treated as a secret; its ID in the log is its value, so it now
  imports like any other resource.
- A failed state snapshot aborted the whole import run.
- `aws_db_instance`: with AWS provider v5+ the state ID is not the import ID; it now
  goes to the manual list. More AWS import ID formats, checked against the provider docs.
- azapi child resources got the resource group as `parent_id`.

### Added
- `gen` reads apply logs: IDs of resources the run created, minus what it destroyed;
  changes the log applied are dropped from the baseline.
- `inject` is resumable: resources that wait for a dependency are left for the next run
  (exit 3). Covers `null_resource` and `random_pet` through a generic rebuild, and keeps
  sensitivity marks.
- `verify`: a create the old plan also wanted is a REVIEW, not a STOP; reports root
  outputs that the next apply will write back.
- `diff` reports `sensitivity_only` changes.
- State push is refused if the state changed while the diff was on screen.
- `--var-file` / `--var` are accepted after the command name; `TF_DATA_DIR` is honoured;
  `doctor` lists credential variable names and exits 1 without a usable binary.
- CI job that runs a complete rescue against real Terraform and OpenTofu.

### Changed
- README states plainly what has and has not been proven in production.

## 0.1.0 - 2026-12-13

First public release.

- `gen`, `import`, `secret`, `inject`, `verify`, `diff`, `fix`, `doctor`, `profiles`
- Allowlisted Terraform runner and a typed-`yes` gate for the only state write
- Profiles: `common`, `azure` (battle-tested), `aws` (early)
- OpenTofu support via `--tf-bin tofu`
