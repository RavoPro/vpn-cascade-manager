set -Eeuo pipefail
cd /opt/vpn-panel

cp -a README.md "README.md.bak-$(date +%Y%m%d-%H%M%S)"

cat > README.md <<'EOF'
# VPN Cascade Manager by Ravo

**VPN Cascade Manager (VCM)** — система централизованного управления VPN-серверами, каскадной маршрутизацией, автоматическим переключением Failover и мониторингом на базе Amnezia.

## Возможности

- Управление VPN-серверами и конфигурациями.
- Каскадная маршрутизация VPN-трафика.
- Автоматическое переключение Failover.
- Мониторинг доступности серверов.
- Импорт, редактирование и управление конфигурациями.
- Автоматическое обнаружение сетевых параметров.
- Веб-интерфейс управления.
- История событий и операций.
- Резервное копирование конфигурации VPN Cascade Manager.
- Экспорт Docker-образов для автономного восстановления.

## Получить проект

**GitHub:**

https://github.com/RavoPro/vpn-cascade-manager

### Клонирование версии 1.2.0

```bash
git clone --branch v1.2.0 https://github.com/RavoPro/vpn-cascade-manager.git
cd vpn-cascade-manager
