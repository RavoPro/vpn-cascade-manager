"""Read-only Telegram monitor for VCM. No third-party dependencies."""
import json
import math
from datetime import datetime
import os
import re
import subprocess
import time
import http.client
import socket
import ssl
from pathlib import Path

UNITS = ("vpn-panel.service", "vpn-cascade.service", "vpn-cascade-guard.service", "vpn-failover.service")

def duration(seconds):
    seconds = max(0, int(seconds))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{days} д. {hours:02} ч. {minutes:02} мин. {seconds:02} сек."


def status():
    try:
        version = Path("/opt/vpn-panel/VERSION").read_text().strip()
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            version = "неизвестна"
    except OSError:
        version = "неизвестна"
    lines = [f"🖥 {socket.gethostname().upper()} | VCM {version}", "", "⚙️ Режим работы"]
    try:
        s = json.loads(Path("/run/vpn-failover/status.json").read_text())
        age = time.time() - datetime.fromisoformat(s["checked_at"]).timestamp()
        if not 0 <= age <= max(20, 2 * s.get("interval", 5) + 10):
            raise ValueError("Stale status")
        mode = s.get("mode")
        active = s.get("active_server")
        servers = s.get("servers", {})
        def server_name(key):
            return str(servers.get(key, {}).get("label") or key)
        rotation = s.get("rotation") or {}
        lines.append("Режим: " + {"AUTO": "Автоматический", "MANUAL": "Ручной", "OFF": "Всё выключено"}.get(mode, "Неизвестен"))
        lines.append("Аварийное автопереключение: " + {"AUTO": "Включено", "MANUAL": "Отключено", "OFF": "Отключено"}.get(mode, "Неизвестно"))
        lines.append("Активный сервер: " + (server_name(active) if active else "Нет"))
        if s.get("routing_error") or s.get("control_error"):
            lines.append("⚠️ Ошибка маршрутизации или управления")
        enabled = rotation.get("enabled") is True
        lines.append("Плановая ротация: " + ("Включена" if enabled else "Отключена"))
        if mode == "AUTO" and enabled:
            lines.append(f"Интервал ротации: {rotation.get('hours', '—')} ч.")
            next_at = rotation.get("next_at")
            if isinstance(next_at, (int, float)) and math.isfinite(next_at) and next_at > 0:
                lines.append("До плановой ротации: " + (duration(next_at - time.time()) if next_at > time.time() else "Ожидается"))
            else:
                lines.append("До плановой ротации: неизвестно")
        else:
            lines.append("Плановое переключение: не выполняется")
        lines.append(f"Проверка связи: {s.get('interval', '—')} сек. | Восстановление: {s.get('recovery_time', '—')} сек.")
        lines.extend(["", f"🌐 VPN-серверы ({len(servers)})"])
        for name, server in servers.items():
            state = server.get("status")
            label = {"ONLINE": "🟢 Доступен", "OFFLINE": "🔴 Недоступен"}.get(state, "🟡 " + str(state or "Неизвестно"))
            role = " • АКТИВНЫЙ" if name == active else ""
            auto = "авто: да" if server.get("auto") is True else "авто: нет" if server.get("auto") is False else "авто: неизвестно"
            lines.append(f"{label} — {server_name(name)}{role} | {auto} | P{server.get('priority', '—')}")
        lines.append("Данные: " + datetime.fromisoformat(s["checked_at"]).strftime("%H:%M:%S %z"))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        lines.extend(["⚠️ Актуальные данные VPN недоступны", "Режим, активный сервер и список серверов не подтверждены"])
    lines.extend(["", "📊 Состояние системы"])
    labels = ("Панель управления", "VPN-каскад", "Cascade Guard", "Failover")
    for unit, label in zip(UNITS, labels):
        try:
            result = subprocess.run(["/usr/bin/systemctl", "is-active", unit],
                                    capture_output=True, text=True, timeout=5)
            state = result.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            state = "unknown"
        display = {"active": "🟢 Работает", "inactive": "⚪ Остановлен", "failed": "🔴 Ошибка", "activating": "🟡 Запускается", "deactivating": "🟡 Останавливается", "reloading": "🟡 Перезагрузка"}.get(state, "⚠️ Неизвестно")
        lines.append(f"{display} — {label}")
    return "\n".join(lines)

REGISTRY_API_URL = "https://functions.yandexcloud.net/d4eurnrueub5fcv1nqdr"


def registry_request(payload, api_key):
    import urllib.request
    import urllib.error

    body = dict(payload)
    body["api_key"] = api_key
    request = urllib.request.Request(
        REGISTRY_API_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read().decode("utf-8"))
            if isinstance(detail.get("body"), str):
                detail = json.loads(detail["body"])
            message = detail.get("error", "registry_request_failed")
        except Exception:
            message = "registry_request_failed"
        raise RuntimeError(f"Registry API: {message}") from None
    except Exception:
        raise RuntimeError("Не удалось связаться с VCM Registry API") from None

    if isinstance(result, dict) and "body" in result and "statusCode" in result:
        try:
            result = json.loads(result["body"])
        except Exception:
            raise RuntimeError("Некорректный ответ Registry API") from None
    if not isinstance(result, dict) or result.get("ok") is not True:
        message = result.get("error", "registry_request_failed") if isinstance(result, dict) else "registry_request_failed"
        raise RuntimeError(str(message))
    return result


def main():
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    token = (credentials / "telegram-token").read_text().strip()
    registry_key = (credentials / "registry-bot-api-key").read_text().strip()
    allowed = int(os.environ["VCM_TELEGRAM_ADMIN_ID"])
    if allowed <= 0 or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Invalid bot configuration")
    if not registry_key:
        raise SystemExit("Registry API credential is empty")

    def api(method, **data):
        class TelegramConnection(http.client.HTTPSConnection):
            def connect(self):
                sock = socket.create_connection(("127.0.0.1", 18443), self.timeout)
                try:
                    self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                except Exception:
                    sock.close()
                    raise
        conn = TelegramConnection("api.telegram.org", timeout=40, context=ssl.create_default_context())
        try:
            conn.request("POST", "/bot" + token + "/" + method,
                         body=json.dumps(data).encode(),
                         headers={"Content-Type": "application/json"})
            with conn.getresponse() as response:
                result = json.load(response)
        finally:
            conn.close()
        if not result.get("ok"):
            raise RuntimeError("Telegram API error")
        return result["result"]

    def registry(payload):
        return registry_request(payload, registry_key)

    def send(chat_id, text, markup=None):
        params = {"chat_id": chat_id, "text": text[:4000]}
        if markup:
            params["reply_markup"] = markup
        return api("sendMessage", **params)

    def edit(chat_id, message_id, text, markup=None):
        params = {"chat_id": chat_id, "message_id": message_id, "text": text[:4000]}
        if markup:
            params["reply_markup"] = markup
        try:
            return api("editMessageText", **params)
        except RuntimeError:
            return send(chat_id, text, markup)

    def answer(callback_id, text=None):
        params = {"callback_query_id": callback_id}
        if text:
            params["text"] = text[:180]
        api("answerCallbackQuery", **params)

    def get_servers(user_id):
        result = registry({"action": "list_servers", "telegram_id": user_id})
        servers = result.get("servers", [])
        return [s for s in servers if isinstance(s, dict) and s.get("cid")]

    def main_menu():
        return {"inline_keyboard": [
            [{"text": "🖥 Мои серверы", "callback_data": "menu:servers"}]
        ]}

    def render_server_list(user_id, chat_id, message_id=None):
        try:
            servers = get_servers(user_id)
        except RuntimeError as error:
            text = f"Не удалось получить список серверов: {error}"
            return edit(chat_id, message_id, text) if message_id else send(chat_id, text)
        server_cache[user_id] = servers
        rows = []
        for i, server in enumerate(servers):
            label = str(server.get("name") or server["cid"])
            rows.append([{"text": f"🖥 {label}", "callback_data": f"s:{i}"}])
        rows.append([{"text": "➕ Добавить сервер", "callback_data": "menu:add"}])
        rows.append([{"text": "← Назад", "callback_data": "menu:home"}])
        text = "🌐 Мои серверы\n\nВыберите сервер для управления." if servers else "🌐 Мои серверы\n\nПока нет подключённых серверов. Добавьте первый сервер."
        markup = {"inline_keyboard": rows}
        return edit(chat_id, message_id, text, markup) if message_id else send(chat_id, text, markup)

    def selected_server(user_id):
        return selected.get(user_id)

    def server_menu(chat_id, message_id, server):
        label = str(server.get("name") or server.get("cid"))
        text = f"🖥 {label}\nCID: {server.get('cid')}\nВерсия VCM: {server.get('version') or '—'}\n\nВыберите действие."
        markup = {"inline_keyboard": [
            [{"text": "📊 Показать статус", "callback_data": "srv:status"}],
            [{"text": "🔄 Обновить данные", "callback_data": "srv:refresh"}],
            [{"text": "🗑 Удалить сервер", "callback_data": "srv:delete"}],
            [{"text": "← Назад", "callback_data": "srv:back"}],
        ]}
        return edit(chat_id, message_id, text, markup)

    def find_current(user_id, cid):
        return next((s for s in get_servers(user_id) if s.get("cid") == cid), None)

    def show_selected_status(user_id, chat_id, message_id, refresh=False):
        server = selected_server(user_id)
        if not server:
            return render_server_list(user_id, chat_id, message_id)
        try:
            current = find_current(user_id, server["cid"])
            if not current:
                selected.pop(user_id, None)
                return render_server_list(user_id, chat_id, message_id)
            selected[user_id] = current
        except RuntimeError as error:
            return edit(chat_id, message_id, f"Не удалось обновить данные Registry: {error}")
        state = str(current.get("status") or "unknown")
        state_label = {"registered": "🟢 Зарегистрирован", "active": "🟢 Активен", "offline": "🔴 Не в сети"}.get(state.lower(), "🟡 " + state)
        text = (
            f"📊 Статус сервера: {current.get('name') or current['cid']}\n\n"
            f"CID: {current['cid']}\n"
            f"Registry: {state_label}\n"
            f"Версия VCM: {current.get('version') or '—'}\n"
            f"Последнее обращение: {current.get('last_seen') or 'нет данных'}"
        )
        try:
            local_registry = json.loads(Path("/var/lib/vpn-panel/registry.json").read_text())
            if local_registry.get("cid") == current.get("cid"):
                text += "\n\n" + status()
            else:
                text += (
                    "\n\nПодробные VPN-показатели этого удалённого сервера "
                    "появятся после подключения передачи телеметрии."
                )
        except (OSError, ValueError, TypeError):
            text += (
                "\n\nПодробные VPN-показатели этого сервера пока недоступны."
            )
        markup = {"inline_keyboard": [
            [{"text": "🔄 Обновить данные", "callback_data": "srv:refresh"}],
            [{"text": "← К серверу", "callback_data": "srv:back"}],
        ]}
        return edit(chat_id, message_id, text, markup)

    server_cache = {}
    selected = {}
    flows = {}

    offset = 0
    while True:
        try:
            updates = api("getUpdates", offset=offset, timeout=25,
                          allowed_updates=["message", "callback_query"])
            for update in updates:
                offset = update["update_id"] + 1
                callback = update.get("callback_query")
                message = callback.get("message", {}) if callback else update.get("message", {})
                sender = callback.get("from", {}) if callback else message.get("from", {})
                chat = message.get("chat", {})
                user_id = sender.get("id")
                if not isinstance(user_id, int) or chat.get("type") != "private" or chat.get("id") != user_id:
                    continue
                chat_id = user_id
                message_id = message.get("message_id")

                if callback:
                    data = callback.get("data") or ""
                    answer(callback["id"])
                    if data == "menu:home":
                        edit(chat_id, message_id, "VCM — управление серверами\n\nВыберите действие.", main_menu())
                    elif data == "menu:servers":
                        render_server_list(user_id, chat_id, message_id)
                    elif data == "menu:add":
                        flows[user_id] = {"step": "cid"}
                        edit(chat_id, message_id, "➕ Добавление сервера\n\nВведите CID сервера.")
                    elif data.startswith("s:"):
                        try:
                            index = int(data.split(":", 1)[1])
                            server = server_cache.get(user_id, [])[index]
                            selected[user_id] = server
                            server_menu(chat_id, message_id, server)
                        except (ValueError, IndexError):
                            render_server_list(user_id, chat_id, message_id)
                    elif data == "srv:status":
                        show_selected_status(user_id, chat_id, message_id)
                    elif data == "srv:refresh":
                        show_selected_status(user_id, chat_id, message_id, refresh=True)
                    elif data == "srv:delete":
                        server = selected_server(user_id)
                        if server:
                            edit(chat_id, message_id,
                                 f"Удалить привязку к серверу {server.get('name') or server['cid']}?\n\nСам сервер и доступы других пользователей останутся без изменений.",
                                 {"inline_keyboard": [
                                     [{"text": "Да, удалить", "callback_data": "srv:confirm_delete"}],
                                     [{"text": "Отмена", "callback_data": "srv:back"}],
                                 ]})
                    elif data == "srv:confirm_delete":
                        server = selected_server(user_id)
                        if not server:
                            render_server_list(user_id, chat_id, message_id)
                            continue
                        try:
                            registry({"action": "revoke_own_access", "cid": server["cid"], "telegram_id": user_id})
                            selected.pop(user_id, None)
                            edit(chat_id, message_id, "✅ Привязка к серверу удалена. Уведомления по этому серверу для вас прекращены.")
                            render_server_list(user_id, chat_id)
                        except RuntimeError as error:
                            edit(chat_id, message_id, f"Не удалось удалить привязку: {error}")
                    elif data == "srv:back":
                        server = selected_server(user_id)
                        if server:
                            server_menu(chat_id, message_id, server)
                        else:
                            render_server_list(user_id, chat_id, message_id)
                    continue

                text = (message.get("text") or "").strip()
                if not text:
                    continue
                parts = text.split(maxsplit=1)
                command = parts[0].split("@", 1)[0].lower()
                args = parts[1] if len(parts) > 1 else ""

                if command == "/cancel":
                    flows.pop(user_id, None)
                    send(chat_id, "Действие отменено.")
                    render_server_list(user_id, chat_id)
                    continue

                if user_id in flows:
                    flow = flows[user_id]
                    if flow["step"] == "cid":
                        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", text):
                            send(chat_id, "Некорректный CID. Введите CID ещё раз или /cancel для отмены.")
                            continue
                        flow["cid"] = text
                        flow["step"] = "code"
                        send(chat_id, "Теперь введите шестизначный код приглашения. Код действует 24 часа.")
                        continue
                    if flow["step"] == "code":
                        if not re.fullmatch(r"[0-9]{6}", text):
                            send(chat_id, "Нужен ровно шестизначный код. Попробуйте ещё раз или /cancel.")
                            continue
                        try:
                            result = registry({
                                "action": "redeem_invitation",
                                "code": text,
                                "cid": flow["cid"],
                                "telegram_id": user_id,
                                "telegram_username": sender.get("username") or "",
                            })
                            flows.pop(user_id, None)
                            send(chat_id, f"✅ Сервер успешно добавлен. CID: {result.get('cid', flow['cid'])}")
                            render_server_list(user_id, chat_id)
                        except RuntimeError as error:
                            send(chat_id, f"Не удалось добавить сервер: {error}\nПроверьте CID и код. Для отмены отправьте /cancel.")
                        continue

                if command == "/start":
                    flows.pop(user_id, None)
                    render_server_list(user_id, chat_id)
                elif command == "/servers":
                    render_server_list(user_id, chat_id)
                elif command == "/status":
                    send(chat_id, status())
                elif command == "/invite" and user_id == allowed:
                    invite_args = args.split(maxsplit=1)
                    if len(invite_args) != 2:
                        send(chat_id, "Формат: /invite CID Имя_пользователя")
                        continue
                    cid, display_name = invite_args[0], invite_args[1].strip()
                    try:
                        result = registry({
                            "action": "create_invitation",
                            "cid": cid,
                            "display_name": display_name,
                            "admin_telegram_id": user_id,
                        })
                        send(chat_id, "✅ Приглашение создано.\n"
                             f"CID: {cid}\nИмя: {display_name}\n"
                             f"Код: {result.get('code')}\n"
                             "Действует: 24 часа.")
                    except RuntimeError as error:
                        send(chat_id, f"Не удалось создать приглашение: {error}")
                elif command == "/help":
                    send(chat_id, "Команды:\n/start — главное меню\n/servers — мои серверы\n/cancel — отменить добавление\n/status — локальный статус этого ADM07")
        except Exception:
            print("Telegram polling or request failed; retrying", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
