# 生产部署指南

本文整理了在 Linux VPS 上长期稳定运行 `checkin-panel` 的常见做法，涵盖基础容器部署、有头浏览器虚拟显示、宿主机 `systemd` 补跑定时器以及异地加密备份。

## 1. 基础容器部署

推荐将项目放在 `/opt/checkin/app`（与 `deploy/` 下的默认路径一致，如改路径请同步调整单元文件里的 `WorkingDirectory`）：

```bash
sudo mkdir -p /opt/checkin
cd /opt/checkin
git clone https://github.com/Indigo1024/checkin-panel.git app
cd app
cp .env.example .env
chmod 600 .env
```

生成随机 `SECRET_KEY` 并填入 `.env`：

```bash
openssl rand -hex 32
```

构建镜像并启动：

```bash
docker compose up -d --build
```

建议只在宿主机监听 `127.0.0.1`（或通过 Nginx / Caddy / Cloudflare Tunnel 反代并加 HTTPS），不要直接将明文 HTTP 端口暴露到公网。

## 2. 有头模式（Xvfb 虚拟显示）

部分站点在登录或 OAuth 跳转阶段对无头浏览器较敏感，可以通过 `CHECKIN_HEADED_ACCOUNTS` 让指定账号走有头 Chromium，并共享宿主机的一个常驻 `Xvfb` 显示。

1. 在宿主机安装 `xvfb`：
   ```bash
   sudo apt-get update && sudo apt-get install -y xvfb
   ```
2. 启动一个虚拟显示（例如 `:94`），可借用 `deploy/vnc/vnc-display@.service`：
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
3. 在 `.env` 中配置 `DISPLAY=:94` 和 `CHECKIN_HEADED_ACCOUNTS=account1,account2`，然后 `docker compose up -d` 重建容器即可。

## 3. 配置 systemd 兜底与失败补跑

容器内置 APScheduler 会在每天设定时间（默认 `08:00`）执行一次主签到。为了应对单次网络抖动或偶发限流，可以在宿主机加装两套 `systemd` 定时器，分别在 `10:00` 兜底以及 `12:00 / 20:00` 只补跑当天仍未成功的账号：

```bash
sudo cp deploy/systemd/checkin-cron.* deploy/systemd/checkin-retry.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now checkin-cron.timer checkin-retry.timer
systemctl list-timers 'checkin-*'
```

说明：
- 定时任务通过 `docker exec -e CHECKIN_RETRY_ROUND_LIMIT=0 checkin-panel python cli.py run --retry-only` 执行，容器内与面板共用 `./data/.checkin-run.lock` 文件锁，不会与手动或面板定时任务并发撞车。
- 当天已经成功或已签到的账号会被自动跳过。

## 4. 定期加密备份（restic）

面板的核心状态都在 `./data`（SQLite 数据库 `checkin.db` 与 `browser_profiles/` 浏览器登录态）以及 `.env` 中。直接热拷贝运行中的 SQLite 或 Chrome Profile 容易损坏文件，建议使用仓库提供的 `deploy/backup/backup.sh`：

1. 安装 `restic` 与 `rsync`，并初始化目标仓库（本地磁盘、SFTP 或对象存储均可）：
   ```bash
   sudo mkdir -p /etc/checkin-backup
   openssl rand -base64 32 | sudo tee /etc/checkin-backup/password >/dev/null
   sudo chmod 600 /etc/checkin-backup/password
   ```
2. 创建 `/etc/checkin-backup/backup.env`（权限 `600`）：
   ```env
   APP_DIR=/opt/checkin/app
   CONTAINER_NAME=checkin-panel
   RESTIC_REPOSITORY=sftp:backup@your-backup-host:/srv/checkin-backups
   RESTIC_PASSWORD_FILE=/etc/checkin-backup/password
   KEEP_LAST=5
   ```
3. 安装并启用每日定时器：
   ```bash
   chmod +x deploy/backup/backup.sh
   sudo cp deploy/backup/checkin-backup.* /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now checkin-backup.timer
   ```

脚本会先抢占签到文件锁、短暂停机拷贝并在备份完成后立即恢复容器，同时对拷贝出的 `checkin.db` 执行 `PRAGMA integrity_check` 校验。
