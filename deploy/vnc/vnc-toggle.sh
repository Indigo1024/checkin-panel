#!/usr/bin/env bash
# 按需启停指定实例的临时 noVNC 浏览器。
# 用法：
#   ./vnc-toggle.sh on  <instance>
#   ./vnc-toggle.sh off <instance>
# 登录完毕后务必执行 off，否则浏览器会占用 profile 锁导致自动签到失败。
set -euo pipefail

ACTION="${1:-}"
INST="${2:-}"
VNC_DIR="${VNC_DIR:-/opt/vnc-browser}"

if [[ -z "$ACTION" || -z "$INST" ]]; then
  echo "Usage: $0 <on|off> <instance>" >&2
  exit 1
fi

ENV_FILE="$VNC_DIR/$INST.env"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "Missing env file: $ENV_FILE" >&2
  exit 1
fi

# shellcheck disable=SC1090
source "$ENV_FILE"

case "$ACTION" in
  on)
    mkdir -p "$VNC_DIR/logs"
    systemctl start "vnc-display@$INST" "vnc-rfb@$INST" "vnc-web@$INST" "vnc-chrome@$INST"
    sleep 3
    systemctl is-active --quiet "vnc-display@$INST" "vnc-rfb@$INST" "vnc-web@$INST" "vnc-chrome@$INST"
    echo "VNC started for $INST -> http://127.0.0.1:${WEB_PORT}/vnc.html?autoconnect=1&resize=scale"
    ;;
  off)
    systemctl stop "vnc-chrome@$INST" 2>/dev/null || true
    if [[ -n "${PROFILE_DIR_HOST:-}" ]]; then
      rm -f "$PROFILE_DIR_HOST/SingletonLock" "$PROFILE_DIR_HOST/SingletonCookie" "$PROFILE_DIR_HOST/SingletonSocket"
    fi
    systemctl stop "vnc-web@$INST" "vnc-rfb@$INST" "vnc-display@$INST" 2>/dev/null || true
    echo "VNC stopped for $INST"
    ;;
  *)
    echo "Unknown action: $ACTION (expected on|off)" >&2
    exit 1
    ;;
esac
