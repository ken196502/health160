from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import logger
from .client import ApiError, Client
from .config import Config
from .slots import Slot, slots_from_date_doctors
from .state import State

@dataclass
class ScanResult:
    slots: list[Slot] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

def days_to_scan(cfg: Config, today: date | None = None) -> list[str]:
    if cfg.wanted_dates:
        return sorted(set(cfg.wanted_dates))
    base = today or date.today()
    return [(base + timedelta(days=offset)).isoformat() for offset in range(cfg.days)]

def scan(cfg: Config, client: Client) -> ScanResult:
    result = ScanResult()
    names = {doctor.doctor_id: doctor.name for doctor in cfg.doctors}
    for day in days_to_scan(cfg):
        try:
            rows = client.date_doctors(day)
        except ApiError as exc:
            result.errors.append(f"{day} 查询失败: {exc}")
            continue

        seen: set[str] = set()
        for row in rows:
            doctor_id = str(row.get("doctor_id") or "")
            if doctor_id not in names:
                continue
            seen.add(doctor_id)
            state_msg = row.get("state_msg") or row.get("sch_state")
            result.lines.append(f"{names[doctor_id]} {day} {state_msg}")
        for doctor in cfg.doctors:
            if doctor.doctor_id not in seen:
                result.lines.append(f"{doctor.name} {day} 未排班")
        result.slots.extend(slots_from_date_doctors(rows, day, names))
    return result

def watch(cfg: Config, client: Client, on_found=None, once: bool = False) -> None:
    state = State(cfg.state_file)
    logger.info(
        "监控启动：%s | 医生 %s | 每 %s 秒 | 未来 %s 天 | 自动挂号=%s%s"
        % (
            cfg.title(),
            "、".join(f"{d.name}({d.doctor_id})" for d in cfg.doctors),
            cfg.interval,
            cfg.days,
            "开启" if cfg.auto_book else "关闭",
            "（DRY_RUN）" if cfg.auto_book and cfg.dry_run else "",
        )
    )

    while True:
        result = scan(cfg, client)
        for message in result.errors:
            logger.info(message)

        fresh = [slot for slot in result.slots if state.alert_once(slot.alert_key)]
        state.forget_missing_alerts({slot.alert_key for slot in result.slots})
        state.forget_missing_attempts({slot.slot_key for slot in result.slots})
        state.save()

        for slot in fresh:
            logger.info(f"发现号源：{slot.describe()}")
        if on_found:
            on_found(fresh, result.slots, state)
        if not fresh:
            summary = " | ".join(result.lines[:12]) or "未返回排班"
            logger.info(f"本轮无新号源。{summary}")

        if once:
            return
        time.sleep(max(10, cfg.interval + random.randint(0, max(0, cfg.jitter))))
