#!/usr/bin/env python3
import sys
import re
import json
import fcntl
import runpy
import subprocess
from pathlib import Path

BASE = Path("/etc/vpn-cascade")
REGISTRY = BASE / "servers.json"

atomic_write = runpy.run_path(
    "/usr/local/sbin/vpn-config-journal.py"
)["atomic_write"]

name, value = sys.argv[1:]

if not re.fullmatch(r"adm[0-9]{2,3}", name) or name == "adm07":
    raise ValueError("Invalid server ID")

if value not in ("true", "false"):
    raise ValueError("Invalid AUTO value")

auto = value == "true"

with open(BASE / "provision.lock", "a") as lock:

    fcntl.flock(lock, fcntl.LOCK_EX)

    if (BASE / "config-save.pending.json").exists():
        raise RuntimeError("Pending recovery exists")

    old = REGISTRY.read_bytes()
    servers = json.loads(old)

    if name not in servers:
        raise ValueError("Server not found")

    if servers[name]["auto"] != auto:

        servers[name]["auto"] = auto

        atomic_write(
            REGISTRY,
            json.dumps(
                servers, indent=2, ensure_ascii=False
            ).encode()
        )

        try:
            subprocess.run(
                ["systemctl", "restart", "vpn-failover.service"],
                check=True, timeout=30
            )

        except Exception:
            atomic_write(REGISTRY, old)

            subprocess.run(
                ["systemctl", "restart", "vpn-failover.service"],
                check=True, timeout=30
            )
            raise

    print("AUTO UPDATED")
