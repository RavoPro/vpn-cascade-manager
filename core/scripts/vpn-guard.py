#!/usr/bin/env python3

import json
import sys
import ipaddress
from pathlib import Path

registry = Path(
    sys.argv[1] if len(sys.argv) > 1
    else "/etc/vpn-cascade/servers.json"
)

servers = json.loads(registry.read_text())

print("""add table inet vpn_cascade_guard
flush table inet vpn_cascade_guard

table inet vpn_cascade_guard {
    chain forward {
        type filter hook forward priority -10; policy accept;

        iifname { "amn0", "docker0" } oifname "eth0" udp sport 9797 ct direction reply ct status dnat ct original proto-dst 9797 counter accept

        iifname { "amn0", "docker0" } counter drop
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
        f'oifname "eth0" '
        f'ip saddr {source} '
        f'ip daddr {endpoint} '
        f'udp dport {port} counter accept'
    )

print("""
        iifname "vpn-exit-wan" counter drop
    }
}""")
