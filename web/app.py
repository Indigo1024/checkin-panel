"""Web 管理面板主应用。"""

from __future__ import annotations

import logging
import os
from typing import Annotated

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware

from web.auth import auth_middleware, is_authenticated, set_auth_cookie, verify_password
from web.database import init_db
from web.failure_reason import summarize_reason
from web.routes.accounts import router as accounts_router
from web.routes.checkin import router as checkin_router
from web.routes.github_login import router as github_login_router
from web.routes.logs import router as logs_router
from web.routes.providers import router as providers_router

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')

PANEL_TITLE = os.getenv('PANEL_TITLE', '签到管理').strip() or '签到管理'

app = FastAPI(title=PANEL_TITLE, docs_url=None, redoc_url=None)

BASE_DIR = os.path.dirname(__file__)
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, 'templates'))
templates.env.globals['panel_title'] = PANEL_TITLE
app.mount('/static', StaticFiles(directory=os.path.join(BASE_DIR, 'static')), name='static')

app.add_middleware(BaseHTTPMiddleware, dispatch=auth_middleware)

app.include_router(accounts_router)
app.include_router(providers_router)
app.include_router(checkin_router)
app.include_router(logs_router)
app.include_router(github_login_router)


@app.on_event('startup')
async def startup():
    await init_db()
    from web.scheduler import start_scheduler
    start_scheduler()


@app.get('/healthz')
async def healthz():
    return {'ok': True}


@app.get('/favicon.ico', include_in_schema=False)
async def favicon_ico():
    from fastapi.responses import FileResponse
    return FileResponse(os.path.join(BASE_DIR, 'static', 'favicon.ico'))


@app.get('/apple-touch-icon.png', include_in_schema=False)
async def apple_touch_icon():
    from fastapi.responses import FileResponse
    return FileResponse(os.path.join(BASE_DIR, 'static', 'apple-touch-icon.png'))


@app.get('/login', response_class=HTMLResponse)
async def login_page(request: Request, token: str | None = None):
    # 免密直登链接：/login?token=<magic>（令牌与密码绑定，改密码即全部失效）
    if token:
        from web.auth import verify_magic_token
        if verify_magic_token(token):
            response = RedirectResponse(url='/', status_code=302)
            return set_auth_cookie(response)
    if is_authenticated(request):
        return RedirectResponse(url='/', status_code=302)
    return templates.TemplateResponse(request=request, name='login.html', context={'error': None})


@app.post('/login', response_class=HTMLResponse)
async def login_submit(request: Request, password: Annotated[str, Form(...)]):
    if verify_password(password):
        response = RedirectResponse(url='/', status_code=302)
        return set_auth_cookie(response)
    return templates.TemplateResponse(request=request, name='login.html', context={'error': '密码错误'})


@app.get('/logout')
async def logout():
    response = RedirectResponse(url='/login', status_code=302)
    response.delete_cookie('auth_token')
    return response


@app.get('/', response_class=HTMLResponse)
async def dashboard(request: Request):
    from web.database import get_all_accounts, get_checkin_logs, get_setting, get_today_status_map
    accounts = await get_all_accounts()
    # 卡片状态按当天判断：当天已成功过的账号，即使最后一次结果是失败也显示成功
    today_status = await get_today_status_map()
    for acc in accounts:
        if not acc.get('enabled'):
            acc['last_status'] = 'disabled'
            continue
        ts = today_status.get(acc['id'])
        if ts is not None:
            acc['last_status'] = ts
    enabled_accounts = [acc for acc in accounts if acc.get('enabled')]
    success_count = sum(1 for acc in enabled_accounts if acc.get('last_status') in {'success', 'already_checked_in'})
    failed_count = sum(1 for acc in enabled_accounts if acc.get('last_status') in {'failed', 'already_checked_in_unverified'})
    deferred_count = sum(1 for acc in enabled_accounts if acc.get('last_status') == 'deferred')
    total_balance = round(
        sum(acc.get('last_balance') or 0 for acc in accounts if acc.get('last_balance') is not None), 2
    )
    recent_logs = await get_checkin_logs(limit=10)
    for log in recent_logs:
        log.update(summarize_reason(log.get('status'), log.get('message')))

    cron_expr = await get_setting('cron_expression', '0 8 * * *')
    from web.scheduler import get_next_run_time

    return templates.TemplateResponse(request=request, name='dashboard.html', context={
        'accounts': accounts,
        'enabled_count': len(enabled_accounts),
        'success_count': success_count,
        'failed_count': failed_count,
        'deferred_count': deferred_count,
        'recent_logs': recent_logs,
        'total_balance': total_balance,
        'cron_expression': cron_expr,
        'next_run': get_next_run_time(),
        'active_page': 'dashboard',
    })


@app.get('/api/settings/schedule')
async def get_schedule():
    from web.database import get_setting
    from web.scheduler import get_next_run_time
    cron_expr = await get_setting('cron_expression', '0 8 * * *')
    return {'success': True, 'cron_expression': cron_expr, 'next_run': get_next_run_time()}


@app.post('/api/settings/schedule')
async def update_schedule(request: Request):
    data = await request.json()
    cron_expr = data.get('cron_expression', '').strip()
    if not cron_expr:
        return JSONResponse({'success': False, 'message': 'Cron 表达式不能为空'})
    if len(cron_expr.split()) != 5:
        return JSONResponse({'success': False, 'message': 'Cron 表达式需要 5 个字段'})
    from web.scheduler import update_schedule as do_update
    await do_update(cron_expr)
    from web.scheduler import get_next_run_time
    return {'success': True, 'next_run': get_next_run_time()}
