import json

import pytest

from tfstate_rescue.state import (
    attribute_diff,
    azure_parent_id,
    build_entry,
    count_instances,
    mask,
    masked_diff,
    merge_entries,
    output_changes,
    planned_actions,
    sensitive_paths,
    set_attributes,
    unknown_blockers,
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
    assert td["instances"][0]["schema_version"] == 0  # built in: not in the provider schema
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
    with pytest.raises(ValueError, match="no id"):
        build_entry(inject_plan["resource_changes"][0], {"x": "none"}, {})


NULL = "registry.terraform.io/hashicorp/null"
NULL_SCHEMA = {
    "provider_schemas": {
        NULL: {
            "resource_schemas": {
                "null_resource": {
                    "version": 0,
                    "block": {"attributes": {"triggers": {"type": ["map", "string"]}}},
                }
            }
        }
    }
}


def null_rc(**change):
    base = {"actions": ["create"], "after": {"triggers": {"k": "v"}}, "after_unknown": {"id": True}}
    return {
        "address": "null_resource.boot",
        "type": "null_resource",
        "name": "boot",
        "provider_name": NULL,
        "change": {**base, **change},
    }


def test_generic_injector_for_id_only_resources():
    e = build_entry(null_rc(), {"null_resource.boot": "42"}, NULL_SCHEMA)
    assert e["instances"][0]["attributes"] == {"triggers": {"k": "v"}, "id": "42"}
    assert e["provider"] == f'provider["{NULL}"]'
    assert "module" not in e


def test_unknown_inputs_block_injection():
    rc = null_rc(after={}, after_unknown={"id": True, "triggers": {"k": True}})
    assert unknown_blockers(rc) == ["triggers"]
    with pytest.raises(ValueError, match="unknown until apply: triggers"):
        build_entry(rc, {"null_resource.boot": "42"}, NULL_SCHEMA)
    # known-but-nested "false" entries are not blockers
    assert unknown_blockers(null_rc(after_unknown={"id": True, "triggers": {"k": False}})) == []


def test_schema_version_is_required_for_provider_resources():
    with pytest.raises(ValueError, match="no provider schema"):
        build_entry(null_rc(), {"null_resource.boot": "42"}, {})


def test_sensitivity_marks_are_carried_into_state():
    rc = null_rc(after_sensitive={"triggers": {"k": True}, "id": False})
    e = build_entry(rc, {"null_resource.boot": "42"}, NULL_SCHEMA)
    assert e["instances"][0]["sensitive_attributes"] == [
        [
            {"type": "get_attr", "value": "triggers"},
            {"type": "index", "value": {"value": "k", "type": "string"}},
        ]
    ]


def test_sensitive_paths_shapes():
    assert sensitive_paths(True) == [[]]
    assert sensitive_paths(False) == []
    assert sensitive_paths({"a": {"b": True}}) == [
        [{"type": "get_attr", "value": "a"}, {"type": "get_attr", "value": "b"}]
    ]
    assert sensitive_paths([False, True], ["list", "string"]) == [
        [{"type": "index", "value": {"value": 1, "type": "number"}}]
    ]
    assert sensitive_paths([True], ["set", "string"]) == []


@pytest.mark.parametrize(
    ("rid", "parent"),
    [
        (
            "/subscriptions/s/resourceGroups/rg/providers/Microsoft.X/clusters/c",
            "/subscriptions/s/resourceGroups/rg",
        ),
        (
            "/subscriptions/s/resourceGroups/rg/providers/Microsoft.X/clusters/c/agentPools/p",
            "/subscriptions/s/resourceGroups/rg/providers/Microsoft.X/clusters/c",
        ),
        (
            "/subscriptions/s/providers/Microsoft.Authorization/roleAssignments/r",
            "/subscriptions/s",
        ),
        ("not-an-arm-id", ""),
    ],
)
def test_azure_parent_id(rid, parent):
    assert azure_parent_id(rid) == parent


def test_azapi_needs_resource_id(inject_plan):
    rc = inject_plan["resource_changes"][1]
    rc["change"]["after"].pop("resource_id")
    with pytest.raises(ValueError, match="resource_id"):
        build_entry(rc, {}, {"provider_schemas": {}})


def test_diff_reports_sensitivity_only_changes():
    rc = {
        "address": "x_y.z",
        "change": {
            "actions": ["update"],
            "before": {"settings": {"k": "v"}},
            "after": {"settings": {"k": "v"}},
            "before_sensitive": {"settings": {}},
            "after_sensitive": {"settings": {"k": True}},
        },
    }
    d = attribute_diff(rc)
    assert d["changed"] == []
    assert d["sensitivity_only"] == ["settings"]


def test_output_changes():
    plan = {"output_changes": {"a": {"actions": ["create"]}, "b": {"actions": ["no-op"]}}}
    assert output_changes(plan) == ["a"]
    assert output_changes({}) == []


def test_hcl_string_is_a_plain_literal():
    from tfstate_rescue.preview import hcl_string, render_import_blocks

    assert hcl_string('a"b\\c') == '"a\\"b\\\\c"'
    assert hcl_string("${x} %{y}") == '"$${x} %%{y}"'  # never interpolated
    text = render_import_blocks([('module.m["a.b"].x_y.z', "-id")])
    assert 'to = module.m["a.b"].x_y.z\n  id = "-id"' in text


def test_masking_shows_dynamic_payloads_but_hides_marked_attributes(state):
    keeper = {
        "mode": "managed",
        "type": "terraform_data",
        "name": "k",
        "provider": 'provider["terraform.io/builtin/terraform"]',
        "instances": [
            {
                "attributes": {
                    "id": "1",
                    "input": {"value": "hunter2", "type": "string"},
                    "triggers_replace": {"value": "1.35", "type": "string"},
                },
                "sensitive_attributes": [[{"type": "get_attr", "value": "input"}]],
            },
        ],
    }
    after = {**state, "resources": [*state["resources"], keeper]}
    d = masked_diff(state, after)
    assert "hunter2" not in d  # marked sensitive in the state itself
    assert '"value": "1.35"' in d  # a reviewer must be able to see what is injected
