"""签到调度与执行（Web 层）。

复用 checkin.py 的核心逻辑 + WAF cookie 缓存 + 特殊重试链。
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from core.config import AccountConfig, AppConfig, ProviderConfig
from web.database import (
    add_checkin_log,
    cleanup_expired_waf_cookies,
    get_all_providers,
    get_cached_waf_cookies,
    get_checkin_logs,
    get_enabled_accounts,
    get_setting,
    set_setting,
    update_account,
)

logger = logging.getLogger('checkin')
_tz = ZoneInfo(os.environ.get('TZ', 'Asia/Shanghai'))
scheduler = AsyncIOScheduler(timezone=_tz)

# 自动触发来源：只有这些才启用「今日已成功则不重跑」的幂等跳过。
# 手动点击（manual）、CLI 单号（cli）属于人工干预，要照常执行。
_AUTO_TRIGGERS = frozenset({'schedule', 'retry', 'cron'})
_checkin_lock = asyncio.Lock()

# 跨进程文件锁：面板调度与 systemd 兜底/补跑是不同进程，asyncio.Lock 只在进程内
# 有效。用文件锁保证同一时刻只有一个签到任务在跑，避免同一浏览器 profile 被
# 两个 Chromium 同时操作（表现为非 JSON 的 WAF 挑战页响应、会话互相覆盖）。
_LOCK_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'data', '.checkin-run.lock')


def _acquire_run_lock():
    """获取跨进程文件锁；已被占用时返回 None。"""
    fd = os.open(_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None

ALREADY_KEYWORDS = ('已经签到', '已签到', '重复签到', 'already checked', 'already signed')


def _is_already_checked_in_message(message: str | None) -> bool:
    if not message:
        return False
    text = str(message).strip().lower()
    return any(kw.lower() in text for kw in ALREADY_KEYWORDS)


def _normalize_status(success: bool, message: str | None,
                      checkin_status: str | None = None) -> tuple[str, bool]:
    """归一化状态。以 checkin_status 为准，消息文本只作兜底。

    注意：不能凭消息里出现「already」就判成功——站点在 WAF 干扰下会回「已签到」
    但额度并未到账。成功与否只认 checkin.py 给出的额度判定结果。
    """
    if checkin_status:
        if checkin_status in ('success', 'already_checked_in'):
            return checkin_status, True
        if checkin_status in ('deferred', 'already_checked_in_unverified'):
            return checkin_status, False
        if checkin_status == 'failed':
            return 'failed', False
    if success:
        return 'success', True
    if _is_already_checked_in_message(message):
        return 'already_checked_in', True
    # 限流（含 429）不是账号问题，归 deferred 交给补跑，别记成当天真实失败
    if _is_rate_limited(message or ''):
        return 'deferred', False
    return 'failed', False


def start_scheduler() -> None:
    async def _setup():
        cron_expr = await get_setting('cron_expression', '0 8 * * *')
        _schedule_job(cron_expr)

    loop = asyncio.get_event_loop()
    loop.create_task(_setup())
    if not scheduler.running:
        scheduler.start()


async def update_schedule(cron_expr: str) -> None:
    await set_setting('cron_expression', cron_expr)
    _schedule_job(cron_expr)


def _schedule_job(cron_expr: str) -> None:
    if scheduler.get_job('checkin_job'):
        scheduler.remove_job('checkin_job')
    parts = cron_expr.strip().split()
    if len(parts) == 5:
        trigger = CronTrigger(minute=parts[0], hour=parts[1], day=parts[2],
                              month=parts[3], day_of_week=parts[4])
        scheduler.add_job(_scheduled_checkin, trigger, id='checkin_job',
                          name='Scheduled Check-in', replace_existing=True, misfire_grace_time=3600)
        logger.info(f'Scheduled checkin job with cron: {cron_expr}')


async def _scheduled_checkin() -> None:
    logger.info('Scheduled check-in triggered')
    try:
        deleted = await cleanup_expired_waf_cookies()
        if deleted:
            logger.info(f'Cleaned up {deleted} expired WAF cookie entries')
    except Exception as e:
        logger.warning(f'WAF cookie cleanup failed: {e}')
    await run_checkin_task(triggered_by='schedule')


def get_next_run_time() -> str | None:
    job = scheduler.get_job('checkin_job')
    if job and job.next_run_time:
        return job.next_run_time.strftime('%Y-%m-%d %H:%M:%S')
    return None


async def _build_app_config(provider_name: str) -> tuple[AppConfig, ProviderConfig] | None:
    """从数据库构造 AppConfig（含所有 providers，支持自定义平台）。"""
    rows = await get_all_providers()
    extra: dict = {}
    target: ProviderConfig | None = None
    for r in rows:
        data = {
            'domain': r['domain'],
            'login_path': r['login_path'] or '/login',
            'sign_in_path': r['sign_in_path'],
            'user_info_path': r['user_info_path'] or '/api/user/self',
            'api_user_key': r['api_user_key'] or 'new-api-user',
            'bypass_method': r['bypass_method'],
            'waf_cookie_names': json.loads(r['waf_cookie_names']) if r['waf_cookie_names'] else None,
            'oauth_flow': bool(r['oauth_flow']) if 'oauth_flow' in r.keys() else False,
        }
        if r['name'] == provider_name:
            data['domain'] = (data['domain'] or '').rstrip('/')
        extra[r['name']] = data

    app_config = AppConfig.load_from_env(extra_providers=extra)
    target = app_config.get_provider(provider_name)
    if not target:
        return None
    return app_config, target


def _resolve_domain(provider_config: ProviderConfig, account_row: dict) -> str | None:
    """Provider 无域名时使用账号自定义域名（模板 Provider）。"""
    if provider_config.domain:
        return provider_config.domain
    account_domain = (account_row.get('domain') or '').rstrip('/')
    if account_domain:
        provider_config.domain = account_domain
        return account_domain
    return None


def _db_account_to_config(acc: dict) -> AccountConfig:
    cookies = acc['cookies']
    try:
        cookies = json.loads(cookies)
    except (json.JSONDecodeError, TypeError):
        pass
    return AccountConfig(
        cookies=cookies,
        api_user=acc['api_user'],
        provider=acc['provider'],
        name=acc['name'],
        # Web 面板中 username/password 用于浏览器登录模式
        email=acc.get('username') or None if acc.get('auth_method') == 'browser_login' else None,
        password=acc.get('password') or None if acc.get('auth_method') == 'browser_login' else None,
        # 'cookie' | 'browser_login' | 'github'
        auth_method=acc.get('auth_method', 'cookie'),
    )


async def _log_and_update(account_row: dict, status: str, message: str,
                          balance=None, used=None, triggered_by='manual') -> None:
    # 失败不覆盖当天已有的成功状态：AgentRouter 每次重登都算「新一天」，
    # 后续一次失败的复跑会把早上已成功的 last_status 盖成 failed，
    # 面板上就变成「今天没签上」，还要人再去开 VNC —— 2026-12-07 踩过。
    if status in ('failed', 'already_checked_in_unverified') and await _today_had_success(account_row):
        logger.info(f'[KEEP] {account_row.get("name")}: 今日已成功过，'
                    f'本次 {status} 只记日志、不覆盖成功状态')
        try:
            await add_checkin_log(
                account_id=account_row['id'], account_name=account_row['name'],
                provider=account_row['provider'], status=status, balance=None,
                used_quota=None, message=message, triggered_by=triggered_by,
            )
        except Exception as e:
            logger.warning(f'add_checkin_log failed: {e}')
        return

    update_data = {'last_checkin': datetime.now().isoformat(), 'last_status': status}
    if balance is not None:
        update_data['last_balance'] = balance
    if used is not None:
        update_data['last_used'] = used
    try:
        await update_account(account_row['id'], **update_data)
    except Exception as e:
        logger.warning(f'update_account failed: {e}')
    try:
        await add_checkin_log(
            account_id=account_row['id'], account_name=account_row['name'],
            provider=account_row['provider'], status=status, balance=balance,
            used_quota=used, message=message, triggered_by=triggered_by,
        )
    except Exception as e:
        logger.warning(f'add_checkin_log failed: {e}')


async def _apply_waf_cache(account_row: dict, provider_config: ProviderConfig):
    """WAF cookie 缓存（24h）：命中则合并进账号 cookies 并跳过浏览器启动。

    返回 (provider_config, account_row)；未命中时 provider_config 原样返回。
    """
    from dataclasses import replace

    if not provider_config.needs_waf_cookies():
        return provider_config, account_row

    cache_key = f'{provider_config.name}:{provider_config.domain}'
    try:
        cached = await get_cached_waf_cookies(cache_key)
    except Exception as e:
        logger.warning(f'WAF cache lookup failed: {e}')
        cached = None

    if not cached:
        # 缓存未命中：启动一次浏览器抓取，然后写缓存（同 provider 的后续账号直接复用）
        try:
            from checkin import get_waf_cookies_with_browser

            login_url = f'{provider_config.domain}{provider_config.login_path}'
            cached = await get_waf_cookies_with_browser(
                account_row['name'], login_url, provider_config.waf_cookie_names,
                use_proxy=provider_config.use_proxy,
            )
            if cached:
                from web.database import save_waf_cookies
                await save_waf_cookies(cache_key, cached)
                logger.info(f'WAF cookies cached for 24h (key={cache_key})')
        except Exception as e:
            logger.warning(f'WAF cookie fetch failed: {e}')
            cached = None

    if not cached:
        return provider_config, account_row

    # 合并 WAF cookies → 账号 cookies，并关闭该 provider 的 WAF 抓取
    raw = account_row.get('cookies')
    try:
        raw = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        raw = None
    user_cookies = raw if isinstance(raw, dict) else {}
    merged = {**cached, **user_cookies}
    merged_row = {**account_row, 'cookies': json.dumps(merged)}
    no_waf_provider = replace(provider_config, bypass_method=None, waf_cookie_names=None)
    return no_waf_provider, merged_row


async def run_checkin_single_locked(account_row: dict, triggered_by: str = 'manual') -> dict:
    """带锁的单账号签到入口（供 Web 手动按钮、CLI 单号与会话导入复用），防止连点并发或与定时任务撞车。"""
    async with _checkin_lock:
        lock_fd = _acquire_run_lock()
        if lock_fd is None:
            msg = '另一个签到任务正在运行，请稍后重试'
            logger.info(f'[SKIP] {account_row.get("name")}: {msg}')
            return {'success': False, 'status': 'skipped', 'message': msg}
        try:
            return await run_checkin_single(account_row, triggered_by=triggered_by)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)


async def _today_already_ok(account_row: dict) -> bool:
    """当天（CST）是否已有成功/已签记录。

    `already_checked_in_unverified` 不算——那是存疑，需要补跑复验。
    """
    try:
        logs = await get_checkin_logs(limit=200)
        account_id = account_row.get('id')
        today = datetime.now(_tz).strftime('%Y-%m-%d')
        for lg in logs:
            if lg.get('account_id') != account_id:
                continue
            ts = str(lg.get('created_at') or '')
            if ts.startswith(today) and lg.get('status') in ('success', 'already_checked_in'):
                return True
    except Exception as e:
        logger.warning(f'读取签到日志失败，不启用幂等跳过: {e}')
    return False


async def _today_had_success(account_row: dict) -> bool:
    """当天是否已经成功过（用于「失败不覆盖成功」保护，与触发来源无关）。"""
    return await _today_already_ok(account_row)


async def run_checkin_single(account_row: dict, triggered_by: str = 'manual') -> dict:
    """单账号签到（复用核心 check_in_account 逻辑）。

    幂等保护只作用于**自动任务**（schedule / retry / cron），手动点击照常执行：
    当天已经签到的号再重登只会 ① 重走 OAuth 打爆 `/api/oauth/state`（429）；
    ② 失败时把早上已成功的 last_status 覆盖成 failed。
    2026-12-07 实测：早上 08:00 成功的 4 个号，被上午的排查与补跑用失败结果盖掉了。
    """
    from checkin import check_in_account

    if triggered_by in _AUTO_TRIGGERS and await _today_already_ok(account_row):
        name = account_row.get('name')
        print(f'[SKIP] {name}: 今日已签到成功，自动任务不重跑'
              f'（避免覆盖成功状态、空耗限流额度）')
        return {'success': True, 'status': 'already_checked_in',
                'message': 'already checked in today (skip re-run)'}

    built = await _build_app_config(account_row['provider'])
    if not built:
        msg = f'Provider "{account_row["provider"]}" not found'
        await _log_and_update(account_row, 'failed', msg, triggered_by=triggered_by)
        return {'success': False, 'status': 'failed', 'message': msg}
    app_config, provider_config = built

    if not _resolve_domain(provider_config, account_row):
        msg = f'Provider "{account_row["provider"]}" 无域名，且账号未指定域名'
        await _log_and_update(account_row, 'failed', msg, triggered_by=triggered_by)
        return {'success': False, 'status': 'failed', 'message': msg}

    # WAF cookie 缓存（仅 cookie 模式；浏览器登录模式自带会话无需预取）
    if account_row.get('auth_method', 'cookie') == 'cookie':
        provider_config, account_row = await _apply_waf_cache(account_row, provider_config)
        app_config = AppConfig(providers={**app_config.providers, provider_config.name: provider_config})

    account_config = _db_account_to_config(account_row)

    try:
        success, _info_before, info_after = await check_in_account(account_config, 0, app_config)

        checkin_message = (info_after or {}).get('checkin_message', '') or ''
        status, success = _normalize_status(success, checkin_message,
                                            (info_after or {}).get('checkin_status'))
        balance = (info_after or {}).get('quota') if (info_after or {}).get('success') else None
        used = (info_after or {}).get('used_quota') if (info_after or {}).get('success') else None

        msg = checkin_message
        if not msg:
            if (info_after or {}).get('success'):
                msg = f'Balance: ${balance}, Used: ${used}'
            else:
                msg = (info_after or {}).get('error', '') or 'Check-in failed'

        await _log_and_update(account_row, status, msg, balance, used, triggered_by)
        return {'success': success, 'status': status, 'message': msg}

    except Exception as e:
        msg = str(e)[:200]
        await _log_and_update(account_row, 'failed', msg, triggered_by=triggered_by)
        return {'success': False, 'status': 'failed', 'message': msg}


def _batch_size() -> int:
    """每批并发的账号数。8 核可跑 2-3；浏览器启动峰值受 pids_limit 限制，默认 2。"""
    try:
        n = int(os.getenv('CHECKIN_BATCH_SIZE', '2'))
    except ValueError:
        n = 2
    return max(1, min(n, 4))


def _retry_round_limit() -> int:
    """单轮补跑最多处理多少个账号；0 表示不限。"""
    try:
        return max(0, int(os.getenv('CHECKIN_RETRY_ROUND_LIMIT', '3')))
    except ValueError:
        return 3


def _is_rate_limited(message: str) -> bool:
    """限流/网络类失败不是账号问题：当场重试无用，留到下一次补跑。

    2026-12-07 补充关键一条：站点 `/api/oauth/state` 会返回 **HTTP 429**，
    旧清单里没有 429，于是限流被算成「当天真实失败」，既不补跑又看着像掉线。
    现象链：429 → OAuth URL 构不出 → 回退旧快照 → 快照已失效 → 最终报成 HTTP 401。
    """
    low = (message or '').lower()
    return ('http_ratelimit' in low or 'denied by' in low or 'timeout' in low
            or 'net::err' in low or 'sign-in page not ready' in low
            or 'waf challenge not cleared' in low or 'linuxdo sign-in button not found' in low
            or '429' in low or 'too many requests' in low or '限流' in low
            or 'rate limited' in low)


async def _run_accounts(accounts: list[dict], triggered_by: str) -> tuple[int, int, list[dict]]:
    """串行按顺序跑账号，号间留间隔；限流/网络失败留到下次补跑，不计为当天失败。

    返回 (success, failed, deferred)。
    """
    try:
        gap = float(os.getenv('CHECKIN_ACCOUNT_GAP', '45'))
    except ValueError:
        gap = 45.0

    success_count = 0
    failed_count = 0
    deferred: list[dict] = []
    for index, acc in enumerate(accounts, 1):
        logger.info(f'[RUN] {index}/{len(accounts)} {acc["name"]}')
        try:
            res = await run_checkin_single(acc, triggered_by=triggered_by)
        except Exception as e:  # 单号异常不影响后续账号
            logger.error(f'Error checking in {acc["name"]}: {e}')
            res = {'success': False, 'status': 'failed', 'message': str(e)[:200]}
        message = str(res.get('message') or '')
        status = res.get('status') or ('success' if res.get('success') else 'failed')
        if status == 'deferred' or 'deferred' in message.lower():
            deferred.append(acc)
            logger.info(f'[DEFER] {acc["name"]}: {message or "限流/网络未通"}')
            if index < len(accounts) and gap > 0:
                await asyncio.sleep(gap)
            continue
        if status in ('success', 'already_checked_in'):
            success_count += 1
        elif _is_rate_limited(message):
            deferred.append(acc)
            logger.info(f'[DEFER] {acc["name"]}: 限流/网络未通，留待下次补跑')
        else:
            failed_count += 1  # 含 already_checked_in_unverified（存疑，按未完成补跑）
        if index < len(accounts) and gap > 0:
            await asyncio.sleep(gap)
    if deferred:
        logger.info(f'[DEFER] {len(deferred)} 个账号留待下次: {[a["name"] for a in deferred]}')
    return success_count, failed_count, deferred


async def _accounts_needing_retry() -> list[dict]:
    """补跑候选：last_status='failed' 且当天（CST）没有 success 记录。

    避免重复跑已成功的账号——每个账号每天只需成功一次，重跑只会白耗会话。
    """
    from web.database import get_checkin_logs

    accounts = await get_enabled_accounts()
    today = datetime.now(_tz).strftime('%Y-%m-%d')
    ok_today: set = set()
    try:
        logs = await get_checkin_logs(limit=500)
        for lg in logs:
            ts = str(lg.get('created_at') or '')
            if ts.startswith(today) and lg.get('status') in ('success', 'already_checked_in'):
                ok_today.add(lg.get('account_id'))
    except Exception as e:
        logger.warning(f'读取签到日志失败，补跑将按 last_status 判断: {e}')

    todo = []
    for acc in accounts:
        if acc.get('id') in ok_today:
            continue
        # 已达本轮回合上限的号留到下一轮，避免同一出口被连续打满
        if _retry_round_limit() and len(todo) >= _retry_round_limit():
            break
        if (acc.get('last_status') or '') in ('success', 'already_checked_in'):
            # 当天已成功（日志读不到时用 last_status 兜底）
            last = str(acc.get('last_checkin') or '')
            if last.startswith(today):
                continue
        todo.append(acc)
    return todo


async def _run_accounts_legacy(accounts: list[dict], triggered_by: str) -> tuple[int, int]:
    """分批并发跑一批账号，返回 (success, failed)。批次间串行。"""
    size = _batch_size()
    success_count = 0
    failed_count = 0
    for i in range(0, len(accounts), size):
        batch = accounts[i:i + size]
        logger.info(f'[BATCH] {i // size + 1} 批: {[a["name"] for a in batch]}')
        results = await asyncio.gather(
            *(run_checkin_single(a, triggered_by=triggered_by) for a in batch),
            return_exceptions=True,
        )
        for acc, res in zip(batch, results):
            if isinstance(res, Exception):
                failed_count += 1
                logger.error(f'Error checking in {acc["name"]}: {res}')
                continue
            status = res.get('status') or ('success' if res.get('success') else 'failed')
            if status in ('success', 'already_checked_in'):
                success_count += 1
            else:
                failed_count += 1
    return success_count, failed_count


async def run_checkin_task(triggered_by: str = 'schedule', retry_only: bool = False) -> dict:
    """跑全部启用账号；retry_only=True 时只跑「失败且当天未成功」的账号。

    跨进程文件锁：面板调度与 systemd 兜底/补跑是不同进程，asyncio.Lock 管不到，
    必须用文件锁防止同一时刻跑两个签到任务（同 profile 并发会互扰）。
    """
    lock_fd = _acquire_run_lock()
    if lock_fd is None:
        logger.info(f'[SKIP] 另一个签到任务正在运行，本次跳过（triggered_by={triggered_by}）')
        return {'success_count': 0, 'failed_count': 0, 'total_count': 0, 'skipped': True}
    try:
        async with _checkin_lock:
            if retry_only:
                accounts = await _accounts_needing_retry()
                if not accounts:
                    logger.info('补跑：没有需要补跑的账号')
                    return {'success_count': 0, 'failed_count': 0, 'total_count': 0, 'retry_only': True}
                logger.info(f'补跑 {len(accounts)} 个账号: {[a["name"] for a in accounts]}')
            else:
                accounts = await get_enabled_accounts()
                if not accounts:
                    logger.info('No enabled accounts found')
                    return {'success_count': 0, 'total_count': 0}

            total_count = len(accounts)
            success_count, failed_count, deferred = await _run_accounts(accounts, triggered_by)

            if failed_count > 0:
                try:
                    from core.notify import notify
                    notify.push_message('Check-in Alert',
                                        f'签到完成: {success_count}/{total_count} 成功, {failed_count} 失败')
                except Exception as e:
                    logger.error(f'Notification failed: {e}')

            logger.info(f'Check-in done: success={success_count}, failed={failed_count}, '
                        f'deferred={len(deferred)}, total={total_count}')
            return {'success_count': success_count, 'failed_count': failed_count,
                    'total_count': total_count, 'deferred_count': len(deferred)}
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


async def run_retry_task() -> dict:
    """systemd 补跑入口：只补失败的账号（12:00 / 20:00 CST）。"""
    return await run_checkin_task(triggered_by='retry', retry_only=True)
