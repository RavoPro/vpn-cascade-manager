#!/usr/bin/env python3

import os
import re
import stat
import json
import fcntl
import runpy
import argparse
import tempfile
from pathlib import Path

BASE = Path("/etc/vpn-cascade")
REGISTRY = BASE / "servers.json"
GUARD = BASE / "guard.nft"
CONTROL = Path("/var/lib/vpn-panel/control.json")
FAILOVER = "vpn-failover.service"

helpers = runpy.run_path(
    "/usr/local/sbin/vpn-provision.py"
)

run = helpers["run"]
atomic_write = helpers["atomic_write"]


def check_route(name, servers):

    routes = run(
        "docker", "exec", "amnezia-awg2",
        "ip", "-4", "route", "show", "table", "107"
    )

    gateways = [
        line.split()[2]
        for line in routes.splitlines()
        if line.startswith("default via ")
    ]

    if len(gateways) != 1:
        raise ValueError("No confirmed active route")

    if gateways[0] == servers[name]["gateway"]:
        raise ValueError("Cannot delete active server")

    if gateways[0] not in {
        s["gateway"] for s in servers.values()
    }:
        raise ValueError("Unknown active route")

    try:
        fd = os.open(
            CONTROL,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )

        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError("Invalid control file")
            raw = f.read(4097)

        if len(raw) > 4096:
            raise ValueError("Invalid control file")

        control = json.loads(raw)

    except FileNotFoundError:
        control = {"mode": "AUTO"}

    if control.get("mode") == "MANUAL":
        requested = control.get("server")

        if requested not in servers:
            raise ValueError("Invalid manual route")

        if requested == name:
            raise ValueError("Cannot delete selected server")

    elif control.get("mode") != "AUTO":
        raise ValueError("Invalid routing mode")



def check_delete_route(name, servers):

    routes = run(
        "docker", "exec", "amnezia-awg2",
        "ip", "-4", "route", "show", "table", "107"
    )

    gateways = [
        line.split()[2]
        for line in routes.splitlines()
        if line.startswith("default via ")
    ]

    if len(gateways) > 1:
        raise ValueError("Multiple active routes")

    active = None

    if gateways:

        active = next(
            (
                key for key, config in servers.items()
                if config["gateway"] == gateways[0]
            ),
            None
        )

        if active is None:
            raise ValueError("Unknown active route")

    if active == name and len(servers) > 1:
        raise ValueError("Cannot delete active server")

    return active


def reset_control(name, last):

    if last:
        CONTROL.unlink(missing_ok=True)
        return

    try:
        fd = os.open(
            CONTROL,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )

        with os.fdopen(fd, "rb") as f:

            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError("Invalid control file")

            raw = f.read(4097)

        if len(raw) > 4096:
            raise ValueError("Invalid control file")

        control = json.loads(raw)

    except FileNotFoundError:
        return

    if (
        control.get("mode") == "MANUAL"
        and control.get("server") == name
    ):
        CONTROL.unlink(missing_ok=True)


def delete(name, plan=False):

    if not re.fullmatch(r"adm[0-9]{2,3}", name):
        raise ValueError("Invalid server ID")

    if name == "adm07":
        raise ValueError("Reserved server")

    old_registry = REGISTRY.read_bytes()
    old_guard = GUARD.read_bytes()

    servers = json.loads(old_registry)

    if name not in servers:
        raise ValueError("Server not found")

    last = len(servers) == 1

    check_delete_route(name, servers)

    remaining = {
        key: config
        for key, config in sorted(
            servers.items(),
            key=lambda item: item[1]["priority"]
        )
        if key != name
    }

    for priority, config in enumerate(
        remaining.values(), 1
    ):
        config["priority"] = priority

    service = f"vpn-exit@{name}.service"
    container = f"exit-{name}"
    conf = Path(f"/root/vpn-exits/{name}.conf")

    with tempfile.TemporaryDirectory(dir=BASE) as tmp:

        candidate = Path(tmp) / "servers.json"
        firewall = Path(tmp) / "guard.nft"

        candidate.write_text(json.dumps(
            remaining, indent=2, ensure_ascii=False
        ))

        firewall.write_text(run(
            "python3",
            "/usr/local/sbin/vpn-guard.py",
            str(candidate)
        ) + "\n")

        run("nft", "-c", "-f", str(firewall))

        if plan:
            print(candidate.read_text())
            print("DELETE PLAN: OK")
            return

        run("systemctl", "stop", FAILOVER)

        changed = False

        try:
            active = check_delete_route(name, servers)

            run(
                "docker", "exec", "amnezia-awg2",
                "ip", "-4", "route", "replace",
                "unreachable", "default",
                "table", "107", "metric", "32767"
            )

            if last:

                if active is not None:
                    run(
                        "docker", "exec", "amnezia-awg2",
                        "ip", "-4", "route", "del",
                        "default", "table", "107",
                        "metric", "10"
                    )

                routes = run(
                    "docker", "exec", "amnezia-awg2",
                    "ip", "-4", "route", "show",
                    "table", "107"
                )

                if routes.strip() != "unreachable default metric 32767":
                    raise RuntimeError("Kill Switch verification failed")

                print("KILL SWITCH: BLOCKED")

            reset_control(name, last)

            changed = True

            run("systemctl", "disable", "--now", service)
            run("docker", "stop", container)

            atomic_write(GUARD, firewall.read_bytes())
            run("nft", "-f", str(GUARD))

            atomic_write(
                REGISTRY, candidate.read_bytes()
            )

            run("systemctl", "start", FAILOVER)

        except Exception:

            try:
                if changed:
                    atomic_write(REGISTRY, old_registry)
                    atomic_write(GUARD, old_guard)

                    run("nft", "-f", str(GUARD))
                    run("systemctl", "enable", "--now", service)

            finally:
                run("systemctl", "start", FAILOVER)

            raise

        try:
            run("docker", "rm", container)
            conf.unlink(missing_ok=True)

        except Exception:
            print("SERVER REMOVED: CLEANUP REQUIRED")
            raise

        print("SERVER DELETED SUCCESSFULLY")


if __name__ == "__main__":

    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("name")
    args = parser.parse_args()

    with open(BASE / "provision.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if Path("/etc/vpn-cascade/config-save.pending.json").exists():
            raise RuntimeError("Pending recovery exists")

        delete(args.name, args.plan)
