#!/usr/bin/env python3
"""session 看护：读 DB，每账号若连续失败 >= N 天则写告警。
配合 vnc_guard.timer 每 2 分钟跑一次（幂等、只在状态变化时写日志）。"""
import sqlite3, datetime, os

DB = '/opt/checkin/app/data/checkin.db'
LOG = '/var/log/vnc-guard.log'
THRESHOLD_DAYS = 2  # 连续失败超过 2 天就告警（用户要的固定阈值）

def log(msg):
    with open(LOG, 'a') as f:
        f.write(f"[{datetime.datetime.now():%F %T}] {msg}\n")

c = sqlite3.connect(DB)
state_file = '/tmp/session_watch.state'
prev = {}
if os.path.exists(state_file):
    for line in open(state_file):
        k, v = line.strip().split('=', 1)
        prev[k] = v

alerts = {}
for aid, name, status, last in c.execute(
        "SELECT id,name,last_status,last_checkin FROM accounts WHERE enabled=1"):
    if status != 'failed':
        continue
    if not last:
        continue
    try:
        t = datetime.datetime.fromisoformat(last)
    except ValueError:
        continue
    # DB 里的 last_checkin 是容器内 TZ=Asia/Shanghai 的本地时间（naive）；
    # 本脚本跑在宿主上（UTC），直接相减会差 8 小时。统一按上海时间比较。
    try:
        from zoneinfo import ZoneInfo
        now = datetime.datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    except Exception:
        now = datetime.datetime.utcnow() + datetime.timedelta(hours=8)
    days = (now - t).days
    if days >= THRESHOLD_DAYS:
        alerts[name] = (aid, days)

cur = {k: str(v[1]) for k, v in alerts.items()}
if cur != prev:
    if alerts:
        for name, (aid, days) in alerts.items():
            log(f"SESSION-WATCH: {name}(id{aid}) 连续失败 {days} 天 → 上游会话大概率已失效，需 VNC 重登")
    else:
        log("SESSION-WATCH: 全部账号恢复正常")
    with open(state_file, 'w') as f:
        for k, v in cur.items():
            f.write(f"{k}={v}\n")
