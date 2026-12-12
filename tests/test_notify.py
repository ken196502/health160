from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from health160 import notify
from health160.config import Config

FEISHU = "https://open.feishu.cn/open-apis/bot/v2/hook/test-token"

def _cfg(**overrides) -> Config:
    base = {
        "notify_webhook": "",
        "feishu_webhook": "",
        "feishu_secret": "",
        "feishu_app_id": "",
        "feishu_app_secret": "",
        "feishu_receive_id": "",
        "feishu_receive_id_type": "chat_id",
        "open_on_alert": False,
    }
    base.update(overrides)
    return replace(Config(), **base)

def _patch(func: str, replacement) -> callable:
    original = getattr(notify, func)
    setattr(notify, func, replacement)
    return lambda: setattr(notify, func, original)

def _capture(calls: list, respond=None) -> callable:
    """拦截网络与本机通知，calls 记录 (url, payload, headers)。"""

    def fake(url: str, payload: dict, headers: dict | None = None) -> str:
        calls.append((url, payload, headers or {}))
        return respond(url) if respond else "{}"

    restores = [_patch("_mac_notify", lambda *_: None), _patch("_post", fake)]
    return lambda: [restore() for restore in reversed(restores)]

def test_alert_sends_interactive_card() -> None:
    calls: list = []
    restore = _capture(calls)
    try:
        notify.notify(
            _cfg(feishu_webhook=FEISHU),
            "有号：张医生 2026-12-15",
            "口腔科\n张医生 10:00-10:30（有号）",
            "https://weixin.91160.com/doctor",
            "打开医生主页",
        )
    finally:
        restore()

    assert len(calls) == 1
    _, payload, _ = calls[0]
    card = payload["card"]
    assert payload["msg_type"] == "interactive"
    assert card["header"]["template"] == "orange"
    assert card["header"]["title"]["content"] == "有号：张医生 2026-12-15"
    button = card["elements"][-1]["actions"][0]
    assert button["url"] == "https://weixin.91160.com/doctor"
    assert button["text"]["content"] == "打开医生主页"

def test_signature_matches_feishu_algorithm() -> None:
    original = notify.time.time
    notify.time.time = lambda: 1700000000
    try:
        signed = notify._feishu_sign("test-secret")
    finally:
        notify.time.time = original
    assert signed == {"timestamp": "1700000000", "sign": "mbm4Y4oluIPQ00qlBIhX8vAZ0EKv3nw0LuTb91jPL84="}

def test_same_url_pushed_once() -> None:
    calls: list = []
    restore = _capture(calls)
    try:
        notify.notify(
            _cfg(feishu_webhook=FEISHU, notify_webhook=FEISHU),
            "挂号成功，请尽快支付",
            "支付链接",
        )
    finally:
        restore()
    assert len(calls) == 1
    card = calls[0][1]["card"]
    assert card["header"]["template"] == "green"
    assert len(card["elements"]) == 1  # 无链接时不加按钮

def test_error_is_logged_not_raised() -> None:
    logged: list[str] = []

    def boom(url: str, payload: dict, headers: dict | None = None) -> str:
        raise OSError("code=19021 sign match fail")

    original_info = notify.logger.info
    restores = [_patch("_mac_notify", lambda *_: None), _patch("_post", boom)]
    notify.logger.info = logged.append
    try:
        notify.notify(_cfg(feishu_webhook=FEISHU), "自动挂号失败：登录态失效", "请重新登录")
    finally:
        notify.logger.info = original_info
        for restore in reversed(restores):
            restore()
    assert any("飞书推送失败" in line and "19021" in line for line in logged)

def _token_response(url: str) -> str:
    if "tenant_access_token" in url:
        return json.dumps({"code": 0, "tenant_access_token": "t-abc", "expire": 7200})
    return json.dumps({"code": 0, "data": {"message_id": "om_1"}})

def test_app_push_uses_tenant_token_and_receive_id() -> None:
    calls: list = []
    notify._token_cache.clear()
    restore = _capture(calls, _token_response)
    try:
        notify.notify(
            _cfg(
                feishu_app_id="cli_test",
                feishu_app_secret="secret",
                feishu_receive_id="ou_123",
                feishu_receive_id_type="open_id",
            ),
            "挂号成功，请尽快支付",
            "订单已提交",
            "https://pay.example/1",
            "去支付",
        )
    finally:
        restore()

    assert len(calls) == 2
    token_url, token_payload, _ = calls[0]
    assert token_url.endswith("/auth/v3/tenant_access_token/internal")
    assert token_payload == {"app_id": "cli_test", "app_secret": "secret"}

    url, payload, headers = calls[1]
    assert url.endswith("/im/v1/messages?receive_id_type=open_id")
    assert headers["Authorization"] == "Bearer t-abc"
    assert payload["receive_id"] == "ou_123"
    assert payload["msg_type"] == "interactive"
    card = json.loads(payload["content"])
    assert card["header"]["template"] == "green"
    assert card["elements"][-1]["actions"][0]["url"] == "https://pay.example/1"

def test_app_token_is_cached() -> None:
    calls: list = []
    notify._token_cache.clear()
    restore = _capture(calls, _token_response)
    try:
        cfg = _cfg(feishu_app_id="cli_test", feishu_app_secret="secret", feishu_receive_id="oc_1")
        notify.notify(cfg, "有号：张医生", "第一轮")
        notify.notify(cfg, "有号：张医生", "第二轮")
    finally:
        restore()

    token_calls = [c for c in calls if "tenant_access_token" in c[0]]
    assert len(calls) == 3 and len(token_calls) == 1
    assert all(c[0].endswith("/im/v1/messages?receive_id_type=chat_id") for c in calls[1:])

if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
