#!/usr/bin/env python3
"""
签到系统 CLI 工具

用法：
    python cli.py run              # 执行全部账号签到（环境变量配置模式）
    python cli.py run --account 2  # 只签到第 2 个账号
    python cli.py list             # 列出账号配置
    python cli.py test <provider>  # 测试 Provider 连通性
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from dotenv import load_dotenv

load_dotenv()


def cmd_list(_args) -> int:
    from core.config import AppConfig, load_accounts_config

    app_config = AppConfig.load_from_env()
    print('=== Providers ===')
    for name, p in sorted(app_config.providers.items()):
        print(f'  {name:15s} {p.domain:30s} proxy={p.use_proxy} waf={p.needs_waf_cookies()} '
              f'oauth={p.oauth_flow} manual_checkin={p.needs_manual_check_in()}')

    accounts = load_accounts_config()
    print('\n=== Accounts ===')
    if not accounts:
        print('  (none configured — set ANYROUTER_ACCOUNTS)')
        return 0
    for i, acc in enumerate(accounts):
        mode = 'email/password' if acc.has_login_credentials() else 'cookies'
        print(f'  [{i + 1}] {acc.get_display_name(i):20s} provider={acc.provider:12s} auth={mode}')
    return 0


async def _run(args) -> int:
    from core.config import load_accounts_config

    accounts = load_accounts_config()
    if not accounts:
        # 面板模式：账号存在 SQLite（Web 面板管理）→ 走 scheduler 的 DB 路径
        # （checkin.main() 只认 ANYROUTER_ACCOUNTS 环境变量，面板模式下永远没有）
        from web.database import get_all_accounts

        db_accounts = await get_all_accounts()
        enabled = [a for a in db_accounts if a.get('enabled')]
        if enabled:
            from web.scheduler import run_checkin_single_locked, run_checkin_task

            if args.account:
                try:
                    index = int(args.account) - 1
                except ValueError:
                    print('ERROR: --account 需要数字')
                    return 1
                if not 0 <= index < len(enabled):
                    print(f'ERROR: account index out of range (1-{len(enabled)})')
                    return 1
                row = enabled[index]
                print(f'[INFO] Running single account: {row.get("name")}')
                result = await run_checkin_single_locked(row, triggered_by='cli')
                print(json.dumps(result, ensure_ascii=False, default=str))
                return 0 if result.get('success') else 1

            if getattr(args, 'retry_only', False):
                from web.scheduler import run_retry_task
                result = await run_retry_task()
            else:
                result = await run_checkin_task(triggered_by='cli')
            print(json.dumps(result, ensure_ascii=False, default=str))
            return 0 if result.get('failed_count', 0) == 0 else 1

        print('ERROR: no accounts (env ANYROUTER_ACCOUNTS or panel DB)')
        return 1

    from checkin import main as checkin_main

    if args.account:
        index = int(args.account) - 1
        if not 0 <= index < len(accounts):
            print(f'ERROR: account index out of range (1-{len(accounts)})')
            return 1
        target = accounts[index]
        accounts = [target]
        print(f'[INFO] Running single account: {target.get_display_name(index)}')

    os.environ['ANYROUTER_ACCOUNTS'] = json.dumps(
        [{'name': a.name, 'provider': a.provider, 'cookies': a.cookies,
          'api_user': a.api_user, 'email': a.email, 'password': a.password} for a in accounts]
    )

    try:
        await checkin_main()
    except SystemExit as e:
        return int(e.code or 0)
    return 0


async def _test_provider(provider_name: str) -> int:
    """测试 Provider 连通性（含 WAF 检测与代理）。"""
    import httpx

    from core.config import AppConfig

    app_config = AppConfig.load_from_env()
    provider = app_config.get_provider(provider_name)
    if not provider:
        print(f'ERROR: provider "{provider_name}" not found')
        return 1

    print(f'=== Testing provider: {provider_name} ({provider.domain}) ===')

    # 1. 直连测试
    for label, proxy in (('direct', None), ('proxy', os.getenv('CHECKIN_PROXY_URL') if provider.use_proxy else None)):
        if label == 'proxy' and not proxy:
            continue
        try:
            kwargs = {'timeout': 15.0, 'follow_redirects': True}
            if proxy:
                kwargs['proxy'] = proxy
            with httpx.Client(**kwargs) as client:
                r = client.get(provider.domain)
                waf = 'arg1=' in r.text[:500]
                print(f'  [{label}] HTTP {r.status_code}, size={len(r.content)}, '
                      f'WAF challenge={waf}')
        except Exception as e:
            print(f'  [{label}] FAILED: {str(e)[:100]}')

    # 2. WAF cookie 获取测试
    if provider.needs_waf_cookies():
        print('  [waf-cookie] launching browser...')
        from checkin import get_waf_cookies_with_browser

        login_url = f'{provider.domain}{provider.login_path}'
        cookies = await get_waf_cookies_with_browser(
            'test', login_url, provider.waf_cookie_names, use_proxy=provider.use_proxy
        )
        print(f'  [waf-cookie] {"OK: " + str(list(cookies)) if cookies else "FAILED"}')

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description='Check-in CLI')
    sub = parser.add_subparsers(dest='command')

    p_run = sub.add_parser('run', help='run check-in')
    p_run.add_argument('--account', help='account index (1-based)')
    p_run.add_argument('--retry-only', action='store_true',
                       help='只补跑「失败且当天未成功」的账号（12:00/20:00 补跑点用）')
    sub.add_parser('list', help='list providers and accounts')
    p_test = sub.add_parser('test', help='test provider connectivity')
    p_test.add_argument('provider', help='provider name')

    args = parser.parse_args()
    if args.command == 'list' or args.command is None:
        return cmd_list(args)
    if args.command == 'run':
        return asyncio.run(_run(args))
    if args.command == 'test':
        return asyncio.run(_test_provider(args.provider))
    parser.print_help()
    return 1


if __name__ == '__main__':
    sys.exit(main())
