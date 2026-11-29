import os
import json
import fcntl
from pathlib import Path
from datetime import datetime, timezone

BASE = Path("/var/log/vpn-cascade-history")
REGISTRY = Path("/etc/vpn-cascade/servers.json")

LIMIT = 10_000_000
COUNT = 10


def server_info(name):
    try:
        return json.loads(REGISTRY.read_text()).get(name, {})
    except Exception:
        return {}


def record(event, status, server="", message=""):
    try:
        data = {
            "time": datetime.now(timezone.utc).isoformat(
                timespec="seconds"
            ),
            "event": str(event)[:150],
            "status": str(status)[:30],
            "server": str(server)[:150],
            "message": str(message)[:500]
        }

        raw = (
            json.dumps(data, ensure_ascii=False) + "\n"
        ).encode("utf-8")

        with open(BASE / "history.lock", "rb") as lock:

            fcntl.flock(lock, fcntl.LOCK_EX)

            current = BASE / "events.jsonl"

            if current.exists() and (
                current.stat().st_size + len(raw) > LIMIT
            ):
                for i in range(COUNT - 1, 0, -1):
                    source = BASE / (
                        "events.jsonl" if i == 1
                        else f"events.jsonl.{i-1}"
                    )

                    target = BASE / f"events.jsonl.{i}"

                    if source.exists():
                        os.replace(source, target)

            fd = os.open(
                current,
                os.O_WRONLY | os.O_CREAT |
                os.O_APPEND | os.O_NOFOLLOW,
                0o640
            )

            with os.fdopen(fd, "ab") as f:
                os.fchmod(f.fileno(), 0o640)
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())

        return True

    except Exception as exc:
        print(
            "HISTORY ERROR:", type(exc).__name__,
            flush=True
        )
        return False


def observe(old, new, current):

    servers = new["servers"]

    def label(name):
        if name is None:
            return "BLOCKED"

        return servers.get(name, {}).get("label", name)

    if old is None:
        record(
            "Запуск Failover", "SUCCESS",
            "adm07",
            f'Режим: {new["mode"]}; '
            f'проверка: {new["interval"]} сек.; '
            f'восстановление: {new["recovery_time"]} сек.'
        )

    for name, server in servers.items():

        state = server["status"]

        before = (
            old["servers"].get(name, {}).get("status")
            if old else None
        )

        if before == state:
            continue

        if before is None:
            event = "Начальное состояние сервера"
        elif state == "ONLINE":
            event = "Соединение восстановлено"
        elif state == "OFFLINE":
            event = "Сервер недоступен"
        else:
            event = "Ошибка проверки соединения"

        record(
            event,
            state,
            server.get("label", name),
            f'IP: {server["expected_ip"]}'
        )

    if old:

        if (
            old["mode"], old["requested_server"]
        ) != (
            new["mode"], new["requested_server"]
        ):
            record(
                "Изменение режима работы",
                new["mode"],
                label(new["requested_server"])
                if new["requested_server"] else "",
                f'{old["mode"]} → {new["mode"]}'
            )

        if (
            old["interval"], old["recovery_time"]
        ) != (
            new["interval"], new["recovery_time"]
        ):
            record(
                "Изменение настроек Failover",
                "SUCCESS",
                "adm07",
                f'Интервал: {old["interval"]} → '
                f'{new["interval"]} сек.; '
                f'восстановление: {old["recovery_time"]} → '
                f'{new["recovery_time"]} сек.'
            )

    if new["routing_error"]:

        if not old or not old["routing_error"]:
            record(
                "Ошибка маршрутизации",
                "ERROR", "adm07"
            )

    else:

        active = new["active_server"]

        before = current

        if old and not old["routing_error"]:
            before = old["active_server"]

        if before != active:

            if active is None:
                event = "Блокировка маршрута — Kill Switch"
                status = "BLOCKED"

            elif before is None:
                event = "Маршрутизация восстановлена"
                status = "SUCCESS"

            else:
                event = (
                    "Автоматическое переключение"
                    if new["mode"] == "AUTO"
                    else "Ручное переключение"
                )
                status = "SUCCESS"

            record(
                event, status,
                label(active),
                f"{label(before)} → {label(active)}"
            )

        elif old is None:
            record(
                "Начальное состояние маршрута",
                "SUCCESS" if active else "BLOCKED",
                label(active)
            )

        if old and old["routing_error"]:
            record(
                "Ошибка маршрутизации устранена",
                "SUCCESS", "adm07"
            )
