from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

from health160 import rpa
from health160.config import Config
from health160.rpa import AppBooking, EnvBlocked
from health160.slots import Slot


def _app(tmp_path: Path) -> AppBooking:
    return AppBooking(replace(Config(), state_dir=tmp_path))


def test_lock_state_prefers_cgssession(monkeypatch) -> None:
    monkeypatch.setattr(rpa, "_ensure_helper", lambda: None)
    monkeypatch.setattr(
        rpa.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout='{"locked": false, "displayAsleep": true}'),
    )
    assert AppBooking.lock_state() == {"locked": False, "displayAsleep": True, "source": "cgssession"}


def test_lock_state_falls_back_to_ioreg(monkeypatch) -> None:
    monkeypatch.setattr(rpa, "_ensure_helper", lambda: None)

    def fake_run(cmd, *args, **kwargs):
        if str(cmd[-1]) == "lockstate":
            raise subprocess.TimeoutExpired(cmd, 15)
        return SimpleNamespace(returncode=0, stdout='"IOConsoleLocked" = Yes')

    monkeypatch.setattr(rpa.subprocess, "run", fake_run)
    assert AppBooking.lock_state() == {"locked": True, "source": "ioreg"}


def test_awake_probe_returns_without_waiting_when_unlocked(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    woken: list[int] = []
    monkeypatch.setattr(AppBooking, "lock_state", staticmethod(lambda: {"locked": False, "source": "cgssession"}))
    monkeypatch.setattr(rpa, "hold_awake", lambda seconds=900: woken.append(seconds))

    app._wait_unlocked(timeout=0)
    assert woken == []


def test_unlock_wait_times_out_as_env_blocked(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    monkeypatch.setattr(AppBooking, "lock_state", staticmethod(lambda: {"locked": True, "source": "cgssession"}))
    monkeypatch.setattr(AppBooking, "screen_locked", classmethod(lambda cls: True))
    monkeypatch.setattr(rpa, "hold_awake", lambda seconds=900: None)
    monkeypatch.setattr(rpa.notify, "notify", lambda *args, **kwargs: None)
    monkeypatch.setattr(rpa, "_LOCK_ALERT_AT", 0.0)

    with pytest.raises(EnvBlocked):
        app._wait_unlocked(timeout=0)


def test_book_in_app_maps_env_blocked_to_env_error(monkeypatch, tmp_path) -> None:
    def fake_book(self, doctor, hospital="", live=False, date=""):
        raise EnvBlocked("屏幕锁定")

    monkeypatch.setattr(AppBooking, "book", fake_book)
    slot = Slot(doctor_id="9803", doctor_name="刘媛", date="2026-12-14", sch_id="", detl_id="", state="有号", state_msg="")
    result = rpa.book_in_app(replace(Config(), state_dir=tmp_path), slot, live=True)
    assert result.status == "env_error"


def test_book_in_app_maps_nav_failed_to_nav_error(monkeypatch, tmp_path) -> None:
    """没走到确认页的导航失败不算挂号尝试，单独用 nav_error 表示"""

    def fake_book(self, doctor, hospital="", live=False, date=""):
        raise rpa.NavFailed("「我的」页找不到「我的关注」入口")

    monkeypatch.setattr(AppBooking, "book", fake_book)
    slot = Slot(doctor_id="9803", doctor_name="刘媛", date="2026-12-14", sch_id="", detl_id="", state="有号", state_msg="")
    result = rpa.book_in_app(replace(Config(), state_dir=tmp_path), slot, live=True)
    assert result.status == "nav_error"


def test_book_in_app_keeps_rpa_error_as_failed(monkeypatch, tmp_path) -> None:
    """已经点过提交/结果不确定的失败仍算一次挂号尝试"""

    def fake_book(self, doctor, hospital="", live=False, date=""):
        raise rpa.RpaError("等待「成功」超时")

    monkeypatch.setattr(AppBooking, "book", fake_book)
    slot = Slot(doctor_id="9803", doctor_name="刘媛", date="2026-12-14", sch_id="", detl_id="", state="有号", state_msg="")
    result = rpa.book_in_app(replace(Config(), state_dir=tmp_path), slot, live=True)
    assert result.status == "failed"


def _launch_app(monkeypatch, tmp_path: Path, running: bool) -> tuple[AppBooking, list[str]]:
    app = _app(tmp_path)
    opened: list[str] = []
    monkeypatch.setattr(rpa, "hold_awake", lambda seconds=900: None)
    monkeypatch.setattr(AppBooking, "_wait_unlocked", lambda self: None)
    monkeypatch.setattr(AppBooking, "_open", lambda self: opened.append("open"))
    monkeypatch.setattr(AppBooking, "_wait_window", lambda self, timeout: False)
    monkeypatch.setattr(AppBooking, "_running", staticmethod(lambda: running))
    return app, opened


def test_launch_never_restarts_a_running_app(monkeypatch, tmp_path) -> None:
    app, opened = _launch_app(monkeypatch, tmp_path, running=True)
    with pytest.raises(EnvBlocked):
        app.launch(timeout=0, extra=0)
    # 进程活着就只 open 一次：杀进程重开正是之前每轮都起不来的原因
    assert opened == ["open"]


def test_launch_reopens_when_process_is_missing(monkeypatch, tmp_path) -> None:
    app, opened = _launch_app(monkeypatch, tmp_path, running=False)
    with pytest.raises(EnvBlocked):
        app.launch(timeout=0, extra=0)
    assert opened == ["open", "open"]


def _start_app(monkeypatch, tmp_path: Path, window: dict | None, home_error: Exception | None = None) -> tuple[AppBooking, list[str]]:
    app = _app(tmp_path)
    calls: list[str] = []

    def fake_wait_home(self, timeout: float = 180.0) -> None:
        calls.append("wait_home")
        if home_error is not None and calls.count("wait_home") == 1:
            raise home_error

    monkeypatch.setattr(rpa, "hold_awake", lambda seconds=900: None)
    monkeypatch.setattr(AppBooking, "_wait_unlocked", lambda self: None)
    monkeypatch.setattr(AppBooking, "_try_info", lambda self: window)
    monkeypatch.setattr(AppBooking, "activate", lambda self: calls.append("activate"))
    monkeypatch.setattr(AppBooking, "quit", lambda self: calls.append("quit"))
    monkeypatch.setattr(AppBooking, "launch", lambda self: calls.append("launch"))
    monkeypatch.setattr(AppBooking, "wait_home", fake_wait_home)
    return app, calls


def test_start_reuses_app_when_window_is_available(monkeypatch, tmp_path) -> None:
    app, calls = _start_app(monkeypatch, tmp_path, {"id": 1, "w": 288, "h": 541, "onscreen": True})
    app.start()
    assert calls == ["activate", "wait_home"]


def test_start_restarts_only_when_window_is_missing(monkeypatch, tmp_path) -> None:
    app, calls = _start_app(monkeypatch, tmp_path, None)
    app.start()
    assert calls == ["quit", "launch", "wait_home"]


def test_start_restarts_when_reused_app_cannot_reach_home(monkeypatch, tmp_path) -> None:
    app, calls = _start_app(
        monkeypatch,
        tmp_path,
        {"id": 1, "w": 288, "h": 541, "onscreen": True},
        home_error=rpa.RpaError("回不到首页"),
    )
    app.start()
    assert calls == ["activate", "wait_home", "quit", "launch", "wait_home"]


def test_wait_home_backs_out_of_deep_page(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    pages = [
        [rpa.Text("刘媛", 100.0, 200.0, 80.0, 30.0)],  # 医生页：没有底部标签栏，只能返回
        [rpa.Text("首页", 50.0, 1000.0, 40.0, 30.0), rpa.Text("搜索", 400.0, 100.0, 60.0, 30.0)],
    ]
    monkeypatch.setattr(AppBooking, "ax_nodes", lambda self: [])
    monkeypatch.setattr(AppBooking, "ocr", lambda self, name="ocr": pages.pop(0))
    monkeypatch.setattr(AppBooking, "_tap_popup", lambda self, rows, name="popup": False)
    monkeypatch.setattr(AppBooking, "_back", lambda self: True)

    app.wait_home(timeout=10)


def test_guahao_tab_reports_logged_out_app(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    rows = [rpa.Text("登录查看号源", 100.0, 700.0, 200.0, 40.0)]
    monkeypatch.setattr(AppBooking, "ocr", lambda self, name="ocr": rows)
    with pytest.raises(EnvBlocked, match="未登录"):
        app._ensure_guahao_tab()


def test_date_tabs_and_book_buttons(tmp_path) -> None:
    app = _app(tmp_path)  # _img_h 默认 1082

    def rows(anchor: float) -> list[rpa.Text]:
        """真实排班页：所有几何都相对「所有号源」这一行，页面滚动时整体平移"""
        return [
            rpa.Text("◎所有号源", 22.0, anchor - 13.0, 80.0, 26.0),
            rpa.Text("周四", 74.0, anchor + 41.0, 32.0, 26.0),
            rpa.Text("17", 80.0, anchor + 67.0, 20.0, 30.0),
            rpa.Text("18", 183.0, anchor + 67.0, 20.0, 30.0),
            rpa.Text("19", 286.0, anchor + 67.0, 20.0, 30.0),
            rpa.Text("挂号", 62.0, anchor + 127.0, 60.0, 34.0),   # 17 号列下
            rpa.Text("挂号", 164.0, anchor + 127.0, 60.0, 34.0),  # 18 号列下
            rpa.Text("挂号", 226.0, 488.0 if anchor > 600 else 184.0, 50.0, 30.0),  # 顶部 tab，排除
            rpa.Text("约满", 62.0, anchor + 202.0, 60.0, 30.0),   # 下午行，不是按钮
        ]

    # 页面停在顶部（所有号源 cy≈507）和往下滚过（cy≈811）都必须算出同样结果
    for anchor in (507.0, 811.0):
        page = rows(anchor)
        assert [d for d, _ in app._date_tabs(page)] == [17, 18, 19]
        assert app._pick_book_button(page, "2026-12-17").cx == 92.0
        assert app._pick_book_button(page, "2026-12-18").cx == 194.0
        # 目标日期没有号（20）→ 返回 None，绝不能改点别的日期（那样就约错日子了）
        assert app._pick_book_button(page, "2026-12-20") is None
        # 没给日期 → 才退回最远（最右列 18）
        assert app._pick_book_button(page).cx == 194.0

    # 连「所有号源」都没渲染出来时找不到任何日期/按钮，交给调用方等待重试
    assert app._date_tabs([]) == []
    assert app._book_buttons([]) == []


def test_pick_time_slot_latest_available(tmp_path) -> None:
    """只从「剩余：N」的时段里挑最晚的；「已约满」的格子点了不生效"""
    app = _app(tmp_path)
    rows = [
        rpa.Text("2026-12-16 周三 上午", 166.0, 538.0, 200.0, 30.0),
        rpa.Text("09:00-09:30", 107.0, 832.0, 120.0, 30.0),
        rpa.Text("10:30-11:00", 108.0, 917.0, 120.0, 30.0),
        rpa.Text("11:00-11:30", 288.0, 917.0, 120.0, 30.0),
        rpa.Text("已约满：1", 108.0, 854.0, 60.0, 24.0),
        rpa.Text("剩余：1", 108.0, 940.0, 60.0, 24.0),
        rpa.Text("已约满：1", 288.0, 940.0, 60.0, 24.0),
        rpa.Text("确认", 289.0, 1025.0, 80.0, 34.0),
    ]
    # 11:00-11:30 已约满 → 选 10:30-11:00
    assert app._pick_time_slot(rows).text == "10:30-11:00"


def test_pick_time_slot_none_when_all_full(tmp_path) -> None:
    app = _app(tmp_path)
    rows = [
        rpa.Text("11:00-11:30", 288.0, 917.0, 120.0, 30.0),
        rpa.Text("已约满：1", 288.0, 940.0, 60.0, 24.0),
    ]
    assert app._pick_time_slot(rows) is None


def test_confirm_summary_reads_day_and_span(tmp_path) -> None:
    app = _app(tmp_path)
    rows = [
        rpa.Text("就诊日期：2026-12-16", 60.0, 352.0, 220.0, 28.0),
        rpa.Text("就诊时间：周三 上午10:30-11:00", 60.0, 390.0, 300.0, 28.0),
    ]
    assert app._confirm_summary(rows) == ("2026-12-16", "10:30-11:00")


def _follow_rows() -> list[rpa.Text]:
    return [
        rpa.Text("关注", 260.0, 110.0, 56.0, 32.0),
        rpa.Text("好友", 48.0, 184.0, 46.0, 26.0),
        rpa.Text("医生", 194.0, 186.0, 46.0, 24.0),
        rpa.Text("机构", 336.0, 184.0, 46.0, 26.0),
        rpa.Text("洪宝枝 主治医师", 130.0, 542.0, 196.0, 30.0),
        rpa.Text("已关注", 472.0, 576.0, 66.0, 26.0),
    ]


def _home_rows() -> list[rpa.Text]:
    return [rpa.Text("首页", 38.0, 1036.0, 38.0, 20.0), rpa.Text("搜索", 422.0, 116.0, 44.0, 22.0)]


def test_on_follow_list_only_matches_follow_page(tmp_path) -> None:
    app = _app(tmp_path)
    assert app._on_follow_list(_follow_rows()) is True
    assert app._on_follow_list(_home_rows()) is False


def _follow_nodes() -> list[rpa.AxNode]:
    """真机上抓到的关注列表控件树片段（屏幕坐标）"""
    return [
        rpa.AxNode("AXButton", "nav back left arrow gray", 1598.0, 216.0, 31.0, 31.0, ("AXPress",)),
        rpa.AxNode("AXHeading", "关注", 1729.0, 224.0, 27.0, 16.0, ("AXPress",)),
        rpa.AxNode("AXButton", "好友", 1598.0, 251.0, 72.0, 31.0, ("AXPress",)),
        rpa.AxNode("AXButton", "医生", 1670.0, 251.0, 72.0, 31.0, ("AXPress",)),
        rpa.AxNode("AXButton", "机构", 1742.0, 251.0, 72.0, 31.0, ("AXPress",)),
        rpa.AxNode(
            "AXStaticText", "洪宝枝, 深圳市中西医结合医院, 主治医师",
            1598.0, 428.0, 288.0, 69.0, ("AXPress",),
        ),
    ]


def _doctor_nodes() -> list[rpa.AxNode]:
    return [
        rpa.AxNode("AXHeading", "挂号", 1711.0, 257.0, 35.0, 20.0, ("AXPress",)),
        rpa.AxNode("AXButton", "去挂号", 1836.0, 456.0, 38.0, 14.0, ("AXPress",)),
    ]


def test_follow_list_visible_with_ax_nodes(tmp_path) -> None:
    app = _app(tmp_path)
    assert app._follow_list_visible(_follow_nodes()) is True
    # 医生页也有「挂号」标签，但不是关注列表
    assert app._follow_list_visible(_doctor_nodes()) is False
    assert app._follow_list_visible([]) is False


def test_ax_nodes_parses_helper_json(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    payload = (
        '[{"role":"AXHeading","text":"关注","x":10,"y":20,"w":30,"h":40,"actions":["AXPress"]},'
        '{"role":"AXButton","text":"好友","x":0,"y":0,"w":5,"h":5,"actions":[]}]'
    )
    monkeypatch.setattr(AppBooking, "_call", lambda self, *args, timeout=60: payload)
    nodes = app.ax_nodes()
    assert [n.text for n in nodes] == ["关注", "好友"]
    assert nodes[0].pressable is True
    assert nodes[1].pressable is False


def test_ax_nodes_returns_empty_when_helper_fails(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)

    def boom(self, *args, timeout=60):
        raise rpa.RpaError("no window")

    monkeypatch.setattr(AppBooking, "_call", boom)
    assert app.ax_nodes() == []


def test_ax_press_reads_pressed_flag(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    monkeypatch.setattr(AppBooking, "_call", lambda self, *args, timeout=60: '{"pressed":true,"target":"洪宝枝"}')
    assert app.ax_press("洪宝枝", "深圳市中西医结合医院") is True
    monkeypatch.setattr(AppBooking, "_call", lambda self, *args, timeout=60: '{"pressed":false}')
    assert app.ax_press("刘媛") is False


def test_ax_press_supports_exact_flag(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    seen: list[tuple[object, ...]] = []

    def fake_call(self, *args, timeout=60):
        seen.append(args)
        return '{"pressed":true,"target":"我的"}'

    monkeypatch.setattr(AppBooking, "_call", fake_call)
    assert app.ax_press("我的", exact=True) is True
    assert seen == [("axpress", "--exact", "我的")]


def test_back_to_follow_list_presses_back_until_detected(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    pressed: list[str] = []
    pages = [_follow_nodes()]
    monkeypatch.setattr(AppBooking, "ax_press", lambda self, needle, extra="": pressed.append(needle) or True)
    monkeypatch.setattr(AppBooking, "ax_nodes", lambda self: pages.pop(0) if pages else _follow_nodes())
    assert app._back_to_follow_list() is True
    assert pressed == ["nav back"]


def test_back_to_follow_list_gives_up_without_back_button(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    monkeypatch.setattr(AppBooking, "ax_press", lambda self, needle, extra="": False)
    assert app._back_to_follow_list() is False


def _ensure_app(monkeypatch, tmp_path: Path, rows: list[rpa.Text], nodes: list[rpa.AxNode]) -> tuple[AppBooking, list[str]]:
    app = _app(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(rpa, "hold_awake", lambda seconds=900: None)
    monkeypatch.setattr(AppBooking, "_wait_unlocked", lambda self: None)
    monkeypatch.setattr(AppBooking, "_try_info", lambda self: {"id": 1, "w": 288, "h": 541, "onscreen": True})
    monkeypatch.setattr(AppBooking, "activate", lambda self: calls.append("activate"))
    monkeypatch.setattr(AppBooking, "ax_nodes", lambda self: nodes)
    monkeypatch.setattr(AppBooking, "ocr", lambda self, name="ocr": rows)
    monkeypatch.setattr(AppBooking, "quit", lambda self: calls.append("quit"))
    monkeypatch.setattr(AppBooking, "launch", lambda self: calls.append("launch"))
    monkeypatch.setattr(AppBooking, "wait_home", lambda self, timeout=180.0: calls.append("wait_home"))
    return app, calls


def test_ensure_follow_list_keeps_parked_app(monkeypatch, tmp_path) -> None:
    app, calls = _ensure_app(monkeypatch, tmp_path, _follow_rows(), _follow_nodes())
    monkeypatch.setattr(AppBooking, "_enter_follow_list", lambda self: calls.append("enter"))
    app.ensure_follow_list()
    # 控件树已确认在关注列表：不做任何点击，也不把窗口抢到前台
    assert calls == []


def test_ensure_follow_list_uses_ax_back(monkeypatch, tmp_path) -> None:
    app, calls = _ensure_app(monkeypatch, tmp_path, _home_rows(), _doctor_nodes())
    monkeypatch.setattr(AppBooking, "ax_press", lambda self, needle, extra="": calls.append("back") or True)
    pages = [_doctor_nodes(), _follow_nodes()]
    monkeypatch.setattr(AppBooking, "ax_nodes", lambda self: pages.pop(0) if pages else _follow_nodes())
    monkeypatch.setattr(AppBooking, "_enter_follow_list", lambda self: calls.append("enter"))
    app.ensure_follow_list()
    # 控件树返回不需要窗口在前台，所以不激活
    assert calls == ["back"]

def test_ensure_follow_list_restarts_app_when_reentry_fails(monkeypatch, tmp_path) -> None:
    # 控件树读不到 → 退回截图流程
    app, calls = _ensure_app(monkeypatch, tmp_path, _home_rows(), [])

    def enter(self) -> None:
        calls.append("enter")
        if calls.count("enter") == 1:
            raise rpa.RpaError("进不去关注列表")

    monkeypatch.setattr(AppBooking, "_enter_follow_list", enter)
    app.ensure_follow_list()
    assert calls == ["activate", "enter", "quit", "launch", "wait_home", "enter"]


def test_enter_doctor_from_follow_prefers_ax(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    used: list[tuple[str, str]] = []
    monkeypatch.setattr(AppBooking, "ax_nodes", lambda self: _follow_nodes())
    monkeypatch.setattr(AppBooking, "ax_press", lambda self, needle, extra="": used.append((needle, extra)) or True)
    monkeypatch.setattr(AppBooking, "_doctor_page_visible", lambda self: True)
    monkeypatch.setattr(AppBooking, "ocr", lambda self, name="ocr": [])

    app._enter_doctor_from_follow("洪宝枝", "深圳市中西医结合医院")
    assert used == [("洪宝枝", "深圳市中西医结合医院")]


def _mine_rows_with_popup() -> list[rpa.Text]:
    """「我的」页被「口腔福利月」活动弹窗整屏挡住时 OCR 到的文字（真机截图）"""
    return [
        rpa.Text("口腔福利月", 96.0, 258.0, 100.0, 26.0),
        rpa.Text("超声波免费洁牙", 158.0, 552.0, 200.0, 34.0),
        rpa.Text("立即查看", 178.0, 795.0, 180.0, 38.0),
        rpa.Text("我的", 470.0, 1056.0, 38.0, 20.0),
    ]


def _mine_rows_without_popup() -> list[rpa.Text]:
    return [
        rpa.Text("我的关注", 130.0, 320.0, 100.0, 26.0),
        rpa.Text("我的", 470.0, 1056.0, 38.0, 20.0),
    ]


def test_find_after_clearing_dismisses_popup_then_finds(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    pages = [_mine_rows_with_popup(), _mine_rows_with_popup(), _mine_rows_without_popup()]
    monkeypatch.setattr(AppBooking, "ocr", lambda self, name="ocr": pages.pop(0))
    tapped: list[str] = []
    monkeypatch.setattr(AppBooking, "_tap_popup", lambda self, rows, name="popup": tapped.append(name) or True)

    row = app.find_after_clearing("我的关注", "mine_follow")
    assert row is not None and row.text == "我的关注"
    assert tapped == ["mine_follow", "mine_follow"]


def test_find_after_clearing_gives_up_when_popup_wont_close(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    monkeypatch.setattr(AppBooking, "ocr", lambda self, name="ocr": _mine_rows_with_popup())
    monkeypatch.setattr(AppBooking, "_tap_popup", lambda self, rows, name="popup": False)

    assert app.find_after_clearing("我的关注", "mine_follow") is None


def _home_nodes() -> list[rpa.AxNode]:
    return [
        rpa.AxNode("AXWindow", "Health 160", 1598.0, 169.0, 288.0, 541.0, ("AXRaise",)),
        rpa.AxNode("AXButton", "ads close suspension", 1852.0, 637.0, 18.0, 18.0, ("AXPress",)),
        rpa.AxNode("AXButton", "搜索", 1801.0, 220.0, 38.0, 23.0, ("AXPress",)),
        rpa.AxNode("AXButton", "首页", 1612.0, 676.0, 29.0, 29.0, ("AXPress",)),
        rpa.AxNode("AXRadioButton", "我的", 1830.0, 672.0, 55.0, 38.0, ("AXPress",)),
    ]


def _mine_nodes() -> list[rpa.AxNode]:
    return [
        rpa.AxNode("AXWindow", "Health 160", 1598.0, 169.0, 288.0, 541.0, ("AXRaise",)),
        rpa.AxNode("AXButton", "我的关注", 1697.0, 386.0, 90.0, 32.0, ("AXPress",)),
        rpa.AxNode("AXRadioButton", "首页", 1600.0, 672.0, 55.0, 38.0, ("AXPress",)),
        rpa.AxNode("AXRadioButton", "我的", 1830.0, 672.0, 55.0, 38.0, ("AXPress",)),
    ]


def test_wait_home_prefers_ax_for_popup_and_tab_switch(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    splash = [
        rpa.AxNode("AXWindow", "Health 160", 1598.0, 169.0, 288.0, 541.0, ("AXRaise",)),
        rpa.AxNode("AXButton", "跳过 3s", 1820.0, 200.0, 50.0, 24.0, ("AXPress",)),
    ]
    pages = [splash, _mine_nodes(), _home_nodes()]
    pressed: list[tuple[str, bool]] = []
    monkeypatch.setattr(AppBooking, "ax_nodes", lambda self: pages.pop(0))
    monkeypatch.setattr(
        AppBooking,
        "ax_press",
        lambda self, needle, extra="", exact=False: pressed.append((needle, exact)) or True,
    )
    monkeypatch.setattr(AppBooking, "ocr", lambda self, name="ocr": pytest.fail("should not use OCR when AX succeeds"))
    monkeypatch.setattr(AppBooking, "tap_px", lambda self, x, y: pytest.fail("should not grab mouse when AX succeeds"))
    monkeypatch.setattr(rpa.time, "sleep", lambda _: None)

    app.wait_home(timeout=10)
    assert pressed == [("跳过", False), ("首页", True)]


def test_wait_home_raises_on_ax_login_page(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    login_nodes = [rpa.AxNode("AXButton", "获取验证码", 1650.0, 400.0, 100.0, 36.0, ("AXPress",))]
    monkeypatch.setattr(AppBooking, "ax_nodes", lambda self: login_nodes)
    with pytest.raises(EnvBlocked, match="未登录"):
        app.wait_home(timeout=10)


def test_tap_popup_ax_ignores_home_feed_buttons(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    nodes = _home_nodes() + [
        rpa.AxNode("AXButton", "如何关闭消息推送提醒功能", 1620.0, 300.0, 200.0, 30.0, ("AXPress",)),
    ]
    monkeypatch.setattr(
        AppBooking,
        "ax_press",
        lambda self, needle, extra="", exact=False: pytest.fail(f"unexpected ax_press: {needle}"),
    )
    assert app._tap_popup_ax(nodes) is False


def test_ensure_follow_list_enters_via_ax_from_home_without_activate(monkeypatch, tmp_path) -> None:
    app, calls = _ensure_app(monkeypatch, tmp_path, _home_rows(), _home_nodes())
    pages = [_home_nodes(), _home_nodes(), _mine_nodes(), _follow_nodes()]
    pressed: list[tuple[str, bool]] = []

    def fake_press(self, needle, extra="", exact=False):
        pressed.append((needle, exact))
        return needle != "nav back"

    monkeypatch.setattr(AppBooking, "ax_nodes", lambda self: pages.pop(0) if pages else _follow_nodes())
    monkeypatch.setattr(AppBooking, "ax_press", fake_press)
    monkeypatch.setattr(AppBooking, "_enter_follow_list", lambda self: calls.append("enter"))
    monkeypatch.setattr(rpa.time, "sleep", lambda _: None)

    app.ensure_follow_list()
    assert calls == []
    assert pressed == [("nav back", False), ("我的", True), ("我的关注", True)]


def test_ensure_follow_list_falls_back_when_ax_entry_blocked(monkeypatch, tmp_path) -> None:
    app, calls = _ensure_app(monkeypatch, tmp_path, _mine_rows_with_popup(), _mine_nodes())
    monkeypatch.setattr(AppBooking, "ax_nodes", lambda self: _mine_nodes())
    monkeypatch.setattr(AppBooking, "ax_press", lambda self, needle, extra="", exact=False: needle == "我的关注")
    monkeypatch.setattr(AppBooking, "_tap_close_button", lambda self, name="close_probe": False)
    monkeypatch.setattr(AppBooking, "_enter_follow_list", lambda self: calls.append("enter"))
    monkeypatch.setattr(rpa.time, "sleep", lambda _: None)

    app.ensure_follow_list()
    assert calls == ["activate", "enter"]


def test_is_home_rejects_modal_popup_overlay(tmp_path) -> None:
    app = _app(tmp_path)
    ocr_with_modal = _home_rows() + [rpa.Text("立即查看", 178.0, 795.0, 180.0, 38.0)]
    ax_with_modal = _home_nodes() + [rpa.AxNode("AXButton", "立即查看", 1680.0, 560.0, 120.0, 30.0, ("AXPress",))]
    assert app._is_home(_home_rows()) is True
    assert app._is_home(ocr_with_modal) is False
    assert app._is_home_ax(_home_nodes()) is True
    assert app._is_home_ax(ax_with_modal) is False


def test_tap_close_button_prefers_ax_and_falls_back_when_needed(monkeypatch, tmp_path) -> None:
    app = _app(tmp_path)
    taps: list[tuple[float, float]] = []
    monkeypatch.setattr(AppBooking, "shot", lambda self, name="step": tmp_path / f"{name}.png")
    monkeypatch.setattr(AppBooking, "tap_px", lambda self, x, y: taps.append((x, y)))
    monkeypatch.setattr(rpa.time, "sleep", lambda _: None)

    # 1) AX 成功关掉（二次 findclose 不再出现）-> 不抢鼠标
    responses = ['{"found":true,"x":520.0,"y":248.0}', '{"found":false}']
    monkeypatch.setattr(AppBooking, "_call", lambda self, *args, timeout=60: responses.pop(0))
    monkeypatch.setattr(AppBooking, "ax_press_at", lambda self, x, y: True)
    assert app._tap_close_button("popup1") is True
    assert taps == []

    # 2) AX 点击后弹窗仍在 -> 退回 tap_px
    responses2 = ['{"found":true,"x":510.0,"y":240.0}', '{"found":true,"x":510.0,"y":240.0}']
    monkeypatch.setattr(AppBooking, "_call", lambda self, *args, timeout=60: responses2.pop(0))
    assert app._tap_close_button("popup2") is True
    assert taps == [(510.0, 240.0)]
