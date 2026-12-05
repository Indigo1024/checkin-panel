"""通知模块（整合 rakuyoMo/autocheck-anyrouter 的通道 + 触发器逻辑）。"""

from __future__ import annotations

import os
import smtplib
from email.mime.text import MIMEText
from typing import Any, Literal

import httpx


class NotificationKit:
    def __init__(self):
        self.email_user = os.getenv('EMAIL_USER', '')
        self.email_pass = os.getenv('EMAIL_PASS', '')
        self.email_to = os.getenv('EMAIL_TO', '')
        self.email_sender = os.getenv('EMAIL_SENDER', '')
        self.smtp_server = os.getenv('CUSTOM_SMTP_SERVER', '')
        self.pushplus_token = os.getenv('PUSHPLUS_TOKEN')
        self.server_push_key = os.getenv('SERVERPUSHKEY')
        self.dingding_webhook = os.getenv('DINGDING_WEBHOOK')
        self.feishu_webhook = os.getenv('FEISHU_WEBHOOK')
        self.weixin_webhook = os.getenv('WEIXIN_WEBHOOK')
        self.gotify_url = os.getenv('GOTIFY_URL')
        self.gotify_token = os.getenv('GOTIFY_TOKEN')
        try:
            self.gotify_priority = int(os.getenv('GOTIFY_PRIORITY', '9') or 9)
        except ValueError:
            self.gotify_priority = 9
        self.telegram_bot_token = os.getenv('TELEGRAM_BOT_TOKEN')
        self.telegram_chat_id = os.getenv('TELEGRAM_CHAT_ID')
        self.bark_key = os.getenv('BARK_KEY')
        self.bark_server = os.getenv('BARK_SERVER', 'https://api.day.app')

    def _post_json(self, service: str, url: str, data: dict[str, Any]) -> httpx.Response:
        with httpx.Client(timeout=30.0) as client:
            response = client.post(url, json=data)
        if response.status_code >= 400:
            raise RuntimeError(f'{service} request failed: HTTP {response.status_code}')
        try:
            payload = response.json()
        except ValueError:
            return response
        if not isinstance(payload, dict):
            return response
        error_msg = payload.get('errmsg') or payload.get('message') or payload.get('msg') or payload.get('error')
        if payload.get('ok') is False:
            raise RuntimeError(f'{service}: {error_msg or "ok=false"}')
        if payload.get('errcode') not in (None, 0):
            raise RuntimeError(f'{service}: {error_msg or payload.get("errcode")}')
        if payload.get('code') not in (None, 0, 200):
            raise RuntimeError(f'{service}: {error_msg or payload.get("code")}')
        return response

    def send_email(self, title: str, content: str, msg_type: Literal['text', 'html'] = 'text'):
        if not self.email_user or not self.email_pass or not self.email_to:
            raise ValueError('Email configuration not set')
        sender = self.email_sender if self.email_sender else self.email_user
        mime_subtype = 'plain' if msg_type == 'text' else 'html'
        msg = MIMEText(content, mime_subtype, 'utf-8')
        msg['From'] = f'Check-in Assistant <{sender}>'
        msg['To'] = self.email_to
        msg['Subject'] = title
        smtp_server = self.smtp_server if self.smtp_server else f'smtp.{self.email_user.split("@")[1]}'
        with smtplib.SMTP_SSL(smtp_server, 465) as server:
            server.login(self.email_user, self.email_pass)
            server.send_message(msg)

    def send_pushplus(self, title: str, content: str):
        if not self.pushplus_token:
            raise ValueError('PushPlus Token not configured')
        self._post_json('PushPlus', 'http://www.pushplus.plus/send',
                        {'token': self.pushplus_token, 'title': title, 'content': content, 'template': 'html'})

    def send_server_push(self, title: str, content: str):
        if not self.server_push_key:
            raise ValueError('Server Push key not configured')
        self._post_json('ServerPush', f'https://sctapi.ftqq.com/{self.server_push_key}.send',
                        {'title': title, 'desp': content})

    def send_dingtalk(self, title: str, content: str):
        if not self.dingding_webhook:
            raise ValueError('DingTalk Webhook not configured')
        self._post_json('DingTalk', self.dingding_webhook,
                        {'msgtype': 'text', 'text': {'content': f'{title}\n{content}'}})

    def send_feishu(self, title: str, content: str):
        if not self.feishu_webhook:
            raise ValueError('Feishu Webhook not configured')
        self._post_json('Feishu', self.feishu_webhook, {
            'msg_type': 'interactive',
            'card': {
                'elements': [{'tag': 'markdown', 'content': content, 'text_align': 'left'}],
                'header': {'template': 'blue', 'title': {'content': title, 'tag': 'plain_text'}},
            },
        })

    def send_wecom(self, title: str, content: str):
        if not self.weixin_webhook:
            raise ValueError('WeChat Work Webhook not configured')
        self._post_json('WeCom', self.weixin_webhook,
                        {'msgtype': 'text', 'text': {'content': f'{title}\n{content}'}})

    def send_gotify(self, title: str, content: str):
        if not self.gotify_url or not self.gotify_token:
            raise ValueError('Gotify URL or Token not configured')
        priority = max(1, min(10, self.gotify_priority))
        self._post_json('Gotify', f'{self.gotify_url}?token={self.gotify_token}',
                        {'title': title, 'message': content, 'priority': priority})

    def send_telegram(self, title: str, content: str):
        if not self.telegram_bot_token or not self.telegram_chat_id:
            raise ValueError('Telegram not configured')
        self._post_json('Telegram',
                        f'https://api.telegram.org/bot{self.telegram_bot_token}/sendMessage',
                        {'chat_id': self.telegram_chat_id, 'text': f'<b>{title}</b>\n\n{content}',
                         'parse_mode': 'HTML'})

    def send_bark(self, title: str, content: str):
        if not self.bark_key:
            raise ValueError('Bark Key not configured')
        self._post_json('Bark', f'{self.bark_server.rstrip("/")}/push',
                        {'device_key': self.bark_key, 'title': title, 'body': content, 'group': 'Check-in'})

    def push_message(self, title: str, content: str, msg_type: Literal['text', 'html'] = 'text'):
        channels = [
            ('Email', lambda: self.send_email(title, content, msg_type)),
            ('PushPlus', lambda: self.send_pushplus(title, content)),
            ('ServerPush', lambda: self.send_server_push(title, content)),
            ('DingTalk', lambda: self.send_dingtalk(title, content)),
            ('Feishu', lambda: self.send_feishu(title, content)),
            ('WeCom', lambda: self.send_wecom(title, content)),
            ('Gotify', lambda: self.send_gotify(title, content)),
            ('Telegram', lambda: self.send_telegram(title, content)),
            ('Bark', lambda: self.send_bark(title, content)),
        ]
        configured = 0
        for name, func in channels:
            try:
                func()
                configured += 1
                print(f'[{name}]: Message push successful!')
            except ValueError:
                pass  # 未配置的通道直接跳过
            except Exception as e:
                print(f'[{name}]: Message push failed! Reason: {str(e)[:100]}')
        if configured == 0:
            print('[NOTIFY] No notification channel configured, message not sent')


notify = NotificationKit()
