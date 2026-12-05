"""面板内 GitHub OAuth 登录（纯重定向，无 VNC）。

流程：
1. 面板点「GitHub 登录」→ POST /api/accounts/{id}/github-login/start
   服务端调站点 /api/oauth/state?mode=login 拿 state，拼出
   github.com/login/oauth/authorize?client_id=..&state=..&scope=user:email 返回。
2. 前端 window.open(authorize_url) → 用户在自己的浏览器里登录 GitHub 并点 Authorize。
3. GitHub 回调站点 /oauth/github → 站点在用户浏览器种下 session cookie，跳到 /console。
4. 用户回到站点标签页，点书签栏里的「回传签到面板」书签（或面板引导页里的一键链接），
   把 document.cookie 回传 POST /api/accounts/{id}/github-login/collect。
5. 服务端存 session cookie → 之后每日签到复用（配合 WAF cookie 缓存 + 失败重试链）。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from web.database import get_account, get_provider, update_account

router = APIRouter()

# 书签从站点域回传 → 跨域：手动 CORS（仅 collect/bookmarklet 需要）
_CORS = {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type',
}


@router.options('/api/accounts/{account_id}/github-login/collect')
async def _cors_collect(account_id: int):
    return JSONResponse({'success': True}, headers=_CORS)


@router.options('/api/accounts/{account_id}/github-login/bookmarklet')
async def _cors_bookmarklet(account_id: int):
    return JSONResponse({'success': True}, headers=_CORS)

STATE_TTL_SECONDS = 600
# account_id -> {'state': str, 'provider': str, 'domain': str, 'issued_at': float}
_pending: dict[int, dict[str, Any]] = {}

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36')


async def _provider_domain(provider: str, account: dict) -> str | None:
    row = await get_provider(provider)
    domain = (row or {}).get('domain') or ''
    if not domain.startswith('http'):
        domain = account.get('domain') or ''
    return domain.rstrip('/') or None


async def _site_client_id(domain: str) -> str | None:
    """从站点 /api/status 拿 github_client_id（NewAPI 标准接口）。WAF 站点走代理。"""
    try:
        async with httpx.AsyncClient(timeout=25, headers={'User-Agent': UA},
                                     follow_redirects=True, proxy=_proxy_or_none()) as c:
            r = await c.get(f'{domain}/api/status')
            data = r.json().get('data') or {}
            cid = data.get('github_client_id')
            return str(cid) if cid else None
    except Exception:
        return None


async def _site_oauth_state(domain: str) -> str | None:
    """调站点 /api/oauth/state?mode=login 拿本次授权的 state。WAF 站点走代理。"""
    try:
        async with httpx.AsyncClient(timeout=25, headers={'User-Agent': UA},
                                     follow_redirects=True, proxy=_proxy_or_none()) as c:
            r = await c.get(f'{domain}/api/oauth/state', params={'mode': 'login'})
            j = r.json()
            return j.get('data') if j.get('success') else None
    except Exception:
        return None


async def _browser_site_params(domain: str) -> tuple[str | None, str | None, bool | None]:
    """用容器内 Chromium 过 WAF，在站点页面里 fetch client_id/state。

    返回 (client_id, state, github_oauth)。WAF（阿里云 acw_sc__v2 JS 挑战）只挡
    httpx/curl 这类客户端，真实 Chromium 能正常通过 —— 手机端因此无需任何书签操作。
    """
    try:
        from playwright.async_api import async_playwright
    except Exception:
        return None, None, None
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            ctx = await browser.new_context(user_agent=UA)
            page = await ctx.new_page()
            await page.goto(f'{domain}/login', wait_until='domcontentloaded', timeout=60000)
            await page.wait_for_timeout(4000)
            data = await page.evaluate(
                """async () => {
                    const out = {};
                    try {
                        const s = await (await fetch('/api/status', {cache: 'no-store'})).json();
                        const d = s.data || {};
                        out.github_oauth = d.github_oauth;
                        out.client_id = d.github_client_id;
                    } catch (e) { out.err_status = String(e); }
                    try {
                        const t = await (await fetch('/api/oauth/state?mode=login', {cache: 'no-store'})).json();
                        out.state = t.success ? t.data : null;
                    } catch (e) { out.err_state = String(e); }
                    return out;
                }"""
            )
            await browser.close()
            return (data.get('client_id') or None,
                    data.get('state') or None,
                    data.get('github_oauth'))
    except Exception:
        return None, None, None


def _proxy_or_none() -> str | None:
    import os
    return os.getenv('CHECKIN_PROXY_URL', '').strip() or None


@router.post('/api/accounts/{account_id}/github-login/start')
async def api_github_login_start(account_id: int):
    """生成 GitHub 授权 URL，前端 window.open 跳转。"""
    account = await get_account(account_id)
    if not account:
        return JSONResponse({'success': False, 'message': '账号不存在'})
    domain = await _provider_domain(account['provider'], account)
    if not domain:
        return JSONResponse({'success': False, 'message': '该账号的站点域名未配置'})

    import time
    client_id = await _site_client_id(domain)
    state = await _site_oauth_state(domain)
    if not client_id or not state:
        # WAF 挡了 http 客户端 → 用容器内真实 Chromium 在站点页面里拿参数
        client_id, state, gh_enabled = await _browser_site_params(domain)
        if gh_enabled is False:
            return JSONResponse({'success': False, 'github_unsupported': True,
                                 'message': '该站点没有开启 GitHub 登录，请改用「浏览器登录」模式（站点账号密码）'})
    if not client_id or not state:
        return JSONResponse({'success': False,
                             'message': '无法获取站点 OAuth 参数（client_id/state），请稍后重试或改用「浏览器登录」模式'})

    _pending[account_id] = {
        'state': state, 'provider': account['provider'],
        'domain': domain, 'issued_at': time.time(),
    }
    authorize_url = (f'https://github.com/login/oauth/authorize'
                     f'?client_id={client_id}&state={state}&scope=user:email')
    return JSONResponse({'success': True, 'authorize_url': authorize_url, 'domain': domain})


@router.post('/api/accounts/{account_id}/github-login/collect')
async def api_github_login_collect(account_id: int, request: Request):
    """接收书签/手动回传的站点 cookie，验证并保存。"""
    import time
    pend = _pending.get(account_id)
    account = await get_account(account_id)
    if not account:
        return JSONResponse({'success': False, 'message': '账号不存在'})

    # 兼容 JSON 与表单（书签用 fetch JSON；手工粘贴也走 JSON）
    try:
        data = await request.json()
    except Exception:
        data = {'cookies': (await request.form()).get('cookies', ''),
                'state': ''}

    raw = (data.get('cookies') or '').strip()
    if not raw:
        return JSONResponse({'success': False, 'message': '未收到 cookie / 令牌'})

    # 手机端最省事的绑定方式：直接粘站点控制台里的 API 令牌（sk-...）
    if raw.startswith('sk-'):
        await update_account(
            account_id,
            auth_method='cookie',
            cookies=json.dumps({'api_key': raw}),
            last_status='pending',
        )
        _pending.pop(account_id, None)
        return JSONResponse({'success': True, 'api_user': account.get('api_user') or '',
                             'user': 'API 令牌模式'}, headers=_CORS)

    # 解析 document.cookie 字符串
    cookies: dict[str, str] = {}
    if raw.startswith('{'):
        try:
            cookies = json.loads(raw)
        except json.JSONDecodeError:
            return JSONResponse({'success': False, 'message': 'cookie JSON 格式不正确'})
    else:
        for pair in raw.split(';'):
            if '=' in pair:
                k, _, v = pair.strip().partition('=')
                cookies[k.strip()] = v.strip()

    session = cookies.get('session', '')
    if not session:
        return JSONResponse({'success': False,
                             'message': 'cookie 里没有 session，请确认是在站点页面上回传'})

    # 用 session 调站点 /api/user/self 验证有效性并拿 api_user（WAF 站走代理）
    domain = (pend or {}).get('domain') or await _provider_domain(account['provider'], account)
    api_user = None
    user_profile = None
    for attempt_proxy in (_proxy_or_none(), None):  # 先代理，失败再直连
        try:
            async with httpx.AsyncClient(timeout=25, headers={
                    'User-Agent': UA, 'session': session,
                    'New-Api-User': cookies.get('new-api-user', '') or '0'},
                    follow_redirects=True, proxy=attempt_proxy) as c:
                r = await c.get(f'{domain}/api/user/self')
                j = r.json()
                if j.get('success'):
                    user_profile = j.get('data') or {}
                    api_user = str(user_profile.get('id')) if user_profile.get('id') is not None else None
                    break
        except Exception:
            continue

    if api_user is None and not (pend and time.time() - pend['issued_at'] < STATE_TTL_SECONDS):
        # 验证失败且 state 也过期 → 大概率 cookie 无效
        return JSONResponse({'success': False, 'message': 'session 验证失败（/api/user/self 不通过），请重新授权'},
                            headers=_CORS)

    await update_account(
        account_id,
        auth_method='github',
        cookies=json.dumps({'session': session}),
        api_user=api_user or account.get('api_user') or '',
        last_status='success' if api_user else 'pending',
    )
    _pending.pop(account_id, None)
    return JSONResponse({'success': True, 'api_user': api_user,
                         'user': (user_profile or {}).get('display_name')
                         or (user_profile or {}).get('username') or ''},
                        headers=_CORS)


@router.get('/api/accounts/{account_id}/github-login/authorize-bookmark')
async def api_github_login_authorize_bookmark(account_id: int):
    """授权书签：在站点页面上执行，由用户浏览器自己拿 client_id/state 并跳转 GitHub。

    用于服务端被 WAF 拦截的站点（如 agentrouter.top）。
    """
    account = await get_account(account_id)
    if not account:
        return JSONResponse({'success': False, 'message': '账号不存在'})
    domain = await _provider_domain(account['provider'], account) or ''

    if not domain:
        return JSONResponse({'success': False, 'message': '该账号的站点域名未配置'})
    collect_path = f'/api/accounts/{account_id}/github-login/collect'
    code = (
        "javascript:(async function(){"
        "try{"
        "const S=await (await fetch('/api/status')).json();const D=S.data||{};"
        "const cid=D.github_client_id;if(!cid){alert('该站点未开启 GitHub 登录');return;}"
        "const st=await (await fetch('/api/oauth/state?mode=login',{cache:'no-store'})).json();"
        "if(!st.success||!st.data){alert('获取 state 失败');return;}"
        "sessionStorage.__gh_panel='" + collect_path + "';"
        "location.href='https://github.com/login/oauth/authorize?client_id='+cid+'&state='+encodeURIComponent(st.data)+'&scope=user:email';"
        "}catch(e){alert('失败: '+e);}})();"
    )
    return JSONResponse({'success': True, 'code': code, 'domain': domain}, headers=_CORS)


@router.get('/api/accounts/{account_id}/github-login/bookmarklet')
async def api_github_login_bookmarklet(account_id: int):
    """生成一键回传书签（javascript: 链接），用户在站点页面上点它即完成回传。"""
    account = await get_account(account_id)
    if not account:
        return JSONResponse({'success': False, 'message': '账号不存在'})
    # 面板地址由前端把当前 origin 注入 window.__PANEL__ 后再拼书签
    code = (
        "javascript:(function(){"
        "fetch(window.__PANEL__ + '/api/accounts/" + str(account_id) + "/github-login/collect',"
        "{method:'POST',headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({cookies:document.cookie})})"
        ".then(r=>r.json()).then(j=>{"
        "document.title=j.success?'✅ 已回传面板':'❌ '+(j.message||'失败');"
        "alert(j.success?'登录态已回传签到面板，可关闭此页回到面板':'回传失败: '+(j.message||''));})"
        ".catch(e=>alert('回传失败: '+e));})();"
    )
    return JSONResponse({'success': True, 'code': code}, headers=_CORS)


# ─────────── GitHub 会话导入（服务器侧 GitHub 登录态同步） ───────────
# agentrouter 每天要在服务器浏览器里完成一次 GitHub OAuth 登录；服务器侧没有
# GitHub 登录态时会卡在 GitHub 登录页。用户在桌面浏览器「Copy as cURL」粘贴过来，
# 这里注入到账号 profile 并验证，之后每天的「退出登录→重登」即可全自动。


@router.post('/api/accounts/{account_id}/github-session/import')
async def api_github_session_import(account_id: int, request: Request):
    import asyncio
    from core.github_session import import_github_session
    from web.database import get_account
    from web.scheduler import _checkin_lock, run_checkin_single_locked

    account = await get_account(account_id)
    if not account:
        return JSONResponse({'success': False, 'message': '账号不存在'})
    try:
        body = await request.json()
    except Exception:  # nosec B110
        body = {}
    raw = str((body or {}).get('raw') or '')
    if not raw.strip():
        return JSONResponse({'success': False, 'message': '内容为空：请粘贴 Copy as cURL 的内容'})
    try:
        async with _checkin_lock:
            ok, msg = await import_github_session(account, raw)
    except Exception as exc:  # nosec B110
        return JSONResponse({'success': False, 'message': f'导入异常: {str(exc)[:120]}'})
    if ok:
        # 导入成功后自动跑一次签到验证（后台执行，不阻塞响应）
        asyncio.create_task(run_checkin_single_locked(account, triggered_by='manual'))
        return JSONResponse({'success': True, 'message': f'GitHub 会话已同步（@{msg}），已自动触发一次签到，稍后看日志'})
    return JSONResponse({'success': False, 'message': msg})


@router.post('/api/accounts/{account_id}/github-session/check')
async def api_github_session_check(account_id: int):
    from core.github_session import check_github_session
    from web.database import get_account
    from web.scheduler import _checkin_lock

    account = await get_account(account_id)
    if not account:
        return JSONResponse({'success': False, 'message': '账号不存在'})
    try:
        async with _checkin_lock:
            ok, msg = await check_github_session(account)
    except Exception as exc:  # nosec B110
        return JSONResponse({'success': False, 'message': f'检查异常: {str(exc)[:120]}'})
    if ok:
        return JSONResponse({'success': True, 'message': f'GitHub 会话有效（@{msg}）'})
    return JSONResponse({'success': False, 'message': f'GitHub 会话无效：{msg}'})
