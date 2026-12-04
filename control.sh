#!/bin/bash
# x-subpanel — terminal control for the lightweight Xray subscription panel
set -euo pipefail

SERVICE="xray-subpanel"
UNIT="/etc/systemd/system/xray-subpanel.service"
BIN="/usr/local/bin/x-subpanel"
REPO="u4mp9430m-creator/xray-subpanel-9430"
BRANCH="main"

if [ "$(id -u)" -ne 0 ]; then
  exec sudo "$0" "$@"
fi

find_dir() {
  local d home
  home=$(getent passwd "${SUDO_USER:-$(id -un)}" 2>/dev/null | cut -d: -f6 || true)
  for d in /opt/xray-subpanel "${home:-/root}/subpanel" /root/subpanel; do
    if [ -f "$d/subpanel.py" ]; then echo "$d"; return 0; fi
  done
  echo ""
}

DIR=$(find_dir)
PIDFILE="${DIR:-/opt/xray-subpanel}/panel.pid"

run_mode() {
  if [ -f "$UNIT" ]; then echo systemd; else echo pidfile; fi
}

panel_port() {
  local p=""
  if [ -f "$UNIT" ]; then
    p=$(grep -oE -- '--port[[:space:]]+[0-9]+' "$UNIT" 2>/dev/null | awk '{print $2}' | head -n1 || true)
  fi
  if [ -z "$p" ] && [ -n "$DIR" ] && [ -f "$DIR/state.json" ]; then
    p=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("settings",{}).get("port",""))' "$DIR/state.json" 2>/dev/null || true)
  fi
  echo "${p:-8686}"
}

show_status() {
  local mode port pid rss
  mode=$(run_mode); port=$(panel_port)
  echo "xray-subpanel"
  echo "  mode    : $mode"
  echo "  dir     : ${DIR:-not found}"
  if [ "$mode" = "systemd" ]; then
    echo "  service : $(systemctl is-active "$SERVICE" 2>/dev/null || echo unknown)"
    pid=$(systemctl show -p MainPID --value "$SERVICE" 2>/dev/null || echo 0)
  else
    pid=0
    if [ -f "$PIDFILE" ]; then pid=$(cat "$PIDFILE" 2>/dev/null || echo 0); fi
    if [ "$pid" != "0" ] && ps -p "$pid" -o args= 2>/dev/null | grep -q subpanel.py; then
      echo "  service : active (pidfile)"
    else
      echo "  service : inactive"
      pid=0
    fi
  fi
  if [ "$pid" != "0" ] && [ "$pid" -gt 0 ] 2>/dev/null; then
    rss=$(ps -o rss= -p "$pid" 2>/dev/null | tr -d ' ')
    echo "  pid     : $pid"
    echo "  memory  : ${rss:-?} KB"
  fi
  echo "  port    : $port"
  echo "  panel   : http://127.0.0.1:$port/"
  echo "  sub     : http://127.0.0.1:$port/sub"
}

do_stop() {
  if [ "$(run_mode)" = "systemd" ]; then
    systemctl stop "$SERVICE"
    echo "Stopped (systemd)."
    return
  fi
  if [ -f "$PIDFILE" ]; then
    local pid; pid=$(cat "$PIDFILE" 2>/dev/null || echo 0)
    if [ "$pid" -gt 0 ] 2>/dev/null && ps -p "$pid" -o args= 2>/dev/null | grep -q subpanel.py; then
      kill "$pid"
      echo "Stopped (pid $pid)."
    else
      echo "No running panel for this pid file."
    fi
    rm -f "$PIDFILE"
  else
    echo "Panel is not tracked by a pid file."
  fi
}

do_start() {
  if [ "$(run_mode)" = "systemd" ]; then
    systemctl start "$SERVICE"
    echo "Started (systemd)."
    return
  fi
  if [ -z "$DIR" ]; then echo "Panel directory not found." >&2; return; fi
  if [ -f "$PIDFILE" ]; then
    local pid; pid=$(cat "$PIDFILE" 2>/dev/null || echo 0)
    if [ "$pid" -gt 0 ] 2>/dev/null && ps -p "$pid" -o args= 2>/dev/null | grep -q subpanel.py; then
      echo "Already running (pid $pid)."; return
    fi
  fi
  local port; port=$(panel_port)
  cd "$DIR"
  nohup python3 subpanel.py --port "$port" --bind 127.0.0.1 > "$DIR/panel.log" 2>&1 &
  echo $! > "$PIDFILE"
  sleep 1
  echo "Started (pid $(cat "$PIDFILE"), port $port)."
}

do_restart() { do_stop; sleep 1; do_start; }

do_remove() {
  echo "WARNING: stops the panel and deletes its directory, pid file and systemd unit." >&2
  read -r -p "Type DELETE to confirm: " ans
  if [ "$ans" != "DELETE" ]; then echo "Cancelled."; return; fi
  do_stop || true
  if [ -f "$UNIT" ]; then systemctl disable "$SERVICE" 2>/dev/null || true; fi
  rm -f "$UNIT" "$BIN"
  if [ -n "$DIR" ]; then rm -rf "$DIR"; fi
  systemctl daemon-reload 2>/dev/null || true
  echo "Removed."
}

do_reinstall() {
  read -r -p "Stop current panel and reinstall from GitHub? [y/N]: " ans
  case "$ans" in y|Y|yes|YES) ;; *) echo "Cancelled."; return;; esac
  do_stop || true
  local tmp; tmp=$(mktemp /tmp/x-subpanel-install.XXXXXX.sh)
  curl -fsSL "https://raw.githubusercontent.com/${REPO}/${BRANCH}/install.sh" -o "$tmp"
  bash "$tmp"
  rm -f "$tmp"
}

do_port() {
  local old new
  old=$(panel_port)
  read -r -p "New panel port [$old]: " new
  [ -n "$new" ] || new="$old"
  if ! [[ "$new" =~ ^[0-9]+$ ]] || [ "$new" -lt 1 ] || [ "$new" -gt 65535 ]; then
    echo "Invalid port." >&2; return
  fi
  if ss -tln 2>/dev/null | grep -qE ":${new}[[:space:]]"; then
    echo "WARNING: port $new appears to be in use." >&2
  fi
  if [ -f "$UNIT" ]; then
    sed -i -E "s@(--port[[:space:]]+)[0-9]+@\\1${new}@" "$UNIT"
    systemctl daemon-reload
  fi
  if [ -n "$DIR" ] && [ -f "$DIR/state.json" ]; then
    python3 - "$DIR/state.json" "$new" <<'PY'
import json, os, sys
path, port = sys.argv[1], int(sys.argv[2])
try:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("settings", {})["port"] = port
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)
    os.chmod(path, 0o600)
except Exception as e:
    print("state.json update skipped:", e)
PY
  fi
  echo "Port set to $new. Run [3] restart to apply."
}

menu() {
  while true; do
    echo
    echo "Myvps@#> x-subpanel"
    show_status
    echo "  [1] stop"
    echo "  [2] start"
    echo "  [3] restart"
    echo "  [4] remove"
    echo "  [5] reinstall"
    echo "  [6] change panel port"
    echo "  [0] exit"
    local c
    read -r -p "Choice: " c
    case "$c" in
      1) do_stop;;
      2) do_start;;
      3) do_restart;;
      4) do_remove;;
      5) do_reinstall;;
      6) do_port;;
      0) exit 0;;
      *) echo "Unknown choice.";;
    esac
    read -r -p "Press Enter to continue..." _ || true
  done
}

case "${1:-}" in
  status) show_status;;
  stop) do_stop;;
  start) do_start;;
  restart) do_restart;;
  port) shift; do_port "$@";;
  "") menu;;
  *) echo "Usage: x-subpanel [status|stop|start|restart|port]"; exit 2;;
esac