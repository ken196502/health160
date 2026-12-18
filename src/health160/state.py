from __future__ import annotations

import json
import os
import time
from pathlib import Path

class State:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {"alerted": {}, "attempts": {}, "orders": []}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as handle:
                loaded = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(loaded, dict):
            self.data.update(loaded)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self.data, handle, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, self.path)

    def alert_once(self, key: str) -> bool:
        seen = self.data.setdefault("alerted", {})
        if key in seen:
            return False
        seen[key] = int(time.time())
        return True

    def forget_missing_alerts(self, alive_keys: set[str]) -> None:
        alerted = self.data.setdefault("alerted", {})
        for key in [k for k in alerted if k not in alive_keys]:
            alerted.pop(key, None)

    def attempts(self, slot_key: str) -> int:
        record = self.data.setdefault("attempts", {}).get(slot_key) or {}
        return int(record.get("count") or 0)

    def forget_missing_attempts(self, alive_keys: set[str]) -> None:
        attempts = self.data.setdefault("attempts", {})
        for key in [k for k in attempts if k not in alive_keys]:
            attempts.pop(key, None)

    def app_full(self, slot_key: str) -> bool:
        return slot_key in (self.data.get("app_full") or {})

    def mark_app_full(self, slot_key: str) -> None:
        """接口说有号、App 里却约满：先不跑 App，继续监控接口，等这个号源从接口消失再重新尝试"""
        (self.data.setdefault("app_full", {}))[slot_key] = int(time.time())

    def forget_missing_app_full(self, alive_keys: set[str]) -> None:
        app_full = self.data.setdefault("app_full", {})
        for key in [k for k in app_full if k not in alive_keys]:
            app_full.pop(key, None)

    def has_order(self, slot_key: str) -> bool:
        return any(order.get("slot") == slot_key for order in self.data.get("orders") or [])

    def record_attempt(self, slot_key: str, status: str, message: str) -> None:
        attempts = self.data.setdefault("attempts", {})
        record = attempts.setdefault(slot_key, {"count": 0})
        record["count"] = int(record.get("count") or 0) + 1
        record["status"] = status
        record["message"] = message[:300]
        record["at"] = int(time.time())

    def reset_attempt(self, slot_key: str) -> None:
        (self.data.setdefault("attempts", {})).pop(slot_key, None)

    def clear(self) -> None:
        """清空挂号记录 / 尝试次数 / 已提醒标记 / App 内约满标记（取消预约后重新抢号用），保留运行统计"""
        self.data["orders"] = []
        self.data["attempts"] = {}
        self.data["alerted"] = {}
        self.data["app_full"] = {}

    def record_order(self, slot_key: str, order: dict) -> None:
        orders = self.data.setdefault("orders", [])
        orders.append({"slot": slot_key, "at": int(time.time()), **order})
        del orders[:-50]
