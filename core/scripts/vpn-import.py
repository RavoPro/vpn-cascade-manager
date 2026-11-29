#!/usr/bin/env python3

import json
from vpn_history import record, server_info
import socket
import threading
import subprocess
import re

lock = threading.Lock()

state = {
    "status": "IDLE",
    "server": None,
    "message": ""
}


def worker(name, priority, auto, config):
    global state

    try:
        result = subprocess.run(
            [
                "/usr/bin/python3",
                "/usr/local/sbin/vpn-provision.py",
                name,
                str(priority),
                "true" if auto else "false",
                "--display-name"
            ],
            input=config,
            text=True,
            capture_output=True
        )

        if result.returncode == 0:
            status = "SUCCESS"
            message = "Server added successfully"
        elif "SERVER REGISTERED:" in result.stdout:
            status = "WARNING"
            message = "Server registered. Service check required"
        else:
            status = "ERROR"
            message = "Configuration or provisioning failed"

    except Exception:
        status = "ERROR"
        message = "Internal provisioning error"

    record(
        "Добавление сервера", status, name,
        f"Приоритет: {priority}; AUTO: {'Да' if auto else 'Нет'}"
    )

    with lock:
        state = {
            "status": status,
            "server": name,
            "message": message
        }



def edit_worker(name, label, priority, auto):
    global state

    old = server_info(name)

    try:
        result = subprocess.run(
            [
                "/usr/bin/python3",
                "/usr/local/sbin/vpn-edit.py",
                "--",
                name,
                label,
                str(priority),
                "true" if auto else "false"
            ],
            capture_output=True,
            text=True
        )

        status = "SUCCESS" if result.returncode == 0 else "ERROR"

    except Exception:
        status = "ERROR"

    record(
        "Редактирование сервера", status, label,
        f'Название: {old.get("label", name)} → {label}; '
        f'приоритет: {old.get("priority", "—")} → {priority}; '
        f'AUTO: {old.get("auto", "—")} → {auto}'
    )

    with lock:
        state = {
            "action": "edit",
            "status": status,
            "server": label,
            "server_id": name,
            "message": "Edit completed" if status == "SUCCESS"
                       else "Edit failed"
        }


def auto_worker(name, label, auto):
    global state

    try:
        result = subprocess.run(
            [
                "/usr/bin/python3",
                "/usr/local/sbin/vpn-auto.py",
                name,
                "true" if auto else "false"
            ],
            capture_output=True,
            text=True
        )

        status = "SUCCESS" if result.returncode == 0 else "ERROR"

    except Exception:
        status = "ERROR"

    message = (
        "Участие в AUTO включено" if auto
        else "Участие в AUTO выключено"
    )

    if status != "SUCCESS":
        message = "Не удалось изменить участие в AUTO"

    record("Участие в AUTO", status, label, message)

    with lock:
        state = {
            "action": "edit",
            "status": status,
            "server": label,
            "server_id": name,
            "message": message
        }


def handle_auto(data):
    global state

    name = data.get("name")
    auto = data.get("auto")

    if not isinstance(name, str) or not re.fullmatch(
        r"adm[0-9]{2,3}", name
    ) or name == "adm07":
        raise ValueError("Invalid server ID")

    if type(auto) is not bool:
        raise ValueError("Invalid AUTO value")

    with lock:

        if state["status"] == "RUNNING":
            return {"status": "BUSY"}

        info = server_info(name)

        if not info:
            raise ValueError("Server not found")

        label = info.get("label", name)

        state = {
            "action": "edit",
            "status": "RUNNING",
            "server": label,
            "server_id": name,
            "message": "Updating AUTO"
        }

        threading.Thread(
            target=auto_worker,
            args=(name, label, auto)
        ).start()

        return dict(state)


def handle_edit(data):

    if data.get("auto_only") is True:
        return handle_auto(data)

    global state

    name = data.get("name")
    label = data.get("label")
    priority = data.get("priority")
    auto = data.get("auto")

    if not isinstance(name, str) or not re.fullmatch(
        r"adm[0-9]{2,3}", name
    ) or name == "adm07":
        raise ValueError("Invalid server ID")

    if not isinstance(label, str):
        raise ValueError("Invalid name")

    label = label.strip()

    if not 1 <= len(label) <= 80 or not label.isprintable():
        raise ValueError("Invalid name")

    if type(priority) is not int or not 1 <= priority <= 149:
        raise ValueError("Invalid priority")

    if type(auto) is not bool:
        raise ValueError("Invalid auto mode")

    with lock:
        if state["status"] == "RUNNING":
            return {"status": "BUSY"}

        state = {
            "action": "edit",
            "status": "RUNNING",
            "server": label,
            "server_id": name,
            "message": "Updating server"
        }

        threading.Thread(
            target=edit_worker,
            args=(name, label, priority, auto)
        ).start()

        return dict(state)



def delete_worker(name):
    global state

    info = server_info(name)
    history_label = info.get("label", name)

    try:
        result = subprocess.run(
            [
                "/usr/bin/python3",
                "/usr/local/sbin/vpn-delete.py",
                "--",
                name
            ],
            capture_output=True,
            text=True
        )

        if result.returncode == 0:
            status = "SUCCESS"
            message = "Server deleted successfully"

        elif "SERVER REMOVED:" in result.stdout:
            status = "WARNING"
            message = "Server removed. Cleanup required"

        else:
            status = "ERROR"
            message = "Server deletion failed"

            for reason in (
                "Cannot delete active server",
                "Cannot delete selected server",
                "Cannot delete last server",
                "No confirmed active route"
            ):
                if reason in result.stderr:
                    message = reason
                    break

    except Exception:
        status = "ERROR"
        message = "Internal deletion error"

    record(
        "Удаление сервера", status, history_label,
        "Удаление VPN-конфигурации"
    )

    with lock:
        state = {
            "action": "delete",
            "status": status,
            "server": name,
            "server_id": name,
            "message": message
        }


def handle_delete(data):
    global state

    name = data.get("name")

    if not isinstance(name, str) or not re.fullmatch(
        r"adm[0-9]{2,3}", name
    ):
        raise ValueError("Invalid server ID")

    if name == "adm07":
        raise ValueError("Reserved server")

    with lock:
        if state["status"] == "RUNNING":
            return {
                "status": "BUSY",
                "message": "Another operation is running"
            }

        state = {
            "action": "delete",
            "status": "RUNNING",
            "server": name,
            "server_id": name,
            "message": "Deleting server"
        }

        threading.Thread(
            target=delete_worker,
            args=(name,)
        ).start()

        return dict(state)



def config_save_worker(name, config, revision):
    global state

    info = server_info(name)
    history_label = info.get("label", name)

    try:
        result = subprocess.run(
            [
                "/usr/bin/python3",
                "/usr/local/sbin/vpn-config-save.py",
                "--",
                name
            ],
            input=json.dumps({
                "config": config,
                "revision": revision
            }),
            capture_output=True,
            text=True
        )

        if result.returncode == 0:
            status = "SUCCESS"
            message = "Конфигурация успешно сохранена"

        elif "ROLLBACK: OK" in result.stdout:
            status = "ERROR"
            message = "Ошибка соединения. Предыдущая конфигурация восстановлена"

        elif "ROLLBACK: MANUAL CHECK REQUIRED" in result.stdout:
            status = "WARNING"
            message = "Требуется ручная проверка восстановления"

        else:
            status = "ERROR"
            message = "Не удалось сохранить конфигурацию"

    except Exception:
        status = "ERROR"
        message = "Внутренняя ошибка сохранения"

    record(
        "Изменение конфигурации AmneziaWG",
        status, history_label, message
    )

    with lock:
        state = {
            "action": "config_save",
            "status": status,
            "server": name,
            "server_id": name,
            "message": message
        }


def handle_config(data):
    global state

    action = data.get("action")
    name = data.get("name")

    if not isinstance(name, str) or not re.fullmatch(
        r"adm[0-9]{2,3}", name
    ) or name == "adm07":
        raise ValueError("Invalid server ID")

    with lock:
        if state["status"] == "RUNNING":
            return {
                "status": "BUSY",
                "message": "Выполняется другая операция"
            }

    if action == "config_view":

        result = subprocess.run(
            [
                "/usr/bin/python3",
                "/usr/local/sbin/vpn-config-edit.py",
                "view",
                name
            ],
            capture_output=True,
            text=True,
            timeout=2
        )

        if result.returncode:
            return {
                "status": "ERROR",
                "message": "Не удалось прочитать конфигурацию"
            }

        return {
            "status": "SUCCESS",
            **json.loads(result.stdout)
        }

    config = data.get("config")
    revision = data.get("revision")

    if not isinstance(config, str) or not (
        0 < len(config.encode("utf-8")) <= 32768
    ):
        raise ValueError("Invalid configuration size")

    if not isinstance(revision, str) or not re.fullmatch(
        r"[0-9a-f]{64}", revision
    ):
        raise ValueError("Invalid revision")

    if action == "config_validate":

        result = subprocess.run(
            [
                "/usr/bin/python3",
                "/usr/local/sbin/vpn-config-edit.py",
                "validate",
                name
            ],
            input=json.dumps({
                "config": config,
                "revision": revision
            }),
            capture_output=True,
            text=True,
            timeout=2
        )

        if result.returncode:
            return {
                "status": "ERROR",
                "message": "Конфигурация не прошла проверку"
            }

        return {
            "status": "SUCCESS",
            "message": "Конфигурация прошла проверку"
        }

    if action == "config_save":

        with lock:
            if state["status"] == "RUNNING":
                return {"status": "BUSY"}

            state = {
                "action": "config_save",
                "status": "RUNNING",
                "server": name,
                "server_id": name,
                "message": "Проверка соединения и сохранение"
            }

            threading.Thread(
                target=config_save_worker,
                args=(name, config, revision)
            ).start()

            return dict(state)

    raise ValueError("Invalid action")


def reorder_worker(before, order):
    global state

    try:
        result = subprocess.run(
            ["/usr/bin/python3",
             "/usr/local/sbin/vpn-reorder.py"],
            input=json.dumps({
                "before": before,
                "order": order
            }),
            capture_output=True,
            text=True
        )

        status = "SUCCESS" if result.returncode == 0 else "ERROR"

    except Exception:
        status = "ERROR"

    with lock:
        state = {
            "action": "reorder",
            "server_id": "adm07",
            "server": "adm07",
            "status": status,
            "message": (
                "Приоритеты сохранены"
                if status == "SUCCESS"
                else "Не удалось изменить порядок серверов"
            )
        }


def handle_reorder(data):
    global state

    before = data.get("before")
    order = data.get("order")

    for items in (before, order):
        if not isinstance(items, list) or not 2 <= len(items) <= 149:
            raise ValueError("Invalid order")

        if not all(
            isinstance(x, str)
            and re.fullmatch(r"adm[0-9]{2,3}", x)
            and x != "adm07"
            for x in items
        ):
            raise ValueError("Invalid server ID")

        if len(set(items)) != len(items):
            raise ValueError("Duplicate server ID")

    if set(before) != set(order):
        raise ValueError("Invalid order")

    with lock:
        if state["status"] == "RUNNING":
            return {"status": "BUSY"}

        state = {
            "action": "reorder",
            "server_id": "adm07",
            "server": "adm07",
            "status": "RUNNING",
            "message": "Изменение приоритетов"
        }

        threading.Thread(
            target=reorder_worker,
            args=(before, order)
        ).start()

        return dict(state)


def handle(data):

    if isinstance(data, dict) and data.get("action") in (
        "config_view",
        "config_validate",
        "config_save"
    ):
        return handle_config(data)

    if isinstance(data, dict) and data.get("action") == "delete":
        return handle_delete(data)

    global state

    if not isinstance(data, dict):
        raise ValueError("Invalid request")

    if data.get("action") == "reorder":
        return handle_reorder(data)

    if data.get("action") == "status":
        with lock:
            return dict(state)

    if data.get("action") == "edit":
        return handle_edit(data)

    if data.get("action") != "add":
        raise ValueError("Invalid action")

    name = data.get("name")
    priority = data.get("priority")
    auto = data.get("auto")
    config = data.get("config")

    if not isinstance(name, str):
        raise ValueError("Invalid server name")

    name = name.strip()

    if not 1 <= len(name) <= 80 or not name.isprintable():
        raise ValueError("Invalid server name")

    if type(priority) is not int or not 1 <= priority <= 149:
        raise ValueError("Invalid priority")

    if type(auto) is not bool:
        raise ValueError("Invalid auto mode")

    if not isinstance(config, str) or not (
        0 < len(config.encode("utf-8")) <= 32768
    ):
        raise ValueError("Invalid configuration size")

    with lock:
        if state["status"] == "RUNNING":
            return {
                "status": "BUSY",
                "message": "Another import is running"
            }

        state = {
            "status": "RUNNING",
            "server": name,
            "message": "Provisioning"
        }

        threading.Thread(
            target=worker,
            args=(name, priority, auto, config)
        ).start()

        return dict(state)


server = socket.socket(fileno=3)

while True:
    conn, _ = server.accept()

    with conn:
        conn.settimeout(5)

        try:
            with conn.makefile("rb") as stream:
                raw = stream.readline(262145)

            if len(raw) > 262144:
                raise ValueError("Request too large")

            response = handle(json.loads(raw))

        except Exception:
            response = {
                "status": "ERROR",
                "message": "Invalid request"
            }

        try:
            conn.sendall(
                json.dumps(response).encode() + b"\n"
            )
        except OSError:
            pass
