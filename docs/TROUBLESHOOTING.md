# 常见问题与排查手册

本手册总结自 AnyRouter 与 AgentRouter 实际运维中的常见问题。

## 1. AnyRouter 签到成功，但余额为空或不变

AnyRouter 新版前端使用内存 JWT + axios 拦截器自动附加 `Authorization` 头，直接用脚本裸 `fetch('/api/user/self')` 会返回 `401`，而 `localStorage.user` 往往是登录快照，其中 `quota` 常为 `0`。

- 当前版本通过监听页面自身发出的 `/api/user/self` 响应来提取最新 `quota` / `used_quota`。
- 如仍未取到余额，手动跑一次单号 CLI 观察输出：
  ```bash
  docker compose exec checkin python cli.py run --account 1
  ```

## 2. AgentRouter 提示「今日未产生登录事件且余额未增加」或重复重登

AgentRouter 没有独立签到接口，每日额度在真实登录事件时发放。

- OAuth 回调刚写进 `localStorage.user` 的 `last_login_time` 可能是登录前的旧时间，最新时间戳会在随后的 `/api/user/self` 中返回。`v1.0.1` 起已合并取登录回调与 `/api/user/self` 的最大 `last_login_time` 进行判断，避免首次明明已签到成功却被误判失败并触发二次强制重登。
- 如仍失败，确认该账号的 GitHub 或 LinuxDO OAuth 授权是否真的过期。

## 3. 在面板连续点击多个账号「手动签到」导致超时

同时拉起多个 Chromium 会把宿主机内存、代理出口与 Cloudflare Turnstile 拖慢甚至超时。`v1.0.1` 起 Web 手动单号签到与 CLI 单号执行已接入全局串行锁，即进程内 `_checkin_lock` 加跨进程文件锁 `./data/.checkin-run.lock`，并发点击会顺序排队或提示已有任务在跑。

## 4. 频繁出现 `deferred` 限流延后或页面超时

- 多个账号共用同一出口 IP 连续访问容易触发 ESA `http_ratelimit` 或 WAF 挑战。
- 保持串行调度，适当调大 `.env` 中的 `CHECKIN_ACCOUNT_GAP`，默认 `45` 秒，把未完成账号交给 `systemd` 补跑定时器分时段处理。
- AgentRouter 建议通过 `CHECKIN_PROXY_URL` 走稳定代理；AnyRouter 默认优先直连，直连遇 `403` 时会自动切换代理重试。

## 5. OAuth 账号疑似掉线怎么确认

不要仅凭 Cookie 长度、WAF HTML 页或裸 `fetch` 返回 `401` 就判定掉线：

1. 先确认没有残留的临时 VNC 容器占用同一份 Profile，可用 `docker ps` 检查 `vnc-chrome-*`。
2. 若修改过面板里的账号显示名，检查 `.env` 中的 `CHECKIN_ACCOUNT_ALIASES` 是否正确映射到原 Profile 目录名。
3. GitHub OAuth 账号可在面板「账号管理 → 导入会话」粘贴浏览器里 `github.com` 请求的 `Copy as cURL` 重新注入。
4. LinuxDO OAuth 账号拉起临时 VNC，见 [VNC-LOGIN.md](VNC-LOGIN.md)，直接访问 `linux.do` 与 `connect.linux.do` 确认登录态，重登后务必关闭 VNC。

## 6. 后端通知没有收到

- 通知功能目前**仅支持后端 `.env` 配置，前端没有通知设置页面**。
- Web 面板定时任务只在某轮存在 `failed` 账号时才推送告警；全部成功或仅 `deferred` 不会发消息。
- 确认 `.env` 中已填好对应变量，如 `TELEGRAM_BOT_TOKEN` 搭配 `TELEGRAM_CHAT_ID`，且已通过 `docker compose up -d` 重建容器使环境变量生效。

## 7. Docker 构建报错缺少 `libatomic.so.1`

新版 Playwright 驱动需要 `libatomic1`。本仓库 `Dockerfile` 已默认安装；若从旧镜像升级，执行 `docker compose build --no-cache` 即可。

## 8. `cli.py` 与 `systemd` 补跑常见坑

- `cli.py run --account N` 的 `N` 是**启用账号按数据库 `id` 排序后的 1-based 序号**，不是 `accounts.id`。
- 宿主机 `systemd` 服务如果要覆盖单轮补跑上限，例如不限数量设为 `0`，必须在 `docker exec` 中加 `-e CHECKIN_RETRY_ROUND_LIMIT=0`，否则不会透传进容器。
