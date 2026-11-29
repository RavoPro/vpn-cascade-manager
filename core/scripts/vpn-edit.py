#!/usr/bin/env python3

import argparse
import json
import fcntl
import runpy
import subprocess
from pathlib import Path

BASE = Path("/etc/vpn-cascade")
REGISTRY = BASE / "servers.json"

atomic_write = runpy.run_path(
    "/usr/local/sbin/vpn-provision.py"
)["atomic_write"]


def edit(name, label, priority, auto, plan=False):

    old = REGISTRY.read_bytes()
    servers = json.loads(old)

    if name not in servers:
        raise ValueError("Server not found")

    label = label.strip()

    if not 1 <= len(label) <= 80 or not label.isprintable():
        raise ValueError("Invalid server name")

    if label.casefold() == "adm07":
        raise ValueError("Reserved name")

    for key, config in servers.items():
        if key != name and config.get(
            "label", key
        ).casefold() == label.casefold():
            raise ValueError("Duplicate server name")

    if not 1 <= priority <= len(servers):
        raise ValueError("Invalid priority")

    ordered = sorted(
        servers,
        key=lambda key: servers[key]["priority"]
    )

    ordered.remove(name)
    ordered.insert(priority - 1, name)

    servers[name]["label"] = label
    servers[name]["auto"] = auto

    updated = {}

    for position, key in enumerate(ordered, 1):
        servers[key]["priority"] = position
        updated[key] = servers[key]

    if plan:
        print(json.dumps(
            updated, indent=2, ensure_ascii=False
        ))
        print("EDIT PLAN: OK")
        return

    atomic_write(
        REGISTRY,
        json.dumps(
            updated, indent=2, ensure_ascii=False
        ).encode()
    )

    try:
        subprocess.run(
            ["systemctl", "restart", "vpn-failover.service"],
            check=True,
            timeout=30
        )
    except Exception:
        atomic_write(REGISTRY, old)

        subprocess.run(
            ["systemctl", "restart", "vpn-failover.service"],
            check=True,
            timeout=30
        )
        raise

    print("SERVER UPDATED")


if __name__ == "__main__":

    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("name")
    parser.add_argument("label")
    parser.add_argument("priority", type=int)
    parser.add_argument("auto", choices=["true", "false"])
    args = parser.parse_args()

    with open(BASE / "provision.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if Path("/etc/vpn-cascade/config-save.pending.json").exists():
            raise RuntimeError("Pending recovery exists")

        edit(
            args.name,
            args.label,
            args.priority,
            args.auto == "true",
            args.plan
        )
