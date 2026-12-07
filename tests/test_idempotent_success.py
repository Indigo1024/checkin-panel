"""幂等与「失败不覆盖成功」的回归测试。

2026-12-07 真实事故：早上 08:00 已有 4 个号成功签到，之后人工排查与补跑又跑了几轮，
每次都重新走 OAuth（把 `/api/oauth/state` 打到 429），最后一次失败还把
`accounts.last_status` 覆盖成 failed —— 面板上就变成「今天没签上、要开 VNC 重登」，
而站点那边其实早就签过了。

两道保护：
1) 自动任务（schedule/retry/cron）在当天已成功时直接跳过，不再重走 OAuth；
2) 任何来源的失败都只写日志，不覆盖当天已有的成功状态。
"""

import inspect
from pathlib import Path

from web import scheduler

SRC = Path(scheduler.__file__).read_text(encoding='utf-8')


def test_auto_triggers_only_skip():
    """手动/CLI 属于人工干预，不能一并跳过。"""
    assert scheduler._AUTO_TRIGGERS == frozenset({'schedule', 'retry', 'cron'})
    assert 'manual' not in scheduler._AUTO_TRIGGERS
    assert 'cli' not in scheduler._AUTO_TRIGGERS


def test_skip_is_gated_by_trigger_source():
    """跳过必须挂在 triggered_by in _AUTO_TRIGGERS 上。"""
    src = inspect.getsource(scheduler.run_checkin_single)
    assert 'triggered_by in _AUTO_TRIGGERS' in src
    assert '_today_already_ok' in src


def test_failure_does_not_overwrite_success():
    """失败/存疑时若当天已成功，只记日志，不改 last_status。"""
    src = inspect.getsource(scheduler._log_and_update)
    assert '_today_had_success' in src
    assert 'status in' in src and 'failed' in src
    # 保护分支必须在 update_account 之前 return
    guard_idx = src.index('_today_had_success')
    update_idx = src.index("update_data = {'last_checkin'")
    assert guard_idx < update_idx, '保护判断必须排在写 last_status 之前'
    assert 'return' in src[guard_idx:update_idx]


def test_unverified_not_counted_as_success():
    """存疑状态不能被当成「今日已成功」，否则永远不会再补跑。"""
    src = inspect.getsource(scheduler._today_already_ok)
    assert "'success', 'already_checked_in'" in src
    assert 'unverified' not in src.split('status')[-1] or 'unverified' not in src


def test_rate_limited_branch_returns_two_values():
    """_do_login_and_checkin 的限流分支必须返回 (success, info) 两元组。

    2026-12-07 实测炸过：该分支多返回了一个值，调用方一律两元组解包，
    于是 agent5 报 "not enough values to unpack (expected 3, got 2)" 被判 failed。
    """
    import ast
    from pathlib import Path

    import checkin

    tree = ast.parse(Path(checkin.__file__).read_text(encoding='utf-8'))
    target = None
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == '_do_login_and_checkin':
            target = node
            break
    assert target is not None, '找不到 _do_login_and_checkin'

    returns = [n for n in ast.walk(target) if isinstance(n, ast.Return) and n.value]
    assert returns, '函数内应有 return'
    for ret in returns:
        val = ret.value
        if isinstance(val, ast.Tuple):
            assert len(val.elts) <= 2, (
                f'第 {ret.lineno} 行返回值有 {len(val.elts)} 个，'
                f'调用方按两元组解包会炸'
            )
