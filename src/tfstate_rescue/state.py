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
    """Hide values whose attribute name says they are secret."""
    if isinstance(obj, dict):
        if set(obj) == {"value", "type"}:
            # How state stores a dynamically typed value (terraform_data.input, azapi body).
            # "value" is the payload here, not a secret called value: look inside it.
            return {"type": obj["type"], "value": mask(obj["value"])}
        return {
            k: ("***" if is_secret_key(k) and v not in (None, "") else mask(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [mask(v) for v in obj]
    return obj


def mask_state(state: Json) -> Json:
    """`mask`, plus every attribute the state itself marks as sensitive."""
    out: Json = mask(state)
    for res_in, res_out in zip(state.get("resources", []), out.get("resources", []), strict=True):
        pairs = zip(res_in.get("instances", []), res_out.get("instances", []), strict=True)
        for inst_in, inst_out in pairs:
            attrs = inst_out.get("attributes")
            if not isinstance(attrs, dict):
                continue
            for path in inst_in.get("sensitive_attributes") or []:
                top = path[0].get("value") if path and isinstance(path[0], dict) else None
                if isinstance(top, str) and attrs.get(top) not in (None, ""):
                    attrs[top] = "***"
    return out


def masked_diff(before: Json, after: Json) -> str:
    a = json.dumps(mask_state(before), indent=2, sort_keys=True).splitlines()
    b = json.dumps(mask_state(after), indent=2, sort_keys=True).splitlines()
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
        return _any_true(bs.get(k)) or _any_true(as_.get(k)) or is_secret_key(k)

    changed, changed_sensitive = [], []
    for k in sorted(after):
        if before.get(k) == after.get(k):
            continue
        if sensitive(k):
            changed_sensitive.append(k)
        else:
            changed.append({"key": k, "before": before.get(k), "after": after.get(k)})
    unknown = sorted(k for k, v in (c.get("after_unknown") or {}).items() if _any_true(v))
    # Same value, different sensitivity marks: Terraform reports an in-place update that
    # changes nothing in the cloud. Normal right after an import; the next apply settles it.
    marks_only = sorted(
        k
        for k in after
        if before.get(k) == after.get(k) and _any_true(bs.get(k)) != _any_true(as_.get(k))
    )
    return {
        "address": rc.get("address"),
        "actions": c.get("actions"),
        "replace_paths": c.get("replace_paths", []),
        "changed": changed,
        "changed_sensitive": changed_sensitive,
        "sensitivity_only": marks_only,
        "unknown_after_apply": unknown,
    }


def output_changes(plan: Json) -> list[str]:
    """Names of root outputs the next apply will write (state has none after a rebuild)."""
    return sorted(
        name
        for name, ch in (plan.get("output_changes") or {}).items()
        if ch.get("actions") not in (["no-op"], None)
    )


def _any_true(x: Any) -> bool:
    if isinstance(x, dict):
        return any(_any_true(v) for v in x.values())
    if isinstance(x, list):
        return any(_any_true(v) for v in x)
    return x is True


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


def azure_parent_id(resource_id: str) -> str:
    """Parent of an ARM resource ID: the scope for a top-level type, else the parent resource."""
    head, sep, tail = resource_id.rpartition("/providers/")
    if not sep:
        return ""
    parts = tail.strip("/").split("/")  # namespace, type, name[, type, name ...]
    if len(parts) <= 3:
        return head
    return f"{head}/providers/{'/'.join(parts[:-2])}"


def _azapi_update_resource(after: Json, _rid: str | None) -> Json:
    rid = after.get("resource_id")
    if not rid:
        raise ValueError("azapi_update_resource needs a known resource_id to be injected")
    return {
        **after,
        "id": rid,
        "name": rid.rstrip("/").split("/")[-1],
        "parent_id": azure_parent_id(rid),
        "body": dyn(after.get("body")),
        "output": dyn({}),
        "sensitive_body": None,
    }


def _generic(after: Json, rid: str | None) -> Json:
    """For types whose ID is the only value the plan cannot know (null_resource, random_pet)."""
    return {**after, "id": rid}


INJECTORS: dict[str, Callable[[Json, str | None], Json]] = {
    "terraform_data": _terraform_data,
    "azapi_update_resource": _azapi_update_resource,
}
# Attributes that may be unknown in the plan and are still safe to rebuild.
ALLOWED_UNKNOWN: dict[str, frozenset[str]] = {
    "terraform_data": frozenset({"id", "output"}),
    "azapi_update_resource": frozenset({"id", "output", "name", "parent_id"}),
}
DEFAULT_ALLOWED_UNKNOWN = frozenset({"id"})
# Built into Terraform itself, so `providers schema` may not list it.
BUILTIN_SCHEMA_VERSION = {"terraform_data": 0}


def unknown_blockers(rc: Json) -> list[str]:
    """Attributes whose planned value is unknown, so the resource cannot be rebuilt yet.

    Usually they depend on another resource that is not in state: import or inject that
    one first, then run inject again.
    """
    allowed = ALLOWED_UNKNOWN.get(rc["type"], DEFAULT_ALLOWED_UNKNOWN)
    unknown = rc.get("change", {}).get("after_unknown") or {}
    return sorted(k for k, v in unknown.items() if k not in allowed and _any_true(v))


def _resource_schema(schema: Json, provider: str, rtype: str) -> Json | None:
    resources: dict[str, Json] = (
        schema.get("provider_schemas", {}).get(provider, {}).get("resource_schemas", {})
    )
    return resources.get(rtype)


def sensitive_paths(sens: Any, typ: Any = "dynamic") -> list[list[Json]]:
    """Convert a plan's `after_sensitive` value into state `sensitive_attributes` paths."""
    if sens is True:
        return [[]]
    kind = typ[0] if isinstance(typ, list) else typ
    paths: list[list[Json]] = []
    if isinstance(sens, dict):
        for key, sub in sens.items():
            if kind == "map":
                step = {"type": "index", "value": {"value": key, "type": "string"}}
                sub_type = typ[1]
            else:
                step = {"type": "get_attr", "value": key}
                sub_type = typ[1].get(key, "dynamic") if kind == "object" else "dynamic"
            paths += [[step, *rest] for rest in sensitive_paths(sub, sub_type)]
    elif isinstance(sens, list) and kind != "set":  # a set cannot be indexed
        for i, sub in enumerate(sens):
            step = {"type": "index", "value": {"value": i, "type": "number"}}
            sub_type = typ[1] if kind == "list" else "dynamic"
            if kind == "tuple" and i < len(typ[1]):
                sub_type = typ[1][i]
            paths += [[step, *rest] for rest in sensitive_paths(sub, sub_type)]
    return paths


def build_entry(rc: Json, ids: dict[str, str], schema: Json) -> Json:
    """State entry for one planned-create resource that cannot be imported."""
    rtype, pname, change = rc["type"], rc["provider_name"], rc.get("change", {})
    blockers = unknown_blockers(rc)
    if blockers:
        raise ValueError(f"{rc['address']}: unknown until apply: {', '.join(blockers)}")
    after = change.get("after") or {}
    rid = ids.get(rc["address"]) or None
    attrs = INJECTORS.get(rtype, _generic)(after, None if rid in ("none", "TODO") else rid)
    if not attrs.get("id"):
        raise ValueError(f"{rc['address']}: no id (is it in the tsv?)")

    rschema = _resource_schema(schema, pname, rtype)
    if rschema is not None:
        version = rschema.get("version", 0)
    elif rtype in BUILTIN_SCHEMA_VERSION:
        version = BUILTIN_SCHEMA_VERSION[rtype]
    else:
        raise ValueError(
            f"{rc['address']}: no provider schema for {rtype} (did `terraform init` complete?) "
            "- cannot tell which schema version to write"
        )
    attr_types = {
        name: spec.get("type", "dynamic")
        for name, spec in ((rschema or {}).get("block", {}).get("attributes") or {}).items()
    }
    marks: list[list[Json]] = []
    for key, sens in sorted((change.get("after_sensitive") or {}).items()):
        if attrs.get(key) is None:
            continue
        step = {"type": "get_attr", "value": key}
        marks += [[step, *rest] for rest in sensitive_paths(sens, attr_types.get(key, "dynamic"))]

    instance: Json = {"schema_version": version, "attributes": attrs, "sensitive_attributes": marks}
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
