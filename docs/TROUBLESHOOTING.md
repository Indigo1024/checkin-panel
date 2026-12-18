# 常见问题与排查手册

本手册总结自 AnyRouter 与 AgentRouter 实际运维中的常见问题。

## 1. AnyRouter 签到成功但余额为空，或今日已签却误报「签到未发放额度」

AnyRouter 新版前端使用内存 JWT 配合 axios 拦截器自动附加 `Authorization` 头。脚本直接裸 `fetch('/api/user/self')` 或 `fetch('/api/user/checkin')` 都会返回 `401 AUTH_UNAUTHORIZED`，而 `localStorage.user` 往往是旧快照，其中 `quota` 常为 `0`。

- `v1.0.2` 起同时监听页面自身发出的 `/api/user/self` 与 `/api/user/checkin` 响应：前者用于读取最新余额与已用额度，后者用于读取 `stats.checked_in_today` 判定今日是否已签，避免把「已签到」按钮无发奖误判成失败。
- 签到结算只认客观证据：接口返回 `quota_awarded`、额度总额增加或确认 `checked_in_today` 为真才计入成功；接口声称已签但无额度证据时记为存疑 `already_checked_in_unverified`，不计入成功并交由补跑复验。
- 如仍未取到余额，手动跑一次单号 CLI 观察输出：
  ```bash
  docker compose exec checkin python cli.py run --account 1
  ```

## 2. AgentRouter 提示「今日未产生登录事件且余额未增加」、重复重登或 OAuth 参数缺失

AgentRouter 没有独立签到接口，每日额度在真实登录事件时发放。

- `v1.0.2` 起移除了「今天登录过即视为已签」的宽松判定，改为要求额度实际增加或本轮真实登录触发 `checked_in` 才算成功，防止漏签被包装成 `already_checked_in`。
- OAuth 回调刚写进 `localStorage.user` 的 `last_login_time` 可能是登录前的旧时间，最新时间戳会在随后的 `/api/user/self` 中返回，程序会合并取两者最大值做判断。
- WAF 边缘节点偶发返回空包，旧版调用 `.json()` 会触发 `Unexpected end of JSON input` 并报 `cannot build LinuxDO OAuth URL`。`v1.0.2` 已改为读取文本后自行解析并最多重试 5 轮，同时在用户信息查询时采用直连与代理交替重试。
- 如仍失败，确认代理出口是否稳定，以及该账号的 GitHub 或 LinuxDO OAuth 授权是否真的过期。

## 3. 在面板连续点击多个账号「手动签到」导致超时

同时拉起多个 Chromium 会把宿主机内存、代理出口与 Cloudflare Turnstile 拖慢甚至超时。`v1.0.1` 起 Web 手动单号签到与 CLI 单号执行已接入全局串行锁，即进程内 `_checkin_lock` 加跨进程文件锁 `./data/.checkin-run.lock`，并发点击会顺序排队或提示已有任务在跑。

## 4. 频繁出现 `deferred` 限流延后或页面超时

- 多个账号共用同一出口 IP 连续访问容易触发 ESA `http_ratelimit` 或 WAF 挑战。
- 保持串行调度，适当调大 `.env` 中的 `CHECKIN_ACCOUNT_GAP`，默认 `45` 秒，把未完成账号交给 `systemd` 补跑定时器分时段处理。
- AgentRouter 建议通过 `CHECKIN_PROXY_URL` 走稳定代理；AnyRouter 默认优先直连，直连遇 `403` 时会自动切换代理重试。

### 站点 429 限流导致的连锁失败

`/api/oauth/state` 会返回 **HTTP 429 Too Many Requests**。这条链路极具迷惑性，务必识别清楚：

```
/api/oauth/state 返回 429（一小时内跑太多账号，额度打满）
        ↓
OAuth authorize URL 构不出来（缺 state）
        ↓
回退到「登录前保存的旧快照」继续签到
        ↓
旧快照里的 session 已被站点/WAF 判失效
        ↓
读出 HTTP 401  ← 表面症状，极易误判成「账号掉线要开 VNC 重登」
```

`v1.0.3` 起针对这条链做了三处修正：

- 429 被纳入限流识别，状态归为 `deferred` 交给 12:00 与 20:00 的补跑，不再记成当天真实失败。
- 登录阶段一旦撞上 429，**不再回退旧快照**，直接标 `deferred`。旧快照在限流期间必然失效，接上去只会产出一个骗人的 401。
- OAuth 参数遇 429 使用更长退避，15s 起步、最长 60s；空包仍按 2s 起步，两种情形分开对待。

判断是否为限流而非掉线：直接请求该接口看状态码。

```bash
curl -s -o /dev/null -w '%{http_code}\n' "https://agentrouter.org/api/oauth/state?mode=login"
```

返回 `429` 就是限流，等窗口过去会自动恢复，不需要人工介入，更不要开 VNC 重登。

## 5. OAuth 账号疑似掉线怎么确认

不要仅凭 Cookie 长度、WAF HTML 页或裸 `fetch` 返回 `401` 就判定掉线：

1. 先确认没有残留的临时 VNC 容器占用同一份 Profile，可用 `docker ps` 检查 `vnc-chrome-*`。
2. 若修改过面板里的账号显示名，检查 `.env` 中的 `CHECKIN_ACCOUNT_ALIASES` 是否正确映射到原 Profile 目录名。
3. GitHub OAuth 账号可在面板「账号管理 → 导入会话」粘贴浏览器里 `github.com` 请求的 `Copy as cURL` 重新注入。
4. LinuxDO OAuth 账号拉起临时 VNC，见 [VNC-LOGIN.md](VNC-LOGIN.md)，直接访问 `linux.do` 与 `connect.linux.do` 确认登录态，重登后务必关闭 VNC。

### 会话自动续期没生效时怎么查

两类 OAuth 会话都已经能在签到前自动续期，仍报「需要交互登录」时按下面两条查：

**LinuxDO**

- AgentRouter 与 AnyRouter 都适用这套自动续期：`_t` 过期被弹回登录页时，只要 `connect.linux.do` 的 `auth.session-token` 还在，就会自动重走 authorize 完成续期；每次成功 OAuth 后还会把三域会话写回存档。
- AnyRouter 走独立登录路径（`_anyrouter_saved_session_checkin`），同样在 OAuth 失败分支接了 connect 续期，并在每次运行结束时刷新 `login-captures/<profile>-final.json`；日志里会看到 `已刷新 AnyRouter 登录存档（N cookies，含 connect 会话）`。
- 探测 connect 会话时会先过 Cloudflare 挑战：被 CF 挡成空白页按「无法判定」处理并继续试 authorize，不会误报成会话失效。

检查存档里的三域是否齐全：

  ```bash
  docker exec -i checkin-panel python3 - <<'PY'
  import json
  d = json.load(open('/app/data/login-captures/<profile>-final.json'))
  print(sorted({c['domain'] for c in d['cookies']}))
  PY
  ```
- 只要 `auth.session-token` 还在（约 2 个月有效），`_t` 过期也可能靠它自动续；两者都没了才需要拉 VNC 重登。
- 文件名用 Profile 目录名（例如 `provider-someuser2`），不是面板显示名（例如 `someuser2(linuxdo)`）。两者不一致时，写错成显示名会导致读不到存档。
  > 目录名以 `data/browser_profiles/` 下实际展开的为准，面板显示名经 `resolve_browser_account_name`（读 `.env` 的 `CHECKIN_ACCOUNT_ALIASES`）映射后再落盘。

**GitHub**

- 签到日志会打印 `GitHub user_session 剩余 N 天`；登录前会访问一次 `github.com` 首页触发续期，续上时打印 `已续期 → 剩余 14.0 天`。
- 该续期只在临近到期窗口才触发，刚续完再访问不长是正常的，不必紧张。
- 若出现「GitHub 会话已失效且无可用站点会话 → 需人工重登」，说明 `user_session` 已彻底过期（14 天内一次签到都没跑成功），此时需人工完成一次 GitHub 登录。

### 连续失败告警看哪里

- 落盘在 `/var/log/vnc-guard.log`，搜 `SESSION-WATCH`：某账号连续失败 ≥2 天会写一条「上游会话大概率已失效，需 VNC 重登」。
- 该检查由 `vnc-guard.timer` 每 5 分钟跑一次，`health.sh` 的异常也会写进同一份日志。

## 6. 后端通知没有收到

- 通知功能目前**仅支持后端 `.env` 配置，前端没有通知设置页面**。
- Web 面板定时任务只在某轮存在 `failed` 账号时才推送告警；全部成功或仅 `deferred` 不会发消息。
- 确认 `.env` 中已填好对应变量，如 `TELEGRAM_BOT_TOKEN` 搭配 `TELEGRAM_CHAT_ID`，且已通过 `docker compose up -d` 重建容器使环境变量生效。

## 7. Docker 构建报错缺少 `libatomic.so.1`

新版 Playwright 驱动需要 `libatomic1`。本仓库 `Dockerfile` 已默认安装；若从旧镜像升级，执行 `docker compose build --no-cache` 即可。

## 8. `cli.py` 与 `systemd` 补跑常见坑

- `cli.py run --account N` 的 `N` 是**启用账号按数据库 `id` 排序后的 1-based 序号**，不是 `accounts.id`。
- 查这个序号别靠记忆或估算，直接查：

  ```bash
  docker exec -i checkin-panel python3 - <<'PY'
  import sqlite3
  c = sqlite3.connect('/app/data/checkin.db')
  for i, (aid, nm) in enumerate(c.execute(
          'select id,name from accounts where enabled=1 order by id'), 1):
      print(i, aid, nm)
  PY
  ```

  序号会因为「有账号被禁用」而整体前移，用旧的序号会跑到另一个账号上。
- 宿主机 `systemd` 服务如果要覆盖单轮补跑上限，例如不限数量设为 `0`，必须在 `docker exec` 中加 `-e CHECKIN_RETRY_ROUND_LIMIT=0`，否则不会透传进容器。
