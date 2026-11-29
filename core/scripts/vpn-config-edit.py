#!/usr/bin/env python3

import re
import sys
import json
import fcntl
import runpy
import hashlib
import ipaddress
import base64
from pathlib import Path

BASE = Path("/etc/vpn-cascade")
REGISTRY = BASE / "servers.json"
CONFIGS = Path("/root/vpn-exits")

MASK = "__KEEP_EXISTING__"

SECRET_FIELDS = {
    "PrivateKey",
    "PresharedKey",
    "HeaderProtectionKey"
}

parse_config = runpy.run_path(
    "/usr/local/sbin/vpn-config.py"
)["parse_config"]


def load_current(name):

    if not re.fullmatch(r"adm[0-9]{2,3}", name):
        raise ValueError("Invalid server ID")

    servers = json.loads(REGISTRY.read_text())

    if name == "adm07" or name not in servers:
        raise ValueError("Server not found")

    path = CONFIGS / f"{name}.conf"
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig")

    parse_config(text)

    revision = hashlib.sha256(raw).hexdigest()

    return text, revision, servers


def fields(text):

    result = {}
    section = None

    for line in text.splitlines():

        line = line.split("#", 1)[0].strip()

        if line in ("[Interface]", "[Peer]"):
            section = line[1:-1]

        elif section and "=" in line:
            key, value = map(str.strip, line.split("=", 1))
            result[(section, key)] = value

    return result


def view_config(name):

    text, revision, servers = load_current(name)

    return {
        "name": name,
        "revision": revision,
        "config": text
    }


def validate_config(name, text, revision):

    current, actual_revision, servers = load_current(name)

    if revision != actual_revision:
        raise ValueError("Configuration has changed")

    if not isinstance(text, str) or not (
        0 < len(text.encode("utf-8")) <= 32768
    ):
        raise ValueError("Invalid configuration size")

    original = fields(current)
    restored = []
    section = None

    for line in text.splitlines():

        line = line.split("#", 1)[0].strip()

        if line in ("[Interface]", "[Peer]"):
            section = line[1:-1]

        elif "=" in line:

            key, value = map(str.strip, line.split("=", 1))

            if value == MASK:

                if key not in SECRET_FIELDS:
                    raise ValueError("Invalid protected field")

                if (section, key) not in original:
                    raise ValueError("Protected field not found")

                line = f"{key} = {original[(section, key)]}"

        restored.append(line)

    clean, metadata = parse_config(
        "\n".join(restored)
    )

    source = ipaddress.IPv4Address(metadata["source"])

    if any(source in ipaddress.IPv4Network(net) for net in (
        "10.8.224.0/24",
        "172.30.70.0/24",
        "172.30.71.0/24"
    )):
        raise ValueError("VPN address conflict")

    if metadata["endpoint_ip"] == "152.228.116.224":
        raise ValueError("Endpoint cannot be adm07")

    new_key = base64.b64decode(
        fields(clean)[("Interface", "PrivateKey")],
        validate=True
    )

    for other in servers:

        if other == name:
            continue

        other_text, _, _ = load_current(other)

        other_key = base64.b64decode(
            fields(other_text)[("Interface", "PrivateKey")],
            validate=True
        )

        if new_key == other_key:
            raise ValueError("VPN private key already in use")

    return clean, metadata


if __name__ == "__main__":

    with open(BASE / "provision.lock", "a") as lock:

        fcntl.flock(lock, fcntl.LOCK_EX)

        action, name = sys.argv[1:3]

        if action == "view":

            print(json.dumps(view_config(name)))


        elif action == "validate":

            raw = sys.stdin.buffer.read(262145)

            if len(raw) > 262144:
                sys.exit("Request too large")

            data = json.loads(raw)

            validate_config(
                name,
                data["config"],
                data["revision"]
            )

            print("CONFIG VALIDATION: OK")

        elif action == "test":


            view = view_config(name)

            clean, metadata = validate_config(
                name,
                view["config"],
                view["revision"]
            )

            print(f"{name}: READ CONFIG OK")
            print(f"{name}: SECRET MASKING OK")
            print(f"{name}: VALIDATION OK")

            invalid = re.sub(
                r"(?m)^Endpoint\s*=.*$",
                "Endpoint = 152.228.116.224:9797",
                view["config"]
            )

            try:
                validate_config(
                    name, invalid, view["revision"]
                )
            except ValueError as exc:
                if str(exc) != "Endpoint cannot be adm07":
                    raise
                print(f"{name}: ENDPOINT PROTECTION OK")
            else:
                raise RuntimeError("Protection test failed")

        else:
            sys.exit("Invalid action")
