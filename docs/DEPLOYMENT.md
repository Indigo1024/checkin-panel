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
