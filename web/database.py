"""SQLite 数据层（Web 面板用）。"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta

import aiosqlite

DB_PATH = os.getenv('CHECKIN_DB_PATH', os.path.join(os.path.dirname(os.path.dirname(__file__)), 'data', 'checkin.db'))


async def get_db() -> aiosqlite.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute('PRAGMA journal_mode=WAL')
    return db


async def init_db() -> None:
    db = await get_db()
    try:
        await db.executescript('''
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT 'anyrouter',
                auth_method TEXT NOT NULL DEFAULT 'cookie',
                cookies TEXT NOT NULL DEFAULT '',
                api_user TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                password TEXT NOT NULL DEFAULT '',
                domain TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_checkin TEXT,
                last_status TEXT,
                last_balance REAL,
                last_used REAL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS providers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                domain TEXT NOT NULL,
                login_path TEXT DEFAULT '/login',
                sign_in_path TEXT DEFAULT '/api/user/checkin',
                user_info_path TEXT DEFAULT '/api/user/self',
                api_user_key TEXT DEFAULT 'new-api-user',
                bypass_method TEXT,
                waf_cookie_names TEXT,
                is_builtin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS checkin_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER,
                account_name TEXT NOT NULL,
                provider TEXT NOT NULL,
                status TEXT NOT NULL,
                balance REAL,
                used_quota REAL,
                message TEXT,
                triggered_by TEXT NOT NULL DEFAULT 'schedule',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS waf_cookies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_id TEXT NOT NULL UNIQUE,
                cookies TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );
        ''')
        await _migrate_schema(db)
        await _seed_builtin_providers(db)
        await db.commit()
    finally:
        await db.close()


async def _migrate_schema(db) -> None:
    """轻量迁移：为已存在的旧库补齐新增列。"""
    async def has_column(table: str, column: str) -> bool:
        cursor = await db.execute(f'PRAGMA table_info({table})')
        rows = await cursor.fetchall()
        return any(r['name'] == column for r in rows)

    # providers.oauth_flow：GitHub OAuth 强制登录（AgentRouter 等）
    if not await has_column('providers', 'oauth_flow'):
        await db.execute('ALTER TABLE providers ADD COLUMN oauth_flow INTEGER NOT NULL DEFAULT 0')
    # accounts.auth_method 已存在；storage_state 用于持久化 GitHub 登录态（可选）
    if not await has_column('accounts', 'storage_state'):
        await db.execute("ALTER TABLE accounts ADD COLUMN storage_state TEXT NOT NULL DEFAULT ''")


async def _seed_builtin_providers(db) -> None:
    builtins = [
        ('anyrouter', 'https://anyrouter.top', '/login', '/api/user/sign_in',
         '/api/user/self', 'new-api-user', 'waf_cookies',
         json.dumps(['acw_tc', 'cdn_sec_tc', 'acw_sc__v2']), 0),
        ('agentrouter', 'https://agentrouter.org', '/login', None,
         '/api/user/self', 'new-api-user', 'waf_cookies', json.dumps(['acw_tc']), 1),
    ]
    for b in builtins:
        cursor = await db.execute('SELECT id FROM providers WHERE name = ?', (b[0],))
        if not await cursor.fetchone():
            await db.execute(
                '''INSERT INTO providers (name, domain, login_path, sign_in_path, user_info_path,
                   api_user_key, bypass_method, waf_cookie_names, oauth_flow, is_builtin, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)''',
                (*b, datetime.now().isoformat())
            )


# ─────────────── Accounts ───────────────


async def get_all_accounts() -> list[dict]:
    db = await get_db()
    try:
        cursor = await db.execute('SELECT * FROM accounts ORDER BY id')
        return [dict(r) for r in await cursor.fetchall()]
    finally:
        await db.close()


async def get_today_status_map() -> dict[int, str]:
    """返回 {account_id: status}，按当天(CST)的 checkin_logs 判断。

    当天有成功记录 → 'success'/'already_checked_in'；只有失败 → 'failed'；
    无当天记录 → 不在映射中（由调用方保留原 last_status）。
    用于卡片显示：当天已签过成功的账号，即使最后一次结果是失败，也显示成功。
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(os.environ.get('TZ', 'Asia/Shanghai'))
    today = datetime.now(tz).strftime('%Y-%m-%d')
    db = await get_db()
    try:
        cursor = await db.execute(
            'SELECT account_id, status FROM checkin_logs '
            'WHERE substr(created_at, 1, 10) = ? ORDER BY id',
            (today,),
        )
        rows = await cursor.fetchall()
    finally:
        await db.close()
    result: dict[int, str] = {}
    for r in rows:
        aid = r['account_id']
        status = r['status']
        if status in ('success', 'already_checked_in'):
            result[aid] = status  # 成功优先
        elif aid not in result or result[aid] not in ('success', 'already_checked_in'):
            result[aid] = status  # 失败/存疑状态以最后一条为准
    return result


async def get_account(account_id: int) -> dict | None:
    db = await get_db()
    try:
        cursor = await db.execute('SELECT * FROM accounts WHERE id = ?', (account_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None
    finally:
        await db.close()


async def get_enabled_accounts() -> list[dict]:
    db = await get_db()
    try:
        cursor = await db.execute('SELECT * FROM accounts WHERE enabled = 1 ORDER BY id')
        return [dict(r) for r in await cursor.fetchall()]
    finally:
        await db.close()


async def create_account(name: str, provider: str, auth_method: str = 'cookie',
                         cookies: str = '', api_user: str = '', username: str = '',
                         password: str = '', domain: str = '') -> int:
    now = datetime.now().isoformat()
    db = await get_db()
    try:
        cursor = await db.execute(
            '''INSERT INTO accounts (name, provider, auth_method, cookies, api_user,
               username, password, domain, enabled, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)''',
            (name, provider, auth_method, cookies, api_user, username, password, domain, now, now)
        )
        await db.commit()
        return cursor.lastrowid
    finally:
        await db.close()


async def update_account(account_id: int, **kwargs) -> None:
    kwargs['updated_at'] = datetime.now().isoformat()
    set_clause = ', '.join(f'{k} = ?' for k in kwargs)
    db = await get_db()
    try:
        await db.execute(f'UPDATE accounts SET {set_clause} WHERE id = ?', list(kwargs.values()) + [account_id])
        await db.commit()
    finally:
        await db.close()


async def delete_account(account_id: int) -> None:
    db = await get_db()
    try:
        await db.execute('DELETE FROM accounts WHERE id = ?', (account_id,))
        await db.commit()
    finally:
        await db.close()


async def toggle_account(account_id: int) -> None:
    db = await get_db()
    try:
        await db.execute('UPDATE accounts SET enabled = 1 - enabled, updated_at = ? WHERE id = ?',
                         (datetime.now().isoformat(), account_id))
        await db.commit()
    finally:
        await db.close()


# ─────────────── Providers ───────────────


async def get_all_providers() -> list[dict]:
    db = await get_db()
    try:
        cursor = await db.execute('SELECT * FROM providers ORDER BY is_builtin DESC, id')
        return [dict(r) for r in await cursor.fetchall()]
    finally:
        await db.close()


async def get_provider(name: str) -> dict | None:
    db = await get_db()
    try:
        cursor = await db.execute('SELECT * FROM providers WHERE name = ?', (name,))
        row = await cursor.fetchone()
        return dict(row) if row else None
    finally:
        await db.close()


async def create_provider(name: str, domain: str, **kwargs) -> None:
    db = await get_db()
    try:
        waf_names = kwargs.get('waf_cookie_names', '')
        if isinstance(waf_names, list):
            waf_names = json.dumps(waf_names)
        await db.execute(
            '''INSERT INTO providers (name, domain, login_path, sign_in_path, user_info_path,
               api_user_key, bypass_method, waf_cookie_names, oauth_flow, is_builtin, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)''',
            (name, domain,
             kwargs.get('login_path', '/login'),
             kwargs.get('sign_in_path', '/api/user/checkin'),
             kwargs.get('user_info_path', '/api/user/self'),
             kwargs.get('api_user_key', 'new-api-user'),
             kwargs.get('bypass_method'),
             waf_names,
             1 if kwargs.get('oauth_flow') else 0,
             datetime.now().isoformat())
        )
        await db.commit()
    finally:
        await db.close()


async def update_provider(name: str, **kwargs) -> None:
    if 'waf_cookie_names' in kwargs and isinstance(kwargs['waf_cookie_names'], list):
        kwargs['waf_cookie_names'] = json.dumps(kwargs['waf_cookie_names'])
    set_clause = ', '.join(f'{k} = ?' for k in kwargs)
    db = await get_db()
    try:
        await db.execute(f'UPDATE providers SET {set_clause} WHERE name = ?', list(kwargs.values()) + [name])
        await db.commit()
    finally:
        await db.close()


async def delete_provider(name: str) -> None:
    db = await get_db()
    try:
        await db.execute('DELETE FROM providers WHERE name = ? AND is_builtin = 0', (name,))
        await db.commit()
    finally:
        await db.close()


# ─────────────── Logs ───────────────


async def add_checkin_log(account_id: int, account_name: str, provider: str, status: str,
                          balance=None, used_quota=None, message='', triggered_by='schedule') -> None:
    db = await get_db()
    try:
        await db.execute(
            '''INSERT INTO checkin_logs (account_id, account_name, provider, status,
               balance, used_quota, message, triggered_by, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (account_id, account_name, provider, status, balance, used_quota, message,
             triggered_by, datetime.now().isoformat())
        )
        await db.commit()
    finally:
        await db.close()


async def get_checkin_logs(limit=50, offset=0, account_id=None, status=None) -> list[dict]:
    db = await get_db()
    try:
        conditions, params = [], []
        if account_id is not None:
            conditions.append('account_id = ?')
            params.append(account_id)
        if status:
            conditions.append('status = ?')
            params.append(status)
        where = f'WHERE {" AND ".join(conditions)}' if conditions else ''
        params.extend([limit, offset])
        cursor = await db.execute(
            f'SELECT * FROM checkin_logs {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?', params
        )
        return [dict(r) for r in await cursor.fetchall()]
    finally:
        await db.close()


async def get_log_count(account_id=None, status=None) -> int:
    db = await get_db()
    try:
        conditions, params = [], []
        if account_id is not None:
            conditions.append('account_id = ?')
            params.append(account_id)
        if status:
            conditions.append('status = ?')
            params.append(status)
        where = f'WHERE {" AND ".join(conditions)}' if conditions else ''
        cursor = await db.execute(f'SELECT COUNT(*) as cnt FROM checkin_logs {where}', params)
        row = await cursor.fetchone()
        return row['cnt']
    finally:
        await db.close()


# ─────────────── Settings ───────────────


async def get_setting(key: str, default=None):
    db = await get_db()
    try:
        cursor = await db.execute('SELECT value FROM settings WHERE key = ?', (key,))
        row = await cursor.fetchone()
        return row['value'] if row else default
    finally:
        await db.close()


async def set_setting(key: str, value: str) -> None:
    db = await get_db()
    try:
        await db.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)', (key, value))
        await db.commit()
    finally:
        await db.close()


# ─────────────── WAF cookie cache ───────────────

WAF_CACHE_HOURS = 24


async def get_cached_waf_cookies(provider_id: str) -> dict | None:
    db = await get_db()
    try:
        cursor = await db.execute('SELECT cookies, expires_at FROM waf_cookies WHERE provider_id = ?', (provider_id,))
        row = await cursor.fetchone()
        if not row:
            return None
        if datetime.now() >= datetime.fromisoformat(row['expires_at']):
            return None
        return json.loads(row['cookies'])
    except Exception:
        return None
    finally:
        await db.close()


async def save_waf_cookies(provider_id: str, cookies: dict) -> None:
    now = datetime.now()
    db = await get_db()
    try:
        await db.execute(
            '''INSERT INTO waf_cookies (provider_id, cookies, fetched_at, expires_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(provider_id) DO UPDATE SET
                   cookies = excluded.cookies,
                   fetched_at = excluded.fetched_at,
                   expires_at = excluded.expires_at''',
            (provider_id, json.dumps(cookies), now.isoformat(), (now + timedelta(hours=WAF_CACHE_HOURS)).isoformat())
        )
        await db.commit()
    finally:
        await db.close()


async def delete_waf_cookies(provider_id: str) -> None:
    db = await get_db()
    try:
        await db.execute('DELETE FROM waf_cookies WHERE provider_id = ?', (provider_id,))
        await db.commit()
    finally:
        await db.close()


async def cleanup_expired_waf_cookies() -> int:
    db = await get_db()
    try:
        cursor = await db.execute('DELETE FROM waf_cookies WHERE expires_at < ?', (datetime.now().isoformat(),))
        await db.commit()
        return cursor.rowcount
    finally:
        await db.close()
