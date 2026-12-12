from __future__ import annotations

from dataclasses import dataclass

BOOKABLE_STATES = {1: "有号", 3: "加号"}
DATE_KEYS = ("date", "sch_date", "to_date", "order_date", "work_date")
TIME_KEYS = ("detl_name", "time_name", "sch_time", "detl_time", "time", "start_time")
STATE_KEYS = ("sch_state", "state", "sch_status")

@dataclass(frozen=True)
class Slot:
    doctor_id: str
    doctor_name: str
    date: str
    sch_id: str
    detl_id: str
    state: str
    state_msg: str
    time_text: str = ""

    @property
    def alert_key(self) -> str:
        return f"{self.doctor_id}:{self.date}"

    @property
    def slot_key(self) -> str:
        return f"{self.alert_key}:{self.detl_id or self.sch_id}"

    def describe(self) -> str:
        when = self.date + (f" {self.time_text}" if self.time_text else "")
        label = self.state_msg if self.state_msg and self.state_msg != self.state else self.state
        return f"{self.doctor_name} {when}（{label}）"

def state_label(value: object) -> str:
    try:
        return BOOKABLE_STATES.get(int(value), "")
    except (TypeError, ValueError):
        return ""

def is_bookable(value: object) -> bool:
    if state_label(value):
        return True
    text = str(value or "")
    if "无号" in text or "约满" in text or "停诊" in text:
        return False
    return "有号" in text or "加号" in text

def _first(mapping: dict, keys: tuple[str, ...]) -> object:
    for key in keys:
        value = mapping.get(key)
        if value not in (None, ""):
            return value
    return None

def _normalize_date(value: object) -> str:
    return str(value or "")[:10]

def slots_from_date_doctors(rows: list[dict], day: str, doctor_names: dict[str, str]) -> list[Slot]:
    slots: list[Slot] = []
    for row in rows:
        doctor_id = str(row.get("doctor_id") or "")
        if doctor_id not in doctor_names:
            continue
        state = row.get("sch_state")
        if not is_bookable(state):
            continue
        slots.append(
            Slot(
                doctor_id=doctor_id,
                doctor_name=doctor_names[doctor_id],
                date=_normalize_date(day),
                sch_id="",
                detl_id="",
                state=state_label(state) or str(state or ""),
                state_msg=str(row.get("state_msg") or ""),
            )
        )
    return slots

PERIOD_LABELS = {"am": "上午", "pm": "下午", "night": "夜间"}

def _slots_from_sch_list(raw: dict, doctor_id: str, doctor_name: str) -> list[Slot]:
    found: list[Slot] = []
    for item in raw.get("sch_list") or []:
        if not isinstance(item, dict):
            continue
        sch = item.get("sch")
        if not isinstance(sch, dict):
            continue
        day = _normalize_date(item.get("day") or item.get("date"))
        for period, entries in sch.items():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                schedule_id = str(entry.get("schedule_id") or "")
                if not schedule_id:
                    continue
                state = entry.get("y_state")
                found.append(
                    Slot(
                        doctor_id=str(entry.get("doctor_id") or doctor_id),
                        doctor_name=str(entry.get("doctor_name") or doctor_name),
                        date=_normalize_date(entry.get("to_date") or day),
                        sch_id=schedule_id,
                        detl_id=schedule_id,
                        state=state_label(state) or str(entry.get("y_state_desc") or ""),
                        state_msg=str(entry.get("y_state_desc") or ""),
                        time_text=PERIOD_LABELS.get(period, str(period)),
                    )
                )
    return found

def slots_from_schedule(raw: object, doctor_id: str, doctor_name: str) -> list[Slot]:
    if isinstance(raw, dict) and isinstance(raw.get("sch_list"), list):
        return _slots_from_sch_list(raw, doctor_id, doctor_name)

    found: list[Slot] = []

    def walk(node: object, inherited: dict) -> None:
        if isinstance(node, dict):
            context = {
                "sch_id": node.get("sch_id") or inherited.get("sch_id"),
                "date": _normalize_date(_first(node, DATE_KEYS) or inherited.get("date")),
            }
            detl_id = node.get("detl_id")
            if detl_id not in (None, ""):
                state = _first(node, STATE_KEYS)
                sch_id = str(context["sch_id"] or "")
                if sch_id:
                    found.append(
                        Slot(
                            doctor_id=doctor_id,
                            doctor_name=doctor_name,
                            date=context["date"],
                            sch_id=sch_id,
                            detl_id=str(detl_id),
                            state=state_label(state) or str(state or ""),
                            state_msg=str(node.get("state_msg") or ""),
                            time_text=str(_first(node, TIME_KEYS) or ""),
                        )
                    )
            for value in node.values():
                walk(value, context)
        elif isinstance(node, list):
            for value in node:
                walk(value, inherited)

    walk(raw, {})
    return found

def pick_slot(slots: list[Slot], day: str) -> Slot | None:
    candidates = [s for s in slots if s.date == day and is_bookable(s.state)]
    if not candidates:
        return None
    return min(candidates, key=lambda s: (s.time_text or "99:99", s.detl_id))
