#!/usr/bin/env python3
"""Read-only network discovery for VPN Cascade Manager 1.1.1."""

import argparse
import ipaddress
import json
import re
import subprocess
import sys
from datetime import datetime, timezone

VERSION = "1.1.1"
MAIN_CONTAINER = "amnezia-awg2"

NETWORKS = {
    "transit": "vpn-transit",
    "wan": "vpn-exit-wan",
}

CANDIDATES = [
    "172.30.70.0/24",
    "172.29.50.0/24",
    "172.28.50.0/24",
    "10.254.70.0/24",
    "10.253.70.0/24",
]


def run(args, timeout=15):
    p = subprocess.run(
        args, capture_output=True, text=True,
        timeout=timeout, check=False
    )
    if p.returncode:
        raise RuntimeError(
            f"{args[0]} failed: {p.stderr.strip()}"
        )
    return p.stdout.strip()


def docker_json(args):
    return json.loads(run(["docker"] + args))


def discover():
    result = {
        "version": VERSION,
        "detected_at": datetime.now(timezone.utc).isoformat(),
        "container": MAIN_CONTAINER,
        "client": {},
        "amnezia": {},
        "docker_networks": [],
        "transit": {},
        "wan": {},
        "checks": {},
    }

    # Main Amnezia container
    container = docker_json(["inspect", MAIN_CONTAINER])[0]

    if container["State"]["Status"] != "running":
        raise RuntimeError("Amnezia container is not running")

    container_id = container["Id"]

    result["checks"]["container_running"] = True

    # Client network
    addresses = run([
        "docker", "exec", MAIN_CONTAINER,
        "ip", "-4", "-o", "addr", "show", "dev", "awg0"
    ])

    match = re.search(
        r"\binet\s+(\d+\.\d+\.\d+\.\d+/\d+)", addresses
    )
    if not match:
        raise RuntimeError("Cannot detect IPv4 address on awg0")

    interface = ipaddress.ip_interface(match.group(1))

    result["client"] = {
        "interface": "awg0",
        "address": str(interface.ip),
        "network": str(interface.network),
    }

    # Actual Amnezia UDP port
    awg = run([
        "docker", "exec", MAIN_CONTAINER,
        "awg", "show", "awg0"
    ])

    port = re.search(r"(?m)^\s*listening port:\s*(\d+)", awg)

    if not port:
        raise RuntimeError("Cannot detect Amnezia listening port")

    result["amnezia"] = {
        "protocol": "udp",
        "port": int(port.group(1)),
    }

    # Inspect all Docker networks
    network_ids = run([
        "docker", "network", "ls", "-q"
    ]).splitlines()

    occupied = [interface.network]
    discovered = {}

    for network_id in network_ids:
        network = docker_json([
            "network", "inspect", network_id
        ])[0]

        configs = network.get("IPAM", {}).get("Config", []) or []
        subnets = []

        for config in configs:
            subnet = config.get("Subnet")
            if subnet:
                subnets.append(subnet)
                try:
                    occupied.append(
                        ipaddress.ip_network(subnet, strict=False)
                    )
                except ValueError:
                    pass

        attached = container_id in (
            network.get("Containers") or {}
        )

        containers = {
            item["Name"]: item["IPv4Address"].split("/")[0]
            for item in (network.get("Containers") or {}).values()
        }

        item = {
            "name": network["Name"],
            "driver": network.get("Driver"),
            "attached_to_main": attached,
            "subnets": subnets,
            "gateway": [
                x.get("Gateway")
                for x in configs if x.get("Gateway")
            ],
            "containers": containers,
        }

        result["docker_networks"].append(item)
        discovered[network["Name"]] = item

    # Host routes
    routes = json.loads(run(["ip", "-j", "-4", "route", "show"]))

    for route in routes:
        destination = route.get("dst")
        if not destination or destination == "default":
            continue
        try:
            occupied.append(
                ipaddress.ip_network(destination, strict=False)
            )
        except ValueError:
            pass

    # Existing network detection or free candidate selection
    def resolve_network(kind, name):
        existing = discovered.get(name)

        if existing:
            return {
                "mode": "existing",
                "name": name,
                "subnets": existing["subnets"],
                "gateway": existing["gateway"],
                "containers": existing["containers"],
                "attached_to_main": existing["attached_to_main"],
                "created": False,
            }

        available = []

        for candidate in CANDIDATES:
            network = ipaddress.ip_network(candidate)

            if not any(network.overlaps(x) for x in occupied):
                available.append(str(network))

        return {
            "mode": "create_required",
            "name": name,
            "available_candidates": available,
            "selected": available[0] if available else None,
            "created": False,
        }

    result["transit"] = resolve_network(
        "transit", NETWORKS["transit"]
    )

    result["wan"] = resolve_network(
        "wan", NETWORKS["wan"]
    )

    result["checks"] = {
        **result["checks"],
        "awg0_detected": True,
        "port_detected": True,
        "docker_networks_inspected": True,
        "container_attachment_checked": True,
        "transit_detected": result["transit"]["mode"] == "existing",
        "wan_detected": result["wan"]["mode"] == "existing",
        "transit_overlap_checked": True,
        "wan_overlap_checked": True,
        "configuration_changed": False,
    }

    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", help="Optional JSON output file")
    args = parser.parse_args()

    try:
        data = discover()
        rendered = json.dumps(data, indent=2, ensure_ascii=False)

        if args.output:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(rendered + "\n")

        print(rendered)

    except Exception as exc:
        print(f"DISCOVERY ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
