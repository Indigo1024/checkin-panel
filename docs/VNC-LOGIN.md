# 使用临时 noVNC 完成首次登录与会话续期

AnyRouter 和 AgentRouter 的 LinuxDO / GitHub OAuth 账号依赖持久化浏览器 Profile 保存登录态。首次配置或第三方会话真正失效时，可以在宿主机临时拉起一个与面板共用同一份 Profile 目录的 Chromium，通过浏览器里的 noVNC 完成人工登录，再关闭 VNC 交回自动签到。

## 1. 安装宿主机依赖

```bash
sudo apt-get update && sudo apt-get install -y xvfb x11vnc novnc websockify
```

复制模板到 systemd 目录：

```bash
sudo cp deploy/vnc/vnc-display@.service \
        deploy/vnc/vnc-rfb@.service \
        deploy/vnc/vnc-web@.service \
        deploy/vnc/vnc-chrome@.service \
        /etc/systemd/system/
sudo systemctl daemon-reload
```

## 2. 准备账号的 VNC 实例配置

为需要登录的账号建立 `/opt/vnc-browser/<instance>.env`（可参考 `deploy/vnc/instance.env.example`）：

```bash
sudo mkdir -p /opt/vnc-browser/logs
sudo cp deploy/vnc/instance.env.example /opt/vnc-browser/account1.env
sudo chmod 600 /opt/vnc-browser/account1.env
```

核对以下关键字段：
- `DISPLAY_NUM`、`RFB_PORT`、`WEB_PORT`、`CDP_PORT`：各实例互不冲突。
- `PROFILE_DIR` 与 `PROFILE_DIR_HOST`：必须与面板实际使用的目录一致，即 `/app/data/browser_profiles/<provider>/<profile_name>`。如果面板里改过账号显示名，请在 `.env` 中通过 `CHECKIN_ACCOUNT_ALIASES` 映射回原目录名。
- `VNC_PASS`：使用随机密码；`websockify` 默认仅监听 `127.0.0.1:${WEB_PORT}`，建议配合 SSH 端口转发或带鉴权的反代访问。

## 3. 按需启停 VNC

```bash
chmod +x deploy/vnc/vnc-toggle.sh

# 启动临时登录窗口
sudo ./deploy/vnc/vnc-toggle.sh on account1
```

通过 SSH 本地端口转发访问 noVNC（假设 `WEB_PORT=6081`）：

```bash
ssh -L 6081:127.0.0.1:6081 root@your-server
# 本机浏览器打开 http://127.0.0.1:6081/vnc.html?autoconnect=1&resize=scale
```

在远程桌面中完成登录，确认控制台能看到余额后，**务必关闭临时 VNC**：

```bash
sudo ./deploy/vnc/vnc-toggle.sh off account1
```

> 同一份 Chromium Profile 目录不能被两个浏览器进程同时打开。忘记关闭 VNC 会导致定时签到因为 `SingletonLock` 冲突失败。

## 4. 验收单账号签到

关闭 VNC 后，直接在面板点「手动签到」，或通过 CLI 验证：

```bash
docker compose exec checkin python cli.py run --account 1
```

## 5. 可选：长期挂着 VNC 通过 CDP 复用（AnyRouter）

如果希望长期保持某个 AnyRouter 账号的浏览器在线，也可以不关对应的 `vnc-chrome@<instance>`，并在面板 `.env` 中配置：

```env
CHECKIN_CDP_HOST=host.docker.internal
CHECKIN_CDP_PORTS={"account1":9230}
```

当检测到对应 CDP 端口可达时，签到程序会直接附着到该浏览器执行签到和余额读取。
