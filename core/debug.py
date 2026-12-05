"""调试辅助。"""

from __future__ import annotations

import os


def is_debug_enabled() -> bool:
    return os.getenv('DEBUG_MODE', '').strip().lower() in {'1', 'true', 'yes', 'on'}


def debug_print(message: str) -> None:
    if is_debug_enabled():
        print(message)
