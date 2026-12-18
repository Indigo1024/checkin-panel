#!/bin/bash
# 签到前置守卫：确保 Xvfb :94 可用，否则 headed 账号全部会因 "no XServer" 启动失败。
# 被 checkin-cron.service / checkin-retry.service 的 ExecStartPre 调用。
set -u

DISPLAY_NUM="${CHECKIN_DISPLAY:-94}"
SOCKET="/tmp/.X11-unix/X${DISPLAY_NUM}"

if [ ! -S "$SOCKET" ]; then
    echo "[guard] X${DISPLAY_NUM} socket 缺失，尝试拉起 xvfb-94.service"
    systemctl start xvfb-94.service 2>/dev/null || true
    # 等最多 15 秒
    for _ in $(seq 1 30); do
        [ -S "$SOCKET" ] && break
        sleep 0.5
    done
fi

if [ ! -S "$SOCKET" ]; then
    echo "[guard] ERROR: /tmp/.X11-unix/X${DISPLAY_NUM} 仍不存在，headed 签到会全部失败" >&2
    exit 1
fi

# socket 存在不代表进程活着，确认有 Xvfb 在跑
if ! pgrep -af "Xvfb :${DISPLAY_NUM} " >/dev/null 2>&1 && ! pgrep -af "Xvfb :${DISPLAY_NUM}$" >/dev/null 2>&1; then
    echo "[guard] WARN: socket 存在但未发现 Xvfb :${DISPLAY_NUM} 进程，重启服务"
    systemctl restart xvfb-94.service 2>/dev/null || true
    sleep 3
fi

echo "[guard] X${DISPLAY_NUM} ready"
exit 0
