"""Test double for the terraform binary: records every call, never touches a cloud.

Behaviour is driven by environment variables set in conftest.py.
"""

import json
import os
import shutil
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    env = os.environ
    with Path(env["FAKE_LOG"]).open("a") as fh:
        fh.write(json.dumps(argv) + "\n")
    state_list = Path(env["FAKE_STATE"])
    cmd = argv[0] if argv else ""
    if cmd == "version":
        print("Terraform v1.11.1")
    elif cmd == "state" and argv[1] == "list":
        if state_list.exists():
            print(state_list.read_text(), end="")
    elif cmd == "state" and argv[1] == "pull":
        text = Path(env["FAKE_STATE_JSON"]).read_text()
        counter = env.get("FAKE_BUMP_SERIAL_AFTER")  # simulate someone else writing the state
        if counter:
            n = int(Path(counter).read_text()) + 1
            Path(counter).write_text(str(n))
            if n > 1:
                text = text.replace('"serial":5', '"serial":9')
        print(text)
    elif cmd == "state" and argv[1] == "push":
        shutil.copy(argv[-1], env["FAKE_PUSHED"])
    elif cmd == "import":
        addr, rid = argv[-2], argv[-1]
        if rid.startswith("FAIL"):
            print(f"Error: Cannot import non-existent remote object ({rid})", file=sys.stderr)
            return 1
        with state_list.open("a") as fh:
            fh.write(addr + "\n")
        print(f"Import successful! {addr}")
    elif cmd == "plan":
        blocks = Path("tfstate_rescue_preview_imports.tf")
        if blocks.exists() and env.get("FAKE_SEEN_IMPORTS"):
            shutil.copy(blocks, env["FAKE_SEEN_IMPORTS"])
        for a in argv:
            if a.startswith("-out="):
                Path(a[5:]).write_text("fake plan")
        print("Plan: fake")
    elif cmd == "show":
        print(Path(env["FAKE_PLAN_JSON"]).read_text())
    elif cmd == "providers":
        versions = {
            "registry.terraform.io/azure/azapi": {"azapi_update_resource": 2},
            "registry.terraform.io/hashicorp/null": {"null_resource": 0},
            "registry.terraform.io/hashicorp/random": {"random_pet": 0},
        }
        schemas = {
            prov: {"resource_schemas": {t: {"version": v, "block": {}} for t, v in types.items()}}
            for prov, types in versions.items()
        }
        print(json.dumps({"format_version": "1.0", "provider_schemas": schemas}))
    else:
        print(f"fake terraform: unexpected {argv}", file=sys.stderr)
        return 9
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
