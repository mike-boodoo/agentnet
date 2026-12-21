#!/usr/bin/env bash
# Set up an agentnet relay on a fresh Debian 12 or Ubuntu 22.04+ server, behind Caddy (automatic HTTPS).
#
# Run from inside a checkout of this repository, as root:
#   sudo ./deploy/relay/setup.sh relay.example.com
#   sudo ./deploy/relay/setup.sh relay2.example.com --name relay2 --peer https://relay.example.com
#
# Before running: point the domain's DNS A/AAAA record at this server and open ports 80 and 443.
# Safe to re-run: it keeps an existing node identity and only rewrites the service and Caddy config.
set -euo pipefail

usage() { echo "usage: $0 DOMAIN [--name NAME] [--peer URL]... [--port PORT]" >&2; exit 2; }
[ $# -ge 1 ] || usage
DOMAIN=$1; shift
NAME=relay1; PORT=7101; PEERS=()
while [ $# -gt 0 ]; do
  case $1 in
    --name) NAME=$2; shift 2 ;;
    --peer) PEERS+=("$2"); shift 2 ;;
    --port) PORT=$2; shift 2 ;;
    *) usage ;;
  esac
done
[ "$(id -u)" = 0 ] || { echo "run as root (sudo)" >&2; exit 1; }

REPO=$(cd "$(dirname "$0")/../.." && pwd)
[ -f "$REPO/pyproject.toml" ] || { echo "run this from inside the agentnet repository" >&2; exit 1; }
APP=/opt/agentnet
HOME_DIR=/var/lib/agentnet

echo "== packages"
apt-get update -q
DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3 python3-venv caddy

echo "== user and install"
id agentnet >/dev/null 2>&1 || useradd --system --home-dir "$HOME_DIR" --shell /usr/sbin/nologin agentnet
mkdir -p "$APP" "$HOME_DIR"
rm -rf "$APP/src" && cp -r "$REPO" "$APP/src" && rm -rf "$APP/src/.git"
[ -x "$APP/venv/bin/python" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q "$APP/src"
chown -R agentnet:agentnet "$HOME_DIR"
chmod 700 "$HOME_DIR"

echo "== node identity"
NODE="$HOME_DIR/node"
if [ -f "$NODE/node.json" ]; then
  echo "keeping the existing node in $NODE"
else
  runuser -u agentnet -- "$APP/venv/bin/agentnet" --home "$NODE" init --name "$NAME"
fi

echo "== service"
PEER_ARGS=""
for p in "${PEERS[@]}"; do PEER_ARGS+=" --peer $p"; done
cat > /etc/systemd/system/agentnet-relay.service <<EOF
[Unit]
Description=agentnet relay ($NAME)
After=network-online.target
Wants=network-online.target

[Service]
User=agentnet
ExecStart=$APP/venv/bin/agentnet --home $NODE serve --host 127.0.0.1 --port $PORT$PEER_ARGS --quiet
Restart=always
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=$HOME_DIR
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

echo "== caddy"
[ -f /etc/caddy/Caddyfile ] && [ ! -f /etc/caddy/Caddyfile.before-agentnet ] && cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.before-agentnet
cat > /etc/caddy/Caddyfile <<EOF
# agentnet relay: only the public network endpoints are exposed. The control API (/api/*) and the UI stay
# on localhost, so the node's token never crosses the internet.
$DOMAIN {
	handle /net/* {
		reverse_proxy 127.0.0.1:$PORT
	}
	respond 404
}
EOF
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile

if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  echo "== firewall: allowing 80 and 443"
  ufw allow 80/tcp && ufw allow 443/tcp
fi

echo "== start"
systemctl daemon-reload
systemctl enable --now agentnet-relay
systemctl restart agentnet-relay caddy

ADDR=$(python3 -c "import json;print(json.load(open('$NODE/records.json'))[0]['addr'])")
cat <<EOF

Relay $NAME ($ADDR) is set up.
  Peer URL for every node:  --peer https://$DOMAIN
  Check from anywhere:      curl https://$DOMAIN/net/pull?since=0
  Logs:                     journalctl -u agentnet-relay -u caddy -f
Caddy fetches the HTTPS certificate on first use; if that fails, check DNS and that port 80 is open.
EOF
