# checkin-panel

面向 **AnyRouter** 与 **AgentRouter** 的自动签到与余额管理面板，附带 Web 管理界面、定时调度、失败自动补跑、会话自动续期与宿主机运维模板。

两个站点的域名分别是 `anyrouter.top` 和 `agentrouter.org`。

> 项目聚焦这两个站点的实际签到与风控特点做了深度适配；面板内虽保留了「自定义 Provider」入口以尝试兼容其他 NewAPI / OneAPI 站点，但未逐一实测，不保证开箱即用。

## 核心能力一览

- **双站点深度适配**：AnyRouter 走页面真实点击签到，AgentRouter 按「登录即发放额度」的机制判定。
- **客观签到判定**：不看页面文案或过期快照，只认接口返回与余额变化等客观凭据。
- **会话自动续期**：LinuxDO 与 GitHub 两套会话都能在过期边缘自动续上，两站点通用。
- **限流与掉线分开对待**：429、`http_ratelimit` 一律归为 `deferred` 交由补跑，不误判成掉线、不触发无谓重登。
- **串行防撞车**：定时、补跑、手动与 CLI 共用一把跨进程锁，账号间有间隔，不会并发拖垮浏览器。
- **可选的运维配套**：systemd 定时兜底、会话看护告警、一致性加密备份模板。

## 1. AnyRouter

站点域名 `anyrouter.top`，适配新版前端的 `/sign-in`、`/dashboard/overview`、`/profile` 页面与 `POST /api/user/checkin` 接口。

- **真实点击签到**：用有头 Chromium 配合宿主机 Xvfb 通过阿里云 ESA WAF，等到「立即签到」按钮真正渲染出来再点击，由前端自身的 axios 拦截器带上内存 JWT 发请求；裸 `fetch` 必返 `401`，全程不这么做。
- **读页面自己的响应**：监听页面自身发出的 `/api/user/self`（余额）与 `/api/user/checkin`（今日签到状态），不读会过期的 `localStorage.user` 快照。
- **客观结果判定**：接口返回 `quota_awarded`、额度总额增加或确认 `checked_in_today` 才计入成功；接口声称已签但没有额度证据时记为存疑 `already_checked_in_unverified`，不计成功并交由补跑复验。
- **限流延后**：直连撞上 `403 http_ratelimit` 时先尝试代理兜底（代理上下文会载入本人存档里的 LinuxDO Connect 会话），仍不行就记为 `deferred`，不当作掉线。
- **会话自动续期**：LinuxDO 账号的 `_t` 过期被弹回登录页时，自动改用 `connect.linux.do` 的 `auth.session-token` 重走 authorize 完成续期；每次运行结束都会把三域会话（`linux.do`、`connect.linux.do`、`anyrouter.top`）写回 `login-captures/<profile>-final.json`，下次接着用。

## 2. AgentRouter

站点域名 `agentrouter.org`，没有独立签到接口，额度随真实登录事件发放，支持 GitHub OAuth、LinuxDO OAuth、邮箱密码与 Cookie / `sk-` 令牌模式。

- **登录即签到**：判定只认「本轮真实登录触发」或「额度实际增加」，不再把「今天登录过」直接当成今日已签，避免被历史快照误导。
- **先存快照再登录**：OAuth 重登前先保存站点会话快照；第三方会话失效时自动回滚快照，用既有 session 继续读用户信息确认今日状态，避免误清原本可用的站点登录态。
- **弱网与 WAF 容错**：OAuth 参数读取支持空包重试；用户信息查询优先直连、代理仅作兜底。
- **429 限流不碰旧快照**：`/api/oauth/state` 返回 429 时按 15s〜60s 退避重试，仍不通就标 `deferred` 交给补跑，**绝不回退到已失效的旧快照**——那条路接上去必然读出 `401`，会把限流伪装成掉线。

## 3. 会话自动续期（LinuxDO / GitHub，两站点通用）

登录态到期不再必然需要人工 VNC 重登。两套会话各有一条自动续期路径，签到前会顺带完成：

| 会话 | 载体 | 续期方式 |
| --- | --- | --- |
| LinuxDO 论坛 | `linux.do` 的 `_t` | `_t` 过期被弹回登录页时，改用 `connect.linux.do` 的 `auth.session-token` 直连 authorize 页点「允许」完成续期 |
| LinuxDO 授权服务 | `connect.linux.do` 的 `auth.session-token`（约 2 个月，签到后仍保留） | 每次成功 OAuth 后把 `linux.do` / `connect.linux.do` / 站点三域会话写回 `login-captures/<profile>-final.json` 存档兜底 |
| GitHub | `github.com` 的 `user_session`（14 天） | 每次登录前访问一次 `github.com` 首页触发重新签发（只有首页会滑动续期），并打印剩余天数 |

上游整套行为在 AgentRouter 与 AnyRouter 上都已接入：

- **AgentRouter** 走 `perform_github_oauth_login`，LinuxDO 的 `complete_linuxdo_oauth_hop` 失败后自动调用 `retry_linuxdo_oauth_via_connect`；
- **AnyRouter** 走独立的 `_anyrouter_saved_session_checkin`，OAuth 未回到 `/dashboard` 时同样调用 `retry_linuxdo_oauth_via_connect`，并在每次运行结束时由 `_save_anyrouter_capture` 刷新三域存档。

两个防误判细节：

- 探测 `connect.linux.do` 会话时先过 Cloudflare 挑战；被 CF 挡成空白页按「无法判定」处理，交给 authorize 流程去试，**不会误报成会话失效**。
- 取 OAuth state 前先回到站点域再过 CF，避免页面停在别的域导致相对路径 `fetch` 拿到 `404`。

## 4. Web 面板与调度

- **响应式 Web 管理页**（FastAPI + Tailwind CSS）：仪表盘总览、账号增删改 / 启停 / 手动签到、Provider 配置、执行日志筛选与折叠分页、在线修改 Cron 周期。
- **防并发撞车**：定时主跑、systemd 补跑、Web 手动单号签到与 CLI 单号执行统一走进程内锁加跨进程文件锁 `./data/.checkin-run.lock`，串行执行，并支持通过 `CHECKIN_ACCOUNT_GAP` 设置账号间隔。
- **后端失败告警（可选）**：通知能力在后端 `core/notify.py` 实现，**前端没有通知设置界面**。在 `.env` 填写对应环境变量即生效：Web 面板调度仅在某轮存在失败账号时推送；`docker-compose.yml` 已透传 Telegram、钉钉、飞书、企业微信、PushPlus、Server酱、Bark 等通道，不配则静默跳过。

## 快速开始

要求本机已安装 Docker 与 Docker Compose v2。

```bash
git clone https://github.com/Indigo1024/checkin-panel.git
cd checkin-panel
cp .env.example .env
```

编辑 `.env`，至少修改以下两项：

```env
ADMIN_PASSWORD=your-strong-password
SECRET_KEY=replace-with-random-hex-string
```

构建并启动：

```bash
docker compose up -d --build
```

启动后访问 `http://127.0.0.1:8091`，端口可通过 `.env` 的 `PANEL_PORT` 调整，验证服务状态：

```bash
curl http://127.0.0.1:8091/healthz
# {"ok":true}
```

> 首次构建会拉取 Playwright Chromium 与中文字体，镜像约 2.2 GB，耗时取决于网络环境。

## 常用 CLI 命令

面板模式下账号存储在 `./data/checkin.db`，可直接进入容器用 `cli.py` 手动执行或排障：

```bash
# 列出内置 Provider
docker compose exec checkin python cli.py list

# 串行执行全部启用账号
docker compose exec checkin python cli.py run

# 只执行第 1 个启用账号：序号按数据库 id 排序、从 1 起，不是 accounts.id
docker compose exec checkin python cli.py run --account 1

# 仅补跑当天尚未成功的账号
docker compose exec checkin python cli.py run --retry-only

# 测试指定 Provider 连通性与 WAF Cookie 获取
docker compose exec checkin python cli.py test agentrouter
```

## 环境变量说明

完整模板见仓库根目录的 `.env.example`：

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `ADMIN_PASSWORD` | Web 面板登录密码，必填 | 无 |
| `SECRET_KEY` | 登录 Cookie 签名密钥 | `change-me-please` |
| `PANEL_TITLE` | 面板标题 | `签到管理` |
| `PANEL_PORT` | 宿主机映射端口 | `8091` |
| `TZ` | 容器时区 | `Asia/Shanghai` |
| `CHECKIN_PROXY_URL` | 出口代理，支持 `http://` 或 `socks5://`，AgentRouter 常用 | 空 |
| `CHECKIN_HEADLESS` | 浏览器默认是否无头运行 | `true` |
| `CHECKIN_HEADED_ACCOUNTS` | 走有头模式的账号名，逗号分隔，需配合宿主机 Xvfb | 空 |
| `CHECKIN_ACCOUNT_ALIASES` | 面板显示名到 Profile 目录名的 JSON 映射 | 空 |
| `CHECKIN_CDP_HOST` / `CHECKIN_CDP_PORTS` | 复用宿主机已运行 Chromium 的 CDP 端口，JSON 映射 | `host.docker.internal` / 空 |
| `CHECKIN_ACCOUNT_GAP` | 连续执行多账号时的间隔秒数 | `45` |
| `CHECKIN_RETRY_ROUND_LIMIT` | 单轮补跑最多处理的账号数，设为 `0` 表示不限 | `3` |
| `CHECKIN_WAIT_TIMEOUT_MS` | 单步浏览器操作的超时毫秒数 | `60000` |
| `TELEGRAM_BOT_TOKEN` 等通知变量 | 可选后端告警通道，详见 `.env.example`，前端无配置界面 | 空 |

## 目录结构

```
.
├── checkin.py              # AnyRouter / AgentRouter 核心签到引擎
├── cli.py                  # CLI 入口，支持 run / list / test
├── core/                   # 配置、浏览器自动化与会话续期、代理、GitHub 会话导入、后端通知
├── web/                    # FastAPI 面板、SQLite 数据层、APScheduler 调度、前端模板
├── deploy/
│   ├── systemd/            # 宿主机定时兜底与失败补跑、Xvfb、会话看护单元
│   ├── ops/                # 会话看护、连续失败告警与健康自检脚本
│   ├── vnc/                # 按需启停的 noVNC + Chromium 首次登录模板
│   └── backup/             # 一致性快照 + 加密归档（restic / 中转校验两条路线）与定时器
├── tests/                  # 签到判定、状态探测、限流与幂等回归测试
└── docs/                   # 生产部署、VNC 登录与排障手册
```

## 进阶文档

- [生产部署与定时/备份配置](docs/DEPLOYMENT.md)
- [使用临时 VNC 完成首次登录与会话续期](docs/VNC-LOGIN.md)
- [常见问题与排查手册](docs/TROUBLESHOOTING.md)

## 致谢与许可

本项目在初始框架与部分浏览器/通知实现上参考了以下开源项目，并在长期自用中针对 AnyRouter 与 AgentRouter 做了大量魔改：

- [millylee/anyrouter-check-in](https://github.com/millylee/anyrouter-check-in)
- [shenhao-stu/anyrouter-check-in](https://github.com/shenhao-stu/anyrouter-check-in)
- [wmfan2002-cloud/anyrouter-check](https://github.com/wmfan2002-cloud/anyrouter-check)
- [btpp03/agentrouter-checkin](https://github.com/btpp03/agentrouter-checkin)
- [jiang7f/checkin-agentrouter](https://github.com/jiang7f/checkin-agentrouter)
- [rakuyoMo/autocheck-anyrouter](https://github.com/rakuyoMo/autocheck-anyrouter)

代码采用 [MIT License](LICENSE) 开源。
