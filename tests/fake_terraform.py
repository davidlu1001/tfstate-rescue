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
        print(Path(env["FAKE_STATE_JSON"]).read_text())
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
        for a in argv:
            if a.startswith("-out="):
                Path(a[5:]).write_text("fake plan")
        print("Plan: fake")
    elif cmd == "show":
        print(Path(env["FAKE_PLAN_JSON"]).read_text())
    elif cmd == "providers":
        print(
            json.dumps(
                {
                    "format_version": "1.0",
                    "provider_schemas": {
                        "registry.terraform.io/azure/azapi": {
                            "resource_schemas": {"azapi_update_resource": {"version": 2}}
                        }
                    },
                }
            )
        )
    else:
        print(f"fake terraform: unexpected {argv}", file=sys.stderr)
        return 9
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
