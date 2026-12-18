#!/bin/bash
# /opt/checkin/ops/vnc-guard.sh —— 临时 VNC 浏览器的会话看护
# 阈值可用环境变量覆盖：
#   MAX_TABS=12          单会话标签页上限
#   MAX_RSS_MB=1200      单套 chrome 内存上限
#   MAX_HOST_MEM_PCT=85  整机内存超阈值时重启 VNC chrome（VNC 可牺牲，面板不能死）
#   COOLDOWN=600         同一会话两次重启最小间隔（秒）
# 看护对象：默认扫描 $VNC_DIR/*.env 里带 CDP_PORT 的实例；
#           也可用 VNC_GUARD_SESSIONS="instance:port instance2:port2" 显式指定。
set -u
VNC_DIR="${VNC_DIR:-/opt/vnc-browser}"
LOG="${VNC_GUARD_LOG:-/var/log/vnc-guard.log}"
MAX_TABS="${MAX_TABS:-12}"
MAX_RSS_MB="${MAX_RSS_MB:-1200}"
MAX_HOST_MEM_PCT="${MAX_HOST_MEM_PCT:-85}"
COOLDOWN="${COOLDOWN:-600}"

sessions="${VNC_GUARD_SESSIONS:-}"
if [ -z "$sessions" ]; then
  for env_file in "$VNC_DIR"/*.env; do
    [ -f "$env_file" ] || continue
    inst=$(basename "$env_file" .env)
    port=$(sed -n 's/^CDP_PORT=//p' "$env_file" | head -1)
    [ -n "$port" ] && sessions="$sessions $inst:$port"
  done
  sessions="${sessions# }"
fi

log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
mem_pct() { awk '/MemTotal/{t=$2} /MemAvailable/{a=$2} END{printf "%d", (t-a)*100/t}' /proc/meminfo; }

session_rss() {
  ps aux | grep -F "user-data-dir=$1 " | awk '{t+=$6} END{printf "%d", t/1024}'
}

restart_session() {
  local inst="$1" unit="vnc-chrome@$inst" reason="$2"
  local stamp="/tmp/vncguard.$inst.stamp"
  local now last
  now=$(date +%s)
  last=$(cat "$stamp" 2>/dev/null || echo 0)
  if [ $((now-last)) -lt "$COOLDOWN" ]; then
    log "$inst SKIP restart($reason) cooldown $((now-last))s<$COOLDOWN"
    return
  fi
  log "$inst RESTART reason=$reason"
  echo "$now" > "$stamp"
  local prof
  prof=$(grep '^PROFILE_DIR_HOST=' "$VNC_DIR/$inst.env" | cut -d= -f2-)
  rm -f "$prof/Default/Current Tabs" "$prof/Default/Current Session" \
        "$prof/Default/Last Tabs" "$prof/Default/Last Session" 2>/dev/null
  rm -rf "$prof/Default/Sessions" 2>/dev/null
  systemctl restart "$unit"
}

check_session() {
  local inst="$1" cdp="$2" unit="vnc-chrome@$1"
  [ -f "$VNC_DIR/$inst.env" ] || return 0
  local prof rss pages
  prof=$(grep '^PROFILE_DIR_HOST=' "$VNC_DIR/$inst.env" | cut -d= -f2-)

  if ! systemctl is-active --quiet "$unit"; then
    # 临时 VNC 平时全停——不在运行不算异常，跳过
    return
  fi

  rss=$(session_rss "$prof")
  pages=$(curl --noproxy '*' -s --max-time 5 "http://127.0.0.1:$cdp/json/list" 2>/dev/null | grep -c '"type": "page"')

  if [ "${rss:-0}" -gt "$MAX_RSS_MB" ]; then
    restart_session "$inst" "rss(${rss}MB>$MAX_RSS_MB)"
  elif [ "${pages:-0}" -gt "$MAX_TABS" ]; then
    restart_session "$inst" "tabs(${pages}>$MAX_TABS)"
  fi
}

if [ "$(mem_pct)" -ge "$MAX_HOST_MEM_PCT" ]; then
  log "HOST mem=$(mem_pct)% >= $MAX_HOST_MEM_PCT%"
  for s in $sessions; do
    restart_session "${s%%:*}" "host_mem"
  done
fi

for s in $sessions; do
  check_session "${s%%:*}" "${s##*:}"
done

# session 看护：连续失败 >= N 天的账号写告警
python3 "$(dirname "$0")/session_watch.py" 2>/dev/null

# 签到服务健康自检（异常写日志）
if ! bash "$(dirname "$0")/health.sh" >> "$LOG" 2>&1; then
  log "HEALTH ISSUE detected (见上)"
fi
