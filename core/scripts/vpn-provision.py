#!/usr/bin/env python3

import os
import sys
import json
import time
import fcntl
import runpy
import tempfile
import subprocess
from pathlib import Path

BASE = Path("/etc/vpn-cascade")
REGISTRY = BASE / "servers.json"
GUARD = BASE / "guard.nft"

prepare = runpy.run_path(
    "/usr/local/sbin/vpn-add.py"
)["prepare"]


def run(*args, timeout=120, env=None):
    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env
    )

    if result.returncode:
        raise RuntimeError(
            f"Command failed: {args[0]} {args[1]}"
        )

    return result.stdout.strip()


def atomic_write(path, data):
    fd, filename = tempfile.mkstemp(dir=path.parent)

    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())

        os.replace(filename, path)

    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def private_key(text):
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "PrivateKey":
            return value.strip()

    raise ValueError("Missing private key")


def provision(name, priority, auto, text, plan=False,
              display_name=None):

    if display_name is not None:
        display_name = display_name.strip()

        if not 1 <= len(display_name) <= 80 or not display_name.isprintable():
            raise ValueError("Invalid display name")

        existing = json.loads(REGISTRY.read_text())

        labels = {
            s.get("label", key).casefold()
            for key, s in existing.items()
        }

        if display_name.casefold() in labels or display_name.casefold() == "adm07":
            raise ValueError("Display name already in use")

        name = next(
            (f"adm{i:02d}" for i in range(9, 1000)
             if f"adm{i:02d}" not in existing),
            None
        )

        if name is None:
            raise ValueError("No free server ID")


    clean, servers = prepare(
        name, priority, auto, text
    )

    if display_name is not None:
        servers[name]["label"] = display_name

    config = servers[name]
    container = "exit-" + name
    service = f"vpn-exit@{name}.service"
    conf = Path(f"/root/vpn-exits/{name}.conf")

    if plan:
        print(json.dumps(servers, indent=2))
        print("PLAN: OK")
        return

    if conf.exists():
        raise ValueError("Configuration already exists")

    for existing in conf.parent.glob("*.conf"):
        if private_key(existing.read_text()) == private_key(clean):
            raise ValueError("VPN private key already in use")

    names = run(
        "docker", "ps", "-a",
        "--format", "{{.Names}}"
    ).splitlines()

    if container in names:
        raise ValueError("Container already exists")

    for network, address in (
        ("vpn-transit", config["gateway"]),
        ("vpn-exit-wan", config["wan_ip"])
    ):
        info = json.loads(run(
            "docker", "network", "inspect", network
        ))[0]

        for item in (info.get("Containers") or {}).values():
            if item["IPv4Address"].split("/")[0] == address:
                raise ValueError("Docker address already in use")

    old_guard = GUARD.read_bytes()

    with tempfile.TemporaryDirectory(dir=BASE) as tmp:
        candidate = Path(tmp) / "servers.json"
        firewall = Path(tmp) / "guard.nft"

        candidate.write_text(json.dumps(servers, indent=2))

        firewall.write_text(run(
            "python3",
            "/usr/local/sbin/vpn-guard.py",
            str(candidate)
        ) + "\n")

        run("nft", "-c", "-f", str(firewall))

        committed = False
        guard_changed = False

        try:
            atomic_write(conf, clean.encode())

            run("docker", "run", "-d",
                "--name", container,
                "--restart=no",
                "--network", "vpn-exit-wan",
                "--ip", config["wan_ip"],
                "--cap-add", "NET_ADMIN",
                "--device", "/dev/net/tun",
                "--mount",
                f"type=bind,src={conf},dst=/run/{name}.conf,readonly",
                "--entrypoint", "/bin/sh",
                "amnezia-awg2",
                "-c", "while :; do sleep 3600; done"
            )

            run("docker", "network", "connect",
                "--ip", config["gateway"],
                "vpn-transit", container
            )

            run("nft", "-f", str(firewall))
            guard_changed = True

            env = dict(os.environ)
            env["VPN_REGISTRY"] = str(candidate)

            run(
                "/usr/local/sbin/vpn-exit-up.sh",
                name, env=env
            )

            healthy = False

            for attempt in range(5):
                try:
                    result = run(
                        "docker", "exec", container,
                        "curl", "-4", "--noproxy", "*",
                        "--interface", config["source"],
                        "--connect-timeout", "3",
                        "--max-time", "5", "-fsS",
                        "https://1.1.1.1/cdn-cgi/trace",
                        timeout=10
                    )

                    if f'ip={config["expected_ip"]}' in result.splitlines():
                        healthy = True
                        break

                except (RuntimeError, subprocess.TimeoutExpired):
                    pass

                time.sleep(2)

            if not healthy:
                raise RuntimeError("VPN health check failed")

            atomic_write(GUARD, firewall.read_bytes())

            run("systemctl", "enable", service)

            atomic_write(REGISTRY, candidate.read_bytes())
            committed = True

            run("systemctl", "start", service)
            run("systemctl", "restart", "vpn-failover.service")

            print(f"{name}: ADDED SUCCESSFULLY")

        except Exception:

            if not committed:
                subprocess.run(
                    ["systemctl", "disable", service],
                    capture_output=True
                )

                subprocess.run(
                    ["docker", "rm", "-f", container],
                    capture_output=True
                )

                conf.unlink(missing_ok=True)

                if guard_changed:
                    atomic_write(GUARD, old_guard)
                    run("nft", "-f", str(GUARD))

                print("PROVISIONING ROLLED BACK")

            else:
                print("SERVER REGISTERED: SERVICE CHECK REQUIRED")

            raise


if __name__ == "__main__":

    args = sys.argv[1:]
    flags = args[3:]
    if any(x not in ("--plan", "--display-name") for x in flags):
        sys.exit("Invalid arguments")

    plan = "--plan" in flags
    display_mode = "--display-name" in flags
    args = args[:3]

    if len(args) != 3 or args[2] not in ("true", "false"):
        sys.exit("Usage: vpn-provision.py NAME PRIORITY true|false [--plan]")

    raw = sys.stdin.buffer.read(32769)

    if len(raw) > 32768:
        sys.exit("Configuration too large")

    with open(BASE / "provision.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if Path("/etc/vpn-cascade/config-save.pending.json").exists():
            raise RuntimeError("Pending recovery exists")

        provision(
            args[0],
            int(args[1]),
            args[2] == "true",
            raw.decode("utf-8"),
            plan,
            display_name=args[0] if display_mode else None
        )
