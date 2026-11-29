#!/usr/bin/env python3

import os
import re
import json
import fcntl
import base64
import tempfile
import subprocess
from pathlib import Path

BASE = Path("/etc/vpn-cascade")
JOURNAL = BASE / "config-save.pending.json"


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path, data):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent)

    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())

        os.replace(tmp, path)
        sync_dir(path.parent)

    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def begin(name, config, registry, guard, journal=JOURNAL):

    if journal.exists():
        raise RuntimeError("Pending recovery exists")

    data = {"name": name}

    for key, value in (
        ("config", config),
        ("registry", registry),
        ("guard", guard)
    ):
        data[key] = base64.b64encode(value).decode()

    atomic_write(journal, json.dumps(data).encode())


def finish(journal=JOURNAL):
    journal.unlink()
    sync_dir(journal.parent)


def recover(
    journal=JOURNAL,
    configs=Path("/root/vpn-exits"),
    registry=BASE / "servers.json",
    guard=BASE / "guard.nft"
):

    if not journal.exists():
        print("PENDING RECOVERY: NONE")
        return

    data = json.loads(journal.read_text())
    name = data["name"]

    if not re.fullmatch(r"adm[0-9]{2,3}", name) or name == "adm07":
        raise RuntimeError("Invalid recovery server")

    old = {
        key: base64.b64decode(data[key], validate=True)
        for key in ("config", "registry", "guard")
    }

    if name not in json.loads(old["registry"]):
        raise RuntimeError("Invalid recovery registry")

    atomic_write(configs / f"{name}.conf", old["config"])
    atomic_write(registry, old["registry"])
    atomic_write(guard, old["guard"])

    finish(journal)

    print(f"EMERGENCY RECOVERY: OK ({name})")


if __name__ == "__main__":

    with open(BASE / "provision.lock", "a") as lock:

        fcntl.flock(lock, fcntl.LOCK_EX)

        if JOURNAL.exists() and subprocess.run(
            ["systemctl", "is-active", "--quiet", "docker.service"]
        ).returncode == 0:
            raise RuntimeError("Recovery requires Docker to be stopped")

        recover()
