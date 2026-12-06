# Telegram-монитор VCM (экспериментальная интеграция)

Текущий прототип предназначен для одного сервера. Метка ADM07 в bot.py пока фиксирована. Бот только читает состояния четырёх служб и версию VCM; команды управления VPN отсутствуют.

## Подготовка

На отдельном SSH-шлюзе создайте непривилегированную учётную запись для туннеля с авторизацией только по ключу. Ограничьте её через Match User: AuthenticationMethods publickey, PasswordAuthentication no, KbdInteractiveAuthentication no, AllowTcpForwarding local, PermitOpen api.telegram.org:443, PermitListen none, AllowStreamLocalForwarding no, AllowAgentForwarding no, X11Forwarding no, PermitTTY no, PermitTunnel no, MaxSessions 0. Проверьте sshd -t перед применением. Не закрывайте административную SSH-сессию до проверки доступа.

На сервере VCM настройте отдельную службу vcm-telegram-tunnel.service с SSH LocalForward 127.0.0.1:18443 api.telegram.org:443, BatchMode=yes, StrictHostKeyChecking=yes, ExitOnForwardFailure=yes, ServerAliveInterval=15, ServerAliveCountMax=3, Restart=always и RestartSec=5. Используйте проверенный ключ хоста шлюза и отдельный закрытый ключ. Не публикуйте реальные адреса, ключи или токены.

## Установка монитора

Предварительно должны существовать рабочий туннель, root-owned файлы /etc/vcm-telegram/token (токен BotFather) и /etc/vcm-telegram/admin.env (VCM_TELEGRAM_ADMIN_ID с числовым ID владельца), оба с правами 0600. Не передавайте токен в командной строке. Используйте отдельного бота для каждого независимого процесса getUpdates.

```sh
getent passwd vcm-monitor || useradd --system --user-group --no-create-home --shell /usr/sbin/nologin vcm-monitor
runuser -u vcm-monitor -- systemctl is-active vpn-panel.service vpn-cascade.service vpn-cascade-guard.service vpn-failover.service
install -d -m 755 /opt/vcm-telegram
install -m 644 bot.py /opt/vcm-telegram/bot.py
install -m 644 vcm-telegram.service /etc/systemd/system/vcm-telegram.service
systemd-analyze verify /etc/systemd/system/vcm-telegram.service
systemctl daemon-reload
systemctl start vcm-telegram.service
```

Выполняйте команды из каталога telegram_bot от root; при ошибке остановитесь. Не предоставляйте пользователю vcm-monitor sudo. DynamicUser заменён постоянной системной учётной записью из-за наблюдавшейся ошибки доступа к D-Bus.

## Проверка

- Проверить TLS через туннель: curl -I --connect-to api.telegram.org:443:127.0.0.1:18443 https://api.telegram.org
- Проверить /start, /status и кнопку обновления с разрешённого аккаунта.
- Проверить отсутствие ответа на /start с другого аккаунта.
- Сверить состояния с systemctl is-active.
- После успешных проверок включить systemctl enable vcm-telegram.service vcm-telegram-tunnel.service.
- Проверить восстановление после перезапуска туннеля и после плановой перезагрузки. Эти сценарии требуют отдельной проверки.

Для отключения монитора: systemctl disable --now vcm-telegram.service. Это не останавливает VPN. Туннель можно отключить отдельно, если он больше не используется.

Документ описывает ручную установку прототипа, а не готовый универсальный установщик. Не включайте секреты в Git.


## Интеграция с VCM Registry API

Бот использует credential `registry-bot-api-key`, загружаемый systemd из
`/etc/vcm-telegram/registry-bot-api-key`. Значение должно совпадать с
`VCM_BOT_API_KEY` в Yandex Cloud Lockbox. Не храните его в Git.

Поддерживаются:
- `/start` — инструкция по привязке;
- `/start CODE` — активация приглашения через Registry API;
- `/servers` — список серверов, доступных Telegram ID;
- `/status` — прежний мониторинг только для администратора.

Registry API вызывается по HTTPS. Ключ передаётся в заголовке `X-API-Key`.
Административные операции создания приглашений и отзыва доступа намеренно
не добавлены в этой версии: текущая Cloud Function требует для них
серверную авторизацию. Сначала API должен получить отдельную проверку
администратора через Bot API key и Telegram ID.


## Registry API integration — current branch

The bot sends POST JSON to the existing Yandex Cloud Function URL. The
request body includes `action` and `api_key`; this matches `parse_request()`
and `require_secret()` in the current Registry Function source.

Supported actions:
- `redeem_invitation`: `code`, `telegram_id`, optional `telegram_username`;
- `list_servers`: `telegram_id`;
- `create_invitation`: `cid`, `display_name`, `admin_telegram_id`;
- `revoke_access`: `cid`, target `telegram_id`, `admin_telegram_id`.

The first two actions already authenticate using `VCM_BOT_API_KEY`.
The latter two require the accompanying patch
`registry-api-admin-auth.patch` to be applied to the Yandex Function source,
and the environment variable `VCM_TELEGRAM_ADMIN_ID` set to the numeric
administrator Telegram ID. Do not deploy the bot's administrative commands
before this API change is deployed.

On ADM07, create the credential file
`/etc/vcm-telegram/registry-bot-api-key` containing the same value as
Yandex Lockbox `VCM_BOT_API_KEY`, with owner `root:vcm-monitor` and mode
`0640`. Keep all credentials out of Git.


## Deploying the Registry Function source

The complete Yandex Cloud Function source matching this bot is stored as
`telegram_bot/registry_index.py`. Copy its complete contents into the
`index.py` editor of the existing `vcm-registry-api` function and deploy
a new function version.

Add the environment variable `VCM_TELEGRAM_ADMIN_ID` with the numeric
administrator Telegram ID. Keep the existing Lockbox secrets
`VCM_REGISTRATION_KEY` and `VCM_BOT_API_KEY`; do not create replacements.

The updated Function keeps the existing routes and database operations.
For `create_invitation` and `revoke_access`, it now requires both the
existing `VCM_BOT_API_KEY` and matching `admin_telegram_id`. These actions
no longer require a per-server `server_key`.

On ADM07, provide the same `VCM_BOT_API_KEY` value to systemd as the
credential file `/etc/vcm-telegram/registry-bot-api-key`. The service unit
already declares this credential. Never commit actual secret values.
