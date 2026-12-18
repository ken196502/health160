from __future__ import annotations

import fcntl
import json
import os
import random
import subprocess
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from . import logger, rpa
from .client import ApiError, Client, LoginRequired
from .config import Config
from .slots import Slot, slots_from_date_doctors
from .state import State

@dataclass
class ScanResult:
    slots: list[Slot] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    login_required: bool = False


class AlreadyRunning(RuntimeError):
    """已有监控进程在运行"""

    def __init__(self, pid: int = 0):
        self.pid = pid
        message = f"已有监控进程在运行（PID {pid}）" if pid else "已有监控进程在运行"
        super().__init__(message + "，如需重启请先停止该进程（uv run health160 status 可查看）")


def lock_file(cfg: Config) -> Path:
    return cfg.state_dir / "watch.lock"


def acquire_lock(cfg: Config):
    """单实例锁：同一时间只允许一个 watch 进程，避免两个进程同时下单；进程退出后锁自动释放"""
    path = lock_file(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise AlreadyRunning(int(lock_status(cfg).get("pid") or 0)) from None
    handle.seek(0)
    handle.truncate()
    json.dump({"pid": os.getpid(), "started": time.time()}, handle)
    handle.flush()
    return handle


def release_lock(handle) -> None:
    path = Path(handle.name)
    try:
        handle.seek(0)
        handle.truncate()
        path.unlink(missing_ok=True)
    except OSError:
        pass
    finally:
        try:
            handle.close()
        except OSError:
            pass


def lock_status(cfg: Config) -> dict:
    """用 flock 判断锁是否被持有，不依赖 pid 是否被系统复用"""
    info: dict = {"running": False, "pid": 0, "started": 0.0, "path": lock_file(cfg)}
    try:
        handle = open(info["path"], "r+", encoding="utf-8")
    except OSError:
        return info
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            data = {}
            try:
                handle.seek(0)
                data = json.loads(handle.read() or "{}")
            except (OSError, ValueError):
                pass
            info.update(
                running=True,
                pid=int(data.get("pid") or 0),
                started=float(data.get("started") or 0),
            )
            return info
        fcntl.flock(handle, fcntl.LOCK_UN)
        return info
    finally:
        handle.close()


def watch_pids() -> list[int]:
    """兜底探测：不管是否持锁，列出机器上正在跑的 watch 进程"""
    try:
        out = subprocess.run(["pgrep", "-f", "health160 watch"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(part) for part in out.split() if part.isdigit()]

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
        except LoginRequired as exc:
            # Cookie 失效后后面几天也会失败，直接结束本轮扫描
            result.login_required = True
            result.errors.append(f"{day} 查询失败: {exc}")
            break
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

def watch(
    cfg: Config,
    client: Client,
    on_found=None,
    once: bool = False,
    on_login_required=None,
    on_summary=None,
) -> None:
    state = State(cfg.state_file)
    # 定期总结：状态写进 state.json，进程重启后计数与节奏都延续
    summary_every = max(0, cfg.summary_interval)
    summary_state = state.data.setdefault("summary", {}) if summary_every else {}
    if summary_every and not summary_state.get("at"):
        # 从未总结过：首轮就先发一条，之后按 summary_interval 的节奏推送
        summary_state["at"] = int(time.time() - summary_every)
    if summary_every:
        # 运行时长按本次进程算，重启后不再沿用上一个进程的启动时间
        summary_state["started"] = int(time.time())
        summary_state.setdefault("rounds", 0)
        summary_state.setdefault("found", 0)
        state.save()
    last_summary = float(summary_state.get("at") or 0)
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

    expired = False
    round_no = 0
    # App 通道自动挂号：让 App 一直停在「我的关注」列表，发现号源后可以直接点进去
    app_guard = cfg.auto_book and cfg.book_mode == "app"
    guard_every = 60.0
    last_guard = 0.0

    def keep_follow_list(tag: str) -> None:
        nonlocal last_guard
        last_guard = time.time()
        try:
            rpa.ensure_follow_list(cfg)
        except rpa.RpaError as exc:
            logger.info(f"{tag}：进入「我的关注」列表失败：{exc}")

    while True:
        round_no += 1
        tag = f"第 {round_no} 次监控"
        if app_guard:
            # App 自动化需要屏幕可操作，整场监控保持常亮，避免熄屏后系统自动锁屏
            try:
                rpa.hold_awake(0)
            except rpa.RpaError as exc:
                logger.info(f"{tag}：保持屏幕常亮失败：{exc}")
            if time.time() - last_guard >= guard_every:
                keep_follow_list(tag)
        result = scan(cfg, client)
        for message in result.errors:
            logger.info(f"{tag}：{message}")

        # Cookie 失效时只在状态变化时提醒一次，避免每轮重复推送
        if result.login_required != expired:
            expired = result.login_required
            if expired and on_login_required:
                on_login_required()

        fresh = [slot for slot in result.slots if state.alert_once(slot.alert_key)]
        state.forget_missing_alerts({slot.alert_key for slot in result.slots})
        state.forget_missing_attempts({slot.slot_key for slot in result.slots})
        state.forget_missing_app_full({slot.slot_key for slot in result.slots})
        if summary_state:
            summary_state["rounds"] = int(summary_state.get("rounds") or 0) + 1
            summary_state["found"] = int(summary_state.get("found") or 0) + len(fresh)
        state.save()

        for slot in fresh:
            logger.info(f"{tag}：发现号源：{slot.describe()}")
        if on_found and on_found(fresh, result.slots, state):
            logger.info(f"{tag}：挂号成功，监控结束（不再重复挂号）")
            return
        if not fresh:
            summary = " | ".join(result.lines[:12]) or "未返回排班"
            logger.info(f"{tag}：本轮无新号源。{summary}")

        if summary_every and on_summary and time.time() - last_summary >= summary_every:
            on_summary(
                {
                    "rounds": int(summary_state.get("rounds") or 0),
                    "found": int(summary_state.get("found") or 0),
                    "available": len(result.slots),
                    "lines": result.lines,
                    "orders": len(state.data.get("orders") or []),
                    "elapsed": max(0, int(time.time() - float(summary_state.get("started") or time.time()))),
                    "login_required": result.login_required,
                }
            )
            summary_state.update(at=int(time.time()), rounds=0, found=0)
            last_summary = time.time()
            state.save()

        if once:
            return
        deadline = time.time() + max(10, cfg.interval + random.randint(0, max(0, cfg.jitter)))
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            # 两轮之间的空档也要每分钟确认 App 还停在关注列表
            if app_guard and time.time() - last_guard >= guard_every:
                keep_follow_list(tag)
            time.sleep(min(5.0, remaining))
