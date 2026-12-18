"""浏览器辅助模块（整合版）

整合来源：
- millylee/anyrouter-check-in：登录页导航、邮箱表单、弹窗守卫、WAF 等待
- jiang7f/checkin-agentrouter：GitHub OAuth 流程、退出登录状态重置、OAuth 授权确认
- shenhao-stu/anyrouter-check-in：页面预热与反自动化

特殊逻辑实现：
1. reset_provider_auth_state() - 「退出登录再重新登录」用
2. warmup_page()              - 「每天刷新页面才能签到」用
3. perform_github_oauth_login() - AgentRouter OAuth 强制登录
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from core.debug import debug_print, is_debug_enabled
from core.proxy import get_playwright_proxy

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Locator, Page

# ─────────────────────────── 选择器与常量 ───────────────────────────

EMAIL_LOGIN_BUTTON_NAMES = (
    re.compile(r'邮箱或用户名'),
    re.compile(r'使用.*邮箱'),
    re.compile(r'Email or Username', re.I),
    re.compile(r'Sign in with Email', re.I),
)
GITHUB_LOGIN_BUTTON_NAMES = (
    re.compile(r'GitHub', re.I),
    re.compile(r'Github', re.I),
)
EMAIL_LOGIN_ENTRY_SELECTORS = (
    '.semi-card button:has(.semi-icon-mail):not(form.semi-form button)',
    '.semi-card button:has([aria-label="mail"]):not(form.semi-form button)',
    '.semi-card button.semi-button-primary:has(.semi-icon-mail)',
    'button:has(.semi-icon-mail):not(form.semi-form button)',
)
GITHUB_LOGIN_ENTRY_SELECTORS = (
    '.semi-card button:has(.semi-icon-github)',
    '.semi-card button:has([aria-label*="github" i])',
    'button:has(.semi-icon-github)',
    'button:has([aria-label*="github" i])',
    'a[href*="github" i]',
)
LOGIN_PAGE_READY_SELECTORS = (
    '.semi-card button:has(.semi-icon-mail)',
    '.semi-card',
    'button:has(.semi-icon-mail)',
)
LOGIN_FORM_SELECTOR = 'form.semi-form'
USERNAME_SELECTORS = ('#username', 'input[name="username"]', 'input[name="email"]', 'input[type="email"]')
PASSWORD_SELECTORS = ('#password', 'input[name="password"]', 'input[type="password"]')  # nosec B105
SUBMIT_SELECTORS = (f'{LOGIN_FORM_SELECTOR} button[type="submit"]', 'button[type="submit"]')
SESSION_COOKIE_NAME = 'session'
USER_SELF_API_SUFFIX = '/api/user/self'
CONSOLE_PATH = '/console'
GITHUB_LOGIN_URL = 'https://github.com/login'
DEFAULT_SCREENSHOT_DIR = 'checkin_screenshots'
DEFAULT_TIMEOUT_MS = 60_000
FORM_ACTION_TIMEOUT_MS = 15_000
WAF_READY_TIMEOUT_MS = 30_000
SESSION_WAIT_TIMEOUT_MS = 45_000

_pending_notify_screenshots: list[Path] = []

_VISIBLE_CHECK_JS = """
    const isVisible = (el) => {
        if (!el || !el.isConnected) return false;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
            return false;
        }
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
    };
    const countVisible = (selector) => [...document.querySelectorAll(selector)].filter(isVisible).length;
"""

_SITE_READY_JS = f"""() => {{
{_VISIBLE_CHECK_JS}
    const text = document.body?.innerText || '';
    const blocked = /请进行验证|为了更好的访问体验|访问受限|Access denied|verify you are human/i.test(text);
    if (blocked) return false;
    const wafBlockers = document.querySelector(
        'iframe[src*="captcha"], iframe[src*="verify"], iframe[src*="slide"], .nc-container, #nocaptcha'
    );
    if (wafBlockers) {{
        const rect = wafBlockers.getBoundingClientRect?.();
        if (rect && rect.width > 0 && rect.height > 0) return false;
    }}
    if (/\\/login/.test(location.pathname)) {{
        return countVisible('.semi-card') > 0 || countVisible('#username') > 0 || countVisible('button') >= 2;
    }}
    return countVisible('a') > 0 || countVisible('button') > 0;
}}"""

_LOGIN_SHELL_READY_JS = f"""() => {{
{_VISIBLE_CHECK_JS}
    const text = document.body?.innerText || '';
    const blocked = /请进行验证|为了更好的访问体验|访问受限|Access denied|verify you are human/i.test(text);
    if (blocked) return false;
    return countVisible('.semi-card') > 0 || countVisible('#username') > 0 || countVisible('button') >= 2;
}}"""

_POPUP_DISMISS_JS = """() => {
    const isVisible = (el) => {
        if (!el || !el.isConnected) return false;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) return false;
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
    };
    const hasLoginFields = (root) => {
        if (!root) return false;
        for (const sel of ['form.semi-form', '#username', 'input[type="password"]', 'input[type="email"]']) {
            const el = root.querySelector(sel);
            if (el && isVisible(el)) return true;
        }
        return false;
    };
    const closeSelectors = [
        'button.semi-modal-close', 'button[aria-label="close"]', 'button[aria-label="Close"]',
        '.semi-modal-header button', '.semi-modal-footer button',
    ];
    let closed = 0;
    const modals = [...document.querySelectorAll('div[role="dialog"][aria-modal="true"], div.semi-modal .semi-modal-content[role="dialog"], div.semi-modal-wrap')];
    for (const modal of modals) {
        if (!isVisible(modal) || hasLoginFields(modal)) continue;
        for (const sel of closeSelectors) {
            const btn = modal.querySelector(sel);
            if (btn && isVisible(btn)) { btn.click(); closed += 1; break; }
        }
    }
    return closed;
}"""

_ANTI_DETECT_JS = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"

# AgentRouter 中「查询/登录」即触发签到，此处为通用 user info 探测
# 清站点登录态前的快照；登录失败时用于回滚，避免把可用会话彻底毁掉。
_SESSION_SNAPSHOT: dict | None = None


_USER_INFO_PROBE_JS = """async ([path, apiUserKey, apiUser]) => {
    try {
        const headers = { 'Accept': 'application/json' };
        if (apiUser) headers[apiUserKey] = String(apiUser);
        const userRaw = localStorage.getItem('user') || '';
        if (userRaw) {
            try {
                const parsed = JSON.parse(userRaw);
                if (parsed.token) headers['Authorization'] = 'Bearer ' + parsed.token;
                if (parsed.id != null && !headers[apiUserKey]) headers[apiUserKey] = String(parsed.id);
            } catch(e) {
                headers['Authorization'] = 'Bearer ' + userRaw;
            }
        }
        const r = await fetch(path, { headers, signal: AbortSignal.timeout(15000) });
        if (!r.ok) return { success: false, error: 'HTTP ' + r.status };
        return await r.json();
    } catch(e) { return { success: false, error: e.message }; }
}"""


@dataclass(frozen=True)
class BrowserLoginResult:
    cookies: dict[str, str]
    api_user: str | None = None
    user_profile: dict | None = None
    # 本次登录事件的 last_login_time（秒级）。站点把「每日签到额度」挂在登录事件上，
    # 只有它能证明「这一轮真的登录过」。localStorage 里的 checked_in 是历史快照，
    # 昨天为 true 今天照样是 true，不能当签到凭据。
    login_at: int | None = None
    # 登录前的站点会话快照（cookies + localStorage.user），登录失败时用于回滚补救。
    session_snapshot: dict | None = None


@dataclass(frozen=True)
class BrowserLoginSettings:
    headless: bool
    humanize: bool
    wait_timeout_ms: int
    profile_dir: Path
    cloakbrowser_binary_path: str | None
    persist_profile: bool

    @property
    def browser_profile(self) -> str:
        return self.profile_dir.name


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {'1', 'true', 'yes', 'on'}


def resolve_browser_account_name(account_name: str) -> str:
    """将面板显示名映射回浏览器 profile 目录名（可选，通过 CHECKIN_ACCOUNT_ALIASES 配置）。"""
    raw = os.getenv('CHECKIN_ACCOUNT_ALIASES', '').strip()
    if not raw:
        return account_name
    try:
        aliases = json.loads(raw)
        if isinstance(aliases, dict):
            mapped = aliases.get(account_name)
            if isinstance(mapped, str) and mapped.strip():
                return mapped.strip()
    except Exception as exc:  # nosec B110
        debug_print(f'[WARN] invalid CHECKIN_ACCOUNT_ALIASES JSON: {exc}')
    return account_name


def load_browser_login_settings(
    account_name: str, provider: str, *, persist_profile: bool = True
) -> BrowserLoginSettings:
    account_name = resolve_browser_account_name(account_name)
    profile_base = Path(os.getenv('CHECKIN_BROWSER_PROFILE_DIR', '.browser_profiles'))
    profile_dir = profile_base / provider / account_name
    humanize = _env_bool('CHECKIN_HUMANIZE', True)
    if provider == 'agentrouter':
        humanize = _env_bool('CHECKIN_HUMANIZE_AGENTROUTER', humanize)

    # 每账号可覆盖无头/有头：有头模式才能稳定过 Cloudflare Turnstile（LinuxDO 授权页）
    headless = _env_bool('CHECKIN_HEADLESS', True)
    name_key = (account_name or '').strip().lower()
    headed_accounts = {x.strip().lower() for x in os.getenv('CHECKIN_HEADED_ACCOUNTS', '').split(',') if x.strip()}
    headless_accounts = {x.strip().lower() for x in os.getenv('CHECKIN_HEADLESS_ACCOUNTS', '').split(',') if x.strip()}
    if name_key in headed_accounts:
        headless = False
    elif name_key in headless_accounts:
        headless = True

    return BrowserLoginSettings(
        headless=headless,
        humanize=humanize,
        wait_timeout_ms=int(os.getenv('CHECKIN_WAIT_TIMEOUT_MS', str(DEFAULT_TIMEOUT_MS))),
        profile_dir=profile_dir,
        cloakbrowser_binary_path=os.getenv('CLOAKBROWSER_BINARY_PATH', '').strip() or None,
        persist_profile=persist_profile,
    )


class _EphemeralBrowserContext:
    """临时 context 包装：close 时一并关闭 browser。"""

    def __init__(self, context: 'BrowserContext', browser, playwright=None) -> None:
        self._context = context
        self._browser = browser
        self._playwright = playwright

    def __getattr__(self, name: str):
        return getattr(self._context, name)

    async def close(self, *args, **kwargs) -> None:
        try:
            await self._context.close(*args, **kwargs)
        finally:
            await self._browser.close()
            if self._playwright is not None:
                await self._playwright.stop()


async def launch_login_context(settings: BrowserLoginSettings, *, use_proxy: bool = False):
    """启动登录用浏览器 context（Playwright + Chromium）。"""
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()

    launch_kwargs: dict = {
        'headless': settings.headless,
        'args': [
            '--disable-blink-features=AutomationControlled',
            '--disable-dev-shm-usage',
            '--no-sandbox',
            '--disable-features=VizDisplayCompositor',
        ],
    }
    proxy = get_playwright_proxy(use_proxy=use_proxy)
    if proxy:
        launch_kwargs['proxy'] = proxy
        print('[INFO] Browser proxy enabled')
    elif use_proxy:
        print('[WARN] Provider requires proxy but CHECKIN_PROXY_URL is not set')

    context_kwargs: dict = {}
    if settings.headless:
        context_kwargs = {
            'user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                          '(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
            'viewport': {'width': 1920, 'height': 1080},
        }

    try:
        if settings.persist_profile:
            settings.profile_dir.mkdir(parents=True, exist_ok=True)
            # 清掉上一次异常退出/与 VNC chrome 撞车留下的单例锁：
            # 锁指向的进程如果已死，Chromium 会拒绝启动并弹「profile in use」（headless 下直接失败）。
            # 这里的前提是 launch_persistent_context 马上要独占该 profile，清锁是安全的。
            import os as _os
            for _lk in ('SingletonLock', 'SingletonCookie', 'SingletonSocket'):
                _p = settings.profile_dir / _lk
                try:
                    if _lk == 'SingletonLock' and _p.is_symlink():
                        _target = _os.readlink(_p)  # 形如 <hostname>-<pid>
                        _pid = int(_target.rsplit('-', 1)[1]) if '-' in _target else -1
                        _host = _target.rsplit('-', 1)[0]
                        import socket as _socket
                        if _host == _socket.gethostname() and _pid > 0:
                            try:
                                _os.kill(_pid, 0)
                                continue  # 进程还活着：真的在用，不清
                            except OSError:
                                pass  # 进程已死：陈旧锁，清掉
                    _p.unlink(missing_ok=True)
                except OSError:
                    pass
            context = await pw.chromium.launch_persistent_context(
                str(settings.profile_dir), **launch_kwargs, **context_kwargs
            )
            return _PersistentContext(context, pw)

        browser = await pw.chromium.launch(**launch_kwargs)
        context = await browser.new_context(**context_kwargs)
        return _EphemeralBrowserContext(context, browser, pw)
    except Exception:
        await pw.stop()
        raise


class _PersistentContext:
    """持久化 context 包装：close 时停止 playwright。"""

    def __init__(self, context, playwright) -> None:
        self._context = context
        self._playwright = playwright

    def __getattr__(self, name: str):
        return getattr(self._context, name)

    async def close(self, *args, **kwargs) -> None:
        try:
            await self._context.close(*args, **kwargs)
        finally:
            await self._playwright.stop()


# ─────────────────────────── 截图 ───────────────────────────


def get_screenshot_dir() -> Path:
    return Path(os.getenv('CHECKIN_SCREENSHOT_DIR', DEFAULT_SCREENSHOT_DIR))


def _sanitize(value: str) -> str:
    cleaned = re.sub(r'[^\w.-]+', '_', value.strip())
    return cleaned or 'unknown'


async def save_login_screenshot(page: 'Page', provider: str, account_name: str, label: str) -> Path | None:
    if not is_debug_enabled():
        return None
    screenshot_dir = get_screenshot_dir()
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f'{_sanitize(provider)}_{_sanitize(account_name)}_{timestamp}_{_sanitize(label)}.png'
    path = screenshot_dir / filename
    try:
        await page.screenshot(path=str(path), full_page=True, timeout=15_000)
        _pending_notify_screenshots.append(path)
        print(f'[INFO] Screenshot saved: {path}')
        return path
    except Exception as exc:
        print(f'[WARN] Screenshot failed ({label}): {exc}')
        return None


def take_pending_screenshots() -> list[Path]:
    paths = list(_pending_notify_screenshots)
    _pending_notify_screenshots.clear()
    return paths


# ─────────────────────────── 页面准备与导航 ───────────────────────────


async def prepare_browser_page(page: 'Page') -> None:
    try:
        await page.add_init_script(_ANTI_DETECT_JS)
    except Exception as exc:  # nosec B110
        debug_print(f'[INFO] init script inject failed: {exc}')


async def dismiss_popups(page: 'Page') -> int:
    try:
        result = await page.evaluate(_POPUP_DISMISS_JS)
        return int(result) if result else 0
    except Exception:  # nosec B110
        return 0


async def wait_for_site_ready(page: 'Page', timeout_ms: int = WAF_READY_TIMEOUT_MS) -> None:
    """等待 WAF 通过并关闭弹窗。"""
    waf_timeout = min(timeout_ms, WAF_READY_TIMEOUT_MS)
    try:
        await page.wait_for_load_state('domcontentloaded', timeout=waf_timeout)
    except Exception:  # nosec B110
        pass
    try:
        await page.wait_for_function(_SITE_READY_JS, timeout=waf_timeout)
    except Exception:  # nosec B110
        await asyncio.sleep(3)
    closed = await dismiss_popups(page)
    if closed:
        print(f'[INFO] Dismissed {closed} popup(s)')


async def wait_for_waf_ready(page: 'Page', timeout_ms: int = WAF_READY_TIMEOUT_MS) -> None:
    await wait_for_site_ready(page, timeout_ms)


async def warmup_page(page: 'Page', domain: str, timeout_ms: int) -> None:
    """特殊逻辑 #2：页面预热。

    先访问站根让 WAF 下发 cookies 并让 SPA 建立会话，再 reload 一次
    （「每天刷新页面才能签到」的自动化等价操作）。
    """
    attempt_timeout = min(timeout_ms, 60_000)
    base_url = f'{urlparse(domain).scheme}://{urlparse(domain).netloc}/'
    try:
        print(f'[INFO] Warming up {base_url}')
        await page.goto(base_url, wait_until='domcontentloaded', timeout=attempt_timeout)
        await asyncio.sleep(3)
        try:
            await page.wait_for_load_state('networkidle', timeout=15_000)
        except Exception:  # nosec B110
            pass
        await dismiss_popups(page)
        # 刷新一次页面（模拟用户每日刷新行为）
        try:
            await page.reload(wait_until='domcontentloaded', timeout=attempt_timeout)
            await asyncio.sleep(2)
            await dismiss_popups(page)
            print('[INFO] Page refreshed (daily-refresh behavior emulated)')
        except Exception as exc:  # nosec B110
            debug_print(f'[INFO] reload skipped: {exc}')
    except Exception as exc:
        print(f'[WARN] Warmup navigation failed: {exc}')


async def _settle_page(page: 'Page', delay_seconds: float, networkidle_timeout_ms: int) -> None:
    await asyncio.sleep(delay_seconds)
    try:
        await page.wait_for_load_state('networkidle', timeout=networkidle_timeout_ms)
    except Exception:  # nosec B110
        pass


async def _wait_for_login_shell(page: 'Page', timeout_ms: int) -> bool:
    try:
        await page.wait_for_function(_LOGIN_SHELL_READY_JS, timeout=min(timeout_ms, 60_000))
        return True
    except Exception:  # nosec B110
        return False


async def navigate_login_page(
    page: 'Page', login_url: str, timeout_ms: int, *, provider: str = '', account_name: str = ''
) -> None:
    """导航登录页并等待 SPA 渲染完成（多次重试）。

    弱网或代理抖动时，单次 goto 用 60s 超时会拖慢整轮调度；
    将单次超时收敛到 30s 并最多重试 4 次，加快失败恢复。
    """
    attempt_timeout = min(timeout_ms, 30_000)
    max_attempts = 4
    for attempt in range(max_attempts):
        print(f'[INFO] Navigating login page (attempt {attempt + 1}/{max_attempts}): {login_url}')
        try:
            await page.goto(login_url, wait_until='domcontentloaded', timeout=attempt_timeout)
        except Exception as exc:
            print(f'[WARN] Navigation failed on attempt {attempt + 1}: {str(exc)[:120]}')
        await _settle_page(page, 5 if attempt == 0 else 3, 20_000)

        # WAF/document JavaScript and popups must settle before waiting for the SPA shell.
        await pass_cloudflare_challenge(page, account_name or provider, min(attempt_timeout, 20_000))
        await wait_for_site_ready(page, timeout_ms)
        if await _wait_for_login_shell(page, attempt_timeout):
            await wait_for_site_ready(page, timeout_ms)
            if await page.evaluate(_LOGIN_SHELL_READY_JS):
                return
        print(f'[WARN] Login shell not ready on attempt {attempt + 1}')
        if provider and account_name:
            await save_login_screenshot(page, provider, account_name, f'login-shell-attempt-{attempt + 1}')
        if attempt < max_attempts - 1:
            await asyncio.sleep(5)

    raise TimeoutError(f'Login page never rendered after {max_attempts} attempts: {login_url}')


async def has_session_cookie(page: 'Page') -> bool:
    cookies = await page.context.cookies()
    return any(c.get('name') == SESSION_COOKIE_NAME and c.get('value') for c in cookies)


def _extract_user_profile(payload: object) -> dict | None:
    if not isinstance(payload, dict):
        return None
    data = payload.get('data')
    if payload.get('success') is True and isinstance(data, dict) and data.get('id'):
        return data
    if isinstance(payload, dict) and payload.get('id') and payload.get('username'):
        return payload
    return None


async def _parse_user_self_response(response) -> dict | None:
    if USER_SELF_API_SUFFIX not in response.url or response.status != 200:
        return None
    try:
        payload = await response.json()
    except Exception:  # nosec B110
        return None
    return _extract_user_profile(payload)


async def is_logged_in(page: 'Page') -> bool:
    url = page.url.lower()
    if CONSOLE_PATH in url:
        return True
    if '/login' in url or '/signin' in url or '/sign-in' in url:
        return False
    try:
        if await page.locator('.semi-card button:has(.semi-icon-mail)').first.is_visible():
            return False
    except Exception:  # nosec B110
        pass
    return False


async def wait_for_logged_in(page: 'Page', timeout_ms: int = SESSION_WAIT_TIMEOUT_MS) -> bool:
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        if await is_logged_in(page):
            return True
        await asyncio.sleep(0.5)
    return False


async def verify_browser_login(page: 'Page', console_url: str, timeout_ms: int) -> dict | None:
    """跳转 /console 并拦截 /api/user/self，用浏览器会话确认登录用户。"""
    verify_timeout = min(timeout_ms, SESSION_WAIT_TIMEOUT_MS)
    captured: dict | None = None
    verified = asyncio.Event()

    async def on_response(response) -> None:
        nonlocal captured
        if captured is not None:
            return
        profile = await _parse_user_self_response(response)
        if profile:
            captured = profile
            verified.set()

    page.on('response', on_response)
    try:
        print(f'[INFO] Verifying login via {console_url}')
        try:
            await page.goto(console_url, wait_until='domcontentloaded', timeout=min(timeout_ms, 60_000))
        except Exception as exc:  # nosec B110
            debug_print(f'[INFO] console navigation: {exc}')
        try:
            await page.wait_for_load_state('networkidle', timeout=20_000)
        except Exception:  # nosec B110
            pass

        if captured is None:
            try:
                await asyncio.wait_for(verified.wait(), timeout=verify_timeout / 1000)
            except TimeoutError:
                pass
    finally:
        page.remove_listener('response', on_response)

    if captured:
        print('[INFO] Login verified')
        return captured
    print('[WARN] Login verification failed')
    return None


# ─────────────────────────── 邮箱表单登录 ───────────────────────────


async def _first_visible(page: 'Page', selectors: tuple[str, ...]) -> 'Locator | None':
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if await locator.is_visible():
                return locator
        except Exception:  # nosec B112
            continue
    return None


async def _click_locator(button) -> bool:
    try:
        await button.scroll_into_view_if_needed()
        await button.click(timeout=FORM_ACTION_TIMEOUT_MS)
        return True
    except Exception:
        try:
            await button.click(force=True, timeout=FORM_ACTION_TIMEOUT_MS)
            return True
        except Exception:  # nosec B112
            return False


async def _click_email_login_entry(page: 'Page') -> bool:
    for selector in EMAIL_LOGIN_ENTRY_SELECTORS:
        buttons = page.locator(selector)
        for index in range(await buttons.count()):
            button = buttons.nth(index)
            try:
                if await button.is_visible() and await _click_locator(button):
                    return True
            except Exception:  # nosec B112
                continue

    for pattern in EMAIL_LOGIN_BUTTON_NAMES:
        for scope in (page.locator('.semi-card'), page):
            try:
                button = scope.get_by_role('button', name=pattern).first
                if await button.is_visible() and await _click_locator(button):
                    return True
            except Exception:  # nosec B112
                continue
    return False


async def login_with_email_form(
    page: 'Page', username: str, password: str, timeout_ms: int, *, provider: str = '', account_name: str = ''
) -> bool:
    """填写邮箱密码表单并提交。"""
    form_timeout = min(timeout_ms, FORM_ACTION_TIMEOUT_MS)

    for _ in range(3):
        closed = await dismiss_popups(page)
        if closed == 0:
            break
        await asyncio.sleep(0.3)

    if await _first_visible(page, USERNAME_SELECTORS) is None:
        print('[INFO] Password form hidden, clicking email login entry...')
        await _click_email_login_entry(page)
        try:
            await page.locator('#username, input[name="username"], input[type="email"]').first.wait_for(
                state='visible', timeout=form_timeout
            )
        except Exception:
            print('[FAILED] Cannot find email login form')
            return False

    username_input = await _first_visible(page, USERNAME_SELECTORS)
    password_input = await _first_visible(page, PASSWORD_SELECTORS)
    if username_input is None or password_input is None:
        print('[FAILED] Cannot find username/password input')
        return False

    try:
        await username_input.click()
        await username_input.fill(username)
        await password_input.click()
        await password_input.fill(password)
    except Exception as exc:
        print(f'[FAILED] Fill credentials failed: {exc}')
        return False

    submitted = False
    for selector in SUBMIT_SELECTORS:
        button = page.locator(selector).first
        try:
            if await button.is_visible():
                submitted = await _click_locator(button)
                if submitted:
                    break
        except Exception:  # nosec B112
            continue
    if not submitted:
        try:
            await password_input.press('Enter')
            submitted = True
        except Exception:  # nosec B110
            pass

    if not submitted:
        print('[FAILED] Cannot submit login form')
        return False

    print('[INFO] Login form submitted, waiting for session...')
    if await wait_for_session_cookie(page, min(timeout_ms, SESSION_WAIT_TIMEOUT_MS)):
        print('[SUCCESS] Session cookie obtained')
        return True
    if await wait_for_logged_in(page, 10_000):
        print('[SUCCESS] Logged in (URL changed)')
        return True
    print('[WARN] Login may have failed (no session cookie observed)')
    return False


async def wait_for_session_cookie(page: 'Page', timeout_ms: int = SESSION_WAIT_TIMEOUT_MS) -> bool:
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        if await has_session_cookie(page):
            return True
        await asyncio.sleep(0.5)
    return False


# ─────────────────────────── 特殊逻辑：退出登录 ───────────────────────────


async def reset_provider_auth_state(
    context: 'BrowserContext', page: 'Page', provider_config, account_name: str
) -> None:
    """特殊逻辑 #1：清掉 provider 登录态（实现「退出登录」）。

    先调 /api/user/logout 让服务端注销会话，再清 cookies + localStorage。
    保留同一 profile 中的第三方（GitHub）登录态。
    """
    hostname = urlparse(provider_config.domain).hostname
    if not hostname:
        print(f'[WARN] {account_name}: Cannot parse provider domain')
        return

    # 服务端注销（存在则调；失败忽略）
    try:
        await page.evaluate(
            """async (base) => {
                try { await fetch(base + '/api/user/logout', {method: 'POST', credentials: 'include'}); }
                catch(e) {}
            }""",
            provider_config.domain,
        )
        await asyncio.sleep(0.5)
    except Exception as exc:  # nosec B110
        debug_print(f'[INFO] server logout call skipped: {exc}')

    for domain in {hostname, f'.{hostname}'}:
        try:
            await context.clear_cookies(domain=domain)
        except Exception as exc:  # nosec B110
            debug_print(f'[INFO] clear_cookies {domain}: {exc}')

    init_script = f"""() => {{
        if (location.hostname === {json.dumps(hostname)}) {{
            localStorage.removeItem('user');
            localStorage.removeItem('status');
            sessionStorage.clear();
        }}
    }}"""
    try:
        await page.add_init_script(init_script)
    except Exception as exc:  # nosec B110
        debug_print(f'[INFO] storage reset script: {exc}')

    print(f'[INFO] {account_name}: Provider auth state cleared（已退出登录）')


# ─────────────────────────── GitHub OAuth（AgentRouter） ───────────────────────────


async def click_github_login_entry(page: 'Page', timeout_ms: int) -> bool:
    """点击登录页的 GitHub 登录按钮。"""
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        for selector in GITHUB_LOGIN_ENTRY_SELECTORS:
            try:
                buttons = page.locator(selector)
                for index in range(await buttons.count()):
                    button = buttons.nth(index)
                    if await button.is_visible() and await _click_locator(button):
                        print('[INFO] Clicked GitHub login entry')
                        return True
            except Exception:  # nosec B112
                continue
        for pattern in GITHUB_LOGIN_BUTTON_NAMES:
            try:
                button = page.locator('.semi-card').get_by_role('button', name=pattern).first
                if await button.is_visible() and await _click_locator(button):
                    print('[INFO] Clicked GitHub login entry (role)')
                    return True
            except Exception:  # nosec B112
                continue
        # JS 兜底：站点公告/弹窗遮罩会拦截 playwright 的真实点击，用 DOM 点击绕过
        try:
            js_clicked = await page.evaluate(
                """() => {
                    const els = Array.from(document.querySelectorAll('button,a,div,span'));
                    const el = els.reverse().find(x => /Continue with GitHub/i.test(x.innerText || ''));
                    if (!el) return false;
                    (el.closest('button') || el).click();
                    return true;
                }"""
            )
            if js_clicked:
                print('[INFO] Clicked GitHub login entry (js)')
                return True
        except Exception:  # nosec B112
            pass
        await asyncio.sleep(0.5)
    return False


async def confirm_github_oauth(page: 'Page', timeout_ms: int = 10_000) -> bool:
    """在 GitHub OAuth 确认页点击 Authorize / Reauthorize。"""
    action_timeout = min(timeout_ms, FORM_ACTION_TIMEOUT_MS)
    button = page.get_by_role('button', name=re.compile(r'^(?:Re)?Authorize\b', re.I)).first
    deadline = time.monotonic() + action_timeout / 1000
    while time.monotonic() < deadline:
        if page.is_closed():
            return False
        if page.url != 'about:blank' and 'github.com/login/oauth/authorize' not in page.url:
            return False
        try:
            if await button.is_visible():
                await button.click(timeout=action_timeout)
                return True
        except Exception as exc:  # nosec B110
            debug_print(f'[INFO] authorize button: {exc}')
        await asyncio.sleep(0.2)
    return False


async def build_github_oauth_authorize_url(page: 'Page', provider_config, account_name: str) -> str | None:
    """按前端流程构造 GitHub OAuth 授权 URL（localhost 风格 state），对边缘空包重试。"""
    oauth_data = None
    MAX_ATTEMPTS = 8
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            oauth_data = await page.evaluate(
                """async () => {
                    const readJson = async (url) => {
                        const r = await fetch(url, { cache: 'no-store', credentials: 'include' });
                        const t = await r.text();
                        if (!t) return null;
                        try { return JSON.parse(t); } catch (e) { return null; }
                    };
                    let status = {};
                    try { status = JSON.parse(localStorage.getItem('status') || '{}') || {}; } catch (e) {}
                    let clientId = status.github_client_id;
                    if (!clientId) {
                        // 退出登录刚清过 localStorage、SPA 还没写回 /api/status 时的直取兜底
                        const sj = await readJson('/api/status');
                        const sd = (sj && sj.data) || {};
                        clientId = sd.github_client_id || '';
                    }
                    if (!clientId) return null;
                    const r = await fetch('/api/oauth/state?mode=login', {cache: 'no-store', credentials: 'include'});
                    const t = await r.text();
                    if (!t) return {clientId, state: '', stateStatus: r.status};
                    let data = null;
                    try { data = JSON.parse(t); } catch (e) {}
                    if (!data || !data.success || !data.data) return {clientId, state: '', stateStatus: r.status};
                    return { clientId, state: data.data, stateStatus: r.status };
                }"""
            )
        except Exception as exc:
            print(f'[WARN] {account_name}: cannot build OAuth URL: {exc}')
            oauth_data = None
        if isinstance(oauth_data, dict) and oauth_data.get('clientId') and oauth_data.get('state'):
            break
        if attempt < MAX_ATTEMPTS:
            if isinstance(oauth_data, dict) and oauth_data.get('stateStatus') == 429:
                _note_rate_limit()
                delay = min(20 * attempt, 90)
                print(f'[WARN] {account_name}: GitHub OAuth 参数被限流 429'
                      f'（{attempt}/{MAX_ATTEMPTS}），{delay}s 后重试（站点限流，不是掉线）')
            else:
                if attempt > 5:
                    break
                delay = 2 * attempt
                print(f'[WARN] {account_name}: GitHub OAuth 参数未就绪（{attempt}/5），{delay}s 后重试')
            await page.wait_for_timeout(delay * 1000)

    if not oauth_data or not oauth_data.get('clientId') or not oauth_data.get('state'):
        return None
    client_id = oauth_data['clientId']
    state = oauth_data['state']
    redirect_uri = f'{provider_config.domain}/oauth/github'
    from urllib.parse import quote

    return (
        f'https://github.com/login/oauth/authorize'
        f'?client_id={quote(client_id)}&scope=user:email&state={quote(state)}'
    )


CLOUDFLARE_CHALLENGE_TIMEOUT_MS = 45_000


def _is_cloudflare_challenge(title: str) -> bool:
    t = (title or '').lower()
    return 'just a moment' in t or '请稍候' in t or 'attention required' in t or 'checking your browser' in t


async def pass_cloudflare_challenge(page: 'Page', account_name: str, timeout_ms: int = CLOUDFLARE_CHALLENGE_TIMEOUT_MS) -> bool:
    """Cloudflare 挑战页：坐标点击 Turnstile 复选框（closed shadow DOM 无法用选择器点）。"""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_ms / 1000
    attempts = 0
    while loop.time() < deadline:
        if not _is_cloudflare_challenge(await page.title()):
            return True
        if attempts < 4:
            for frame in page.frames:
                if 'challenges.cloudflare.com' not in (frame.url or ''):
                    continue
                box = None
                try:
                    element = await frame.frame_element()
                    box = await element.bounding_box()
                except Exception:  # nosec B110
                    continue
                if not box or box.get('width', 0) < 100:
                    continue
                x = box['x'] + 30
                y = box['y'] + box['height'] / 2
                try:
                    await page.mouse.move(x, y, steps=8)
                    await asyncio.sleep(0.35)
                    await page.mouse.click(x, y)
                    attempts += 1
                    print(f'[INFO] {account_name}: Cloudflare 挑战 - 已点击 Turnstile '
                          f'({box["width"]:.0f}x{box["height"]:.0f})')
                except Exception as exc:
                    print(f'[WARN] {account_name}: Turnstile 点击失败: {exc}')
        await asyncio.sleep(2)
    passed = not _is_cloudflare_challenge(await page.title())
    if not passed:
        print(f'[WARN] {account_name}: Cloudflare 挑战未通过（{timeout_ms}ms）')
    return passed


async def click_oauth_consent(page: 'Page', account_name: str, timeout_ms: int = 10_000) -> bool:
    """LinuxDO 授权页：点击「允许」。"""
    try:
        label = await page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('button,a,input[type=submit],[role=button]'));
                const el = els.find(e => /^(允许|授权|同意|Authorize|Approve|Allow)$/i.test((e.innerText||e.value||'').trim()));
                if (!el) return null;
                el.setAttribute('data-oauth-consent', '1');
                return (el.innerText || el.value || '').trim();
            }"""
        )
    except Exception as exc:
        print(f'[WARN] {account_name}: 授权按钮查找失败: {exc}')
        return False
    if not label:
        return False
    try:
        await page.click('[data-oauth-consent]', timeout=timeout_ms)
    except Exception:
        await page.evaluate("document.querySelector('[data-oauth-consent]').click()")
    print(f'[INFO] {account_name}: LinuxDO 授权页点击「{label}」')
    return True


async def _connect_session_valid(page: 'Page', account_name: str = '') -> bool:
    """判断 connect.linux.do 的会话是否还认（auth.session-token 有效）。

    Linux.do 拆成两个站点：
      - linux.do（论坛）：登录态靠 `_t`，过期就会被弹回 /login
      - connect.linux.do（OAuth 授权服务）：登录态靠它自己的 `auth.session-token`

    实测（2026-12-17）：`_t` 失效时，只要 connect 的 `auth.session-token` 还在，
    直接访问 `connect.linux.do/oauth2/authorize` 仍会渲染「允许」，点一下就完成
    OAuth 回调——可以完全不经 linux.do 的登录页。这就是「免人工登录」的续期路径。
    """
    try:
        await page.goto('https://connect.linux.do/', wait_until='domcontentloaded', timeout=60_000)
        await page.wait_for_timeout(2500)
        body = await page.evaluate(
            "() => document.body ? document.body.innerText.slice(0, 400) : ''"
        )
        if not body or 'Just a moment' in body or 'Checking your browser' in body:
            # Cloudflare 挑战把正文挡成空白时，先试过一下挑战再读，别误判成会话失效
            await pass_cloudflare_challenge(page, account_name, 20_000)
            await page.wait_for_timeout(2000)
            body = await page.evaluate(
                "() => document.body ? document.body.innerText.slice(0, 400) : ''"
            )
    except Exception:  # nosec B110
        return True  # 探测本身失败（网络/CF）→ 无法判定，交给后续 authorize 去试
    if not body:
        return True  # 读不到正文（CF 拦截/超时）→ 不能据此断言会话失效
    # Connect 首页已登录会显示用户信息与「授权日志」等入口；未登录呈现登录表单
    if '登录' in body[:60] and '授权日志' not in body:
        return False
    return '授权' in body or 'Connect' in body


async def retry_linuxdo_oauth_via_connect(page: 'Page', provider_config,
                                          account_name: str, timeout_ms: int) -> bool:
    """LinuxDO 授权被弹到 linux.do/login 时的自动续期兜底。

    背景：linux.do 论坛会话（`_t`）过期后，原流程会停在
    https://linux.do/login 并判「需要交互登录」。但 connect.linux.do 的
    `auth.session-token` 往往仍然有效（有效期约 2 个月，且签到成功后不会被清）。
    这时可以重新取一次 state、直接访问 connect 的 authorize 页、点「允许」，
    绕过 linux.do 的登录页完成登录事件 → 仍能触发当日签到，无需人工 VNC。

    返回 True 表示已回到 provider_config.domain（登录完成）。
    """
    try:
        valid = await _connect_session_valid(page, account_name)
    except Exception as exc:  # nosec B110
        debug_print(f'[INFO] {account_name}: connect 会话探测失败: {exc}')
        valid = False
    if not valid:
        print(f'[INFO] {account_name}: connect.linux.do 会话也已失效，无法自动续期')
        return False

    print(f'[INFO] {account_name}: linux.do 论坛会话过期，改用 connect.linux.do 会话自动续期')

    # 重新取 state（state 与当前站点会话绑定，必须重取）
    # 页面可能停在 linux.do/connect 等域，build 里用相对 fetch(/api/status) 会 404 →
    # 先回站点域（过 CF）再取 state。
    try:
        if provider_config.domain not in (page.url or ''):
            await page.goto(provider_config.domain, wait_until='domcontentloaded',
                            timeout=min(timeout_ms, 60_000))
            await page.wait_for_timeout(1500)
            await pass_cloudflare_challenge(page, account_name,
                                            min(timeout_ms, CLOUDFLARE_CHALLENGE_TIMEOUT_MS))
    except Exception as exc:  # nosec B110
        print(f'[WARN] {account_name}: connect 续期：回站点域取 OAuth state 失败: {str(exc)[:80]}')
    auth_url = await build_linuxdo_oauth_authorize_url(page, provider_config, account_name)
    if not auth_url:
        print(f'[WARN] {account_name}: connect 续期失败：取不到 LinuxDO OAuth state')
        return False

    try:
        await page.goto(auth_url, wait_until='domcontentloaded', timeout=min(timeout_ms, 60_000))
    except Exception as exc:  # nosec B110
        print(f'[WARN] {account_name}: connect 续期跳转失败: {str(exc)[:80]}')
        return False
    await page.wait_for_timeout(2500)

    if provider_config.domain in (page.url or ''):
        return True

    await pass_cloudflare_challenge(page, account_name, min(timeout_ms, CLOUDFLARE_CHALLENGE_TIMEOUT_MS))
    if provider_config.domain in (page.url or ''):
        return True
    if 'connect.linux.do' not in (page.url or ''):
        print(f'[WARN] {account_name}: connect 续期后仍不在授权页: {page.url[:90]}')
        return False

    if not await click_oauth_consent(page, account_name):
        print(f'[WARN] {account_name}: connect 续期未找到「允许」按钮')
        return False

    loop = asyncio.get_event_loop()
    deadline = loop.time() + min(timeout_ms, 60_000) / 1000
    while loop.time() < deadline:
        await asyncio.sleep(1)
        if provider_config.domain in (page.url or ''):
            print(f'[SUCCESS] {account_name}: connect 自动续期成功，已回到站点')
            return True
        await pass_cloudflare_challenge(page, account_name, 8_000)

    print(f'[WARN] {account_name}: connect 续期后未回到站点回调: {page.url[:90]}')
    return False


async def complete_linuxdo_oauth_hop(page: 'Page', provider_config, account_name: str, timeout_ms: int) -> bool:
    """LinuxDO 授权跳转：过 Cloudflare → 点「允许」→ 等回到站点回调。"""
    await pass_cloudflare_challenge(page, account_name, min(timeout_ms, CLOUDFLARE_CHALLENGE_TIMEOUT_MS))
    if provider_config.domain in (page.url or ''):
        return True
    if 'connect.linux.do' not in (page.url or ''):
        # 例如被弹回 linux.do/login（论坛会话过期）→ 需要人工登录
        print(f'[WARN] {account_name}: LinuxDO 授权跳转异常，当前页面 {page.url[:90]}')
        return False
    await click_oauth_consent(page, account_name)
    loop = asyncio.get_event_loop()
    deadline = loop.time() + min(timeout_ms, 60_000) / 1000
    while loop.time() < deadline:
        await asyncio.sleep(1)
        if provider_config.domain in (page.url or ''):
            return True
        await pass_cloudflare_challenge(page, account_name, 8_000)
    print(f'[FAILED] {account_name}: LinuxDO 授权页停留过久: {page.url[:90]}')
    return False


async def reset_site_login_state(context: 'BrowserContext', page: 'Page', provider_config, account_name: str) -> None:
    """清掉站点 session cookie + localStorage（「退出登录」）。

    必须做：站点把每日签到额度挂在「登录事件」上，而带着有效 session 走 OAuth 会被
    服务端当成「绑定」操作（LinuxDO：回调报「该账户已被绑定」；GitHub 同理：回调被
    吞掉、不产生登录事件，last_login_time 不更新、不发额度 → 假签到）。
    顺序要求：先清站点登录态、再取 state（state 与会话绑定），回调才会走「登录」分支。

    只动站点自身（如 agentrouter.org）的登录态，保留同一 profile 里的 GitHub /
    LinuxDO 第三方登录，避免每次都要人工重登。
    """
    hostname = urlparse(provider_config.domain).hostname
    if not hostname:
        return
    for domain in (hostname, f'.{hostname}'):
        try:
            await context.clear_cookies(domain=domain, name='session')
        except Exception as exc:  # nosec B110
            debug_print(f'[INFO] clear session cookie {domain}: {exc}')
    try:
        await page.evaluate(
            """() => {
                localStorage.removeItem('user');
                localStorage.removeItem('status');
                localStorage.removeItem('oauth_mode');
                sessionStorage.clear();
            }"""
        )
    except Exception as exc:  # nosec B110
        debug_print(f'[INFO] clear localStorage: {exc}')
    print(f'[INFO] {account_name}: 已清站点登录态（OAuth 将走「登录」而非「绑定」）')


async def restore_session_snapshot(context: 'BrowserContext', page: 'Page',
                                   provider_config, account_name: str) -> bool:
    """把清态前保存的站点会话恢复回去。

    用途：第三方登录（GitHub/LinuxDO）已失效时，清站点 session 会让账号「既登不进去、
    也没旧会话可用」而整天失败。有快照就能回滚，退回凭既有 session 读用户信息、
    判断今日是否已经签到的兜底路径。返回是否真的恢复了可用会话。
    """
    snap = _SESSION_SNAPSHOT
    if not snap or snap.get('domain') != provider_config.domain:
        return False
    restored = False
    for cookie in snap.get('cookies') or []:
        try:
            await context.add_cookies([cookie])
            restored = True
        except Exception as exc:  # nosec B110
            debug_print(f'[INFO] restore cookie {cookie.get("name")}: {exc}')
    ls_user = snap.get('ls_user')
    if ls_user:
        try:
            await page.goto(f'{provider_config.domain}/login',
                            wait_until='domcontentloaded', timeout=30_000)
            await page.evaluate(
                "(raw) => { try { localStorage.setItem('user', raw); } catch (e) {} }", ls_user
            )
            restored = True
        except Exception as exc:  # nosec B110
            debug_print(f'[INFO] restore localStorage.user: {exc}')
    if restored:
        print(f'[INFO] {account_name}: 站点会话已回滚（cookies + localStorage）')
    return restored


async def _finish_with_existing_session(context: 'BrowserContext', page: 'Page',
                                        provider_config, provider_name: str,
                                        account_name: str, timeout_ms: int):
    """第三方登录失效、但站点自身 session 尚可时的兜底：用既有会话读用户信息。

    读取结果交给上层做「今日是否已签到」判定——有余额/资料就说明会话仍有效，
    今日签到状态由上层的 last_login_time 与余额比对确认，不在这里臆断成功。
    """
    try:
        await page.goto(f'{provider_config.domain}/console',
                        wait_until='domcontentloaded', timeout=min(timeout_ms, 30_000))
        await asyncio.sleep(3)
    except Exception as exc:  # nosec B110
        debug_print(f'[INFO] {account_name}: 兜底路径打开控制台失败: {exc}')
    profile = await probe_user_info_in_page(page, provider_config, account_name)
    if not profile:
        try:
            ls = await page.evaluate(
                "() => { try { return JSON.parse(localStorage.getItem('user') || 'null'); }"
                " catch (e) { return null; } }"
            )
            if isinstance(ls, dict) and ls.get('id'):
                profile = dict(ls)
        except Exception:  # nosec B110
            profile = None
    if not profile:
        print(f'[FAILED] {account_name}: 站点会话亦不可用，无法兜底')
        return None
    qupai = {}
    try:
        qupai = {c['name']: c['value'] for c in await context.cookies(provider_config.domain)}
    except Exception:  # nosec B110
        pass
    print(f'[INFO] {account_name}: 兜底读到用户信息 id={profile.get("id")} '
          f'last_login_time={profile.get("last_login_time")} checked_in={profile.get("checked_in")}')
    return BrowserLoginResult(
        cookies=qupai,
        api_user=str(profile.get('id')) if profile.get('id') is not None else None,
        user_profile=profile,
        login_at=profile.get('last_login_time'),
        session_snapshot=None,
    )


async def build_linuxdo_oauth_authorize_url(page: 'Page', provider_config, account_name: str) -> str | None:
    """构造 Linux.do（connect.linux.do）OAuth 授权 URL：client_id 取自 /api/status。

    `/api/oauth/state` 有两种失败形态，必须分开对待：
      - 空 body / 挑战页：WAF 边缘节点抖动，短重试即可；
      - **HTTP 429 Too Many Requests**：站点限流。这时一口气重试 5 轮毫无意义
        （2026-12-07 实测：08:00 一小时内跑 27 个号就把额度打满，之后每个号都在这里
        构不出 URL → 回退旧快照 → 快照也过期 → 最终报成难懂的 HTTP 401）。
        所以 429 要退避更久，并明确告知原因。
    """
    data = None
    reason = ''
    # 429 的窗口实测超过 150 秒（15+30+45+60 四轮退避仍然 429），
    # 所以限流分支要允许更长的总等待；非限流的空包仍只给 5 轮短重试。
    MAX_ATTEMPTS = 8
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = await page.evaluate(
                """async () => {
                    const readJson = async (url) => {
                        const r = await fetch(url, { credentials: 'include' });
                        const t = await r.text();
                        if (!t) return {status: r.status, data: null};
                        try { const j = JSON.parse(t); return {status: r.status, data: j.data !== undefined ? j.data : j}; }
                        catch { return {status: r.status, data: null}; }
                    };
                    const status = await readJson('/api/status');
                    const state = await readJson('/api/oauth/state');
                    return {
                        clientId: (status.data && status.data.linuxdo_client_id) || '',
                        state: typeof state.data === 'string' ? state.data
                               : ((state.data && state.data.state) || ''),
                        stateStatus: state.status,
                    };
                }"""
            )
            data = result
            reason = f'state HTTP {result.get("stateStatus")}' if result else 'no result'
        except Exception as exc:
            print(f'[WARN] {account_name}: cannot build LinuxDO OAuth URL: {exc}')
            data = None
            reason = f'exception {str(exc)[:60]}'
        if isinstance(data, dict) and data.get('clientId') and data.get('state'):
            return _linuxdo_authorize_url(data)

        rate_limited = isinstance(data, dict) and data.get('stateStatus') == 429
        if rate_limited:
            _note_rate_limit()
        if attempt < MAX_ATTEMPTS:
            if rate_limited:
                delay = min(20 * attempt, 90)
                print(f'[WARN] {account_name}: LinuxDO OAuth 参数被限流 429'
                      f'（{attempt}/{MAX_ATTEMPTS}），{delay}s 后重试（站点限流，不是掉线）')
            else:
                if attempt > 5:  # 非限流失败只给 5 轮，别把偶发空包拖成长时间空转
                    break
                delay = 2 * attempt
                print(f'[WARN] {account_name}: LinuxDO OAuth 参数未就绪'
                      f'（{attempt}/5，{reason}），{delay}s 后重试')
            await page.wait_for_timeout(delay * 1000)
    print(f'[WARN] {account_name}: LinuxDO OAuth params missing: {str(data)[:120]}')
    return None


def _linuxdo_authorize_url(data: dict) -> str:
    """按 LinuxDO 授权页要求拼装 authorize URL。"""
    from urllib.parse import quote

    return (
        'https://connect.linux.do/oauth2/authorize'
        f'?response_type=code&client_id={quote(data["clientId"])}&state={quote(data["state"])}'
    )


def _note_rate_limit() -> None:
    """把「本轮登录撞上限流」记到 checkin 模块，供是否回退旧快照的判断使用。"""
    try:
        from checkin import mark_login_rate_limited

        mark_login_rate_limited()
    except Exception:  # nosec B110
        pass


async def get_session_cookie_value(page: 'Page', *, cookie_url: str | None = None) -> str | None:
    try:
        cookies = await page.context.cookies(cookie_url) if cookie_url else await page.context.cookies()
    except Exception:
        cookies = await page.context.cookies()
    for c in cookies:
        if c.get('name') == SESSION_COOKIE_NAME and c.get('value'):
            return c['value']
    return None


def _oauth_callback_completed(oauth_page, provider_page, provider_domain: str) -> bool:
    if oauth_page is None:
        return provider_domain in provider_page.url and '/login' not in provider_page.url
    return oauth_page.is_closed() or (
        provider_domain in oauth_page.url and '/login' not in oauth_page.url
    )


def _github_profile_requires_login(oauth_page) -> bool:
    return oauth_page is not None and not oauth_page.is_closed() \
        and oauth_page.url.startswith(GITHUB_LOGIN_URL)



def _github_user_session_expiry(cookies: list[dict]) -> float | None:
    """取 github.com 的 user_session 过期时间戳（秒），取不到返回 None。"""
    for c in cookies or []:
        if c.get('name') == 'user_session' and 'github.com' in (c.get('domain') or ''):
            exp = c.get('expires')
            if exp and exp > 0:
                return float(exp)
    return None


async def github_session_keepalive(page, account_name: str) -> None:
    """访问 github.com 首页触发 user_session 滚动续期（14 天有效期）。

    实测：签到流程只访问 /login/oauth/authorize，不会触发续期；首页访问才会。
    续期只在 GitHub 服务端判定需要时发生（临近到期窗口），所以每天签到都来一次，
    保证在 14 天窗口内一定能续上。
    """
    try:
        context = page.context
        before = _github_user_session_expiry(await context.cookies())
        if before:
            days = (before - time.time()) / 86400
            print(f'[INFO] {account_name}: GitHub user_session 剩余 {days:.1f} 天')
        try:
            await page.goto('https://github.com/', wait_until='domcontentloaded',
                            timeout=min(30_000, 30_000))
            await asyncio.sleep(1.5)
        except Exception as exc:  # nosec B110
            print(f'[WARN] {account_name}: GitHub 首页访问失败（续期跳过）: {str(exc)[:80]}')
            return
        after = _github_user_session_expiry(await context.cookies())
        if after and before and after > before + 60:
            days2 = (after - time.time()) / 86400
            print(f'[INFO] {account_name}: GitHub user_session 已续期 → 剩余 {days2:.1f} 天')
        elif after:
            days2 = (after - time.time()) / 86400
            print(f'[INFO] {account_name}: GitHub user_session 未变化（剩余 {days2:.1f} 天）')
    except Exception as exc:  # nosec B110
        print(f'[WARN] {account_name}: GitHub 会话续期检查异常: {str(exc)[:80]}')


async def perform_github_oauth_login(
    context, page: 'Page', provider_config, account_name: str, timeout_ms: int,
    *, oauth_provider: str = 'github',
) -> BrowserLoginResult | None:
    """完整 GitHub OAuth 登录流程（用于 AgentRouter）。

    流程：登录页 → 点 GitHub →（可选）Authorize → 会话建立 → 验证用户。
    """
    provider_name = provider_config.name
    login_url = f'{provider_config.domain}{provider_config.login_path}'
    if oauth_provider == 'github':
        # GitHub 的 user_session 是 14 天持久会话、不滑动续期；只有访问 github.com 首页
        # 才会在临近到期时重新签发。签到流程只走 OAuth 授权页，所以这里主动触发一次。
        await github_session_keepalive(page, account_name)
    try:
        await navigate_login_page(
            page, login_url, timeout_ms, provider=provider_name, account_name=account_name
        )
    except Exception as exc:
        print(f'[FAILED] {account_name}: login page not reachable: {exc}')
        return None

    already_logged_in = await is_logged_in(page)
    if already_logged_in:
        print(f'[INFO] {account_name}: Already logged in via saved profile, re-doing OAuth to trigger check-in')
    # 站点把「每日签到额度」挂在登录事件上（登录响应 checked_in=true 时才发额度，无独立签到接口）。
    # profile 还是登录态时登录页不会渲染 GitHub 按钮 → 必须强制重走一次真 OAuth，否则是假签到。
    # 「退出登录再重新登录」：agentrouter 等无独立签到接口的站点，额度随「登录事件」发放。
    # 带着有效 session 重走 OAuth 会被服务端当成「绑定」→ 回调被吞、不产生登录事件（假签到：
    # last_login_time 不更新、不发额度）。必须先清站点登录态，再回登录页走一次真实登录。
    if not provider_config.sign_in_path and await get_session_cookie_value(
        page, cookie_url=provider_config.domain
    ):
        # 清态前先留一份快照：GitHub/LinuxDO 第三方会话若已失效，清掉站点 session 就再也
        # 登不回来（既没新登录事件、也没旧会话可签到）→ 该账号当天彻底失败且把原本能用的
        # 会话一起毁掉。有快照才能在登录失败时回滚，退回「用既有 session 签到」这条兜底路。
        global _SESSION_SNAPSHOT
        try:
            _SESSION_SNAPSHOT = {
                'cookies': await context.cookies(provider_config.domain),
                'ls_user': await page.evaluate(
                    "() => { try { return localStorage.getItem('user'); } catch (e) { return null; } }"
                ),
                'domain': provider_config.domain,
            }
            debug_print(f'[INFO] {account_name}: 已保存站点会话快照（清态前）')
        except Exception as exc:  # nosec B110
            _SESSION_SNAPSHOT = None
            debug_print(f'[INFO] {account_name}: 会话快照失败: {exc}')
        await reset_site_login_state(context, page, provider_config, account_name)
        try:
            await navigate_login_page(
                page, login_url, timeout_ms, provider=provider_name, account_name=account_name
            )
        except Exception as exc:  # nosec B110
            debug_print(f'[INFO] reload login page after reset: {exc}')
        already_logged_in = False

    forced_relogin = already_logged_in and not provider_config.sign_in_path
    initial_session = await get_session_cookie_value(page, cookie_url=provider_config.domain)
    pages_before = tuple(context.pages)

    clicked = False
    oauth_page = None
    if not forced_relogin and oauth_provider == 'github':
        clicked = await click_github_login_entry(page, min(timeout_ms, 30_000))
        oauth_page = next((c for c in context.pages if c not in pages_before), None)

        if clicked and oauth_page is None:
            try:
                await page.wait_for_url(
                    lambda url: not (provider_config.domain in str(url) and '/login' in str(url)),
                    timeout=3_000,
                )
            except Exception:  # nosec B110
                pass
            oauth_page = next((c for c in context.pages if c not in pages_before), None)

        if oauth_page is not None:
            print(f'[INFO] {account_name}: GitHub OAuth opened in new page')
            if await confirm_github_oauth(oauth_page, min(timeout_ms, 10_000)):
                print(f'[INFO] {account_name}: Confirmed GitHub authorization')

    still_on_login = provider_config.domain in page.url and '/login' in page.url
    if forced_relogin or oauth_provider != 'github' or not clicked or (oauth_page is None and still_on_login):
        if oauth_provider == 'linuxdo':
            # 顺序至关重要：必须先清站点登录态、再取 state（state 与会话绑定）。
            #  - 带着有效 session 走 OAuth → 回调被当成「绑定」→「该 Linux DO 账户已被绑定」
            #  - 先取 state 再清 session → 回调报 "state is empty or not same"
            await reset_site_login_state(context, page, provider_config, account_name)
            try:
                await page.goto(
                    f'{provider_config.domain}/login',
                    wait_until='domcontentloaded',
                    timeout=min(timeout_ms, 30_000),
                )
            except Exception as exc:  # nosec B110
                debug_print(f'[INFO] reload login page after reset: {exc}')
            auth_url = await build_linuxdo_oauth_authorize_url(page, provider_config, account_name)
            if not auth_url:
                print(f'[FAILED] {account_name}: cannot build LinuxDO OAuth URL (status/state unavailable)')
                return None
        else:
            # agentrouter（额度随「登录事件」发放）：站点还有 session 时直接重走 OAuth 会被
            # 服务端当成「绑定」→ 回调被吞、不产生登录事件（假签到，last_login_time 不动）。
            # 「退出登录再重新登录」：先清站点登录态、再取 state（state 与会话绑定）。
            if not provider_config.sign_in_path and await get_session_cookie_value(
                page, cookie_url=provider_config.domain
            ):
                await reset_site_login_state(context, page, provider_config, account_name)
                try:
                    await page.goto(
                        f'{provider_config.domain}/login',
                        wait_until='domcontentloaded',
                        timeout=min(timeout_ms, 30_000),
                    )
                except Exception as exc:  # nosec B110
                    debug_print(f'[INFO] reload login page after reset: {exc}')
            auth_url = await build_github_oauth_authorize_url(page, provider_config, account_name)
            if not auth_url:
                if forced_relogin:
                    print(f'[FAILED] {account_name}: forced re-login needs OAuth URL but /api/oauth/state unavailable')
                    return None
                auth_url = f'{provider_config.domain}{provider_config.github_auth_path}'
                print(f'[WARN] {account_name}: GitHub entry not triggered from login page, direct nav → {auth_url}')
        if forced_relogin:
            print(f'[INFO] {account_name}: Forced OAuth re-login (daily reward is granted on login) → {auth_url[:110]}')
        initial_session = await get_session_cookie_value(page, cookie_url=provider_config.domain)
        try:
            await page.goto(auth_url, wait_until='domcontentloaded', timeout=min(timeout_ms, 60_000))
        except Exception as exc:
            print(f'[FAILED] {account_name}: direct OAuth nav failed: {exc}')
            return None
        if 'github.com' in page.url and await confirm_github_oauth(page, min(timeout_ms, 10_000)):
            print(f'[INFO] {account_name}: Confirmed GitHub authorization')
        if oauth_provider == 'linuxdo':
            hop_ok = await complete_linuxdo_oauth_hop(page, provider_config, account_name, timeout_ms)
            if not hop_ok:
                # 论坛会话过期会被弹到 linux.do/login；但 connect.linux.do 的
                # auth.session-token 常仍然有效，可直接重新走一次 authorize 免人工续期。
                hop_ok = await retry_linuxdo_oauth_via_connect(
                    page, provider_config, account_name, timeout_ms
                )
            if not hop_ok:
                print(f'[FAILED] {account_name}: LinuxDO 需要交互登录（CF 未过或 Linux.do / connect 会话均已过期）→ 用 VNC 重登该账号')
                await save_login_screenshot(page, provider_name, account_name, 'linuxdo-requires-login')
                return None
            print(f'[INFO] {account_name}: LinuxDO 回调已到达，等待站点完成登录')

    # GitHub 会话失效（profile 里 GitHub 登录态过期/被吊销）→ 明确提示，不装成功。
    # 仅对「无独立签到接口」的站点（登录=签到）致命；anyrouter 这类有 sign_in API 的站点
    # 靠既有站点 session 即可签到，GitHub 侧失败只提示、不拦截（否则会误伤正常签到）。
    if oauth_provider == 'github':
        stuck = oauth_page if (oauth_page is not None and not oauth_page.is_closed()) else page
        try:
            stuck_url = stuck.url or ''
        except Exception:  # nosec B110
            stuck_url = ''
        if 'github.com' in stuck_url and '/login' in stuck_url:
            if provider_config.sign_in_path:
                print(f'[WARN] {account_name}: GitHub 会话已失效（该站点用 sign_in API 签到，继续走既有 session）')
            else:
                # 第三方会话失效 ≠ 今天一定签不到。站点自身 session 若还有效，仍可凭它读
                # 用户信息、确认今日是否已签到。先回滚清态前的快照，再走兜底路径。
                print(f'[WARN] {account_name}: GitHub 会话已失效 → 尝试用站点既有 session 兜底')
                await save_login_screenshot(stuck, provider_name, account_name, 'github-session-expired')
                rolled = await restore_session_snapshot(context, page, provider_config, account_name)
                if rolled:
                    print(f'[INFO] {account_name}: 已回滚站点会话快照，改用既有 session 签到')
                    return await _finish_with_existing_session(
                        context, page, provider_config, provider_name, account_name, timeout_ms
                    )
                print(f'[FAILED] {account_name}: GitHub 会话已失效且无可用站点会话 → 需人工重登')
                return None

    session_changed = await wait_for_session_cookie_change(
        page, min(timeout_ms, 30_000 if forced_relogin else 15_000),
        previous_value=initial_session, cookie_url=provider_config.domain
    )
    if not session_changed:
        print(f'[WARN] {account_name}: session cookie unchanged before verification')

    oauth_completed = _oauth_callback_completed(oauth_page, page, provider_config.domain)
    if _github_profile_requires_login(oauth_page):
        print(f'[FAILED] {account_name}: Saved GitHub profile requires interactive login')
        await save_login_screenshot(oauth_page, provider_name, account_name, 'github-login-required')
        return None

    # 关键：OAuth 回调把用户数据写进 SPA 的 localStorage.user（含 id/quota/checked_in），
    # 但随后导航到 /console 时，阿里云 WAF 会插入挑战页——挑战页是独立文档，SPA 不会重新
    # 水合，localStorage 里的 user 会被清掉。所以必须在任何 /console 导航之前把它读出来。
    # 注意：OAuth 往往在弹窗页（oauth_page）里完成回调，数据写在那个页面的 origin 下，
    # 所以两个页面都要试，不能只读主页。
    early_ls_user: dict | None = None
    _ls_js = ("() => { try { return JSON.parse(localStorage.getItem('user') || 'null'); }"
              " catch (e) { return null; } }")
    for _cand, _label in (
        (oauth_page if (oauth_page is not None and not oauth_page.is_closed()) else None, 'oauth_page'),
        (page, 'main_page'),
    ):
        if _cand is None:
            continue
        try:
            _ls = await _cand.evaluate(_ls_js)
        except Exception:  # nosec B110
            continue
        if isinstance(_ls, dict) and _ls.get('id'):
            early_ls_user = dict(_ls)
            print(f'[INFO] {account_name}: 读到 SPA localStorage.user（来源 {_label}, '
                  f'id={_ls.get("id")}, checked_in={_ls.get("checked_in")}）')
            break

    console_url = f'{provider_config.domain}/console'
    user_profile = await verify_browser_login(page, console_url, timeout_ms)
    if not user_profile and early_ls_user:
        user_profile = dict(early_ls_user)
        print(f'[INFO] {account_name}: 用导航前的 localStorage.user 作为登录数据')
    if not user_profile and not (session_changed and oauth_completed):
        print(f'[FAILED] {account_name}: OAuth login failed - not verified')
        await save_login_screenshot(page, provider_name, account_name, 'oauth-not-authenticated')
        return None
    if not user_profile:
        print(f'[INFO] {account_name}: OAuth verified by callback + session cookie change')

    # 用浏览器内 fetch 获取 api_user（OAuth 场景 session 已在浏览器内）
    # WAF（阿里云 acw 系列）会偶发对 XHR 也返回 200 夹页 → 重载文档让挑战 JS 跑一遍再重试
    if not user_profile:
        info_url = f'{provider_config.domain}{provider_config.user_info_path}'
        for attempt in range(1, 4):
            user_profile = await probe_user_info_in_page(page, provider_config, account_name)
            if user_profile:
                if attempt > 1:
                    print(f'[INFO] {account_name}: 页内 fetch 第 {attempt} 次取到用户信息')
                break
            print(f'[WARN] {account_name}: 页内 fetch 未取到用户信息（第 {attempt}/3 次）')
            # 阿里云 WAF 对 /api/user/self 有专门的 JS 挑战规则（响应 200 + aliyun_waf_aa 挑战页）：
            # fetch/XHR 拿到挑战页不会执行挑战 JS，只能用「文档导航」让挑战脚本跑一遍拿到 cookie
            if attempt == 1:
                try:
                    await page.goto(info_url, wait_until='domcontentloaded', timeout=min(timeout_ms, 30_000))
                    await asyncio.sleep(3)
                    try:
                        await page.reload(wait_until='domcontentloaded', timeout=min(timeout_ms, 30_000))
                    except Exception:  # nosec B110
                        pass
                    acw = [c['name'] for c in await context.cookies(provider_config.domain)]
                    print(f'[INFO] {account_name}: 文档导航跑了 WAF 挑战，cookies={acw}')
                except Exception as exc:  # nosec B110
                    print(f'[WARN] {account_name}: WAF 挑战导航失败: {str(exc)[:80]}')
            else:
                try:
                    await page.reload(wait_until='domcontentloaded', timeout=min(timeout_ms, 30_000))
                except Exception:  # nosec B110
                    pass
            await asyncio.sleep(2)

    # 页内 fetch 全失败（阿里云 WAF 已升级成滑块人机验证，浏览器内无论怎么重试都过不去）
    # → 用同一份 cookie 从服务器直连该接口，实测直连可正常返回 JSON。
    if not user_profile:
        user_profile = await fetch_user_info_direct(
            context, provider_config, account_name, timeout_ms
        )

    # 最终兜底：SPA 登录回调写入的 localStorage.user（含 id/checked_in/quota）
    # 阿里云 WAF 只对 /api/user/self 有 JS 挑战规则，登录回调数据不受影响。
    # 必须在 /console 导航之前读：WAF 挑战页会清掉 SPA 写入的 localStorage。
    if not user_profile:
        try:
            ls_user = await page.evaluate(
                """() => { try { return JSON.parse(localStorage.getItem('user') || 'null'); } catch (e) { return null; } }"""
            )
        except Exception:  # nosec B110
            ls_user = None
        if isinstance(ls_user, dict) and ls_user.get('id'):
            user_profile = dict(ls_user)
            print(f'[INFO] {account_name}: 改用 localStorage.user 作登录数据 '
                  f'(id={ls_user.get("id")}, checked_in={ls_user.get("checked_in")})')

    # 签到确据：登录响应带 checked_in（SPA 存进 localStorage.user），/api/user/self 不返回该字段
    if isinstance(user_profile, dict):
        try:
            ls_user = await page.evaluate(
                "() => { try { return JSON.parse(localStorage.getItem('user') || 'null'); }"
                " catch (e) { return null; } }"
            )
            if isinstance(ls_user, dict) and ls_user.get('id') and 'checked_in' in ls_user:
                user_profile['checked_in'] = bool(ls_user.get('checked_in'))
                user_profile['last_login_time'] = ls_user.get('last_login_time')
                print(f"[INFO] {account_name}: login checked_in={user_profile['checked_in']}, "
                      f"last_login_time={ls_user.get('last_login_time')}")
        except Exception:  # nosec B110
            pass

    cookies = await context.cookies()
    all_cookies = {c['name']: c['value'] for c in cookies if c.get('name') and c.get('value')}
    if not all_cookies.get('session'):
        print(f'[FAILED] {account_name}: no provider session cookie produced')
        return None

    api_user = str(user_profile['id']) if user_profile and user_profile.get('id') is not None else None
    print(f'[SUCCESS] {account_name}: OAuth login successful, got {len(all_cookies)} cookies')
    # 本次登录事件的时间戳：站点把每日额度挂在「登录事件」上，只有它能证明这一轮真的登录过。
    login_at = None
    try:
        if isinstance(user_profile, dict) and user_profile.get('last_login_time'):
            login_at = int(user_profile.get('last_login_time'))
    except Exception:  # nosec B110
        login_at = None
    if login_at:
        print(f'[INFO] {account_name}: 本次登录事件 last_login_time={login_at}')
    return BrowserLoginResult(cookies=all_cookies, api_user=api_user, user_profile=user_profile,
                              login_at=login_at)


async def wait_for_session_cookie_change(
    page: 'Page', timeout_ms: int, *, previous_value: str | None, cookie_url: str | None = None
) -> bool:
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        current = await get_session_cookie_value(page, cookie_url=cookie_url)
        if current and current != previous_value:
            return True
        await asyncio.sleep(0.4)
    return False


async def probe_user_info_in_page(page: 'Page', provider_config, account_name: str) -> dict | None:
    """在浏览器页内用 fetch 调 /api/user/self（复用浏览器会话）。"""
    try:
        result = await page.evaluate(
            _USER_INFO_PROBE_JS,
            [provider_config.user_info_path, provider_config.api_user_key, ''],
        )
        if isinstance(result, dict) and result.get('success') and isinstance(result.get('data'), dict):
            return _extract_user_profile(result)
        debug_print(f'[INFO] {account_name}: probe user info returned: {str(result)[:200]}')
    except Exception as exc:
        debug_print(f'[INFO] {account_name}: probe failed: {exc}')
    return None


async def fetch_user_info_direct(
    context, provider_config, account_name: str, timeout_ms: int = 30_000
) -> dict | None:
    """直连读 /api/user/self，绕开被 WAF 滑块拦死的浏览器/代理链路。

    2026-12-06 实测：阿里云 WAF 对该接口下发了滑块人机验证，
    浏览器内 fetch 与走代理都只会拿到 16KB 的 Access Verification 页；
    但用同一份 cookie 从服务器直连（httpx，不走 proxy）稳定返回 200 JSON。
    这里把浏览器 context 里的 cookie 拿出来直连一次，作为最后一道兜底。
    """
    try:
        import httpx

        cookies = await context.cookies()
        jar = {c['name']: c['value'] for c in cookies
               if c.get('name') and c.get('value')}
        if not jar:
            return None

        api_user = ''
        try:
            ls_user = await page_eval_ls_user(context)
            if isinstance(ls_user, dict) and ls_user.get('id') is not None:
                api_user = str(ls_user['id'])
        except Exception:  # nosec B110
            api_user = ''

        url = f'{provider_config.domain}{provider_config.user_info_path}'
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                          '(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'Referer': f'{provider_config.domain}/console/personal',
            'Origin': provider_config.domain,
        }
        if api_user:
            headers[provider_config.api_user_key] = api_user

        with httpx.Client(http2=True, timeout=timeout_ms / 1000,
                          follow_redirects=True, cookies=jar) as direct:
            resp = direct.get(url, headers=headers)
        if resp.status_code != 200 or resp.text.lstrip()[:1] != '{':
            print(f'[WARN] {account_name}: 直连兜底未取到 JSON '
                  f'(status={resp.status_code}, len={len(resp.text)})')
            return None
        payload = resp.json()
        profile = _extract_user_profile(payload)
        if profile:
            quit_ = profile.get('quota')
            print(f'[INFO] {account_name}: 直连兜底取得用户信息 '
                  f'(quota={quit_}, used={profile.get("used_quota")})')
        return profile
    except Exception as exc:
        print(f'[WARN] {account_name}: 直连兜底失败: {str(exc)[:80]}')
        return None


async def page_eval_ls_user(context) -> dict | None:
    """从 context 的任一页面读 localStorage.user（用于拿 New-Api-User 头）。"""
    for pg in context.pages:
        try:
            data = await pg.evaluate(
                "() => { try { return JSON.parse(localStorage.getItem('user') || 'null'); } catch (e) { return null; } }"
            )
            if isinstance(data, dict) and data.get('id') is not None:
                return data
        except Exception:  # nosec B110
            continue
    return None


async def complete_github_oauth_from_page(
    context, page: 'Page', provider_config, account_name: str, timeout_ms: int,
    *, oauth_provider: str = 'github',
) -> dict | None:
    """从已打开的登录页完成 OAuth 并返回用户 profile（供 login_with_credentials 复用）。"""
    result = await perform_github_oauth_login(
        context, page, provider_config, account_name, timeout_ms, oauth_provider=oauth_provider
    )
    return result.user_profile if result else None
