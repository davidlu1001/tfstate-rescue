import json

import pytest

from tfstate_rescue.state import (
    attribute_diff,
    build_entry,
    count_instances,
    mask,
    masked_diff,
    merge_entries,
    planned_actions,
    set_attributes,
)

from .conftest import FIXTURES

RG = "module.rg.azurerm_resource_group.this"


@pytest.fixture
def state():
    return json.loads((FIXTURES / "state-min.json").read_text())


@pytest.fixture
def inject_plan():
    return json.loads((FIXTURES / "plan-inject.json").read_text())


def test_set_attributes(state):
    new = set_attributes(state, RG, {"tags": {"a": "b"}})
    assert new["serial"] == state["serial"] + 1
    assert new["resources"][0]["instances"][0]["attributes"]["tags"] == {"a": "b"}
    assert state["resources"][0]["instances"][0]["attributes"]["tags"] == {}  # input untouched


def test_set_attributes_needs_exactly_one_match(state):
    with pytest.raises(ValueError, match="matched 0"):
        set_attributes(state, "module.rg.azurerm_resource_group.other", {})


def test_mask_hides_secret_values_only():
    m = mask(
        {
            "administrator_password": "p",
            "kube_config": [{"raw": 1}],
            "name": "x",
            "nested": {"client_secret": "s"},
            "password": None,
        }
    )
    assert m == {
        "administrator_password": "***",
        "kube_config": "***",
        "name": "x",
        "nested": {"client_secret": "***"},
        "password": None,
    }


def test_masked_diff_never_leaks(state):
    after = set_attributes(state, RG, {"administrator_password": "hunter2", "sku": "B1"})
    d = masked_diff(state, after)
    assert "hunter2" not in d
    assert '"sku": "B1"' in d


def test_planned_actions_skips_noop_and_read():
    plan = json.loads((FIXTURES / "plan-clean.json").read_text())
    assert planned_actions(plan) == [
        ("create", "module.caf.azurecaf_name.st"),
        ("update", "module.st.azurerm_storage_account.this"),
    ]


def test_attribute_diff_withholds_sensitive():
    rc = {
        "address": "x_y.z",
        "change": {
            "actions": ["update"],
            "before": {"a": 1, "password": "old", "k": "same"},
            "after": {"a": 2, "password": "new", "k": "same"},
            "after_unknown": {"id": True},
        },
    }
    d = attribute_diff(rc)
    assert d["changed"] == [{"key": "a", "before": 1, "after": 2}]
    assert d["changed_sensitive"] == ["password"]
    assert d["unknown_after_apply"] == ["id"]
    assert "new" not in json.dumps(d)


def test_build_and_merge_inject_entries(state, inject_plan):
    ids = {"module.aks.terraform_data.kubernetes_version_keeper": "1111"}
    schema = {
        "provider_schemas": {
            "registry.terraform.io/azure/azapi": {
                "resource_schemas": {"azapi_update_resource": {"version": 2}}
            }
        }
    }
    entries = [build_entry(rc, ids, schema) for rc in inject_plan["resource_changes"]]
    td, az = entries
    assert td["module"] == "module.aks"
    assert td["provider"] == 'provider["terraform.io/builtin/terraform"]'
    assert td["instances"][0]["attributes"]["id"] == "1111"
    assert td["instances"][0]["attributes"]["triggers_replace"] == {
        "value": "1.35",
        "type": "string",
    }
    assert az["instances"][0]["schema_version"] == 2
    assert az["instances"][0]["index_key"] == 0
    attrs = az["instances"][0]["attributes"]
    assert (
        attrs["parent_id"]
        == "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-demo"
    )
    assert attrs["name"] == "aks-demo"
    assert attrs["body"]["type"][0] == "object"

    merged = merge_entries(state, entries)
    assert merged["serial"] == state["serial"] + 1
    assert len(merged["resources"]) == 3
    assert (
        count_instances(merged, "module.aks.azapi_update_resource.aks_cluster_post_create[0]") == 1
    )
    # adding another instance of an existing block extends it instead of duplicating the block
    again = merge_entries(merged, [{**az, "instances": [{**az["instances"][0], "index_key": 1}]}])
    assert len(again["resources"]) == 3
    assert (
        count_instances(again, "module.aks.azapi_update_resource.aks_cluster_post_create[1]") == 1
    )


def test_build_entry_needs_id(inject_plan):
    with pytest.raises(ValueError, match="no id"):
        build_entry(inject_plan["resource_changes"][0], {}, {})


def test_build_entry_unknown_type():
    rc = {
        "address": "x_y.z",
        "type": "x_y",
        "name": "z",
        "provider_name": "p",
        "change": {"after": {}},
    }
    with pytest.raises(ValueError, match="does not know"):
        build_entry(rc, {}, {})
