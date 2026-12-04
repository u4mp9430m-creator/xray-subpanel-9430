#!/bin/bash
set -euo pipefail

# xray-subpanel one-line installer (Debian/Ubuntu)
# Must be run as root.

if [ "$(id -u)" -ne 0 ]; then
    echo "Error: this script must be run as root." >&2
    exit 1
fi

REPO="u4mp9430m-creator/xray-subpanel-9430"
BRANCH="main"
BASE="https://raw.githubusercontent.com/${REPO}/${BRANCH}"
INSTALL_DIR="/opt/xray-subpanel"
SERVICE="/etc/systemd/system/xray-subpanel.service"

# Install python3 if missing
if ! command -v python3 &>/dev/null; then
    echo "Installing python3..."
    apt-get update
    apt-get install -y python3
fi

# Create directories
mkdir -p "$INSTALL_DIR/web"

# Download files
echo "Downloading subpanel.py..."
curl -fsSL "$BASE/subpanel.py" -o "$INSTALL_DIR/subpanel.py"

echo "Downloading web/index.html..."
curl -fsSL "$BASE/web/index.html" -o "$INSTALL_DIR/web/index.html"

echo "Downloading control script..."
curl -fsSL "$BASE/control.sh" -o "$INSTALL_DIR/control.sh"
chmod +x "$INSTALL_DIR/control.sh"
ln -sf "$INSTALL_DIR/control.sh" /usr/local/bin/x-subpanel

# Create systemd service
echo "Creating systemd service..."
cat > "$SERVICE" <<ENDOFUNIT
[Unit]
Description=Xray subscription filter panel
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$INSTALL_DIR
ExecStart=/usr/bin/python3 $INSTALL_DIR/subpanel.py --port 8686 --bind 127.0.0.1
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=full
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
ENDOFUNIT

# Enable and start
echo "Enabling and starting xray-subpanel..."
systemctl daemon-reload
systemctl enable --now xray-subpanel

echo ""
echo "=========================================="
echo "  xray-subpanel installed successfully!"
echo "=========================================="
echo ""
echo "Panel URL:  http://127.0.0.1:8686/"
echo ""
echo "Access via SSH port forwarding:"
echo "  ssh -L 8686:127.0.0.1:8686 user@server -N"
echo ""
echo "Control: x-subpanel"
echo "Service: systemctl status xray-subpanel"
echo "Logs:    journalctl -u xray-subpanel -f"
echo ""
