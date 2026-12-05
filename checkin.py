#!/usr/bin/env python3
"""
多平台公益站自动签到 - 核心签到逻辑

整合来源：
- millylee/anyrouter-check-in        → 基础架构（浏览器登录 + WAF cookies + 双模式认证）
- shenhao-stu/anyrouter-check-in     → 浏览器内 fetch 执行签到（TLS 指纹绕过）+ 重试 + 404 fallback
- wmfan2002-cloud/anyrouter-check    → Web 面板 + WAF cookie 缓存
- btpp03/agentrouter-checkin         → AgentRouter 轻量签到（查询自动签到）
- jiang7f/checkin-agentrouter        → 退出登录 + 重登（GitHub OAuth 强制流程）
- rakuyoMo/autocheck-anyrouter       → 通知增强

特殊逻辑实现：
1. 退出登录再重新登录 → reset_provider_auth_state() + force_relogin 参数
2. 每天刷新页面       → warmup_page() 页面预热 + reload
3. AgentRouter WAF    → 代理优先 + 浏览器模式兜底
4. 签到 24h 周期      → 响应消息解析 + 非 0 点重置兼容
"""

from __future__ import annotations

import time

from pathlib import Path
import asyncio
import hashlib
import json
import os
import sys
from datetime import datetime

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(line_buffering=True)

import httpx

from core.browser import (
    BrowserLoginResult,
    has_session_cookie,
    is_logged_in,
    launch_login_context,
    load_browser_login_settings,
    resolve_browser_account_name,
    navigate_login_page,
    perform_github_oauth_login,
    prepare_browser_page,
    reset_provider_auth_state,
    save_login_screenshot,
    take_pending_screenshots,
    verify_browser_login,
    wait_for_waf_ready,
    warmup_page,
)
from core.config import AccountConfig, AppConfig, load_accounts_config
from core.debug import debug_print, is_debug_enabled
from core.notify import notify
from core.proxy import get_playwright_proxy, get_proxy_server

BALANCE_HASH_FILE = os.getenv('CHECKIN_STATE_DIR', '.') + '/balance_hash.txt'
NEW_API_CHECKIN_PATH = '/api/user/checkin'
MAX_RETRIES = int(os.getenv('CHECKIN_MAX_RETRIES', '2'))
RETRY_DELAY = int(os.getenv('CHECKIN_RETRY_DELAY', '5'))

# WAF 挑战特征
WAF_CHALLENGE_KEYWORDS = ('var arg1=', 'acw_sc__v2', '请进行验证', 'Access denied', 'verify you are human')

# 已签到特征
ALREADY_CHECKED_KEYWORDS = (
    '已经签到', '已签到', '重复签到', '今日已签', 'already checked', 'already signed', 'checked_in',
)


def load_balance_hash():
    try:
        if os.path.exists(BALANCE_HASH_FILE):
            with open(BALANCE_HASH_FILE, encoding='utf-8') as f:
                return f.read().strip()
    except Exception:  # nosec B110
        pass
    return None


def save_balance_hash(balance_hash):
    try:
        with open(BALANCE_HASH_FILE, 'w', encoding='utf-8') as f:
            f.write(balance_hash)
    except Exception as e:
        print(f'[WARN] Failed to save balance hash: {e}')


def generate_balance_hash(balances):
    simple = (
        {k: {'quota': v.get('quota'), 'used': v.get('used')} for k, v in balances.items()} if balances else {}
    )
    payload = json.dumps(simple, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]


def parse_cookies(cookies_data):
    if isinstance(cookies_data, dict):
        return cookies_data
    if isinstance(cookies_data, str):
        cookies_dict = {}
        for cookie in cookies_data.split(';'):
            if '=' in cookie:
                key, value = cookie.strip().split('=', 1)
                cookies_dict[key] = value
        return cookies_dict
    return {}


def is_waf_challenge_response(text: str) -> bool:
    """检测响应是否为 WAF JS 挑战页（阿里云 ESA / Cloudflare）。"""
    if not text:
        return False
    sample = text[:2000].lower()
    return any(kw.lower() in sample for kw in WAF_CHALLENGE_KEYWORDS)


def is_already_checked_message(message: str | None) -> bool:
    if not message:
        return False
    text = str(message).strip().lower()
    return any(kw.lower() in text for kw in ALREADY_CHECKED_KEYWORDS)


# ─────────────────────────── WAF cookie 获取 ───────────────────────────


async def get_waf_cookies_with_browser(
    account_name: str,
    login_url: str,
    required_cookies: list[str],
    *,
    use_proxy: bool = False,
) -> dict | None:
    """使用浏览器获取 WAF cookies（阿里云 ESA acw_tc 等）。

    通过 Playwright 无头 Chromium 访问登录页，等待 WAF 挑战通过后抓取 cookie。
    """
    print(f'[PROCESSING] {account_name}: Starting browser to get WAF cookies...')

    from playwright.async_api import async_playwright

    launch_kwargs: dict = {
        'headless': True,
        'args': ['--disable-blink-features=AutomationControlled', '--disable-dev-shm-usage', '--no-sandbox'],
    }
    proxy = get_playwright_proxy(use_proxy=use_proxy)
    if proxy:
        launch_kwargs['proxy'] = proxy

    pw = await async_playwright().start()
    browser = await pw.chromium.launch(**launch_kwargs)

    try:
        context = await browser.new_context(
            user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                       '(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
            viewport={'width': 1920, 'height': 1080},
        )
        page = await context.new_page()
        await page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        await page.goto(login_url, wait_until='domcontentloaded', timeout=60_000)
        await wait_for_waf_ready(page)

        cookies = await context.cookies()
        waf_cookies = {
            c['name']: c['value']
            for c in cookies
            if c.get('name') in required_cookies and c.get('value') is not None
        }

        print(f'[INFO] {account_name}: Got {len(waf_cookies)} WAF cookies')
        missing = [c for c in required_cookies if c not in waf_cookies]

        if missing:
            print(f'[FAILED] {account_name}: Missing WAF cookies: {missing}')
            return waf_cookies or None
        print(f'[SUCCESS] {account_name}: Successfully got all WAF cookies')
        return waf_cookies

    except Exception as e:
        print(f'[FAILED] {account_name}: Error getting WAF cookies: {e}')
        return None
    finally:
        await browser.close()
        await pw.stop()


async def prepare_cookies(account_name: str, provider_config, user_cookies: dict) -> dict | None:
    """准备请求所需的 cookies（WAF cookies 与用户 cookies 合并）。"""
    waf_cookies = {}
    if provider_config.needs_waf_cookies():
        login_url = f'{provider_config.domain}{provider_config.login_path}'
        waf_cookies = await get_waf_cookies_with_browser(
            account_name, login_url, provider_config.waf_cookie_names,
            use_proxy=provider_config.use_proxy,
        )
        if not waf_cookies:
            print(f'[FAILED] {account_name}: Unable to get WAF cookies')
            return None
    else:
        print(f'[INFO] {account_name}: Bypass WAF not required, using user cookies directly')
    return {**waf_cookies, **user_cookies}


# ─────────────────────────── 浏览器登录（邮箱密码 + OAuth） ───────────────────────────


async def login_with_credentials(
    account_name: str,
    provider_config,
    provider_name: str,
    email: str,
    password: str,
    *,
    force_relogin: bool = False,
) -> BrowserLoginResult | None:
    """使用邮箱密码通过浏览器登录。

    force_relogin=True 时先清空 provider 登录态（实现「退出登录再重新登录」）。
    返回 cookies 与 api_user。
    """
    print(f'[PROCESSING] {account_name}: Logging in with email/password'
          f'{" (force re-login)" if force_relogin else ""}...')

    login_url = f'{provider_config.domain}{provider_config.login_path}'
    settings = load_browser_login_settings(
        account_name, provider_name, persist_profile=provider_config.persist_profile
    )
    timeout_ms = settings.wait_timeout_ms

    try:
        context = await launch_login_context(settings, use_proxy=provider_config.use_proxy)
    except Exception as e:
        print(f'[FAILED] {account_name}: Browser launch failed: {e}')
        return None

    page = None
    try:
        page = await context.new_page()
        await prepare_browser_page(page)

        # 特殊逻辑 #1：退出登录再重登
        if force_relogin:
            await reset_provider_auth_state(context, page, provider_config, account_name)

        # 特殊逻辑 #2：页面预热（每天刷新页面才能签到）
        await warmup_page(page, provider_config.domain, timeout_ms)

        await navigate_login_page(
            page, login_url, timeout_ms, provider=provider_name, account_name=account_name
        )

        if not await is_logged_in(page):
            if await has_session_cookie(page):
                print(f'[WARN] {account_name}: Stale session cookie, forcing email login')
            await save_login_screenshot(page, provider_name, account_name, 'before-email-login')
            from core.browser import login_with_email_form

            await login_with_email_form(
                page, email, password, timeout_ms, provider=provider_name, account_name=account_name
            )
        else:
            print(f'[INFO] {account_name}: Browser profile already logged in')

        if provider_config.oauth_flow:
            # GitHub OAuth 强制登录流程
            from core.browser import complete_github_oauth_from_page

            user_profile = await complete_github_oauth_from_page(
                context, page, provider_config, account_name, timeout_ms
            )
        else:
            console_url = f'{provider_config.domain}/console'
            user_profile = await verify_browser_login(page, console_url, timeout_ms)

        if not user_profile:
            cookies = await context.cookies()
            print(f'[FAILED] {account_name}: Login failed - /api/user/self not verified')
            debug_print(f'[INFO] {account_name}: URL={page.url}, '
                        f'cookies={[c.get("name") for c in cookies if c.get("name")]}')
            await save_login_screenshot(page, provider_name, account_name, 'not-authenticated')
            await context.close()
            return None

        cookies = await context.cookies()
        all_cookies = {
            c['name']: c['value'] for c in cookies if c.get('name') and c.get('value')
        }
        api_user = str(user_profile['id']) if user_profile.get('id') is not None else None

        print(f'[SUCCESS] {account_name}: Login successful, got {len(all_cookies)} cookies')
        await context.close()
        return BrowserLoginResult(cookies=all_cookies, api_user=api_user, user_profile=user_profile)

    except Exception as e:
        print(f'[FAILED] {account_name}: Error during login: {e}')
        if page is not None:
            await save_login_screenshot(page, provider_name, account_name, 'login-error')
        await context.close()
        return None


async def _github_oauth_login(
    account_name: str, provider_config, provider_name: str, *,
    force_relogin: bool = False, oauth_provider: str = 'github',
) -> BrowserLoginResult | None:
    """AgentRouter GitHub OAuth 强制登录（每次重新走 OAuth 以触发签到）。"""
    settings = load_browser_login_settings(
        account_name, provider_name, persist_profile=True
    )
    try:
        context = await launch_login_context(settings, use_proxy=provider_config.use_proxy)
    except Exception as e:
        print(f'[FAILED] {account_name}: Browser launch failed: {e}')
        return None

    page = None
    try:
        page = await context.new_page()
        await prepare_browser_page(page)
        if force_relogin:
            await reset_provider_auth_state(context, page, provider_config, account_name)
        await warmup_page(page, provider_config.domain, settings.wait_timeout_ms)
        result = await perform_github_oauth_login(
            context, page, provider_config, account_name, settings.wait_timeout_ms,
            oauth_provider=oauth_provider,
        )
        await context.close()
        return result
    except Exception as e:
        print(f'[FAILED] {account_name}: OAuth login error: {e}')
        if page is not None:
            await save_login_screenshot(page, provider_name, account_name, 'oauth-login-error')
        await context.close()
        return None


# ─────────────────────────── 签到执行 ───────────────────────────


async def _restore_snapshot_cookies(account_name: str, provider_config) -> dict | None:
    """把登录失败前保存的站点会话快照恢复成一个 cookie 字典，供后续 HTTP 签到使用。

    只读快照（browser._SESSION_SNAPSHOT），不凭空造凭据；没有快照或域名不符就返回 None，
    上层继续按原有流程处理（最终判失败，不伪装成功）。
    """
    try:
        from core import browser as _browser
        snap = getattr(_browser, '_SESSION_SNAPSHOT', None)
    except Exception:  # nosec B110
        return None
    if not snap or snap.get('domain') != provider_config.domain:
        return None
    cookies = {}
    for c in snap.get('cookies') or []:
        name, value = c.get('name'), c.get('value')
        if name and value:
            cookies[name] = value
    if not cookies.get('session'):
        print(f'[INFO] {account_name}: 快照里没有可用站点 session')
        return None
    print(f'[INFO] {account_name}: 快照恢复 {len(cookies)} 个 cookie（含 session）')
    return cookies


def _login_event_is_fresh(login_at: int | None, window_seconds: int = 900) -> bool:
    """本轮登录事件是否新鲜：last_login_time 落在最近 window 秒内。

    站点把每日签到额度挂在「登录事件」上，last_login_time 会随真实登录更新。
    用它判断能挡住「读了昨天快照就报成功」的误判。
    """
    if not login_at:
        return False
    try:
        return abs(time.time() - int(login_at)) <= window_seconds
    except Exception:  # nosec B110
        return False


def _login_event_is_today(login_at: int | None) -> bool:
    """last_login_time 是否落在今天（本地日期）。用于认定「今天确实签过了」。"""
    if not login_at:
        return False
    try:
        return time.strftime('%Y-%m-%d', time.localtime(int(login_at))) == time.strftime('%Y-%m-%d')
    except Exception:  # nosec B110
        return False


def _balance_increased(info_before: dict | None, info_after: dict | None) -> bool:
    """余额是否比登录前增加（签到成功的客观证据）。"""
    if not info_before or not info_after:
        return False
    before, after = info_before.get('quota'), info_after.get('quota')
    if before is None or after is None:
        return False
    try:
        return float(after) > float(before)
    except Exception:  # nosec B110
        return False


def _profile_to_info(profile: dict) -> dict:
    """把浏览器会话里的用户数据转成 get_user_info 的结构（HTTP 兜底）。

    quota 缺失（WAF 挡住 /api/user/self，只剩登录回调数据）时返回 None，UI 显示 '-'，不编造余额。
    """
    raw_quota = profile.get('quota')
    quota = round(raw_quota / 500000, 2) if raw_quota else None
    raw_used = profile.get('used_quota')
    used_quota = round(raw_used / 500000, 2) if raw_used else None
    display = (f'[MONEY] Balance: ${quota}, Used: ${used_quota} (browser session)'
               if quota is not None else '[MONEY] 余额未知（/api/user/self 被 WAF 挑战，已用登录事件确据）')
    return {
        'success': True,
        'quota': quota,
        'used_quota': used_quota,
        'checked_in': profile.get('checked_in'),
        'last_login_time': profile.get('last_login_time'),
        'display': display,
        '_balance_unknown': quota is None,
    }


def get_user_info(client, headers, user_info_url: str):
    last_error = 'unknown'
    direct_tried = False
    for attempt in range(1, 3):
        try:
            response = client.get(user_info_url, headers=headers, timeout=30)
        except Exception as e:
            return {'success': False, 'error': f'Failed: {str(e)[:80]}'}
        if response.status_code == 200 and not is_waf_challenge_response(response.text):
            try:
                data = response.json()
            except ValueError:
                # 偶发：200 但返回非 JSON（WAF 夹页 / 空响应）→ 先试直连，再短暂等待重试
                last_error = f'Failed: non-JSON 200 response {response.text[:50]!r}'
                print(f'[WARN] user info non-JSON 200 (attempt {attempt}/2): {response.text[:60]!r}')
                if not direct_tried:
                    direct_tried = True
                    direct = _direct_user_info(user_info_url, headers, dict(client.cookies))
                    if direct:
                        print('[INFO] user info: 代理读取被挡（非 JSON 页）→ 改直连读取成功')
                        return direct
                time.sleep(1.5)
                continue
            if data.get('success'):
                return _user_info_from_payload(data)
            return {'success': False, 'error': 'API returned success=false'}
        if is_waf_challenge_response(response.text):
            # 代理出口 IP 被 WAF 盯上时，直连往往能过（实测 agentrouter 的 LinuxDO 账号：
            # 走代理 → aliyun_waf 挑战页；直连 → 正常 JSON）。
            if not direct_tried:
                direct_tried = True
                direct = _direct_user_info(user_info_url, headers, dict(client.cookies))
                if direct:
                    print('[INFO] user info: WAF 挑战 → 改直连读取成功')
                    return direct
            return {'success': False, 'error': 'WAF challenge', '_waf_challenge': True}
        return {'success': False, 'error': f'HTTP {response.status_code}'}
    return {'success': False, 'error': last_error}


def _user_info_from_payload(data: dict) -> dict:
    """把 /api/user/self 的 JSON 解析成统一的 user info 结构。"""
    user_data = data.get('data', {})
    quota = round(user_data.get('quota', 0) / 500000, 2)
    used_quota = round(user_data.get('used_quota', 0) / 500000, 2)
    return {
        'success': True,
        'quota': quota,
        'used_quota': used_quota,
        'checked_in': user_data.get('checked_in'),
        'last_login_time': user_data.get('last_login_time'),
        'display': f'[MONEY] Balance: ${quota}, Used: ${used_quota}',
    }


def _direct_user_info(user_info_url: str, headers: dict, cookies: dict) -> dict | None:
    """直连（不走代理）读一次用户信息；失败返回 None。"""
    try:
        with httpx.Client(http2=True, timeout=30.0, follow_redirects=True, cookies=cookies) as direct:
            r = direct.get(user_info_url, headers=headers, timeout=30)
        if r.status_code == 200 and not is_waf_challenge_response(r.text):
            data = r.json()
            if data.get('success'):
                return _user_info_from_payload(data)
    except Exception as exc:  # nosec B110
        print(f'[INFO] user info direct retry failed: {str(exc)[:80]}')
    return None


def _extra_response_claims_success(text: str) -> bool:
    return 'success' in text.lower()


def execute_check_in(client, account_name: str, provider_config, headers: dict) -> tuple[bool, str]:
    """执行签到请求（适配 one-api sign_in 与 new-api checkin，含 404 fallback 与重试）。"""
    print(f'[NETWORK] {account_name}: Executing check-in')

    checkin_headers = headers.copy()
    checkin_headers.update({'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest'})
    sign_in_path = provider_config.sign_in_path or provider_config.checkin_path
    url = f'{provider_config.domain}{sign_in_path}'

    last_error = ''
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = client.post(url, headers=checkin_headers, timeout=30)
            print(f'[RESPONSE] {account_name}: HTTP {response.status_code}')

            if response.status_code == 404 and sign_in_path != NEW_API_CHECKIN_PATH:
                fallback_url = f'{provider_config.domain}{NEW_API_CHECKIN_PATH}'
                print(f'[INFO] {account_name}: 404, fallback → {NEW_API_CHECKIN_PATH}')
                response = client.post(fallback_url, headers=checkin_headers, timeout=30)
                print(f'[RESPONSE] {account_name}: Fallback HTTP {response.status_code}')

            if response.status_code == 200:
                if is_waf_challenge_response(response.text):
                    last_error = 'WAF challenge detected'
                    print(f'[WARN] {account_name}: {last_error}')
                else:
                    try:
                        result = response.json()
                        msg = result.get('msg') or result.get('message') or ''
                        if result.get('ret') == 1 or result.get('code') == 0 or result.get('success') \
                                or result.get('data') is True or result.get('data') is None:
                            print(f'[SUCCESS] {account_name}: Check-in successful! {msg}'.strip())
                            return True, msg
                        if is_already_checked_message(msg):
                            print(f'[SUCCESS] {account_name}: Already checked in today')
                            return True, msg
                        print(f'[FAILED] {account_name}: Check-in failed - {msg}')
                        last_error = msg or 'unknown response'
                    except json.JSONDecodeError:
                        if _extra_response_claims_success(response.text):
                            print(f'[SUCCESS] {account_name}: Check-in successful! (text)')
                            return True, ''
                        last_error = 'Invalid response format'
            elif response.status_code in (401, 403):
                last_error = f'Auth failed HTTP {response.status_code}'
                print(f'[FAILED] {account_name}: {last_error}（可能需要重新登录）')
            else:
                last_error = f'HTTP {response.status_code}'

            if attempt < MAX_RETRIES:
                print(f'[RETRY] {account_name}: {last_error}, retry in {RETRY_DELAY}s ({attempt}/{MAX_RETRIES})')
                import time as _time
                _time.sleep(RETRY_DELAY)
        except Exception as e:
            last_error = str(e)[:80]
            print(f'[WARN] {account_name}: Request error: {last_error}')
            if attempt < MAX_RETRIES:
                print(f'[RETRY] {account_name}: retry in {RETRY_DELAY}s ({attempt}/{MAX_RETRIES})')
                import time as _time
                _time.sleep(RETRY_DELAY)

    print(f'[FAILED] {account_name}: Check-in failed after {MAX_RETRIES} attempts - {last_error}')
    return False, last_error


def run_check_in_requests(
    all_cookies: dict,
    account: AccountConfig,
    account_name: str,
    provider_config,
    *,
    api_user_override: str | None = None,
    use_proxy: bool = False,
    login_checked_in: bool | None = None,
    fallback_profile: dict | None = None,
    login_at: int | None = None,
) -> tuple[bool, dict | None, dict | None]:
    """执行 HTTP 签到（同步）。"""
    try:
        client_kwargs: dict = {'http2': True, 'timeout': 30.0, 'follow_redirects': True}
        proxy_url = get_proxy_server(use_proxy=use_proxy)
        if proxy_url:
            client_kwargs['proxy'] = proxy_url
            print(f'[INFO] {account_name}: HTTP proxy enabled')
        elif use_proxy:
            print(f'[WARN] {account_name}: Provider requires proxy but CHECKIN_PROXY_URL missing')

        # API 令牌模式：cookies 字段里存 {"api_key": "sk-..."}（手机端最容易获取的凭据，
        # 站点控制台「个人设置 → 生成令牌」复制即可，无需书签/控制台）
        api_key = (all_cookies or {}).pop('api_key', None)
        with httpx.Client(**client_kwargs) as client:
            client.cookies.update(all_cookies)
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                              '(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
                'Accept': 'application/json, text/plain, */*',
                'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
                'Referer': provider_config.domain,
                'Origin': provider_config.domain,
                'Connection': 'keep-alive',
                'Sec-Fetch-Dest': 'empty',
                'Sec-Fetch-Mode': 'cors',
                'Sec-Fetch-Site': 'same-origin',
            }
            api_user = api_user_override or account.api_user
            # 浏览器会话数据里拿到的用户 id 也可当 New-Api-User 头用（WAF 挑战后 cookie 有效、
            # 但缺该头会被站点以 401「未提供 New-Api-User」拒绝）
            if not api_user and fallback_profile and fallback_profile.get('id') is not None:
                api_user = str(fallback_profile['id'])
            if api_user:
                headers[provider_config.api_user_key] = api_user
            if api_key:
                headers['Authorization'] = f'Bearer {api_key}'
                print(f'[INFO] {account_name}: using API token auth')

            user_info_url = f'{provider_config.domain}{provider_config.user_info_path}'
            info_before = get_user_info(client, headers, user_info_url)
            if not info_before.get('success') and fallback_profile:
                # HTTP 路径偶发被 WAF 夹页/空响应挡住 → 用浏览器会话里的用户信息兜底
                info_before = _profile_to_info(fallback_profile)
                print(f'[INFO] {account_name}: HTTP 用户信息不可用 → 浏览器会话数据兜底')
            if info_before.get('success'):
                print(info_before['display'])
            elif not info_before.get('_waf_challenge'):
                print(f'[INFO] {account_name}: {info_before.get("error", "unknown")}')

            if provider_config.needs_manual_check_in():
                success, msg = execute_check_in(client, account_name, provider_config, headers)
                info_after = get_user_info(client, headers, user_info_url)
                if info_after:
                    info_after['checkin_message'] = msg
                    info_after['checkin_status'] = 'success' if success else (
                        'already_checked_in' if is_already_checked_message(msg) else 'failed'
                    )
                return success, info_before, info_after

            # AgentRouter：签到额度由「登录事件」发放，查用户信息只做余额核对
            info_after = get_user_info(client, headers, user_info_url)
            if not info_after.get('success') and fallback_profile:
                info_after = _profile_to_info(fallback_profile)
                if not info_before.get('success'):
                    info_before = dict(info_after)
                print(f'[INFO] {account_name}: HTTP 用户信息不可用 → 浏览器会话数据兜底')
            if info_after.get('success'):
                # AgentRouter 登录响应里的 localStorage.user.last_login_time 往往是「登录前」的旧值，
                # 新登录时间在随后的 /api/user/self 才返回，因此合并取最新时间戳做客观判定。
                candidates = []
                for ts in (login_at, info_after.get('last_login_time'),
                           info_before.get('last_login_time') if info_before else None):
                    try:
                        if ts:
                            candidates.append(int(ts))
                    except Exception:
                        pass
                effective_login_at = max(candidates) if candidates else None
                fresh_login = _login_event_is_fresh(effective_login_at)

                # 判定顺序（有客观证据才算成功，不认 localStorage 的历史 checked_in）：
                #   1. 本轮登录事件新鲜（含 /api/user/self 返回的新 last_login_time）或 余额比登录前增加 → 真签到成功
                #   2. 今日已经有过登录事件（last_login_time 落在今天）→ 今天确实签过了
                #   3. 其余 → 今天没签到，判失败（交给补跑/人工处理，绝不包装成成功）
                if login_checked_in or fresh_login or _balance_increased(info_before, info_after):
                    print(f'[INFO] {account_name}: Check-in completed automatically '
                          f'(login_checked_in={login_checked_in}, fresh_login={fresh_login}, '
                          f'last_login_time={effective_login_at}, '
                          f'{info_before.get("quota") if info_before else None} -> {info_after.get("quota")})')
                    info_after['checkin_status'] = 'success'
                    info_after['checkin_message'] = 'check-in by login'
                    return True, info_before, info_after
                if _login_event_is_today(effective_login_at):
                    print(f'[INFO] {account_name}: 今日已登录并签到过（last_login_time={effective_login_at} 落在今天）')
                    info_after['checkin_status'] = 'already_checked_in'
                    info_after['checkin_message'] = 'already checked in today (login event today)'
                    return True, info_before, info_after
                print(f'[FAILED] {account_name}: 今日未产生登录事件且余额未增加 → 视为未签到')
                info_after['checkin_status'] = 'failed'
                info_after['checkin_message'] = 'no login event today and balance unchanged'
                return False, info_before, info_after
            error = info_after.get('error', 'unknown')
            print(f'[FAILED] {account_name}: Auto check-in failed - {error}')
            return False, info_before, info_after

    except Exception as e:
        print(f'[FAILED] {account_name}: Error during check-in - {str(e)[:80]}')
        return False, None, None


# ─────────────────────────── 单账号签到（含特殊重试链） ───────────────────────────


async def _anyrouter_saved_session_checkin(account_name, provider_config):
    """AnyRouter new-API v1.0.0-rc.52+: OAuth via LinuxDO Connect, then click the real
    "Check in now" button on /profile so the front-end axios interceptor attaches auth."""
    orig_name = resolve_browser_account_name(account_name)
    settings = load_browser_login_settings(account_name, 'anyrouter', persist_profile=True)
    from dataclasses import replace

    _pending = []  # 页面自己发出的 /api/user/self 响应缓存（含内存 JWT 的 Authorization）

    def _save_profile_from_response(response):
        """页面自己发的 /api/user/self 响应（前端 axios 自动加 Authorization）→ 缓存待解析。"""
        try:
            if '/api/user/self' in response.url and response.status == 200:
                _pending.append(response)
        except Exception:
            pass

    async def _drain_profiles():
        """把缓存的响应解析成 profile dict，取最后一个有效的。"""
        got = {}
        while _pending:
            resp = _pending.pop()
            try:
                payload = await resp.json()
            except Exception:
                continue
            data = payload.get('data') if isinstance(payload, dict) else None
            if isinstance(data, dict) and (data.get('id') or data.get('quota') is not None):
                got = data
        return got

    async def _anyrouter_fetch_balance(page):
        """取余额：必须用页面自己发出的 /api/user/self 响应。

        新版鉴权是内存 JWT + 前端 axios 自动加 Authorization 头。裸 fetch 必 401
        （实测返回 AUTH_UNAUTHORIZED / invalid access token），所以绝不能自己发请求。
        localStorage.user 是登录那一刻的快照，quota 长期为 0（实测 quota=0 而实际
        $1630.61），只在非零时才采用，否则宁可不显示也不能把余额错报成 0。
        """
        profile = await _drain_profiles()
        if not profile:
            # 让前端自己再拉一次用户信息：跳到概览页会触发 /api/user/self
            try:
                await page.goto(f'{provider_config.domain}/dashboard/overview',
                                wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
                await page.wait_for_timeout(4000)
            except Exception:
                pass
            profile = await _drain_profiles()
        if not profile:
            data = await page.evaluate("""() => {
                try {
                    const raw = localStorage.getItem('user');
                    if (!raw) return null;
                    const u = JSON.parse(raw);
                    return (u && (u.id || u.username)) ? u : null;
                } catch { return null; }
            }""")
            if isinstance(data, dict) and (data.get('quota') or data.get('used_quota')):
                profile = data
            elif isinstance(data, dict):
                print(f'[INFO] {account_name}: localStorage 额度为 0（登录快照已过期），跳过不用')
        if not isinstance(profile, dict) or not profile:
            print(f'[WARN] {account_name}: 余额读取失败（拿不到页面的 /api/user/self 响应）')
            return {}
        picked = {}
        for key in ('quota', 'used_quota', 'checked_in', 'id', 'username'):
            if profile.get(key) is not None:
                picked[key] = profile[key]
        return picked

    async def _click_checkin(page, captured):
        """Open /profile and click the real button, capturing the app's own API call."""
        await page.goto(f'{provider_config.domain}/profile', wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
        await page.wait_for_timeout(6000)
        selector = ('button:has-text("Check in now"), button:has-text("Check-in now"), '
                    'button:has-text("立即签到"), button:has-text("签到")')
        btn = page.locator(selector)
        try:
            await btn.first.wait_for(state='visible', timeout=20000)
        except Exception:
            return None
        await btn.first.click()
        for _ in range(12):
            await page.wait_for_timeout(1000)
            if captured:
                break
        return captured[-1] if captured else None

    async def _click_checkin_only(page, captured):
        """已登录分支：直接去 /profile 点击签到，返回 (success, info)。"""
        captured.clear()
        _pending.clear()
        page.on('response', _save_profile_from_response)
        # 先看今天是否已签：已签时按钮是「已签到」，点击不会发请求，不能当失败
        pre_state = await page.evaluate("""async () => {
            try {
                const r = await fetch('/api/user/checkin?month=' + new Date().toISOString().slice(0,7), {credentials:'include'});
                const j = await r.json();
                return j.success ? (j.data.stats || {}) : null;
            } catch { return null; }
        }""")
        if isinstance(pre_state, dict) and pre_state.get('checked_in_today'):
            info = _profile_to_info(await _anyrouter_fetch_balance(page))
            info.update(success=True, checkin_status='already_checked_in',
                        checkin_message='already checked in today')
            print(f'[INFO] {account_name}: already checked in today')
            return True, info
        result = await _click_checkin(page, captured)
        body = (result or {}).get('body') or {}
        message = str(body.get('message', '') or '')
        success = bool(result and result.get('status') == 200 and body.get('success') is True)
        if not success and 'already' in message.lower():
            success = True
        if not success:
            # 已经签过：查状态确认，避免把「今日已签到」当失败
            status = await page.evaluate("""async () => {
                try {
                    const r = await fetch('/api/user/checkin?month=' + new Date().toISOString().slice(0,7), {credentials:'include'});
                    const j = await r.json();
                    return j.success ? (j.data.stats || {}) : null;
                } catch { return null; }
            }""")
            if isinstance(status, dict) and status.get('checked_in_today'):
                success = True
                message = message or 'already checked in today'
        info = _profile_to_info(await _anyrouter_fetch_balance(page))
        if isinstance(body.get('data'), dict) and body['data'].get('quota_awarded'):
            info['quota_awarded'] = round(body['data']['quota_awarded'] / 500000, 4)
        info.update(success=success, checkin_status='success' if success else 'failed',
                    checkin_message=message or ('checked in via UI button' if success
                                                else 'check-in click did not return success'))
        print(f'[INFO] {account_name}: {info["checkin_message"]}')
        return success, info

    async def _do_login_and_checkin(context, page):
        captured = []

        async def on_response(response):
            if '/api/user/checkin' in response.url:
                try:
                    body = await response.json()
                except Exception:
                    body = None
                captured.append({'method': response.request.method, 'status': response.status,
                                 'url': response.url, 'body': body})
            elif '/api/user/self' in response.url:
                _save_profile_from_response(response)

        page.on('response', on_response)

        await page.goto(provider_config.domain, wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
        # Wait until the WAF JS challenge actually resolves for this origin
        waf_ok = False
        for _ in range(10):
            await page.wait_for_timeout(2000)
            probe = await page.evaluate("""async () => {
                try {
                    const r = await fetch('/api/status', {credentials:'include'});
                    const t = await r.text();
                    if (r.status !== 200) {
                        return {ok:false, status:r.status, ratelimit: t.includes('http_ratelimit')};
                    }
                    try { const j = JSON.parse(t); return {ok: !!j.success, status: r.status}; }
                    catch { return {ok:false, status:r.status}; }
                } catch { return {ok:false, status:0}; }
            }""")
            if probe.get('ok'):
                waf_ok = True
                break
        if not waf_ok:
            reason = 'http_ratelimit (ESA denied)' if (probe or {}).get('ratelimit') else 'WAF challenge not cleared'
            print(f'[DEFER] {account_name}: {reason}; 留待下次补跑（不改会话、不判当天失败）')
            return False, {'success': False, 'checkin_status': 'deferred', 'error': reason}

        # 已登录就直接点击签到，绝不清会话（清掉会把用户刚登的会话作废）
        await page.goto(f'{provider_config.domain}/dashboard', wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
        await page.wait_for_timeout(5000)
        if '/sign-in' not in page.url:
            print(f'[INFO] {account_name}: 浏览器已登录，直接点击签到')
            return await _click_checkin_only(page, captured)

        # 未登录：只按名称清站点会话，保留 ESA WAF 票据（acw_tc/acw_sc__v2/cdn_sec_tc）
        for stale in ('session', 'new_api_refresh', 'new_api_has_session'):
            try:
                await context.clear_cookies(name=stale)
            except Exception:
                pass

        await page.goto(f'{provider_config.domain}/sign-in', wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
        await page.wait_for_timeout(5000)

        if 'dashboard' not in page.url:
            linuxdo = page.locator('button:has-text("Continue with LinuxDO"), '
                                   'button:has-text("使用 LinuxDO 继续")')
            for _ in range(3):
                if await linuxdo.count():
                    break
                await page.reload(wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
                await page.wait_for_timeout(4000)
            if not await linuxdo.count():
                print(f'[FAILED] {account_name}: LinuxDO sign-in button not found (at {page.url})')
                return False, {'success': False, 'checkin_status': 'failed',
                               'error': 'LinuxDO sign-in button not found / WAF challenge not cleared'}
            await linuxdo.first.click()
            for _ in range(35):
                await page.wait_for_timeout(1500)
                if 'connect.linux.do' in page.url:
                    allow = page.locator('a:has-text("允许"), button:has-text("允许"), '
                                          'a:has-text("Allow"), button:has-text("Allow")')
                    if await allow.count():
                        await allow.first.evaluate('el => el.click()')
                elif 'anyrouter.top/dashboard' in page.url:
                    break
                elif 'anyrouter.top/oauth/' in page.url and 'code=' in page.url:
                    # 回调已带 code，等前端换 token 后自行跳转
                    await page.wait_for_timeout(6000)
                    if '/dashboard' in page.url:
                        break
            await page.wait_for_timeout(3000)
            if '/dashboard' not in page.url:
                print(f'[FAILED] {account_name}: OAuth did not reach dashboard (at {page.url})')
                return False, {'success': False, 'checkin_status': 'failed',
                               'error': f'OAuth did not reach dashboard (at {page.url})'}

        # Already checked in today? Detect via the app's own GET response
        captured.clear()
        await page.goto(f'{provider_config.domain}/profile', wait_until='domcontentloaded', timeout=settings.wait_timeout_ms)
        await page.wait_for_timeout(6000)
        status_call = next((c for c in captured if c['method'] == 'GET'), None)
        pre_checked = False
        if status_call and isinstance(status_call.get('body'), dict):
            stats = (status_call['body'].get('data') or {}).get('stats') or {}
            pre_checked = bool(stats.get('checked_in_today'))
        if pre_checked:
            print(f'[INFO] {account_name}: Already checked in today')
            info = _profile_to_info(await _anyrouter_fetch_balance(page))
            info.update(success=True, checkin_status='success', checkin_message='already checked in today')
            return True, info

        captured.clear()
        result = await _click_checkin(page, captured)
        body = (result or {}).get('body') or {}
        message = str(body.get('message', '') or '')
        success = bool(result and result.get('status') == 200 and body.get('success') is True)
        if not success and body.get('success') is False and body.get('code') == 'CHECKIN_ALREADY_DONE':
            success = True
        if not success and 'already' in message.lower():
            success = True
        quota_awarded = None
        if isinstance(body.get('data'), dict):
            quota_awarded = body['data'].get('quota_awarded')
        info = _profile_to_info(await _anyrouter_fetch_balance(page))
        if quota_awarded:
            info['quota_awarded'] = round(quota_awarded / 500000, 4)
        info.update(success=success, checkin_status='success' if success else 'failed',
                    checkin_message=message or ('checked in via UI button' if success
                                                else 'check-in button click did not return success'))
        print(f'[INFO] {account_name}: {info["checkin_message"]}')
        return success, info

    # 该账号的交互 VNC 浏览器若已开着（用户可能刚登录），直接接管它，避免另起实例读不到登录态
    cdp_port = _anyrouter_cdp_port(orig_name)
    context = None
    via_cdp = False
    if cdp_port and await _cdp_alive(cdp_port):
        try:
            from playwright.async_api import async_playwright
            _pw = await async_playwright().start()
            _browser = await _pw.chromium.connect_over_cdp(f'http://{CDP_HOST}:{cdp_port}')
            context = _browser.contexts[0]
            page = context.pages[0] if context.pages else await context.new_page()
            via_cdp = True
            print(f'[INFO] {account_name}: 接管已开着的 VNC 浏览器 (CDP {cdp_port})')
            success, info = await _do_login_and_checkin(context, page)
            return success, info or None, info or None
        except Exception as exc:
            print(f'[WARN] {account_name}: 接管 VNC 浏览器失败 {str(exc)[:80]}')
            context = None

    # 直连优先（服务器 IP 通常能过 WAF）；直连被拦时再切代理出口
    context = await launch_login_context(settings, use_proxy=False)
    try:
        page = await context.new_page()
        await prepare_browser_page(page)
        # 先看是否已登录：访问 /dashboard，若未被踢回 /sign-in 且页面有控制台内容，则直接点击签到

        success, info = await _do_login_and_checkin(context, page)
        if not success and isinstance(info, dict) and info.get('checkin_status') == 'deferred' and not info.get('ratelimit_retry'):
            print(f'[INFO] {account_name}: direct route blocked, retrying via proxy')
            await context.close()
            context = await launch_login_context(replace(settings, persist_profile=False), use_proxy=True)
            # 代理出口是全新 context，必须带上本人已保存的 LinuxDO Connect 会话，否则会跳登录页
            saved = Path(os.getenv('CHECKIN_STATE_DIR', '/app/data')) / 'login-captures' / f'{orig_name}-final.json'
            if saved.is_file():
                try:
                    await context.add_cookies(json.loads(saved.read_text())['cookies'])
                except Exception as exc:
                    print(f'[WARN] {account_name}: 载入本人存档会话失败 {str(exc)[:60]}')
            page = await context.new_page()
            await prepare_browser_page(page)
            success, info = await _do_login_and_checkin(context, page)
            if isinstance(info, dict):
                info['ratelimit_retry'] = True
        if not success and info is None:
            capture = Path(os.getenv('CHECKIN_STATE_DIR', '/app/data')) / 'login-captures' / f'{orig_name}-verified-recovery.json'
            if capture.is_file():
                state = json.loads(capture.read_text())
                await context.close()
                context = await launch_login_context(replace(settings, persist_profile=False), use_proxy=False)
                await context.add_cookies(state['cookies'])
                page = await context.new_page()
                await prepare_browser_page(page)
                success, info = await _do_login_and_checkin(context, page)
        if info is None:
            info = {}
        return success, info or None, info or None
    finally:
        await context.close()


async def check_in_account(
    account: AccountConfig, account_index: int, app_config: AppConfig
) -> tuple[bool, dict | None, dict | None]:
    """为单个账号执行签到，含「退出→登录→签到」失败重试链。"""
    account_name = account.get_display_name(account_index)
    print(f'\n[PROCESSING] Starting to process {account_name}')

    provider_config = app_config.get_provider(account.provider)
    if not provider_config:
        print(f'[FAILED] {account_name}: Provider "{account.provider}" not found')
        return False, None, None

    print(f'[INFO] {account_name}: Provider "{account.provider}" ({provider_config.domain})')

    if account.provider == 'anyrouter' and provider_config.sign_in_path:
        return await _anyrouter_saved_session_checkin(account_name, provider_config)

    all_cookies = None
    resolved_api_user: str | None = None
    auth_method = None
    login_ok = False
    login_checked_in: bool | None = None  # AgentRouter：登录响应 checked_in 字段
    login_profile: dict | None = None  # 浏览器登录阶段的 /api/user/self（HTTP 兜底数据源）
    login_fresh = False  # 本次登录事件是否新鲜（last_login_time 落在本轮）

    # 优先邮箱密码 / OAuth 登录
    use_oauth = provider_config.oauth_flow or account.is_oauth_login()
    if account.has_login_credentials() or use_oauth:
        if use_oauth:
            login_result = await _github_oauth_login(
                account_name, provider_config, account.provider,
                oauth_provider=account.oauth_provider,
            )
        else:
            assert account.email is not None and account.password is not None
            login_result = await login_with_credentials(
                account_name, provider_config, account.provider, account.email, account.password
            )
        if login_result:
            all_cookies = login_result.cookies
            resolved_api_user = login_result.api_user
            auth_method = 'browser login'
            login_ok = True
            login_profile = login_result.user_profile or None
            # AgentRouter 等平台：登录动作本身触发签到。
            # 注意：user_profile['checked_in'] 是 localStorage 的历史快照（昨天 true 今天还是 true），
            # 绝不能单凭它判成功——那样会在「今天根本没签到」时报成功（实测：余额与昨天完全相同）。
            # 真正的凭据是 last_login_time：只有它落在本轮登录时间窗内，才说明这一轮真的登录过。
            if login_result.user_profile and 'checked_in' in login_result.user_profile:
                login_checked_in = bool(login_result.user_profile.get('checked_in'))
            login_fresh = _login_event_is_fresh(login_result.login_at)
            if login_checked_in and login_fresh:
                print(f'[SUCCESS] {account_name}: 登录触发签到成功（checked_in=true 且 last_login_time 为本轮）')
            elif login_checked_in:
                print(f'[WARN] {account_name}: checked_in=true 但不是本轮登录事件'
                      f'（last_login_time={login_result.login_at}）→ 视为历史快照，不算签到成功')
                login_checked_in = None
        else:
            # 登录失败不等于今天一定签不到：站点自身 session 可能仍然有效（今天早些时候
            # 已经登录签到过），只是第三方（GitHub/LinuxDO）会话过期了。清态前的快照就是
            # 用来救这一种情况的——用它继续读用户信息、确认今日签到状态，别白白判失败。
            print(f'[WARN] {account_name}: Browser login failed → 尝试用登录前保存的站点会话兜底')
            snapshot_cookies = await _restore_snapshot_cookies(account_name, provider_config)
            if snapshot_cookies:
                all_cookies = snapshot_cookies
                auth_method = 'snapshot session (login failed fallback)'
                print(f'[INFO] {account_name}: 已用登录前快照会话继续签到')
    if all_cookies is None:
        user_cookies = parse_cookies(account.cookies)
        if not user_cookies:
            print(f'[FAILED] {account_name}: Invalid configuration format')
            return False, None, None
        all_cookies = await prepare_cookies(account_name, provider_config, user_cookies)
        auth_method = 'session cookies' if all_cookies else None

    if not all_cookies:
        return False, None, None
    print(f'[AUTH] {account_name}: Using auth method -> {auth_method}')

    success, info_before, info_after = run_check_in_requests(
        all_cookies, account, account_name, provider_config,
        api_user_override=resolved_api_user, use_proxy=provider_config.use_proxy,
        login_checked_in=login_checked_in, fallback_profile=login_profile,
        login_at=login_result.login_at if login_result else None,
    )

    # 登录阶段已确认签到成功（AgentRouter 的 checked_in）→ 直接判定成功
    if not success and login_checked_in:
        print(f'[SUCCESS] {account_name}: 登录阶段已触发签到（checked_in=true），跳过重复签到')
        success = True
        if info_after:
            info_after['checkin_status'] = 'success'
            info_after['checkin_message'] = 'check-in triggered by login (checked_in=true)'

    # ── 特殊逻辑 #1 重试链：失败且是浏览器登录 → 退出重登后重试 ──
    if not success and login_ok and not is_already_checked_message(
            (info_after or {}).get('checkin_message', '')):
        print(f'[RETRY] {account_name}: Check-in failed, retrying with force re-login '
              f'(退出登录 → 重新登录 → 签到)...')
        if use_oauth:
            retry_login = await _github_oauth_login(
                account_name, provider_config, account.provider, force_relogin=True,
                oauth_provider=account.oauth_provider,
            )
        elif account.email and account.password:
            retry_login = await login_with_credentials(
                account_name, provider_config, account.provider,
                account.email, account.password, force_relogin=True,
            )
        else:
            retry_login = None

        if retry_login:
            retry_cookies = retry_login.cookies
            retry_api_user = retry_login.api_user or resolved_api_user
            retry_checked_in = None
            if retry_login.user_profile and 'checked_in' in retry_login.user_profile:
                retry_checked_in = bool(retry_login.user_profile.get('checked_in'))
            retry_fresh = _login_event_is_fresh(retry_login.login_at)
            if retry_checked_in and not retry_fresh:
                retry_checked_in = None
            success, info_before2, info_after = run_check_in_requests(
                retry_cookies, account, account_name, provider_config,
                api_user_override=retry_api_user, use_proxy=provider_config.use_proxy,
                login_checked_in=retry_checked_in, fallback_profile=retry_login.user_profile,
                login_at=retry_login.login_at,
            )
            if info_before2 and info_before2.get('success'):
                info_before = info_before2
            if success:
                print(f'[SUCCESS] {account_name}: Check-in succeeded after force re-login')

    return success, info_before, info_after


# ─────────────────────────── 通知格式化 ───────────────────────────


def format_check_in_notification(detail: dict) -> str:
    lines = [
        f'[CHECK-IN] {detail["name"]}',
        '  ━━━━━━━━━━━━━━━━━━━━',
        '  签到前',
        f'     余额: ${detail["before_quota"]:.2f}  |  累计消耗: ${detail["before_used"]:.2f}',
        '  签到后',
        f'     余额: ${detail["after_quota"]:.2f}  |  累计消耗: ${detail["after_used"]:.2f}',
    ]
    has_reward = detail['check_in_reward'] != 0
    has_usage = detail['usage_increase'] != 0
    if has_reward or has_usage:
        lines.append('  ━━━━━━━━━━━━━━━━━━━━')
        if not has_reward and has_usage:
            lines.append('  今日已签到（期间有使用）')
        if has_reward:
            lines.append(f'  签到获得: +${detail["check_in_reward"]:.2f}')
        if has_usage:
            lines.append(f'  期间消耗: ${detail["usage_increase"]:.2f}')
        if detail['balance_change'] != 0:
            sign = '+' if detail['balance_change'] > 0 else ''
            lines.append(f'  余额变化: {sign}${detail["balance_change"]:.2f}')
    else:
        lines.extend(['  ━━━━━━━━━━━━━━━━━━━━', '  今日已签到，无变化'])
    return '\n'.join(lines)


# ─────────────────────────── 主流程 ───────────────────────────


async def run_all_accounts(accounts: list[AccountConfig], app_config: AppConfig) -> dict:
    """执行全部账号签到，返回结构化结果（供 Web 面板复用）。"""
    results: dict = {'accounts': [], 'success_count': 0, 'total_count': len(accounts)}
    last_balance_hash = load_balance_hash()
    current_balances: dict = {}
    details: dict = {}
    notification_content: list[str] = []
    need_notify = False
    balance_changed = False

    for i, account in enumerate(accounts):
        account_key = f'account_{i + 1}'
        entry: dict = {
            'key': account_key, 'name': account.get_display_name(i),
            'provider': account.provider, 'success': False,
            'quota': None, 'used_quota': None, 'message': '', 'status': 'failed',
        }
        try:
            success, info_before, info_after = await check_in_account(account, i, app_config)
            entry['success'] = bool(success)

            if not success:
                need_notify = True

            checkin_message = (info_after or {}).get('checkin_message', '') or ''
            if info_after and info_after.get('success'):
                quota, used = info_after['quota'], info_after['used_quota']
                entry['quota'], entry['used_quota'] = quota, used
                current_balances[account_key] = {'quota': quota, 'used': used}

                if is_already_checked_message(checkin_message):
                    entry['status'] = 'already_checked_in'
                    entry['success'] = True
                elif success:
                    entry['status'] = 'success'
                else:
                    entry['status'] = 'failed'

                if (info_before and info_before.get('success')
                        and info_before.get('quota') is not None and quota is not None):
                    bq, bu = info_before['quota'], info_before['used_quota']
                    reward = (quota + used) - (bq + bu)
                    usage = used - bu
                    details[account_key] = {
                        'name': entry['name'], 'before_quota': bq, 'before_used': bu,
                        'after_quota': quota, 'after_used': used,
                        'check_in_reward': reward, 'usage_increase': usage,
                        'balance_change': quota - bq, 'success': success,
                    }
                entry['message'] = (
                    f'Balance: ${quota}, Used: ${used}' if quota is not None
                    else (checkin_message or 'check-in ok (balance unknown)')
                )
            else:
                entry['status'] = 'failed'
                entry['message'] = (info_after or {}).get('error', 'unknown error')

            if checkin_message and checkin_message not in entry['message']:
                entry['message'] = f'{checkin_message} | {entry["message"]}'.strip(' |')

        except Exception as e:
            print(f'[FAILED] {entry["name"]} exception: {e}')
            entry['message'] = str(e)[:200]
            need_notify = True

        results['accounts'].append(entry)
        if entry['status'] in ('success', 'already_checked_in'):
            results['success_count'] += 1

    # 余额变化检测
    current_hash = generate_balance_hash(current_balances) if current_balances else None
    if current_hash:
        if last_balance_hash is None or current_hash != last_balance_hash:
            balance_changed = True
            need_notify = True
        save_balance_hash(current_hash)

    # 通知内容
    failed = [a for a in results['accounts'] if a['status'] == 'failed']
    if failed:
        for a in failed:
            notification_content.append(f'[FAIL] {a["name"]}\n{a["message"]}')

    if balance_changed:
        for a in results['accounts']:
            d = details.get(a['key'])
            if d:
                notification_content.append(format_check_in_notification(d))

    results['need_notify'] = need_notify
    results['notification_content'] = notification_content
    return results


async def main():
    if is_debug_enabled():
        print('[INFO] DEBUG_MODE enabled')
    print('[SYSTEM] Multi-platform check-in started')
    print(f'[TIME] {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}')

    app_config = AppConfig.load_from_env()
    print(f'[INFO] Loaded {len(app_config.providers)} provider config(s)')

    accounts = load_accounts_config()
    if not accounts:
        msg = '[FAILED] Unable to load account config, exiting'
        print(msg)
        notify.push_message('Check-in Alert', msg, msg_type='text')
        sys.exit(1)

    print(f'[INFO] Found {len(accounts)} account(s)')
    results = await run_all_accounts(accounts, app_config)

    summary = [
        '[STATS] Check-in result:',
        f'[SUCCESS] Success: {results["success_count"]}/{results["total_count"]}',
        f'[FAIL] Failed: {results["total_count"] - results["success_count"]}/{results["total_count"]}',
    ]
    print('\n'.join(summary))

    if results['need_notify'] and results['notification_content']:
        content = '\n\n'.join([
            f'[TIME] {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}',
            '\n'.join(results['notification_content']),
            '\n'.join(summary),
        ])
        screenshot_paths = take_pending_screenshots() if is_debug_enabled() else []
        if screenshot_paths:
            content += f'\n\n[SCREENSHOT] {len(screenshot_paths)} debug screenshot(s) saved to ' \
                       f'{screenshot_paths[0].parent}'
        notify.push_message('Check-in Alert', content, msg_type='text')
        print('[NOTIFY] Notification dispatched (channels without config are skipped)')
    else:
        print('[INFO] All good, no notification needed')

    sys.exit(0 if results['success_count'] > 0 else 1)


def run_main():
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print('\n[WARNING] Interrupted by user')
        sys.exit(1)
    except Exception as e:
        print(f'\n[FAILED] Error: {e}')
        sys.exit(1)


if __name__ == '__main__':
    run_main()

# VNC 浏览器把 CDP 绑在宿主机；面板容器在独立网络栈时可通过 CHECKIN_CDP_HOST 指定宿主网关
CDP_HOST = os.getenv('CHECKIN_CDP_HOST', 'host.docker.internal')


def _load_cdp_ports() -> dict[str, int]:
    raw = os.getenv('CHECKIN_CDP_PORTS', '').strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): int(v) for k, v in parsed.items() if str(v).isdigit()}
    except Exception:
        pass
    return {}


def _anyrouter_cdp_port(account_name: str) -> int | None:
    return _load_cdp_ports().get(account_name)


async def _cdp_alive(port: int) -> bool:
    """探测本机 CDP 端口是否有活着的 Chrome（VNC 浏览器）。"""
    import asyncio as _aio
    try:
        reader, writer = await _aio.wait_for(_aio.open_connection(CDP_HOST, port), timeout=2)
    except Exception:
        return False
    try:
        writer.write(f'GET /json/version HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n'.encode())
        await writer.drain()
        head = await _aio.wait_for(reader.read(200), timeout=3)
        return b'200' in head
    except Exception:
        return False
    finally:
        writer.close()

