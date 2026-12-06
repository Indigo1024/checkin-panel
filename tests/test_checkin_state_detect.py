"""AnyRouter「今日是否已签」探测方式的回归测试。

锁住一个坑：**读签到状态必须用页面自己发出的响应，不能自己 fetch**。
新版 anyrouter 鉴权是内存 JWT，只有前端 axios 拦截器会补 Authorization 头，
`page.evaluate(fetch('/api/user/checkin'))` 必然 401 AUTH_UNAUTHORIZED，
于是脚本以为「今天还没签」→ 去点已是「已签到」的按钮 → 不发额度 →
最后被误判成「签到未发放额度」。
"""

import inspect
import re

import checkin


def _click_checkin_only_source() -> str:
    src = inspect.getsource(checkin._anyrouter_saved_session_checkin)
    start = src.index("async def _click_checkin_only")
    return src[start:]


def test_pre_state_must_listen_page_response():
    """探测今日签到状态要挂 response 监听，读页面自己的 /api/user/checkin。"""
    src = _click_checkin_only_source()
    assert "_save_checkin_state" in src, "未注册页面响应监听，今日已签状态会读不到"
    assert "/api/user/checkin" in src


def test_pre_state_must_not_self_fetch_checkin_api():
    """禁止用 page.evaluate 自己 fetch 签到状态接口（必 401）。"""
    src = _click_checkin_only_source()
    bad = re.search(r"fetch\(\s*['\"]/api/user/checkin", src)
    assert bad is None, (
        "又用裸 fetch 读签到状态了：内存 JWT 只有前端 axios 会加 Authorization，"
        "裸 fetch 必判 401，导致今日已签被当成未签"
    )


def test_checked_in_today_after_click_counts_as_evidence():
    """点击后页面再次拉到的 checked_in_today=true 也要计入已签证据。"""
    src = _click_checkin_only_source()
    assert "already_today" in src
    # 允许在被判失败前，用点击后拿到的最新状态补一次判定
    assert "checkin_states[-1]" in src
