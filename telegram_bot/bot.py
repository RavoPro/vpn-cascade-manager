"""Read-only Telegram monitor for VCM. No third-party dependencies."""
import json
import os
import re
import subprocess
import time
import http.client
import socket
import ssl
from pathlib import Path

UNITS = ("vpn-panel.service", "vpn-cascade.service", "vpn-cascade-guard.service", "vpn-failover.service")

def status():
    try:
        version = Path("/opt/vpn-panel/VERSION").read_text().strip()
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            version = "неизвестна"
    except OSError:
        version = "неизвестна"
    lines = ["ADM07", "VCM: " + version]
    for unit in UNITS:
        try:
            result = subprocess.run(["/usr/bin/systemctl", "is-active", unit],
                                    capture_output=True, text=True, timeout=5)
            state = result.stdout.strip()
            if state not in {"active", "inactive", "failed", "activating", "deactivating", "reloading"}:
                state = "unknown"
        except (OSError, subprocess.TimeoutExpired):
            state = "unknown"
        lines.append(unit + ": " + state)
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
                    reply_markup={"inline_keyboard": [[{"text": "Обновить ADM07", "callback_data": "status"}]]})
        except Exception:
            # Never log exception URLs: they can contain the bot token.
            print("Telegram polling or request failed; retrying", flush=True)
            time.sleep(5)

if __name__ == "__main__":
    main()
