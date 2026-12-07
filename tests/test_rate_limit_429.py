"""429 限流识别的回归测试。

2026-12-07 真实事故链：
  /api/oauth/state 返回 429（站点限流，一小时内跑 27 个号把额度打满）
  → OAuth URL 构不出 → 回退登录前旧快照 → 旧快照已被站点/WAF 判失效
  → 读出 HTTP 401 → 被当成「账号掉线」，既不补跑又要开 VNC 重登。

三条规则锁死：
1) 429 必须被识别为限流（deferred 留待补跑），不能算当天真实失败；
2) 登录撞上 429 时，不许回退旧快照（那条路必然 401，只会伪装成掉线）；
3) OAuth 参数遇 429 要比空包退避更久。
"""

import inspect
from pathlib import Path

import checkin
from web import scheduler

CHECKIN_SRC = Path(checkin.__file__).read_text(encoding='utf-8')


def _login_section() -> str:
    """截取 _do_login_and_checkin 函数体（嵌套函数，用源文本定位）。"""
    start = CHECKIN_SRC.index('async def _do_login_and_checkin')
    end = CHECKIN_SRC.index('async def check_in_with_browser', start) \
        if 'async def check_in_with_browser' in CHECKIN_SRC[start:] else len(CHECKIN_SRC)
    return CHECKIN_SRC[start:end]


def test_429_counts_as_rate_limited():
    for msg in ('HTTP 429', '429 Too Many Requests', 'too many requests',
                'OAuth state 429 rate limited', '站点限流 429'):
        assert scheduler._is_rate_limited(msg), f'{msg!r} 未被识别为限流'


def test_rate_limit_bookkeeping():
    checkin._LOGIN_RATE_LIMITED_AT = 0.0
    assert not checkin._last_login_rate_limited()
    checkin.mark_login_rate_limited()
    assert checkin._last_login_rate_limited()
    # 窗口过期后不再命中，避免影响很久之后的其它账号
    assert not checkin._last_login_rate_limited(window_seconds=0)


def test_rate_limited_login_does_not_fall_back_to_snapshot():
    """撞限流时不能去用旧快照兜底——那条路必然 401，会把限流伪装成掉线。"""
    src = _login_section()
    rate_idx = src.index('_last_login_rate_limited()')
    snapshot_idx = src.index('尝试用登录前保存的站点会话兜底')
    assert rate_idx < snapshot_idx, '限流判断必须排在「回退旧快照」之前'
    between = src[rate_idx:snapshot_idx]
    assert "'deferred'" in between, '限流时应返回 deferred，交补跑处理'


def test_oauth_429_uses_longer_backoff():
    """OAuth 参数遇 429 的退避要明显长于空包的 2s×轮次。

    实测 429 窗口超过 150 秒（15+30+45+60 四轮退避后仍然 429），
    因此限流分支的总等待要更长，且与空包失败分开：空包只给 5 轮。
    """
    import core.browser as cb

    src = inspect.getsource(cb.build_linuxdo_oauth_authorize_url)
    assert '429' in src
    assert 'min(20 * attempt, 90)' in src, '429 应使用更长的退避'
    assert 'MAX_ATTEMPTS = 8' in src, '429 分支要允许比 5 轮更长的总等待'
    # 非限流的空包失败不能跟着无限拖长
    assert 'attempt > 5' in src

    gh = inspect.getsource(cb.build_github_oauth_authorize_url)
    assert 'stateStatus' in gh and '429' in gh
