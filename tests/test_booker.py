from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from health160 import booker
from health160.config import Config
from health160.slots import Slot

SCHEDULE = {
    "list": [
        {
            "date": "2026-12-15",
            "sch_id": "9001",
            "detl_list": [
                {"detl_id": "7002", "time": "10:00-10:30", "sch_state": 1, "state_msg": "有号"},
            ],
        }
    ]
}

class FakeClient:
    def __init__(self) -> None:
        self.submitted: list[dict] = []

    def is_logged_in(self) -> bool:
        return True

    def default_member_id(self) -> str:
        return "123"

    def members(self) -> list[dict]:
        return [{"member_id": 123, "mobile": "13800000000", "inte_code": "A001", "is_today_guahao": 0}]

    def doctor_schedule(self, doctor_id: str) -> dict:
        return SCHEDULE

    def confirm_sch_detl(self, sch_id: str, detl_id: str, doctor_id: str, member_id: str) -> dict:
        return {
            "is_sch_detl_active": True,
            "sch_detl": {
                "sch_id": sch_id,
                "detl_id": detl_id,
                "to_date": "2026-12-15",
                "doctor_id": doctor_id,
                "dep_id": 200,
                "srcext_type": 1,
            },
        }

    def submit_order(self, payload: dict) -> dict:
        self.submitted.append(payload)
        return {"url": "https://pay.example/1", "yuyue_id": "888"}

def _slot() -> Slot:
    return Slot("1001", "张医生", "2026-12-15", "", "", "有号", "")

def test_dry_run_builds_payload() -> None:
    cfg = replace(Config(), dry_run=True, auto_book=True)
    result = booker.attempt(cfg, FakeClient(), _slot())
    assert result.status == "dry_run"
    assert result.payload["sch_id"] == "9001" and result.payload["detl_id"] == "7002"
    assert result.payload["mid"] == 123 and result.payload["mobile"] == "13800000000"

def test_live_submit() -> None:
    cfg = replace(Config(), dry_run=False, auto_book=True)
    client = FakeClient()
    result = booker.attempt(cfg, client, _slot())
    assert result.status == "success" and result.pay_url == "https://pay.example/1"
    assert client.submitted and client.submitted[0]["to_date"] == "2026-12-15"

def test_not_logged_in() -> None:
    class Anon(FakeClient):
        def is_logged_in(self) -> bool:
            return False

    result = booker.attempt(replace(Config(), dry_run=False), Anon(), _slot())
    assert result.status == "login_required"

if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
