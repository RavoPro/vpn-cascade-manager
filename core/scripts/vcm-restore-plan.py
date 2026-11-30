#!/usr/bin/env python3
"""VCM 1.3.2 — read-only restore planner."""

import argparse
import hashlib
import ipaddress
import json
import os
import zipfile

from pathlib import Path
from datetime import datetime, timezone

VERSION = "1.3.1"

NETWORK_PLAN = Path("/var/backups/vcm/network-plan.json")
OUTPUT = Path("/var/backups/vcm/restore-plan.json")


def read_json(archive, name):
    return json.loads(archive.read(name))


def get_subnet(network):
    configs = (network.get("IPAM") or {}).get("Config") or []

    for config in configs:
        if config.get("Subnet"):
            return ipaddress.ip_network(
                config["Subnet"], strict=False
            )

    return None


def get_target_network(name, target):
    networks = target.get("docker", {}).get("networks", [])

    for network in networks:
        if network.get("name") == name:
            return network

    return None


def get_target_subnets(network):
    result = []

    for value in network.get("subnets", []):
        result.append(ipaddress.ip_network(value, strict=False))

    return result


def map_address(source_ip, source_subnet, destination_subnet):
    address = ipaddress.ip_interface(source_ip).ip

    if address not in source_subnet:
        return None

    if source_subnet.prefixlen != destination_subnet.prefixlen:
        return None

    offset = int(address) - int(source_subnet.network_address)

    if offset <= 0 or offset >= destination_subnet.num_addresses - 1:
        return None

    mapped = ipaddress.ip_address(
        int(destination_subnet.network_address) + offset
    )

    return str(mapped)


def build_plan(archive_path, target_path):
    result = {
        "version": VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "read_only",
        "overall_status": "BLOCKED",
        "source": {},
        "target": {},
        "network_mappings": [],
        "container_mappings": [],
        "network_overlaps": [],
        "checks": {},
        "warnings": [],
        "actions_performed": []
    }

    with zipfile.ZipFile(archive_path, "r") as archive:
        if archive.testzip() is not None:
            raise RuntimeError("Archive CRC verification failed")

        names = set(archive.namelist())
        manifest = read_json(archive, "manifest.json")

        for name, info in manifest["files"].items():
            if name not in names:
                raise RuntimeError("Missing archive file: " + name)

            actual = hashlib.sha256(
                archive.read(name)
            ).hexdigest()

            if actual != info["sha256"]:
                raise RuntimeError("SHA-256 mismatch: " + name)

        required = [
            "docker/containers.json",
            "docker/all-networks.json",
            "host/etc/vpn-cascade/servers.json",
            "amnezia/awg0.conf"
        ]

        for name in required:
            if name not in names:
                raise RuntimeError("Required file missing: " + name)

        source_containers = read_json(
            archive, "docker/containers.json"
        )
        source_networks = read_json(
            archive, "docker/all-networks.json"
        )

        source_network_index = {
            network["Name"]: network
            for network in source_networks
        }

        source_servers = read_json(
            archive, "host/etc/vpn-cascade/servers.json"
        )

        result["source"] = {
            "archive": str(archive_path),
            "application_version": manifest.get(
                "application_version"
            ),
            "files": len(manifest["files"]),
            "containers": len(source_containers),
            "networks": len(source_networks),
            "registered_servers": len(source_servers)
        }

    target = json.loads(target_path.read_text())

    if target.get("mode") != "read_only":
        raise RuntimeError("Target discovery is not read-only")

    target_network_index = {
        network["name"]: network
        for network in target.get("docker", {}).get("networks", [])
    }

    target_container_index = {
        container["name"]: container
        for container in target.get("docker", {}).get("containers", [])
    }

    result["target"] = {
        "hostname": target.get("host", {}).get("hostname"),
        "interfaces": len(target.get("interfaces", [])),
        "routes": len(target.get("routes", [])),
        "containers": len(target_container_index),
        "networks": len(target_network_index)
    }

    # Build target IP occupancy index.
    occupied = {}

    for network_name, network in target_network_index.items():
        occupied[network_name] = {}

        for container_name, address in (
            network.get("containers") or {}
        ).items():
            try:
                ip = str(ipaddress.ip_interface(address).ip)
                occupied[network_name].setdefault(ip, []).append(
                    container_name
                )
            except ValueError:
                result["warnings"].append(
                    "Invalid target IP: "
                    + network_name + "/" + container_name
                )

    # Compare target Docker bridge subnets.
    destination_subnets = {}
    overlap_names = set()

    for name, network in target_network_index.items():
        driver = network.get("driver")

        if driver in ("host", "null"):
            continue

        subnets = get_target_subnets(network)
        destination_subnets[name] = subnets

    names_list = list(destination_subnets)

    for i, first_name in enumerate(names_list):
        for second_name in names_list[i + 1:]:
            for first in destination_subnets[first_name]:
                for second in destination_subnets[second_name]:
                    if first.overlaps(second):
                        overlap_names.update(
                            [first_name, second_name]
                        )
                        result["network_overlaps"].append({
                            "network_a": first_name,
                            "subnet_a": str(first),
                            "network_b": second_name,
                            "subnet_b": str(second),
                            "status": "CONFLICT"
                        })

    # Network mapping.
    network_status = {}

    for name, source_network in source_network_index.items():
        source_subnet = get_subnet(source_network)
        destination = target_network_index.get(name)

        entry = {
            "name": name,
            "source_driver": source_network.get("Driver"),
            "source_subnet": (
                str(source_subnet) if source_subnet else None
            ),
            "target_driver": None,
            "target_subnet": None,
            "address_mapping": None,
            "status": "MANUAL_REQUIRED"
        }

        if source_network.get("Driver") in ("host", "null"):
            entry["status"] = "NOT_APPLICABLE"
            entry["address_mapping"] = "special_docker_network"

        elif destination is None:
            entry["status"] = "MANUAL_REQUIRED"
            entry["address_mapping"] = "target_network_missing"

        else:
            entry["target_driver"] = destination.get("driver")
            target_subnets = get_target_subnets(destination)

            if destination.get("driver") in ("host", "null"):
                entry["status"] = "NOT_APPLICABLE"
                entry["address_mapping"] = "special_docker_network"

            elif name in overlap_names:
                entry["status"] = "CONFLICT"
                entry["address_mapping"] = "subnet_overlap"

            elif source_subnet is None or len(target_subnets) != 1:
                entry["status"] = "MANUAL_REQUIRED"
                entry["address_mapping"] = "subnet_not_unambiguous"

            else:
                target_subnet = target_subnets[0]
                entry["target_subnet"] = str(target_subnet)

                if source_subnet.version != target_subnet.version:
                    entry["status"] = "MANUAL_REQUIRED"
                    entry["address_mapping"] = "address_family_mismatch"

                elif source_subnet.prefixlen != target_subnet.prefixlen:
                    entry["status"] = "MANUAL_REQUIRED"
                    entry["address_mapping"] = "prefix_change"

                else:
                    entry["status"] = "PROPOSED"
                    entry["address_mapping"] = (
                        "unchanged"
                        if source_subnet == target_subnet
                        else "offset_preservation_possible"
                    )

        network_status[name] = entry["status"]
        result["network_mappings"].append(entry)

    # Container address mapping and collision checks.
    for container in source_containers:
        container_name = container["Name"].lstrip("/")

        source_interfaces = (
            container.get("NetworkSettings", {}).get("Networks") or {}
        )

        for network_name, interface in source_interfaces.items():
            source_ip = interface.get("IPAddress")

            if not source_ip:
                continue

            source_network = source_network_index.get(network_name)
            destination = target_network_index.get(network_name)

            mapping = {
                "container": container_name,
                "network": network_name,
                "source_ip": source_ip,
                "proposed_target_ip": None,
                "occupied_by": [],
                "status": "MANUAL_REQUIRED",
                "reason": "mapping_not_available"
            }

            if source_network is None or destination is None:
                mapping["reason"] = "network_missing"
                result["container_mappings"].append(mapping)
                continue

            if (
                source_network.get("Driver") in ("host", "null")
                or destination.get("driver") in ("host", "null")
            ):
                mapping["status"] = "NOT_APPLICABLE"
                mapping["reason"] = "special_docker_network"
                result["container_mappings"].append(mapping)
                continue

            if network_status.get(network_name) == "CONFLICT":
                mapping["status"] = "CONFLICT"
                mapping["reason"] = "network_subnet_conflict"
                result["container_mappings"].append(mapping)
                continue

            source_subnet = get_subnet(source_network)
            target_subnets = get_target_subnets(destination)

            if (
                source_subnet is None
                or len(target_subnets) != 1
                or network_status.get(network_name) != "PROPOSED"
            ):
                mapping["reason"] = "network_requires_manual_review"
                result["container_mappings"].append(mapping)
                continue

            target_subnet = target_subnets[0]

            if (
                source_subnet.version != target_subnet.version
                or source_subnet.prefixlen != target_subnet.prefixlen
            ):
                mapping["reason"] = "subnet_mismatch"
                result["container_mappings"].append(mapping)
                continue

            mapped_ip = map_address(
                source_ip, source_subnet, target_subnet
            )

            if mapped_ip is None:
                mapping["reason"] = "address_outside_target_range"
                result["container_mappings"].append(mapping)
                continue

            mapping["proposed_target_ip"] = mapped_ip

            try:
                gateway_values = destination.get("gateway") or []
                gateways = {
                    str(ipaddress.ip_address(value))
                    for value in gateway_values
                }
            except ValueError:
                gateways = set()

            if mapped_ip in gateways:
                mapping["status"] = "CONFLICT"
                mapping["reason"] = "target_gateway_reserved"

            elif mapped_ip in (
                str(target_subnet.network_address),
                str(target_subnet.broadcast_address)
                if target_subnet.version == 4 else None
            ):
                mapping["status"] = "CONFLICT"
                mapping["reason"] = "reserved_network_address"

            else:
                owners = occupied.get(network_name, {}).get(
                    mapped_ip, []
                )
                mapping["occupied_by"] = owners

                other_owners = [
                    owner for owner in owners
                    if owner != container_name
                ]

                if other_owners:
                    mapping["status"] = "CONFLICT"
                    mapping["reason"] = "ip_occupied_by_another_container"

                else:
                    mapping["status"] = "PROPOSED"
                    mapping["reason"] = (
                        "unchanged_on_same_container"
                        if container_name in owners
                        else "target_ip_available"
                    )

            result["container_mappings"].append(mapping)

    # Summary counters.
    network_conflicts = sum(
        item["status"] == "CONFLICT"
        for item in result["network_mappings"]
    )

    container_conflicts = sum(
        item["status"] == "CONFLICT"
        for item in result["container_mappings"]
    )

    network_manual = sum(
        item["status"] == "MANUAL_REQUIRED"
        for item in result["network_mappings"]
    )

    container_manual = sum(
        item["status"] == "MANUAL_REQUIRED"
        for item in result["container_mappings"]
    )

    conflicts = network_conflicts + container_conflicts
    manual = network_manual + container_manual

    result["checks"] = {
        "archive_integrity": True,
        "required_files_present": True,
        "target_discovery_read": True,
        "network_mapping_generated": True,
        "container_mapping_generated": True,
        "network_conflicts": network_conflicts,
        "container_conflicts": container_conflicts,
        "conflicts": conflicts,
        "network_manual_review": network_manual,
        "container_manual_review": container_manual,
        "manual_review_required": manual,
        "configuration_changed": False,
        "restore_executed": False
    }

    if conflicts:
        result["overall_status"] = "BLOCKED"
        result["warnings"].append(
            "IP or subnet conflicts detected. Restoration is blocked."
        )
    elif manual:
        result["overall_status"] = "BLOCKED"
        result["warnings"].append(
            "Manual network review is required before restoration."
        )
    else:
        result["overall_status"] = "READY_FOR_REVIEW"

    result["warnings"].append(
        "READY_FOR_REVIEW does not authorize restoration. "
        "Review host interfaces, routes, firewall rules, "
        "WireGuard AllowedIPs, endpoint addresses and provider "
        "networking before any changes."
    )

    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--target", type=Path, default=NETWORK_PLAN)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()

    if os.geteuid() != 0:
        raise RuntimeError("Run as root")

    if not args.archive.is_file():
        raise RuntimeError("Backup archive not found")

    if not args.target.is_file():
        raise RuntimeError("Network discovery report not found")

    result = build_plan(args.archive, args.target)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    )
    os.chmod(temporary, 0o600)
    os.replace(temporary, args.output)

    print("VCM RESTORE PLAN GENERATED")
    print("Overall status:", result["overall_status"])
    print("Network mappings:", len(result["network_mappings"]))
    print("Container mappings:", len(result["container_mappings"]))
    print("Conflicts:", result["checks"]["conflicts"])
    print("Manual review:", result["checks"]["manual_review_required"])
    print("Restore executed: NO")
    print("Report:", args.output)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("RESTORE PLAN ERROR:", exc)
        raise SystemExit(1)
