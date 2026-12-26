#!/bin/bash
# Installs or updates the Smart Panel agent on a Debian kiosk. Run as root.
set -euo pipefail
cd "$(dirname "$0")"

apt-get install -y --no-install-recommends python3-aiohttp ddcutil polkitd

id panel-agent >/dev/null 2>&1 ||
  adduser --system --group --no-create-home --home /nonexistent panel-agent

install -d /opt/smart-panel-agent/smart_panel_agent
install -m 644 smart_panel_agent/*.py /opt/smart-panel-agent/smart_panel_agent/
install -m 644 50-smart-panel-agent.rules /etc/polkit-1/rules.d/
install -m 644 smart-panel-agent.service /etc/systemd/system/

install -d -m 700 /etc/smart-panel-agent
if [ ! -f /etc/smart-panel-agent/agent.env ]; then
  cat > /etc/smart-panel-agent/agent.env <<'EOF'
HA_URL=https://homeassistant.example
# Page that Reload opens.
START_PATH=/
# Name in Home Assistant. Default: the host name.
PANEL_NAME=
# Chromium's --remote-debugging-port.
DEBUG_PORT=9222
# How to turn the screen off and how to dim it: monitor (DDC/CI), or page for a
# monitor that cannot. A dark page leaves the backlight on.
SCREEN_POWER=monitor
SCREEN_DIMMING=monitor
EOF
fi

systemctl daemon-reload
if [ -s /etc/smart-panel-agent/token ]; then
  systemctl enable smart-panel-agent
  systemctl restart smart-panel-agent
else
  echo "Set HA_URL in /etc/smart-panel-agent/agent.env, put the access token in"
  echo "/etc/smart-panel-agent/token (mode 600), then run this script again."
fi
