#!/usr/bin/env bash
# Runs ON the Oracle server (Ubuntu, Always Free Ampere A1). oracle/deploy.ps1 copies the code over and calls this.
# Safe to re-run: installs what's missing, updates the code, restarts Studio.
set -euo pipefail
SRC=~/clipper-src
APP=/opt/clipper

echo "== system packages"
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ffmpeg python3-venv python3-pip fonts-dejavu-core unzip curl >/dev/null

echo "== app code"
sudo mkdir -p "$APP" && sudo chown "$USER" "$APP"
cp "$SRC"/clipper.py "$SRC"/studio.py "$SRC"/studio.html "$SRC"/requirements.txt "$APP"/
[ -d "$APP/venv" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade pip
"$APP/venv/bin/pip" install -q -r "$APP/requirements.txt"

echo "== deno (YouTube downloads) and opencode (the AI)"
[ -x ~/.deno/bin/deno ] || curl -fsSL https://deno.land/install.sh | sh -s -- -y >/dev/null
command -v opencode >/dev/null || [ -x ~/.opencode/bin/opencode ] || curl -fsSL https://opencode.ai/install | bash >/dev/null

echo "== settings"
mkdir -p "$APP/studio" ~/.local/share/opencode
[ -f "$SRC/settings.json" ] && mv "$SRC/settings.json" "$APP/studio/settings.json"   # first deploy: your PC's settings
[ -f "$SRC/auth.json" ] && mv "$SRC/auth.json" ~/.local/share/opencode/auth.json        # your OpenCode login
if [ -f "$SRC/password" ]; then
  printf 'STUDIO_PASSWORD=%s\n' "$(cat "$SRC/password")" | sudo tee /etc/clipper.env >/dev/null
  sudo chmod 600 /etc/clipper.env
  rm "$SRC/password"
fi
[ -f /etc/clipper.env ] || { echo "No password set: run deploy.ps1 with -Password"; exit 1; }

echo "== Studio service (starts on boot, restarts if it crashes)"
sudo tee /etc/systemd/system/clipper.service >/dev/null <<EOF
[Unit]
Description=Clipper Studio
After=network-online.target

[Service]
User=$USER
WorkingDirectory=$APP
EnvironmentFile=/etc/clipper.env
Environment=STUDIO_DATA=$APP/studio PYTHONUNBUFFERED=1
Environment=PATH=$HOME/.deno/bin:$HOME/.opencode/bin:$APP/venv/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$APP/venv/bin/python studio.py --no-browser
Restart=always

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now clipper
sudo systemctl restart clipper

echo "== Tailscale (private link to Studio from your own devices)"
command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sh >/dev/null
sudo tailscale status >/dev/null 2>&1 || sudo tailscale up   # first time: prints a login link, open it
sudo tailscale serve --bg 8765 >/dev/null
echo
echo "Studio is running. Open this on any device logged in to Tailscale:"
sudo tailscale serve status | grep -o 'https://[^ ]*' | head -1 || true
