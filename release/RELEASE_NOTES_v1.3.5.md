# VPN Cascade Manager v1.3.5

## Исправление systemd и хранилища данных

- `vpn-panel.service` использует `StateDirectory` только для собственного каталога панели.
- `vcm-upload` и `vcm-transfer` используют обычные каталоги с группой `vcm-backup`; systemd не переносит их автоматически в `/var/lib/private`.
- Перед миграцией существующие каталоги резервируются.
- Старые символические ссылки на `/var/lib/private/vcm-upload` и `/var/lib/private/vcm-transfer` нормализуются с проверкой содержимого.
- Исходные приватные каталоги сохраняются в резервной копии; удаляются только пустые устаревшие приватные каталоги.
- Права доступа выставляются отдельно для загрузок и файлов передачи резервных копий.

## Исправление socket activation

- `vpn-import.service` явно привязан к `vpn-import.socket` через `Sockets=`.
- Socket-activated API не перезапускаются самостоятельно без нового handoff файлового дескриптора (`Restart=no`); повторная активация остаётся ответственностью socket unit.
- `vcm-backup.service` явно привязан к `vcm-backup.socket` через `Sockets=`.
- `vcm-backup.service` также использует `Restart=no`, исключая цикл рестартов без корректной socket activation.
- При ручном запуске службы systemd также поднимает соответствующий сокет и передаёт listening file descriptor в FD 3.
- Это устраняет запуск API без socket descriptor, который приводил к `OSError: [Errno 9] Bad file descriptor`.
- Сохраняется порядок обновления: остановка служб и сокетов, затем запуск сокетов и панели.

## Проверки перед публикацией

- `bash -n install-vcm.sh`.
- Python compile checks для `app.py` и `core/scripts`.
- Проверка корректности unit-файлов через `systemd-analyze verify` на Ubuntu 24.04.
- Проверка socket activation: запустить каждую службу вручную и убедиться, что её socket активен, а FD 3 доступен.
- Проверить создание, инспекцию и загрузку резервной копии.
- Проверить, что backup API принимает архивы версий 1.3.3, 1.3.4 и 1.3.5.
- Проверить импорт конфигурации.
- Проверить `vpn-panel.service`, `vpn-import.socket` и `vcm-backup.socket`.
- Проверить HTTP-ответ панели `127.0.0.1:8080`.
