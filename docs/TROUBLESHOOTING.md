# 常见问题与排查手册

## 1. 签到显示成功，但面板余额为空或未更新

部分新版本站点改用前端内存态令牌，直接用无 Cookie 的 `fetch('/api/user/self')` 会返回 `401`，而 `localStorage.user` 中往往只有登录快照、余额字段为 `0`。

- 当前版本已改为在浏览器页面加载时直接监听站点自身发出的 `/api/user/self` 响应来提取最新 `quota` / `used_quota`。
- 如仍读取不到余额，先跑一次单账号 CLI 观察日志输出：
  ```bash
  docker compose exec checkin python cli.py run --account 1
  ```
- 确认该账号对应的 Provider `user_info_path` 是否仍是 `/api/user/self`。

## 2. 频繁出现 `deferred`（限流延后）或超时

- 多个账号共用同一个出口 IP 连续请求时，容易触发站点或 CDN 速率限制。
- 建议调大 `.env` 中的 `CHECKIN_ACCOUNT_GAP`（默认 `45` 秒），并将 `CHECKIN_RETRY_ROUND_LIMIT` 保持在 `3` 左右，由 `systemd` 补跑定时器分时段消化。
- 若站点对机房 IP 不友好，配置 `CHECKIN_PROXY_URL`（支持 HTTP / SOCKS5 代理）。

## 3. OAuth 账号提示登录态失效

排查顺序：

1. 先确认没有残留的 VNC 浏览器容器在占用同一份 Profile 目录（`docker ps` 检查 `vnc-chrome-*`）。
2. 如果修改过面板中的账号名称，核对 `.env` 中的 `CHECKIN_ACCOUNT_ALIASES` 是否把显示名映射回原来的 Profile 目录名，否则程序会新建一个空的 Profile。
3. 对 GitHub OAuth 账号，可以直接在「账号管理 → 导入会话」粘贴浏览器里 `github.com` 请求的 `Copy as cURL` 重新注入。
4. 对 LinuxDO OAuth 账号，拉起对应实例的临时 VNC（见 [VNC-LOGIN.md](VNC-LOGIN.md)），直接访问目标站点与 `connect.linux.do` 检查是否真的掉线，重新登录后关闭 VNC。

## 4. Docker 构建时报错缺少 `libatomic.so.1`

Playwright 驱动内置的 Node 在部分精简镜像下需要 `libatomic1`。本仓库的 `Dockerfile` 已经包含 `libatomic1`；如果基于旧版镜像升级，请执行 `docker compose build --no-cache` 重新构建一次。

## 5. `docker exec` 补跑报错或没有按预期处理所有失败账号

- `cli.py run --account N` 里的 `N` 是**已启用账号按 `id` 排序的 1-based 序号**，不是数据库里的 `accounts.id`。
- 如果宿主机 `systemd` 单元里配置了 `Environment=CHECKIN_RETRY_ROUND_LIMIT=0`，需要通过 `docker exec -e CHECKIN_RETRY_ROUND_LIMIT=0` 显式透传给容器，否则容器内仍会沿用 `.env` 里的默认值。

## 6. 升级镜像或迁移宿主机

升级代码只需保留 `./data` 与 `.env`：

```bash
git pull
docker compose up -d --build
```

如果之前为了临时热修写过 `docker-compose.override.yml` 挂载单个源码文件，重建镜像后记得移除它，避免旧挂载覆盖新代码。
