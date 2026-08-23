#!/usr/bin/env bash
# Tailscale-only, pinned RustDesk OSS hbbs/hbbr provisioner. Never public-bind.
set -euo pipefail
VERSION=1.1.16
DEFAULT_IMAGE='docker.io/rustdesk/rustdesk-server:1.1.16@sha256:5c5d42feed1c85c54ffebaaf478dc2551e3efbab1b9ea97bc8bed5815f8c1d54'
TAILSCALE_IP=100.92.182.40
ROOT="${RUSTDESK_RELAY_ROOT:-/opt/ralph-rustdesk-relay}"; DRY=0; MODE=direct; IMAGE="${RUSTDESK_SERVER_IMAGE:-$DEFAULT_IMAGE}"
usage(){ echo "usage: bash $0 [--dry-run] [--mode direct|forced-relay] [--root absolute-path] [--image pinned-image] [--tailscale-ip 100.x.x.x]" >&2; }
while (($#)); do case "$1" in
  --dry-run) DRY=1;; --mode) MODE=${2:?missing mode}; shift;; --root) ROOT=${2:?missing root}; shift;; --image) IMAGE=${2:?missing image}; shift;; --tailscale-ip) TAILSCALE_IP=${2:?missing IP}; shift;;
  *) usage; echo "ERROR: unknown argument: $1" >&2; exit 2;; esac; shift; done
[[ $MODE == direct || $MODE == forced-relay ]] || { echo 'ERROR: mode must be direct or forced-relay' >&2; exit 2; }
[[ $ROOT == /* && $ROOT != / && $ROOT != *$'\n'* ]] || { echo 'ERROR: root must be an explicit non-root absolute path' >&2; exit 2; }
IFS=. read -r a b c d <<<"$TAILSCALE_IP" || true
for octet in "${a:-}" "${b:-}" "${c:-}" "${d:-}"; do [[ $octet =~ ^[0-9]+$ && $octet -ge 0 && $octet -le 255 ]] || { echo 'ERROR: invalid Tailscale IP octet' >&2; exit 2; }; done
[[ $a == 100 ]] || { echo 'ERROR: relay must use a Tailscale 100.x address' >&2; exit 2; }
[[ $IMAGE =~ ^[A-Za-z0-9./_-]+:1\.1\.16@sha256:[a-f0-9]{64}$ ]] || { echo 'ERROR: image must be server 1.1.16 pinned by lowercase sha256 digest' >&2; exit 2; }
compose(){ docker compose -f "$ROOT/compose.yaml" "$@"; }
if ((DRY)); then
  echo "DRY-RUN: render persistent hbbs+hbbr compose at $ROOT with mode=$MODE"
  echo "DRY-RUN: publish TCP 21115-21117 and UDP 21116 only on $TAILSCALE_IP (never 0.0.0.0)"
  echo "DRY-RUN: docker is not invoked; real startup reads only $ROOT/data/id_ed25519.pub"; exit 0
fi
command -v docker >/dev/null || { echo 'ERROR: Docker is required' >&2; exit 1; }
install -d -m 0700 "$ROOT/data"
forced_env=''
[[ $MODE == forced-relay ]] && forced_env=$'    environment:\n      ALWAYS_USE_RELAY: "Y"\n'
cat >"$ROOT/compose.yaml" <<EOF
services:
  hbbs:
    image: $IMAGE
    command: hbbs -r $TAILSCALE_IP:21117
    restart: unless-stopped
    volumes: ["$ROOT/data:/root"]
$forced_env    ports: ["$TAILSCALE_IP:21115:21115/tcp", "$TAILSCALE_IP:21116:21116/tcp", "$TAILSCALE_IP:21116:21116/udp"]
  hbbr:
    image: $IMAGE
    command: hbbr
    restart: unless-stopped
    volumes: ["$ROOT/data:/root"]
    ports: ["$TAILSCALE_IP:21117:21117/tcp"]
EOF
compose up -d --remove-orphans
# Bound startup verification: containers, every published endpoint, then public key only.
for attempt in {1..10}; do
  running=$(compose ps --status running --services 2>/dev/null || true)
  if [[ $running == *hbbs* && $running == *hbbr* ]]; then
    ports_ok=1
    for query in 'hbbs 21115' 'hbbs 21116' 'hbbs 21116/udp' 'hbbr 21117'; do
      read -r service port <<<"$query"
      if [[ $port == */udp ]]; then
        endpoint=$(compose port --protocol udp "$service" "${port%/udp}" 2>/dev/null || true)
      else
        endpoint=$(compose port "$service" "$port" 2>/dev/null || true)
      fi
      [[ $endpoint == "$TAILSCALE_IP":* ]] || ports_ok=0
    done
    if ((ports_ok)) && [[ -s $ROOT/data/id_ed25519.pub ]]; then
      public_key=$(<"$ROOT/data/id_ed25519.pub")
      if [[ -n $public_key ]]; then echo 'RustDesk public key (only public material):'; printf '%s\n' "$public_key"; echo "Relay mode is $MODE. Restore direct: bash $0 --mode direct"; exit 0; fi
    fi
  fi
  sleep 1
done
echo 'ERROR: hbbs/hbbr did not become Tailscale-bound with a public key' >&2; exit 1
