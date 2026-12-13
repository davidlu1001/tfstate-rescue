"""A true dry run: plan the imports through temporary `import` blocks.

`terraform plan` with import blocks shows, for every resource, whether the ID exists and
what the plan would look like after the import - without writing anything to the state.
Needs Terraform 1.5+ or OpenTofu 1.6+.
"""

from __future__ import annotations

from typing import Any

PREVIEW_FILE = "tfstate_rescue_preview_imports.tf"
_HEADER = (
    "# Temporary file written by `tfstate-rescue preview`. It is deleted when the preview\n"
    "# ends. If you find it later, the preview was interrupted: delete it.\n"
)


def hcl_string(value: str) -> str:
    """Quote a literal for HCL: no interpolation, no template directives."""
    out = value.replace("\\", "\\\\").replace('"', '\\"')
    out = out.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    out = out.replace("${", "$${").replace("%{", "%%{")
    return f'"{out}"'


def render_import_blocks(rows: list[tuple[str, str]]) -> str:
    blocks = [f"import {{\n  to = {addr}\n  id = {hcl_string(rid)}\n}}\n" for addr, rid in rows]
    return _HEADER + "\n" + "\n".join(blocks)


def import_outcomes(plan: dict[str, Any], addresses: set[str]) -> dict[str, str]:
    """address -> planned action after the import ("no-op" means it imports cleanly)."""
    found = {}
    for rc in plan.get("resource_changes", []):
        if rc.get("address") in addresses:
            found[rc["address"]] = "+".join(rc.get("change", {}).get("actions", []))
    return found
