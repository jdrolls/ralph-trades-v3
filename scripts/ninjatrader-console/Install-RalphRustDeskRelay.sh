#!/usr/bin/env bash
set -euo pipefail
IFS=$'\n\t'

DEFAULT_IMAGE='docker.io/rustdesk/rustdesk-server:1.1.16@sha256:5c5d42feed1c85c54ffebaaf478dc2551e3efbab1b9ea97bc8bed5815f8c1d54'
ROOT='/opt/ralph-rustdesk-relay'
MODE='direct'
TAILSCALE_IP=''
IMAGE="$DEFAULT_IMAGE"
OWNER='root'
DRY_RUN=0

die() { printf 'ERROR: %s\n' "$*" >&2; exit 2; }
usage() { printf 'usage: %s --tailscale-ip IP [--mode direct|forced-relay] [--root PATH] [--owner USER] [--image pinned-image] [--dry-run]\n' "$0"; }
safe_ascii() { [[ "$1" =~ ^[A-Za-z0-9._/@:+-]{1,128}$ ]]; }
valid_ipv4() {
  local ip=$1 octet
  [[ $ip =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 1
  IFS=. read -r -a parts <<<"$ip"
  for octet in "${parts[@]}"; do [[ $octet =~ ^[0-9]+$ ]] && ((10#$octet <= 255)) || return 1; done
}

while (($#)); do
  case "$1" in
    --tailscale-ip) (($# >= 2)) || die 'missing --tailscale-ip value'; TAILSCALE_IP=$2; shift 2 ;;
    --mode) (($# >= 2)) || die 'missing --mode value'; MODE=$2; shift 2 ;;
    --root) (($# >= 2)) || die 'missing --root value'; ROOT=$2; shift 2 ;;
    --owner) (($# >= 2)) || die 'missing --owner value'; OWNER=$2; shift 2 ;;
    --image) (($# >= 2)) || die 'missing --image value'; IMAGE=$2; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

valid_ipv4 "$TAILSCALE_IP" || die 'invalid Tailscale IPv4 address'
[[ $MODE == direct || $MODE == forced-relay ]] || die 'mode must be direct or forced-relay'
[[ $ROOT == /* && $ROOT != / && $ROOT != /opt && ! $ROOT =~ [[:cntrl:]] ]] || die 'root must be a safe absolute child path'
[[ ! -L $ROOT && ! -L $ROOT/data ]] || die 'root and data directory must not be symlinks'
[[ ! -e $ROOT || -d $ROOT ]] || die 'root exists but is not a directory'
safe_ascii "$OWNER" || die 'owner must be bounded safe ASCII'
safe_ascii "$IMAGE" || die 'image must be bounded safe ASCII'
[[ $IMAGE == *@sha256:* ]] || die 'image must be digest pinned'

compose="$ROOT/compose.yaml"
data="$ROOT/data"
relay_environment=''
if [[ $MODE == forced-relay ]]; then relay_environment=$'    environment:\n      ALWAYS_USE_RELAY: "Y"\n'; fi
render() {
  cat <<YAML
services:
  hbbs:
    image: "$IMAGE"
    command: ["hbbs", "-r", "$TAILSCALE_IP:21117"]
    network_mode: bridge
    restart: unless-stopped
${relay_environment}    volumes:
      - "$data:/root"
    ports:
      - "$TAILSCALE_IP:21115:21115/tcp"
      - "$TAILSCALE_IP:21116:21116/tcp"
      - "$TAILSCALE_IP:21116:21116/udp"
  hbbr:
    image: "$IMAGE"
    command: ["hbbr"]
    network_mode: bridge
    restart: unless-stopped
    volumes:
      - "$data:/root"
    ports:
      - "$TAILSCALE_IP:21117:21117/tcp"
YAML
}

if ((DRY_RUN)); then
  printf 'DRY-RUN root=%s mode=%s tailscale_ip=%s owner=%s\n' "$ROOT" "$MODE" "$TAILSCALE_IP" "$OWNER"
  render
  exit 0
fi

command -v docker >/dev/null || die 'docker is required'
install -d -m 0750 -o "$OWNER" "$ROOT" "$data"
temporary=$(mktemp "$ROOT/.compose.XXXXXX")
trap 'rm -f "$temporary"' EXIT
render >"$temporary"
chmod 0640 "$temporary"
mv -f "$temporary" "$compose"
docker compose -f "$compose" config -q
docker compose -f "$compose" up -d --remove-orphans

for service in hbbs hbbr; do
  running=''
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    running=$(docker compose -f "$compose" ps --status running --services 2>/dev/null || true)
    grep -qx "$service" <<<"$running" && break
    sleep 1
  done
  grep -qx "$service" <<<"$running" || die "$service failed to become running"
done

listeners=$(docker compose -f "$compose" ps --format json)
grep -Fq "$TAILSCALE_IP:21115" <<<"$listeners" || die 'hbbs listener is not bound to the requested Tailscale IP'
grep -Fq "$TAILSCALE_IP:21116" <<<"$listeners" || die 'hbbs NAT-test listener is not bound to the requested Tailscale IP'
grep -Fq "$TAILSCALE_IP:21117" <<<"$listeners" || die 'hbbr listener is not bound to the requested Tailscale IP'
if grep -Eq '(^|[^0-9])(0\.0\.0\.0|::):2111[5-9]' <<<"$listeners"; then die 'wildcard RustDesk listener detected'; fi

public_key=''
for _ in 1 2 3 4 5 6 7 8 9 10; do
  [[ -s "$data/id_ed25519.pub" ]] && { public_key=$(tr -d '\r\n' <"$data/id_ed25519.pub"); break; }
  sleep 1
done
[[ $public_key =~ ^[A-Za-z0-9+/=]{16,256}$ ]] || die 'public key did not become ready'
printf 'RustDesk public key: %s\nPublic key path: %s\n' "$public_key" "$data/id_ed25519.pub"
