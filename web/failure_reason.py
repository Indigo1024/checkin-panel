"""单账号签到失败原因归纳（对齐 Web 面板模板字段）。"""

from __future__ import annotations

# (分类key, 标签, 提示, 关键词)
PATTERNS = (
    ('ratelimit', '出口限流', '命中站点限流，已延后至后续补跑轮次，无需手动重登。',
     ['http_ratelimit', 'ratelimit', 'rate limit', '429', '限流', 'deferred']),
    ('waf', 'WAF 拦截', '站点 WAF 挑战未通过：建议为该账号启用代理（use_proxy）或改用浏览器登录模式。',
     ['waf', 'arg1=', '请进行验证', 'access denied', 'verify you are human', 'challenge']),
    ('login', '登录失效', '登录态无效：Cookie 或第三方会话可能已过期，请重新登录或导入会话。',
     ['401', '403', 'unauthorized', '未登录', 'not logged', 'session', 'expired', '会话已失效']),
    ('network', '网络异常', '网络请求失败：检查服务器网络出口 / 代理配置（CHECKIN_PROXY_URL）。',
     ['timeout', 'timed out', 'connection', 'proxy', 'connecterror', '无域名', 'network', 'err_']),
    ('config', '配置问题', '账号或 Provider 配置不完整，请检查域名、路径与 API User。',
     ['配置', 'config', 'invalid', 'not found', '未知']),
    ('balance', '余额查询失败', '签到可能已成功，但余额接口未返回：稍后重试或查看原始信息。',
     ['user/self', 'balance', 'quota']),
)

LABELS = {
    'success': ('success', '成功', ''),
    'already_checked_in': ('already_checked_in', '今日已签到', ''),
    'deferred': ('ratelimit', '限流延后', '命中出口限流，自动留给后续补跑，不计为当天失败。'),
    'disabled': ('disabled', '已停用', '该账号已禁用，不参与自动签到。'),
}


def summarize_reason(status: str | None, message: str | None) -> dict:
    """返回 error_category / error_category_label / error_category_hint 三字段。"""
    if status in LABELS:
        key, label, hint = LABELS[status]
        return {'error_category': key, 'error_category_label': label, 'error_category_hint': hint}

    text = (message or '').lower()
    for key, label, hint, keywords in PATTERNS:
        if any(kw.lower() in text for kw in keywords):
            return {'error_category': key, 'error_category_label': label, 'error_category_hint': hint}

    return {
        'error_category': 'unknown',
        'error_category_label': '未知原因',
        'error_category_hint': '请展开原始信息排查，或手动执行一次单账号签到。',
    }
