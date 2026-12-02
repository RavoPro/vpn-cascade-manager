#!/usr/bin/env python3

import json
from vpn_history import observe
from vpn_rotation import base_order, tick, validate_settings
import os
import stat
import time
import subprocess
from pathlib import Path
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

INTERVAL = 5
FAIL_LIMIT = 3
RECOVERY_TIME = 60

REGISTRY = Path("/etc/vpn-cascade/servers.json")
SERVERS = json.loads(REGISTRY.read_text())

if not isinstance(SERVERS, dict):
    raise RuntimeError("Invalid server registry")


status_file = Path("/run/vpn-failover/status.json")
failures = {name: 0 for name in SERVERS}
online_since = {name: None for name in SERVERS}
previous = {}

CONTROL = Path("/var/lib/vpn-panel/control.json")


SETTINGS = Path("/var/lib/vpn-panel/failover-settings.json")

def read_settings():
    try:
        fd = os.open(
            SETTINGS,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )

        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError("Invalid settings file")
            raw = f.read(4097)

        if len(raw) > 4096:
            raise ValueError("Settings too large")

        data = json.loads(raw)

        interval = data["interval"]
        recovery = data["recovery_time"]
        revision = data["revision"]

        if type(interval) is not int or not 2 <= interval <= 60:
            raise ValueError("Invalid interval")

        if type(recovery) is not int or not 0 <= recovery <= 600:
            raise ValueError("Invalid recovery time")

        if not isinstance(revision, str) or len(revision) != 32:
            raise ValueError("Invalid revision")

        return interval, recovery, revision, None

    except FileNotFoundError:
        return 5, 60, "default", None

    except Exception:
        return 5, 60, "default", "Invalid settings"


def read_control():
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
            raise ValueError("Control file too large")

        data = json.loads(raw)
        mode = data.get("mode")
        server = data.get("server")

        if mode == "AUTO":
            return "AUTO", None, None

        if mode == "OFF" and server is None:
            return "OFF", None, None

        if mode == "MANUAL" and (
            server is None or server in SERVERS
        ):
            return "MANUAL", server, None

        raise ValueError("Invalid mode or server")

    except FileNotFoundError:
        return "AUTO", None, None

    except Exception as exc:
        return "INVALID", None, str(exc)


def probe(name):
    config = SERVERS[name]

    try:
        result = subprocess.run(
            [
                "docker", "exec", "exit-" + name,
                "curl", "-4", "--noproxy", "*",
                "--interface", config["source"],
                "--connect-timeout", "2",
                "--max-time", "3", "-fsS",
                "https://1.1.1.1/cdn-cgi/trace"
            ],
            capture_output=True,
            text=True,
            timeout=4.5
        )

        if result.returncode == 0:
            for line in result.stdout.splitlines():
                if line.startswith("ip="):
                    return line[3:].strip()

    except (subprocess.TimeoutExpired, OSError):
        pass

    return ""


def entry_command(*args):
    return subprocess.check_output(
        ["docker", "exec", "amnezia-awg2", *args],
        text=True,
        timeout=3
    ).strip()


def get_active():
    routes = entry_command(
        "ip", "-4", "route", "show", "table", "107"
    )

    for line in routes.splitlines():
        if line.startswith("default via "):
            gateway = line.split()[2]

            for name, config in SERVERS.items():
                if config["gateway"] == gateway:
                    return name

            raise RuntimeError("Unknown gateway: " + gateway)

    return None


def select_exit(active, states, order=None):
    ranks = {name: i for i, name in enumerate(order)} if order is not None else {name: config['priority'] for name, config in SERVERS.items()}
    available = sorted(
        [name for name in SERVERS
         if states[name]["status"] == "ONLINE" and SERVERS[name]["auto"]],
        key=lambda name: ranks[name]
    )

    if active is None or not SERVERS[active]["auto"] or states[active]["status"] == "OFFLINE":
        return available[0] if available else None

    for name in available:
        if (
            ranks[name] < ranks[active]
            and states[name]["stable_seconds"] >= RECOVERY_TIME
        ):
            return name

    return active


def switch_exit(current, target):
    if current == target:
        return

    entry_command(
        "ip", "-4", "route", "replace",
        "unreachable", "default",
        "table", "107", "metric", "32767"
    )

    if target is None:
        entry_command(
            "ip", "-4", "route", "del", "default",
            "table", "107", "metric", "10"
        )
    else:
        addresses = entry_command("ip", "-o", "-4", "addr", "show")

        transit = next(
            line.split()[1].split("@")[0]
            for line in addresses.splitlines()
            if "172.30.70.7/24" in line.split()
        )

        entry_command(
            "ip", "-4", "route", "replace", "default",
            "via", SERVERS[target]["gateway"],
            "dev", transit,
            "table", "107", "metric", "10"
        )

    print(
        f"SWITCH | {current or 'BLOCKED'} -> {target or 'BLOCKED'}",
        flush=True
    )


ROTATION_SETTINGS = Path("/var/lib/vpn-panel/rotation-settings.json")
ROTATION_STATE = Path("/var/lib/vpn-cascade-rotation.json")


def rotation_order(mode, states, current):
    order = base_order(SERVERS)
    try:
        fd = os.open(ROTATION_SETTINGS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError("Invalid rotation settings")
            raw = f.read(4097)
        if len(raw) > 4096:
            raise ValueError("Rotation settings too large")
        data = json.loads(raw)
        settings = validate_settings(data["enabled"], data["hours"])
    except FileNotFoundError:
        settings = {"enabled": False, "hours": 2}
    except Exception:
        return None, {"enabled": False, "error": "Invalid rotation settings"}

    signature = [order, settings]
    try:
        old = json.loads(ROTATION_STATE.read_text())
        if old["signature"] != signature:
            old = {}
        offset = old.get("offset", 0)
        deadline = old.get("deadline")
        if type(offset) is not int or (deadline is not None and type(deadline) not in (int, float)):
            raise ValueError("Invalid rotation state")
    except Exception:
        old = {}
        offset, deadline = 0, None

    now = time.time()
    due = deadline is not None and now >= deadline
    if due and settings['enabled'] and mode == 'AUTO' and current in order:
        offset = order.index(current)
    rotated, offset, deadline = tick(
        order, offset, deadline, now, settings["hours"],
        settings["enabled"], mode
    )
    if due and settings["enabled"] and mode == "AUTO" and rotated:
        # Advance to an eligible exit, not merely the next configured slot.
        candidates = [
            name for name in rotated if name != current
            and states[name]["status"] == "ONLINE"
            and (current is None or states[current]["status"] == "OFFLINE"
                 or states[name]["stable_seconds"] >= RECOVERY_TIME)
        ]
        chosen = candidates[0] if candidates else current
        if chosen in order:
            offset = order.index(chosen)
            rotated = order[offset:] + order[:offset]
    state = {"signature": signature, "offset": offset, "deadline": deadline}
    try:
        if old != state:
            tmp = ROTATION_STATE.with_suffix(".tmp")
            with tmp.open("w") as f:
                json.dump(state, f)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(ROTATION_STATE)
    except Exception:
        return None, dict(settings, error="Cannot persist rotation state")
    return rotated if settings["enabled"] and mode == "AUTO" else None, dict(
        settings, next_at=deadline, order=rotated
    )


history_previous = None

with ThreadPoolExecutor(max_workers=max(1, len(SERVERS))) as pool:
    while True:
        settings = read_settings()
        INTERVAL, RECOVERY_TIME, settings_revision, settings_error = settings

        started = time.monotonic()
        results = dict(zip(SERVERS, pool.map(probe, SERVERS)))
        states = {}

        for name, config in SERVERS.items():
            ip = results[name]
            now = time.monotonic()

            if ip == config["expected_ip"]:
                failures[name] = 0
                state = "ONLINE"

                if online_since[name] is None:
                    online_since[name] = now
            else:
                failures[name] += 1
                online_since[name] = None
                state = "OFFLINE" if failures[name] >= FAIL_LIMIT else "DEGRADED"

            stable = (
                int(now - online_since[name])
                if online_since[name] is not None else 0
            )

            states[name] = {
                "status": state,
                "expected_ip": config["expected_ip"],
                "actual_ip": ip,
                "priority": config["priority"],
                "label": config.get("label", name),
                "auto": config["auto"],
                "failures": failures[name],
                "stable_seconds": stable
            }

            if previous.get(name) != state:
                print(f"{name} | {state} | IP={ip} | failures={failures[name]}", flush=True)
                previous[name] = state

        mode, requested, control_error = read_control()
        rotation = {}

        active = None
        current = None
        routing_error = None

        try:
            current = get_active()
            order, rotation = rotation_order(mode, states, current)
            if mode == "AUTO":
                target = select_exit(current, states, order)

            elif mode == "MANUAL" and requested is not None:
                state = states[requested]["status"]

                if state == "ONLINE":
                    target = requested
                elif state == "DEGRADED" and current == requested:
                    target = requested
                else:
                    target = None

            else:
                target = None
            switch_exit(current, target)
            active = get_active()
            # Status order previews the next available exit from the actual active exit.
            if rotation.get('enabled') and mode == 'AUTO' and active in (order or []):
                i = order.index(active)
                following = order[i+1:] + order[:i]
                rotation['order'] = [active] + [name for name in following
                                               if states[name]['status'] == 'ONLINE']

        except Exception as exc:
            routing_error = str(exc)
            print(f"ROUTING ERROR | {exc}", flush=True)

        status = {
            "mode": mode,
            "requested_server": requested,
            "control_error": control_error,
            "active_server": active,
            "routing_error": routing_error,
            "rotation": rotation,
            "settings_revision": settings_revision,
            "settings_error": settings_error,
            "interval": INTERVAL,
            "recovery_time": RECOVERY_TIME,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "servers": states
        }

        tmp = status_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(status, indent=2))
        tmp.replace(status_file)

        try:
            observe(history_previous, status, current)
        except Exception as exc:
            print("HISTORY ERROR:", type(exc).__name__, flush=True)

        history_previous = status

        deadline = started + INTERVAL

        while time.monotonic() < deadline:
            if (
                read_settings() != settings
                or read_control() != (mode, requested, control_error)
            ):
                break

            time.sleep(min(
                0.5,
                max(0, deadline - time.monotonic())
            ))
