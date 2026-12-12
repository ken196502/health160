from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from health160.slots import (
    is_bookable,
    pick_slot,
    slots_from_date_doctors,
    slots_from_schedule,
)

SCHEDULE = {
    "list": [
        {
            "date": "2026-12-15",
            "sch_id": "9001",
            "sch_state": 2,
            "detl_list": [
                {"detl_id": "7001", "time": "09:00-09:30", "sch_state": 2, "state_msg": "约满"},
                {"detl_id": "7002", "time": "10:00-10:30", "sch_state": 1, "state_msg": "有号"},
            ],
        },
        {
            "sch_date": "2026-12-16 00:00:00",
            "sch_id": "9002",
            "detl_list": [
                {"detl_id": "7003", "time": "14:00-14:30", "sch_state": 3, "state_msg": "加号"},
            ],
        },
    ]
}

def test_is_bookable() -> None:
    assert is_bookable(1) and is_bookable("3") and is_bookable("有号")
    assert not is_bookable(0) and not is_bookable(2) and not is_bookable("约满") and not is_bookable("无号")

def test_slots_from_schedule() -> None:
    slots = slots_from_schedule(SCHEDULE, "1001", "张医生")
    assert [s.detl_id for s in slots] == ["7001", "7002", "7003"]
    assert slots[1].sch_id == "9001" and slots[1].date == "2026-12-15"
    assert slots[2].date == "2026-12-16" and slots[2].time_text == "14:00-14:30"

def test_pick_slot() -> None:
    slots = slots_from_schedule(SCHEDULE, "1001", "张医生")
    chosen = pick_slot(slots, "2026-12-15")
    assert chosen is not None and chosen.detl_id == "7002"
    assert pick_slot(slots, "2026-12-17") is None

def test_slots_from_date_doctors() -> None:
    rows = [
        {"doctor_id": 1001, "sch_state": 1, "state_msg": "有号"},
        {"doctor_id": 1001, "sch_state": 2, "state_msg": "约满"},
        {"doctor_id": 1, "sch_state": 1, "state_msg": "有号"},
    ]
    slots = slots_from_date_doctors(rows, "2026-12-15", {"1001": "张医生"})
    assert len(slots) == 1 and slots[0].doctor_id == "1001"

if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
