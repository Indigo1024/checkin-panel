#!/bin/bash
# /opt/checkin/ops/health.sh —— 签到服务健康自检（给 vnc_guard 类似的看护逻辑用）
# 检查：容器活着、面板 200、APScheduler 有 job、代理在线、定时器在线、最近有成功记录
# 可用环境变量覆盖：
#   CHECKIN_CONTAINER（默认 checkin-panel）
#   CHECKIN_PANEL_URL（默认 http://127.0.0.1:8091）
#   CHECKIN_PROXY_UNIT（默认 mihomo，留空跳过代理检查）
#   CHECKIN_DB_PATH（默认 /opt/checkin/app/data/checkin.db）
#   CHECKIN_SUCCESS_WINDOW_HOURS（默认 36）
set +e
CONTAINER="${CHECKIN_CONTAINER:-checkin-panel}"
BASE="${CHECKIN_PANEL_URL:-http://127.0.0.1:8091}"
PROXY_UNIT="${CHECKIN_PROXY_UNIT-mihomo}"
DB_PATH="${CHECKIN_DB_PATH:-/opt/checkin/app/data/checkin.db}"
SUCCESS_WINDOW_H="${CHECKIN_SUCCESS_WINDOW_HOURS:-36}"
issues=()

# 1) 容器
st=$(docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null)
[ "$st" = "running" ] || issues+=("容器不在运行: $st")

# 2) 面板 HTTP
code=$(curl --noproxy '*' -s -o /dev/null -w "%{http_code}" --max-time 10 "$BASE/healthz")
[ "$code" = "200" ] || issues+=("面板 healthz=$code")

# 3) APScheduler job（通过日志确认已注册）
docker logs --tail 2000 "$CONTAINER" 2>&1 | grep -q "Scheduled checkin job" \
  || issues+=("APScheduler 未注册 job")

# 4) 代理出口服务（可选）
if [ -n "$PROXY_UNIT" ]; then
  systemctl is-active --quiet "$PROXY_UNIT" || issues+=("$PROXY_UNIT 未运行")
fi

# 5) 双定时器
systemctl is-active --quiet checkin-cron.timer || issues+=("checkin-cron.timer 未运行")
systemctl is-active --quiet vnc-guard.timer || issues+=("vnc-guard.timer 未运行")

# 6) 最近 N 小时内有没有签到成功记录（查 DB，签到由 docker exec 跑，不在容器 stdout）
last_ok=$(CHECKIN_DB_PATH="$DB_PATH" SUCCESS_WINDOW_H="$SUCCESS_WINDOW_H" python3 - <<"SQL" 2>/dev/null
import os, sqlite3, datetime
c = sqlite3.connect(os.environ["CHECKIN_DB_PATH"])
r = c.execute("select max(created_at) from checkin_logs where status in ('success','already_checked_in')").fetchone()
if not r or not r[0]:
    print(0)
else:
    t = datetime.datetime.fromisoformat(r[0])
    window = int(os.environ.get("SUCCESS_WINDOW_H", "36")) * 3600
    print(int((datetime.datetime.now() - t).total_seconds() < window))
SQL
)
[ "${last_ok:-0}" = "1" ] || issues+=("${SUCCESS_WINDOW_H} 小时内无任何签到成功记录（可能签到静默失败）")

if [ ${#issues[@]} -gt 0 ]; then
  echo "发现问题:"
  for i in "${issues[@]}"; do echo "  x $i"; done
  exit 1
fi
echo "全部正常: 容器 / 面板 / APScheduler / 代理 / 双定时器 / ${SUCCESS_WINDOW_H}h 内有签到记录"
