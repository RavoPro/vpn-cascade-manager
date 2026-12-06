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

def main():
    token = Path(os.environ["CREDENTIALS_DIRECTORY"], "telegram-token").read_text().strip()
    allowed = int(os.environ["VCM_TELEGRAM_ADMIN_ID"])
    if allowed <= 0 or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Invalid bot configuration")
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
    offset = 0
    while True:
        try:
            updates = api("getUpdates", offset=offset, timeout=25, allowed_updates=["message", "callback_query"])
            for update in updates:
                offset = update["update_id"] + 1
                callback = update.get("callback_query")
                message = callback.get("message", {}) if callback else update.get("message", {})
                sender = callback.get("from", {}) if callback else message.get("from", {})
                chat = message.get("chat", {})
                if sender.get("id") != allowed or chat.get("type") != "private" or chat.get("id") != allowed:
                    continue
                if callback:
                    api("answerCallbackQuery", callback_query_id=callback["id"])
                    if callback.get("data") != "status":
                        continue
                elif message.get("text") not in ("/start", "/status"):
                    continue
                api("sendMessage", chat_id=allowed, text=status(),
                    reply_markup={"inline_keyboard": [[{"text": "🔄 Обновить статус", "callback_data": "status"}]]})
        except Exception:
            # Never log exception URLs: they can contain the bot token.
            print("Telegram polling or request failed; retrying", flush=True)
            time.sleep(5)

if __name__ == "__main__":
    main()
