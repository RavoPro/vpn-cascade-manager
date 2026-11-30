#!/bin/bash
set -euo pipefail

NAME="${1:?Server name required}"
source /etc/default/vpn-cascade
CLIENT_SUBNET="${VCM_AWG_CLIENT_SUBNET:?VCM_AWG_CLIENT_SUBNET is missing; rerun the installer}"

PARAMS=$(python3 - "$NAME" <<'REGISTRY'
import json
import os
import re
import sys
import ipaddress

name = sys.argv[1]

if not re.fullmatch(r"adm[0-9]{2,3}", name) or name == "adm07":
    raise ValueError("Invalid server name")

with open(os.environ.get("VPN_REGISTRY", "/etc/vpn-cascade/servers.json")) as f:
    config = json.load(f)[name]

source = ipaddress.IPv4Address(config["source"])
gateway = ipaddress.IPv4Address(config["gateway"])
table = int(config["route_table"])

if gateway not in ipaddress.IPv4Network("172.30.70.0/24"):
    raise ValueError("Invalid gateway")

if int(str(gateway).split(".")[-1]) in (0, 1, 7, 255):
    raise ValueError("Reserved gateway")

if not 100 <= table <= 250 or table == 107:
    raise ValueError("Invalid routing table")

print(source, gateway, table)
REGISTRY
)

read -r SOURCE GATEWAY TABLE <<< "$PARAMS"

if [ "${2:-}" = "--check" ]; then
    echo "Server: $NAME"
    echo "Source: $SOURCE"
    echo "Gateway: $GATEWAY"
    echo "Routing table: $TABLE"
    echo "CONFIGURATION CHECK: OK"
    exit 0
fi


systemctl is-active --quiet vpn-cascade-guard.service
nft list table inet vpn_cascade_guard >/dev/null

echo "=== START EXIT-${NAME} ==="
docker start exit-${NAME}

PID=$(docker inspect -f '{{.State.Pid}}' exit-${NAME})

nsenter -t "$PID" -n sysctl -w \
    net.ipv4.ip_forward=1 \
    net.ipv4.conf.all.rp_filter=2 \
    net.ipv4.conf.default.rp_filter=2

docker exec -i "exit-${NAME}" sh -s -- "$NAME" "$SOURCE" "$GATEWAY" "$TABLE" "$CLIENT_SUBNET" <<'EXIT'
set -eu
umask 077

NAME="$1"
SOURCE="$2"
GATEWAY="$3"
TABLE="$4"
CLIENT_SUBNET="$5"
PREF0=$((TABLE * 100))
PREF1=$((PREF0 + 1))

iptables -P FORWARD DROP
ip6tables -P FORWARD DROP

TRANSIT=$(ip -o -4 addr show | awk -v addr="$GATEWAY/24" '$4==addr {sub(/@.*/, "", $2); print $2; exit}')
test -n "$TRANSIT"

echo "Transit interface: $TRANSIT"

# Remove rules/routes left by VCM <= 1.3.2 if the client subnet has changed.
if [ "$CLIENT_SUBNET" != "10.8.224.0/24" ]; then
    ip -4 route del 10.8.224.0/24 via 172.30.70.7 dev "$TRANSIT" 2>/dev/null || true
    while iptables -D FORWARD -s 10.8.224.0/24 -i "$TRANSIT" -o awg-${NAME} -j ACCEPT 2>/dev/null; do :; done
    while iptables -D FORWARD -d 10.8.224.0/24 -i awg-${NAME} -o "$TRANSIT" -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null; do :; done
    while iptables -t nat -D POSTROUTING -s 10.8.224.0/24 -o awg-${NAME} -j MASQUERADE 2>/dev/null; do :; done
fi

if ! ip link show dev awg-${NAME} >/dev/null 2>&1; then
    tr -d '\r' < /run/${NAME}.conf | sed -E \
      -e '/^[[:space:]]*(DNS|Table)[[:space:]]*=/d' \
      -e '/^[[:space:]]*\[Interface\][[:space:]]*$/a Table = off' \
      > /run/awg-${NAME}.conf

    awg-quick up /run/awg-${NAME}.conf
fi

ip -4 route replace "$CLIENT_SUBNET" \
    via 172.30.70.7 dev "$TRANSIT"

ip -4 route replace unreachable default \
    table "$TABLE" metric 32767

ip -4 route replace default dev awg-${NAME} \
    table "$TABLE" metric 10

while ip -4 rule del pref $PREF0 2>/dev/null; do :; done

ip -4 rule add pref $PREF0 \
    iif "$TRANSIT" from "$CLIENT_SUBNET" lookup "$TABLE"

# Health Check routing
while ip -4 rule del pref $PREF1 2>/dev/null; do :; done
ip -4 rule add pref $PREF1 from ${SOURCE}/32 lookup "$TABLE"

iptables -C FORWARD -i "$TRANSIT" -j DROP 2>/dev/null ||
iptables -I FORWARD 1 -i "$TRANSIT" -j DROP

iptables -C FORWARD -s "$CLIENT_SUBNET" \
    -i "$TRANSIT" -o awg-${NAME} -j ACCEPT 2>/dev/null ||
iptables -I FORWARD 1 -s "$CLIENT_SUBNET" \
    -i "$TRANSIT" -o awg-${NAME} -j ACCEPT

iptables -C FORWARD -d "$CLIENT_SUBNET" \
    -i awg-${NAME} -o "$TRANSIT" \
    -m conntrack --ctstate RELATED,ESTABLISHED \
    -j ACCEPT 2>/dev/null ||
iptables -I FORWARD 1 -d "$CLIENT_SUBNET" \
    -i awg-${NAME} -o "$TRANSIT" \
    -m conntrack --ctstate RELATED,ESTABLISHED \
    -j ACCEPT

iptables -t nat -C POSTROUTING \
    -s "$CLIENT_SUBNET" -o awg-${NAME} \
    -j MASQUERADE 2>/dev/null ||
iptables -t nat -A POSTROUTING \
    -s "$CLIENT_SUBNET" -o awg-${NAME} \
    -j MASQUERADE

ip -4 route show table "$TABLE"
EXIT

