import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from web.database import (
    create_account,
    delete_account,
    get_account,
    get_all_accounts,
    get_all_providers,
    get_provider,
    toggle_account,
    update_account,
)

router = APIRouter()


@router.get('/accounts')
async def accounts_page(request: Request):
    from web.app import templates
    accounts = await get_all_accounts()
    # 卡片状态按当天判断：当天已成功过的账号，即使最后一次结果是失败也显示成功
    from web.database import get_today_status_map
    today_status = await get_today_status_map()
    for acc in accounts:
        if not acc.get('enabled'):
            acc['last_status'] = 'disabled'
            continue
        ts = today_status.get(acc['id'])
        if ts is not None:
            acc['last_status'] = ts
    providers = await get_all_providers()
    return templates.TemplateResponse(request=request, name='accounts.html', context={
        'accounts': accounts, 'providers': providers, 'active_page': 'accounts',
    })


@router.post('/api/accounts')
async def api_create_account(request: Request):
    data = await request.json()
    name = data.get('name', '').strip()
    provider = data.get('provider', 'anyrouter').strip()
    auth_method = data.get('auth_method', 'cookie').strip()
    domain = data.get('domain', '').strip()

    if not name:
        return JSONResponse({'success': False, 'message': '请填写账号名称'})

    provider_row = await get_provider(provider)
    if provider_row and not provider_row.get('domain'):
        if not domain:
            return JSONResponse({'success': False, 'message': '该 Provider 为模板，请填写域名'})
        if not domain.startswith(('http://', 'https://')):
            return JSONResponse({'success': False, 'message': '域名需以 http:// 或 https:// 开头'})

    if auth_method in ('github', 'linuxdo'):
        # GitHub / LinuxDO 登录：无需密码/Cookie，登录态由持久化浏览器 profile 承载
        account_id = await create_account(name=name, provider=provider, auth_method=auth_method,
                                          domain=domain)
    elif auth_method == 'browser_login':
        username = data.get('username', '').strip()
        password = data.get('password', '').strip()
        if not username or not password:
            return JSONResponse({'success': False, 'message': '请填写用户名和密码'})
        account_id = await create_account(name=name, provider=provider, auth_method='browser_login',
                                          username=username, password=password, domain=domain)
    else:
        cookies_raw = data.get('cookies', '').strip()
        api_user = data.get('api_user', '').strip()
        if not cookies_raw:
            return JSONResponse({'success': False, 'message': '请填写 Cookies 或 API 令牌'})
        # 直接粘 sk- 开头的 API 令牌 → 存成令牌模式（手机端最省事，无需书签/控制台）
        if cookies_raw.startswith('sk-'):
            cookies_raw = json.dumps({'api_key': cookies_raw})
        elif not cookies_raw.startswith('{'):
            cookies_raw = json.dumps({'session': cookies_raw})
        else:
            try:
                parsed = json.loads(cookies_raw)
            except json.JSONDecodeError:
                return JSONResponse({'success': False, 'message': 'Cookies JSON 格式不正确'})
            if not isinstance(parsed, dict):
                return JSONResponse({'success': False, 'message': 'Cookies JSON 必须是对象'})
        # API 令牌模式不需要 API User ID
        has_token = 'api_key' in json.loads(cookies_raw)
        if not api_user and not has_token:
            return JSONResponse({'success': False, 'message': '请填写 Cookies 和 API User ID'})
        account_id = await create_account(name=name, provider=provider, auth_method='cookie',
                                          cookies=cookies_raw, api_user=api_user, domain=domain)

    return JSONResponse({'success': True, 'id': account_id})


@router.put('/api/accounts/{account_id}')
async def api_update_account(account_id: int, request: Request):
    data = await request.json()
    account = await get_account(account_id)
    if not account:
        return JSONResponse({'success': False, 'message': '账号不存在'})

    updates: dict = {}
    if 'name' in data:
        name = data['name'].strip()
        if not name:
            return JSONResponse({'success': False, 'message': '名称不能为空'})
        updates['name'] = name
    if 'provider' in data:
        updates['provider'] = data['provider'].strip()
    if 'domain' in data:
        updates['domain'] = data['domain'].strip()

    auth_method = data.get('auth_method', account.get('auth_method', 'cookie'))
    updates['auth_method'] = auth_method

    if auth_method in ('github', 'linuxdo'):
        # GitHub / LinuxDO 登录模式：切换后无需密码/Cookie
        pass
    elif auth_method == 'browser_login':
        username = data.get('username', '').strip()
        password = data.get('password', '').strip()
        if username:
            updates['username'] = username
        if password:
            updates['password'] = password
    else:
        cookies_raw = data.get('cookies', '').strip()
        if cookies_raw:
            if not cookies_raw.startswith('{'):
                cookies_raw = json.dumps({'session': cookies_raw})
            else:
                try:
                    json.loads(cookies_raw)
                except json.JSONDecodeError:
                    return JSONResponse({'success': False, 'message': 'Cookies JSON 格式不正确'})
            updates['cookies'] = cookies_raw
        api_user = data.get('api_user', '').strip()
        if api_user:
            updates['api_user'] = api_user

    await update_account(account_id, **updates)
    return JSONResponse({'success': True})


@router.delete('/api/accounts/{account_id}')
async def api_delete_account(account_id: int):
    await delete_account(account_id)
    return JSONResponse({'success': True})


@router.post('/api/accounts/{account_id}/toggle')
async def api_toggle_account(account_id: int):
    await toggle_account(account_id)
    return JSONResponse({'success': True})
