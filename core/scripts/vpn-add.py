#!/usr/bin/env python3

import json
import re
import sys
import runpy
import ipaddress
from pathlib import Path

REGISTRY = Path("/etc/vpn-cascade/servers.json")

parse_config = runpy.run_path(
    "/usr/local/sbin/vpn-config.py"
)["parse_config"]


def prepare(name, priority, auto, text):

    if not re.fullmatch(r"adm[0-9]{2,3}", name):
        raise ValueError("Invalid server name")

    if name == "adm07":
        raise ValueError("Reserved server name")

    servers = json.loads(REGISTRY.read_text())

    if not servers:
        auto = True

    if name in servers:
        raise ValueError("Server already exists")

    if not 1 <= priority <= len(servers) + 1:
        raise ValueError("Invalid priority")

    priorities = sorted(
        s["priority"] for s in servers.values()
    )

    if priorities != list(range(1, len(servers) + 1)):
        raise ValueError("Invalid registry priorities")

    clean, metadata = parse_config(text)

    source = ipaddress.IPv4Address(metadata["source"])

    if any(source in ipaddress.IPv4Network(net) for net in (
        "10.8.224.0/24",
        "172.30.70.0/24",
        "172.30.71.0/24"
    )):
        raise ValueError("VPN address conflict")

    if metadata["endpoint_ip"] == "152.228.116.224":
        raise ValueError("Endpoint cannot be adm07")

    used_gateways = {
        s["gateway"] for s in servers.values()
    }

    used_wan = {
        s["wan_ip"] for s in servers.values()
    }

    used_tables = {
        s["route_table"] for s in servers.values()
    }

    def free(slot):
        return (
            2 <= slot <= 150
            and slot != 7
            and f"172.30.70.{slot}" not in used_gateways
            and f"172.30.71.{slot}" not in used_wan
            and 100 + slot not in used_tables
        )

    preferred = int(name[3:])

    if free(preferred):
        slot = preferred
    else:
        slot = next(
            (n for n in range(2, 151) if free(n)),
            None
        )

    if slot is None:
        raise ValueError("No free network slot")

    for server in servers.values():
        if server["priority"] >= priority:
            server["priority"] += 1

    metadata.update({
        "gateway": f"172.30.70.{slot}",
        "wan_ip": f"172.30.71.{slot}",
        "route_table": 100 + slot,
        "priority": priority,
        "auto": auto
    })

    servers[name] = metadata

    servers = dict(sorted(
        servers.items(),
        key=lambda item: item[1]["priority"]
    ))

    return clean, servers


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit("Usage: vpn-add.py NAME PRIORITY true|false")

    if sys.argv[3] not in ("true", "false"):
        sys.exit("Invalid auto mode")

    raw = sys.stdin.buffer.read(32769)

    if len(raw) > 32768:
        sys.exit("Configuration too large")

    clean, servers = prepare(
        sys.argv[1],
        int(sys.argv[2]),
        sys.argv[3] == "true",
        raw.decode("utf-8")
    )

    print(json.dumps(servers, indent=2))
    print("PROVISIONING PLAN: OK")
