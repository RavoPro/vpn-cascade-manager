#!/usr/bin/env python3
"""Root-only update worker; invoked by systemd, never by a shell from the UI."""
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path("/var/lib/vcm-update")
REPO = "RavoPro/vpn-cascade-manager"

def status(percent, phase, state="running"):
    ROOT.mkdir(mode=0o755, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=ROOT, delete=False) as f:
        json.dump(dict(percent=percent, phase=phase, state=state, updated_at=time.time()), f)
        os.fchmod(f.fileno(), 0o644)
        name = f.name
    os.replace(name, ROOT / "status.json")

def version(value):
    if not re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError("Invalid version")
    return tuple(map(int, value.lstrip("v").split(".")))

def fetch(url, limit):
    req = urllib.request.Request(url, headers={"User-Agent": "VCM-updater"})
    with urllib.request.urlopen(req, timeout=30) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Response too large")
    return data

def main():
    progress = 0
    try:
        status(0, "prepare")
        current = version(Path("/opt/vpn-panel/VERSION").read_text().strip())
        release = json.loads(fetch("https://api.github.com/repos/" + REPO + "/releases/latest", 1048576))
        tag = release["tag_name"]
        if release.get("draft") or release.get("prerelease") or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
            raise ValueError("Invalid stable release")
        if version(tag) <= current:
            status(100, "up_to_date", "success")
            return
        with tempfile.TemporaryDirectory(prefix="vcm-update-") as work:
            script = Path(work) / "install-vcm.sh"
            script.write_bytes(fetch("https://raw.githubusercontent.com/" + REPO + "/" + tag + "/install-vcm.sh", 1048576))
            if not re.search(rb'^VCM_VERSION="' + tag[1:].encode() + rb'"$', script.read_bytes(), re.M):
                raise ValueError("Installer version mismatch")
            env = dict(os.environ, VCM_WEB_PROGRESS="1", TERM="dumb")
            with subprocess.Popen(["/bin/bash", str(script)], cwd=work, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace") as proc:
                for line in proc.stdout:
                    print(line, end="", flush=True)
                    match = re.fullmatch(r"VCM_PROGRESS ([0-9]+) ([a-z_]+)", line.strip())
                    if match:
                        progress = max(progress, min(99, int(match[1])))
                        status(progress, match[2])
                if proc.wait() != 0:
                    raise RuntimeError("Installer failed")
        if version(Path("/opt/vpn-panel/VERSION").read_text().strip()) != version(tag):
            raise RuntimeError("Installed version mismatch")
        status(100, "complete", "success")
    except Exception as exc:
        print(type(exc).__name__, str(exc), flush=True)
        status(progress, "failed", "error")
        raise

if __name__ == "__main__":
    main()
