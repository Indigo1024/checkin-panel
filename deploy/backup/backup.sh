#!/usr/bin/env bash
# 停机一致性加密备份模板（基于 restic）。
# 使用前配置以下环境变量（可通过 /etc/checkin-backup/backup.env 注入）：
#   APP_DIR=/opt/checkin/app
#   CONTAINER_NAME=checkin-panel
#   RESTIC_REPOSITORY=sftp:backup@backup-host:/srv/checkin-backups
#   RESTIC_PASSWORD_FILE=/etc/checkin-backup/password
#   KEEP_LAST=5
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/checkin/app}"
CONTAINER_NAME="${CONTAINER_NAME:-checkin-panel}"
STAGE_DIR="${STAGE_DIR:-/var/lib/checkin-backup/stage}"
KEEP_LAST="${KEEP_LAST:-5}"
LOCK_FILE="$APP_DIR/data/.checkin-run.lock"

: "${RESTIC_REPOSITORY:?set RESTIC_REPOSITORY}"
: "${RESTIC_PASSWORD_FILE:?set RESTIC_PASSWORD_FILE}"
export RESTIC_REPOSITORY RESTIC_PASSWORD_FILE

# 若有临时 VNC 浏览器正在运行则拒绝备份，避免把半登录态写入快照
if docker ps --format '{{.Names}}' | grep -q '^vnc-chrome-'; then
  echo '[backup] VNC browser container is running, aborting backup' >&2
  exit 1
fi

was_running=0
cleanup() {
  if [[ "$was_running" -eq 1 ]]; then
    docker start "$CONTAINER_NAME" >/dev/null || true
  fi
}
trap cleanup EXIT INT TERM HUP

mkdir -p "$STAGE_DIR"

# 获取与签到任务相同的跨进程锁，等待在途任务结束后短暂停机拷贝 SQLite + browser_profiles
exec 9>"$LOCK_FILE"
flock -w 300 9

if [[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || echo false)" == "true" ]]; then
  was_running=1
  docker stop -t 60 "$CONTAINER_NAME" >/dev/null
fi

rsync -a --delete "$APP_DIR/data/" "$STAGE_DIR/data/"
cp -a "$APP_DIR/.env" "$STAGE_DIR/.env"
chmod 600 "$STAGE_DIR/.env"

# 尽早恢复线上容器，缩短停机窗口
if [[ "$was_running" -eq 1 ]]; then
  docker start "$CONTAINER_NAME" >/dev/null
  was_running=0
fi
flock -u 9

# 校验 SQLite 完整性
python3 - "$STAGE_DIR/data/checkin.db" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
res = conn.execute('PRAGMA integrity_check').fetchone()[0]
assert res == 'ok', f'integrity_check failed: {res}'
count = conn.execute('SELECT count(*) FROM accounts').fetchone()[0]
print(f'[backup] sqlite ok, accounts={count}')
PY

restic backup "$STAGE_DIR" --tag checkin-panel
restic forget --tag checkin-panel --keep-last "$KEEP_LAST" --prune
restic check --read-data-subset=5%
echo '[backup] done'
