#!/usr/bin/env python3

import os
import re
import json
import socket
import hashlib
import shutil
import subprocess
from pathlib import Path

SCRIPT = Path("/opt/vpn-panel/core/scripts/vcm-backup.py")
SOURCE = Path("/var/backups/vcm")
TRANSFER = Path("/var/lib/vcm-transfer")
GROUP = "vcm-backup"

def respond(conn, data):
    conn.sendall(json.dumps(data).encode() + b"\n")


def handle(data):
    if data.get("action") != "create":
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
        conn.settimeout(600)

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
