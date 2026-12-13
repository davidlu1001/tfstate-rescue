# A small stack that needs no cloud account, yet has every awkward case of a real rescue:
#   random_string   imports from the log, but import cannot read its parameters back (fix)
#   random_password its import ID is the secret itself (secret)
#   module.m        for_each keys with a dot in them
#   random_pet, null_resource, terraform_data   cannot be imported at all (inject)
terraform {
  required_providers {
    random = { source = "hashicorp/random" }
    null   = { source = "hashicorp/null" }
  }
}

resource "random_pet" "name" {
  length = 2
}

resource "random_string" "suffix" {
  length  = 8
  special = false
  upper   = false
}

resource "random_string" "dash" {
  length = 8
}

resource "random_password" "db" {
  length           = 20
  override_special = "_%@"
}

module "m" {
  source   = "./mod"
  for_each = toset(["a.b", "c"])
}

resource "null_resource" "boot" {
  triggers = { pet = random_pet.name.id }
}

resource "terraform_data" "keeper" {
  input            = random_string.suffix.result
  triggers_replace = [random_pet.name.id]
}

resource "terraform_data" "secret_keeper" {
  input = random_password.db.result
}

output "pet" {
  value = random_pet.name.id
}

# Stands in for your secret store: the demo reads the password here before the "incident".
output "db_password" {
  value     = random_password.db.result
  sensitive = true
}
