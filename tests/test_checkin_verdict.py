"""签到判定逻辑的回归测试。

这些用例锁住一个原则：**只有额度真的到账才算签到成功**。
此前 AnyRouter 点击按钮后不看额度、AgentRouter 把「今天登录过」当「今天签到过」，
导致 7+ 个账号漏签却被报成成功。任何人改动判定逻辑都必须让这些用例继续通过。
"""

import checkin


def _info(quota, used):
    return {"success": True, "quota": quota, "used_quota": used}


def test_anyrouter_awarded_is_success():
    """接口自报 quota_awarded → 成功（余额读不到也算，因为裸 fetch 必 401）。"""
    before = _info(1626.44, 323.56)
    after = _info(1626.44, 323.56)  # 余额没刷新出来
    after["quota_awarded"] = 25.0
    ok, info = checkin._anyrouter_settle("acc", before, after, True, "", "ui", already_today=False)
    assert ok is True
    assert info["checkin_status"] == "success"


def test_anyrouter_total_increased_is_success():
    """总额（余额+已用）增加 → 成功。"""
    ok, info = checkin._anyrouter_settle("acc", _info(100.0, 50.0), _info(100.0, 75.0), True, "", "ui")
    assert ok is True and info["checkin_status"] == "success"


def test_anyrouter_no_award_is_not_success():
    """点击了但额度没动 → 绝不能报成功（这正是漏签被误报的场景）。"""
    ok, info = checkin._anyrouter_settle("acc", _info(1627.18, 323.56), _info(1627.18, 323.56), True, "", "ui")
    assert ok is False
    assert info["checkin_status"] != "success"


def test_anyrouter_already_today_no_double_award():
    """当天已签到过，额度不再重复发 → 正常，不算失败。"""
    ok, info = checkin._anyrouter_settle("acc", _info(212.59, 2287.41), _info(212.59, 2287.41),
                                         True, "", "ui", already_today=True)
    assert ok is True and info["checkin_status"] == "already_checked_in"


def test_quota_total_ignores_consumption():
    """消费会把余额挪到已用，总额不变，不能被误判为「增加了」。"""
    before = _info(228.49, 2246.51)   # total 2475
    after = _info(212.59, 2287.41)    # total 2500，真实 +25
    assert checkin._quota_total(after) - checkin._quota_total(before) == 25.0

    same = _info(200.00, 2275.00)     # total 2475，只是消费了
    assert checkin._quota_total(same) == checkin._quota_total(before)


def test_login_event_today_is_not_checkin():
    """今天登录过 ≠ 今天签到过。"""
    import time
    now = int(time.time())
    assert checkin._login_event_is_today(now) is True
    assert checkin._login_event_is_fresh(now) is True
    # 但这两者都不构成「额度已到账」的证据
    before = _info(611.20, 163.80)
    after = _info(611.20, 163.80)
    assert checkin._balance_increased(before, after) is False
