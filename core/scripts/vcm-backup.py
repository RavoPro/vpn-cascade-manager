#!/usr/bin/env python3
"""VCM Backup — VPN Cascade Manager."""

import os
import sys
import json
import hashlib
import shutil
import zipfile
import tempfile
import subprocess
from pathlib import Path
from datetime import datetime, timezone

VERSION = "1.3.3"
CONTAINER = "amnezia-awg2"
DESTINATION = Path("/var/backups/vcm")

def run(args):
    p = subprocess.run(
        args, capture_output=True, check=True
    )
    return p.stdout

def main():
    if os.geteuid() != 0:
        raise RuntimeError("Run as root")

    DESTINATION.mkdir(parents=True, exist_ok=True)
    os.chmod(DESTINATION, 0o700)

    timestamp = datetime.now(timezone.utc).strftime(
        "%Y%m%d-%H%M%S"
    )
    output = DESTINATION / f"vcm-backup-{timestamp}.vcm"

    with tempfile.TemporaryDirectory(prefix="vcm-") as tmp:
        stage = Path(tmp)
        collected = []

        def add_file(source, destination):
            src = Path(source)
            if not src.is_file() or src.is_symlink():
                return

            target = stage / destination
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
            collected.append(str(destination))

        def add_tree(source, destination):
            src = Path(source)
            if not src.is_dir():
                return

            for root, dirs, files in os.walk(src, followlinks=False):
                dirs[:] = [
                    d for d in dirs
                    if not (Path(root) / d).is_symlink()
                ]
                for filename in files:
                    original = Path(root) / filename
                    if original.is_symlink() or not original.is_file():
                        continue
                    relative = original.relative_to(src)
                    add_file(original, Path(destination) / relative)

        # Complete VPN Cascade Manager application source.
        excluded_dirs = {
            ".git", "venv", "__pycache__", "node_modules",
            ".pytest_cache", ".mypy_cache"
        }

        excluded_files = {
            ".env", ".env.local", ".env.production"
        }

        def add_application_tree(source, destination):
            src = Path(source)

            for root, dirs, files in os.walk(src, followlinks=False):
                dirs[:] = [
                    d for d in dirs
                    if d not in excluded_dirs
                    and not (Path(root) / d).is_symlink()
                ]

                for filename in files:
                    original = Path(root) / filename

                    if original.is_symlink() or not original.is_file():
                        continue

                    if filename in excluded_files or filename.startswith(".env"):
                        continue

                    if (
                        filename.endswith((".pyc", ".pyo", ".log",
                                           ".sock", ".pid", ".vcm"))
                        or ".bak" in filename
                        or ".backup" in filename
                        or ".pre-" in filename
                        or filename.endswith((".key", ".pem", ".p12",
                                               ".pfx", ".db", ".sqlite",
                                               ".sqlite3"))
                    ):
                        continue

                    relative = original.relative_to(src)
                    add_file(original, Path(destination) / relative)

        add_application_tree(
            "/opt/vpn-panel", "application"
        )

        # Active installed VPN and VCM system scripts.
        installed_scripts = Path("/usr/local/sbin")

        for original in sorted(installed_scripts.iterdir()):
            name = original.name

            if not (name.startswith("vpn-") or name.startswith("vcm-")):
                continue

            if (
                original.is_symlink()
                or not original.is_file()
                or ".bak" in name
                or ".pre-" in name
                or ".old" in name
            ):
                continue

            add_file(
                original,
                Path("host/usr/local/sbin") / name
            )

        # Main configuration
        add_tree("/etc/vpn-cascade", "host/etc/vpn-cascade")
        add_file("/etc/default/vpn-cascade", "host/etc/default/vpn-cascade")
        add_tree("/root/vpn-exits", "host/root/vpn-exits")
        add_tree("/var/lib/vpn-panel", "host/var/lib/vpn-panel")

        # Firewall
        add_file(
            "/etc/vpn-cascade/guard.nft",
            "host/firewall/guard.nft"
        )

        # Systemd units and overrides
        units = [
            "vpn-panel.service",
            "vpn-failover.service",
            "vpn-cascade.service",
            "vpn-cascade-guard.service",
            "vpn-import.service",
            "vpn-import.socket",
            "vpn-exit@.service",
            "vpn-config-recovery.service",
            "vpn-exit-adm08.service",
            "vcm-backup.service",
            "vcm-backup.socket",
        ]

        for unit in units:
            add_file(
                f"/etc/systemd/system/{unit}",
                f"host/systemd/{unit}"
            )
            add_tree(
                f"/etc/systemd/system/{unit}.d",
                f"host/systemd/{unit}.d"
            )

        add_tree(
            "/etc/systemd/system/docker.service.d",
            "host/systemd/docker.service.d"
        )

        # Enabled VPN/VCM systemd units.
        unit_result = subprocess.run(
            [
                "systemctl", "list-unit-files",
                "--no-legend", "--no-pager"
            ],
            capture_output=True,
            text=True,
            check=True
        )

        enabled_units = []

        for line in unit_result.stdout.splitlines():
            fields = line.split()

            if len(fields) < 2:
                continue

            unit, state = fields[:2]

            if (
                unit.startswith(("vpn-", "vcm-"))
                or unit == "docker.service"
            ):
                enabled_units.append({
                    "unit": unit,
                    "state": state
                })

        enabled_target = stage / "host/systemd/enabled-units.json"
        enabled_target.parent.mkdir(parents=True, exist_ok=True)
        enabled_target.write_text(
            json.dumps(enabled_units, indent=2)
        )
        collected.append(
            "host/systemd/enabled-units.json"
        )

        # Amnezia configuration from running container
        awg_config = run([
            "docker", "exec", CONTAINER,
            "cat", "/opt/amnezia/awg/awg0.conf"
        ])

        awg_target = stage / "amnezia/awg0.conf"
        awg_target.parent.mkdir(parents=True, exist_ok=True)
        awg_target.write_bytes(awg_config)
        os.chmod(awg_target, 0o600)
        collected.append("amnezia/awg0.conf")

        # Docker network topology
        for network in ("vpn-transit", "vpn-exit-wan"):
            data = run([
                "docker", "network", "inspect", network
            ])
            target = stage / f"docker/networks/{network}.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            collected.append(str(target.relative_to(stage)))

        # Image inventory (no environment variables or secrets)
        images = run([
            "docker", "images", "--no-trunc",
            "--format", "{{.Repository}}:{{.Tag}} {{.ID}}"
        ]).decode()

        inventory = stage / "docker/images.txt"
        inventory.parent.mkdir(parents=True, exist_ok=True)
        inventory.write_text(images)
        collected.append("docker/images.txt")


        # Full Docker container configuration
        containers = run([
            "docker", "ps", "-a", "--format", "{{.Names}}"
        ]).decode().splitlines()

        selected = sorted(
            n for n in containers
            if n == CONTAINER or n.startswith("exit-adm")
        )

        if CONTAINER not in selected:
            raise RuntimeError("Main Amnezia container not found")

        docker_data = json.loads(
            run(["docker", "inspect", *selected])
        )

        def add_json(destination, data):
            target = stage / destination
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(data, indent=2, ensure_ascii=False)
            )
            collected.append(destination)

        add_json("docker/containers.json", docker_data)

        # Docker networks
        network_ids = run([
            "docker", "network", "ls", "-q"
        ]).decode().splitlines()

        network_data = []
        for network_id in network_ids:
            network_data.extend(
                json.loads(run([
                    "docker", "network", "inspect", network_id
                ]))
            )

        add_json("docker/all-networks.json", network_data)

        # Complete Docker image inventory and metadata
        image_ids = sorted(set(
            run([
                "docker", "image", "ls", "-q", "--no-trunc"
            ]).decode().splitlines()
        ))

        if not image_ids:
            raise RuntimeError("No Docker images found")

        image_data = json.loads(
            run(["docker", "image", "inspect", *image_ids])
        )

        add_json("docker/images-inspect.json", image_data)

        # Export actual Docker images for offline restoration
        image_archive = stage / "docker/images.tar"
        image_archive.parent.mkdir(parents=True, exist_ok=True)

        subprocess.run(
            ["docker", "save", "-o", str(image_archive), *image_ids],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=900
        )

        if not image_archive.is_file() or image_archive.stat().st_size == 0:
            raise RuntimeError("Docker image archive is empty")

        collected.append("docker/images.tar")

        # Host network snapshot
        network_commands = {
            "host/network/interfaces.json": ["ip", "-j", "addr", "show"],
            "host/network/routes.json": ["ip", "-j", "-4", "route", "show", "table", "all"],
            "host/network/rules.json": ["ip", "-j", "-4", "rule", "show"],
        }

        for destination, command in network_commands.items():
            target = stage / destination
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(run(command))
            collected.append(destination)

        # Complete nftables ruleset
        target = stage / "host/firewall/nft-ruleset.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(run(["nft", "list", "ruleset"]))
        collected.append("host/firewall/nft-ruleset.txt")

        # End extended snapshot
        # Integrity manifest
        files = {}
        for name in sorted(collected):
            path = stage / name
            files[name] = {
                "size": path.stat().st_size,
                "sha256": hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
            }

        manifest = {
            "format": "VCM",
            "format_version": 1,
            "application": "VPN Cascade Manager",
            "application_version": VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "host": os.uname().nodename,
            "container": CONTAINER,
            "files": files
        }

        (stage / "manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False)
        )

        # Create archive
        with zipfile.ZipFile(
            output, "w", compression=zipfile.ZIP_DEFLATED
        ) as archive:
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(stage))

    os.chmod(output, 0o600)

    # Verify archive
    with zipfile.ZipFile(output, "r") as archive:
        if archive.testzip() is not None:
            output.unlink()
            raise RuntimeError("Archive integrity check failed")

    print("VCM BACKUP CREATED")
    print(f"File: {output}")
    print(f"Size: {output.stat().st_size} bytes")
    print(f"Files: {len(files)}")
    print("SHA-256:", hashlib.sha256(
        output.read_bytes()
    ).hexdigest())

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"VCM ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
