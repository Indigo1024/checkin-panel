# 使用临时 noVNC 完成首次登录与会话续期

对于采用 LinuxDO 或 GitHub OAuth 的账号，服务端通常需要一份真实的持久化浏览器 Profile 来维持登录态。如果站点不方便用 Cookie / cURL 直接导入，可以在宿主机临时拉起一个与面板共用同一份 Profile 目录的 Chromium，通过浏览器里的 noVNC 完成一次人工登录后关闭即可。

## 1. 安装宿主机依赖

```bash
sudo apt-get update && sudo apt-get install -y xvfb x11vnc novnc websockify
```

将模板拷贝到 systemd 目录：

```bash
sudo cp deploy/vnc/vnc-display@.service \
        deploy/vnc/vnc-rfb@.service \
        deploy/vnc/vnc-web@.service \
        deploy/vnc/vnc-chrome@.service \
        /etc/systemd/system/
sudo systemctl daemon-reload
```

## 2. 为账号准备实例配置

每个需要人工登录的账号准备一个独立的 `/opt/vnc-browser/<instance>.env`（可复制 `deploy/vnc/instance.env.example`）：

```bash
sudo mkdir -p /opt/vnc-browser/logs
sudo cp deploy/vnc/instance.env.example /opt/vnc-browser/account1.env
sudo chmod 600 /opt/vnc-browser/account1.env
```

需要重点核对三处：
- `DISPLAY_NUM`、`RFB_PORT`、`WEB_PORT`、`CDP_PORT`：不同实例之间不要重复。
- `PROFILE_DIR` 与 `PROFILE_DIR_HOST`：必须与面板实际使用的目录完全一致，路径规则为：
  `/app/data/browser_profiles/<provider>/<profile_name>`。
  如果面板里的账号名称改过显示名，请同步在 `.env` 里用 `CHECKIN_ACCOUNT_ALIASES` 做映射。
- `VNC_PASS`：改成高强度随机密码；`websockify` 默认仅监听 `127.0.0.1:${WEB_PORT}`，建议通过 SSH 端口转发或带鉴权的反代访问。

## 3. 按需启停 VNC

```bash
chmod +x deploy/vnc/vnc-toggle.sh

# 启动临时登录窗口
sudo ./deploy/vnc/vnc-toggle.sh on account1
```

通过 SSH 本地转发打开 noVNC（假设 `WEB_PORT=6081`）：

```bash
ssh -L 6081:127.0.0.1:6081 root@your-server
# 随后在本机浏览器打开 http://127.0.0.1:6081/vnc.html?autoconnect=1&resize=scale
```

在远程桌面里完成站点与第三方 OAuth 登录，确认控制台能正常显示余额后，**务必关闭临时 VNC**：

```bash
sudo ./deploy/vnc/vnc-toggle.sh off account1
```

> 同一份 Chromium Profile 目录不能同时被两个浏览器进程打开。忘记关闭 VNC 会导致定时签到因为 `SingletonLock` 被占用而失败。

## 4. 验证登录态是否生效

关闭 VNC 后，可以直接在面板点「手动签到」，或执行单账号 CLI 验证：

```bash
docker compose exec checkin python cli.py run --account 1
```

## 5. 可选：长期挂着 VNC 通过 CDP 复用

如果某个站点的会话在无头/重启浏览器后很容易掉线，也可以保留对应 VNC Chromium 实例在线，并在面板 `.env` 中配置：

```env
CHECKIN_CDP_HOST=host.docker.internal
CHECKIN_CDP_PORTS={"account1":9230}
```

面板在检测到对应端口可达时，会直接通过 CDP 附着到该浏览器完成签到与余额读取。
