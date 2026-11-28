#!/usr/bin/env bash
# Install scalper101 on a Raspberry Pi (or any Debian/Ubuntu machine) as a systemd service
# that runs the forward test around the clock and restarts after crashes and reboots.
#
#   git clone -b claude/confident-mayer-62tsq4 https://github.com/twahidin/scalper101.git
#   cd scalper101 && ./deploy/install_pi.sh
#
# Safe to re-run: after `git pull` it reinstalls dependencies and restarts the service.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SERVICE=scalper101
ENV_FILE="${SCALPER_ENV_FILE:-$HOME/.config/scalper101/env}"
PY="${PYTHON:-python3}"

echo "== scalper101 in $REPO_DIR"
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "Python 3.11+ is required (Raspberry Pi OS bookworm has 3.11)")'

if ! "$PY" -m venv --help >/dev/null 2>&1; then
  echo "!! Python venv support is missing. Run: sudo apt-get install -y python3-venv"; exit 1
fi
[ -x "$REPO_DIR/.venv/bin/python" ] || "$PY" -m venv "$REPO_DIR/.venv"
echo "== installing Python packages (first run on a Pi can take a few minutes)"
"$REPO_DIR/.venv/bin/python" -m pip install --quiet --upgrade pip
"$REPO_DIR/.venv/bin/python" -m pip install --quiet -r "$REPO_DIR/requirements.txt"

mkdir -p "$(dirname "$ENV_FILE")"
if [ ! -f "$ENV_FILE" ]; then
  (umask 077; cat > "$ENV_FILE" <<'EOF'
# scalper101 settings, read by the systemd service. Keep this file private (chmod 600).
OPENROUTER_API_KEY=
OPENROUTER_MODEL=typesafe/jev-router
TRADING_MODE=paper
EOF
)
  echo "== created $ENV_FILE"
fi
chmod 600 "$ENV_FILE"
if ! grep -qE '^OPENROUTER_API_KEY=.+' "$ENV_FILE"; then
  echo "!! Put your OpenRouter key in $ENV_FILE (nano $ENV_FILE), then run this script again."
  exit 1
fi

echo "== self-check (feeds, Binance data, LLM)"
(set -a; . "$ENV_FILE"; set +a; cd "$REPO_DIR" && .venv/bin/python -m scalper check)

if ! command -v systemctl >/dev/null 2>&1 || [ ! -d /run/systemd/system ]; then
  echo "== no systemd here; start it by hand:"
  echo "   cd $REPO_DIR && set -a && . $ENV_FILE && set +a && .venv/bin/python -m scalper run"
  exit 0
fi

SUDO=""; [ "$(id -u)" -eq 0 ] || SUDO="sudo"
$SUDO tee "/etc/systemd/system/$SERVICE.service" >/dev/null <<EOF
[Unit]
Description=scalper101 China-news forward test (paper trading only)
After=network-online.target time-sync.target
Wants=network-online.target

[Service]
User=$(id -un)
WorkingDirectory=$REPO_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$REPO_DIR/.venv/bin/python -m scalper run
Restart=always
RestartSec=30
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF
$SUDO systemctl daemon-reload
$SUDO systemctl enable "$SERVICE" >/dev/null 2>&1
$SUDO systemctl restart "$SERVICE"
sleep 3
systemctl --no-pager --lines=0 status "$SERVICE" || true
cat <<EOF

== running. Useful commands:
   journalctl -u $SERVICE -f                                   # live log
   cd $REPO_DIR && .venv/bin/python -m scalper report         # write + print the report
   sudo systemctl stop $SERVICE                                # stop the forward test
   git pull && ./deploy/install_pi.sh                          # update to the latest code
EOF
