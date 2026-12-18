# 生产部署指南

本文整理了在 Linux VPS 上长期运行 `checkin-panel` 做 AnyRouter / AgentRouter 自动签到的实际做法，包括容器部署、Xvfb 有头显示、宿主机 `systemd` 补跑以及 `restic` 停机一致性备份。

## 1. 基础容器部署

推荐将项目部署在 `/opt/checkin/app`，与 `deploy/` 模板中的默认路径一致；如更换目录请同步修改单元文件里的路径：

```bash
sudo mkdir -p /opt/checkin
cd /opt/checkin
git clone https://github.com/Indigo1024/checkin-panel.git app
cd app
cp .env.example .env
chmod 600 .env
```

生成随机 `SECRET_KEY` 并填入 `.env`，同时配好 `ADMIN_PASSWORD`：

```bash
openssl rand -hex 32
```

构建并启动：

```bash
docker compose up -d --build
```

建议只监听本机回环或通过 Nginx / Caddy / Cloudflare Tunnel 反代并提供 HTTPS，不要直接暴露明文端口。

## 2. 有头模式与 Xvfb 虚拟显示

AnyRouter 的阿里云 ESA WAF 与 LinuxDO 授权页的 Cloudflare Turnstile 在纯无头模式下容易被拦，建议通过 `CHECKIN_HEADED_ACCOUNTS` 让这些账号走有头 Chromium，共用宿主机常驻的 `Xvfb` 虚拟显示：

1. 在宿主机安装 `xvfb`：
   ```bash
   sudo apt-get update && sudo apt-get install -y xvfb
   ```
2. 启动一个常驻显示，例如 `:94`，可直接复用 `deploy/vnc/vnc-display@.service`：
   ```bash
   sudo mkdir -p /opt/vnc-browser
   cat <<'EOF' | sudo tee /opt/vnc-browser/panel.env
   DISPLAY_NUM=94
   SCREEN=1280x900x24
   EOF
   sudo cp deploy/vnc/vnc-display@.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now vnc-display@panel.service
   ```
3. 在 `.env` 中设置 `DISPLAY=:94` 与 `CHECKIN_HEADED_ACCOUNTS=account1,account2`，然后执行 `docker compose up -d`。

> 有头账号依赖 Xvfb 常驻。若 Xvfb 没起来，所有有头账号会以 `no XServer` 直接启动失败。仓库里附带一份 `deploy/systemd/xvfb-94.service` 与前置守卫 `deploy/checkin-display-guard.sh`，建议一起装：

```bash
sudo cp deploy/systemd/xvfb-94.service /etc/systemd/system/
sudo cp deploy/checkin-display-guard.sh /opt/checkin/app/deploy/
sudo chmod +x /opt/checkin/app/deploy/checkin-display-guard.sh
sudo systemctl daemon-reload
sudo systemctl enable --now xvfb-94.service
```

## 3. 配置 systemd 兜底与失败补跑

容器内置 APScheduler 默认每天 `08:00` 执行一次全量主跑。为了消化偶发的网络抖动或限流延后，可在宿主机启用两套 `systemd` 定时器，在 `10:00` 兜底以及 `12:00 / 20:00` 只补跑当天仍未成功的账号：

```bash
sudo cp deploy/systemd/checkin-cron.* deploy/systemd/checkin-retry.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now checkin-cron.timer checkin-retry.timer
systemctl list-timers 'checkin-*'
```

要点：
- 定时单元通过 `docker exec -e CHECKIN_RETRY_ROUND_LIMIT=0 checkin-panel python cli.py run --retry-only` 执行，与面板进程共享 `./data/.checkin-run.lock` 文件锁，不会并发冲突。
- 当天已有 `success` 或 `already_checked_in` 记录的账号会自动跳过。
- 两个单元在 `ExecStartPre` 调用 `checkin-display-guard.sh` 确认 Xvfb :94 就绪，因此推荐先按上一节启用 `xvfb-94.service`。

再补一个会话看护定时器，定期检查签到是否连续失败并留告警（脚本在 `deploy/ops/`，模板见 `deploy/systemd/vnc-guard.*`）：

```bash
sudo mkdir -p /opt/checkin/ops
sudo cp deploy/ops/vnc_guard.sh deploy/ops/session_watch.py deploy/ops/health.sh /opt/checkin/ops/
sudo cp deploy/systemd/vnc-guard.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vnc-guard.timer
```

它每 5 分钟跑一次 `vnc_guard.sh`，其中会顺带跑 `session_watch.py`：某账号连续失败 ≥2 天就往 `/var/log/vnc-guard.log` 写一条 `SESSION-WATCH` 告警。

> `vnc_guard.sh` 默认扫描 `/opt/vnc-browser/*.env` 里带 `CDP_PORT` 的实例，也可以用 `VNC_GUARD_SESSIONS="instance:port ..."` 显式指定；阈值 `MAX_TABS`、`MAX_RSS_MB`、`MAX_HOST_MEM_PCT`、`COOLDOWN` 以及 `health.sh` 的代理服务名 `CHECKIN_PROXY_UNIT` 都支持用环境变量覆盖，按本机情况调整。

## 4. 可选：后端失败告警通知

通知功能纯后端实现，**没有前端配置页面**。如需在某轮定时签到出现失败账号时接收通知，直接在 `.env` 中填入对应通道的变量，如 `TELEGRAM_BOT_TOKEN` 搭配 `TELEGRAM_CHAT_ID`、`FEISHU_WEBHOOK`、`BARK_KEY` 等，完整变量见 `.env.example`，再执行 `docker compose up -d` 即可生效。

## 5. 用 restic 做定期加密备份

所有运行状态都在 `./data` 目录中，包括 `checkin.db` 与 `browser_profiles/`，另外还有 `.env`。直接热拷贝运行中的 SQLite 或 Chrome Profile 容易损坏状态，建议使用仓库里的 `deploy/backup/backup.sh`：

1. 安装 `restic` 与 `rsync`，初始化目标仓库，本地、SFTP 或对象存储均可：
   ```bash
   sudo mkdir -p /etc/checkin-backup
   openssl rand -base64 32 | sudo tee /etc/checkin-backup/password >/dev/null
   sudo chmod 600 /etc/checkin-backup/password
   ```
2. 创建 `/etc/checkin-backup/backup.env`，权限设为 `600`：
   ```env
   APP_DIR=/opt/checkin/app
   CONTAINER_NAME=checkin-panel
   RESTIC_REPOSITORY=sftp:backup@your-backup-host:/srv/checkin-backups
   RESTIC_PASSWORD_FILE=/etc/checkin-backup/password
   KEEP_LAST=5
   ```
3. 启用每日定时备份：
   ```bash
   chmod +x deploy/backup/backup.sh
   sudo cp deploy/backup/checkin-backup.* /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now checkin-backup.timer
   ```

脚本会先获取签到锁、短暂停机拷贝并立即拉起容器，同时对 `checkin.db` 执行 `PRAGMA integrity_check` 校验。

## 6. 生产变体：定时探测 + 加密归档到异地

上一节的 `deploy/backup/backup.sh` 适合刚起步的单机场景：每天固定跑一次，restic 直接推到目标仓库。长期运行时 `browser_profiles/` 会长到几百 MB，每次全量上传对带宽和仓库增长都不划算，异地链路抖动还会让失败重试变得很难看。这一节记录一套实测可用的加固做法：**定时器只负责探测，真正生成归档要满足间隔条件；归档先在本地加密，再经中转上传，最后由异地机器校验哈希后才算成功。**

它不是一个可直接复制的脚本，而是一套设计要点；仓库里已附上按这套要点实现的 `deploy/backup/backup_snapshot.py`（一致性快照 + 清单 + 可选 restic 上传）与 `deploy/backup/storage_backup.py`（加密归档 + 中转上传 + 校验机回执），配合 `deploy/backup/checkin-backup.*` 定时器使用。是否清空中转、多久跑一次、校验机地址都由 `/etc/checkin-backup/config.json` 与环境变量决定。

### 6.1 探测与间隔判据

`systemd` 定时器按小时触发，但脚本自己判断该不该干活：

```python
def is_due(last_success, now, interval=259200):
    return last_success is None or now - float(last_success) >= interval
```

- `last_success` 从状态文件读取，`interval` 默认 `259200` 秒，即 72 小时。
- 未到期时打印 `not_due` 并正常退出，**不产生任何归档、不上传**。所以定时器每小时跑一次，不等于每小时备份一次。
- 进程自身也用 `flock` 加锁，拿不到锁就打印 `already_running` 退出，避免定时任务和手动触发叠在一起。
- 首次运行 `last_success` 缺失，判据直接放行，所以装好后第一轮就会立刻产出基线归档。

这样设计的好处是：链路出问题时不至于堆一串失败记录，恢复后也不会因为「错过整点」再等一整天，只要条件满足，下一次探测就会把该做的补上。

### 6.2 状态文件与告警阈值

成功与否只看状态文件，不看日志猜测：

```json
{
  "status": "success",
  "last_success": 1796440000,
  "sha256": "……",
  "name": "panel-20261205T040000.tar.gz.enc",
  "transport": "中转上传",
  "verified_at": 1796440100
}
```

写状态用临时文件加 `os.replace` 原子替换，避免半截 JSON 让下次判据读崩。失败则另写 `storage-error.json`，带上 `failed_at` 与 `error`，成功时删除该文件。巡检时按这个口径判断：

| 情形 | 结论 |
| --- | --- |
| 距 `last_success` 不足 72 小时，日志为 `not_due` | 正常，无需处理 |
| 距 `last_success` 超过约 76 小时仍无新的 `verified` 记录 | 告警，逐项排查 |
| 日志为 `already_running` | 上一轮还在跑，正常，观察下轮 |
| 因 `vnc-chrome-*` 容器在跑而主动跳过 | 有账号正在人工登录，属预期，登录结束后的下一轮会自动补 |
| 存在 `storage-error.json` | 真失败，看 `error` 字段定位 |

76 小时这个阈值是给「每小时探测」留出 4 个周期的容错，不是硬性规定；探测频率改了，阈值也应同步调整。

### 6.3 一致性快照

备份期间面板必须停机，否则 SQLite 与 Chrome Profile 都可能拷到写了一半的状态。顺序是：

1. 先检查有没有 `vnc-chrome-*` 容器在跑。有就直接抛错退出，把这一轮让给人正在做的登录，绝不为备份打断它。
2. 拿签到操作锁，与 API、CLI、VNC 启动共用同一把锁，确认没有签到正在执行。
3. 停容器，给足 `docker stop -t 90` 的优雅退出时间。
4. 写 `data/.maintenance` 标记，拷贝完在 `finally` 里删除。这里有个坑值得注意：拿到锁就说明不该有签到在跑，所以**此时若发现残留的 maintenance 标记，只能判定为上一轮异常中断留下的，必须清掉而不是盲信**，否则一次被杀的备份会让面板连续几天起不来。
5. 按路径清单拷贝，清掉 profile 里的 `SingletonLock`、`SingletonCookie`、`SingletonSocket` 这三个符号链接。
6. 用 SQLite 在线备份接口导出一份，切成 `journal_mode=DELETE`，删掉 `-wal` 和 `-shm`，再以 `immutable=1` 打开跑 `PRAGMA integrity_check`，同时记下账号数。
7. 校验必备路径全部存在，任何一项缺失就整轮失败，不做「缺一点也算备份」。
8. 在 `finally` 里删标记、拉起容器，并再次确认 `State.Running` 为 `true`；拉不起来要显式报错，不能留下一个悄悄停着的面板。

最终产出一份 `MANIFEST.json`，记录创建时间、账号数与每个文件的哈希，供日后核对是否需要恢复。

### 6.4 本地加密

归档绝不落地明文：

```bash
tar -C "$BASE" -czf - stage \
  | openssl enc -aes-256-cbc -salt -pbkdf2 -iter 200000 \
      -pass file:/etc/checkin-backup/password -out "$BASE/$NAME"
```

压缩直接管道进加密，中间不产生未加密的 tar 文件，磁盘上只会出现 `.tar.gz.enc`。落盘后再算一遍 SHA256，这个值要跟着归档一路传到校验环节，是判断「传到异地的到底是不是同一份」的唯一凭据。

### 6.5 异地中转与校验

链路不适合直连时，可用一个临时中转把文件搬过去：上传拿到 id，然后把 `id`、`sha256`、`name` 与解密口令一起发给异地备份机，由它下载、解密、校验，返回校验结果。只有同时满足两条才算本轮成功：

- 返回 `status` 为 `verified`；
- 返回的 `sha256` 与本地计算值完全一致。

校验通过后才写 `last_success`、删中转副本、删本地 `.enc`。任一步失败就保留现场，写 `storage-error.json` 退出，等下一轮或人工介入。

上传和校验各重试一次，中间间隔十几秒，足以过滤偶发抖动，又不会把一个真失败拖成几分钟。

### 6.6 与上一节的关系

| | 第 5 节 通用模板 | 本节 加固变体 |
| --- | --- | --- |
| 触发 | 每天固定一次，`RandomizedDelaySec` 打散 | 每小时探测，满 72 小时才真正执行 |
| 归档介质 | restic 直接写目标仓库 | 本地加密后再经中转送达异地 |
| 校验 | 本地 `restic check` | 异地解密后回传哈希比对 |
| 停机保护 | 拿签到锁后停机 | 额外拒绝在有 VNC 登录时执行 |

两套都不冲突。小规模先用第 5 节，等 profile 变大、需要跨地域留副本时再切到本节。若要换成对象存储而非中转，把 6.5 换成 `restic` 或 `rclone` 直传即可，6.1 到 6.4 的判据与快照逻辑照旧适用。
