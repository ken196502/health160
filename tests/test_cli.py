from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from health160 import cli, rpa
from health160.booker import BookResult
from health160.config import Config
from health160.slots import Slot
from health160.state import State


class DummyClient:
    pass


def _cfg(tmp_path: Path) -> Config:
    return replace(
        Config(),
        unit_id="3",
        dep_id="455",
        auto_book=True,
        dry_run=False,
        book_mode="app",
        max_book_attempts=1,
        state_dir=tmp_path,
    )


def test_env_error_does_not_consume_attempts(tmp_path, monkeypatch) -> None:
    notices: list[str] = []
    monkeypatch.setattr(rpa, "book_in_app", lambda cfg, slot, live: BookResult("env_error", "屏幕已锁定"))
    monkeypatch.setattr(cli.notify, "notify", lambda cfg, title, body, *args, **kwargs: notices.append(title))

    cfg = _cfg(tmp_path)
    state = State(cfg.state_file)
    slot = Slot(doctor_id="9803", doctor_name="刘媛", date="2026-12-14", sch_id="", detl_id="", state="有号", state_msg="")

    assert cli._make_handler(cfg, DummyClient())([], [slot], state) is False
    assert state.attempts(slot.slot_key) == 0
    assert notices == ["自动挂号未执行：环境不可用"]


def test_nav_error_does_not_consume_attempts_and_trips_breaker(tmp_path, monkeypatch) -> None:
    calls: list[str] = []
    notices: list[str] = []

    def fake_book(cfg, slot, live):
        calls.append(slot.doctor_name)
        return BookResult("nav_error", "「我的」页找不到「我的关注」入口")

    monkeypatch.setattr(rpa, "book_in_app", fake_book)
    monkeypatch.setattr(cli.notify, "notify", lambda cfg, title, body, *args, **kwargs: notices.append(title))

    cfg = _cfg(tmp_path)
    state = State(cfg.state_file)
    slot = Slot(doctor_id="9803", doctor_name="刘媛", date="2026-12-14", sch_id="", detl_id="", state="有号", state_msg="")
    handle = cli._make_handler(cfg, DummyClient())

    monkeypatch.setattr(cli, "APP_RETRY_SECONDS", 0)  # 关掉降温，验证熔断计数
    for _ in range(cli.MAX_NAV_FAILURES + 2):
        handle([], [slot], state)

    # 没走到确认页不消耗挂号尝试次数，但连续失败会熔断，不再空转
    assert state.attempts(slot.slot_key) == 0
    assert len(calls) == cli.MAX_NAV_FAILURES
    assert "自动挂号连续失败，暂停该号源" in notices


def test_app_no_slot_skips_slot_and_keeps_monitoring(tmp_path, monkeypatch) -> None:
    """接口说有号、App 里约满：跑一次 App 就不再白跑，继续监控接口；号源消失后标记清掉"""
    calls: list[str] = []

    def fake_book(cfg, slot, live):
        calls.append(slot.doctor_name)
        return BookResult("no_slot", "洪宝枝 2026-12-17 在 App 内所有时段都已约满")

    monkeypatch.setattr(rpa, "book_in_app", fake_book)
    monkeypatch.setattr(cli.notify, "notify", lambda *args, **kwargs: None)

    cfg = _cfg(tmp_path)  # max_book_attempts=1
    state = State(cfg.state_file)
    slot = Slot(doctor_id="9803", doctor_name="刘媛", date="2026-12-17", sch_id="", detl_id="", state="有号", state_msg="")
    handle = cli._make_handler(cfg, DummyClient())

    for _ in range(3):
        handle([], [slot], state)

    # 约满不消耗挂号次数，但也不会反复把 App 拉起来
    assert state.attempts(slot.slot_key) == 0
    assert len(calls) == 1
    assert state.app_full(slot.slot_key)

    # 号源从接口消失（重新放号）后标记被清掉，下次才会再去 App 试
    state.forget_missing_app_full(set())
    assert not state.app_full(slot.slot_key)


def test_failed_attempt_is_recorded_and_limited(tmp_path, monkeypatch) -> None:
    calls: list[str] = []

    def fake_book(cfg, slot, live):
        calls.append(slot.doctor_name)
        return BookResult("failed", "界面元素缺失")

    monkeypatch.setattr(rpa, "book_in_app", fake_book)
    monkeypatch.setattr(cli.notify, "notify", lambda *args, **kwargs: None)

    cfg = _cfg(tmp_path)
    state = State(cfg.state_file)
    slot = Slot(doctor_id="9803", doctor_name="刘媛", date="2026-12-14", sch_id="", detl_id="", state="有号", state_msg="")
    handle = cli._make_handler(cfg, DummyClient())

    handle([], [slot], state)
    handle([], [slot], state)
    assert state.attempts(slot.slot_key) == 1
    assert calls == ["刘媛"]


def test_watch_clear_flag_parses() -> None:
    args = cli.build_parser().parse_args(["watch", "--live", "--clear"])
    assert args.command == "watch"
    assert args.clear is True


def test_state_clear_drops_orders_and_attempts(tmp_path) -> None:
    cfg = _cfg(tmp_path)
    state = State(cfg.state_file)
    slot = Slot(doctor_id="9803", doctor_name="刘媛", date="2026-12-14", sch_id="", detl_id="", state="有号", state_msg="")
    state.record_attempt(slot.slot_key, "success", "已提交")
    state.record_order(slot.slot_key, {"order_id": "1", "pay_url": ""})
    state.alert_once(slot.alert_key)
    state.save()

    state.clear()
    state.save()

    reloaded = State(cfg.state_file)
    assert reloaded.data["orders"] == []
    assert reloaded.data["attempts"] == {}
    assert reloaded.data["alerted"] == {}
