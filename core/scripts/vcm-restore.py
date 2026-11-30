#!/usr/bin/env python3
"""VCM same-host restore with preflight, safety backup and rollback."""

import argparse
import hashlib
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from vcm_network import get_client_subnet

VERSION = "1.3.5"
ARCHIVE_LIMIT = 2 * 1024**3
UNPACKED_LIMIT = 8 * 1024**3
MAIN = "amnezia-awg2"
TRANSIT = "vpn-transit"
WAN = "vpn-exit-wan"
REGISTRY = Path("/etc/vpn-cascade/servers.json")
GUARD = Path("/etc/vpn-cascade/guard.nft")
BACKUP_SCRIPT = Path("/usr/local/sbin/vcm-backup.py")


def run(args, timeout=300, capture=True, env=None):
    result = subprocess.run(
        [str(x) for x in args],
        text=True,
        capture_output=capture,
        timeout=timeout,
        check=False,
        env=env,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout or "command failed").strip()
        raise RuntimeError(f"{args[0]} failed: {detail[-700:]}")
    return result.stdout or ""


def atomic_write(path, data, mode=0o600, uid=None, gid=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".vcm-restore-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        if uid is not None and gid is not None:
            os.chown(temporary, uid, gid)
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_registry(data):
    if not isinstance(data, dict):
        raise ValueError("Invalid server registry")
    if len(data) > 149:
        raise ValueError("Too many registered exits")
    priorities = []
    gateways, wan_ips, tables, sources = set(), set(), set(), set()
    for name, cfg in data.items():
        if not isinstance(name, str) or not re.fullmatch(r"adm[0-9]{2,3}", name) or name == "adm07":
            raise ValueError(f"Invalid/reserved exit ID: {name}")
        if not isinstance(cfg, dict):
            raise ValueError(f"Invalid registry entry: {name}")
        for key in ("source", "expected_ip", "endpoint_ip", "gateway", "wan_ip"):
            ipaddress.ip_address(cfg[key])
        gateway = ipaddress.ip_address(cfg["gateway"])
        wan_ip = ipaddress.ip_address(cfg["wan_ip"])
        endpoint = ipaddress.IPv4Address(cfg["endpoint_ip"])
        expected = ipaddress.IPv4Address(cfg["expected_ip"])
        source = ipaddress.IPv4Address(cfg["source"])
        if gateway not in ipaddress.ip_network("172.30.70.0/24"):
            raise ValueError(f"Invalid transit gateway for {name}")
        if wan_ip not in ipaddress.ip_network("172.30.71.0/24"):
            raise ValueError(f"Invalid WAN address for {name}")
        slot = int(str(gateway).split(".")[-1])
        wan_slot = int(str(wan_ip).split(".")[-1])
        if not 2 <= slot <= 150 or slot == 7 or wan_slot != slot:
            raise ValueError(f"Invalid transit/WAN slot for {name}")
        if table := cfg.get("route_table"):
            if table != 100 + slot:
                raise ValueError(f"Route table does not match address slot for {name}")
        client_subnet = get_client_subnet(required=False)
        reserved = [
            ipaddress.ip_network("172.30.70.0/24"),
            ipaddress.ip_network("172.30.71.0/24"),
        ]
        if client_subnet is not None:
            reserved.append(client_subnet)
        if any(source in network for network in reserved):
            raise ValueError(f"VPN source address overlaps configured client/cascade networks for {name}")
        if not endpoint.is_global or not expected.is_global:
            raise ValueError(f"Non-public endpoint/expected egress IP for {name}")
        if endpoint == ipaddress.IPv4Address("152.228.116.224"):
            raise ValueError(f"Reserved ADM07 endpoint used by {name}")
        if source in sources:
            raise ValueError(f"Duplicate tunnel source address for {name}")
        sources.add(source)
        if endpoint != expected:
            raise ValueError(f"Endpoint and expected egress IP differ for {name}")
        table = cfg["route_table"]
        port = cfg["endpoint_port"]
        priority = cfg["priority"]
        if type(table) is not int or not 100 <= table <= 250 or table == 107:
            raise ValueError(f"Invalid route table for {name}")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError(f"Invalid endpoint port for {name}")
        if type(priority) is not int or not 1 <= priority <= len(data):
            raise ValueError(f"Invalid priority for {name}")
        if type(cfg["auto"]) is not bool:
            raise ValueError(f"Invalid AUTO flag for {name}")
        if gateway in gateways or wan_ip in wan_ips or table in tables:
            raise ValueError("Duplicate gateway, WAN IP or route table")
        gateways.add(gateway)
        wan_ips.add(wan_ip)
        tables.add(table)
        priorities.append(priority)
    if sorted(priorities) != list(range(1, len(data) + 1)):
        raise ValueError("Registry priorities are not consecutive")
    return data


def safe_archive(archive_path):
    if not archive_path.is_file() or archive_path.is_symlink():
        raise ValueError("Backup archive not found or is a symlink")
    if archive_path.stat().st_size > ARCHIVE_LIMIT:
        raise ValueError("Backup archive exceeds 2 GiB limit")
    with zipfile.ZipFile(archive_path, "r") as archive:
        entries = archive.infolist()
        names = [entry.filename for entry in entries]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate ZIP entries")
        if "manifest.json" not in names:
            raise ValueError("Manifest is missing")
        unpacked = 0
        for entry in entries:
            name = entry.filename
            path = PurePosixPath(name)
            mode = (entry.external_attr >> 16) & 0xFFFF
            if (path.is_absolute() or ".." in path.parts or
                    "\\" in name or not name or
                    (mode and (mode & 0o170000) == 0o120000)):
                raise ValueError("Unsafe ZIP entry: " + name)
            unpacked += entry.file_size
            if unpacked > UNPACKED_LIMIT:
                raise ValueError("Uncompressed archive exceeds 8 GiB limit")
        manifest = json.loads(archive.read("manifest.json"))
        if manifest.get("format") != "VCM":
            raise ValueError("Invalid VCM format")
        version = manifest.get("application_version")
        if version not in {"1.2.0", "1.3.0", "1.3.1", "1.3.2", "1.3.3", "1.3.4", "1.3.5"}:
            raise ValueError("Unsupported backup version")
        if manifest.get("host") != os.uname().nodename:
            raise ValueError("Restore is allowed only on the original host")
        if manifest.get("container") != MAIN:
            raise ValueError("Unexpected main container in backup")
        files = manifest.get("files")
        if not isinstance(files, dict) or not files:
            raise ValueError("Invalid integrity manifest")
        if set(files) != set(names) - {"manifest.json"}:
            raise ValueError("Manifest and archive contents differ")
        for name, info in files.items():
            if name not in names or not isinstance(info, dict):
                raise ValueError("Invalid manifest entry")
            data = archive.read(name)
            if len(data) != info.get("size"):
                raise ValueError("Size mismatch: " + name)
            if hashlib.sha256(data).hexdigest() != info.get("sha256"):
                raise ValueError("SHA-256 mismatch: " + name)
        required = {
            "application/app.py",
            "host/etc/vpn-cascade/servers.json",
            "host/etc/vpn-cascade/guard.nft",
            "host/network/interfaces.json",
            "host/network/routes.json",
            "host/network/rules.json",
            "docker/containers.json",
            "docker/all-networks.json",
            "docker/images.tar",
            "docker/images-inspect.json",
            "amnezia/awg0.conf",
        }
        missing = sorted(required - set(names))
        if missing:
            raise ValueError("Required backup files missing: " + ", ".join(missing))
        registry = validate_registry(json.loads(
            archive.read("host/etc/vpn-cascade/servers.json")
        ))
        for name in registry:
            conf = f"host/root/vpn-exits/{name}.conf"
            if conf not in names:
                raise ValueError("Exit configuration missing: " + name)
        # Inspect the Docker image archive without extracting it.
        docker_tar = archive.read("docker/images.tar")
        with tarfile.open(fileobj=__import__("io").BytesIO(docker_tar), mode="r:") as tar:
            members = tar.getmembers()
            if len(members) > 100000:
                raise ValueError("Docker image archive has too many entries")
            for member in members:
                p = PurePosixPath(member.name)
                if p.is_absolute() or ".." in p.parts:
                    raise ValueError("Unsafe Docker image archive path")
                if member.issym() or member.islnk() or member.isdev():
                    raise ValueError("Unsupported link/device in Docker image archive")
            image_manifest = tar.extractfile("manifest.json")
            if image_manifest is None:
                raise ValueError("Docker image manifest is missing")
            images = json.load(image_manifest)
            if not isinstance(images, list) or not images:
                raise ValueError("Docker image inventory is empty")
        return archive, manifest, registry, docker_tar


def inspect_docker_network(name, expected_subnet):
    data = json.loads(run(["docker", "network", "inspect", name]))
    if len(data) != 1:
        raise RuntimeError(f"Cannot inspect Docker network {name}")
    network = data[0]
    subnets = {
        item.get("Subnet")
        for item in (network.get("IPAM", {}).get("Config") or [])
    }
    if expected_subnet not in subnets:
        raise RuntimeError(
            f"{name} must contain {expected_subnet}; found {sorted(str(x) for x in subnets)}"
        )
    return network


def preflight(registry):
    run(["docker", "inspect", MAIN])
    state = json.loads(run(["docker", "inspect", MAIN]))[0]
    if not state.get("State", {}).get("Running"):
        raise RuntimeError("Main Amnezia container must already be running")
    networks = state.get("NetworkSettings", {}).get("Networks") or {}
    transit = networks.get(TRANSIT) or {}
    if transit.get("IPAddress") != "172.30.70.7":
        raise RuntimeError("Main Amnezia must retain 172.30.70.7 on vpn-transit")
    run(["docker", "exec", MAIN, "ip", "link", "show", "awg0"])
    inspect_docker_network(TRANSIT, "172.30.70.0/24")
    inspect_docker_network(WAN, "172.30.71.0/24")
    existing = set(run([
        "docker", "ps", "-a", "--format", "{{.Names}}"
    ]).splitlines())
    for name, cfg in registry.items():
        container = "exit-" + name
        if container not in existing:
            continue
        info = json.loads(run(["docker", "inspect", container]))[0]
        mounts = info.get("Mounts") or []
        expected_source = f"/root/vpn-exits/{name}.conf"
        if not any(
            m.get("Source") == expected_source
            and m.get("Destination") == f"/run/{name}.conf"
            and m.get("RW") is False
            for m in mounts
        ):
            raise RuntimeError(
                f"{container} has an unexpected config mount; refusing to replace it"
            )
        net = info.get("NetworkSettings", {}).get("Networks") or {}
        if TRANSIT in net and net[TRANSIT].get("IPAddress") not in (
            "", cfg["gateway"]
        ):
            raise RuntimeError(f"{container} has an unexpected transit IP")
        if WAN in net and net[WAN].get("IPAddress") not in (
            "", cfg["wan_ip"]
        ):
            raise RuntimeError(f"{container} has an unexpected WAN IP")


def destination_for(name):
    if name.startswith("application/"):
        relative = name[len("application/"):]
        if (relative.startswith("/") or ".." in PurePosixPath(relative).parts
                or relative.startswith("venv/")):
            return None
        if relative == ".env" or relative.startswith(".env."):
            return None
        if relative.endswith((".db", ".sqlite", ".sqlite3", ".key", ".pem", ".p12", ".pfx")):
            return None
        return Path("/opt/vpn-panel") / relative

    if name.startswith("host/usr/local/sbin/"):
        filename = name.rsplit("/", 1)[-1]
        if filename.startswith(("vpn-", "vcm-", "vcm_")) and filename.endswith((".py", ".sh")):
            return Path("/usr/local/sbin") / filename
        return None

    if name == "host/etc/default/vpn-cascade":
        return Path("/etc/default/vpn-cascade")

    if name.startswith("host/etc/vpn-cascade/"):
        relative = name[len("host/etc/vpn-cascade/"):]
        if relative == "config-save.pending.json" or ".." in PurePosixPath(relative).parts:
            return None
        return Path("/etc/vpn-cascade") / relative

    if name.startswith("host/root/vpn-exits/"):
        filename = name.rsplit("/", 1)[-1]
        if re.fullmatch(r"adm[0-9]{2,3}\.conf", filename):
            return Path("/root/vpn-exits") / filename
        return None

    if name.startswith("host/var/lib/vpn-panel/"):
        relative = name[len("host/var/lib/vpn-panel/"):]
        if ".." in PurePosixPath(relative).parts:
            return None
        return Path("/var/lib/vpn-panel") / relative

    if name.startswith("host/systemd/"):
        relative = name[len("host/systemd/"):]
        first = relative.split("/", 1)[0]
        if not first.startswith(("vpn-", "vcm-")):
            return None
        if first.endswith((".service", ".socket", ".timer")):
            if "/" not in relative:
                return Path("/etc/systemd/system") / relative
        match = re.fullmatch(
            r"((?:vpn|vcm)-[A-Za-z0-9@_.-]+\.(?:service|socket|timer))\.d/([A-Za-z0-9_.-]+)",
            relative
        )
        if match:
            return Path("/etc/systemd/system") / relative
        return None
    return None


def snapshot_file(path, snapshots, changed):
    if path in snapshots:
        return
    if path.exists() and path.is_file() and not path.is_symlink():
        stat = path.stat()
        snapshots[path] = (
            path.read_bytes(),
            stat.st_mode & 0o777,
            stat.st_uid,
            stat.st_gid,
        )
    else:
        snapshots[path] = None
    changed.append(path)


def restore_files(archive, snapshots, changed):
    for name in archive.namelist():
        destination = destination_for(name)
        if destination is None:
            continue
        data = archive.read(name)
        snapshot_file(destination, snapshots, changed)
        uid = gid = None
        if str(destination).startswith("/usr/local/sbin/"):
            mode = 0o755
        elif str(destination).startswith(("/etc/vpn-cascade/", "/root/vpn-exits/")):
            mode = 0o600
        elif str(destination).startswith("/var/lib/vpn-panel/"):
            mode = 0o600
            # StateDirectory is owned by the DynamicUser. Files restored as
            # root:root would be unreadable to the panel after the restart.
            parent_stat = destination.parent.stat()
            uid, gid = parent_stat.st_uid, parent_stat.st_gid
        else:
            mode = 0o644
        atomic_write(destination, data, mode, uid=uid, gid=gid)


def rollback_files(snapshots, changed):
    errors = []
    for path in reversed(changed):
        try:
            previous = snapshots[path]
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write(
                    path, previous[0], previous[1],
                    uid=previous[2], gid=previous[3],
                )
        except Exception as exc:
            errors.append(f"{path}: {exc}")
    return errors


def restore_exit_containers(registry, created):
    existing = set(run([
        "docker", "ps", "-a", "--format", "{{.Names}}"
    ]).splitlines())
    for name, cfg in registry.items():
        container = "exit-" + name
        if container not in existing:
            run([
                "docker", "create", "--name", container,
                "--restart=no",
                "--network", WAN, "--ip", cfg["wan_ip"],
                "--cap-add", "NET_ADMIN",
                "--device", "/dev/net/tun",
                "--mount",
                f"type=bind,src=/root/vpn-exits/{name}.conf,dst=/run/{name}.conf,readonly",
                "--entrypoint", "/bin/sh",
                "amnezia-awg2",
                "-c", "while :; do sleep 3600; done",
            ])
            created.append(container)
            run(["docker", "network", "connect", "--ip", cfg["gateway"], TRANSIT, container])
        else:
            info = json.loads(run(["docker", "inspect", container]))[0]
            networks = info.get("NetworkSettings", {}).get("Networks") or {}
            if WAN not in networks:
                run(["docker", "network", "connect", "--ip", cfg["wan_ip"], WAN, container])
            if TRANSIT not in networks:
                run(["docker", "network", "connect", "--ip", cfg["gateway"], TRANSIT, container])


def restore_services(registry):
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "restart", "vpn-cascade-guard.service"])
    run(["systemctl", "restart", "vpn-cascade.service"])
    for name in registry:
        service = f"vpn-exit@{name}.service"
        run(["systemctl", "enable", service])
        run(["systemctl", "restart", service], timeout=180)
    run(["systemctl", "restart", "vpn-failover.service"], timeout=180)
    run(["systemctl", "restart", "vpn-panel.service"], timeout=180)
    run(["systemctl", "restart", "vcm-backup.socket"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Validate the archive and current Docker prerequisites without restoring",
    )
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError("Run as root")
    if args.archive.is_symlink():
        raise ValueError("Backup archive must not be a symlink")
    archive_path = args.archive.resolve(strict=True)
    archive, manifest, registry, docker_tar = safe_archive(archive_path)
    preflight(registry)

    if args.check_only:
        print("VCM BACKUP CHECK: SUCCESS")
        print("Source version:", manifest.get("application_version"))
        print("Registered exit servers:", len(registry))
        print("Archive:", archive_path)
        print("Restore executed: NO")
        archive.close()
        return

    if not BACKUP_SCRIPT.is_file():
        raise RuntimeError("Current-state safety backup script is missing")
    safety = run(["/usr/bin/python3", str(BACKUP_SCRIPT)], timeout=1800)
    match = re.search(r"^File:\s*(.+\.vcm)\s*$", safety, re.M)
    if not match:
        raise RuntimeError("Could not create pre-restore safety backup")
    safety_path = Path(match.group(1))
    if not safety_path.is_file():
        raise RuntimeError("Pre-restore safety backup was not created")

    snapshots = {}
    changed = []
    created = []
    services_stopped = False
    try:
        services_stopped = True
        run(["systemctl", "stop", "vpn-failover.service"])
        for name in registry:
            run(["systemctl", "stop", f"vpn-exit@{name}.service"])

        # Docker images are loaded, but the main Amnezia container is never recreated.
        with tempfile.NamedTemporaryFile(prefix="vcm-images-", suffix=".tar", delete=False) as image_file:
            image_file.write(docker_tar)
            image_path = Path(image_file.name)
        try:
            run(["docker", "load", "-i", image_path], timeout=1800)
        finally:
            image_path.unlink(missing_ok=True)

        restore_files(archive, snapshots, changed)

        # The main Amnezia configuration is deliberately not restored.
        # Keep the host's current uplink and external networking untouched.
        if not REGISTRY.is_file() or not GUARD.is_file():
            raise RuntimeError("Restored VCM registry or firewall config is missing")
        current_registry = validate_registry(json.loads(REGISTRY.read_text()))

        env = os.environ.copy()
        env_file = Path("/etc/default/vpn-cascade")
        if env_file.is_file():
            for line in env_file.read_text().splitlines():
                if line.startswith("VCM_UPLINK_IFACE="):
                    env["VCM_UPLINK_IFACE"] = line.split("=", 1)[1].strip().strip("\"'")
        guard_text = run([
            "/usr/bin/python3", "/usr/local/sbin/vpn-guard.py",
            "/etc/vpn-cascade/servers.json"
        ], timeout=30, env=env)
        # Check generated policy before applying it.
        with tempfile.NamedTemporaryFile("w", prefix="vcm-guard-", delete=False) as guard_file:
            guard_file.write(guard_text)
            guard_path = Path(guard_file.name)
        try:
            run(["nft", "-c", "-f", guard_path])
            atomic_write(GUARD, guard_text.encode(), 0o600)
        finally:
            guard_path.unlink(missing_ok=True)

        restore_exit_containers(current_registry, created)
        restore_services(current_registry)

        for unit in (
            "vpn-cascade-guard.service", "vpn-cascade.service",
            "vpn-failover.service", "vpn-panel.service", "vcm-backup.socket"
        ):
            run(["systemctl", "is-active", "--quiet", unit])

        print("VCM RESTORE: SUCCESS")
        print("Source version:", manifest.get("application_version"))
        print("Restored exit servers:", len(current_registry))
        print("Main Amnezia container: PRESERVED")
        print("Main Amnezia awg0.conf: NOT MODIFIED")
        print("Host network, SSH and external firewall: NOT RESTORED")
        print("Safety backup:", safety_path)
        print("Restore completed. Verify the panel and VPN egress.")
    except Exception as exc:
        rollback_errors = rollback_files(snapshots, changed)
        for container in reversed(created):
            subprocess.run(["docker", "rm", "-f", container], capture_output=True, text=True)
        if services_stopped:
            try:
                run(["systemctl", "daemon-reload"])
                run(["systemctl", "restart", "vpn-cascade-guard.service"])
                run(["systemctl", "restart", "vpn-cascade.service"])
                for name in json.loads(REGISTRY.read_text()):
                    run(["systemctl", "restart", f"vpn-exit@{name}.service"], timeout=180)
                run(["systemctl", "restart", "vpn-failover.service"], timeout=180)
                run(["systemctl", "restart", "vpn-panel.service"], timeout=180)
            except Exception as rollback_exc:
                rollback_errors.append(str(rollback_exc))
        detail = f"Restore failed: {exc}"
        if rollback_errors:
            detail += " | Rollback requires manual attention: " + "; ".join(rollback_errors)
        detail += f" | Safety backup: {safety_path}"
        raise RuntimeError(detail) from exc


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("VCM RESTORE ERROR:", error, file=sys.stderr)
        sys.exit(1)
