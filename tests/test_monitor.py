from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from health160 import monitor
from health160.client import ApiError, LoginRequired
from health160.config import Config

class DeadClient:
    def date_doctors(self, day: str) -> list[dict]:
        raise LoginRequired("10001 未登录")

class FlakyClient:
    def date_doctors(self, day: str) -> list[dict]:
        raise ApiError("请求超时")

def _cfg(**overrides) -> Config:
    base = {"days": 3, "wanted_dates": ()}
    base.update(overrides)
    return replace(Config(), **base)

def test_scan_flags_login_required_and_stops_early() -> None:
    result = monitor.scan(_cfg(), DeadClient())
    assert result.login_required is True
    assert len(result.errors) == 1  # 首个日期失败后不再继续查其余日期
    assert result.slots == []

def test_plain_api_error_does_not_mark_login_required() -> None:
    result = monitor.scan(_cfg(days=2), FlakyClient())
    assert result.login_required is False
    assert len(result.errors) == 2

def test_watch_alerts_when_cookie_expired() -> None:
    alerts: list[int] = []
    monitor.watch(_cfg(), DeadClient(), once=True, on_login_required=lambda: alerts.append(1))
    assert alerts == [1]

def test_watch_silent_on_plain_errors() -> None:
    alerts: list[int] = []
    monitor.watch(_cfg(), FlakyClient(), once=True, on_login_required=lambda: alerts.append(1))
    assert alerts == []

if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
