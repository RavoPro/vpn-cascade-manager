#!/usr/bin/env python3
"""VCM 1.3.0 — read-only network discovery."""

import json
import ipaddress
import subprocess
import os
from pathlib import Path
from datetime import datetime, timezone

VERSION = "1.3.0"
OUTPUT = Path("/var/backups/vcm/network-plan.json")

CANDIDATES = [
    "172.30.72.0/24",
    "172.30.73.0/24",
    "172.29.50.0/24",
    "172.28.50.0/24",
    "10.254.70.0/24",
    "10.253.70.0/24",
]


def run(args):
    p = subprocess.run(
        args, capture_output=True, text=True, timeout=30
    )
    if p.returncode:
        raise RuntimeError(p.stderr.strip() or str(args))
    return p.stdout


def json_run(args):
    return json.loads(run(args))


def discover():
    result = {
        "version": VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "read_only",
        "host": {},
        "interfaces": [],
        "routes": [],
        "rules": [],
        "docker": {
            "containers": [],
            "networks": []
        },
        "network_plan": {},
        "warnings": []
    }

    occupied = []

    # Host interfaces
    interfaces = json_run(["ip", "-j", "-4", "addr", "show"])

    for interface in interfaces:
        entry = {
            "name": interface["ifname"],
            "state": interface.get("operstate"),
            "addresses": []
        }

        for address in interface.get("addr_info", []):
            local = address.get("local")
            prefix = address.get("prefixlen")

            if local and prefix is not None:
                network = ipaddress.ip_interface(
                    f"{local}/{prefix}"
                ).network

                occupied.append(network)

                entry["addresses"].append({
                    "address": local,
                    "prefix": prefix,
                    "network": str(network)
                })

        result["interfaces"].append(entry)

    # Routes
    routes = json_run(["ip", "-j", "-4", "route", "show"])
    result["routes"] = routes

    for route in routes:
        destination = route.get("dst")

        if destination and destination != "default":
            try:
                occupied.append(
                    ipaddress.ip_network(destination, strict=False)
                )
            except ValueError:
                pass

    # Default gateway
    defaults = json_run([
        "ip", "-j", "-4", "route", "show", "default"
    ])

    result["host"]["default_routes"] = defaults

    # Routing rules
    result["rules"] = json_run([
        "ip", "-j", "-4", "rule", "show"
    ])

    # Docker containers
    container_ids = run([
        "docker", "ps", "-aq"
    ]).splitlines()

    if container_ids:
        containers = json_run([
            "docker", "inspect", *container_ids
        ])

        for container in containers:
            networks = (
                container.get("NetworkSettings", {})
                .get("Networks") or {}
            )

            result["docker"]["containers"].append({
                "name": container["Name"].lstrip("/"),
                "state": container["State"]["Status"],
                "network_mode": container.get(
                    "HostConfig", {}
                ).get("NetworkMode"),
                "networks": {
                    name: data.get("IPAddress")
                    for name, data in networks.items()
                }
            })

    # Docker networks
    network_ids = run([
        "docker", "network", "ls", "-q"
    ]).splitlines()

    for network_id in network_ids:
        network = json_run([
            "docker", "network", "inspect", network_id
        ])[0]

        ipam = network.get("IPAM") or {}
        configs = ipam.get("Config") or []

        subnets = []

        for config in configs:
            subnet = config.get("Subnet")
            if not subnet:
                continue

            subnet_obj = ipaddress.ip_network(
                subnet, strict=False
            )
            occupied.append(subnet_obj)
            subnets.append(str(subnet_obj))

        endpoints = network.get("Containers") or {}

        result["docker"]["networks"].append({
            "name": network["Name"],
            "driver": network.get("Driver"),
            "subnets": subnets,
            "gateway": [
                x.get("Gateway")
                for x in configs if x.get("Gateway")
            ],
            "containers": {
                value["Name"]: value.get("IPv4Address")
                for value in endpoints.values()
            }
        })

    # Select existing networks or propose free candidates
    selected = set()

    def select_network(name):
        existing = next(
            (
                n for n in result["docker"]["networks"]
                if n["name"] == name
            ),
            None
        )

        if existing:
            return {
                "mode": "existing",
                "name": name,
                "subnets": existing["subnets"],
                "gateway": existing["gateway"]
            }

        for candidate in CANDIDATES:
            network = ipaddress.ip_network(candidate)

            if candidate in selected:
                continue

            if not any(
                network.overlaps(item) for item in occupied
            ):
                selected.add(candidate)

                return {
                    "mode": "proposed",
                    "name": name,
                    "subnets": [candidate],
                    "created": False
                }

        return {
            "mode": "manual_required",
            "name": name,
            "subnets": []
        }

    result["network_plan"] = {
        "transit": select_network("vpn-transit"),
        "wan": select_network("vpn-exit-wan")
    }

    result["host"]["hostname"] = run([
        "hostname"
    ]).strip()

    result["checks"] = {
        "interfaces_detected": bool(interfaces),
        "routes_detected": True,
        "rules_detected": True,
        "docker_inspected": True,
        "network_conflicts_checked": True,
        "configuration_changed": False
    }

    result["warnings"].append(
        "Proposed subnets are checked against local interfaces, "
        "routes and Docker networks only. Remote network conflicts "
        "require separate verification."
    )

    return result


def main():
    if os.geteuid() != 0:
        raise RuntimeError("Run as root")

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)

    data = discover()

    temporary = OUTPUT.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    )
    os.chmod(temporary, 0o600)
    os.replace(temporary, OUTPUT)

    print("VCM NETWORK DISCOVERY COMPLETE")
    print("Version:", VERSION)
    print("Host:", data["host"]["hostname"])
    print("Interfaces:", len(data["interfaces"]))
    print("Routes:", len(data["routes"]))
    print("Docker containers:", len(data["docker"]["containers"]))
    print("Docker networks:", len(data["docker"]["networks"]))
    print("Transit:", data["network_plan"]["transit"])
    print("WAN:", data["network_plan"]["wan"])
    print("Configuration changed: NO")
    print("Report:", OUTPUT)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("DISCOVERY ERROR:", exc)
        raise SystemExit(1)
