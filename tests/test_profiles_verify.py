import pytest

from tfstate_rescue.profiles import Category, build_rules, builtin_names, detect, load_builtin
from tfstate_rescue.verify import Level, evaluate, overall


@pytest.fixture
def rules():
    return build_rules(["azure", "aws"])


def test_builtin_profiles_load():
    assert {"common", "azure", "aws"} <= set(builtin_names())
    for n in builtin_names():
        assert load_builtin(n).name == n


@pytest.mark.parametrize(
    ("rtype", "cat"),
    [
        ("azurerm_resource_group", Category.AUTO),
        ("random_password", Category.SECRET),
        ("terraform_data", Category.INJECT),
        ("azapi_update_resource", Category.INJECT),
        ("azurecaf_name", Category.STATE_ONLY),
        ("tls_private_key", Category.NO_IMPORT),
        ("aws_route_table_association", Category.MANUAL),
    ],
)
def test_category(rules, rtype, cat):
    assert rules.category(rtype) is cat


def test_detect_by_lock_and_type():
    lock = 'provider "registry.terraform.io/hashicorp/aws" {'
    assert detect([], lock) == ["common", "aws"]
    assert detect(["module.x.azurerm_key_vault.this"]) == ["common", "azure"]
    # a module *named* like a provider must not trigger detection
    assert detect(["module.aws_network.null_resource.x"]) == ["common"]


def test_extras_and_globs():
    r = build_rules([], critical=["google_sql_*"], skip=["kubernetes_*"])
    assert r.is_critical("google_sql_database_instance")
    assert r.category("kubernetes_namespace") is Category.NO_IMPORT


def test_unknown_profile():
    with pytest.raises(ValueError, match="unknown profile"):
        build_rules(["nope"])


BASE = {
    ("update", "module.st.azurerm_storage_account.this"),
    ("update", "module.kv.azurerm_key_vault.this"),
}


@pytest.mark.parametrize(
    ("action", "addr", "level"),
    [
        ("update", "module.st.azurerm_storage_account.this", Level.OK),
        ("create", "module.caf.azurecaf_name.st", Level.OK),
        ("update", "module.rg.azurerm_resource_group.this", Level.REVIEW),
        ("create", "module.aks.terraform_data.keeper", Level.REVIEW),
        ("update", "module.kv.azurerm_key_vault.this", Level.REVIEW),
        ("update", "module.kv.azurerm_key_vault.other", Level.STOP),
        ("delete+create", "aws_vpc.main", Level.STOP),
        ("create+delete", "aws_vpc.main", Level.STOP),
        ("delete", "aws_vpc.main", Level.STOP),
        ("create", "module.st.azurerm_storage_account.new", Level.STOP),
        ("create", "random_password.db", Level.STOP),
        ("forget", "aws_vpc.main", Level.STOP),
    ],
)
def test_verify_rules(rules, action, addr, level):
    (f,) = evaluate([(action, addr)], BASE, rules)
    assert f.level is level, f.reason


def test_overall_and_exit_codes(rules):
    assert overall([]) is Level.OK
    fs = evaluate([("update", "a_b.c"), ("delete", "a_b.d")], set(), rules)
    assert overall(fs) is Level.STOP
    assert (int(Level.OK), int(Level.STOP), int(Level.REVIEW)) == (0, 1, 3)
