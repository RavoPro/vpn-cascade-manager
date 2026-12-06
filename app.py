import json
import socket
import re
import os
import ipaddress
import urllib.request
import urllib.error
import secrets
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from flask import (
    Flask, jsonify, render_template_string,
    request, redirect, url_for, abort, send_file
)

app = Flask(__name__)


def installed_version():
    try:
        value = Path(__file__).with_name('VERSION').read_text(encoding='utf-8').strip()
    except OSError:
        return 'Версия неизвестна'
    return f'v{value}' if re.fullmatch(r'\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?', value) else 'Версия неизвестна'


@app.context_processor
def inject_version():
    return {'vcm_version': installed_version(), 'vcm_update_csrf': CSRF_TOKEN}


@app.get("/api/vcm/update/check")
def vcm_update_check():
    current = installed_version()
    def version(value):
        if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", value):
            return None
        return tuple(map(int, value[1:].split(".")))
    if version(current) is None:
        return jsonify(message="Не удалось определить установленную версию. Проверьте VERSION через SSH."), 409
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/RavoPro/vpn-cascade-manager/releases/latest",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "VCM-update-check"})
        with urllib.request.urlopen(req, timeout=5) as response:
            release = json.loads(response.read(262144))
        latest = release.get("tag_name", "")
        if not version(latest) or release.get("draft") or release.get("prerelease"):
            raise ValueError("Invalid stable release")
        return jsonify(current=current, latest=latest, available=version(latest) > version(current))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return jsonify(message="Опубликованный стабильный релиз не найден."), 404
        return jsonify(message="GitHub недоступен. Повторите проверку позже."), 502
    except (OSError, ValueError, TypeError):
        return jsonify(message="Не удалось проверить обновления."), 502


@app.post("/api/vcm/update/start")
def vcm_update_start():
    if not secrets.compare_digest(request.form.get("csrf_token", "").encode(), CSRF_TOKEN.encode()):
        abort(403)
    check = vcm_update_check()
    if isinstance(check, tuple):
        return check
    if not check.get_json().get("available"):
        return jsonify(message="Нет доступного обновления."), 409
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(3)
            conn.connect("/run/vcm-update-trigger.sock")
        return jsonify(message="Запрос на обновление передан."), 202
    except OSError:
        return jsonify(message="Служба обновления недоступна."), 503


@app.get("/api/vcm/update/status")
def vcm_update_status():
    try:
        return jsonify(json.loads(Path("/var/lib/vcm-update/status.json").read_text()))
    except (OSError, ValueError):
        return jsonify(state="idle", percent=0, phase="idle")


@app.template_filter("stable_duration")
def stable_duration(value):
    try:
        seconds = max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return "—"
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = []
    if days:
        parts.append(f"{days} д.")
    if days or hours:
        parts.append(f"{hours} ч.")
    if days or hours or minutes:
        parts.append(f"{minutes} мин.")
    parts.append(f"{seconds} сек.")
    return " ".join(parts)

app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024 * 1024
STATUS = Path("/run/vpn-failover/status.json")
CONTROL = Path("/var/lib/vpn-panel/control.json")
CSRF_TOKEN = secrets.token_urlsafe(32)
VCM_TRANSFER = Path("/var/lib/vcm-transfer")
VCM_UPLOAD = Path("/var/lib/vcm-upload")

@app.before_request
def check_host():
    if request.host not in ("127.0.0.1:8080", "localhost:8080"):
        abort(403)

@app.after_request
def security_headers(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if response.mimetype == "text/html" and response.status_code == 200:
        html = response.get_data(as_text=True)
        if "</body>" in html:
            loader = Path("/opt/vpn-panel/loader.html").read_text()
            loader = loader.replace("changes.forEach(update => update());", "changes.forEach(update => update()); window.renderIpPrivacy?.();")
            response.set_data(html.replace("</body>", loader + "</body>", 1))
    return response

@app.post("/control")
def control():
    job = import_status()

    if job.get("action") in ("delete", "config_save") and job.get("status") == "RUNNING":
        abort(409)

    token = request.form.get("csrf_token", "")

    if not secrets.compare_digest(token, CSRF_TOKEN):
        abort(403)

    choice = request.form.get("choice", "")

    snapshot = get_status()

    if choice == "AUTO":
        data = {"mode": "AUTO", "server": None}

    elif choice == "OFF":
        data = {"mode": "OFF", "server": None}

    elif choice == "MANUAL":
        if snapshot["stale"] or snapshot.get("routing_error"):
            abort(409)

        selected = (
            snapshot.get("requested_server")
            if snapshot.get("mode") == "MANUAL"
            else snapshot.get("active_server")
        )

        if selected not in snapshot["servers"]:
            selected = None

        data = {"mode": "MANUAL", "server": selected}

    elif not snapshot["stale"] and choice in snapshot["servers"]:
        data = {"mode": "MANUAL", "server": choice}

    else:
        abort(400)

    fd, filename = tempfile.mkstemp(
        prefix=".control-",
        dir=CONTROL.parent
    )

    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())

        os.replace(filename, CONTROL)

    finally:
        if os.path.exists(filename):
            os.unlink(filename)

    if request.headers.get("X-VPN-Loader") == "1":
        return jsonify(status="ACCEPTED", accepted_at=datetime.now(timezone.utc).isoformat())
    return redirect(url_for("index"), code=303)


def get_status():
    try:
        data = json.loads(STATUS.read_text())
        checked = datetime.fromisoformat(data["checked_at"])
        data["stale"] = (
            datetime.now(timezone.utc) - checked
        ).total_seconds() > max(20, 2 * data.get('interval', 5) + 10)
        return data
    except Exception as exc:
        return {"error": str(exc), "stale": True, "servers": {}}


@app.post("/settings/failover")
def save_failover_settings():

    token = request.form.get("csrf_token", "")

    if not secrets.compare_digest(
        token.encode(), CSRF_TOKEN.encode()
    ):
        abort(403)

    if import_status().get("status") == "RUNNING":
        return jsonify(
            status="ERROR",
            message="Дождитесь завершения текущей операции"
        ), 409

    try:
        interval = int(request.form.get("interval", ""))
        recovery = int(request.form.get("recovery_time", ""))
    except ValueError:
        return jsonify(
            status="ERROR",
            message="Введите целые числа"
        ), 400

    if not 2 <= interval <= 60:
        return jsonify(
            status="ERROR",
            message="Интервал проверки: от 2 до 60 секунд"
        ), 400

    if not 0 <= recovery <= 600:
        return jsonify(
            status="ERROR",
            message="Время восстановления: от 0 до 600 секунд"
        ), 400

    revision = secrets.token_hex(16)

    data = {
        "interval": interval,
        "recovery_time": recovery,
        "revision": revision
    }

    target = CONTROL.parent / "failover-settings.json"

    fd, filename = tempfile.mkstemp(
        prefix=".failover-",
        dir=target.parent
    )

    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())

        os.replace(filename, target)

        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    finally:
        if os.path.exists(filename):
            os.unlink(filename)

    return jsonify(
        status="ACCEPTED",
        revision=revision
    )





@app.post("/settings/rotation")
def save_rotation_settings():
    if not secrets.compare_digest(request.form.get("csrf_token", "").encode(), CSRF_TOKEN.encode()):
        abort(403)
    if import_status().get("status") == "RUNNING":
        abort(409)
    try:
        hours = int(request.form.get("hours", ""))
    except ValueError:
        abort(400)
    if not 1 <= hours <= 168:
        abort(400)
    data = {"enabled": request.form.get("enabled") == "1", "hours": hours}
    target = CONTROL.parent / "rotation-settings.json"
    fd, filename = tempfile.mkstemp(prefix=".rotation-", dir=target.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(filename, target)
        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(filename):
            os.unlink(filename)
    return redirect(url_for("routing_page"), code=303)


def vcm_request(data):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(1900)
        conn.connect("/run/vcm-backup.sock")
        conn.sendall(json.dumps(data).encode() + b"\n")

        with conn.makefile("rb") as stream:
            raw = stream.readline(8193)

        if not raw or len(raw) > 8192:
            raise ValueError("Invalid VCM response")

        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("Invalid VCM response")

        return result


@app.post("/settings/backup/create")
def vcm_backup_create():
    token = request.form.get("csrf_token", "")

    if not secrets.compare_digest(
        token.encode(), CSRF_TOKEN.encode()
    ):
        abort(403)

    try:
        result = vcm_request({"action": "create"})

        if result.get("status") != "SUCCESS":
            return "VCM backup creation failed", 500

        filename = result.get("filename", "")

        if not re.fullmatch(
            r"vcm-backup-[0-9-]+\.vcm", filename
        ):
            abort(500)

        path = VCM_TRANSFER / filename

        if path.is_symlink():
            abort(404)

        resolved = path.resolve(strict=True)

        if resolved.parent != VCM_TRANSFER.resolve():
            abort(404)

        if not resolved.is_file():
            abort(404)

        return send_file(
            str(resolved),
            as_attachment=True,
            download_name=filename,
            mimetype="application/octet-stream",
            max_age=0
        )

    except Exception:
        app.logger.exception("VCM backup failed")
        return "Не удалось создать резервную копию", 500



@app.post("/settings/backup/inspect")
def vcm_backup_inspect():
    token = request.form.get("csrf_token", "")

    if not secrets.compare_digest(token.encode(), CSRF_TOKEN.encode()):
        abort(403)

    uploaded = request.files.get("archive")
    if not uploaded or not uploaded.filename:
        return jsonify(status="ERROR", message="Файл не выбран"), 400
    if not uploaded.filename.lower().endswith(".vcm"):
        return jsonify(status="ERROR", message="Требуется файл .vcm"), 400

    filename = (
        "vcm-backup-"
        + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        + "-" + str(secrets.randbelow(10**10)).zfill(10) + ".vcm"
    )
    path = VCM_UPLOAD / filename
    temporary_path = None

    try:
        # Remove abandoned verified uploads from previous browser sessions.
        cutoff = datetime.now(timezone.utc).timestamp() - 3600
        for stale in VCM_UPLOAD.glob("vcm-backup-*.vcm"):
            try:
                if stale.is_file() and not stale.is_symlink() and stale.stat().st_mtime < cutoff:
                    stale.unlink()
            except OSError:
                pass
        fd, temporary = tempfile.mkstemp(prefix=".upload-", dir=str(VCM_UPLOAD))
        os.close(fd)
        temporary_path = Path(temporary)
        uploaded.save(str(temporary_path))
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, path)

        result = vcm_request({"action": "inspect_upload", "filename": filename})
        if result.get("status") != "SUCCESS":
            path.unlink(missing_ok=True)
            return jsonify(result), 400

        # Keep the verified upload until the explicit restore request.
        result["upload_id"] = filename
        result["restore_executed"] = False
        return jsonify(result)

    except Exception:
        app.logger.exception("VCM archive inspection failed")
        path.unlink(missing_ok=True)
        return jsonify(
            status="ERROR",
            message="Не удалось проверить резервную копию"
        ), 500
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


@app.post("/settings/backup/restore")
def vcm_backup_restore():
    token = request.form.get("csrf_token", "")
    if not secrets.compare_digest(token.encode(), CSRF_TOKEN.encode()):
        abort(403)

    if import_status().get("status") == "RUNNING":
        return jsonify(status="ERROR", message="Дождитесь завершения текущей операции VPN"), 409

    filename = request.form.get("upload_id", "")
    if not re.fullmatch(r"vcm-backup-[0-9-]+\.vcm", filename):
        return jsonify(status="ERROR", message="Некорректный идентификатор архива"), 400

    try:
        result = vcm_request({"action": "restore_upload", "filename": filename})
        status = 200 if result.get("status") == "SUCCESS" else 400
        return jsonify(result), status
    except Exception:
        app.logger.exception("VCM restore request failed")
        return jsonify(status="ERROR", message="Не удалось выполнить восстановление"), 500


def load_registry_cid():
    target = Path("/var/lib/vpn-panel/registry.json")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        cid = data.get("cid", "") if isinstance(data, dict) else ""
        return cid if isinstance(cid, str) and re.fullmatch(r"VCM-[A-Za-z0-9][A-Za-z0-9-]{1,58}", cid) else ""
    except (OSError, ValueError, TypeError):
        return ""


@app.get("/settings/failover")
def failover_settings_page():

    s = get_status()

    return render_template_string("""
<!DOCTYPE html>
<html lang="ru">
<head>
<link rel="icon" type="image/svg+xml" href="/static/vcm-logo.svg?v=2">
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<!-- VCM restore: auto-refresh disabled -->
<title>Настройки — VCM</title>

<style>
* { box-sizing:border-box; }

body {
    margin:0;
    background:#0b1120;
    color:#e2e8f0;
    font:15px Arial,sans-serif;
}

main {
    width:100%;
    max-width:1250px;
    min-width:0;
    margin:0 auto;
    padding:34px;
}

.topline {
    display:flex;
    align-items:center;
    justify-content:space-between;
    gap:16px;
    flex-wrap:wrap;
}

h1 {
    font-size:32px;
    margin:0 0 8px;
}

.subtitle {
    color:#94a9c5;
    margin:0 0 30px;
    font-size:16px;
}

.updated {
    background:#1b293d;
    border:1px solid #40516a;
    border-radius:9px;
    padding:12px 18px;
    color:#cbd5e1;
}

.settings-card {
    background:#141f32;
    border:1px solid #33465f;
    border-radius:14px;
    padding:28px;
    margin-bottom:22px;
}

.settings-card h2 {
    font-size:21px;
    margin:0 0 10px;
}

.description {
    color:#94a9c5;
    line-height:1.6;
    margin-bottom:26px;
}

.setting-row {
    display:grid;
    grid-template-columns:minmax(0,1fr) 180px;
    align-items:center;
    gap:20px;
    padding:22px 0;
    border-bottom:1px solid #334155;
}

.setting-title {
    font-size:16px;
    font-weight:bold;
}

.setting-hint {
    color:#94a9c5;
    font-size:13px;
    margin-top:7px;
}

.setting-input {
    display:flex;
    align-items:center;
    justify-content:flex-end;
    gap:9px;
}

.setting-input input {
    width:100px;
    padding:12px;
    background:#0b1120;
    color:#e2e8f0;
    border:1px solid #40516a;
    border-radius:8px;
    font-size:17px;
    text-align:center;
}

.setting-input input:focus {
    outline:none;
    border-color:#22c55e;
}

.unit { color:#94a9c5; }

.error-row {
    margin-top:22px;
    padding:15px;
    background:#101a2b;
    border:1px solid #334155;
    border-radius:8px;
    display:flex;
    justify-content:space-between;
    gap:12px;
}

.green { color:#4ade80; }
.yellow { color:#fbbf24; }
.red { color:#f87171; }

.actions {
    display:flex;
    justify-content:space-between;
    align-items:center;
    gap:12px;
    flex-wrap:wrap;
    margin-top:30px;
}

.actions button {
    padding:13px 20px;
    border-radius:8px;
    font-size:15px;
    font-weight:bold;
    cursor:pointer;
}

.reset {
    background:#263449;
    border:1px solid #475569;
    color:#e2e8f0;
}

.save {
    background:#166534;
    border:1px solid #22c55e;
    color:white;
}

.actions button:disabled {
    opacity:.35;
    cursor:not-allowed;
    pointer-events:none;
}

.note {
    color:#94a9c5;
    font-size:13px;
    margin-top:22px;
    line-height:1.6;
}


/* VCM Backup Design */
.vcm-backup-header {
    display:flex;
    align-items:center;
    gap:22px;
    margin-bottom:24px;
}

.vcm-backup-icon {
    width:60px;
    height:60px;
    flex:0 0 60px;
    display:flex;
    align-items:center;
    justify-content:center;
    border-radius:12px;
    background:#1b2b42;
    border:1px solid #334963;
    color:#cbd9ec;
}

.vcm-backup-title {
    border-left:2px solid #4ade80;
    padding-left:24px;
}

.vcm-backup-title h2 {
    margin:0 0 7px;
    font-size:23px;
}

.vcm-backup-title p {
    margin:0;
    color:#a9c2df;
    font-size:16px;
}

.vcm-backup-grid {
    display:grid;
    grid-template-columns:1fr 1fr;
    gap:18px;
}

.vcm-card-form {
    margin:0;
    min-width:0;
}

.vcm-card-action {
    width:100%;
    min-height:89px;
    display:flex;
    align-items:center;
    gap:22px;
    padding:17px 24px;
    text-align:left;
    border-radius:12px;
    font-family:inherit;
    color:#eaf2ff;
    cursor:pointer;
    transition:background .2s,border-color .2s,
               box-shadow .2s,transform .2s;
}

.vcm-card-action svg {
    width:48px;
    height:48px;
    flex:0 0 48px;
    stroke:currentColor;
    fill:none;
    stroke-width:2.5;
    stroke-linecap:round;
    stroke-linejoin:round;
}

.vcm-card-copy {
    display:flex;
    flex-direction:column;
    gap:7px;
    min-width:0;
}

.vcm-card-copy strong {
    font-size:17px;
    font-weight:700;
}

.vcm-card-copy span {
    font-size:14px;
    color:#b5c9e2;
    line-height:1.4;
}

.vcm-card-create {
    background:linear-gradient(110deg,#102f2d,#142b31);
    border:1px solid #23865b;
}

.vcm-card-create svg {
    color:#4ade80;
}

.vcm-card-create:hover {
    background:linear-gradient(110deg,#174238,#173a3e);
    border-color:#4ade80;
    box-shadow:0 0 18px rgba(34,197,94,.12);
}

.vcm-card-restore {
    background:linear-gradient(110deg,#17253a,#142237);
    border:1px solid #405773;
}

.vcm-card-restore svg {
    color:#c5d5e9;
}

.vcm-card-restore:hover:not(:disabled) {
    background:#20334c;
    border-color:#7793b5;
}

.vcm-card-action:active:not(:disabled) {
    transform:translateY(1px);
}

.vcm-card-action:focus-visible {
    outline:2px solid #60a5fa;
    outline-offset:3px;
}

.vcm-card-action:disabled {
    cursor:not-allowed;
    opacity:.8;
}

@media(max-width:750px) {
    .vcm-backup-grid {
        grid-template-columns:1fr;
    }
}

@media(max-width:550px) {
    .vcm-backup-header {
        gap:12px;
    }
    .vcm-backup-icon {
        width:48px;
        height:48px;
        flex-basis:48px;
    }
    .vcm-backup-title {
        padding-left:14px;
    }
    .vcm-backup-title h2 {
        font-size:19px;
    }
    .vcm-backup-title p {
        font-size:13px;
    }
    .vcm-card-action {
        padding:15px;
        gap:14px;
    }
}


@media(max-width:850px) {
    main { padding:20px 16px; }
}

@media(max-width:550px) {
    .setting-row {
        grid-template-columns:1fr;
        gap:14px;
    }
    .setting-input { justify-content:flex-start; }
    .settings-card { padding:20px; }
}
</style>

<link rel="stylesheet" href="/static/vpn-sidebar.css">
</head>

<body>
<div class="vpn-shell">

{% include "sidebar.html" %}

<main>

<div class="topline">
<h1>Настройки</h1>

</div>

<p class="subtitle">
Резервное копирование и параметры VPN
</p>



<div class="settings-card" style="margin-bottom:22px">

    <div class="vcm-backup-header">
        <div class="vcm-backup-icon">
            <svg viewBox="0 0 24 24" width="34" height="34"
                 fill="none" stroke="currentColor"
                 stroke-width="1.5" stroke-linecap="round"
                 stroke-linejoin="round" aria-hidden="true">

                <!-- Верхний диск -->
                <ellipse cx="12" cy="5" rx="7.5" ry="2.8"
                         fill="currentColor" stroke="none"/>

                <!-- Боковые стенки -->
                <path d="M4.5 5v14
                         c0 1.55 3.35 2.8 7.5 2.8
                         s7.5-1.25 7.5-2.8V5"/>

                <!-- Разделение дисков -->
                <path d="M4.5 9.5
                         c0 1.55 3.35 2.8 7.5 2.8
                         s7.5-1.25 7.5-2.8"/>

                <path d="M4.5 14
                         c0 1.55 3.35 2.8 7.5 2.8
                         s7.5-1.25 7.5-2.8"/>
            </svg>
        </div>

        <div class="vcm-backup-title">
            <h2>Резервное копирование</h2>
            <p>Создание и восстановление резервной копии конфигурации VPN Cascade Manager</p>
        </div>
    </div>

    <div class="vcm-backup-grid">

        <form class="vcm-card-form"
              method="post"
              action="/settings/backup/create">
            <input type="hidden" name="csrf_token"
                   value="{{ csrf_token }}">

            <button type="submit"
                    class="vcm-card-action vcm-card-create">
                <svg viewBox="0 0 24 24" aria-hidden="true">
                    <path d="M12 3v12"/>
                    <path d="m7 10 5 5 5-5"/>
                    <path d="M4 17v4h16v-4"/>
                </svg>
                <span class="vcm-card-copy">
                    <strong>Создать резервную копию</strong>
                    <span>Сохранить текущие настройки в файл .vcm</span>
                </span>
            </button>
        </form>

        <form id="vcm-upload-form"
              class="vcm-card-form"
              method="post"
              enctype="multipart/form-data"
              action="/settings/backup/inspect">

            <input type="hidden" name="csrf_token"
                   value="{{ csrf_token }}">

            <input id="vcm-archive"
                   type="file"
                   name="archive"
                   accept=".vcm"
                   required
                   style="display:none">

            <button type="button"
                    id="vcm-restore-button"
                    class="vcm-card-action vcm-card-restore">

                <svg viewBox="0 0 24 24" aria-hidden="true">
                    <path d="M12 15V3"/>
                    <path d="m7 8 5-5 5 5"/>
                    <path d="M4 15v6h16v-6"/>
                </svg>

                <span class="vcm-card-copy">
                    <strong>Восстановить из резервной копии</strong>
                    <span>Загрузить файл .vcm и восстановить настройки</span>
                </span>
            </button>
        </form>

        <div id="vcm-inspect-result"
             style="display:none;grid-column:1/-1;
                    margin-top:12px;padding:18px;
                    border:1px solid #405773;border-radius:12px;
                    color:#eaf2ff"
             aria-live="polite">
        </div>

    </div>
</div>

<div class="settings-card">

<h2>Параметры проверки соединения</h2>

<p class="description">
Настройте периодичность проверки выходных серверов
и время, необходимое для восстановления стабильного соединения.
</p>

<form id="failover-settings"
method="post"
action="/settings/failover">

<input type="hidden" name="csrf_token" value="{{ csrf_token }}">

<div class="setting-row">
<div>
<div class="setting-title">Интервал проверки</div>
<div class="setting-hint">
Как часто Failover проверяет доступность серверов
</div>
</div>

<div class="setting-input">
<input type="number" name="interval"
min="2" max="60" step="1"
value="{{ s.get('interval', 5) }}" required>
<span class="unit">сек.</span>
</div>
</div>

<div class="setting-row">
<div>
<div class="setting-title">Время восстановления</div>
<div class="setting-hint">
Сколько сервер должен работать стабильно перед возвратом в маршрутизацию
</div>
</div>

<div class="setting-input">
<input type="number" name="recovery_time"
min="0" max="600" step="1"
value="{{ s.get('recovery_time', 60) }}" required>
<span class="unit">сек.</span>
</div>
</div>

<div class="error-row">
<span>Ошибки маршрутизации</span>
<strong class="{{ 'yellow' if s.stale else ('red' if s.get('routing_error') else 'green') }}">
{{ 'Неизвестно' if s.stale else (s.get('routing_error') or 'Нет') }}
</strong>
</div>

<div class="actions">
<button type="button" class="reset"
id="failover-defaults" disabled>
По умолчанию
</button>

<button type="submit" class="save" disabled>
Сохранить настройки
</button>
</div>

</form>

<p class="note">
Изменения вступают в силу после подтверждения службой Failover.
Стандартные значения: интервал проверки — 5 секунд,
время восстановления — 60 секунд.
</p>

</div>

<section class="settings-card tg-panel" aria-labelledby="telegram-title">
<style>
.tg-panel{padding:24px 28px}
.tg-head{display:flex;align-items:center;gap:18px;padding-bottom:18px;border-bottom:1px solid #33465f}
.tg-logo{width:50px;height:50px;flex:0 0 50px;display:grid;place-items:center;border-radius:12px;background:#079bdc;color:#fff;font-size:27px;font-weight:bold}
.tg-headline{border-left:2px solid #4ade80;padding-left:20px;min-width:0}
.tg-headline h2{margin:0 0 5px;font-size:22px}
.tg-headline p{margin:0;color:#a9c2df;font-size:14px}
.tg-state{margin-left:auto;display:inline-flex;align-items:center;gap:9px;padding:8px 15px;border:1px solid #d6a72b;border-radius:24px;color:#facc15;white-space:nowrap;font-weight:bold;font-size:13px;background:#292615}
.tg-overview{display:grid;grid-template-columns:minmax(180px,1fr) minmax(220px,1.2fr) minmax(160px,.9fr);gap:22px;align-items:center;padding:18px 2px;border-bottom:1px solid #33465f}
.tg-field label{display:block;color:#dbeafe;font-size:13px;font-weight:bold;margin-bottom:7px}
.tg-value{min-height:38px;display:flex;align-items:center;gap:10px;padding:6px 12px;border:1px solid #526985;border-radius:9px;background:#0b172a;color:#f8fafc;font-size:15px;overflow-wrap:anywhere}
.tg-value strong{font-weight:600;flex:1;min-width:0}
.tg-cid-control{display:flex;align-items:center;gap:0;min-width:0;height:38px;border:1px solid #526985;border-radius:9px;background:#0b172a;overflow:hidden}
.tg-cid-control input{flex:1;width:100%;min-width:0;height:36px;padding:6px 11px;background:transparent;color:#f8fafc;border:0;outline:0;font-size:14px;font-weight:600;letter-spacing:.2px}
.tg-cid-control input::placeholder{color:#7186a1}
.tg-cid-control button{width:39px;height:36px;flex:0 0 39px;display:grid;place-items:center;border:0;border-left:1px solid #526985;background:#172b43;color:#dbeafe;cursor:pointer}
.tg-cid-control button:hover:not(:disabled){background:#23415f;color:#fff}
.tg-cid-control button:disabled{opacity:.4;cursor:not-allowed}
.tg-cid-control svg{width:19px;height:19px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.tg-field{position:relative;min-width:0}
.tg-cid-copy-status{position:absolute;top:calc(100% + 2px);left:0;display:block;min-height:0;margin:0;color:#4ade80;font-size:11px;line-height:14px;pointer-events:none}
.tg-users-total{display:flex;align-items:center;justify-content:center;gap:13px;min-height:48px;border-left:1px solid #526985;color:#4ade80;font-size:15px}
.tg-users-total span{color:#f8fafc}
.tg-people-icon{width:30px;height:30px;flex:0 0 30px;fill:#4ade80}
.tg-users-title .people{width:27px;height:27px;flex:0 0 27px;fill:#4ade80}
.tg-users-total strong{font-size:20px;color:#4ade80}
.tg-users-toolbar{display:flex;align-items:center;gap:14px;flex-wrap:wrap;padding:16px 0 10px}
.tg-users-title{display:flex;align-items:center;gap:12px;margin-right:auto;font-size:19px;font-weight:bold}
.tg-users-title .people{color:#4ade80;font-size:25px}
.tg-action{display:inline-flex;align-items:center;justify-content:center;gap:10px;min-height:40px;padding:9px 16px;border-radius:9px;font-size:14px;font-weight:bold;text-decoration:none;white-space:nowrap}
.tg-add{background:#08753d;border:1px solid #22c55e;color:#fff;opacity:.65;cursor:not-allowed}
.tg-open{background:#087bc5;border:1px solid #38bdf8;color:#fff}
.tg-table-wrap{width:100%;overflow-x:auto}
.tg-table{width:100%;min-width:700px;border-collapse:collapse;text-align:left}
.tg-table thead{color:#cbd5e1;font-size:12px}
.tg-table th{padding:12px 9px;border-bottom:1px solid #526985;font-weight:600;white-space:nowrap}
.tg-table td{padding:14px 9px;border-bottom:1px solid #33465f;color:#e2e8f0}
.tg-empty{text-align:center!important;color:#9fb4ce!important;padding:26px 12px!important}
.tg-footnote{display:flex;gap:10px;align-items:flex-start;margin:13px 2px 0;color:#a9c2df;font-size:12px;line-height:1.55}
.tg-footnote .info{font-size:17px;color:#cbd5e1}
@media(max-width:760px){
 .tg-panel{padding:18px 15px}
 .tg-head{gap:12px;flex-wrap:wrap}
 .tg-headline{padding-left:12px}
 .tg-headline h2{font-size:19px}
 .tg-state{margin-left:62px}
 .tg-overview{grid-template-columns:1fr;gap:13px}
 .tg-users-total{justify-content:flex-start;border-left:0;border-top:1px solid #526985;padding-top:13px}
 .tg-users-toolbar{align-items:stretch}
 .tg-users-title{width:100%}
 .tg-action{flex:1}
}
</style>
<div class="tg-head">
 <div class="tg-logo" aria-hidden="true">
  <svg viewBox="0 0 24 24" width="34" height="34" role="img" focusable="false" aria-hidden="true">
   <path fill="currentColor" d="M23.91 3.79 20.3 20.85c-.27 1.2-.98 1.5-1.98.94l-5.47-4.03-2.64 2.54c-.29.29-.53.53-1.09.53l.39-5.56L19.63 6.9c.42-.37-.09-.58-.65-.21L7.75 13.8l-5.43-1.7c-1.18-.37-1.2-1.18.25-1.75L21.8 2.07c.98-.36 1.84.24 2.11 1.72z"/>
  </svg>
 </div>
 <div class="tg-headline">
  <h2 id="telegram-title">Интеграция с Telegram</h2>
  <p>Подключение сервера к Telegram-боту для удалённого мониторинга</p>
 </div>
 <div class="tg-state"><span aria-hidden="true">●</span> Требуется Registry</div>
</div>
<div class="tg-overview">
 <div class="tg-field">
  <label>Сервер</label>
  <div class="tg-value"><strong>{{ main_server_name }}</strong></div>
 </div>
 <div class="tg-field">
  <label for="registry-cid">Уникальный идентификатор (CID)</label>
  <div class="tg-cid-control">
   <input id="registry-cid" type="text" value="{{ registry_cid }}" placeholder="CID ещё не назначен" readonly aria-readonly="true" autocomplete="off">
   <button id="registry-cid-copy" type="button" title="Скопировать CID" aria-label="Скопировать CID" {% if not registry_cid %}disabled{% endif %}>
    <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2"></rect><path d="M16 8V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h3"></path></svg>
   </button>
  </div>
  <span id="registry-cid-copy-status" class="tg-cid-copy-status" role="status" aria-live="polite"></span>
 </div>
 <div class="tg-users-total">
  <svg class="tg-people-icon" viewBox="0 0 32 32" aria-hidden="true">
   <path d="M12 15a5.5 5.5 0 1 0 0-11 5.5 5.5 0 0 0 0 11Zm10-1a4.5 4.5 0 1 0 0-9 4.5 4.5 0 0 0 0 9ZM12 18c-5.7 0-10 3.1-10 7.2V28h19v-2.8C21 21.1 17.7 18 12 18Zm10-1c-.9 0-1.8.1-2.6.3 2.5 1.5 4 3.7 4 6.4V28h6v-2.5c0-4.8-3-8.5-7.4-8.5Z"/>
  </svg>
  <span>Пользователи:</span><strong>—</strong>
 </div>
</div>
<div class="tg-users-toolbar">
 <div class="tg-users-title">
  <svg class="people" viewBox="0 0 32 32" aria-hidden="true">
   <path d="M12 15a5.5 5.5 0 1 0 0-11 5.5 5.5 0 0 0 0 11Zm10-1a4.5 4.5 0 1 0 0-9 4.5 4.5 0 0 0 0 9ZM12 18c-5.7 0-10 3.1-10 7.2V28h19v-2.8C21 21.1 17.7 18 12 18Zm10-1c-.9 0-1.8.1-2.6.3 2.5 1.5 4 3.7 4 6.4V28h6v-2.5c0-4.8-3-8.5-7.4-8.5Z"/>
  </svg> Пользователи</div>
 <button type="button" class="tg-action tg-add" disabled title="Создание приглашений будет включено после подключения Registry">＋ Добавить пользователя</button>
 <a class="tg-action tg-open" href="https://t.me/VCM_by_Ravo_bot" target="_blank" rel="noopener noreferrer">➤ Открыть бота</a>
</div>
<div class="tg-table-wrap">
 <table class="tg-table">
  <thead><tr>
   <th scope="col">№</th><th scope="col">Имя пользователя</th><th scope="col">Telegram ID</th><th scope="col">Код подключения</th><th scope="col">Статус</th><th scope="col">Действия</th>
  </tr></thead>
  <tbody><tr><td class="tg-empty" colspan="6">Список пользователей появится после подключения защищённого сервиса Registry.</td></tr></tbody>
 </table>
</div>
<p class="tg-footnote"><span class="info" aria-hidden="true">ⓘ</span><span>После подключения Registry здесь будут отображаться пользователи, их Telegram ID и статусы доступа. При добавлении пользователя будет создаваться одноразовый код подключения со сроком действия 10 минут.</span></p>
</section>

</main>
</div>

<script>
(function() {
    const form = document.getElementById("failover-settings");
    if (!form) return;

    const interval = form.elements.interval;
    const recovery = form.elements.recovery_time;
    const save = form.querySelector(".save");
    const reset = document.getElementById("failover-defaults");

    const initial = {
        interval: interval.value,
        recovery_time: recovery.value
    };

    function update() {
        const dirty =
            interval.value !== initial.interval ||
            recovery.value !== initial.recovery_time;

        const valid =
            interval.value !== "" &&
            recovery.value !== "" &&
            interval.checkValidity() &&
            recovery.checkValidity();

        save.disabled = !dirty || !valid;
        reset.disabled = !dirty;
        window.settingsDirty = dirty;
    }

    interval.addEventListener("input", update);
    recovery.addEventListener("input", update);

    reset.addEventListener("click", function() {
        interval.value = 5;
        recovery.value = 60;
        update();
    });

    update();
})();

(function() {
    const form = document.getElementById("vcm-upload-form");
    if (!form) return;

    const input = document.getElementById("vcm-archive");
    const button = document.getElementById("vcm-restore-button");
    const result = document.getElementById("vcm-inspect-result");
    const csrf = form.querySelector('input[name="csrf_token"]').value;
    let verifiedUploadId = null;

    button.addEventListener("click", function() {
        if (!button.disabled) input.click();
    });

    input.addEventListener("change", function() {
        if (!input.files.length) return;
        verifiedUploadId = null;
        const file = input.files[0];
        result.style.display = "block";
        if (!file.name.toLowerCase().endsWith(".vcm")) {
            result.textContent = "Допускаются только файлы .vcm";
            input.value = "";
            return;
        }
        result.textContent = "Архив " + file.name + ": загрузка и проверка...";
        form.requestSubmit();
    });

    form.addEventListener("submit", async function(event) {
        event.preventDefault();
        if (!input.files.length) return;
        const file = input.files[0];
        button.disabled = true;
        result.style.display = "block";
        result.textContent = "Загрузка и проверка архива...";

        try {
            const response = await fetch(form.action, {
                method: "POST", body: new FormData(form), credentials: "same-origin"
            });
            const data = await response.json();
            if (!response.ok || data.status !== "SUCCESS") {
                throw new Error(data.message || "Проверка архива не пройдена");
            }
            verifiedUploadId = data.upload_id;
            result.replaceChildren();
            const heading = document.createElement("h3");
            heading.textContent = "Проверка резервной копии успешна";
            result.appendChild(heading);

            const rows = [
                ["Файл", file.name], ["Версия VCM", data.version],
                ["Исходный сервер", data.source_host],
                ["Целевой сервер", data.target_host],
                ["Совпадение серверов", data.same_host ? "Да" : "Нет"],
                ["VPN-серверов в архиве", data.servers],
                ["Docker-контейнеров в снимке", data.containers],
                ["Docker-образов", data.docker_images],
                ["SHA-256", data.sha256]
            ];
            for (const [label, value] of rows) {
                const line = document.createElement("p");
                line.style.margin = "8px 0";
                line.style.overflowWrap = "anywhere";
                const strong = document.createElement("strong");
                strong.textContent = label + ": ";
                line.append(strong, document.createTextNode(String(value ?? "—")));
                result.appendChild(line);
            }

            if (!data.same_host) {
                const warning = document.createElement("p");
                warning.style.color = "#facc15";
                warning.textContent = "Восстановление разрешено только на исходном сервере.";
                result.appendChild(warning);
                verifiedUploadId = null;
            } else {
                const notice = document.createElement("p");
                notice.style.color = "#facc15";
                notice.textContent = "Проверка завершена. Сеть хоста, SSH и главный Amnezia не будут восстанавливаться.";
                result.appendChild(notice);
                const restoreButton = document.createElement("button");
                restoreButton.type = "button";
                restoreButton.className = "vcm-card-action vcm-card-restore";
                restoreButton.style.cssText = `
                    width:100%;
                    min-height:80px;
                    padding:20px 24px;
                    background:linear-gradient(110deg,#3b3217,#332b14);
                    border:1px solid #eab308;
                    border-radius:12px;
                    color:#fde68a;
                    font-size:17px;
                    font-weight:700;
                    letter-spacing:.2px;
                    box-shadow:0 0 16px rgba(234,179,8,.12);
                    cursor:pointer;
                `;
                restoreButton.textContent = "Подтвердить восстановление";
                restoreButton.addEventListener("click", async function() {
                    if (!verifiedUploadId) return;
                    const confirmed = window.confirm(
                        "Восстановить VPN Cascade из выбранного архива? Текущая конфигурация будет сохранена для отката. На время восстановления возможен кратковременный перерыв VPN."
                    );
                    if (!confirmed) return;
                    restoreButton.disabled = true;
                    restoreButton.textContent = "Восстановление выполняется...";
                    restoreButton.style.background = "linear-gradient(110deg,#064e3b,#065f46)";
                    restoreButton.style.borderColor = "#16a34a";
                    restoreButton.style.color = "#4ade80";
                    button.disabled = true;
                    notice.textContent = "Восстановление выполняется. Не закрывайте страницу...";
                    try {
                        const body = new FormData();
                        body.append("csrf_token", csrf);
                        body.append("upload_id", verifiedUploadId);
                        const restoreResponse = await fetch("/settings/backup/restore", {
                            method: "POST", body, credentials: "same-origin"
                        });
                        const restored = await restoreResponse.json();
                        if (!restoreResponse.ok || restored.status !== "SUCCESS") {
                            throw new Error(restored.message || "Восстановление завершилось ошибкой");
                        }
                        notice.textContent = restored.message || "Восстановление VPN Cascade успешно завершено.";
                        notice.style.color = "#4ade80";
                        verifiedUploadId = null;
                        restoreButton.remove();
                    } catch (error) {
                        notice.textContent = error.message;
                        notice.style.color = "#f87171";
                        restoreButton.disabled = false;
                        restoreButton.textContent = "Подтвердить восстановление";
                        restoreButton.style.background = "linear-gradient(110deg,#3b3217,#332b14)";
                        restoreButton.style.borderColor = "#eab308";
                        restoreButton.style.color = "#fde68a";
                    } finally {
                        button.disabled = false;
                    }
                });
                result.appendChild(restoreButton);
            }
        } catch (error) {
            result.replaceChildren();
            const message = document.createElement("p");
            message.style.color = "#f87171";
            message.textContent = error.message;
            result.appendChild(message);
        } finally {
            button.disabled = false;
        }
    });
})();
</script>


<script>
(function() {
    const field = document.getElementById("registry-cid");
    const button = document.getElementById("registry-cid-copy");
    const status = document.getElementById("registry-cid-copy-status");
    if (!field || !button || !status) return;

    button.addEventListener("click", async function() {
        const cid = field.value.trim();
        if (!cid) return;
        try {
            if (navigator.clipboard && window.isSecureContext) {
                await navigator.clipboard.writeText(cid);
            } else {
                field.focus();
                field.select();
                if (!document.execCommand("copy")) throw new Error("copy_failed");
                field.setSelectionRange(0, 0);
            }
            status.textContent = "CID скопирован";
            button.title = "Скопировано";
        } catch (error) {
            status.textContent = "Не удалось скопировать CID";
        }
    });
})();
</script>

<script src="/static/vpn-sidebar.js" defer></script>
</body>
</html>
""", s=s, csrf_token=CSRF_TOKEN, main_server_name=load_main_server_name(),
         registry_cid=load_registry_cid())



@app.get("/routing")
def routing_page():

    s = get_status()

    return render_template_string("""
<!DOCTYPE html>
<html lang="ru">
<head>
<link rel="icon" type="image/svg+xml" href="/static/vcm-logo.svg?v=2">
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="vpn-refresh" content="5">
<title>Маршрутизация — VCM</title>

<style>
* { box-sizing:border-box; }

body {
    margin:0;
    background:#0b1120;
    color:#e2e8f0;
    font:15px Arial,sans-serif;
}

.routing-main {
    min-width:0;
    width:100%;
    max-width:1600px;
    margin:0 auto;
    padding:30px 34px 55px;
}

.topline {
    display:flex;
    justify-content:space-between;
    align-items:center;
    gap:16px;
    flex-wrap:wrap;
}

h1 {
    font-size:32px;
    margin:0 0 8px;
}

.subtitle {
    color:#94a9c5;
    margin:0 0 30px;
    font-size:16px;
}

.updated {
    background:#1b293d;
    border:1px solid #40516a;
    border-radius:9px;
    padding:12px 18px;
    color:#cbd5e1;
}

.card {
    background:#141f32;
    border:1px solid #33465f;
    border-radius:14px;
    padding:26px;
    margin-bottom:24px;
}

.card h2 {
    font-size:21px;
    margin:0 0 22px;
}

.rotation-form { display:flex; align-items:center; flex-wrap:wrap; gap:18px; }
.rotation-toggle { display:flex; align-items:center; gap:10px; cursor:pointer; }
.rotation-toggle input { appearance:none; width:42px; height:24px; border:1px solid #40516a; border-radius:20px; background:#1b293d; cursor:pointer; position:relative; margin:0; }
.rotation-toggle input::before { content:""; position:absolute; width:16px; height:16px; border-radius:50%; background:#94a9c5; top:3px; left:3px; }
.rotation-toggle input:checked { background:#153b2a; border-color:#22c55e; }
.rotation-toggle input:checked::before { background:#4ade80; left:21px; }
.rotation-hours { display:flex; align-items:center; gap:10px; }
.rotation-hours input, .rotation-form button { background:#1b293d; border:1px solid #40516a; border-radius:9px; color:#e2e8f0; padding:10px 14px; font:inherit; }
.rotation-hours input { width:90px; color-scheme:dark; }
.rotation-form button { cursor:pointer; font-weight:bold; }
.rotation-form button:hover { border-color:#22c55e; color:#4ade80; }
.rotation-form :focus-visible { outline:2px solid #4ade80; outline-offset:3px; }
.rotation-status { display:flex; flex-wrap:wrap; gap:12px; }
.rotation-status p { flex:1 1 220px; margin:0; padding:12px 16px; background:#0b1120; border:1px solid #33465f; border-radius:9px; font-variant-numeric:tabular-nums; }

.vpn-mode-buttons {
    display:grid;
    grid-template-columns:repeat(3,minmax(0,1fr));
    gap:14px;
    margin-bottom:26px;
}

.vpn-mode-buttons button {
    background:#1b293d;
    border:1px solid #40516a;
    border-radius:10px;
    color:#cbd5e1;
    padding:18px 12px;
    cursor:pointer;
    font-size:17px;
    font-weight:bold;
}

.vpn-mode-buttons button small {
    display:block;
    font-size:13px;
    font-weight:normal;
    margin-top:7px;
    color:#94a9c5;
}

.vpn-mode-buttons button.selected {
    border:2px solid #22c55e;
    background:#153b2a;
    color:#4ade80;
}

.vpn-mode-buttons button:disabled {
    opacity:.4;
    cursor:not-allowed;
}

.routing-caption {
    color:#94a9c5;
    margin:20px 0 14px;
}

.vpn-sort-row {
    display:flex;
    align-items:center;
    gap:16px;
    width:100%;
    min-height:70px;
    padding:14px 18px;
    margin-bottom:10px;
    background:#1b293d;
    border:1px solid #33465f;
    border-radius:9px;
    color:#e2e8f0;
    text-align:left;
}

.vpn-auto-active {
    border:2px solid #22c55e;
    background:#183328;
}

.vpn-grip {
    border:0;
    background:transparent;
    color:#94a9c5;
    font-size:25px;
    cursor:grab;
    padding:4px;
}

.vpn-grip:disabled {
    cursor:not-allowed;
    opacity:.3;
}

.vpn-sort-number {
    font-size:17px;
    font-weight:bold;
    color:#94a9c5;
    min-width:22px;
}

.vpn-route-display {
    flex:1;
    min-width:0;
    font-size:16px;
    font-weight:bold;
    overflow-wrap:anywhere;
}

.vpn-auto-details {
    display:flex;
    align-items:center;
    gap:18px;
    flex-wrap:wrap;
}

.vpn-auto-ip { color:#94a9c5; }

.vpn-sort-status {
    font-size:13px;
    font-weight:bold;
}

.vpn-sort-status.green { color:#4ade80; }
.vpn-sort-status.degraded { color:#fbbf24; }
.vpn-sort-status.red { color:#f87171; }
.vpn-sort-status.unknown { color:#94a3b8; }

.vpn-sort-row.dragging { opacity:.4; }
.vpn-sort-row.drop-before { border-top:3px solid #22c55e; }
.vpn-sort-row.drop-after { border-bottom:3px solid #22c55e; }

.vpn-route-choice {
    cursor:pointer;
    font:inherit;
}

.vpn-route-choice:hover {
    border-color:#64748b;
}

.vpn-route-choice[aria-pressed="true"] {
    border:2px solid #22c55e;
}

.vpn-off-message {
    padding:24px;
    background:#44242c;
    border:1px solid #f87171;
    border-radius:9px;
}

.vpn-off-message strong,
.vpn-off-message small {
    display:block;
}

.vpn-off-message small {
    color:#fca5a5;
    margin-top:9px;
}

.muted {
    color:#94a9c5;
    line-height:1.6;
}

.red { color:#f87171; }

@media(max-width:850px) {
    .routing-main { padding:24px 18px; }
}

@media(max-width:650px) {
    .vpn-mode-buttons { grid-template-columns:1fr; }
    .vpn-auto-details { gap:8px; }
}
</style>

<link rel="stylesheet" href="/static/vpn-sidebar.css">
</head>

<body>
<div class="vpn-shell">

{% include "sidebar.html" %}

<main class="routing-main">

<div class="topline">
<h1>Маршрутизация</h1>


</div>

<p class="subtitle">
Управление режимом подключения и приоритетами VPN-серверов
</p>

{% set rotation = s.get('rotation', {}) %}
<section class="card rotation-card">
<h2>Смена каскада по времени</h2>
<form class="rotation-form" method="post" action="{{ url_for('save_rotation_settings') }}">
<input type="hidden" name="csrf_token" value="{{ csrf_token }}">
<label class="rotation-toggle"><input type="checkbox" name="enabled" value="1" {{ 'checked' if rotation.get('enabled') else '' }}> Включить</label>
<label class="rotation-hours">Интервал (часы) <input type="number" name="hours" min="1" max="168" step="1" required value="{{ rotation.get('hours', 2) }}"></label>
<button type="submit">Сохранить</button>
</form>
<p class="muted">Работает только в AUTO. Failover и Kill Switch остаются активными.</p>
<div class="rotation-status"><p id="rotation-countdown" class="muted">Следующая смена: —</p>
<p id="rotation-next" class="muted">Следующий приоритет: —</p></div>
<script>
(() => {
    let snapshot = {{ s|tojson }};
    function render() {
        const r = snapshot.rotation || {};
        const active = !snapshot.stale && snapshot.mode === "AUTO" && r.enabled && r.next_at && !r.error;
        const seconds = Math.max(0, Math.ceil((r.next_at || 0) - Date.now()/1000));
        document.getElementById("rotation-countdown").textContent = "Следующая смена: " + (active ? [Math.floor(seconds/3600), Math.floor(seconds/60)%60, seconds%60].map(n => String(n).padStart(2,"0")).join(":") : "—");
        const next = active && r.order && r.order.length > 1 ? r.order[1] : null;
        document.getElementById("rotation-next").textContent = "Следующий приоритет: " + (next ? ((snapshot.servers || {})[next]?.label || next) : "—");
    }
    render();
    setInterval(render, 1000);
    setInterval(async () => {
        try {
            const response = await fetch("/api/status", {cache:"no-store"});
            if (!response.ok) throw Error();
            snapshot = await response.json();
        } catch (_) { snapshot.stale = true; }
        render();
    }, 5000);
})();
</script>
</section>

<div class="card">
<h2>Режим маршрутизации</h2>

<form method="post" action="/control"
class="controls" id="vpn-routing-order">

<input type="hidden" name="csrf_token" value="{{ csrf_token }}">

<div class="vpn-mode-buttons">
{% for mode, description in [
    ('AUTO', 'Автоматическое переключение'),
    ('MANUAL', 'Выбор сервера вручную'),
    ('OFF', 'Отключение VPN-маршрута')
] %}
<button type="submit" name="choice" value="{{ mode }}"
class="vpn-mode-{{ mode|lower }} {{ 'selected' if s.mode == mode and not s.stale else '' }}"
aria-pressed="{{ 'true' if s.mode == mode and not s.stale else 'false' }}"
{{ 'disabled' if s.stale or s.get('routing_error') else '' }}>
{{ mode }}
<small>{{ description }}</small>
</button>
{% endfor %}
</div>

{% if s.mode == 'AUTO' %}

<div class="muted routing-caption">
Приоритет автоматического переключения
</div>

<div id="vpn-sort-list">

{% for name, server in s.servers.items()|sort(attribute='1.priority') %}
{% if server.auto %}

<div class="vpn-sort-row {{ 'vpn-auto-active' if s.active_server == name and not s.stale and not s.routing_error else '' }}"
data-server="{{ name }}">

<button type="button" class="vpn-grip"
draggable="{{ 'false' if s.stale or s.routing_error else 'true' }}"
title="Перетащить сервер"
aria-label="Изменить приоритет"
{{ 'disabled' if s.stale or s.routing_error else '' }}>
⠿
</button>

<span class="vpn-sort-number">{{ server.priority }}</span>

<div class="vpn-route-display">
{{ server.label or name }}
</div>

<div class="vpn-auto-details">
<span class="vpn-auto-ip" data-private-ip="{{ server.expected_ip }}">{{ server.expected_ip }}</span>
<span class="vpn-sort-status {{ 'unknown' if s.stale else ('green' if server.status == 'ONLINE' else ('red' if server.status == 'OFFLINE' else ('degraded' if server.status == 'DEGRADED' else 'unknown'))) }}">
● {{ 'UNKNOWN' if s.stale else server.status }}
</span>
</div>
</div>

{% endif %}
{% endfor %}

</div>

{% if s.servers.values()|selectattr('auto')|list %}
<div class="muted routing-caption">
Перетащите сервер за шесть точек для изменения приоритета.
</div>
{% else %}
<p class="muted">Нет серверов, участвующих в AUTO.</p>
{% endif %}

{% elif s.mode == 'MANUAL' %}

<div class="muted routing-caption">
Выберите выходной сервер
</div>

{% for name, server in s.servers.items()|sort(attribute='1.priority') %}
<button type="submit" name="choice" value="{{ name }}"
class="vpn-sort-row vpn-manual-row vpn-route-choice {{ 'vpn-auto-active' if s.active_server == name and not s.stale and not s.routing_error else '' }}"
aria-pressed="{{ 'true' if s.requested_server == name and not s.stale else 'false' }}"
{{ 'disabled' if s.stale or s.get('routing_error') else '' }}>

<span class="vpn-route-display">{{ server.label or name }}</span>

<span class="vpn-auto-details">
<span class="vpn-auto-ip" data-private-ip="{{ server.expected_ip }}">{{ server.expected_ip }}</span>
<span class="vpn-sort-status {{ 'unknown' if s.stale else ('green' if server.status == 'ONLINE' else ('red' if server.status == 'OFFLINE' else ('degraded' if server.status == 'DEGRADED' else 'unknown'))) }}">
● {{ 'UNKNOWN' if s.stale else server.status }}
</span>
</span>
</button>
{% else %}
<p class="muted">Нет выходных серверов.</p>
{% endfor %}

{% elif s.mode == 'OFF' %}

<div class="vpn-off-message">
<strong>Маршрутизация отключена</strong>
<small>VPN-трафик заблокирован. Мониторинг серверов продолжается.</small>
</div>

{% endif %}

</form>

<p class="muted">
Выбранный режим: {{ s.mode or 'UNKNOWN' }}
{{ s.servers.get(s.requested_server, {}).get('label', s.requested_server) or '' }}
</p>

{% if s.control_error %}
<p class="red">{{ s.control_error }}</p>
{% endif %}

<p class="muted">
Изменения применяются при следующей проверке Failover.
При недоступности выбранного маршрута действует Kill Switch.
</p>

</div>

<p class="muted">
Состояние данных:
{{ 'Не подтверждено' if s.stale else ('Ошибка маршрутизации' if s.get('routing_error') else 'Актуально') }}
</p>

</main>
</div>

<script src="/static/vpn-sidebar.js" defer></script>
<script>
(function(){
    const key = "vcm-ip-hidden";
    let hidden = false;
    try { hidden = localStorage.getItem(key) === "1"; } catch(e) {}
    function render(){
        document.querySelectorAll("[data-private-ip]").forEach(el => {
            const value = hidden ? "xxx.xxx.xxx.xxx" : el.dataset.privateIp;
            if (el.textContent !== value) el.textContent = value;
        });
        document.querySelectorAll(".privacy-toggle").forEach(btn => {
            btn.setAttribute("aria-pressed", String(hidden));
            btn.querySelector("span").textContent = hidden ? "Показать IP" : "Скрыть IP";
            btn.querySelector(".privacy-slash").style.display = hidden ? "" : "none";
        });
    }
    window.toggleIpPrivacy = function(){
        hidden = !hidden;
        try { localStorage.setItem(key, hidden ? "1" : "0"); } catch(e) {}
        render();
    };
    window.updatePrivateIp = function(el,value){
        el.dataset.privateIp = value;
        el.textContent = hidden ? "xxx.xxx.xxx.xxx" : value;
    };
    render();
    window.renderIpPrivacy = render;
    window.addEventListener("storage", function(e){
        if(e.key === key){ hidden = e.newValue === "1"; render(); }
    });
})();
</script></body>
</html>
""", s=s, csrf_token=CSRF_TOKEN)


@app.get("/api/status")
def api_status():
    return jsonify(get_status())

from history_view import history_page, history_export

app.add_url_rule(
    "/history",
    endpoint="history",
    view_func=history_page
)


app.add_url_rule(
    "/history/export",
    endpoint="history_export",
    view_func=history_export
)




MAIN_SERVER_FILE = Path("/var/lib/vpn-panel/main-server.json")


def get_main_server_ip():
    """Resolve this panel host public IPv4; never reuse an exit-server IP."""
    endpoints = ("https://api.ipify.org", "https://ifconfig.me/ip")
    for endpoint in endpoints:
        try:
            request_obj = urllib.request.Request(
                endpoint,
                headers={"User-Agent": "VPN-Cascade-Manager/1.3.4"}
            )
            with urllib.request.urlopen(request_obj, timeout=3) as response:
                value = response.read(64).decode("ascii").strip()
            address = ipaddress.ip_address(value)
            if isinstance(address, ipaddress.IPv4Address) and address.is_global:
                return str(address)
        except (OSError, ValueError, UnicodeError):
            continue
    return "Не определён"


def get_main_server_hostname():
    hostname = socket.gethostname().strip()
    return hostname.upper() if hostname else "MAIN-SERVER"


def load_main_server_name():

    try:
        data = json.loads(
            MAIN_SERVER_FILE.read_text(encoding="utf-8")
        )

        name = data.get("name", "")

        if (
            isinstance(name, str)
            and 1 <= len(name) <= 40
            and name.isprintable()
        ):
            # Migrate the historical hard-coded default on hosts other than ADM07.
            if name == "ADM07" and get_main_server_hostname() != "ADM07":
                return get_main_server_hostname()
            return name

    except (OSError, ValueError, TypeError):
        pass

    return get_main_server_hostname()


@app.get("/servers")
def servers_page():

    return render_template_string("""
<!DOCTYPE html>
<html lang="ru">
<head>
<link rel="icon" type="image/svg+xml" href="/static/vcm-logo.svg?v=2">
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">

<title>Серверы — VCM</title>

<style>
* {
    box-sizing:border-box;
}

body {
    margin:0;
    background:#0b1120;
    color:#e2e8f0;
    font:15px Arial,sans-serif;
}

.servers-main {
    min-width:0;
    width:100%;
    max-width:1750px;
    margin:0 auto;
    padding:30px 34px 55px;
}

.topline {
    display:flex;
    justify-content:space-between;
    align-items:center;
    gap:16px;
    flex-wrap:wrap;
}

.page-title {
    font-size:32px;
    margin:0 0 8px;
}

.sub {
    color:#94a9c5;
    margin:0 0 30px;
    font-size:16px;
}

.updated {
    background:#1b293d;
    border:1px solid #40516a;
    border-radius:9px;
    padding:12px 18px;
    color:#cbd5e1;
}

.updated span {
    margin-right:8px;
    font-size:19px;
}

.main-server-card {
    display:grid;
    grid-template-columns:1.15fr 1fr;
    align-items:center;
    gap:30px;
    padding:28px 32px;
    background:#141f32;
    border:1px solid #33465f;
    border-radius:14px;
    margin-bottom:30px;
}

.main-server-info {
    display:flex;
    align-items:center;
    gap:28px;
    min-width:0;
}

.server-icon {
    width:68px;
    height:68px;
    flex-shrink:0;
    color:#cbd5e1;
}

.main-server-caption {
    color:#cbd5e1;
    margin-bottom:12px;
}

.main-server-name-line {
    display:flex;
    align-items:center;
    gap:14px;
    flex-wrap:wrap;
}

.main-server-name {
    font-size:36px;
    font-weight:bold;
    color:#22e77a;
    overflow-wrap:anywhere;
}

.main-name-editor {
    position:relative;
}

.main-name-editor summary {
    list-style:none;
    cursor:pointer;
    width:46px;
    height:46px;
    display:grid;
    place-items:center;
    border:1px solid #71839b;
    border-radius:9px;
    font-size:24px;
}

.main-name-editor summary::-webkit-details-marker {
    display:none;
}

.main-name-form {
    position:absolute;
    top:55px;
    left:0;
    z-index:20;
    width:280px;
    padding:15px;
    background:#202d42;
    border:1px solid #40516a;
    border-radius:10px;
    box-shadow:0 12px 30px #0008;
}

.main-name-form input {
    width:100%;
    padding:11px;
    margin-bottom:10px;
    background:#0b1120;
    color:white;
    border:1px solid #40516a;
    border-radius:7px;
    font-size:15px;
}

.main-name-form button {
    width:100%;
    padding:10px;
    background:#166534;
    color:white;
    border:1px solid #22c55e;
    border-radius:7px;
    font-weight:bold;
    cursor:pointer;
}

.main-server-ip {
    border-left:1px solid #40516a;
    padding:5px 0 5px 42px;
}

.main-server-ip span {
    display:block;
    color:#cbd5e1;
    font-size:17px;
    margin-bottom:13px;
}

.main-server-ip strong {
    font-size:29px;
    font-variant-numeric:tabular-nums;
}

.section-head {
    display:flex;
    justify-content:space-between;
    align-items:center;
    gap:15px;
    margin:28px 0 22px;
}

.section-head h2 {
    font-size:26px;
    margin:0;
}

.add-link {
    display:inline-flex;
    align-items:center;
    gap:10px;
    background:#075b31;
    border:1px solid #16a34a;
    color:white;
    padding:13px 20px;
    border-radius:9px;
    text-decoration:none;
    font-weight:bold;
}

.add-link:hover {
    background:#08743c;
}

.server-list {
    display:flex;
    flex-direction:column;
    gap:20px;
}

.server-row {
    display:grid;
    grid-template-columns:
        minmax(210px,1fr)
        minmax(220px,1fr)
        minmax(270px,1.15fr)
        52px;
    align-items:center;
    gap:22px;
    min-height:152px;
    padding:20px 24px;
    background:#141f32;
    border:1px solid #33465f;
    border-radius:14px;
    transition:border-color .2s,background .2s;
}

.server-row.server-active {
    border:2px solid #00d66b;
    background:linear-gradient(
        110deg,
        rgba(0,214,107,.075),
        #141f32 65%
    );
}

.server-identity {
    min-width:0;
}

.server-rankline {
    display:flex;
    align-items:center;
    gap:10px;
    margin-bottom:12px;
}

.rank-badge {
    border:1px solid #a8b7cb;
    border-radius:8px;
    padding:5px 12px;
    font-weight:bold;
}

.server-active .rank-badge {
    border-color:#00d66b;
}

.active-label {
    color:#22e77a;
    font-weight:bold;
}

.server-identity h2 {
    font-size:23px;
    margin:0 0 14px;
    overflow-wrap:anywhere;
}

.server-status {
    display:flex;
    align-items:center;
    gap:9px;
    font-size:18px;
    font-weight:bold;
}

.status-dot {
    width:12px;
    height:12px;
    border-radius:50%;
    background:#64748b;
    flex-shrink:0;
}

.status-dot.online {
    background:#22e77a;
    box-shadow:0 0 9px #22e77a66;
}

.status-dot.degraded {
    background:#fbbf24;
}

.status-dot.offline {
    background:#f87171;
}

.status-dot.unknown {
    background:#94a3b8;
}

.server-status.online {
    color:#22e77a;
}

.server-status.degraded {
    color:#fbbf24;
}

.server-status.offline {
    color:#f87171;
}

.server-status.unknown {
    color:#94a3b8;
}

.server-column {
    display:flex;
    flex-direction:column;
    gap:16px;
    border-left:1px solid #33465f;
    padding-left:26px;
    min-width:0;
}

.metric {
    display:grid;
    grid-template-columns:minmax(0,1fr) auto;
    align-items:center;
    gap:12px;
    min-width:0;
}

.metric span {
    color:#cbd5e1;
    overflow-wrap:anywhere;
}

.metric strong {
    font-size:16px;
    text-align:left;
    overflow-wrap:anywhere;
    font-variant-numeric:tabular-nums;
}

.auto-form {
    margin:0;
}

.auto-switch {
    position:relative;
    display:block;
    width:56px;
    height:29px;
    padding:0;
    border:0;
    border-radius:20px;
    background:#475569;
    cursor:pointer;
}

.auto-switch::after {
    content:"";
    position:absolute;
    width:21px;
    height:21px;
    left:4px;
    top:4px;
    border-radius:50%;
    background:white;
    transition:transform .2s;
}

.auto-switch[aria-checked="true"] {
    background:#16a34a;
}

.auto-switch[aria-checked="true"]::after {
    transform:translateX(27px);
}

.auto-switch:disabled {
    opacity:.45;
    cursor:not-allowed;
}

.server-actions {
    position:relative;
    justify-self:end;
}

.server-actions.direct-edit {
    display:grid;
    place-items:center;
    width:52px;
    height:48px;
    border:1px solid #8192a9;
    border-radius:9px;
    color:#e2e8f0;
    text-decoration:none;
    font-size:23px;
    font-weight:bold;
    letter-spacing:2px;
    transition:background .2s,border-color .2s;
}

.server-actions.direct-edit:hover {
    background:#263449;
    border-color:#22c55e;
}

.server-actions summary {
    display:grid;
    place-items:center;
    list-style:none;
    width:52px;
    height:48px;
    border:1px solid #8192a9;
    border-radius:9px;
    cursor:pointer;
    font-size:23px;
    letter-spacing:2px;
}

.server-actions summary::-webkit-details-marker {
    display:none;
}

.server-actions-menu {
    position:absolute;
    right:0;
    top:54px;
    z-index:15;
    width:210px;
    padding:7px;
    background:#202d42;
    border:1px solid #40516a;
    border-radius:9px;
    box-shadow:0 12px 30px #0008;
}

.server-actions-menu a {
    display:block;
    padding:12px;
    color:#e2e8f0;
    text-decoration:none;
    border-radius:6px;
}

.server-actions-menu a:hover {
    background:#334155;
}

.empty-servers {
    color:#94a3b8;
    padding:25px;
    border:1px dashed #40516a;
    border-radius:10px;
}

@media(max-width:1150px) {
    .server-row {
        grid-template-columns:
            minmax(180px,1fr)
            minmax(180px,1fr)
            52px;
    }

    .server-row .server-column:nth-of-type(2) {
        grid-column:2;
    }

    .server-actions {
        grid-column:3;
        grid-row:1;
    }
}

@media(max-width:850px) {

    .servers-main {
        padding:20px 16px 40px;
    }

    .main-server-card {
        grid-template-columns:1fr;
    }

    .main-server-ip {
        border-left:0;
        border-top:1px solid #40516a;
        padding:20px 0 0;
    }
}

@media(max-width:600px) {
    .server-row {
        grid-template-columns:1fr 44px;
        gap:18px;
        padding:18px;
    }

    .server-identity {
        grid-column:1;
    }

    .server-row .server-column {
        grid-column:1 / -1;
        border-left:0;
        border-top:1px solid #33465f;
        padding:15px 0 0;
    }

    .server-actions {
        grid-column:2;
        grid-row:1;
    }

    .server-actions summary {
        width:42px;
        height:42px;
    }

    .page-title {
        font-size:27px;
    }

    .main-server-name {
        font-size:28px;
    }

    .main-server-info {
        gap:15px;
    }

    .section-head h2 {
        font-size:21px;
    }

    .add-link {
        padding:11px;
        font-size:13px;
    }
}
</style>

<link rel="stylesheet" href="/static/vpn-sidebar.css">
</head>

<body>
<div class="vpn-shell">

{% include "sidebar.html" %}

<main class="servers-main">

<div class="topline">
<h1 class="page-title">Серверы</h1>



</div>

<p class="sub">
Управление основным и выходными серверами
</p>

<section class="main-server-card">

<div class="main-server-info">

<svg class="server-icon" viewBox="0 0 64 64"
fill="none" stroke="currentColor" stroke-width="3">
<rect x="8" y="8" width="48" height="19" rx="5"/>
<rect x="8" y="37" width="48" height="19" rx="5"/>
<circle cx="17" cy="17" r="2"/>
<circle cx="17" cy="46" r="2"/>
<path d="M28 17h18M28 46h18"/>
</svg>

<div>
<div class="main-server-caption">
Основной сервер (управление панелью)
</div>

<div class="main-server-name-line">

<strong class="main-server-name">
{{ main_server_name }}
</strong>

<details class="main-name-editor">

<summary title="Изменить название"
aria-label="Изменить название">✎</summary>

<form class="main-name-form"
method="post"
action="/servers/main-name">

<input type="hidden" name="csrf_token"
value="{{ csrf_token }}">

<input type="text" name="name"
value="{{ main_server_name }}"
maxlength="40" required
placeholder="Название сервера">

<button type="submit">Сохранить название</button>

</form>
</details>

</div>
</div>
</div>

<div class="main-server-ip">
<span>IP-адрес</span>
<strong data-private-ip="{{ main_server_ip }}">{{ main_server_ip }}</strong>
</div>

</section>

<div class="section-head">
<h2>Выходные серверы</h2>

<a href="/add" class="add-link">
<span style="font-size:23px">+</span>
Добавить сервер
</a>
</div>

<div class="server-list" id="server-list">

{% for name, server in s.servers.items()|sort(attribute='1.priority') %}

{% set is_active = (
    name == s.active_server
    and not s.stale
    and not s.routing_error
) %}

{% set server_status = 'UNKNOWN' if s.stale else server.status %}

<article
class="server-row {{ 'server-active' if is_active else '' }}"
data-server="{{ name }}">

<div class="server-identity">

<div class="server-rankline">

<span class="rank-badge" data-field="rank">
#{{ server.priority }}
</span>

<span class="active-label"
data-field="active"
{% if not is_active %}hidden{% endif %}>
(активный)
</span>

</div>

<h2>{{ server.label or name }}</h2>

<div class="server-status
{{ 'online' if server_status == 'ONLINE' else
   ('degraded' if server_status == 'DEGRADED' else
   ('offline' if server_status == 'OFFLINE' else 'unknown')) }}">

<span class="status-dot
{{ 'online' if server_status == 'ONLINE' else
   ('degraded' if server_status == 'DEGRADED' else
   ('offline' if server_status == 'OFFLINE' else 'unknown')) }}"
data-field="dot"></span>

<span data-field="status">{{ server_status }}</span>
</div>

</div>

<div class="server-column">

<div class="metric">
<span>IP-адрес</span>
<strong data-field="ip" data-private-ip="{{ server.expected_ip }}">{{ server.expected_ip }}</strong>
</div>

<div class="metric">
<span>Приоритет</span>
<strong data-field="priority">{{ server.priority }}</strong>
</div>

<div class="metric">
<span>Ошибки</span>
<strong data-field="failures">{{ server.failures }}</strong>
</div>

</div>

<div class="server-column">

<div class="metric">
<span>Стабильная работа</span>
<strong data-field="stable">
{{ server.stable_seconds|stable_duration }}
</strong>
</div>

<div class="metric">
<span>Маршрут</span>
<strong data-field="route">
{{ 'Не подтверждён' if s.stale or s.routing_error
   else ('Активный' if is_active else 'Резервный') }}
</strong>
</div>

<div class="metric">
<span>Участие в AUTO</span>

<form class="auto-form" method="post"
action="{{ url_for('toggle_auto', name=name) }}">

<input type="hidden" name="csrf_token"
value="{{ csrf_token }}">

<button type="submit"
class="auto-switch"
data-field="auto"
data-locked="{{ '1' if job.status in ('RUNNING','UNAVAILABLE') else '0' }}"
role="switch"
aria-label="Участие в AUTO"
aria-checked="{{ 'true' if server.auto else 'false' }}"
name="auto"
value="{{ '0' if server.auto else '1' }}"
title="{{ 'Исключить из AUTO' if server.auto else 'Включить в AUTO' }}"
{{ 'disabled' if s.stale or s.routing_error or job.status in ('RUNNING','UNAVAILABLE') else '' }}>
</button>

</form>
</div>

</div>

<a class="server-actions direct-edit"
href="{{ url_for('edit_config', name=name) }}"
title="Редактировать конфигурацию"
aria-label="Редактировать {{ server.label or name }}">
•••
</a>

</article>

{% else %}

<div class="empty-servers">
Выходные серверы пока не добавлены.
</div>

{% endfor %}

</div>



</main>
</div>

<script>
(function () {

    function formatStableDuration(value) {
        if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
        let seconds = Math.max(0, Math.trunc(Number(value)));
        const days = Math.floor(seconds / 86400);
        seconds %= 86400;
        const hours = Math.floor(seconds / 3600);
        seconds %= 3600;
        const minutes = Math.floor(seconds / 60);
        seconds %= 60;
        const parts = [];
        if (days) parts.push(days + " д.");
        if (days || hours) parts.push(hours + " ч.");
        if (days || hours || minutes) parts.push(minutes + " мин.");
        parts.push(seconds + " сек.");
        return parts.join(" ");
    }

    async function refreshServerCards() {

        if (document.querySelector(
            '#vpn-loader:not([hidden])'
        )) return;

        try {

            const response = await fetch(
                "/api/status",
                {cache: "no-store"}
            );

            if (!response.ok) return;

            const s = await response.json();

            if (!s || !s.servers) return;

            const unknown = Boolean(
                s.stale || s.routing_error
            );



            document.querySelectorAll(
                ".server-row[data-server]"
            ).forEach(row => {

                const id = row.dataset.server;
                const server = s.servers[id];

                if (!server) return;

                const active = (
                    s.active_server === id && !unknown
                );

                row.classList.toggle(
                    "server-active", active
                );

                const activeLabel = row.querySelector(
                    '[data-field="active"]'
                );

                if (activeLabel) {
                    activeLabel.hidden = !active;
                }

                const status = unknown
                    ? "UNKNOWN"
                    : (server.status || "UNKNOWN");

                const statusClass = (
                    status === "ONLINE" ? "online" :
                    status === "DEGRADED" ? "degraded" :
                    status === "OFFLINE" ? "offline" :
                    "unknown"
                );

                const statusText = row.querySelector(
                    '[data-field="status"]'
                );

                const dot = row.querySelector(
                    '[data-field="dot"]'
                );

                const statusBox = row.querySelector(
                    ".server-status"
                );

                if (statusText) statusText.textContent = status;

                if (dot) {
                    dot.className = "status-dot " + statusClass;
                }

                if (statusBox) {
                    statusBox.className =
                        "server-status " + statusClass;
                }

                const values = {
                    rank: "#" + server.priority,
                    priority: server.priority,
                    ip: server.expected_ip || "—",
                    failures: server.failures ?? "—",
                    stable: formatStableDuration(server.stable_seconds),
                    route: unknown
                        ? "Не подтверждён"
                        : active ? "Активный" : "Резервный"
                };

                Object.entries(values).forEach(([key, value]) => {
                    const el = row.querySelector(
                        '[data-field="' + key + '"]'
                    );

                    if (el) { if (key === "ip" && window.updatePrivateIp) window.updatePrivateIp(el, value); else el.textContent = value; }
                });

                const auto = row.querySelector(
                    '[data-field="auto"]'
                );

                if (auto) {

                    auto.value = server.auto ? "0" : "1";

                    auto.setAttribute(
                        "aria-checked",
                        server.auto ? "true" : "false"
                    );

                    auto.title = server.auto
                        ? "Исключить из AUTO"
                        : "Включить в AUTO";

                    auto.disabled = (
                        unknown ||
                        auto.dataset.locked === "1"
                    );
                }

            });

            const health = document.getElementById(
                "servers-health"
            );

            if (health) {

                health.classList.toggle(
                    "warning",
                    unknown || Boolean(s.error)
                );

                health.textContent = (
                    unknown || s.error
                        ? "● Failover: нет подтверждения"
                        : "● Failover активен"
                );
            }

            if (!s.stale) window.vcmMarkRefresh?.();
        } catch (error) {
            // Ошибка обновления не блокирует работу страницы.
        }
    }

    refreshServerCards();

    setInterval(refreshServerCards, 5000);

})();
</script>


<script src="/static/vpn-sidebar.js" defer></script>
<script>
(function(){
    const key = "vcm-ip-hidden";
    let hidden = false;
    try { hidden = localStorage.getItem(key) === "1"; } catch(e) {}
    function render(){
        document.querySelectorAll("[data-private-ip]").forEach(el => {
            const value = hidden ? "xxx.xxx.xxx.xxx" : el.dataset.privateIp;
            if (el.textContent !== value) el.textContent = value;
        });
        document.querySelectorAll(".privacy-toggle").forEach(btn => {
            btn.setAttribute("aria-pressed", String(hidden));
            btn.querySelector("span").textContent = hidden ? "Показать IP" : "Скрыть IP";
            btn.querySelector(".privacy-slash").style.display = hidden ? "" : "none";
        });
    }
    window.toggleIpPrivacy = function(){
        hidden = !hidden;
        try { localStorage.setItem(key, hidden ? "1" : "0"); } catch(e) {}
        render();
    };
    window.updatePrivateIp = function(el,value){
        el.dataset.privateIp = value;
        el.textContent = hidden ? "xxx.xxx.xxx.xxx" : value;
    };
    render();
    window.renderIpPrivacy = render;
    window.addEventListener("storage", function(e){
        if(e.key === key){ hidden = e.newValue === "1"; render(); }
    });
})();
</script></body>
</html>
""",
        s=get_status(),
        csrf_token=CSRF_TOKEN,
        job=import_status(),
        main_server_name=load_main_server_name(),
        main_server_ip=get_main_server_ip()
    )


@app.post("/servers/main-name")
def save_main_server_name():

    token = request.form.get("csrf_token", "")

    if not secrets.compare_digest(
        token.encode(), CSRF_TOKEN.encode()
    ):
        abort(403)

    name = request.form.get("name", "").strip()

    if (
        not 1 <= len(name) <= 40
        or not name.isprintable()
    ):
        abort(400)

    MAIN_SERVER_FILE.parent.mkdir(
        mode=0o700,
        parents=True,
        exist_ok=True
    )

    fd, filename = tempfile.mkstemp(
        prefix=".main-server-",
        dir=str(MAIN_SERVER_FILE.parent)
    )

    try:

        with os.fdopen(fd, "w", encoding="utf-8") as f:

            json.dump(
                {"name": name},
                f,
                ensure_ascii=False
            )

            f.flush()
            os.fsync(f.fileno())

        os.replace(filename, MAIN_SERVER_FILE)

    finally:

        if os.path.exists(filename):
            os.unlink(filename)

    return redirect(url_for("servers_page"), code=303)




@app.get("/")
def index():
    return render_template_string("""
<!DOCTYPE html>
<html lang="ru">
<head>
<link rel="icon" type="image/svg+xml" href="/static/vcm-logo.svg?v=2">
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="vpn-refresh" content="5">
<title>VCM</title>
<style>
*{box-sizing:border-box}
body{background:#0b1120;color:#e2e8f0;font:15px Arial,sans-serif;margin:0;padding:30px}
main{max-width:1100px;margin:auto}
h1{font-size:28px;margin-bottom:8px}
h2{font-size:20px}
.muted{color:#94a3b8}
.green{color:#4ade80}
.red{color:#f87171}
.yellow{color:#fbbf24}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:16px;margin:20px 0}

/* Dashboard */

.dashboard-grid {
    grid-template-columns:repeat(4,minmax(0,1fr));
    gap:14px;
}

.dashboard-grid .card {
    min-width:0;
    padding:20px;
}

.dashboard-grid .value {
    font-size:20px;
    overflow-wrap:anywhere;
    margin:12px 0 8px;
}
.dashboard-note {
    font-size:13px;
    color:#94a3b8;
    min-height:18px;
}
.dashboard-grid .muted {
    font-size:14px;
}
.dashboard-summary {
    padding:20px;
}

.dashboard-summary {
    margin-bottom:20px;
}

.dashboard-summary h2 {
    margin:0 0 24px;
}

.dashboard-stats {
    display:grid;
    grid-template-columns:repeat(5,minmax(0,1fr));
    align-items:center;
}

.dashboard-stat {
    display:flex;
    flex-direction:column;
    align-items:center;
    text-align:center;
    gap:9px;
    padding:6px 10px;
}

.dashboard-stat + .dashboard-stat {
    border-left:1px solid #344258;
}

.dashboard-stat strong {
    font-size:32px;
    font-weight:700;
    font-variant-numeric:tabular-nums;
}

.dashboard-stat span {
    font-size:13px;
    color:#94a3b8;
}

@media(max-width:850px) {
    .dashboard-grid {
        grid-template-columns:repeat(2,minmax(0,1fr));
    }
}

@media(max-width:600px) {
    .dashboard-stats {
        grid-template-columns:repeat(2,minmax(0,1fr));
        gap:18px;
    }

    .dashboard-stat + .dashboard-stat {
        border-left:0;
    }

    .dashboard-grid .value {
        font-size:19px;
    }
}


.card{background:#172033;border:1px solid #334155;border-radius:12px;padding:22px}
.active{border-color:#22c55e}
.value{font-size:26px;font-weight:bold;margin:12px 0}
table{width:100%;border-collapse:collapse}
td{padding:10px 0;border-bottom:1px solid #334155}
td:last-child{text-align:right}

.controls{display:flex;gap:12px;flex-wrap:wrap}
.controls button{
    flex:1;min-width:140px;padding:18px;
    background:#0b1120;color:#e2e8f0;
    border:1px solid #334155;border-radius:8px;
    font-size:17px;font-weight:bold;cursor:pointer
}
.controls button:hover{border-color:#94a3b8}
.controls button.selected{
    border-color:#22c55e;color:#4ade80
}
.controls small{
    display:block;font-size:12px;
    font-weight:normal;margin-top:8px
}

.add-link{
    display:inline-block;padding:11px 18px;
    background:#166534;color:#fff;
    border:1px solid #22c55e;border-radius:8px;
    text-decoration:none;font-weight:bold
}
.add-link:hover{background:#15803d}
.section-head{
    display:flex;align-items:center;
    justify-content:space-between;gap:12px;
    flex-wrap:wrap
}

.server-card{
    display:block;
    position:relative;
    color:inherit;
    text-decoration:none;
    cursor:pointer;
    min-width:0;
    overflow-wrap:anywhere;
}
.server-card:hover{
    border-color:#94a3b8;
    background:#1e293b;
}

.server-edit-link {
    color: #94a3b8;
    text-decoration: none;
}

.server-edit-link::after {
    content: "";
    position: absolute;
    inset: 0;
    border-radius: 12px;
    z-index: 1;
}

.auto-form {
    position: relative;
    z-index: 2;
    display: inline-flex;
    margin: 0;
}

.auto-switch {
    position: relative;
    display: inline-block;
    width: 44px;
    height: 24px;
    padding: 0;
    border: 0;
    border-radius: 20px;
    background: #475569;
    cursor: pointer;
    vertical-align: middle;
    transition: background .2s;
}

.auto-switch::after {
    content: "";
    position: absolute;
    top: 3px;
    left: 3px;
    width: 18px;
    height: 18px;
    background: #fff;
    border-radius: 50%;
    transition: transform .2s;
}

.auto-switch[aria-checked="true"] {
    background: #16a34a;
}

.auto-switch[aria-checked="true"]::after {
    transform: translateX(20px);
}

.auto-switch:disabled {
    opacity: .4;
    cursor: not-allowed;
}

.auto-switch:focus-visible {
    outline: 2px solid #94a3b8;
    outline-offset: 4px;
}

</style>



<style>
body.vpn-sidebar-page {
    margin:0;
    padding:0;
}

.vpn-shell > main {
    width:100%;
    min-width:0;
    box-sizing:border-box;
    margin:0 auto;
    padding:24px;
}

@media(max-width:850px) {

    .vpn-shell > main {
        padding:16px;
    }
}
</style>


<link rel="stylesheet" href="/static/vpn-sidebar.css">
</head>
<body class="vpn-sidebar-page">
<div class="vpn-shell">

{% include "sidebar.html" %}

<main>
<div style="display:flex;align-items:center;
justify-content:space-between;gap:16px;flex-wrap:wrap">

<h1>VPN Cascade Manager</h1>



</div>
<div class="muted">{{ main_server_name }} · <span data-private-ip="{{ main_server_ip }}">{{ main_server_ip }}</span></div>

{% if s.stale or s.routing_error or s.error %}
<p class="red">Внимание: данные устарели или обнаружена ошибка.</p>
{% endif %}


<div class="grid dashboard-grid">

<div class="card">
<div class="muted">Режим работы</div>
<div class="value">{{ {'AUTO':'Автоматический','MANUAL':'Ручной','OFF':'Отключён'}.get(s.mode, 'Неизвестно') }}</div>
<div class="dashboard-note">{% if s.mode == 'AUTO' and s.get('rotation', {}).get('enabled') and not s.stale and not s.routing_error %}<span class="green">Ротация{% if s.rotation.get('hours') %} ({{ s.rotation.hours }} ч.){% endif %}</span>{% else %}&nbsp;{% endif %}</div>
</div>

<div class="card">
<div class="muted">Активный сервер</div>
<div class="value {{ 'green' if s.active_server and not s.stale and not s.routing_error else 'yellow' }}">
{{ 'Неизвестно' if s.stale or s.routing_error else (s.servers.get(s.active_server, {}).get('label', s.active_server) or 'Заблокирован') }}
</div>
<div class="dashboard-note">{% if s.active_server and not s.stale and not s.routing_error %}{% set active_status = s.servers.get(s.active_server, {}).get("status") %}<span class="{{ "green" if active_status == "ONLINE" else ("red" if active_status == "OFFLINE" else "yellow") }}">{{ {"ONLINE":"● Доступен","DEGRADED":"● Нестабилен","OFFLINE":"● Недоступен"}.get(active_status, "Статус неизвестен") }}</span>{% else %}&nbsp;{% endif %}</div>
</div>

<div class="card">
<div class="muted">Интервал проверки</div>
<div class="value">{{ s.interval or '—' }} сек.</div>
<div class="dashboard-note">Проверка связи</div>
</div>

<div class="card">
<div class="muted">Время восстановления</div>
<div class="value">{{ s.recovery_time or '—' }} сек.</div>
<div class="dashboard-note">Стабилизация связи</div>
</div>

</div>

<div class="card dashboard-summary">

<h2>Состояние серверов</h2>

{% set servers = s.servers.values()|list %}

<div class="dashboard-stats">

<div class="dashboard-stat">
<strong>{{ '—' if s.stale else servers|length }}</strong>
<span>Всего серверов</span>
</div>

<div class="dashboard-stat">
<strong>{{ '—' if s.stale else servers|selectattr('auto')|list|length }}</strong>
<span>В авторежиме</span>
</div>

<div class="dashboard-stat">
<strong class="green">{{ '—' if s.stale else servers|selectattr('status','equalto','ONLINE')|list|length }}</strong>
<span>Доступные</span>
</div>

<div class="dashboard-stat">
<strong class="yellow">{{ '—' if s.stale else servers|selectattr('status','equalto','DEGRADED')|list|length }}</strong>
<span>Нестабильные</span>
</div>

<div class="dashboard-stat">
<strong class="red">{{ '—' if s.stale else servers|selectattr('status','equalto','OFFLINE')|list|length }}</strong>
<span>Недоступные</span>
</div>

</div>

</div>

<div class="card">

<h2>Управление маршрутизацией</h2>

<form method="post" action="/control"
      class="controls" id="vpn-routing-order">

<input type="hidden" name="csrf_token" value="{{ csrf_token }}">

<div class="vpn-mode-buttons">

{% for mode, description in [
    ('AUTO', 'Автоматический'),
    ('MANUAL', 'Ручной'),
    ('OFF', 'Отключено')
] %}

<button type="submit" name="choice" value="{{ mode }}"
class="vpn-mode-{{ mode|lower }} {{ 'selected' if s.mode == mode and not s.stale else '' }}"
aria-pressed="{{ 'true' if s.mode == mode and not s.stale else 'false' }}">
{{ mode }}
<small>{{ description }}</small>
</button>

{% endfor %}

</div>

{% if s.mode == 'AUTO' %}
<div class="muted routing-caption">
Приоритет автоматического переключения
</div>
{% endif %}

<div id="vpn-sort-list">

{% if s.mode == 'AUTO' %}

{% for name, server in s.servers.items()|sort(attribute='1.priority') %}
{% if server.auto %}

<div class="vpn-sort-row {{ 'vpn-auto-active' if s.active_server == name and not s.stale and not s.routing_error else '' }}"
data-server="{{ name }}">

<button type="button" class="vpn-grip"
draggable="{{ 'false' if s.stale or s.routing_error else 'true' }}"
title="Перетащить сервер"
aria-label="Изменить приоритет"
{{ 'disabled' if s.stale or s.routing_error else '' }}>
<span aria-hidden="true">⠿</span>
</button>

<span class="vpn-sort-number">{{ server.priority }}</span>

<div class="vpn-route-display">
{{ server.label or name }}
</div>

<div class="vpn-auto-details">
<span class="vpn-auto-ip" data-private-ip="{{ server.expected_ip }}">{{ server.expected_ip }}</span>
<span class="vpn-sort-status {{ 'unknown' if s.stale else ('green' if server.status == 'ONLINE' else ('red' if server.status == 'OFFLINE' else ('degraded' if server.status == 'DEGRADED' else 'unknown'))) }}">
● {{ 'UNKNOWN' if s.stale else server.status }}
</span>
</div>

</div>

{% endif %}
{% endfor %}

{% endif %}

</div>

{% if s.mode == 'AUTO' %}

{% if s.servers.values()|selectattr('auto')|list %}
<div class="muted routing-caption">
Перетащите сервер за шесть точек для изменения приоритета.
</div>
{% else %}
<p class="muted">Нет серверов, участвующих в AUTO.</p>
{% endif %}

{% elif s.mode == 'MANUAL' %}

<div class="muted routing-caption">
Выберите выходной сервер
</div>

{% for name, server in s.servers.items()|sort(attribute='1.priority') %}


<button type="submit" name="choice" value="{{ name }}"
class="vpn-sort-row vpn-manual-row vpn-route-choice {{ 'vpn-auto-active' if s.active_server == name and not s.stale and not s.routing_error else '' }}"
aria-pressed="{{ 'true' if s.requested_server == name and not s.stale else 'false' }}">

<span class="vpn-route-display">
{{ server.label or name }}
</span>

<span class="vpn-auto-details">
<span class="vpn-auto-ip" data-private-ip="{{ server.expected_ip }}">{{ server.expected_ip }}</span>
<span class="vpn-sort-status {{ 'unknown' if s.stale else ('green' if server.status == 'ONLINE' else ('red' if server.status == 'OFFLINE' else ('degraded' if server.status == 'DEGRADED' else 'unknown'))) }}">
● {{ 'UNKNOWN' if s.stale else server.status }}
</span>
</span>

</button>

{% else %}
<p class="muted">Нет выходных серверов.</p>
{% endfor %}

{% elif s.mode == 'OFF' %}

<div class="vpn-off-message">
<strong>Маршрутизация отключена</strong>
<small>VPN-трафик заблокирован. Мониторинг серверов продолжается.</small>
</div>

{% endif %}

</form>



<p class="muted">
Выбранный режим:
{{ s.mode or 'UNKNOWN' }}
{{ s.servers.get(s.requested_server, {}).get('label', s.requested_server) or '' }}
</p>

{% if s.control_error %}
<p class="red">{{ s.control_error }}</p>
{% endif %}

<p class="muted">
Изменения применяются при следующей проверке Failover.
При недоступности выбранного маршрута действует Kill Switch.
</p>
</div>



</main>
</div>




<script src="/static/vpn-sidebar.js" defer></script>
<script>
(function(){
    const key = "vcm-ip-hidden";
    let hidden = false;
    try { hidden = localStorage.getItem(key) === "1"; } catch(e) {}
    function render(){
        document.querySelectorAll("[data-private-ip]").forEach(el => {
            const value = hidden ? "xxx.xxx.xxx.xxx" : el.dataset.privateIp;
            if (el.textContent !== value) el.textContent = value;
        });
        document.querySelectorAll(".privacy-toggle").forEach(btn => {
            btn.setAttribute("aria-pressed", String(hidden));
            btn.querySelector("span").textContent = hidden ? "Показать IP" : "Скрыть IP";
            btn.querySelector(".privacy-slash").style.display = hidden ? "" : "none";
        });
    }
    window.toggleIpPrivacy = function(){
        hidden = !hidden;
        try { localStorage.setItem(key, hidden ? "1" : "0"); } catch(e) {}
        render();
    };
    window.updatePrivateIp = function(el,value){
        el.dataset.privateIp = value;
        el.textContent = hidden ? "xxx.xxx.xxx.xxx" : value;
    };
    render();
    window.renderIpPrivacy = render;
    window.addEventListener("storage", function(e){
        if(e.key === key){ hidden = e.newValue === "1"; render(); }
    });
})();
</script></body>
</html>
""", s=get_status(), csrf_token=CSRF_TOKEN, job=import_status(),
         main_server_name=load_main_server_name(),
         main_server_ip=get_main_server_ip())


def import_request(data):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(3)
        conn.connect("/run/vpn-import.sock")
        conn.sendall(json.dumps(data).encode() + b"\n")

        with conn.makefile("rb") as stream:
            raw = stream.readline(8193)

        if len(raw) > 8192:
            raise ValueError("Invalid response")

        result = json.loads(raw)

        if not isinstance(result, dict):
            raise ValueError("Invalid response")

        return result


def import_status():
    try:
        return import_request({"action": "status"})
    except Exception:
        return {"status": "UNAVAILABLE"}


@app.get("/api/import")
def api_import():
    return jsonify(import_status())


@app.route("/add", methods=["GET", "POST"])
def add_config():
    error = ""
    s = get_status()
    count = len(s["servers"])

    if request.method == "POST":
        token = request.form.get("csrf_token", "")

        if not secrets.compare_digest(
            token.encode(), CSRF_TOKEN.encode()
        ):
            abort(403)

        name = request.form.get("name", "").strip()
        config = request.form.get("config", "")
        auto = request.form.get("auto") == "1"

        try:
            priority = int(request.form.get("priority", ""))
        except ValueError:
            priority = 0

        if s["stale"]:
            error = "Данные Failover недоступны"
        elif not 1 <= len(name) <= 80 or not name.isprintable():
            error = "Некорректное название сервера"
        elif name.casefold() == "adm07" or any(
            server.get("label", key).casefold() == name.casefold()
            for key, server in s["servers"].items()
        ):
            error = "Название уже используется"
        elif not 1 <= priority <= count + 1:
            error = "Некорректный приоритет"
        elif not 0 < len(config.encode()) <= 32768:
            error = "Некорректный размер конфигурации"
        else:
            try:
                result = import_request({
                    "action": "add",
                    "name": name,
                    "priority": priority,
                    "auto": auto,
                    "config": config
                })

                if result["status"] in ("RUNNING", "BUSY"):
                    if request.headers.get("X-VPN-Loader") == "1":
                        return jsonify(status="RUNNING")
                    return redirect(url_for("add_config"), code=303)

                error = "Запрос отклонён службой импорта"

            except Exception:
                error = "Служба импорта недоступна"

    job = import_status()

    if job.get("action") == "edit" and job["status"] != "RUNNING":
        job = {"status": "IDLE"}

    if request.method == "POST" and request.headers.get("X-VPN-Loader") == "1":
        return jsonify(
            status="ERROR",
            message=locals().get("error") or "Операция отклонена"
        ), 400

    return render_template_string("""
<!DOCTYPE html>
<html lang="ru">
<head>
<link rel="icon" type="image/svg+xml" href="/static/vcm-logo.svg?v=2">
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{% if job.status == 'RUNNING' %}
<meta name="vpn-refresh" content="3">
{% endif %}
<title>Добавление конфигурации</title>
<link rel="stylesheet" href="/static/config-pages.css">
<style>
label{display:block;margin:20px 0 8px;font-weight:bold}
input[type=text],textarea,select{
width:100%;padding:12px;background:#0b1120;
color:#e2e8f0;border:1px solid #334155;
border-radius:8px;font-size:15px}
textarea{min-height:300px;resize:vertical;font-family:monospace}
button{background:#166534;color:#fff;border:1px solid #22c55e;
border-radius:8px;padding:14px 22px;cursor:pointer;
font-size:16px;font-weight:bold}
</style>
</head>
<body>
<main>

<a href="/">← Вернуться к управлению VPN</a>

<div class="card">
<h1>Добавление конфигурации</h1>

{% if error %}
<p class="red">{{ error }}</p>
{% endif %}

{% if job.status == 'RUNNING' %}
<h2 class="yellow">Подключение {{ job.server }}...</h2>
<p>{{ 'Выполняется редактирование сервера.' if job.action == 'edit' else 'Создаётся контейнер и проверяется VPN-подключение.' }}</p>
<p class="muted">Страница обновляется автоматически.</p>

{% elif job.status == 'UNAVAILABLE' %}
<p class="red">Служба импорта недоступна.</p>

{% else %}

{% if job.status == 'SUCCESS' %}
<p class="green">Сервер {{ job.server }} успешно добавлен.</p>
{% elif job.status == 'ERROR' %}
<p class="red">Не удалось добавить {{ job.server }}.</p>
{% elif job.status == 'WARNING' %}
<p class="yellow">Сервер зарегистрирован. Требуется проверка.</p>
{% endif %}

{% if not s.stale %}
<form method="post" autocomplete="off">

<input type="hidden" name="csrf_token" value="{{ csrf }}">

<label>Название сервера</label>
<input type="text" name="name" placeholder="Например: Германия 01"
maxlength="80" required>

<label>Конфигурация AmneziaWG</label>
<textarea name="config" spellcheck="false"
autocomplete="off" maxlength="32768" required
placeholder="Вставьте полное содержимое файла .conf"></textarea>

<label>Приоритет</label>
<select name="priority">
{% for n in range(1, count + 2) %}
<option value="{{ n }}" {{ 'selected' if n == count + 1 else '' }}>
{{ n }}{{ ' — основной' if n == 1 else '' }}
</option>
{% endfor %}
</select>

<p class="muted">
При совпадении приоритета остальные серверы будут смещены.
</p>

<label>
<input type="checkbox" name="auto" value="1" checked>
Участвует в автоматическом переключении
</label>

<br>
<button type="submit">+ Добавить сервер</button>

</form>
{% endif %}
{% endif %}
</div>
</main>
</body>
</html>
""", job=job, error=error, s=s,
     count=count, csrf=CSRF_TOKEN)



@app.post("/routing/reorder")
def routing_reorder():

    token = request.form.get("csrf_token", "")

    if not secrets.compare_digest(
        token.encode(), CSRF_TOKEN.encode()
    ):
        abort(403)

    s = get_status()

    if s.get("stale") or s.get("routing_error"):
        return jsonify(
            status="ERROR",
            message="Данные Failover недоступны"
        ), 409

    try:
        before = json.loads(request.form["before"])
        order = json.loads(request.form["order"])

        result = import_request({
            "action": "reorder",
            "before": before,
            "order": order
        })

        if result.get("status") == "RUNNING":
            return jsonify(status="RUNNING")

    except Exception:
        pass

    return jsonify(
        status="ERROR",
        message="Операция отклонена. Обновите страницу."
    ), 409


@app.post("/edit/<name>/auto")
def toggle_auto(name):

    token = request.form.get("csrf_token", "")

    if not secrets.compare_digest(
        token.encode(), CSRF_TOKEN.encode()
    ):
        abort(403)

    value = request.form.get("auto")

    if value not in ("0", "1"):
        abort(400)

    s = get_status()

    if s.get("stale") or s.get("routing_error"):
        return jsonify(
            status="ERROR",
            message="Данные Failover недоступны"
        ), 409

    if name not in s["servers"]:
        abort(404)

    try:
        result = import_request({
            "action": "edit",
            "auto_only": True,
            "name": name,
            "auto": value == "1"
        })

        if result.get("status") == "RUNNING":
            return jsonify(status="RUNNING")

    except Exception:
        pass

    return jsonify(
        status="ERROR",
        message="Служба занята или недоступна"
    ), 409


@app.route("/edit/<name>", methods=["GET", "POST"])
def edit_config(name):

    s = get_status()

    if name not in s["servers"]:
        abort(404)

    server = s["servers"][name]
    error = ""

    if request.method == "POST":

        token = request.form.get("csrf_token", "")

        if not secrets.compare_digest(
            token.encode(), CSRF_TOKEN.encode()
        ):
            abort(403)

        label = request.form.get("label", "").strip()
        auto = request.form.get("auto") == "1"

        try:
            priority = int(request.form.get("priority", ""))
        except ValueError:
            priority = 0

        if s["stale"]:
            error = "Данные Failover недоступны"
        elif not 1 <= len(label) <= 80 or not label.isprintable():
            error = "Некорректное название"
        elif label.casefold() == "adm07" or any(
            key != name and
            item.get("label", key).casefold() == label.casefold()
            for key, item in s["servers"].items()
        ):
            error = "Название уже используется"
        elif not 1 <= priority <= len(s["servers"]):
            error = "Некорректный приоритет"
        else:
            try:
                result = import_request({
                    "action": "edit",
                    "name": name,
                    "label": label,
                    "priority": priority,
                    "auto": auto
                })

                if result["status"] == "RUNNING":
                    if request.headers.get("X-VPN-Loader") == "1":
                        return jsonify(status="RUNNING")
                    return redirect(
                        url_for("edit_config", name=name),
                        code=303
                    )

                error = "Служба занята или запрос отклонён"

            except Exception:
                error = "Служба управления недоступна"


    job = import_status()
    config_reason = config_block_reason(name, s)
    config_data = {}

    if job.get("status") not in ("RUNNING", "UNAVAILABLE"):
        try:
            config_data = config_request({
                "action": "config_view",
                "name": name
            })
        except Exception:
            config_data = {"status": "ERROR"}

    if request.method == "POST" and request.headers.get("X-VPN-Loader") == "1":
        return jsonify(
            status="ERROR",
            message=locals().get("error") or "Операция отклонена"
        ), 400

    return render_template_string("""
<!DOCTYPE html>
<html lang="ru">
<head>
<link rel="icon" type="image/svg+xml" href="/static/vcm-logo.svg?v=2">
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">

{% if job.status == 'RUNNING' %}
<meta name="vpn-refresh" content="3">
{% endif %}

<title>Редактирование конфигурации</title>

<link rel="stylesheet" href="/static/config-pages.css">
<style>
label{display:block;margin:20px 0 8px;font-weight:bold}
input[type=text],select{
width:100%;padding:12px;background:#0b1120;
color:#e2e8f0;border:1px solid #334155;
border-radius:8px;font-size:15px}
button{background:#166534;color:#fff;
border:1px solid #22c55e;border-radius:8px;
padding:14px 22px;cursor:pointer;
font-size:16px;font-weight:bold}
table{width:100%;border-collapse:collapse}
td{padding:12px 0;border-bottom:1px solid #334155}
td:last-child{text-align:right}

.config-editor {
    width:100%;
    min-height:420px;
    resize:vertical;
    background:#0b1120;
    color:#e2e8f0;
    border:1px solid #334155;
    border-radius:8px;
    padding:16px;
    font:14px/1.6 monospace;
    tab-size:4;
}
.config-editor[readonly] {
    color:#94a3b8;
}
.config-actions {
    display:flex;
    flex-wrap:wrap;
    gap:12px;
    margin-top:18px;
}
button:disabled {
    opacity:.5;
    cursor:not-allowed;
}

.edit-auto-toggle {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    position: relative;
    cursor: pointer;
}

.edit-auto-toggle input[type="checkbox"] {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: 0;
    opacity: 0;
}

.edit-auto-track {
    position: relative;
    flex: 0 0 44px;
    width: 44px;
    height: 24px;
    border-radius: 20px;
    background: #475569;
    transition: background .2s;
}

.edit-auto-track::after {
    content: "";
    position: absolute;
    top: 3px;
    left: 3px;
    width: 18px;
    height: 18px;
    background: #fff;
    border-radius: 50%;
    transition: transform .2s;
}

.edit-auto-toggle input:checked + .edit-auto-track {
    background: #16a34a;
}

.edit-auto-toggle input:checked + .edit-auto-track::after {
    transform: translateX(20px);
}

.edit-auto-toggle input:focus-visible + .edit-auto-track {
    outline: 2px solid #94a3b8;
    outline-offset: 4px;
}

.edit-auto-toggle input:disabled + .edit-auto-track {
    opacity: .4;
    cursor: not-allowed;
}
</style>
</head>
<body>
<main>

<a href="/">← Вернуться к управлению VPN</a>

<div class="card">

<div style="display:flex;align-items:center;
justify-content:space-between;gap:12px;flex-wrap:wrap">

<h1 style="flex:1 1 270px">
Редактирование конфигурации
</h1>

{% if job.status not in ('RUNNING', 'UNAVAILABLE') and not s.stale %}
<div style="margin-left:auto;white-space:nowrap">
{% if not delete_reason %}
<a href="{{ url_for('delete_config', name=name) }}"
style="display:inline-block;background:#991b1b;
color:#fff;border:1px solid #ef4444;border-radius:8px;
padding:10px 14px;font-size:13px;text-decoration:none;font-weight:bold">
Удалить конфигурацию
</a>
{% else %}
<button type="button" disabled
style="background:#334155;border-color:#475569;
color:#94a3b8;cursor:not-allowed;padding:10px 14px;font-size:13px">
Удалить конфигурацию
</button>
{% endif %}
</div>
{% endif %}

</div>

<h2>{{ server.label or name }}</h2>

<p class="{{ 'yellow' if s.stale else ('green' if server.status == 'ONLINE' else 'red') }}">
● {{ 'UNKNOWN' if s.stale else server.status }}
</p>

<table>
<tr><td>IP-адрес</td><td>{{ server.expected_ip }}</td></tr>
<tr><td>Маршрут</td><td>{{ 'Не подтверждён' if s.stale or s.routing_error else ('Активный' if s.active_server == name else 'Резервный') }}</td></tr>
</table>

{% if error %}
<p class="red">{{ error }}</p>
{% endif %}

{% if job.action == 'edit' and job.server_id == name %}
{% if job.status == 'SUCCESS' %}
<p class="green">Изменения успешно сохранены.</p>
<p class="muted">Данные мониторинга обновляются в течение нескольких секунд.</p>
{% elif job.status == 'ERROR' %}
<p class="red">Не удалось сохранить изменения.</p>
{% endif %}
{% endif %}

{% if job.status == 'RUNNING' %}
<p class="yellow">Выполняется операция. Ожидайте...</p>
{% elif job.status == 'UNAVAILABLE' or s.stale %}
<p class="red">Служба управления временно недоступна.</p>
{% else %}

<form method="post" autocomplete="off">

<input type="hidden" name="csrf_token" value="{{ csrf }}">

<label>Название сервера</label>
<input type="text" name="label"
value="{{ server.label or name }}"
maxlength="80" required>

<label>Приоритет</label>
<select name="priority">
{% for n in range(1, count + 1) %}
<option value="{{ n }}" {{ 'selected' if n == server.priority else '' }}>
{{ n }}{{ ' — основной' if n == 1 else '' }}
</option>
{% endfor %}
</select>

<p class="muted">
При изменении приоритета остальные серверы будут смещены.
</p>

<label class="edit-auto-toggle">
<span>Участвует в автоматическом переключении</span>
<input role="switch" type="checkbox" name="auto" value="1"
{{ 'checked' if server.auto else '' }}>
<span class="edit-auto-track" aria-hidden="true"></span>
</label>

<br>


<div style="display:flex;justify-content:flex-end;
margin-top:8px">

<button type="submit" data-vpn-dirty-save="metadata" disabled>Сохранить изменения</button>

</div>


{% if delete_reason %}
<p class="muted">{{ delete_reason }}</p>
{% endif %}


</form>
{% endif %}


</div>

<div class="card">

<h2>Конфигурация AmneziaWG</h2>

{% if job.action == 'config_save' and job.server_id == name %}

<p class="{{ 'green' if job.status == 'SUCCESS' else ('yellow' if job.status in ('RUNNING','WARNING') else 'red') }}">
{{ job.message }}
</p>

{% endif %}

{% if config_data.status == 'SUCCESS' %}



<form id="config-form" method="post" autocomplete="off">

<input type="hidden" name="csrf_token" value="{{ csrf }}">
<input type="hidden" name="revision" value="{{ config_data.revision }}">

<textarea class="config-editor"
name="config"
maxlength="32768"
spellcheck="false"
autocomplete="off"
autocapitalize="off"
{{ 'readonly' if config_reason else '' }}>{{ config_data.config }}</textarea>

{% if config_reason %}

<p class="yellow">{{ config_reason }}</p>

{% else %}

<div class="config-actions">

<button type="submit"
formaction="{{ url_for('config_operation', name=name, operation='validate') }}"
style="background:#1e40af;border-color:#3b82f6">
Проверить конфигурацию
</button>

<button type="submit"
formaction="{{ url_for('config_operation', name=name, operation='save') }}" data-vpn-dirty-save="config" disabled>
Сохранить конфигурацию
</button>

</div>

{% endif %}

<p id="config-result" class="muted"></p>

</form>

{% elif job.status == 'RUNNING' %}

<p class="yellow">Выполняется операция. Ожидайте...</p>

{% else %}

<p class="red">Не удалось загрузить конфигурацию.</p>

{% endif %}

</div>

</main>



</body>
</html>
""", s=s, server=server, name=name,
     count=len(s["servers"]), job=job,
     error=error, csrf=CSRF_TOKEN,
     delete_reason=delete_block_reason(name, s),
     config_data=config_data,
     config_reason=config_reason)


def config_block_reason(name, s):

    if s.get("stale") or s.get("routing_error"):
        return "Маршрутизация не подтверждена"

    if len(s["servers"]) <= 1:
        return "Нельзя удалить последний сервер"

    if s.get("active_server") not in s["servers"]:
        return "Нет подтверждённого активного маршрута"

    if s.get("active_server") == name:
        return "Сначала переключитесь на другой сервер"

    if s.get("mode") == "MANUAL" and s.get("requested_server") == name:
        return "Нельзя удалить выбранный вручную сервер"

    return ""



def delete_block_reason(name, s):

    if s.get("stale") or s.get("routing_error"):
        return "Маршрутизация не подтверждена"

    if name not in s["servers"]:
        return "Сервер не найден"

    if len(s["servers"]) == 1:
        return ""

    if s.get("active_server") == name:
        return "Сначала переключитесь на другой сервер"

    return ""


@app.route("/delete/<name>", methods=["GET", "POST"])
def delete_config(name):

    s = get_status()
    job = import_status()
    server = s["servers"].get(name)

    own_job = (
        job.get("action") == "delete"
        and job.get("server_id") == name
    )

    finished = own_job and job.get("status") in (
        "SUCCESS", "WARNING"
    )

    running = own_job and job.get("status") == "RUNNING"

    if server is None and not (finished or running):
        abort(404)

    reason = delete_block_reason(name, s)
    error = ""

    if request.method == "POST":

        token = request.form.get("csrf_token", "")

        if not secrets.compare_digest(
            token.encode(), CSRF_TOKEN.encode()
        ):
            abort(403)

        if request.form.get("confirm") != "yes":
            abort(400)

        if server is None or finished or running:
            abort(409)

        if reason:
            error = reason

        elif job.get("status") in ("RUNNING", "UNAVAILABLE"):
            error = "Служба занята или недоступна"

        else:
            try:
                result = import_request({
                    "action": "delete",
                    "name": name
                })

                if result.get("status") == "RUNNING":
                    if request.headers.get("X-VPN-Loader") == "1":
                        return jsonify(status="RUNNING")
                    return redirect(
                        url_for("delete_config", name=name),
                        code=303
                    )

                error = "Запрос отклонён"

            except Exception:
                error = "Служба управления недоступна"

    if request.method == "POST" and request.headers.get("X-VPN-Loader") == "1":
        return jsonify(
            status="ERROR",
            message=locals().get("error") or "Операция отклонена"
        ), 400

    return render_template_string("""
<!DOCTYPE html>
<html lang="ru">
<head>
<link rel="icon" type="image/svg+xml" href="/static/vcm-logo.svg?v=2">
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">

{% if running %}
<meta name="vpn-refresh" content="3">
{% endif %}

<title>Удаление конфигурации</title>

<link rel="stylesheet" href="/static/config-pages.css">
<style>
.actions{display:flex;gap:12px;flex-wrap:wrap;
align-items:center;margin-top:25px}
button,.cancel{padding:14px 22px;border-radius:8px;
font-size:15px;font-weight:bold;cursor:pointer}
button{background:#991b1b;color:white;
border:1px solid #ef4444}
.cancel{background:#334155;color:#e2e8f0}
</style>
</head>
<body>
<main>

<a href="/">← Вернуться к управлению VPN</a>

<div class="card">

<h1>Удаление конфигурации</h1>
<h2>{{ server.label if server and server.label else name }}</h2>

{% if finished %}

    {% if job.status == 'SUCCESS' %}
    <p class="green">Конфигурация успешно удалена.</p>
    {% else %}
    <p class="yellow">
    Сервер удалён из реестра. Требуется проверка очистки.
    </p>
    {% endif %}

    <div class="actions">
    <a class="cancel" href="/">Вернуться к списку серверов</a>
    </div>

{% elif running %}

    <p class="yellow">Выполняется удаление конфигурации...</p>
    <p class="muted">Пожалуйста, дождитесь завершения операции.</p>

{% else %}

    {% if error %}
    <p class="red">{{ error }}</p>
    {% endif %}

    {% if own_job and job.status == 'ERROR' %}
    <p class="red">Не удалось удалить конфигурацию.</p>
    {% endif %}

    {% if reason %}
    <p class="red">{{ reason }}</p>

    {% elif job.status in ('RUNNING', 'UNAVAILABLE') %}
    <p class="yellow">Служба управления занята или недоступна.</p>

    {% else %}

    <p>Вы действительно хотите удалить этот сервер?</p>

    <p class="muted">IP-адрес: {{ server.expected_ip }}</p>

    <p>Будут удалены контейнер, конфигурационный файл,
    служба автозапуска и соответствующие правила Firewall.</p>

    <p>Приоритеты остальных серверов будут пересчитаны.</p>

    <p class="red">Это действие нельзя отменить.</p>

    <form method="post">
    <input type="hidden" name="csrf_token" value="{{ csrf }}">
    <input type="hidden" name="confirm" value="yes">

    <div class="actions">
    <button type="submit">Подтвердить удаление</button>
    <a class="cancel"
    href="{{ url_for('edit_config', name=name) }}">Отмена</a>
    </div>
    </form>

    {% endif %}

{% endif %}

</div>
</main>
</body>
</html>
""", name=name, server=server, job=job,
     own_job=own_job, finished=finished,
     running=running, reason=reason,
     error=error, csrf=CSRF_TOKEN)


def config_request(data):

    with socket.socket(socket.AF_UNIX) as sock:

        sock.settimeout(4)
        sock.connect("/run/vpn-import.sock")

        sock.sendall(
            json.dumps(data).encode() + b"\n"
        )

        with sock.makefile("rb") as stream:
            raw = stream.readline(262145)

        if len(raw) > 262144:
            raise ValueError("Response too large")

        result = json.loads(raw)

        if not isinstance(result, dict):
            raise ValueError("Invalid response")

        return result


@app.route(
    "/config/<name>/<operation>",
    methods=["POST"]
)
def config_operation(name, operation):

    token = request.form.get("csrf_token", "")

    if not secrets.compare_digest(
        token.encode(), CSRF_TOKEN.encode()
    ):
        abort(403)

    if operation not in ("validate", "save"):
        abort(404)

    s = get_status()

    if name not in s["servers"]:
        abort(404)

    reason = config_block_reason(name, s)

    if reason:
        return jsonify(
            status="ERROR",
            message=reason
        ), 409

    job = import_status()

    if job.get("status") in ("RUNNING", "UNAVAILABLE"):
        return jsonify(
            status="ERROR",
            message="Служба занята или недоступна"
        ), 409

    config = request.form.get("config", "")
    revision = request.form.get("revision", "")

    if not 0 < len(config.encode("utf-8")) <= 32768:
        return jsonify(
            status="ERROR",
            message="Некорректный размер конфигурации"
        ), 400

    if not re.fullmatch(r"[0-9a-f]{64}", revision):
        return jsonify(
            status="ERROR",
            message="Обновите страницу конфигурации"
        ), 400

    try:
        result = config_request({
            "action": "config_" + operation,
            "name": name,
            "config": config,
            "revision": revision
        })

        return jsonify(result)

    except Exception:
        return jsonify(
            status="ERROR",
            message="Служба управления недоступна"
        ), 503
