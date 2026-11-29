#!/usr/bin/env python3

import json
import sys
import fcntl
import runpy
import subprocess
from pathlib import Path
from vpn_history import record

BASE = Path("/etc/vpn-cascade")
REGISTRY = BASE / "servers.json"

atomic_write = runpy.run_path(
    "/usr/local/sbin/vpn-config-journal.py"
)["atomic_write"]


def reorder(servers, before, order):

    ordered = sorted(
        servers,
        key=lambda key: servers[key]["priority"]
    )

    enabled = [
        key for key in ordered
        if servers[key]["auto"]
    ]

    disabled = [
        key for key in ordered
        if not servers[key]["auto"]
    ]

    for value in (before, order):
        if not isinstance(value, list):
            raise ValueError("Invalid order")

        if not all(isinstance(x, str) for x in value):
            raise ValueError("Invalid server ID")

    if before != enabled:
        raise ValueError("Server order changed. Refresh page")

    if len(order) != len(enabled) or set(order) != set(enabled):
        raise ValueError("Invalid server order")

    if order == enabled:
        return servers

    updated = {}

    for position, key in enumerate(order + disabled, 1):
        updated[key] = dict(
            servers[key], priority=position
        )

    return updated


def restart_failover():
    subprocess.run(
        ["systemctl", "restart", "vpn-failover.service"],
        check=True,
        timeout=30
    )


def apply_order(before, order):

    old = REGISTRY.read_bytes()
    servers = json.loads(old)

    updated = reorder(servers, before, order)

    if updated == servers:
        print("NO CHANGES")
        return

    atomic_write(
        REGISTRY,
        json.dumps(
            updated, indent=2, ensure_ascii=False
        ).encode()
    )

    try:
        restart_failover()

    except Exception:
        atomic_write(REGISTRY, old)
        restart_failover()

        record(
            "Изменение приоритетов",
            "ERROR",
            "adm07",
            "Восстановлен предыдущий порядок"
        )
        raise

    message = "; ".join(
        f'{config["priority"]}. {config.get("label", key)}'
        for key, config in updated.items()
    )

    record(
        "Изменение приоритетов",
        "SUCCESS",
        "adm07",
        message
    )

    print("PRIORITIES UPDATED")


if __name__ == "__main__":

    raw = sys.stdin.buffer.read(32769)

    if len(raw) > 32768:
        raise ValueError("Request too large")

    data = json.loads(raw)

    with open(BASE / "provision.lock", "a") as lock:

        fcntl.flock(lock, fcntl.LOCK_EX)

        if (BASE / "config-save.pending.json").exists():
            raise RuntimeError("Pending recovery exists")

        apply_order(data["before"], data["order"])
