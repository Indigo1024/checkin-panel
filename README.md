# checkin-panel

面向 NewAPI / OneAPI 及其衍生站点（内置 `anyrouter`、`agentrouter`，支持自定义 Provider）的自动签到与余额管理面板。支持 Cookie / API 令牌、邮箱密码、GitHub OAuth、LinuxDO 持久化浏览器登录态，自带 Web 管理界面、定时调度、失败自动补跑与多通道通知。

## 功能一览

- **多种认证方式**：Cookie / `sk-` API 令牌、无头/有头浏览器邮箱密码登录、GitHub OAuth（支持导入浏览器会话）、LinuxDO 持久化浏览器 Profile。
- **Web 管理面板**：FastAPI + Tailwind CSS 响应式界面，支持桌面与手机端操作；提供账号管理、自定义 Provider、执行日志筛选与折叠分页、在线调整 Cron 周期。
- **签到稳定性设计**：
  - 24 小时自然周期，不做本地「今日已签」硬拦截，以服务端响应与登录/余额变化为准。
  - 串行调度 + 账号间隔（`CHECKIN_ACCOUNT_GAP`）+ 跨进程文件锁，避免同 Profile 并发冲突。
  - 遇到限流或瞬时网络波动自动记为 `deferred`（限流延后），交给后续补跑轮次处理。
  - 重登前保留会话快照，第三方授权失败时回滚，避免误清有效登录态。
- **多通道通知**：支持 Email、Telegram、钉钉、飞书、企业微信、Bark、PushPlus、Server 酱、Gotify。
- **运维配套**：仓库自带 `systemd` 兜底/补跑定时器、按需启停 `noVNC` 登录模板和基于 `restic` 的停机一致性备份脚本。

## 快速开始

要求本机已安装 Docker 与 Docker Compose（v2）。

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

启动后访问 `http://127.0.0.1:8091`（可通过 `.env` 中的 `PANEL_PORT` 修改端口），或检查健康接口：

```bash
curl http://127.0.0.1:8091/healthz
# {"ok":true}
```

> 首次构建会拉取 Playwright Chromium 及中文字体，镜像约 2.5 GB，耗时取决于网络速度。

## 常用 CLI 命令

面板模式直接读写 `./data/checkin.db`，可在容器内通过 `cli.py` 手动触发或排查：

```bash
# 查看已配置的 Provider
docker compose exec checkin python cli.py list

# 手动跑全部启用账号
docker compose exec checkin python cli.py run

# 只跑第 1 个启用账号（按数据库 id 排序的 1-based 序号）
docker compose exec checkin python cli.py run --account 1

# 仅补跑当天尚未成功的账号
docker compose exec checkin python cli.py run --retry-only

# 测试指定 Provider 连通性与 WAF Cookie 获取
docker compose exec checkin python cli.py test anyrouter
```

## 环境变量说明

完整示例见 [`.env.example`](.env.example)，常用项如下：

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `ADMIN_PASSWORD` | Web 面板登录密码（必填） | 无 |
| `SECRET_KEY` | 登录 Cookie 签名密钥 | `change-me-please` |
| `PANEL_TITLE` | 面板标题 | `签到管理` |
| `PANEL_PORT` | 宿主机映射端口 | `8091` |
| `TZ` | 容器时区 | `Asia/Shanghai` |
| `CHECKIN_PROXY_URL` | 出口代理，支持 `http://` 与 `socks5://` | 空 |
| `CHECKIN_HEADLESS` | 浏览器是否默认无头运行 | `true` |
| `CHECKIN_HEADED_ACCOUNTS` | 需走有头模式的账号名（逗号分隔，配合宿主机 Xvfb） | 空 |
| `CHECKIN_ACCOUNT_ALIASES` | 显示名到 Profile 目录名的 JSON 映射 | 空 |
| `CHECKIN_CDP_HOST` / `CHECKIN_CDP_PORTS` | 复用宿主机已开 CDP 浏览器端口（JSON 映射） | `host.docker.internal` / 空 |
| `CHECKIN_ACCOUNT_GAP` | 连续跑多个账号时的间隔秒数 | `45` |
| `CHECKIN_RETRY_ROUND_LIMIT` | 单轮补跑最多处理的账号数（`0` 不限） | `3` |

## 目录结构

```
.
├── checkin.py              # 核心签到引擎（支持独立运行与 Web 层复用）
├── cli.py                  # CLI 入口（run / list / test）
├── core/                   # 配置、浏览器自动化、代理、GitHub 会话导入、通知
├── web/                    # FastAPI 面板、SQLite 数据层、APScheduler 调度、模板
├── deploy/
│   ├── systemd/            # 宿主机定时兜底与失败补跑单元
│   ├── vnc/                # 按需启停的 noVNC + Chromium 登录模板
│   └── backup/             # 基于 restic 的一致性备份脚本与定时器
└── docs/                   # 部署、VNC 登录与排障文档
```

## 进阶文档

- [生产部署与定时/备份配置](docs/DEPLOYMENT.md)
- [使用临时 VNC 完成首次登录与续期](docs/VNC-LOGIN.md)
- [常见问题与排查手册](docs/TROUBLESHOOTING.md)

## 致谢与许可

本项目在浏览器自动化、面板与通知能力上参考并整合了以下开源项目的思路与实现：

- [millylee/anyrouter-check-in](https://github.com/millylee/anyrouter-check-in)
- [shenhao-stu/anyrouter-check-in](https://github.com/shenhao-stu/anyrouter-check-in)
- [wmfan2002-cloud/anyrouter-check](https://github.com/wmfan2002-cloud/anyrouter-check)
- [btpp03/agentrouter-checkin](https://github.com/btpp03/agentrouter-checkin)
- [jiang7f/checkin-agentrouter](https://github.com/jiang7f/checkin-agentrouter)
- [rakuyoMo/autocheck-anyrouter](https://github.com/rakuyoMo/autocheck-anyrouter)

代码采用 [MIT License](LICENSE) 开源。
