"""配置管理模块（整合版）

扩展自 millylee/anyrouter-check-in，新增：
- oauth_flow：GitHub OAuth 强制登录流程（AgentRouter）
- checkin_path：new-api 风格签到路径
- 内置 anyrouter / agentrouter 平台，支持 PROVIDERS 环境变量覆盖
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Dict, List, Literal


@dataclass
class ProviderConfig:
    """Provider 配置"""

    name: str
    domain: str
    login_path: str = '/login'
    sign_in_path: str | None = '/api/user/sign_in'
    checkin_path: str = '/api/user/checkin'
    user_info_path: str = '/api/user/self'
    api_user_key: str = 'new-api-user'
    bypass_method: Literal['waf_cookies'] | None = None
    waf_cookie_names: List[str] | None = None
    use_proxy: bool = False
    persist_profile: bool = False
    oauth_flow: bool = False
    github_auth_path: str = '/api/oauth/github'

    def __post_init__(self):
        required_waf_cookies = set()
        if self.waf_cookie_names and isinstance(self.waf_cookie_names, list):
            for item in self.waf_cookie_names:
                name = '' if not item or not isinstance(item, str) else item.strip()
                if not name:
                    print(f'[WARNING] Invalid WAF cookie name: {item}')
                    continue
                required_waf_cookies.add(name)
        if not required_waf_cookies:
            self.bypass_method = None
        self.waf_cookie_names = list(required_waf_cookies)

    @classmethod
    def from_dict(cls, name: str, data: dict, *, defaults: 'ProviderConfig | None' = None) -> 'ProviderConfig':
        def pick(key, fallback):
            return data.get(key, getattr(defaults, key) if defaults else fallback)

        return cls(
            name=name,
            domain=data['domain'],
            login_path=pick('login_path', '/login'),
            sign_in_path=pick('sign_in_path', '/api/user/sign_in'),
            checkin_path=pick('checkin_path', '/api/user/checkin'),
            user_info_path=pick('user_info_path', '/api/user/self'),
            api_user_key=pick('api_user_key', 'new-api-user'),
            bypass_method=pick('bypass_method', None),
            waf_cookie_names=pick('waf_cookie_names', None),
            use_proxy=pick('use_proxy', False),
            persist_profile=pick('persist_profile', False),
            oauth_flow=pick('oauth_flow', False),
            github_auth_path=pick('github_auth_path', '/api/oauth/github'),
        )

    def needs_waf_cookies(self) -> bool:
        return self.bypass_method == 'waf_cookies'

    def needs_manual_check_in(self) -> bool:
        """是否需要显式调用签到接口（否则查询用户信息即自动签到）。"""
        return self.sign_in_path is not None and not self.oauth_flow


@dataclass
class AppConfig:
    """应用配置"""

    providers: Dict[str, ProviderConfig] = field(default_factory=dict)

    @classmethod
    def load_from_env(cls, extra_providers: dict | None = None) -> 'AppConfig':
        providers = {
            # AnyRouter：阿里云 ESA WAF + 站点对机房 IP 有 403 拦截 → 走住宅代理出口
            'anyrouter': ProviderConfig(
                name='anyrouter',
                domain='https://anyrouter.top',
                login_path='/login',
                sign_in_path='/api/user/sign_in',
                checkin_path='/api/user/checkin',
                user_info_path='/api/user/self',
                api_user_key='new-api-user',
                bypass_method='waf_cookies',
                waf_cookie_names=['acw_tc', 'cdn_sec_tc', 'acw_sc__v2'],
                use_proxy=True,
                persist_profile=True,
            ),
            # AgentRouter：WAF 较宽松；Cookie / 邮箱密码 / GitHub OAuth 三种模式均可用
            # （OAuth 模式需先在本机完成一次 GitHub 登录，或通过 PROVIDERS 环境变量开启）
            'agentrouter': ProviderConfig(
                name='agentrouter',
                domain='https://agentrouter.org',
                login_path='/login',
                sign_in_path=None,
                user_info_path='/api/user/self',
                api_user_key='new-api-user',
                bypass_method='waf_cookies',
                waf_cookie_names=['acw_tc'],
                use_proxy=True,
                persist_profile=True,
                oauth_flow=False,
                github_auth_path='/api/oauth/github',
            ),
        }

        # 数据库中的自定义 providers（Web 面板添加）
        if extra_providers:
            for name, data in extra_providers.items():
                try:
                    providers[name] = ProviderConfig.from_dict(name, data, defaults=providers.get(name))
                except Exception as e:
                    print(f'[WARNING] Failed to parse provider "{name}": {e}')

        # 环境变量覆盖
        providers_str = os.getenv('PROVIDERS')
        if providers_str:
            try:
                providers_data = json.loads(providers_str)
                if isinstance(providers_data, dict):
                    for name, provider_data in providers_data.items():
                        try:
                            providers[name] = ProviderConfig.from_dict(
                                name, provider_data, defaults=providers.get(name)
                            )
                        except Exception as e:
                            print(f'[WARNING] Failed to parse provider "{name}": {e}')
                    print(f'[INFO] Loaded {len(providers_data)} custom provider(s) from PROVIDERS')
            except json.JSONDecodeError as e:
                print(f'[WARNING] PROVIDERS parse failed: {e}')

        return cls(providers=providers)

    def get_provider(self, name: str) -> ProviderConfig | None:
        return self.providers.get(name)


@dataclass
class AccountConfig:
    """账号配置"""

    cookies: dict | str | None
    api_user: str | None = None
    provider: str = 'anyrouter'
    name: str | None = None
    email: str | None = None
    password: str | None = None
    # 认证方式：'cookie' | 'browser_login' | 'github'
    auth_method: str = 'cookie'

    @classmethod
    def from_dict(cls, data: dict, index: int) -> 'AccountConfig':
        provider = data.get('provider', 'anyrouter')
        name = data.get('name', f'Account {index + 1}')
        return cls(
            cookies=data.get('cookies'),
            api_user=data.get('api_user'),
            provider=provider,
            name=name if name else None,
            email=data.get('email'),
            password=data.get('password'),
            auth_method=data.get('auth_method', 'cookie'),
        )

    def has_login_credentials(self) -> bool:
        return bool(self.email and self.password)

    def is_github_login(self) -> bool:
        return self.auth_method == 'github'

    def is_oauth_login(self) -> bool:
        """GitHub / Linux.do 等 OAuth 登录（签到额度由登录事件发放）。"""
        return self.auth_method in ('github', 'linuxdo', 'oauth')

    @property
    def oauth_provider(self) -> str:
        return 'linuxdo' if self.auth_method in ('linuxdo', 'linux_do') else 'github'

    def get_display_name(self, index: int) -> str:
        return self.name if self.name else f'Account {index + 1}'


def load_accounts_config() -> list[AccountConfig] | None:
    """从环境变量加载账号配置。"""
    accounts_str = os.getenv('ANYROUTER_ACCOUNTS')
    if not accounts_str:
        print('ERROR: ANYROUTER_ACCOUNTS environment variable not found')
        return None

    try:
        accounts_data = json.loads(accounts_str)
    except json.JSONDecodeError as e:
        print(f'ERROR: ANYROUTER_ACCOUNTS JSON parse failed: {e}')
        return None

    if not isinstance(accounts_data, list):
        print('ERROR: Account configuration must be array format')
        return None

    accounts = []
    for i, account_dict in enumerate(accounts_data):
        if not isinstance(account_dict, dict):
            print(f'ERROR: Account {i + 1} format incorrect')
            return None

        has_cookies = bool(account_dict.get('cookies'))
        has_login = bool(account_dict.get('email') and account_dict.get('password'))
        provider = account_dict.get('provider', 'anyrouter')

        # OAuth 流程账号无需 cookies / 密码（浏览器 profile 保存登录态）
        if provider == 'agentrouter' and not has_cookies and not has_login:
            pass  # 允许纯 OAuth 账号
        elif not has_cookies and not has_login:
            print(f'ERROR: Account {i + 1} must have cookies or email+password')
            return None

        if 'name' in account_dict and not account_dict['name']:
            print(f'ERROR: Account {i + 1} name cannot be empty')
            return None

        accounts.append(AccountConfig.from_dict(account_dict, i))

    return accounts
