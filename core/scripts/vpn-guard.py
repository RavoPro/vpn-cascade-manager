#!/usr/bin/env python3

import json
import sys
import ipaddress
import os
import re
import subprocess
from pathlib import Path


def uplink_interface():
    configured = os.environ.get("VCM_UPLINK_IFACE", "").strip()
    if configured:
        candidate = configured
    else:
        routes = subprocess.check_output(
            ["ip", "-j", "-4", "route", "show", "default"],
            text=True, timeout=5
        )
        defaults = json.loads(routes)
        devices = sorted({
            item.get("dev") for item in defaults if item.get("dev")
        })
        if len(devices) != 1:
            raise RuntimeError(
                "Cannot determine a single IPv4 uplink interface"
            )
        candidate = devices[0]

    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", candidate):
        raise ValueError("Invalid uplink interface")
    return candidate


UPLINK = uplink_interface()


def amnezia_port():
    result = subprocess.run(
        ["docker", "exec", "amnezia-awg2", "awg", "show", "awg0"],
        capture_output=True, text=True, timeout=10, check=True
    )
    match = re.search(
        r"(?m)^\s*listening port:\s*(\d+)", result.stdout
    )
    if not match:
        raise RuntimeError("Cannot detect AmneziaWG listening port")
    port = int(match.group(1))
    if not 1 <= port <= 65535:
        raise ValueError("Invalid AmneziaWG listening port")
    return port


AMNEZIA_PORT = amnezia_port()

registry = Path(
    sys.argv[1] if len(sys.argv) > 1
    else "/etc/vpn-cascade/servers.json"
)

servers = json.loads(registry.read_text())

print(f"""add table inet vpn_cascade_guard
flush table inet vpn_cascade_guard

table inet vpn_cascade_guard {{
    chain forward {{
        type filter hook forward priority -10; policy accept;

        iifname {{ "amn0", "docker0" }} oifname "{UPLINK}" udp sport {AMNEZIA_PORT} ct direction reply ct status dnat ct original proto-dst {AMNEZIA_PORT} counter accept

        iifname {{ "amn0", "docker0" }} counter drop
""")

for name, config in servers.items():
    source = ipaddress.IPv4Address(config["wan_ip"])
    endpoint = ipaddress.IPv4Address(config["endpoint_ip"])
    port = int(config["endpoint_port"])

    if source not in ipaddress.IPv4Network("172.30.71.0/24"):
        raise ValueError("Invalid WAN address")

    if not endpoint.is_global or not 1 <= port <= 65535:
        raise ValueError("Invalid endpoint")

    print(
        f'        iifname "vpn-exit-wan" '
        f'oifname "{UPLINK}" '
        f'ip saddr {source} '
        f'ip daddr {endpoint} '
        f'udp dport {port} counter accept'
    )

print("""
        iifname "vpn-exit-wan" counter drop
    }
}""")
