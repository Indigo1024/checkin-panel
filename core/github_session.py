"""GitHub 会话导入：把用户浏览器里的 github.com cookies 注入服务器 profile。

背景：agentrouter 等站点「额度随登录事件发放」，每天需在服务器浏览器里完成一次
GitHub OAuth 登录；服务器侧没有 GitHub 登录态时，GitHub 会停在登录页。
用户在桌面浏览器「Copy as cURL」把已登录 github.com 的 cookies 复制过来，
本模块负责：解析 → 注入账号 profile → 用 github.com 的 meta[user-login] 验证。
"""
from __future__ import annotations

import asyncio
import json
import re
import time

_SESSION_NAMES = ('user_session', '__Host-user_session_same_site', '_gh_sess')

# Copy as cURL 里可能出现的关键 cookie 名（兜底扫描用）
_KNOWN_NAMES = (
    'user_session', '__Host-user_session_same_site', '_gh_sess', 'logged_in',
    'saved_user_sessions', '_device_id', '_octo', 'dotcom_user',
    'preferred_color_mode', 'color_mode', 'cpu_bucket', 'tz',
)

# cookie 串里可能混进来的属性名（不是 cookie，要跳过）
_ATTR_NAMES = {
    'path', 'domain', 'expires', 'max-age', 'samesite', 'secure',
    'httponly', 'priority', 'comment', 'version',
}


def _mk_cookie(name: str, value: str) -> dict:
    name = name.strip()
    value = value.strip()
    # __Host- 前缀 cookie 必须 host-only + path=/ + secure，否则浏览器拒收
    domain = 'github.com' if name.startswith('__Host-') else '.github.com'
    http_only = name in _SESSION_NAMES or name.startswith('__Host-')
    return {
        'name': name,
        'value': value,
        'domain': domain,
        'path': '/',
        'secure': True,
        'httpOnly': http_only,
        'sameSite': 'Lax',
        'expires': time.time() + 60 * 24 * 3600,
    }


def parse_cookie_input(raw: str) -> list[dict]:
    """解析用户粘贴内容：cURL / cookie 串 / Cookie-Editor JSON / cookies.txt。"""
    raw = (raw or '').strip()
    if not raw:
        return []

    # 1) JSON（Cookie-Editor / EditThisCookie 导出）
    if raw.startswith('[') or raw.startswith('{'):
        try:
            data = json.loads(raw)
            items = data if isinstance(data, list) else data.get('cookies', [])
            out = [
                _mk_cookie(str(i.get('name')), str(i.get('value') or ''))
                for i in items
                if isinstance(i, dict) and i.get('name')
                and 'github' in str(i.get('domain') or 'github.com')
            ]
            if out:
                return out
        except Exception:
            pass

    # 2) Netscape cookies.txt（制表符分隔）
    pairs: list[tuple[str, str]] = []
    if '\t' in raw:
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            parts = line.split('\t')
            if len(parts) >= 7 and 'github.com' in parts[0]:
                pairs.append((parts[5].strip(), parts[6].strip()))
        if pairs:
            return [_mk_cookie(n, v) for n, v in pairs if n and v]

    # 3) cURL：抽 cookie 请求头 / -b 参数（取最长的一段）
    cookie_str = ''
    for m in re.finditer(r"""(?:-H|--header)\s+(['"])(.*?)\1""", raw, flags=re.S):
        header = m.group(2)
        if header.lower().lstrip().startswith('cookie:'):
            value = header.split(':', 1)[1].strip()
            if len(value) > len(cookie_str):
                cookie_str = value
    if not cookie_str:
        m = re.search(r"""(?:-b|--cookie)\s+(['"])(.*?)\1""", raw, flags=re.S)
        if m:
            cookie_str = m.group(2)

    # 4) 纯 cookie 串（a=1; b=2; ...）
    if not cookie_str and '=' in raw and 'curl' not in raw.lower():
        cookie_str = raw

    if cookie_str:
        for part in cookie_str.split(';'):
            part = part.strip()
            if '=' in part:
                name, value = part.split('=', 1)
                pairs.append((name.strip(), value.strip()))

    # 兜底：已知名字直接正则扫描（应对转义/换行奇怪的粘贴）
    for name in _KNOWN_NAMES:
        if any(n == name for n, _ in pairs):
            continue
        m = re.search(re.escape(name) + r"""=([^;'"\s\\]+)""", raw)
        if m:
            pairs.append((name, m.group(1)))

    seen: dict[str, str] = {}
    for name, value in pairs:
        name, value = name.strip(), value.strip()
        if not name or not value or name.lower() in _ATTR_NAMES:
            continue
        seen[name] = value
    return [_mk_cookie(n, v) for n, v in seen.items()]


def _has_session_cookie(cookies: list[dict]) -> bool:
    return any(c['name'] in _SESSION_NAMES for c in cookies)


async def _verify_github_login(page) -> tuple[bool, str]:
    """打开 github.com，用 meta[user-login] 判断登录态；返回 (ok, 用户名或错误信息)。"""
    last_err = ''
    for attempt in range(1, 4):
        try:
            await page.goto('https://github.com/', wait_until='domcontentloaded', timeout=60_000)
            await asyncio.sleep(2.5)
            info = await page.evaluate(
                """() => {
                    const m = document.querySelector('meta[name="user-login"]');
                    return { login: m ? (m.content || '') : '', title: document.title };
                }"""
            )
            login = (info.get('login') or '').strip()
            if login:
                return True, login
            last_err = f'未识别到登录用户（第 {attempt}/3 次）'
        except Exception as exc:  # nosec B110
            last_err = f'页面加载失败: {str(exc)[:80]}'
        await asyncio.sleep(2)
    return False, last_err or 'GitHub 登录态验证失败'


async def _with_account_browser(account_row: dict, cookies: list[dict] | None):
    """启动账号 profile 浏览器（与签到同配置），可选注入 cookies，然后验证登录态。"""
    from core.browser import load_browser_login_settings, launch_login_context, prepare_browser_page
    from web.scheduler import _build_app_config

    built = await _build_app_config(account_row['provider'])
    if not built:
        raise RuntimeError(f"provider 配置缺失: {account_row.get('provider')}")
    _app_config, provider_config = built
    settings = load_browser_login_settings(
        account_row['name'], account_row['provider'], persist_profile=True
    )
    context = await launch_login_context(settings, use_proxy=provider_config.use_proxy)
    try:
        if cookies:
            # 先清掉 profile 里已有的 github 域 cookie：旧会话可能已死，且同名不同域的
            # 新旧 cookie 并存时服务端可能读到旧值 → 导入看似成功实则无效。
            existing = await context.cookies()
            stale = [c for c in existing if 'github.com' in (c.get('domain') or '')]
            if stale:
                try:
                    for c in stale:
                        await context.clear_cookies(name=c['name'], domain=c['domain'], path=c['path'])
                except TypeError:  # 旧版 Playwright 不支持过滤参数
                    pass
                remaining = [
                    c for c in await context.cookies() if 'github.com' in (c.get('domain') or '')
                ]
                if remaining:  # 过滤清除未生效 → 全清后回填非 github cookie
                    keep = [c for c in existing if 'github.com' not in (c.get('domain') or '')]
                    await context.clear_cookies()
                    if keep:
                        await context.add_cookies([
                            {k: v for k, v in c.items() if k in (
                                'name', 'value', 'domain', 'path', 'expires', 'httpOnly', 'secure', 'sameSite'
                            )} for c in keep
                        ])
                print(f'[INFO] github-session import: cleared {len(stale)} stale github cookie(s)')
            await context.add_cookies(cookies)
        page = await context.new_page()
        await prepare_browser_page(page)
        return await _verify_github_login(page)
    finally:
        await context.close()


async def import_github_session(account_row: dict, raw: str) -> tuple[bool, str]:
    """解析 + 注入 + 验证。成功返回 (True, github用户名)。"""
    cookies = parse_cookie_input(raw)
    if not cookies:
        return False, '没解析到 github cookie：请用「Copy as cURL」或粘贴 cookie 串 / JSON 导出'
    if not _has_session_cookie(cookies):
        return False, '缺少会话 cookie（user_session）—— 请确认在已登录 github.com 的浏览器里复制'
    try:
        ok, msg = await _with_account_browser(account_row, cookies)
    except Exception as exc:
        return False, f'浏览器执行失败: {str(exc)[:120]}'
    if ok:
        return True, msg
    return False, f'验证失败：{msg}（cookie 可能已失效，请重新从已登录浏览器复制）'


async def check_github_session(account_row: dict) -> tuple[bool, str]:
    """只检查当前 profile 的 GitHub 登录态。"""
    try:
        return await _with_account_browser(account_row, None)
    except Exception as exc:
        return False, f'浏览器执行失败: {str(exc)[:120]}'
