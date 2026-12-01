#!/usr/bin/env bash
set -Eeuo pipefail
IFS=$'\n\t'
VCM_VERSION="1.3.8"
REPO="RavoPro/vpn-cascade-manager"
MAIN="amnezia-awg2"
TRANSIT="vpn-transit"
WAN="vpn-exit-wan"
WORK="$(mktemp -d -t vcm-install.XXXXXXXX)"
BACKUP="/var/backups/vcm-install/$(date -u +%Y%m%d-%H%M%S)"
STAGE=0
TOTAL=6
GREEN='' CYAN='' RESET=''
if [[ -t 1 && "${TERM:-dumb}" != dumb && -z "${NO_COLOR:-}" ]]; then
 GREEN=
log(){
 if (( STAGE > 0 )); then
  printf '%s[VCM] Completed %s/%s (%s%%)%s\n' "$GREEN" "$STAGE" "$TOTAL" "$((STAGE * 100 / TOTAL))" "$RESET"
 fi
 STAGE=$((STAGE + 1))
 printf '\n[VCM] [%s/%s] %s\n' "$STAGE" "$TOTAL" "$*"
}
printf '\n=== VPN CASCADE MANAGER | v%s ===\n' "$VCM_VERSION"
die(){ printf '\n[VCM ERROR] %s\n' "$*" >&2; exit 1; }
trap 'rm -rf "$WORK"' EXIT
[[ "$EUID" -eq 0 ]] || die "Run as root using sudo."
[[ -r /etc/os-release ]] || die "Cannot identify OS."
. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]] || die "This installer currently supports Ubuntu 24.04 LTS only."
command -v apt-get >/dev/null || die "apt-get is required on Ubuntu."
if [[ -e /etc/vpn-cascade/config-save.pending.json ]] && systemctl is-active --quiet docker.service; then
 die "Pending configuration recovery journal exists while Docker is running. Resolve recovery before updating."
fi

export DEBIAN_FRONTEND=noninteractive
run_progress apt-get update -qq
run_progress apt-get install -y -qq ca-certificates curl python3-venv iproute2 nftables util-linux
for c in curl tar python3 docker systemctl ip nft nsenter install cp; do command -v "$c" >/dev/null || die "Missing command: $c"; done
systemctl is-active --quiet docker.service || die "Docker is not running. Install and configure Amnezia first."
docker inspect "$MAIN" >/dev/null 2>&1 || die "Container amnezia-awg2 not found. This installs VCM alongside an existing AmneziaWG server."
log "Download VCM $VCM_VERSION"
curl -fsSL "https://github.com/$REPO/archive/refs/tags/v$VCM_VERSION.tar.gz" -o "$WORK/src.tgz" ||
  die "Release v$VCM_VERSION is unavailable. No unverified main branch fallback is permitted."
mkdir "$WORK/src"
tar -xzf "$WORK/src.tgz" --strip-components=1 -C "$WORK/src"
SRC="$WORK/src"
[[ -f "$SRC/app.py" && -d "$SRC/core/scripts" && -d "$SRC/core/systemd" ]] || die "Release archive has an unexpected layout."

log "Check AmneziaWG"
docker start "$MAIN" >/dev/null
for n in $(seq 1 30); do docker exec "$MAIN" ip link show awg0 >/dev/null 2>&1 && break; sleep 1; done
docker exec "$MAIN" ip link show awg0 >/dev/null 2>&1 || die "Amnezia awg0 interface is unavailable."
AWG_ADDR="$(docker exec "$MAIN" ip -o -4 addr show dev awg0 | awk '{for(i=1;i<=NF;i++) if($i=="inet"){print $(i+1);exit}}')"
[[ -n "$AWG_ADDR" ]] || die "Cannot read awg0 IPv4 address."
AWG_SUBNET="$(python3 - "$AWG_ADDR" <<'PY'
import ipaddress,sys
interface=ipaddress.ip_interface(sys.argv[1])
if interface.version != 4 or interface.network.prefixlen > 30:
    raise SystemExit("Amnezia awg0 must have a usable IPv4 client subnet (/1 through /30)")
print(interface.network)
PY
)"

python3 - "$AWG_SUBNET" <<'PY'
import ipaddress,sys
client=ipaddress.ip_network(sys.argv[1], strict=False)
for reserved in (
    ipaddress.ip_network("172.30.70.0/24"),
    ipaddress.ip_network("172.30.71.0/24"),
):
    if client.overlaps(reserved):
        raise SystemExit(f"AmneziaWG client subnet {client} overlaps VCM cascade network {reserved}")
PY

UPLINK="${VCM_UPLINK_IFACE:-}"
if [[ -z "$UPLINK" ]]; then
  mapfile -t DEVS < <(ip -j -4 route show default | python3 -c 'import json,sys; print("\n".join(sorted({x["dev"] for x in json.load(sys.stdin) if x.get("dev")})))')
  [[ "${#DEVS[@]}" -eq 1 ]] || die "Cannot identify one IPv4 uplink. Set VCM_UPLINK_IFACE explicitly."
  UPLINK="${DEVS[0]}"
fi
[[ "$UPLINK" =~ ^[A-Za-z0-9_.:-]{1,15}$ ]] || die "Invalid uplink interface."
ip link show "$UPLINK" >/dev/null 2>&1 || die "Uplink interface does not exist: $UPLINK"

log "Check Docker and host subnet conflicts"
python3 - <<'PY'
import ipaddress,json,subprocess
wanted=[ipaddress.ip_network("172.30.70.0/24"),ipaddress.ip_network("172.30.71.0/24")]
occupied=[]
for i in json.loads(subprocess.check_output(["ip","-j","-4","addr"],text=True)):
 for a in i.get("addr_info",[]):
  if a.get("local"): occupied.append(ipaddress.ip_interface(f'{a["local"]}/{a["prefixlen"]}').network)
for r in json.loads(subprocess.check_output(["ip","-j","-4","route","show"],text=True)):
 if r.get("dst") and r["dst"]!="default":
  try: occupied.append(ipaddress.ip_network(r["dst"],strict=False))
  except ValueError: pass
for nid in subprocess.check_output(["docker","network","ls","-q"],text=True).split():
 n=json.loads(subprocess.check_output(["docker","network","inspect",nid],text=True))[0]
 for x in n.get("IPAM",{}).get("Config") or []:
  if x.get("Subnet"): occupied.append(ipaddress.ip_network(x["Subnet"],strict=False))
for w in wanted:
 for o in occupied:
  if w.overlaps(o) and o!=w: raise SystemExit(f"Subnet overlap: {w} conflicts with {o}")
PY

ensure_network(){
 local name="$1" subnet="$2" internal="$3"
 if docker network inspect "$name" >/dev/null 2>&1; then
  python3 - "$name" "$subnet" "$internal" <<'PY'
import json,subprocess,sys
name,subnet,internal=sys.argv[1:]
n=json.loads(subprocess.check_output(["docker","network","inspect",name],text=True))[0]
actual={x.get("Subnet") for x in (n.get("IPAM",{}).get("Config") or [])}
if subnet not in actual: raise SystemExit(f"{name} exists with unexpected subnet: {actual}")
if bool(n.get("Internal")) != (internal=="true"): raise SystemExit(f"{name} has unexpected Internal setting")
PY
 else
  if [[ "$internal" == true ]]; then docker network create --driver bridge --internal --subnet "$subnet" "$name" >/dev/null
  else docker network create --driver bridge --subnet "$subnet" --opt com.docker.network.bridge.name=vpn-exit-wan "$name" >/dev/null
  fi
 fi
}
ensure_network "$TRANSIT" "172.30.70.0/24" true
ensure_network "$WAN" "172.30.71.0/24" false
CURRENT_IP="$(docker inspect "$MAIN" --format '{{with index .NetworkSettings.Networks "vpn-transit"}}{{.IPAddress}}{{end}}')"
if [[ -z "$CURRENT_IP" ]]; then docker network connect --ip 172.30.70.7 "$TRANSIT" "$MAIN"
elif [[ "$CURRENT_IP" != 172.30.70.7 ]]; then die "Amnezia is attached to vpn-transit at unexpected address $CURRENT_IP"
fi
docker exec "$MAIN" ip -o -4 addr show | grep -F '172.30.70.7/24' >/dev/null || die "Transit address 172.30.70.7/24 not visible in Amnezia container."

log "Back up existing VCM files"
mkdir -p "$BACKUP" /var/backups/vcm-install
chmod 0700 /var/backups/vcm-install "$BACKUP"
for p in /opt/vpn-panel /etc/vpn-cascade /root/vpn-exits /etc/default/vpn-cascade; do
 [[ -e "$p" ]] && cp -a --parents "$p" "$BACKUP/"
done

# Preserve panel state through systemd's /var/lib/vpn-panel symlink.
# Dereference the link so the actual state files are included in rollback data.
if [[ -d /var/lib/vpn-panel ]]; then
 cp -aL --parents /var/lib/vpn-panel "$BACKUP/"
fi

# Preserve upload/transfer staging data before normalizing legacy systemd-managed paths.
for p in /var/lib/vcm-upload /var/lib/vcm-transfer; do
 [[ -e "$p" ]] && cp -aL --parents "$p" "$BACKUP/"
done

# Preserve installed VPN/VCM unit files as well as their drop-ins.
for p in /etc/systemd/system/vpn-*.service \
         /etc/systemd/system/vpn-*.socket \
         /etc/systemd/system/vcm-*.service \
         /etc/systemd/system/vcm-*.socket; do
 [[ -f "$p" ]] && cp -a --parents "$p" "$BACKUP/"
done

# Preserve existing VPN/VCM systemd drop-ins before installing new ones.
for p in /etc/systemd/system/vpn-*.service.d \
         /etc/systemd/system/vpn-*.socket.d \
         /etc/systemd/system/vcm-*.service.d \
         /etc/systemd/system/vcm-*.socket.d \
         /etc/systemd/system/docker.service.d; do
 [[ -e "$p" ]] && cp -a --parents "$p" "$BACKUP/"
done
mkdir -p "$BACKUP/usr/local/sbin"
find /usr/local/sbin -maxdepth 1 -type f \( -name 'vpn-*' -o -name 'vcm-*' -o -name 'vcm_*.py' \) -exec cp -a -t "$BACKUP/usr/local/sbin" {} + || true

getent group vpn-import >/dev/null || groupadd --system vpn-import
getent group vcm-backup >/dev/null || groupadd --system vcm-backup
install -d -m 0755 /opt/vpn-panel /usr/local/sbin
install -d -m 0700 /etc/vpn-cascade /root/vpn-exits

# Stop consumers before changing their state paths or socket activation.
systemctl stop vpn-panel.service || true
systemctl stop vpn-import.socket vcm-backup.socket || true
systemctl stop vpn-import.service vcm-backup.service || true

normalize_vcm_state_dir() {
  local name="$1" dir_mode="$2" file_mode="$3"
  local path="/var/lib/$name" private="/var/lib/private/$name"
  local resolved tmp

  if [[ -L "$path" ]]; then
    resolved="$(readlink -f -- "$path")" || die "Cannot resolve legacy state path: $path"
    [[ "$resolved" == "$private" && -d "$resolved" ]] ||
      die "Unexpected state-directory symlink: $path -> $resolved"

    tmp="$(mktemp -d "/var/lib/.${name}.migration.XXXXXX")"
    cp -a "$resolved/." "$tmp/"
    chown -R root:vcm-backup "$tmp"
    find "$tmp" -type d -exec chmod "$dir_mode" {} +
    find "$tmp" -type f -exec chmod "$file_mode" {} +
    diff -qr "$resolved" "$tmp" >/dev/null ||
      die "State-directory migration verification failed: $name"

    # Verify the installer backup before removing the obsolete private copy.
    [[ -d "$BACKUP/var/lib/$name" ]] ||
      die "State-directory backup is missing: $name"
    diff -qr "$resolved" "$BACKUP/var/lib/$name" >/dev/null ||
      die "State-directory backup verification failed: $name"

    rm -rf -- "$resolved"
    rm -- "$path"
    mv "$tmp" "$path"
  elif [[ -e "$path" ]]; then
    [[ -d "$path" ]] || die "State path is not a directory: $path"
    chown root:vcm-backup "$path"
    find "$path" -type d -exec chown root:vcm-backup {} + -exec chmod "$dir_mode" {} +
    find "$path" -type f -exec chown root:vcm-backup {} + -exec chmod "$file_mode" {} +
  else
    install -d -o root -g vcm-backup -m "$dir_mode" "$path"
  fi

  # Remove only an empty obsolete private directory; never delete user data.
  if [[ -d "$private" ]] && [[ -z "$(find "$private" -mindepth 1 -print -quit)" ]]; then
    rmdir "$private"
  fi
}

# Persistent staging directories are ordinary group-managed paths, not DynamicUser StateDirectory entries.
normalize_vcm_state_dir vcm-upload 2770 0660
normalize_vcm_state_dir vcm-transfer 2750 0640
install -d -m 0750 /var/log/vpn-cascade-history
touch /var/log/vpn-cascade-history/history.lock
chmod 0660 /var/log/vpn-cascade-history/history.lock
if [[ ! -e /etc/vpn-cascade/servers.json ]]; then printf '{}\n' > /etc/vpn-cascade/servers.json; fi
python3 -c 'import json; d=json.load(open("/etc/vpn-cascade/servers.json")); assert isinstance(d,dict)'
chmod 0600 /etc/vpn-cascade/servers.json
chown -R root:root /etc/vpn-cascade /root/vpn-exits
printf 'VCM_UPLINK_IFACE=%s\nVCM_AWG_CLIENT_SUBNET=%s\n' "$UPLINK" "$AWG_SUBNET" > /etc/default/vpn-cascade
chmod 0644 /etc/default/vpn-cascade


log "Install application and services"
find /opt/vpn-panel -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
cp -a "$SRC/." /opt/vpn-panel/
find /opt/vpn-panel -type d \( -name .git -o -name __pycache__ \) -prune -exec rm -rf {} +
find /opt/vpn-panel -type f -name '*.pyc' -delete
for f in "$SRC"/core/scripts/*; do [[ -f "$f" ]] && install -m 0755 "$f" "/usr/local/sbin/$(basename "$f")"; done
# Install top-level core unit files only; overrides are installed into
# their corresponding unit drop-in directories below.
find "$SRC/core/systemd" -mindepth 1 -maxdepth 1 -type f \
  -exec install -m 0644 {} /etc/systemd/system/ \;

# Install core systemd overrides at /etc/systemd/system/<unit>.d/.
if [[ -d "$SRC/core/systemd/overrides" ]]; then
  while IFS= read -r -d '' dropin; do
    relative="${dropin#"$SRC/core/systemd/overrides/"}"
    target="/etc/systemd/system/$relative"
    install -d -m 0755 "$(dirname "$target")"
    install -m 0644 "$dropin" "$target"
  done < <(find "$SRC/core/systemd/overrides" -type f -print0)
fi

# Install deployment units and their correctly named drop-in directories.
[[ ! -d "$SRC/deploy/systemd" ]] ||
  cp -a "$SRC/deploy/systemd/." /etc/systemd/system/
python3 -m venv /opt/vpn-panel/venv
run_progress /opt/vpn-panel/venv/bin/pip install --disable-pip-version-check --no-cache-dir -r /opt/vpn-panel/requirements.txt
chown -R root:root /opt/vpn-panel

# Load the newly installed unit files before invoking the recovery unit.
systemctl daemon-reload

systemctl start vpn-config-recovery.service || die "Configuration recovery service failed."

printf 'net.ipv4.ip_forward=1\n' > /etc/sysctl.d/90-vpn-cascade.conf
sysctl -w net.ipv4.ip_forward=1 >/dev/null
VCM_UPLINK_IFACE="$UPLINK" python3 /usr/local/sbin/vpn-guard.py /etc/vpn-cascade/servers.json > "$WORK/guard.nft"
nft -c -f "$WORK/guard.nft"
install -o root -g root -m 0600 "$WORK/guard.nft" /etc/vpn-cascade/guard.nft
nft -f /etc/vpn-cascade/guard.nft
systemctl enable vpn-cascade-guard.service vpn-cascade.service vpn-failover.service vpn-import.socket vpn-panel.service vcm-backup.socket >/dev/null
systemctl restart vpn-cascade-guard.service
systemctl restart vpn-cascade.service

mapfile -t EXITS < <(python3 - <<'PY'
import json,re
for n in json.load(open("/etc/vpn-cascade/servers.json")):
 if re.fullmatch(r"adm[0-9]{2,3}",n) and n!="adm07": print(n)
PY
)
for n in "${EXITS[@]}"; do systemctl enable "vpn-exit@$n.service" >/dev/null; systemctl restart "vpn-exit@$n.service"; done
systemctl restart vpn-failover.service
# Socket-activated helpers must be stopped before their sockets are reopened.
systemctl stop vpn-import.socket vcm-backup.socket || true
systemctl stop vpn-import.service vcm-backup.service || true
systemctl start vpn-import.socket vcm-backup.socket
systemctl restart vpn-panel.service

for u in vpn-cascade-guard.service vpn-cascade.service vpn-failover.service vpn-import.socket vpn-panel.service vcm-backup.socket; do
 systemctl is-active --quiet "$u" || { systemctl --no-pager --full status "$u" || true; die "Service failed: $u"; }
done

log "Verify panel HTTP availability"
for attempt in $(seq 1 15); do
 if curl -fsS --max-time 3 -o /dev/null http://127.0.0.1:8080/; then break; fi
 sleep 1
done
curl -fsS --max-time 5 -o /dev/null http://127.0.0.1:8080/ || die "Panel HTTP health check failed."
printf '[VCM] Completed %s/%s (100%%)\n' "$TOTAL" "$TOTAL"

printf '\nVPN CASCADE MANAGER %s INSTALLED/UPDATED\n' "$VCM_VERSION"
printf 'Uplink: %s\nClient subnet: %s\nBackup: %s\n' "$UPLINK" "$AWG_SUBNET" "$BACKUP"
printf 'Panel: 127.0.0.1:8080 (reverse proxy must forward Host: 127.0.0.1:8080)\n'
printf 'Amnezia itself, domain and reverse-proxy configuration are not installed or changed.\n'
\e[32m'; CYAN=
log(){
 if (( STAGE > 0 )); then
  printf '[VCM] Completed %s/%s (%s%%)\n' "$STAGE" "$TOTAL" "$((STAGE * 100 / TOTAL))"
 fi
 STAGE=$((STAGE + 1))
 printf '\n[VCM] [%s/%s] %s\n' "$STAGE" "$TOTAL" "$*"
}
printf '\n=== VPN CASCADE MANAGER | v%s ===\n' "$VCM_VERSION"
die(){ printf '\n[VCM ERROR] %s\n' "$*" >&2; exit 1; }
trap 'rm -rf "$WORK"' EXIT
[[ "$EUID" -eq 0 ]] || die "Run as root using sudo."
[[ -r /etc/os-release ]] || die "Cannot identify OS."
. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]] || die "This installer currently supports Ubuntu 24.04 LTS only."
command -v apt-get >/dev/null || die "apt-get is required on Ubuntu."
if [[ -e /etc/vpn-cascade/config-save.pending.json ]] && systemctl is-active --quiet docker.service; then
 die "Pending configuration recovery journal exists while Docker is running. Resolve recovery before updating."
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq ca-certificates curl python3-venv iproute2 nftables util-linux
for c in curl tar python3 docker systemctl ip nft nsenter install cp; do command -v "$c" >/dev/null || die "Missing command: $c"; done
systemctl is-active --quiet docker.service || die "Docker is not running. Install and configure Amnezia first."
docker inspect "$MAIN" >/dev/null 2>&1 || die "Container amnezia-awg2 not found. This installs VCM alongside an existing AmneziaWG server."
log "Download VCM $VCM_VERSION"
curl -fsSL "https://github.com/$REPO/archive/refs/tags/v$VCM_VERSION.tar.gz" -o "$WORK/src.tgz" ||
  die "Release v$VCM_VERSION is unavailable. No unverified main branch fallback is permitted."
mkdir "$WORK/src"
tar -xzf "$WORK/src.tgz" --strip-components=1 -C "$WORK/src"
SRC="$WORK/src"
[[ -f "$SRC/app.py" && -d "$SRC/core/scripts" && -d "$SRC/core/systemd" ]] || die "Release archive has an unexpected layout."

log "Check AmneziaWG"
docker start "$MAIN" >/dev/null
for n in $(seq 1 30); do docker exec "$MAIN" ip link show awg0 >/dev/null 2>&1 && break; sleep 1; done
docker exec "$MAIN" ip link show awg0 >/dev/null 2>&1 || die "Amnezia awg0 interface is unavailable."
AWG_ADDR="$(docker exec "$MAIN" ip -o -4 addr show dev awg0 | awk '{for(i=1;i<=NF;i++) if($i=="inet"){print $(i+1);exit}}')"
[[ -n "$AWG_ADDR" ]] || die "Cannot read awg0 IPv4 address."
AWG_SUBNET="$(python3 - "$AWG_ADDR" <<'PY'
import ipaddress,sys
interface=ipaddress.ip_interface(sys.argv[1])
if interface.version != 4 or interface.network.prefixlen > 30:
    raise SystemExit("Amnezia awg0 must have a usable IPv4 client subnet (/1 through /30)")
print(interface.network)
PY
)"

python3 - "$AWG_SUBNET" <<'PY'
import ipaddress,sys
client=ipaddress.ip_network(sys.argv[1], strict=False)
for reserved in (
    ipaddress.ip_network("172.30.70.0/24"),
    ipaddress.ip_network("172.30.71.0/24"),
):
    if client.overlaps(reserved):
        raise SystemExit(f"AmneziaWG client subnet {client} overlaps VCM cascade network {reserved}")
PY

UPLINK="${VCM_UPLINK_IFACE:-}"
if [[ -z "$UPLINK" ]]; then
  mapfile -t DEVS < <(ip -j -4 route show default | python3 -c 'import json,sys; print("\n".join(sorted({x["dev"] for x in json.load(sys.stdin) if x.get("dev")})))')
  [[ "${#DEVS[@]}" -eq 1 ]] || die "Cannot identify one IPv4 uplink. Set VCM_UPLINK_IFACE explicitly."
  UPLINK="${DEVS[0]}"
fi
[[ "$UPLINK" =~ ^[A-Za-z0-9_.:-]{1,15}$ ]] || die "Invalid uplink interface."
ip link show "$UPLINK" >/dev/null 2>&1 || die "Uplink interface does not exist: $UPLINK"

log "Check Docker and host subnet conflicts"
python3 - <<'PY'
import ipaddress,json,subprocess
wanted=[ipaddress.ip_network("172.30.70.0/24"),ipaddress.ip_network("172.30.71.0/24")]
occupied=[]
for i in json.loads(subprocess.check_output(["ip","-j","-4","addr"],text=True)):
 for a in i.get("addr_info",[]):
  if a.get("local"): occupied.append(ipaddress.ip_interface(f'{a["local"]}/{a["prefixlen"]}').network)
for r in json.loads(subprocess.check_output(["ip","-j","-4","route","show"],text=True)):
 if r.get("dst") and r["dst"]!="default":
  try: occupied.append(ipaddress.ip_network(r["dst"],strict=False))
  except ValueError: pass
for nid in subprocess.check_output(["docker","network","ls","-q"],text=True).split():
 n=json.loads(subprocess.check_output(["docker","network","inspect",nid],text=True))[0]
 for x in n.get("IPAM",{}).get("Config") or []:
  if x.get("Subnet"): occupied.append(ipaddress.ip_network(x["Subnet"],strict=False))
for w in wanted:
 for o in occupied:
  if w.overlaps(o) and o!=w: raise SystemExit(f"Subnet overlap: {w} conflicts with {o}")
PY

ensure_network(){
 local name="$1" subnet="$2" internal="$3"
 if docker network inspect "$name" >/dev/null 2>&1; then
  python3 - "$name" "$subnet" "$internal" <<'PY'
import json,subprocess,sys
name,subnet,internal=sys.argv[1:]
n=json.loads(subprocess.check_output(["docker","network","inspect",name],text=True))[0]
actual={x.get("Subnet") for x in (n.get("IPAM",{}).get("Config") or [])}
if subnet not in actual: raise SystemExit(f"{name} exists with unexpected subnet: {actual}")
if bool(n.get("Internal")) != (internal=="true"): raise SystemExit(f"{name} has unexpected Internal setting")
PY
 else
  if [[ "$internal" == true ]]; then docker network create --driver bridge --internal --subnet "$subnet" "$name" >/dev/null
  else docker network create --driver bridge --subnet "$subnet" --opt com.docker.network.bridge.name=vpn-exit-wan "$name" >/dev/null
  fi
 fi
}
ensure_network "$TRANSIT" "172.30.70.0/24" true
ensure_network "$WAN" "172.30.71.0/24" false
CURRENT_IP="$(docker inspect "$MAIN" --format '{{with index .NetworkSettings.Networks "vpn-transit"}}{{.IPAddress}}{{end}}')"
if [[ -z "$CURRENT_IP" ]]; then docker network connect --ip 172.30.70.7 "$TRANSIT" "$MAIN"
elif [[ "$CURRENT_IP" != 172.30.70.7 ]]; then die "Amnezia is attached to vpn-transit at unexpected address $CURRENT_IP"
fi
docker exec "$MAIN" ip -o -4 addr show | grep -F '172.30.70.7/24' >/dev/null || die "Transit address 172.30.70.7/24 not visible in Amnezia container."

log "Back up existing VCM files"
mkdir -p "$BACKUP" /var/backups/vcm-install
chmod 0700 /var/backups/vcm-install "$BACKUP"
for p in /opt/vpn-panel /etc/vpn-cascade /root/vpn-exits /etc/default/vpn-cascade; do
 [[ -e "$p" ]] && cp -a --parents "$p" "$BACKUP/"
done

# Preserve panel state through systemd's /var/lib/vpn-panel symlink.
# Dereference the link so the actual state files are included in rollback data.
if [[ -d /var/lib/vpn-panel ]]; then
 cp -aL --parents /var/lib/vpn-panel "$BACKUP/"
fi

# Preserve upload/transfer staging data before normalizing legacy systemd-managed paths.
for p in /var/lib/vcm-upload /var/lib/vcm-transfer; do
 [[ -e "$p" ]] && cp -aL --parents "$p" "$BACKUP/"
done

# Preserve installed VPN/VCM unit files as well as their drop-ins.
for p in /etc/systemd/system/vpn-*.service \
         /etc/systemd/system/vpn-*.socket \
         /etc/systemd/system/vcm-*.service \
         /etc/systemd/system/vcm-*.socket; do
 [[ -f "$p" ]] && cp -a --parents "$p" "$BACKUP/"
done

# Preserve existing VPN/VCM systemd drop-ins before installing new ones.
for p in /etc/systemd/system/vpn-*.service.d \
         /etc/systemd/system/vpn-*.socket.d \
         /etc/systemd/system/vcm-*.service.d \
         /etc/systemd/system/vcm-*.socket.d \
         /etc/systemd/system/docker.service.d; do
 [[ -e "$p" ]] && cp -a --parents "$p" "$BACKUP/"
done
mkdir -p "$BACKUP/usr/local/sbin"
find /usr/local/sbin -maxdepth 1 -type f \( -name 'vpn-*' -o -name 'vcm-*' -o -name 'vcm_*.py' \) -exec cp -a -t "$BACKUP/usr/local/sbin" {} + || true

getent group vpn-import >/dev/null || groupadd --system vpn-import
getent group vcm-backup >/dev/null || groupadd --system vcm-backup
install -d -m 0755 /opt/vpn-panel /usr/local/sbin
install -d -m 0700 /etc/vpn-cascade /root/vpn-exits

# Stop consumers before changing their state paths or socket activation.
systemctl stop vpn-panel.service || true
systemctl stop vpn-import.socket vcm-backup.socket || true
systemctl stop vpn-import.service vcm-backup.service || true

normalize_vcm_state_dir() {
  local name="$1" dir_mode="$2" file_mode="$3"
  local path="/var/lib/$name" private="/var/lib/private/$name"
  local resolved tmp

  if [[ -L "$path" ]]; then
    resolved="$(readlink -f -- "$path")" || die "Cannot resolve legacy state path: $path"
    [[ "$resolved" == "$private" && -d "$resolved" ]] ||
      die "Unexpected state-directory symlink: $path -> $resolved"

    tmp="$(mktemp -d "/var/lib/.${name}.migration.XXXXXX")"
    cp -a "$resolved/." "$tmp/"
    chown -R root:vcm-backup "$tmp"
    find "$tmp" -type d -exec chmod "$dir_mode" {} +
    find "$tmp" -type f -exec chmod "$file_mode" {} +
    diff -qr "$resolved" "$tmp" >/dev/null ||
      die "State-directory migration verification failed: $name"

    # Verify the installer backup before removing the obsolete private copy.
    [[ -d "$BACKUP/var/lib/$name" ]] ||
      die "State-directory backup is missing: $name"
    diff -qr "$resolved" "$BACKUP/var/lib/$name" >/dev/null ||
      die "State-directory backup verification failed: $name"

    rm -rf -- "$resolved"
    rm -- "$path"
    mv "$tmp" "$path"
  elif [[ -e "$path" ]]; then
    [[ -d "$path" ]] || die "State path is not a directory: $path"
    chown root:vcm-backup "$path"
    find "$path" -type d -exec chown root:vcm-backup {} + -exec chmod "$dir_mode" {} +
    find "$path" -type f -exec chown root:vcm-backup {} + -exec chmod "$file_mode" {} +
  else
    install -d -o root -g vcm-backup -m "$dir_mode" "$path"
  fi

  # Remove only an empty obsolete private directory; never delete user data.
  if [[ -d "$private" ]] && [[ -z "$(find "$private" -mindepth 1 -print -quit)" ]]; then
    rmdir "$private"
  fi
}

# Persistent staging directories are ordinary group-managed paths, not DynamicUser StateDirectory entries.
normalize_vcm_state_dir vcm-upload 2770 0660
normalize_vcm_state_dir vcm-transfer 2750 0640
install -d -m 0750 /var/log/vpn-cascade-history
touch /var/log/vpn-cascade-history/history.lock
chmod 0660 /var/log/vpn-cascade-history/history.lock
if [[ ! -e /etc/vpn-cascade/servers.json ]]; then printf '{}\n' > /etc/vpn-cascade/servers.json; fi
python3 -c 'import json; d=json.load(open("/etc/vpn-cascade/servers.json")); assert isinstance(d,dict)'
chmod 0600 /etc/vpn-cascade/servers.json
chown -R root:root /etc/vpn-cascade /root/vpn-exits
printf 'VCM_UPLINK_IFACE=%s\nVCM_AWG_CLIENT_SUBNET=%s\n' "$UPLINK" "$AWG_SUBNET" > /etc/default/vpn-cascade
chmod 0644 /etc/default/vpn-cascade


log "Install application and services"
find /opt/vpn-panel -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
cp -a "$SRC/." /opt/vpn-panel/
find /opt/vpn-panel -type d \( -name .git -o -name __pycache__ \) -prune -exec rm -rf {} +
find /opt/vpn-panel -type f -name '*.pyc' -delete
for f in "$SRC"/core/scripts/*; do [[ -f "$f" ]] && install -m 0755 "$f" "/usr/local/sbin/$(basename "$f")"; done
# Install top-level core unit files only; overrides are installed into
# their corresponding unit drop-in directories below.
find "$SRC/core/systemd" -mindepth 1 -maxdepth 1 -type f \
  -exec install -m 0644 {} /etc/systemd/system/ \;

# Install core systemd overrides at /etc/systemd/system/<unit>.d/.
if [[ -d "$SRC/core/systemd/overrides" ]]; then
  while IFS= read -r -d '' dropin; do
    relative="${dropin#"$SRC/core/systemd/overrides/"}"
    target="/etc/systemd/system/$relative"
    install -d -m 0755 "$(dirname "$target")"
    install -m 0644 "$dropin" "$target"
  done < <(find "$SRC/core/systemd/overrides" -type f -print0)
fi

# Install deployment units and their correctly named drop-in directories.
[[ ! -d "$SRC/deploy/systemd" ]] ||
  cp -a "$SRC/deploy/systemd/." /etc/systemd/system/
python3 -m venv /opt/vpn-panel/venv
/opt/vpn-panel/venv/bin/pip install --disable-pip-version-check --no-cache-dir -r /opt/vpn-panel/requirements.txt
chown -R root:root /opt/vpn-panel

# Load the newly installed unit files before invoking the recovery unit.
systemctl daemon-reload

systemctl start vpn-config-recovery.service || die "Configuration recovery service failed."

printf 'net.ipv4.ip_forward=1\n' > /etc/sysctl.d/90-vpn-cascade.conf
sysctl -w net.ipv4.ip_forward=1 >/dev/null
VCM_UPLINK_IFACE="$UPLINK" python3 /usr/local/sbin/vpn-guard.py /etc/vpn-cascade/servers.json > "$WORK/guard.nft"
nft -c -f "$WORK/guard.nft"
install -o root -g root -m 0600 "$WORK/guard.nft" /etc/vpn-cascade/guard.nft
nft -f /etc/vpn-cascade/guard.nft
systemctl enable vpn-cascade-guard.service vpn-cascade.service vpn-failover.service vpn-import.socket vpn-panel.service vcm-backup.socket >/dev/null
systemctl restart vpn-cascade-guard.service
systemctl restart vpn-cascade.service

mapfile -t EXITS < <(python3 - <<'PY'
import json,re
for n in json.load(open("/etc/vpn-cascade/servers.json")):
 if re.fullmatch(r"adm[0-9]{2,3}",n) and n!="adm07": print(n)
PY
)
for n in "${EXITS[@]}"; do systemctl enable "vpn-exit@$n.service" >/dev/null; systemctl restart "vpn-exit@$n.service"; done
systemctl restart vpn-failover.service
# Socket-activated helpers must be stopped before their sockets are reopened.
systemctl stop vpn-import.socket vcm-backup.socket || true
systemctl stop vpn-import.service vcm-backup.service || true
systemctl start vpn-import.socket vcm-backup.socket
systemctl restart vpn-panel.service

for u in vpn-cascade-guard.service vpn-cascade.service vpn-failover.service vpn-import.socket vpn-panel.service vcm-backup.socket; do
 systemctl is-active --quiet "$u" || { systemctl --no-pager --full status "$u" || true; die "Service failed: $u"; }
done

for attempt in $(seq 1 15); do
 if curl -fsS --max-time 3 -o /dev/null http://127.0.0.1:8080/; then break; fi
 sleep 1
done
curl -fsS --max-time 5 -o /dev/null http://127.0.0.1:8080/ || die "Panel HTTP health check failed."
printf '[VCM] Completed %s/%s (100%%)\n' "$TOTAL" "$TOTAL"

printf '\nVPN CASCADE MANAGER %s INSTALLED/UPDATED\n' "$VCM_VERSION"
printf 'Uplink: %s\nClient subnet: %s\nBackup: %s\n' "$UPLINK" "$AWG_SUBNET" "$BACKUP"
printf 'Panel: 127.0.0.1:8080 (reverse proxy must forward Host: 127.0.0.1:8080)\n'
printf 'Amnezia itself, domain and reverse-proxy configuration are not installed or changed.\n'
\e[36m'; RESET=
log(){
 if (( STAGE > 0 )); then
  printf '[VCM] Completed %s/%s (%s%%)\n' "$STAGE" "$TOTAL" "$((STAGE * 100 / TOTAL))"
 fi
 STAGE=$((STAGE + 1))
 printf '\n[VCM] [%s/%s] %s\n' "$STAGE" "$TOTAL" "$*"
}
printf '\n=== VPN CASCADE MANAGER | v%s ===\n' "$VCM_VERSION"
die(){ printf '\n[VCM ERROR] %s\n' "$*" >&2; exit 1; }
trap 'rm -rf "$WORK"' EXIT
[[ "$EUID" -eq 0 ]] || die "Run as root using sudo."
[[ -r /etc/os-release ]] || die "Cannot identify OS."
. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]] || die "This installer currently supports Ubuntu 24.04 LTS only."
command -v apt-get >/dev/null || die "apt-get is required on Ubuntu."
if [[ -e /etc/vpn-cascade/config-save.pending.json ]] && systemctl is-active --quiet docker.service; then
 die "Pending configuration recovery journal exists while Docker is running. Resolve recovery before updating."
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq ca-certificates curl python3-venv iproute2 nftables util-linux
for c in curl tar python3 docker systemctl ip nft nsenter install cp; do command -v "$c" >/dev/null || die "Missing command: $c"; done
systemctl is-active --quiet docker.service || die "Docker is not running. Install and configure Amnezia first."
docker inspect "$MAIN" >/dev/null 2>&1 || die "Container amnezia-awg2 not found. This installs VCM alongside an existing AmneziaWG server."
log "Download VCM $VCM_VERSION"
curl -fsSL "https://github.com/$REPO/archive/refs/tags/v$VCM_VERSION.tar.gz" -o "$WORK/src.tgz" ||
  die "Release v$VCM_VERSION is unavailable. No unverified main branch fallback is permitted."
mkdir "$WORK/src"
tar -xzf "$WORK/src.tgz" --strip-components=1 -C "$WORK/src"
SRC="$WORK/src"
[[ -f "$SRC/app.py" && -d "$SRC/core/scripts" && -d "$SRC/core/systemd" ]] || die "Release archive has an unexpected layout."

log "Check AmneziaWG"
docker start "$MAIN" >/dev/null
for n in $(seq 1 30); do docker exec "$MAIN" ip link show awg0 >/dev/null 2>&1 && break; sleep 1; done
docker exec "$MAIN" ip link show awg0 >/dev/null 2>&1 || die "Amnezia awg0 interface is unavailable."
AWG_ADDR="$(docker exec "$MAIN" ip -o -4 addr show dev awg0 | awk '{for(i=1;i<=NF;i++) if($i=="inet"){print $(i+1);exit}}')"
[[ -n "$AWG_ADDR" ]] || die "Cannot read awg0 IPv4 address."
AWG_SUBNET="$(python3 - "$AWG_ADDR" <<'PY'
import ipaddress,sys
interface=ipaddress.ip_interface(sys.argv[1])
if interface.version != 4 or interface.network.prefixlen > 30:
    raise SystemExit("Amnezia awg0 must have a usable IPv4 client subnet (/1 through /30)")
print(interface.network)
PY
)"

python3 - "$AWG_SUBNET" <<'PY'
import ipaddress,sys
client=ipaddress.ip_network(sys.argv[1], strict=False)
for reserved in (
    ipaddress.ip_network("172.30.70.0/24"),
    ipaddress.ip_network("172.30.71.0/24"),
):
    if client.overlaps(reserved):
        raise SystemExit(f"AmneziaWG client subnet {client} overlaps VCM cascade network {reserved}")
PY

UPLINK="${VCM_UPLINK_IFACE:-}"
if [[ -z "$UPLINK" ]]; then
  mapfile -t DEVS < <(ip -j -4 route show default | python3 -c 'import json,sys; print("\n".join(sorted({x["dev"] for x in json.load(sys.stdin) if x.get("dev")})))')
  [[ "${#DEVS[@]}" -eq 1 ]] || die "Cannot identify one IPv4 uplink. Set VCM_UPLINK_IFACE explicitly."
  UPLINK="${DEVS[0]}"
fi
[[ "$UPLINK" =~ ^[A-Za-z0-9_.:-]{1,15}$ ]] || die "Invalid uplink interface."
ip link show "$UPLINK" >/dev/null 2>&1 || die "Uplink interface does not exist: $UPLINK"

log "Check Docker and host subnet conflicts"
python3 - <<'PY'
import ipaddress,json,subprocess
wanted=[ipaddress.ip_network("172.30.70.0/24"),ipaddress.ip_network("172.30.71.0/24")]
occupied=[]
for i in json.loads(subprocess.check_output(["ip","-j","-4","addr"],text=True)):
 for a in i.get("addr_info",[]):
  if a.get("local"): occupied.append(ipaddress.ip_interface(f'{a["local"]}/{a["prefixlen"]}').network)
for r in json.loads(subprocess.check_output(["ip","-j","-4","route","show"],text=True)):
 if r.get("dst") and r["dst"]!="default":
  try: occupied.append(ipaddress.ip_network(r["dst"],strict=False))
  except ValueError: pass
for nid in subprocess.check_output(["docker","network","ls","-q"],text=True).split():
 n=json.loads(subprocess.check_output(["docker","network","inspect",nid],text=True))[0]
 for x in n.get("IPAM",{}).get("Config") or []:
  if x.get("Subnet"): occupied.append(ipaddress.ip_network(x["Subnet"],strict=False))
for w in wanted:
 for o in occupied:
  if w.overlaps(o) and o!=w: raise SystemExit(f"Subnet overlap: {w} conflicts with {o}")
PY

ensure_network(){
 local name="$1" subnet="$2" internal="$3"
 if docker network inspect "$name" >/dev/null 2>&1; then
  python3 - "$name" "$subnet" "$internal" <<'PY'
import json,subprocess,sys
name,subnet,internal=sys.argv[1:]
n=json.loads(subprocess.check_output(["docker","network","inspect",name],text=True))[0]
actual={x.get("Subnet") for x in (n.get("IPAM",{}).get("Config") or [])}
if subnet not in actual: raise SystemExit(f"{name} exists with unexpected subnet: {actual}")
if bool(n.get("Internal")) != (internal=="true"): raise SystemExit(f"{name} has unexpected Internal setting")
PY
 else
  if [[ "$internal" == true ]]; then docker network create --driver bridge --internal --subnet "$subnet" "$name" >/dev/null
  else docker network create --driver bridge --subnet "$subnet" --opt com.docker.network.bridge.name=vpn-exit-wan "$name" >/dev/null
  fi
 fi
}
ensure_network "$TRANSIT" "172.30.70.0/24" true
ensure_network "$WAN" "172.30.71.0/24" false
CURRENT_IP="$(docker inspect "$MAIN" --format '{{with index .NetworkSettings.Networks "vpn-transit"}}{{.IPAddress}}{{end}}')"
if [[ -z "$CURRENT_IP" ]]; then docker network connect --ip 172.30.70.7 "$TRANSIT" "$MAIN"
elif [[ "$CURRENT_IP" != 172.30.70.7 ]]; then die "Amnezia is attached to vpn-transit at unexpected address $CURRENT_IP"
fi
docker exec "$MAIN" ip -o -4 addr show | grep -F '172.30.70.7/24' >/dev/null || die "Transit address 172.30.70.7/24 not visible in Amnezia container."

log "Back up existing VCM files"
mkdir -p "$BACKUP" /var/backups/vcm-install
chmod 0700 /var/backups/vcm-install "$BACKUP"
for p in /opt/vpn-panel /etc/vpn-cascade /root/vpn-exits /etc/default/vpn-cascade; do
 [[ -e "$p" ]] && cp -a --parents "$p" "$BACKUP/"
done

# Preserve panel state through systemd's /var/lib/vpn-panel symlink.
# Dereference the link so the actual state files are included in rollback data.
if [[ -d /var/lib/vpn-panel ]]; then
 cp -aL --parents /var/lib/vpn-panel "$BACKUP/"
fi

# Preserve upload/transfer staging data before normalizing legacy systemd-managed paths.
for p in /var/lib/vcm-upload /var/lib/vcm-transfer; do
 [[ -e "$p" ]] && cp -aL --parents "$p" "$BACKUP/"
done

# Preserve installed VPN/VCM unit files as well as their drop-ins.
for p in /etc/systemd/system/vpn-*.service \
         /etc/systemd/system/vpn-*.socket \
         /etc/systemd/system/vcm-*.service \
         /etc/systemd/system/vcm-*.socket; do
 [[ -f "$p" ]] && cp -a --parents "$p" "$BACKUP/"
done

# Preserve existing VPN/VCM systemd drop-ins before installing new ones.
for p in /etc/systemd/system/vpn-*.service.d \
         /etc/systemd/system/vpn-*.socket.d \
         /etc/systemd/system/vcm-*.service.d \
         /etc/systemd/system/vcm-*.socket.d \
         /etc/systemd/system/docker.service.d; do
 [[ -e "$p" ]] && cp -a --parents "$p" "$BACKUP/"
done
mkdir -p "$BACKUP/usr/local/sbin"
find /usr/local/sbin -maxdepth 1 -type f \( -name 'vpn-*' -o -name 'vcm-*' -o -name 'vcm_*.py' \) -exec cp -a -t "$BACKUP/usr/local/sbin" {} + || true

getent group vpn-import >/dev/null || groupadd --system vpn-import
getent group vcm-backup >/dev/null || groupadd --system vcm-backup
install -d -m 0755 /opt/vpn-panel /usr/local/sbin
install -d -m 0700 /etc/vpn-cascade /root/vpn-exits

# Stop consumers before changing their state paths or socket activation.
systemctl stop vpn-panel.service || true
systemctl stop vpn-import.socket vcm-backup.socket || true
systemctl stop vpn-import.service vcm-backup.service || true

normalize_vcm_state_dir() {
  local name="$1" dir_mode="$2" file_mode="$3"
  local path="/var/lib/$name" private="/var/lib/private/$name"
  local resolved tmp

  if [[ -L "$path" ]]; then
    resolved="$(readlink -f -- "$path")" || die "Cannot resolve legacy state path: $path"
    [[ "$resolved" == "$private" && -d "$resolved" ]] ||
      die "Unexpected state-directory symlink: $path -> $resolved"

    tmp="$(mktemp -d "/var/lib/.${name}.migration.XXXXXX")"
    cp -a "$resolved/." "$tmp/"
    chown -R root:vcm-backup "$tmp"
    find "$tmp" -type d -exec chmod "$dir_mode" {} +
    find "$tmp" -type f -exec chmod "$file_mode" {} +
    diff -qr "$resolved" "$tmp" >/dev/null ||
      die "State-directory migration verification failed: $name"

    # Verify the installer backup before removing the obsolete private copy.
    [[ -d "$BACKUP/var/lib/$name" ]] ||
      die "State-directory backup is missing: $name"
    diff -qr "$resolved" "$BACKUP/var/lib/$name" >/dev/null ||
      die "State-directory backup verification failed: $name"

    rm -rf -- "$resolved"
    rm -- "$path"
    mv "$tmp" "$path"
  elif [[ -e "$path" ]]; then
    [[ -d "$path" ]] || die "State path is not a directory: $path"
    chown root:vcm-backup "$path"
    find "$path" -type d -exec chown root:vcm-backup {} + -exec chmod "$dir_mode" {} +
    find "$path" -type f -exec chown root:vcm-backup {} + -exec chmod "$file_mode" {} +
  else
    install -d -o root -g vcm-backup -m "$dir_mode" "$path"
  fi

  # Remove only an empty obsolete private directory; never delete user data.
  if [[ -d "$private" ]] && [[ -z "$(find "$private" -mindepth 1 -print -quit)" ]]; then
    rmdir "$private"
  fi
}

# Persistent staging directories are ordinary group-managed paths, not DynamicUser StateDirectory entries.
normalize_vcm_state_dir vcm-upload 2770 0660
normalize_vcm_state_dir vcm-transfer 2750 0640
install -d -m 0750 /var/log/vpn-cascade-history
touch /var/log/vpn-cascade-history/history.lock
chmod 0660 /var/log/vpn-cascade-history/history.lock
if [[ ! -e /etc/vpn-cascade/servers.json ]]; then printf '{}\n' > /etc/vpn-cascade/servers.json; fi
python3 -c 'import json; d=json.load(open("/etc/vpn-cascade/servers.json")); assert isinstance(d,dict)'
chmod 0600 /etc/vpn-cascade/servers.json
chown -R root:root /etc/vpn-cascade /root/vpn-exits
printf 'VCM_UPLINK_IFACE=%s\nVCM_AWG_CLIENT_SUBNET=%s\n' "$UPLINK" "$AWG_SUBNET" > /etc/default/vpn-cascade
chmod 0644 /etc/default/vpn-cascade


log "Install application and services"
find /opt/vpn-panel -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
cp -a "$SRC/." /opt/vpn-panel/
find /opt/vpn-panel -type d \( -name .git -o -name __pycache__ \) -prune -exec rm -rf {} +
find /opt/vpn-panel -type f -name '*.pyc' -delete
for f in "$SRC"/core/scripts/*; do [[ -f "$f" ]] && install -m 0755 "$f" "/usr/local/sbin/$(basename "$f")"; done
# Install top-level core unit files only; overrides are installed into
# their corresponding unit drop-in directories below.
find "$SRC/core/systemd" -mindepth 1 -maxdepth 1 -type f \
  -exec install -m 0644 {} /etc/systemd/system/ \;

# Install core systemd overrides at /etc/systemd/system/<unit>.d/.
if [[ -d "$SRC/core/systemd/overrides" ]]; then
  while IFS= read -r -d '' dropin; do
    relative="${dropin#"$SRC/core/systemd/overrides/"}"
    target="/etc/systemd/system/$relative"
    install -d -m 0755 "$(dirname "$target")"
    install -m 0644 "$dropin" "$target"
  done < <(find "$SRC/core/systemd/overrides" -type f -print0)
fi

# Install deployment units and their correctly named drop-in directories.
[[ ! -d "$SRC/deploy/systemd" ]] ||
  cp -a "$SRC/deploy/systemd/." /etc/systemd/system/
python3 -m venv /opt/vpn-panel/venv
/opt/vpn-panel/venv/bin/pip install --disable-pip-version-check --no-cache-dir -r /opt/vpn-panel/requirements.txt
chown -R root:root /opt/vpn-panel

# Load the newly installed unit files before invoking the recovery unit.
systemctl daemon-reload

systemctl start vpn-config-recovery.service || die "Configuration recovery service failed."

printf 'net.ipv4.ip_forward=1\n' > /etc/sysctl.d/90-vpn-cascade.conf
sysctl -w net.ipv4.ip_forward=1 >/dev/null
VCM_UPLINK_IFACE="$UPLINK" python3 /usr/local/sbin/vpn-guard.py /etc/vpn-cascade/servers.json > "$WORK/guard.nft"
nft -c -f "$WORK/guard.nft"
install -o root -g root -m 0600 "$WORK/guard.nft" /etc/vpn-cascade/guard.nft
nft -f /etc/vpn-cascade/guard.nft
systemctl enable vpn-cascade-guard.service vpn-cascade.service vpn-failover.service vpn-import.socket vpn-panel.service vcm-backup.socket >/dev/null
systemctl restart vpn-cascade-guard.service
systemctl restart vpn-cascade.service

mapfile -t EXITS < <(python3 - <<'PY'
import json,re
for n in json.load(open("/etc/vpn-cascade/servers.json")):
 if re.fullmatch(r"adm[0-9]{2,3}",n) and n!="adm07": print(n)
PY
)
for n in "${EXITS[@]}"; do systemctl enable "vpn-exit@$n.service" >/dev/null; systemctl restart "vpn-exit@$n.service"; done
systemctl restart vpn-failover.service
# Socket-activated helpers must be stopped before their sockets are reopened.
systemctl stop vpn-import.socket vcm-backup.socket || true
systemctl stop vpn-import.service vcm-backup.service || true
systemctl start vpn-import.socket vcm-backup.socket
systemctl restart vpn-panel.service

for u in vpn-cascade-guard.service vpn-cascade.service vpn-failover.service vpn-import.socket vpn-panel.service vcm-backup.socket; do
 systemctl is-active --quiet "$u" || { systemctl --no-pager --full status "$u" || true; die "Service failed: $u"; }
done

for attempt in $(seq 1 15); do
 if curl -fsS --max-time 3 -o /dev/null http://127.0.0.1:8080/; then break; fi
 sleep 1
done
curl -fsS --max-time 5 -o /dev/null http://127.0.0.1:8080/ || die "Panel HTTP health check failed."
printf '[VCM] Completed %s/%s (100%%)\n' "$TOTAL" "$TOTAL"

printf '\nVPN CASCADE MANAGER %s INSTALLED/UPDATED\n' "$VCM_VERSION"
printf 'Uplink: %s\nClient subnet: %s\nBackup: %s\n' "$UPLINK" "$AWG_SUBNET" "$BACKUP"
printf 'Panel: 127.0.0.1:8080 (reverse proxy must forward Host: 127.0.0.1:8080)\n'
printf 'Amnezia itself, domain and reverse-proxy configuration are not installed or changed.\n'
\e[0m'
fi
run_progress(){
 local pid rc=0 i=0 frames='|/-\'
 if [[ ! -t 1 || "${TERM:-dumb}" == dumb ]]; then "$@"; return; fi
 "$@" >"$WORK/progress.log" 2>&1 & pid=$!
 while kill -0 "$pid" 2>/dev/null; do
  printf '\r%s[%s] Working...%s' "$CYAN" "${frames:i++%4:1}" "$RESET"
  sleep 0.2
 done
 wait "$pid" || rc=$?
 printf '\r\033[K'
 cat "$WORK/progress.log"
 return "$rc"
}
log(){
 if (( STAGE > 0 )); then
  printf '[VCM] Completed %s/%s (%s%%)\n' "$STAGE" "$TOTAL" "$((STAGE * 100 / TOTAL))"
 fi
 STAGE=$((STAGE + 1))
 printf '\n[VCM] [%s/%s] %s\n' "$STAGE" "$TOTAL" "$*"
}
printf '\n=== VPN CASCADE MANAGER | v%s ===\n' "$VCM_VERSION"
die(){ printf '\n[VCM ERROR] %s\n' "$*" >&2; exit 1; }
trap 'rm -rf "$WORK"' EXIT
[[ "$EUID" -eq 0 ]] || die "Run as root using sudo."
[[ -r /etc/os-release ]] || die "Cannot identify OS."
. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]] || die "This installer currently supports Ubuntu 24.04 LTS only."
command -v apt-get >/dev/null || die "apt-get is required on Ubuntu."
if [[ -e /etc/vpn-cascade/config-save.pending.json ]] && systemctl is-active --quiet docker.service; then
 die "Pending configuration recovery journal exists while Docker is running. Resolve recovery before updating."
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq ca-certificates curl python3-venv iproute2 nftables util-linux
for c in curl tar python3 docker systemctl ip nft nsenter install cp; do command -v "$c" >/dev/null || die "Missing command: $c"; done
systemctl is-active --quiet docker.service || die "Docker is not running. Install and configure Amnezia first."
docker inspect "$MAIN" >/dev/null 2>&1 || die "Container amnezia-awg2 not found. This installs VCM alongside an existing AmneziaWG server."
log "Download VCM $VCM_VERSION"
curl -fsSL "https://github.com/$REPO/archive/refs/tags/v$VCM_VERSION.tar.gz" -o "$WORK/src.tgz" ||
  die "Release v$VCM_VERSION is unavailable. No unverified main branch fallback is permitted."
mkdir "$WORK/src"
tar -xzf "$WORK/src.tgz" --strip-components=1 -C "$WORK/src"
SRC="$WORK/src"
[[ -f "$SRC/app.py" && -d "$SRC/core/scripts" && -d "$SRC/core/systemd" ]] || die "Release archive has an unexpected layout."

log "Check AmneziaWG"
docker start "$MAIN" >/dev/null
for n in $(seq 1 30); do docker exec "$MAIN" ip link show awg0 >/dev/null 2>&1 && break; sleep 1; done
docker exec "$MAIN" ip link show awg0 >/dev/null 2>&1 || die "Amnezia awg0 interface is unavailable."
AWG_ADDR="$(docker exec "$MAIN" ip -o -4 addr show dev awg0 | awk '{for(i=1;i<=NF;i++) if($i=="inet"){print $(i+1);exit}}')"
[[ -n "$AWG_ADDR" ]] || die "Cannot read awg0 IPv4 address."
AWG_SUBNET="$(python3 - "$AWG_ADDR" <<'PY'
import ipaddress,sys
interface=ipaddress.ip_interface(sys.argv[1])
if interface.version != 4 or interface.network.prefixlen > 30:
    raise SystemExit("Amnezia awg0 must have a usable IPv4 client subnet (/1 through /30)")
print(interface.network)
PY
)"

python3 - "$AWG_SUBNET" <<'PY'
import ipaddress,sys
client=ipaddress.ip_network(sys.argv[1], strict=False)
for reserved in (
    ipaddress.ip_network("172.30.70.0/24"),
    ipaddress.ip_network("172.30.71.0/24"),
):
    if client.overlaps(reserved):
        raise SystemExit(f"AmneziaWG client subnet {client} overlaps VCM cascade network {reserved}")
PY

UPLINK="${VCM_UPLINK_IFACE:-}"
if [[ -z "$UPLINK" ]]; then
  mapfile -t DEVS < <(ip -j -4 route show default | python3 -c 'import json,sys; print("\n".join(sorted({x["dev"] for x in json.load(sys.stdin) if x.get("dev")})))')
  [[ "${#DEVS[@]}" -eq 1 ]] || die "Cannot identify one IPv4 uplink. Set VCM_UPLINK_IFACE explicitly."
  UPLINK="${DEVS[0]}"
fi
[[ "$UPLINK" =~ ^[A-Za-z0-9_.:-]{1,15}$ ]] || die "Invalid uplink interface."
ip link show "$UPLINK" >/dev/null 2>&1 || die "Uplink interface does not exist: $UPLINK"

log "Check Docker and host subnet conflicts"
python3 - <<'PY'
import ipaddress,json,subprocess
wanted=[ipaddress.ip_network("172.30.70.0/24"),ipaddress.ip_network("172.30.71.0/24")]
occupied=[]
for i in json.loads(subprocess.check_output(["ip","-j","-4","addr"],text=True)):
 for a in i.get("addr_info",[]):
  if a.get("local"): occupied.append(ipaddress.ip_interface(f'{a["local"]}/{a["prefixlen"]}').network)
for r in json.loads(subprocess.check_output(["ip","-j","-4","route","show"],text=True)):
 if r.get("dst") and r["dst"]!="default":
  try: occupied.append(ipaddress.ip_network(r["dst"],strict=False))
  except ValueError: pass
for nid in subprocess.check_output(["docker","network","ls","-q"],text=True).split():
 n=json.loads(subprocess.check_output(["docker","network","inspect",nid],text=True))[0]
 for x in n.get("IPAM",{}).get("Config") or []:
  if x.get("Subnet"): occupied.append(ipaddress.ip_network(x["Subnet"],strict=False))
for w in wanted:
 for o in occupied:
  if w.overlaps(o) and o!=w: raise SystemExit(f"Subnet overlap: {w} conflicts with {o}")
PY

ensure_network(){
 local name="$1" subnet="$2" internal="$3"
 if docker network inspect "$name" >/dev/null 2>&1; then
  python3 - "$name" "$subnet" "$internal" <<'PY'
import json,subprocess,sys
name,subnet,internal=sys.argv[1:]
n=json.loads(subprocess.check_output(["docker","network","inspect",name],text=True))[0]
actual={x.get("Subnet") for x in (n.get("IPAM",{}).get("Config") or [])}
if subnet not in actual: raise SystemExit(f"{name} exists with unexpected subnet: {actual}")
if bool(n.get("Internal")) != (internal=="true"): raise SystemExit(f"{name} has unexpected Internal setting")
PY
 else
  if [[ "$internal" == true ]]; then docker network create --driver bridge --internal --subnet "$subnet" "$name" >/dev/null
  else docker network create --driver bridge --subnet "$subnet" --opt com.docker.network.bridge.name=vpn-exit-wan "$name" >/dev/null
  fi
 fi
}
ensure_network "$TRANSIT" "172.30.70.0/24" true
ensure_network "$WAN" "172.30.71.0/24" false
CURRENT_IP="$(docker inspect "$MAIN" --format '{{with index .NetworkSettings.Networks "vpn-transit"}}{{.IPAddress}}{{end}}')"
if [[ -z "$CURRENT_IP" ]]; then docker network connect --ip 172.30.70.7 "$TRANSIT" "$MAIN"
elif [[ "$CURRENT_IP" != 172.30.70.7 ]]; then die "Amnezia is attached to vpn-transit at unexpected address $CURRENT_IP"
fi
docker exec "$MAIN" ip -o -4 addr show | grep -F '172.30.70.7/24' >/dev/null || die "Transit address 172.30.70.7/24 not visible in Amnezia container."

log "Back up existing VCM files"
mkdir -p "$BACKUP" /var/backups/vcm-install
chmod 0700 /var/backups/vcm-install "$BACKUP"
for p in /opt/vpn-panel /etc/vpn-cascade /root/vpn-exits /etc/default/vpn-cascade; do
 [[ -e "$p" ]] && cp -a --parents "$p" "$BACKUP/"
done

# Preserve panel state through systemd's /var/lib/vpn-panel symlink.
# Dereference the link so the actual state files are included in rollback data.
if [[ -d /var/lib/vpn-panel ]]; then
 cp -aL --parents /var/lib/vpn-panel "$BACKUP/"
fi

# Preserve upload/transfer staging data before normalizing legacy systemd-managed paths.
for p in /var/lib/vcm-upload /var/lib/vcm-transfer; do
 [[ -e "$p" ]] && cp -aL --parents "$p" "$BACKUP/"
done

# Preserve installed VPN/VCM unit files as well as their drop-ins.
for p in /etc/systemd/system/vpn-*.service \
         /etc/systemd/system/vpn-*.socket \
         /etc/systemd/system/vcm-*.service \
         /etc/systemd/system/vcm-*.socket; do
 [[ -f "$p" ]] && cp -a --parents "$p" "$BACKUP/"
done

# Preserve existing VPN/VCM systemd drop-ins before installing new ones.
for p in /etc/systemd/system/vpn-*.service.d \
         /etc/systemd/system/vpn-*.socket.d \
         /etc/systemd/system/vcm-*.service.d \
         /etc/systemd/system/vcm-*.socket.d \
         /etc/systemd/system/docker.service.d; do
 [[ -e "$p" ]] && cp -a --parents "$p" "$BACKUP/"
done
mkdir -p "$BACKUP/usr/local/sbin"
find /usr/local/sbin -maxdepth 1 -type f \( -name 'vpn-*' -o -name 'vcm-*' -o -name 'vcm_*.py' \) -exec cp -a -t "$BACKUP/usr/local/sbin" {} + || true

getent group vpn-import >/dev/null || groupadd --system vpn-import
getent group vcm-backup >/dev/null || groupadd --system vcm-backup
install -d -m 0755 /opt/vpn-panel /usr/local/sbin
install -d -m 0700 /etc/vpn-cascade /root/vpn-exits

# Stop consumers before changing their state paths or socket activation.
systemctl stop vpn-panel.service || true
systemctl stop vpn-import.socket vcm-backup.socket || true
systemctl stop vpn-import.service vcm-backup.service || true

normalize_vcm_state_dir() {
  local name="$1" dir_mode="$2" file_mode="$3"
  local path="/var/lib/$name" private="/var/lib/private/$name"
  local resolved tmp

  if [[ -L "$path" ]]; then
    resolved="$(readlink -f -- "$path")" || die "Cannot resolve legacy state path: $path"
    [[ "$resolved" == "$private" && -d "$resolved" ]] ||
      die "Unexpected state-directory symlink: $path -> $resolved"

    tmp="$(mktemp -d "/var/lib/.${name}.migration.XXXXXX")"
    cp -a "$resolved/." "$tmp/"
    chown -R root:vcm-backup "$tmp"
    find "$tmp" -type d -exec chmod "$dir_mode" {} +
    find "$tmp" -type f -exec chmod "$file_mode" {} +
    diff -qr "$resolved" "$tmp" >/dev/null ||
      die "State-directory migration verification failed: $name"

    # Verify the installer backup before removing the obsolete private copy.
    [[ -d "$BACKUP/var/lib/$name" ]] ||
      die "State-directory backup is missing: $name"
    diff -qr "$resolved" "$BACKUP/var/lib/$name" >/dev/null ||
      die "State-directory backup verification failed: $name"

    rm -rf -- "$resolved"
    rm -- "$path"
    mv "$tmp" "$path"
  elif [[ -e "$path" ]]; then
    [[ -d "$path" ]] || die "State path is not a directory: $path"
    chown root:vcm-backup "$path"
    find "$path" -type d -exec chown root:vcm-backup {} + -exec chmod "$dir_mode" {} +
    find "$path" -type f -exec chown root:vcm-backup {} + -exec chmod "$file_mode" {} +
  else
    install -d -o root -g vcm-backup -m "$dir_mode" "$path"
  fi

  # Remove only an empty obsolete private directory; never delete user data.
  if [[ -d "$private" ]] && [[ -z "$(find "$private" -mindepth 1 -print -quit)" ]]; then
    rmdir "$private"
  fi
}

# Persistent staging directories are ordinary group-managed paths, not DynamicUser StateDirectory entries.
normalize_vcm_state_dir vcm-upload 2770 0660
normalize_vcm_state_dir vcm-transfer 2750 0640
install -d -m 0750 /var/log/vpn-cascade-history
touch /var/log/vpn-cascade-history/history.lock
chmod 0660 /var/log/vpn-cascade-history/history.lock
if [[ ! -e /etc/vpn-cascade/servers.json ]]; then printf '{}\n' > /etc/vpn-cascade/servers.json; fi
python3 -c 'import json; d=json.load(open("/etc/vpn-cascade/servers.json")); assert isinstance(d,dict)'
chmod 0600 /etc/vpn-cascade/servers.json
chown -R root:root /etc/vpn-cascade /root/vpn-exits
printf 'VCM_UPLINK_IFACE=%s\nVCM_AWG_CLIENT_SUBNET=%s\n' "$UPLINK" "$AWG_SUBNET" > /etc/default/vpn-cascade
chmod 0644 /etc/default/vpn-cascade


log "Install application and services"
find /opt/vpn-panel -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
cp -a "$SRC/." /opt/vpn-panel/
find /opt/vpn-panel -type d \( -name .git -o -name __pycache__ \) -prune -exec rm -rf {} +
find /opt/vpn-panel -type f -name '*.pyc' -delete
for f in "$SRC"/core/scripts/*; do [[ -f "$f" ]] && install -m 0755 "$f" "/usr/local/sbin/$(basename "$f")"; done
# Install top-level core unit files only; overrides are installed into
# their corresponding unit drop-in directories below.
find "$SRC/core/systemd" -mindepth 1 -maxdepth 1 -type f \
  -exec install -m 0644 {} /etc/systemd/system/ \;

# Install core systemd overrides at /etc/systemd/system/<unit>.d/.
if [[ -d "$SRC/core/systemd/overrides" ]]; then
  while IFS= read -r -d '' dropin; do
    relative="${dropin#"$SRC/core/systemd/overrides/"}"
    target="/etc/systemd/system/$relative"
    install -d -m 0755 "$(dirname "$target")"
    install -m 0644 "$dropin" "$target"
  done < <(find "$SRC/core/systemd/overrides" -type f -print0)
fi

# Install deployment units and their correctly named drop-in directories.
[[ ! -d "$SRC/deploy/systemd" ]] ||
  cp -a "$SRC/deploy/systemd/." /etc/systemd/system/
python3 -m venv /opt/vpn-panel/venv
/opt/vpn-panel/venv/bin/pip install --disable-pip-version-check --no-cache-dir -r /opt/vpn-panel/requirements.txt
chown -R root:root /opt/vpn-panel

# Load the newly installed unit files before invoking the recovery unit.
systemctl daemon-reload

systemctl start vpn-config-recovery.service || die "Configuration recovery service failed."

printf 'net.ipv4.ip_forward=1\n' > /etc/sysctl.d/90-vpn-cascade.conf
sysctl -w net.ipv4.ip_forward=1 >/dev/null
VCM_UPLINK_IFACE="$UPLINK" python3 /usr/local/sbin/vpn-guard.py /etc/vpn-cascade/servers.json > "$WORK/guard.nft"
nft -c -f "$WORK/guard.nft"
install -o root -g root -m 0600 "$WORK/guard.nft" /etc/vpn-cascade/guard.nft
nft -f /etc/vpn-cascade/guard.nft
systemctl enable vpn-cascade-guard.service vpn-cascade.service vpn-failover.service vpn-import.socket vpn-panel.service vcm-backup.socket >/dev/null
systemctl restart vpn-cascade-guard.service
systemctl restart vpn-cascade.service

mapfile -t EXITS < <(python3 - <<'PY'
import json,re
for n in json.load(open("/etc/vpn-cascade/servers.json")):
 if re.fullmatch(r"adm[0-9]{2,3}",n) and n!="adm07": print(n)
PY
)
for n in "${EXITS[@]}"; do systemctl enable "vpn-exit@$n.service" >/dev/null; systemctl restart "vpn-exit@$n.service"; done
systemctl restart vpn-failover.service
# Socket-activated helpers must be stopped before their sockets are reopened.
systemctl stop vpn-import.socket vcm-backup.socket || true
systemctl stop vpn-import.service vcm-backup.service || true
systemctl start vpn-import.socket vcm-backup.socket
systemctl restart vpn-panel.service

for u in vpn-cascade-guard.service vpn-cascade.service vpn-failover.service vpn-import.socket vpn-panel.service vcm-backup.socket; do
 systemctl is-active --quiet "$u" || { systemctl --no-pager --full status "$u" || true; die "Service failed: $u"; }
done

for attempt in $(seq 1 15); do
 if curl -fsS --max-time 3 -o /dev/null http://127.0.0.1:8080/; then break; fi
 sleep 1
done
curl -fsS --max-time 5 -o /dev/null http://127.0.0.1:8080/ || die "Panel HTTP health check failed."
printf '[VCM] Completed %s/%s (100%%)\n' "$TOTAL" "$TOTAL"

printf '\nVPN CASCADE MANAGER %s INSTALLED/UPDATED\n' "$VCM_VERSION"
printf 'Uplink: %s\nClient subnet: %s\nBackup: %s\n' "$UPLINK" "$AWG_SUBNET" "$BACKUP"
printf 'Panel: 127.0.0.1:8080 (reverse proxy must forward Host: 127.0.0.1:8080)\n'
printf 'Amnezia itself, domain and reverse-proxy configuration are not installed or changed.\n'
