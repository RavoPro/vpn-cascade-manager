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

        conn = TelegramConnection("api.telegram.org", timeout=40,
                                  context=ssl.create_default_context())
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

    def send(chat_id, text, markup=None):
        params = {"chat_id": chat_id, "text": text[:4000]}
        if markup:
            params["reply_markup"] = markup
        api("sendMessage", **params)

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

                if callback:
                    api("answerCallbackQuery", callback_query_id=callback["id"])
                    if callback.get("data") == "status" and user_id == allowed:
                        send(user_id, status(), {"inline_keyboard": [[{"text": "🔄 Обновить статус", "callback_data": "status"}]]})
                    continue

                text = (message.get("text") or "").strip()
                if not text:
                    continue
                parts = text.split(maxsplit=2)
                command = parts[0].split("@", 1)[0].lower()
                args = parts[1:] if len(parts) > 1 else []

                if command == "/start":
                    if args:
                        try:
                            result = registry_request({
                                "action": "redeem_invitation",
                                "code": args[0],
                                "telegram_id": user_id,
                                "telegram_username": sender.get("username") or "",
                            }, registry_key)
                            send(user_id, f"✅ Приглашение активировано. CID: {result.get('cid', '—')}\nТеперь используйте /servers.")
                        except RuntimeError as error:
                            send(user_id, f"Не удалось активировать приглашение: {error}")
                    else:
                        send(user_id, "Добро пожаловать в VCM.\nДля привязки отправьте /start КОД_ПРИГЛАШЕНИЯ\nДля просмотра серверов: /servers")
                    continue

                if command == "/servers":
                    try:
                        result = registry_request({
                            "action": "list_servers",
                            "telegram_id": user_id,
                        }, registry_key)
                        servers = result.get("servers", [])
                        if not servers:
                            send(user_id, "У вас пока нет привязанных серверов.")
                        else:
                            lines = ["🌐 Ваши серверы VCM:"]
                            for server in servers:
                                if isinstance(server, dict):
                                    lines.append(f"• {server.get('name', 'Без имени')} — {server.get('cid', '—')} | VCM {server.get('version', '—')}")
                            send(user_id, "\n".join(lines))
                    except RuntimeError as error:
                        send(user_id, f"Не удалось получить список серверов: {error}")
                    continue

                if user_id != allowed:
                    continue
                if command == "/status":
                    send(user_id, status(), {"inline_keyboard": [[{"text": "🔄 Обновить статус", "callback_data": "status"}]]})
                elif command == "/invite":
                    if len(args) < 2:
                        send(user_id, "Формат: /invite CID Имя_пользователя")
                        continue
                    cid, display_name = args[0], args[1].strip()
                    try:
                        result = registry_request({
                            "action": "create_invitation",
                            "cid": cid,
                            "display_name": display_name,
                            "admin_telegram_id": user_id,
                        }, registry_key)
                        send(user_id, "✅ Приглашение создано.\n"
                             f"CID: {cid}\nИмя: {display_name}\n"
                             f"Код: {result.get('code')}\n"
                             f"Действует: {int(result.get('expires_in', 600)) // 60} мин.\n"
                             f"Команда: /start {result.get('code')}")
                    except RuntimeError as error:
                        send(user_id, f"Не удалось создать приглашение: {error}")
                elif command == "/revoke":
                    if len(args) != 2 or not args[0].startswith("VCM-"):
                        send(user_id, "Формат: /revoke CID TELEGRAM_ID")
                        continue
                    try:
                        target_id = int(args[1])
                        result = registry_request({
                            "action": "revoke_access",
                            "cid": args[0],
                            "telegram_id": target_id,
                            "admin_telegram_id": user_id,
                        }, registry_key)
                        send(user_id, f"✅ Доступ пользователя {target_id} к {args[0]} отозван.")
                    except (ValueError, RuntimeError) as error:
                        send(user_id, f"Не удалось отозвать доступ: {error}")
                elif command == "/help":
                    send(user_id, "Команды:\n/status — мониторинг ADM07\n/servers — доступные серверы\n/start КОД — активация приглашения\n/invite CID Имя — приглашение\n/revoke CID TELEGRAM_ID — отзыв доступа")
        except Exception:
            print("Telegram polling or request failed; retrying", flush=True)
            time.sleep(5)

if __name__ == "__main__":
    main()
