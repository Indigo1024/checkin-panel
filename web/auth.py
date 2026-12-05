"""Web 认证（HMAC token + 密码登录）。"""

from __future__ import annotations

import hashlib
import hmac
import os
import time

from fastapi import Request, Response
from fastapi.responses import RedirectResponse

SECRET_KEY = os.getenv('SECRET_KEY', 'checkin-panel-secret-change-me')
ADMIN_PASSWORD = os.getenv('ADMIN_PASSWORD', 'admin')
TOKEN_MAX_AGE = 86400 * 7  # 7 天


def _sign_token(timestamp: str) -> str:
    msg = f'{timestamp}:{ADMIN_PASSWORD}'.encode()
    return hmac.new(SECRET_KEY.encode(), msg, hashlib.sha256).hexdigest()[:32]


def create_token() -> str:
    ts = str(int(time.time()))
    return f'{ts}:{_sign_token(ts)}'


def verify_token(token: str) -> bool:
    if not token:
        return False
    try:
        parts = token.split(':')
        if len(parts) != 2:
            return False
        ts, sig = parts
        if int(time.time()) - int(ts) > TOKEN_MAX_AGE:
            return False
        return hmac.compare_digest(sig, _sign_token(ts))
    except (ValueError, IndexError):
        return False


def verify_password(password: str) -> bool:
    return hmac.compare_digest(password, ADMIN_PASSWORD)


# ── 免密直登链接（/login?token=<magic>）──
# 令牌与「密钥+密码」绑定：静态、永久有效，改 ADMIN_PASSWORD 即全部失效。
MAGIC_LABEL = 'magic-link'


def create_magic_token() -> str:
    msg = f'{MAGIC_LABEL}:{ADMIN_PASSWORD}'.encode()
    return hmac.new(SECRET_KEY.encode(), msg, hashlib.sha256).hexdigest()


def verify_magic_token(token: str) -> bool:
    if not token:
        return False
    return hmac.compare_digest(token, create_magic_token())


def is_authenticated(request: Request) -> bool:
    return verify_token(request.cookies.get('auth_token'))


def set_auth_cookie(response: Response) -> Response:
    response.set_cookie(
        key='auth_token', value=create_token(), max_age=TOKEN_MAX_AGE,
        httponly=True, samesite='lax',
    )
    return response


LOGIN_EXEMPT_PATHS = ('/login', '/static', '/healthz', '/favicon.ico', '/apple-touch-icon.png')
# 书签回传来自站点域名（跨域、无面板 cookie），必须免鉴权；仅豁免这两个精确路径
GITHUB_LOGIN_EXEMPT = ('/github-login/collect', '/github-login/bookmarklet')


async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if any(path.startswith(p) for p in LOGIN_EXEMPT_PATHS):
        return await call_next(request)
    if path.startswith('/api/accounts/') and any(path.endswith(s) for s in GITHUB_LOGIN_EXEMPT):
        return await call_next(request)
    if not is_authenticated(request):
        return RedirectResponse(url='/login', status_code=302)
    return await call_next(request)
