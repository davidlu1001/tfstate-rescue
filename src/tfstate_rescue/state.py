"""Pure functions over Terraform state and plan JSON (no I/O, easy to test)."""

from __future__ import annotations

import copy
import difflib
import json
from collections.abc import Callable
from typing import Any

from tfstate_rescue.address import instance_address

Json = dict[str, Any]

# Attribute names whose values are never printed.
SECRET_KEYS = frozenset(
    {
        "administrator_password",
        "administrator_login_password",
        "result",
        "bcrypt_hash",
        "kube_config",
        "kube_config_raw",
        "kube_admin_config",
        "kube_admin_config_raw",
        "client_key",
        "client_certificate",
        "cluster_ca_certificate",
        "password",
        "primary_access_key",
        "secondary_access_key",
        "primary_connection_string",
        "secondary_connection_string",
        "private_key_pem",
        "private_key_openssh",
        "private_key_pem_pkcs8",
        "secret_string",
        "connection_string",
        "access_key",
        "secret_access_key",
        "value",
        "token",
    }
)
_SECRET_HINTS = ("password", "secret", "private_key", "connection_string", "access_key", "token")


def is_secret_key(key: str) -> bool:
    k = key.lower()
    return k in SECRET_KEYS or any(h in k for h in _SECRET_HINTS)


def mask(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: ("***" if is_secret_key(k) and v not in (None, "") else mask(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [mask(v) for v in obj]
    return obj


def masked_diff(before: Json, after: Json) -> str:
    a = json.dumps(mask(before), indent=2, sort_keys=True).splitlines()
    b = json.dumps(mask(after), indent=2, sort_keys=True).splitlines()
    return "\n".join(difflib.unified_diff(a, b, "state (before)", "state (after)", lineterm=""))


def instance_addr(resource: Json, instance: Json) -> str:
    return instance_address(
        resource.get("module", ""),
        resource.get("mode", "managed"),
        resource["type"],
        resource["name"],
        instance.get("index_key"),
    )


def count_instances(state: Json, address: str) -> int:
    return sum(
        1
        for r in state.get("resources", [])
        if r.get("mode") == "managed"
        for i in r.get("instances", [])
        if instance_addr(r, i) == address
    )


def set_attributes(state: Json, address: str, values: Json) -> Json:
    """Copy `values` into the attributes of exactly one managed instance; bump serial."""
    hits = count_instances(state, address)
    if hits != 1:
        raise ValueError(f"{address} matched {hits} instances in state (expected 1)")
    new = copy.deepcopy(state)
    for r in new.get("resources", []):
        if r.get("mode") != "managed":
            continue
        for inst in r.get("instances", []):
            if instance_addr(r, inst) == address:
                inst["attributes"].update(values)
    new["serial"] = int(new.get("serial", 0)) + 1
    return new


# --- plan helpers -----------------------------------------------------------------


def resource_change(plan: Json, address: str) -> Json | None:
    return next(
        (rc for rc in plan.get("resource_changes", []) if rc.get("address") == address), None
    )


def planned_actions(plan: Json) -> list[tuple[str, str]]:
    """(action, address) for everything that is not a no-op or a data read."""
    out = []
    for rc in plan.get("resource_changes", []):
        acts = rc.get("change", {}).get("actions", [])
        if acts in (["no-op"], ["read"]):
            continue
        out.append(("+".join(acts), rc["address"]))
    return sorted(out)


def attribute_diff(rc: Json) -> Json:
    """Changed top-level attributes; values of sensitive ones are withheld."""
    c = rc.get("change", {})
    before, after = c.get("before") or {}, c.get("after") or {}
    bs, as_ = c.get("before_sensitive") or {}, c.get("after_sensitive") or {}

    def sensitive(k: str) -> bool:
        return bool(bs.get(k)) or bool(as_.get(k)) or is_secret_key(k)

    changed, changed_sensitive = [], []
    for k in sorted(after):
        if before.get(k) == after.get(k):
            continue
        if sensitive(k):
            changed_sensitive.append(k)
        else:
            changed.append({"key": k, "before": before.get(k), "after": after.get(k)})
    unknown = sorted(k for k, v in (c.get("after_unknown") or {}).items() if v is True)
    return {
        "address": rc.get("address"),
        "actions": c.get("actions"),
        "replace_paths": c.get("replace_paths", []),
        "changed": changed,
        "changed_sensitive": changed_sensitive,
        "unknown_after_apply": unknown,
    }


# --- inject: rebuild non-importable resources from the plan --------------------------


def cty_type(v: Any) -> Any:
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int | float):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, dict):
        return ["object", {k: cty_type(x) for k, x in v.items()}]
    if isinstance(v, list):
        return ["tuple", [cty_type(x) for x in v]]
    return "dynamic"


def dyn(v: Any) -> Any:
    return None if v is None else {"value": v, "type": cty_type(v)}


def _terraform_data(after: Json, rid: str | None) -> Json:
    return {
        "id": rid,
        "input": dyn(after.get("input")),
        "output": dyn(after.get("input")),
        "triggers_replace": dyn(after.get("triggers_replace")),
    }


def _null_resource(after: Json, rid: str | None) -> Json:
    return {"id": rid, "triggers": after.get("triggers")}


def _azapi_update_resource(after: Json, _rid: str | None) -> Json:
    rid = after["resource_id"]
    parent = rid.rsplit("/providers/", 1)[0] if "/providers/" in rid else ""
    return {
        **after,
        "id": rid,
        "name": rid.rstrip("/").split("/")[-1],
        "parent_id": parent,
        "body": dyn(after.get("body")),
        "output": dyn({}),
        "sensitive_body": None,
    }


INJECTORS: dict[str, Callable[[Json, str | None], Json]] = {
    "terraform_data": _terraform_data,
    "null_resource": _null_resource,
    "azapi_update_resource": _azapi_update_resource,
}


def build_entry(rc: Json, ids: dict[str, str], schema: Json) -> Json:
    rtype = rc["type"]
    if rtype not in INJECTORS:
        raise ValueError(f"inject does not know how to build {rtype}")
    after = rc.get("change", {}).get("after") or {}
    attrs = INJECTORS[rtype](after, ids.get(rc["address"]))
    if not attrs.get("id"):
        raise ValueError(f"{rc['address']}: no id (is it in the tsv?)")
    pname = rc["provider_name"]
    version = (
        schema.get("provider_schemas", {})
        .get(pname, {})
        .get("resource_schemas", {})
        .get(rtype, {})
        .get("version", 0)
    )
    instance: Json = {"schema_version": version, "attributes": attrs, "sensitive_attributes": []}
    if "index" in rc:
        instance["index_key"] = rc["index"]
    entry: Json = {
        "mode": "managed",
        "type": rtype,
        "name": rc["name"],
        "provider": f'provider["{pname}"]',
        "instances": [instance],
    }
    if rc.get("module_address"):
        entry["module"] = rc["module_address"]
    return entry


def merge_entries(state: Json, entries: list[Json]) -> Json:
    """Add resources (or instances of an existing resource block); bump serial."""
    new = copy.deepcopy(state)
    resources = new.setdefault("resources", [])
    for e in entries:
        same = next(
            (
                r
                for r in resources
                if r.get("mode") == e["mode"]
                and r["type"] == e["type"]
                and r["name"] == e["name"]
                and r.get("module", "") == e.get("module", "")
            ),
            None,
        )
        if same is None:
            resources.append(copy.deepcopy(e))
        else:
            same["instances"].extend(copy.deepcopy(e["instances"]))
    new["serial"] = int(new.get("serial", 0)) + 1
    return new
