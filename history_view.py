import json
import fcntl
import os
import socket
from pathlib import Path
from itertools import islice
from contextlib import ExitStack, closing
from datetime import datetime, timezone, timedelta
from flask import request, render_template_string, Response

BASE = Path(os.environ.get("VCM_HISTORY_DIR", "/var/log/vpn-cascade-history"))
PAGE_SIZE = 50
MSK = timezone(timedelta(hours=3))
MAIN_SERVER_FILE = Path(os.environ.get("VCM_MAIN_SERVER_FILE", "/var/lib/vpn-panel/main-server.json"))


def main_server_name():
    configured = os.environ.get("VCM_SERVER_NAME", "").strip()
    if isinstance(configured, str) and 1 <= len(configured) <= 40 and configured.isprintable():
        return configured

    try:
        data = json.loads(MAIN_SERVER_FILE.read_text(encoding="utf-8"))
        name = data.get("name", "")
        if isinstance(name, str) and 1 <= len(name) <= 40 and name.isprintable():
            return name
    except (OSError, ValueError, TypeError):
        pass

    return socket.gethostname().strip().upper() or "MAIN-SERVER"

STATUSES = [
    "SUCCESS", "ERROR", "WARNING",
    "ONLINE", "OFFLINE", "DEGRADED",
    "BLOCKED", "AUTO", "MANUAL", "INVALID"
]


def reverse_lines(f, size):
    tail = b""

    while size > 0:
        length = min(size, 65536)
        size -= length
        f.seek(size)

        parts = (f.read(length) + tail).split(b"\n")
        tail = parts[0]

        for line in reversed(parts[1:]):
            if line:
                yield line

    if tail:
        yield tail


def iter_events():

    with ExitStack() as stack:

        files = []

        lock = stack.enter_context(open(BASE / "history.lock", "rb"))
        fcntl.flock(lock, fcntl.LOCK_SH)

        for i in range(10):
            path = BASE / (
                "events.jsonl" if i == 0
                else f"events.jsonl.{i}"
            )
            try:
                f = stack.enter_context(open(path, "rb"))
                size = f.seek(0, 2)
                files.append((f, size))
            except FileNotFoundError:
                continue

        # Keep the shared lock until all opened files have been consumed.
        for f, size in files:
            for line in reverse_lines(f, size):
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        yield item
                except (ValueError, UnicodeError):
                    continue


def history_export():

    query = request.args.get("q", "").strip()[:100]
    status = request.args.get("status", "")

    if status not in STATUSES:
        status = ""

    def generate():

        yield "["
        first = True

        with closing(iter_events()) as events:

            for item in events:

                if status and item.get("status") != status:
                    continue

                text = " ".join(
                    str(item.get(key, ""))
                    for key in (
                        "event", "server", "status", "message"
                    )
                )

                if query.casefold() not in text.casefold():
                    continue

                if not first:
                    yield ","

                yield "\n" + json.dumps(
                    item, ensure_ascii=False
                )

                first = False

        yield "\n]\n"

    filename = datetime.now(MSK).strftime(
        "vpn-history-%Y-%m-%d_%H%M%S.json"
    )

    return Response(
        generate(),
        content_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition":
                f'attachment; filename="{filename}"',
            "Cache-Control": "no-store"
        }
    )


def history_page():

    page = max(1, request.args.get("page", 1, type=int))
    query = request.args.get("q", "").strip()[:100]
    status = request.args.get("status", "")

    if status not in STATUSES:
        status = ""

    def matches(item):

        if status and item.get("status") != status:
            return False

        text = " ".join(
            str(item.get(key, ""))
            for key in ("event", "server", "status", "message")
        )

        return query.casefold() in text.casefold()

    error = ""
    rows = []

    try:
        with closing(iter_events()) as events:

            filtered = (
                item for item in events if matches(item)
            )

            rows = list(islice(
                filtered,
                (page - 1) * PAGE_SIZE,
                page * PAGE_SIZE + 1
            ))

    except (OSError, ValueError, OverflowError):
        error = "Не удалось прочитать журнал событий"

    has_next = len(rows) > PAGE_SIZE
    rows = rows[:PAGE_SIZE]

    for item in rows:

        try:
            item["display_time"] = datetime.fromisoformat(
                item["time"]
            ).astimezone(MSK).strftime("%d.%m.%Y %H:%M:%S")

        except Exception:
            item["display_time"] = item.get("time", "—")

    return render_template_string("""
<!DOCTYPE html>
<html lang="ru">
<head>
<link rel="icon" type="image/png" sizes="32x32" href="/static/favicon-32.png">
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>История событий — VCM</title>

<style>
*{box-sizing:border-box}
body{
    margin:0;background:#0d1321;color:#e2e8f0;
    font:14px Arial,sans-serif
}
.vpn-shell > main {
    min-width:0;
    width:100%;
    max-width:1450px;
    margin:0 auto;
    padding:30px 34px 55px;
}
@media(max-width:850px) {
    .vpn-shell > main { padding:16px; }
}
h1{font-size:26px;margin:22px 0 8px}
a{color:#94a9c5;text-decoration:none}
a:hover{color:#fff}
.muted{color:#94a9c5}
.card{
    background:#171f2f;border:1px solid #334155;
    border-radius:12px;padding:22px;margin-top:24px
}
.filters{
    display:flex;gap:12px;flex-wrap:wrap;
    align-items:center;margin-bottom:22px
}
input,select{
    background:#0d1321;color:#e2e8f0;
    border:1px solid #334155;border-radius:6px;
    padding:11px;font-size:14px
}
input{flex:1;min-width:220px}
button,.button{
    background:#263347;color:#e2e8f0;
    border:1px solid #40516a;border-radius:6px;
    padding:11px 16px;cursor:pointer;
    font-size:14px;display:inline-block
}
button:hover,.button:hover{background:#334155}
.primary{background:#14532d;border-color:#22c55e}
.table-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;text-align:left}
th{
    color:#94a9c5;font-weight:normal;
    padding:14px 12px;background:#111827
}
td{
    padding:15px 12px;border-bottom:1px solid #334155;
    line-height:1.5;overflow-wrap:anywhere
}
tr:hover td{background:#1e293b}
.time{white-space:nowrap;color:#94a9c5}
.status{
    display:inline-block;padding:5px 9px;
    border-radius:5px;font-size:12px;font-weight:bold;
    white-space:nowrap
}
.green{color:#4ade80;background:#153b2a}
.red{color:#f87171;background:#44242c}
.yellow{color:#fbbf24;background:#44391e}
.blue{color:#93c5fd;background:#20354e}
.pagination{
    display:flex;align-items:center;
    justify-content:space-between;gap:12px;margin-top:22px
}
.disabled{opacity:.3;pointer-events:none}
.footer{margin-top:20px;font-size:12px;color:#94a9c5}

@media(max-width:700px) {
    .vpn-shell > main { padding:14px 12px 32px; }
    h1 { font-size:22px; }
    .card { padding:12px; }
    .filters { align-items:stretch; }
    .filters input { flex-basis:100%; min-width:0; }
    .filters select, .filters button, .filters .button { flex:1 1 auto; text-align:center; }
    .table-wrap { overflow:visible; }
    table, tbody, tr, td { display:block; width:100%; }
    thead { position:absolute; width:1px; height:1px; padding:0; margin:-1px; overflow:hidden; clip:rect(0,0,0,0); white-space:nowrap; border:0; }
    tbody tr { margin:0 0 12px; padding:6px 10px; border:1px solid #334155; border-radius:8px; background:#111827; }
    tbody td { display:grid; grid-template-columns:minmax(94px, 34%) minmax(0, 1fr); gap:10px; padding:9px 2px; border-bottom:1px solid #263449; }
    tbody td:last-child { border-bottom:0; }
    tbody td::before { content:attr(data-label); color:#94a9c5; font-size:12px; }
    tbody td[colspan="5"] { display:block; text-align:center; }
    tbody td[colspan="5"]::before { content:none; }
    .time { white-space:normal; }
    .pagination { flex-wrap:wrap; }
    .pagination .button { flex:1; text-align:center; }
}

</style>

<link rel="stylesheet" href="/static/vpn-sidebar.css">
</head>

<body>
<div class="vpn-shell">

{% include "sidebar.html" %}

<main>




<h1>История событий</h1>
<div class="muted">{{ main_server_name }} · VPN Cascade Manager</div>

<div class="card">

<form method="get" action="/history" class="filters">

<input type="search" name="q" value="{{ query }}"
placeholder="Поиск по серверу или событию..." maxlength="100">

<select name="status">
<option value="">Все статусы</option>
{% for value in statuses %}
<option value="{{ value }}"
{{ 'selected' if value == status else '' }}>
{{ value }}
</option>
{% endfor %}
</select>

<button type="submit" class="primary">Найти</button>
<a class="button" href="/history">Сбросить</a>
<a class="button" href="{{ request.full_path }}">Обновить</a>

<a class="button"
data-vpn-export="1"
href="{{ url_for('history_export', q=query, status=status) }}">
&#8595; Экспорт JSON
</a>

</form>

{% if error %}
<p style="color:#f87171">{{ error }}</p>
{% endif %}

<div class="table-wrap">
<table>
<thead>
<tr>
<th>Дата и время (МСК)</th>
<th>Событие</th>
<th>Сервер</th>
<th>Статус</th>
<th>Подробности</th>
</tr>
</thead>

<tbody>
{% for item in rows %}
<tr>
<td class="time" data-label="Дата и время">{{ item.display_time }}</td>
<td data-label="Событие">{{ item.event }}</td>
<td data-label="Сервер"><strong>{{ item.server or '—' }}</strong></td>
<td data-label="Статус">
<span class="status
{% if item.status in ('SUCCESS','ONLINE') %}green
{% elif item.status in ('ERROR','OFFLINE','INVALID') %}red
{% elif item.status in ('WARNING','DEGRADED','BLOCKED') %}yellow
{% else %}blue{% endif %}">
{{ item.status }}
</span>
</td>
<td class="muted" data-label="Подробности">{{ item.message or '—' }}</td>
</tr>
{% else %}
<tr>
<td colspan="5" style="text-align:center;padding:35px">
События не найдены
</td>
</tr>
{% endfor %}
</tbody>
</table>
</div>

<div class="pagination">

<a class="button {{ 'disabled' if page <= 1 else '' }}"
href="{{ url_for('history', page=page-1, q=query, status=status) }}">
← Назад
</a>

<span class="muted">Страница {{ page }}</span>

<a class="button {{ 'disabled' if not has_next else '' }}"
href="{{ url_for('history', page=page+1, q=query, status=status) }}">
Далее →
</a>

</div>
</div>

<div class="footer">
50 записей на страницу · Лимит хранения 100 МБ ·
Автоматическое удаление старых событий
</div>

</main>
</div>

<script src="/static/vpn-sidebar.js" defer></script>
</body>
</html>
""", rows=rows, page=page, has_next=has_next,
     query=query, status=status, statuses=STATUSES,
     error=error, main_server_name=main_server_name())
