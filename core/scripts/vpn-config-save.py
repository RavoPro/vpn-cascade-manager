#!/usr/bin/env python3

import sys
import json
import fcntl
import runpy
import hashlib
import argparse
import tempfile
import subprocess
import time
from pathlib import Path

BASE = Path("/etc/vpn-cascade")
REGISTRY = BASE / "servers.json"
GUARD = BASE / "guard.nft"
FAILOVER = "vpn-failover.service"

editor = runpy.run_path(
    "/usr/local/sbin/vpn-config-edit.py"
)

validate_config = editor["validate_config"]
load_current = editor["load_current"]

journal = runpy.run_path(
    "/usr/local/sbin/vpn-config-journal.py"
)

atomic_write = journal["atomic_write"]

check_route = runpy.run_path(
    "/usr/local/sbin/vpn-delete.py"
)["check_route"]


def run(*args, timeout=120):

    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout
    )

    if result.returncode:
        raise RuntimeError(
            f"Operation failed: {args[0]} {args[1]}"
        )

    return result.stdout.strip()


def health_check(name, metadata):

    for attempt in range(5):

        try:
            trace = run(
                "docker", "exec", f"exit-{name}",
                "curl", "-4", "--noproxy", "*",
                "--interface", metadata["source"],
                "--connect-timeout", "2",
                "--max-time", "3", "-fsS",
                "https://1.1.1.1/cdn-cgi/trace",
                timeout=6
            )

            if f'ip={metadata["expected_ip"]}' in trace.splitlines():
                return

        except Exception:
            pass

        time.sleep(2)

    raise RuntimeError("VPN health check failed")


def verify_mount(name, data):

    actual = run(
        "docker", "exec", f"exit-{name}",
        "sha256sum", f"/run/{name}.conf"
    ).split()[0]

    expected = hashlib.sha256(data).hexdigest()

    if actual != expected:
        raise RuntimeError("Configuration mount mismatch")


def save(name, text, revision, plan=False):

    if journal["JOURNAL"].exists():
        raise RuntimeError("Pending recovery exists")

    current, _, servers = load_current(name)

    check_route(name, servers)

    clean, metadata = validate_config(
        name, text, revision
    )

    conf = Path(f"/root/vpn-exits/{name}.conf")
    service = f"vpn-exit@{name}.service"
    container = f"exit-{name}"

    old_config = conf.read_bytes()
    old_registry = REGISTRY.read_bytes()
    old_guard = GUARD.read_bytes()

    updated = json.loads(old_registry)
    updated[name].update(metadata)

    with tempfile.TemporaryDirectory(dir=BASE) as tmp:

        candidate = Path(tmp) / "servers.json"
        firewall = Path(tmp) / "guard.nft"

        candidate.write_text(json.dumps(
            updated, indent=2, ensure_ascii=False
        ))

        firewall.write_text(run(
            "python3",
            "/usr/local/sbin/vpn-guard.py",
            str(candidate)
        ) + "\n")

        run("nft", "-c", "-f", str(firewall))

        if plan:
            print("CONFIG VALIDATION: OK")
            print("FIREWALL VALIDATION: OK")
            print("ACTIVE ROUTE PROTECTION: OK")
            print("SAVE PLAN: OK")
            return

        run("systemctl", "is-active", FAILOVER)
        run("systemctl", "stop", FAILOVER)

        changed = False

        try:

            check_route(name, servers)

            journal["begin"](
                name, old_config, old_registry, old_guard
            )

            changed = True

            run("systemctl", "stop", service)
            run("docker", "stop", "-t", "5", container)

            atomic_write(conf, clean.encode())
            atomic_write(REGISTRY, candidate.read_bytes())
            atomic_write(GUARD, firewall.read_bytes())

            run("nft", "-f", str(GUARD))
            run("systemctl", "start", service)

            verify_mount(name, clean.encode())
            health_check(name, metadata)

        except Exception:

            if changed:

                try:
                    run("systemctl", "stop", service)
                    run("docker", "stop", "-t", "5", container)

                    atomic_write(conf, old_config)
                    atomic_write(REGISTRY, old_registry)
                    atomic_write(GUARD, old_guard)

                    run("nft", "-f", str(GUARD))
                    run("systemctl", "start", service)

                    verify_mount(name, old_config)

                    health_check(name, servers[name])

                    journal["finish"]()

                    print("ROLLBACK: OK")

                except Exception:
                    print("ROLLBACK: MANUAL CHECK REQUIRED")
                    raise

            raise

        finally:
            run("systemctl", "start", FAILOVER)

        journal["finish"]()

        print("CONFIG SAVED SUCCESSFULLY")


if __name__ == "__main__":

    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("name")
    args = parser.parse_args()

    raw = sys.stdin.buffer.read(262145)

    if len(raw) > 262144:
        sys.exit("Request too large")

    data = json.loads(raw)

    with open(BASE / "provision.lock", "a") as lock:

        fcntl.flock(lock, fcntl.LOCK_EX)

        save(
            args.name,
            data["config"],
            data["revision"],
            args.plan
        )
