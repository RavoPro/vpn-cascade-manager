#!/bin/bash
set -euo pipefail

source /etc/default/vpn-cascade
CLIENT_SUBNET="${VCM_AWG_CLIENT_SUBNET:?VCM_AWG_CLIENT_SUBNET is missing; rerun the installer}"
python3 - "$CLIENT_SUBNET" <<'PY'
import ipaddress,sys
network=ipaddress.ip_network(sys.argv[1], strict=False)
if network.version != 4 or network.prefixlen > 30:
    raise SystemExit("Invalid VCM_AWG_CLIENT_SUBNET")
PY

echo "=== CHECK FIREWALL ==="
systemctl is-active --quiet vpn-cascade-guard.service
nft list table inet vpn_cascade_guard >/dev/null

echo "=== START AMNEZIA-AWG2 ==="
docker start amnezia-awg2

for i in $(seq 1 30); do
    if docker exec amnezia-awg2 ip link show dev awg0 >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

docker exec amnezia-awg2 ip link show dev awg0 >/dev/null
ACTUAL_ADDR="$(docker exec amnezia-awg2 ip -o -4 addr show dev awg0 | awk '{for(i=1;i<=NF;i++) if($i=="inet"){print $(i+1);exit}}')"
ACTUAL_SUBNET="$(python3 - "$ACTUAL_ADDR" <<'PY'
import ipaddress,sys
print(ipaddress.ip_interface(sys.argv[1]).network)
PY
)"
[[ "$ACTUAL_SUBNET" == "$CLIENT_SUBNET" ]] || {
    echo "Configured client subnet $CLIENT_SUBNET differs from live awg0 subnet $ACTUAL_SUBNET; rerun the VCM installer." >&2
    exit 1
}

PID=$(docker inspect -f '{{.State.Pid}}' amnezia-awg2)

nsenter -t "$PID" -n sysctl -w \
    net.ipv4.ip_forward=1 \
    net.ipv4.conf.all.rp_filter=2 \
    net.ipv4.conf.default.rp_filter=2

docker exec -i amnezia-awg2 sh -s -- "$CLIENT_SUBNET" <<'ENTRY'
set -eu

CLIENT_SUBNET="$1"
TRANSIT=$(ip -o -4 addr show | awk '$4=="172.30.70.7/24" {sub(/@.*/, "", $2); print $2; exit}')
test -n "$TRANSIT"

echo "Transit interface: $TRANSIT"

# Remove the legacy fixed subnet exception when migrating from VCM <= 1.3.2.
if [ "$CLIENT_SUBNET" != "10.8.224.0/24" ]; then
    while iptables -t nat -D POSTROUTING -s 10.8.224.0/24 -o "$TRANSIT" -j ACCEPT 2>/dev/null; do :; done
fi

# Prevent NAT on transit network
iptables -t nat -C POSTROUTING -s "$CLIENT_SUBNET" -o "$TRANSIT" -j ACCEPT 2>/dev/null ||
iptables -t nat -I POSTROUTING 1 -s "$CLIENT_SUBNET" -o "$TRANSIT" -j ACCEPT

iptables -C FORWARD -i awg0 ! -o "$TRANSIT" \
    -j DROP 2>/dev/null ||
iptables -I FORWARD 1 -i awg0 ! -o "$TRANSIT" \
    -j DROP

ip6tables -C FORWARD -i awg0 -j DROP 2>/dev/null ||
ip6tables -I FORWARD 1 -i awg0 -j DROP

ip -4 route replace unreachable default \
    table 107 metric 32767

# Active exit is selected by Failover Manager
if ip -4 route show table 107 | grep -q '^default via '; then
    ip -4 route del default table 107 metric 10
fi

while ip -4 rule del pref 10700 2>/dev/null; do :; done

ip -4 rule add pref 10700 \
    iif awg0 from "$CLIENT_SUBNET" lookup 107

ip -4 route show table 107
ENTRY

echo "=== VPN CASCADE CONFIGURED ==="
