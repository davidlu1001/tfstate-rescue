#!/usr/bin/env bash
# Lose a Terraform state and rebuild it on your own machine. No cloud account, about
# two minutes. Everything happens in a temporary directory.
#
#   ./run.sh                      uses terraform and tfstate-rescue from PATH
#   TF_BIN=tofu ./run.sh          OpenTofu
#
# The demo answers the "Type yes" confirmations for you so it can run unattended.
# In a real rescue you read the diff first.
set -euo pipefail

TF="${TF_BIN:-terraform}"
RESCUE="${RESCUE:-tfstate-rescue}"
HERE=$(cd "$(dirname "$0")" && pwd)
WORK=$(mktemp -d)
export TFR_DIR="$WORK/private" TF_IN_AUTOMATION=1
on_exit() {
  local code=$?
  [ "$code" = 0 ] || echo "::error::local demo failed (exit $code) - see the step above"
}
trap on_exit EXIT

step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
rescue() { "$RESCUE" --tf-bin "$TF" "$@"; }
# expect <exit code> <command...>: fail unless the command exits with that code
expect() { local want=$1 got=0; shift; "$@" || got=$?; [ "$got" = "$want" ] || { echo "expected exit $want, got $got"; exit 1; }; }

cp -r "$HERE/stack" "$WORK/stack"
cd "$WORK/stack"

step "1. Build the stack (random, null, terraform_data: nothing leaves this machine)"
"$TF" init -input=false >/dev/null
"$TF" apply -auto-approve -input=false >"$WORK/apply.log"
tail -n 1 "$WORK/apply.log"
DEMO_PW=$("$TF" output -raw db_password)   # in real life this sits in your secret store
export DEMO_PW
cp terraform.tfstate "$WORK/original.tfstate"

step "2. The incident: the state is gone"
rm -f terraform.tfstate terraform.tfstate.backup
"$TF" plan -input=false -no-color | grep 'Plan:' || true   # Terraform wants to create it all

step "3. gen: read addresses and IDs out of the last apply log"
rescue gen "$WORK/apply.log" demo

step "4. preview: a true dry run (asks the provider about every ID, writes nothing)"
expect 3 rescue preview demo.tsv
[ ! -e terraform.tfstate ] && echo "(still no state file: nothing was written)"

step "5. import everything that can be imported"
rescue import demo.tsv

step "6. secret: the import ID of a random_password is the password"
rescue secret random_password.db env:DEMO_PW

step "7. verify: the to-do list (STOP is expected here)"
expect 1 rescue verify demo.baseline

step "8. diff, then fix: import cannot read generation parameters back"
rescue diff random_string.suffix
echo yes | rescue fix random_string.suffix special upper >/dev/null
echo yes | rescue fix random_password.db override_special >/dev/null
echo "(two fixes pushed, each after a backup)"

step "9. inject what cannot be imported, until nothing is left"
echo yes | expect 3 rescue inject demo.tsv >/dev/null   # two wait for random_pet's ID
echo yes | rescue inject demo.tsv >/dev/null
rescue inject demo.tsv

step "10. verify again: clean"
rescue verify demo.baseline

step "11. Proof: a real apply finds nothing to add, change or destroy"
"$TF" apply -auto-approve -input=false -no-color >"$WORK/final-apply.log"
grep '0 added, 0 changed, 0 destroyed' "$WORK/final-apply.log"
[ "$("$TF" state list | wc -l)" -eq 11 ]

step "12. report: the record for your change ticket"
rescue report >"$WORK/report.md"
sed -n '1,24p' "$WORK/report.md"
echo "(full report: $WORK/report.md)"

step "Done. Scratch files are in $WORK (delete it when you have looked around)"
