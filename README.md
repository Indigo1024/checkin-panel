# checkin-panel

面向 **AnyRouter** 与 **AgentRouter** 的自动签到与余额管理面板，附带 Web 管理界面、定时调度、失败自动补跑及宿主机运维模板。

两个站点的域名分别是 `anyrouter.top` 和 `agentrouter.org`。

> 项目聚焦这两个站点的实际签到与风控特点做了深度适配；面板内虽保留了「自定义 Provider」入口以尝试兼容其他 NewAPI / OneAPI 站点，但未逐一实测，不保证开箱即用。

## 实际适配的核心能力

### 1. AnyRouter
- 站点域名 `anyrouter.top`，适配新版前端的 `/sign-in`、`/dashboard/overview`、`/profile` 页面与 `POST /api/user/checkin` 接口。
- 通过有头 Chromium 配合宿主机 Xvfb 过阿里云 ESA WAF 挑战，直接点击页面「立即签到」按钮，由前端自身携带内存 JWT 发请求，等待按钮真实渲染后再点击。
- 监听页面自身发出的 `/api/user/self` 与 `/api/user/checkin` 响应读取最新余额与今日签到状态，避免裸 `fetch` 返回 `401` 或读取过期的 `localStorage.user` 快照。
- 签到结果只认客观凭证：接口返回 `quota_awarded`、额度总额增加或页面状态确认 `checked_in_today` 才计入成功；接口声称已签但无额度证据时记为存疑 `already_checked_in_unverified`，不计入成功并交由补跑复验。
- 遇到直连 `403 http_ratelimit` 时自动记为 `deferred`，即限流延后，并尝试代理兜底，不把限流误判成账号掉线。
- 遇到站点 `429 Too Many Requests` 时同样归为 `deferred`，交给补跑分时段处理。

### 2. AgentRouter
- 站点域名 `agentrouter.org`。
- 针对「无独立签到接口、每日额度随登录事件发放」的机制，支持 GitHub OAuth、LinuxDO OAuth、邮箱密码与 Cookie / `sk-` 令牌模式。
- OAuth 重登前先保存站点会话快照；若第三方会话失效则自动回滚快照兜底，避免误清原本可用的站点登录态。
- 签到判定以客观凭据为准：仅在额度增加或本轮真实登录触发 `checked_in` 时计入成功，不再把「今天登录过」直接当成今日已签，避免被历史快照误导。
- 针对 WAF 边缘节点偶发空响应或代理链路抖动，OAuth 构造参数读取支持空包重试，用户信息查询优先直连、代理仅作兜底。
- **会话自动续期，减少人工重登**：
  - **LinuxDO**：登录态分两套，`linux.do` 论坛靠 `_t`，OAuth 授权服务 `connect.linux.do` 靠 `auth.session-token`（有效期约 2 个月，签到成功后仍保留）。`_t` 过期被弹回登录页时，自动改用 `connect.linux.do` 会话直连 authorize 页点「允许」完成续期；每次成功 OAuth 后还会把三域会话写回 `login-captures/*-final.json` 存档，留作下次兜底。**AgentRouter 与 AnyRouter 的 LinuxDO 账号都适用**（AnyRouter 走独立登录路径，同样接了这套兜底与存档刷新）。
  - **GitHub**：`user_session` 是 14 天有效期且不随登录页滑动；实测访问 `github.com` 首页会在临近到期时重新签发。每次 GitHub 登录前先做一次 keepalive 访问并打印剩余天数，保证 14 天窗口内一定会续上。
  - 探测 `connect.linux.do` 会话时会先过 Cloudflare 挑战：被 CF 挡成空白页按「无法判定」处理，交给 authorize 流程去试，不会误报成会话失效。
- **429 限流与应用层失败严格区分**：`/api/oauth/state` 返回 429 时，OAuth 参数会以 15s 到 60s 的退避重试，若仍不通则直接标 `deferred` 交给补跑，**不会回退到已失效的旧快照**。旧快照在限流期间接上去必然读出 `401`，会把限流伪装成账号掉线。

### 3. Web 面板与调度
- **响应式 Web 管理页**，基于 FastAPI + Tailwind CSS：支持仪表盘总览、账号增删改/启停/手动签到、Provider 配置、执行日志筛选与折叠分页、在线修改 Cron 周期。
- **防并发撞车**：定时主跑、systemd 补跑、Web 手动单号签到与 CLI 单号执行统一走进程内锁加跨进程文件锁 `./data/.checkin-run.lock`，串行执行，并支持通过 `CHECKIN_ACCOUNT_GAP` 设置账号间隔。
- **后端失败告警**，可选，前端无配置页：通知能力在后端 `core/notify.py` 实现，**前端没有通知设置界面**。在 `.env` 填写对应环境变量即生效：Web 面板调度仅在某轮存在失败账号时推送；`docker-compose.yml` 已透传 Telegram、钉钉、飞书、企业微信、PushPlus、Server酱、Bark 等通道，不配则静默跳过。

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
| `TELEGRAM_BOT_TOKEN` 等通知变量 | 可选后端告警通道，详见 `.env.example`，前端无配置界面 | 空 |

## 目录结构

```
.
├── checkin.py              # AnyRouter / AgentRouter 核心签到引擎
├── cli.py                  # CLI 入口，支持 run / list / test
├── core/                   # 配置、浏览器自动化、代理、GitHub 会话导入、后端通知
├── web/                    # FastAPI 面板、SQLite 数据层、APScheduler 调度、前端模板
├── deploy/
│   ├── systemd/            # 宿主机定时兜底与失败补跑、Xvfb、会话看护单元
│   ├── ops/                # 会话看护、连续失败告警与健康自检脚本
│   ├── vnc/                # 按需启停的 noVNC + Chromium 首次登录模板
│   └── backup/             # 一致性快照 + 加密归档（restic / 中转校验两条路线）与定时器
├── tests/                  # 签到判定、状态探测与代理重试回归测试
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
