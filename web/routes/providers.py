import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from web.database import create_provider, delete_provider, get_all_providers, get_provider, update_provider

router = APIRouter()


@router.get('/providers')
async def providers_page(request: Request):
    from web.app import templates
    providers = await get_all_providers()
    for p in providers:
        try:
            p['waf_cookie_names_list'] = json.loads(p['waf_cookie_names']) if p['waf_cookie_names'] else []
        except (json.JSONDecodeError, TypeError):
            p['waf_cookie_names_list'] = []
    return templates.TemplateResponse(request=request, name='providers.html', context={
        'providers': providers, 'active_page': 'providers',
    })


@router.post('/api/providers')
async def api_create_provider(request: Request):
    data = await request.json()
    name = data.get('name', '').strip()
    domain = data.get('domain', '').strip()
    if not name or not domain:
        return JSONResponse({'success': False, 'message': '请填写名称和域名'})
    if await get_provider(name):
        return JSONResponse({'success': False, 'message': '该名称已存在'})

    await create_provider(
        name=name, domain=domain,
        login_path=data.get('login_path', '/login'),
        sign_in_path=data.get('sign_in_path') or None,
        user_info_path=data.get('user_info_path', '/api/user/self'),
        api_user_key=data.get('api_user_key', 'new-api-user'),
        bypass_method=data.get('bypass_method'),
        waf_cookie_names=data.get('waf_cookie_names') or [],
    )
    return JSONResponse({'success': True})


@router.put('/api/providers/{name}')
async def api_update_provider(name: str, request: Request):
    data = await request.json()
    updates = {}
    for key in ('domain', 'login_path', 'sign_in_path', 'user_info_path', 'api_user_key',
                'bypass_method', 'waf_cookie_names'):
        if key in data:
            updates[key] = data[key]
    if 'sign_in_path' in updates and not updates['sign_in_path']:
        updates['sign_in_path'] = None
    await update_provider(name, **updates)
    return JSONResponse({'success': True})


@router.delete('/api/providers/{name}')
async def api_delete_provider(name: str):
    await delete_provider(name)
    return JSONResponse({'success': True})
