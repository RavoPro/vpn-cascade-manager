#!/usr/bin/env python3
"""Shared discovery and validation for the AmneziaWG client subnet."""

import ipaddress
import re
import subprocess
from pathlib import Path

CONFIG = Path("/etc/default/vpn-cascade")
MAIN = "amnezia-awg2"


def get_client_subnet(required=True):
    """Read the subnet recorded by the installer; never assume a fixed CIDR."""
    value = None
    try:
        text = CONFIG.read_text(encoding="utf-8")
        for line in text.splitlines():
            match = re.fullmatch(r"\s*VCM_AWG_CLIENT_SUBNET\s*=\s*['\"]?([^'\"]+)['\"]?\s*", line)
            if match:
                value = match.group(1).strip()
                break
    except OSError:
        pass

    if value is None:
        try:
            output = subprocess.check_output(
                ["docker", "exec", MAIN, "ip", "-o", "-4", "addr", "show", "dev", "awg0"],
                text=True, stderr=subprocess.DEVNULL, timeout=5,
            )
            for line in output.splitlines():
                fields = line.split()
                if "inet" in fields:
                    value = fields[fields.index("inet") + 1]
                    break
        except (OSError, subprocess.SubprocessError):
            pass

    if value is None:
        if required:
            raise RuntimeError("Cannot determine AmneziaWG client subnet; run the VCM installer first")
        return None

    try:
        network = ipaddress.ip_interface(value).network
    except ValueError:
        try:
            network = ipaddress.ip_network(value, strict=False)
        except ValueError as exc:
            raise ValueError("Invalid VCM_AWG_CLIENT_SUBNET") from exc

    if network.version != 4 or network.prefixlen > 30:
        raise ValueError("AmneziaWG client subnet must be an IPv4 network with prefix /1 through /30")
    return network


def source_conflicts(source):
    address = ipaddress.IPv4Address(source)
    networks = [
        ipaddress.ip_network("172.30.70.0/24"),
        ipaddress.ip_network("172.30.71.0/24"),
    ]
    client = get_client_subnet(required=False)
    if client is not None:
        networks.append(client)
    return any(address in network for network in networks)
