"""代理配置：读取环境变量并供浏览器 / HTTP 客户端使用。"""

from __future__ import annotations

import os
from urllib.parse import unquote, urlparse


def get_proxy_server(*, use_proxy: bool = True) -> str | None:
    """按平台配置读取 CHECKIN_PROXY_URL；use_proxy=False 时不返回代理地址。"""
    if not use_proxy:
        return None
    server = os.getenv('CHECKIN_PROXY_URL', '').strip()
    return server or None


# GitHub 相关域名一律直连：GitHub 会话是在「直连 IP」（VNC 登录）上创建的，
# 如果日常签到让 GitHub 走代理（出口 IP 与创建时不同），GitHub 风控会在 1~2 天内
# 吊销会话（实测两次）。绕过代理后 GitHub 始终看到同一个出口 IP。
GITHUB_BYPASS = (
    'github.com,*.github.com,githubusercontent.com,*.githubusercontent.com,'
    'githubassets.com,*.githubassets.com'
)


def get_playwright_proxy(*, use_proxy: bool = True) -> dict[str, str] | None:
    """构造 Playwright proxy 参数（凭据从 URL 中拆分）。"""
    server = get_proxy_server(use_proxy=use_proxy)
    if not server:
        return None

    parsed = urlparse(server)
    if parsed.username:
        proxy: dict[str, str] = {
            'server': f'{parsed.scheme}://{parsed.hostname}:{parsed.port or 80}',
            'username': unquote(parsed.username),
            'password': unquote(parsed.password or ''),
            'bypass': GITHUB_BYPASS,
        }
        return proxy
    return {'server': server, 'bypass': GITHUB_BYPASS}
