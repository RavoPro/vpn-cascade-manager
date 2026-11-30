#!/usr/bin/env python3

import os
import re
import json
import socket
import hashlib
import shutil
import subprocess
import zipfile
import tarfile
import io
import posixpath
from pathlib import Path

SCRIPT = Path("/opt/vpn-panel/core/scripts/vcm-backup.py")
SOURCE = Path("/var/backups/vcm")
TRANSFER = Path("/var/lib/vcm-transfer")
UPLOAD = Path("/var/lib/vcm-upload")
RESTORE_SCRIPT = Path("/usr/local/sbin/vcm-restore.py")
GROUP = "vcm-backup"

def respond(conn, data):
    conn.sendall(json.dumps(data).encode() + b"\n")


def inspect_archive(filename, directory=TRANSFER):
    if not isinstance(filename, str):
        raise ValueError("Invalid filename")

    if not re.fullmatch(r"vcm-backup-[0-9-]+\.vcm", filename):
        raise ValueError("Invalid filename")

    path = directory / filename

    if path.is_symlink() or not path.is_file():
        raise ValueError("Archive not found")

    if path.resolve().parent != directory.resolve():
        raise ValueError("Invalid archive path")

    if path.stat().st_size > 2 * 1024**3:
        raise ValueError("Archive exceeds size limit")

    required = {
        "docker/containers.json",
        "docker/all-networks.json",
        "docker/images.tar",
        "docker/images-inspect.json",
        "host/etc/vpn-cascade/servers.json",
        "host/network/interfaces.json",
        "host/network/routes.json",
        "host/network/rules.json",
        "host/firewall/nft-ruleset.txt",
        "amnezia/awg0.conf"
    }

    with zipfile.ZipFile(path, "r") as archive:
        if archive.testzip() is not None:
            raise ValueError("ZIP CRC verification failed")

        entries = archive.infolist()
        names = [item.filename for item in entries]

        if len(names) != len(set(names)):
            raise ValueError("Duplicate archive entries")

        for item in entries:
            name = item.filename
            if (name.startswith("/") or
                "\\\\" in name or
                ".." in name.split("/") or
                posixpath.normpath(name) != name):
                raise ValueError("Unsafe archive path")

        if "manifest.json" not in names:
            raise ValueError("Manifest missing")

        manifest = json.loads(archive.read("manifest.json"))

        if manifest.get("format") != "VCM":
            raise ValueError("Invalid VCM format")

        version = manifest.get("application_version")
        if version not in {"1.2.0", "1.3.0", "1.3.1", "1.3.2", "1.3.3", "1.3.4", "1.3.5"}:
            raise ValueError("Unsupported VCM version")

        files = manifest.get("files")
        if not isinstance(files, dict) or not files:
            raise ValueError("Invalid manifest")

        missing = sorted(required - set(names))
        if missing:
            raise ValueError("Required files missing: " + ", ".join(missing))

        total_size = 0

        for name, info in files.items():
            if name not in names:
                raise ValueError("Manifest file missing: " + name)

            data = archive.read(name)
            total_size += len(data)

            if len(data) != info.get("size"):
                raise ValueError("File size mismatch: " + name)

            digest = hashlib.sha256(data).hexdigest()
            if digest != info.get("sha256"):
                raise ValueError("SHA-256 mismatch: " + name)

        if set(files) != set(names) - {"manifest.json"}:
            raise ValueError("Manifest and archive contents differ")

        docker_tar = archive.read("docker/images.tar")

        with tarfile.open(fileobj=io.BytesIO(docker_tar), mode="r:") as tar:
            members = tar.getmembers()
            image_manifest = tar.extractfile("manifest.json")

            if image_manifest is None:
                raise ValueError("Docker image manifest missing")

            docker_images = json.load(image_manifest)

            if not isinstance(docker_images, list) or not docker_images:
                raise ValueError("Docker image inventory is empty")

        servers = json.loads(
            archive.read("host/etc/vpn-cascade/servers.json")
        )

        containers = json.loads(
            archive.read("docker/containers.json")
        )

        return {
            "status": "SUCCESS",
            "filename": filename,
            "version": version,
            "source_host": manifest.get("host"),
            "target_host": os.uname().nodename,
            "same_host": manifest.get("host") == os.uname().nodename,
            "created_at": manifest.get("created_at"),
            "files": len(files),
            "total_uncompressed_bytes": total_size,
            "servers": len(servers),
            "containers": len(containers),
            "docker_images": len(docker_images),
            "docker_archive_bytes": len(docker_tar),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "restore_executed": False
        }


def handle(data):
    action = data.get("action")

    if action == "inspect":
        return inspect_archive(data.get("filename"))

    if action == "inspect_upload":
        return inspect_archive(data.get("filename"), UPLOAD)

    if action == "restore_upload":
        filename = data.get("filename")
        if not isinstance(filename, str) or not re.fullmatch(
            r"vcm-backup-[0-9-]+\.vcm", filename
        ):
            return {"status": "ERROR", "message": "Invalid archive filename"}
        path = UPLOAD / filename
        try:
            # Re-validate immediately before privileged execution.
            checked = inspect_archive(filename, UPLOAD)
            if checked.get("same_host") is not True:
                raise ValueError("Восстановление разрешено только на исходном сервере")
            result = subprocess.run(
                ["/usr/bin/python3", str(RESTORE_SCRIPT), "--archive", str(path)],
                capture_output=True, text=True, timeout=1800
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "Restore failed").strip().splitlines()[-1]
                return {"status": "ERROR", "message": detail[:300]}
            return {"status": "SUCCESS", "message": "Восстановление VPN Cascade успешно завершено. Сеть хоста, SSH и главный Amnezia не изменялись."}
        except subprocess.TimeoutExpired:
            return {"status": "ERROR", "message": "Превышено время восстановления. Проверьте сохранённый журнал и резервную копию отката."}
        except Exception as exc:
            return {"status": "ERROR", "message": str(exc)[:300]}
        finally:
            path.unlink(missing_ok=True)

    if action != "create":
        return {"status": "ERROR", "message": "Unsupported action"}

    result = subprocess.run(
        ["/usr/bin/python3", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=600
    )

    if result.returncode != 0:
        return {"status": "ERROR", "message": "Backup creation failed"}

    match = re.search(r"^File:\s*(.+\.vcm)\s*$", result.stdout, re.M)

    if not match:
        return {"status": "ERROR", "message": "Archive path not found"}

    source = Path(match.group(1)).resolve()

    if source.parent != SOURCE.resolve() or not source.is_file():
        return {"status": "ERROR", "message": "Invalid archive path"}

    if source.is_symlink():
        return {"status": "ERROR", "message": "Invalid archive"}

    filename = source.name

    if not re.fullmatch(r"vcm-backup-[0-9-]+\.vcm", filename):
        return {"status": "ERROR", "message": "Invalid filename"}

    temporary = TRANSFER / (filename + ".tmp")
    destination = TRANSFER / filename

    try:
        shutil.copyfile(source, temporary)
        os.chown(temporary, 0, __import__("grp").getgrnam(GROUP).gr_gid)
        os.chmod(temporary, 0o640)
        os.replace(temporary, destination)
    finally:
        if temporary.exists():
            temporary.unlink()

    digest = hashlib.sha256(destination.read_bytes()).hexdigest()

    return {
        "status": "SUCCESS",
        "filename": filename,
        "size": destination.stat().st_size,
        "sha256": digest
    }

server = socket.socket(fileno=3)

while True:
    conn, _ = server.accept()

    with conn:
        conn.settimeout(1900)

        try:
            with conn.makefile("rb") as stream:
                raw = stream.readline(4097)

            if not raw or len(raw) > 4096:
                raise ValueError("Invalid request")

            request = json.loads(raw)

            if not isinstance(request, dict):
                raise ValueError("Invalid request")

            response = handle(request)

        except Exception:
            response = {
                "status": "ERROR",
                "message": "VCM operation failed"
            }

        try:
            respond(conn, response)
        except OSError:
            pass
