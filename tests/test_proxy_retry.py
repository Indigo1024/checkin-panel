"""代理链路间歇性失败的重试行为测试。

不稳定代理链路常出现 `_ssl handshake timed out`。
旧实现遇到异常直接 return 失败，导致整轮签到判失败；现在必须重试并切直连。
"""

import httpx
import pytest

import checkin


class _FlakyClient:
    """前 N 次抛握手超时，之后返回正常 JSON。"""

    def __init__(self, fail_times=2, status=200, payload=None):
        self.fail_times = fail_times
        self.calls = 0
        self.status = status
        self.payload = payload or {"success": True, "data": {"quota": 50000000, "used_quota": 25000000}}
        self.cookies = {}

    def get(self, url, headers=None, timeout=None):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise httpx.ConnectTimeout("_ssl.c:1001: The handshake operation timed out")
        return httpx.Response(
            self.status,
            json=self.payload,
            text='{"success":true,"data":{}}',
            request=httpx.Request("GET", url),
        )


def test_handshake_timeout_is_retried_not_fatal(monkeypatch):
    """一次握手超时不能直接判失败（旧实现的致命点）。"""
    monkeypatch.setattr(checkin.time, "sleep", lambda s: None)
    monkeypatch.setattr(checkin, "_direct_user_info", lambda url, headers, cookies, attempts=1: None)
    client = _FlakyClient(fail_times=2)
    info = checkin.get_user_info(client, {}, "https://agentrouter.org/api/user/self")
    assert info.get("success") is True
    assert client.calls >= 3


def test_single_timeout_eventually_succeeds(monkeypatch):
    monkeypatch.setattr(checkin.time, "sleep", lambda s: None)
    monkeypatch.setattr(checkin, "_direct_user_info", lambda url, headers, cookies, attempts=1: None)
    client = _FlakyClient(fail_times=1)
    info = checkin.get_user_info(client, {}, "https://x/api/user/self")
    assert info.get("success") is True


def test_falls_back_to_direct_when_proxy_always_fails(monkeypatch):
    """代理一直失败时，必须尝试直连兜底。"""
    monkeypatch.setattr(checkin.time, "sleep", lambda s: None)
    monkeypatch.setattr(checkin, "_direct_user_info",
                        lambda url, headers, cookies, attempts=1: {"success": True, "quota": 1.0, "used_quota": 2.0})
    client = _FlakyClient(fail_times=99)
    info = checkin.get_user_info(client, {}, "https://x/api/user/self")
    assert info.get("success") is True


def test_all_attempts_fail_returns_error(monkeypatch):
    monkeypatch.setattr(checkin.time, "sleep", lambda s: None)
    monkeypatch.setattr(checkin, "_direct_user_info", lambda url, headers, cookies, attempts=1: None)
    client = _FlakyClient(fail_times=99)
    info = checkin.get_user_info(client, {}, "https://x/api/user/self")
    assert info.get("success") is False
    assert "Failed" in info.get("error", "")


def test_direct_is_preferred_over_proxy(monkeypatch):
    """直连可用时不应再走代理（代理对 API 域名常返回 WAF 页/超时）。"""
    monkeypatch.setattr(checkin, "_direct_user_info",
                        lambda url, headers, cookies, attempts=1: {"success": True, "quota": 10.0, "used_quota": 5.0})

    class _NeverCalled:
        cookies = {}

        def get(self, *a, **k):
            raise AssertionError("直连成功时不应调用代理")
    info = checkin.get_user_info(_NeverCalled(), {}, "https://x/api/user/self")
    assert info.get("success") is True and info.get("quota") == 10.0
