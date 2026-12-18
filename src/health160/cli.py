from __future__ import annotations

import argparse
import os
import sys
import time
import urllib.parse
from dataclasses import replace
from datetime import date

from . import booker, login, logger, monitor, notify, rpa
from .client import ApiError, Client, LoginRequired
from .config import Config, Doctor, load_env
from .session import load_session
from .slots import Slot, slots_from_schedule
from .state import State

EXIT_CONFIG = 2
EXIT_LOGIN = 3
EXIT_FAILED = 4

# 同一个号源连续多少次「没走到确认页」就熔断放弃（页面坏掉时不至于整晚空转，重启监控可重置）
MAX_NAV_FAILURES = 3

# App 通道下没走到确认页（页面坏掉/渲染失败）时，隔多久再去看一眼
APP_RETRY_SECONDS = 240

def _build_config(args: argparse.Namespace) -> Config:
    load_env(getattr(args, "env", None))
    cfg = Config()
    overrides = {}
    if getattr(args, "interval", None):
        overrides["interval"] = args.interval
    if getattr(args, "days", None):
        overrides["days"] = args.days
    if getattr(args, "live", False):
        overrides["dry_run"] = False
        overrides["auto_book"] = True
    if getattr(args, "dry_run", False):
        overrides["dry_run"] = True
    if overrides:
        cfg = replace(cfg, **overrides)
    cfg.validate()
    logger.setup(cfg.log_file)
    return cfg

def _confirm_url(payload: dict) -> str:
    if not payload:
        return ""
    query = urllib.parse.urlencode(
        {
            "unit_id": payload.get("unit_id"),
            "dep_id": payload.get("dep_id"),
            "doctor_id": payload.get("doctor_id"),
            "sch_id": payload.get("sch_id"),
            "detl_id": payload.get("detl_id"),
            "to_date": payload.get("to_date"),
        }
    )
    return "https://weixin.91160.com/h5/register/confirmOrder/index.html?" + query

def _alert_body(cfg: Config, slot: Slot, link: str) -> str:
    when = slot.date + (f" {slot.time_text}" if slot.time_text else "")
    lines = [
        cfg.title(),
        f"{slot.doctor_name} {when}（{slot.state_msg or slot.state}）",
        "立即打开 iPhone 的『健康160』App → 挂号 → 搜索该医生完成预约",
    ]
    if link:
        lines.append(link)
    return "\n".join(lines)

def _make_handler(cfg: Config, client: Client):
    # 本次运行一旦成功挂到号就停止，避免给其他医生/时段再下一单
    success = False
    history_checked = False
    env_notice_at = 0.0
    nav_notice_at = 0.0
    # 每个号源「没走到确认页」的连续失败次数：只在本进程内累计，重启监控即重置
    nav_failures: dict[str, int] = {}
    # 每个号源下次允许去 App 里看一眼的时间戳（App 内约满时降温，避免每轮都白跑）
    slot_cooldown: dict[str, float] = {}

    def handle(fresh: list[Slot], current: list[Slot], state: State) -> bool:
        nonlocal success, history_checked, env_notice_at, nav_notice_at
        for slot in fresh:
            doctor = cfg.doctor(slot.doctor_id)
            link = doctor.page_url(cfg.unit_id, cfg.dep_id) if doctor else ""
            notify.notify(
                cfg,
                f"有号：{slot.doctor_name} {slot.date}",
                _alert_body(cfg, slot, link),
                link,
                "打开医生主页",
            )

        if not cfg.auto_book:
            return False

        if not history_checked:
            history_checked = True
            if state.data.get("orders"):
                logger.info(
                    f"已存在挂号记录，本次运行不再自动挂号（如需重新挂号请加 --clear 重启监控："
                    f"uv run health160 watch --live --clear）"
                )
        if success or state.data.get("orders"):
            return success

        # 日期尽量远：先尝试最远日期的号源（越近越容易被抢掉/被退号轮转）
        for slot in sorted(current, key=lambda s: s.date, reverse=True):
            if state.has_order(slot.slot_key):
                continue
            if state.app_full(slot.slot_key):
                continue
            if time.time() < slot_cooldown.get(slot.slot_key, 0):
                continue
            if nav_failures.get(slot.slot_key, 0) >= MAX_NAV_FAILURES:
                continue
            used = state.attempts(slot.slot_key)
            if used >= cfg.max_book_attempts:
                continue

            logger.info(f"自动挂号（第 {used + 1} 次尝试）：{slot.describe()}")
            if cfg.book_mode == "app":
                result = rpa.book_in_app(cfg, slot, live=not cfg.dry_run)
            else:
                result = booker.attempt(cfg, client, slot)
            if result.status == "env_error":
                # 锁屏、窗口缺失、App 未登录等环境问题不算挂号尝试，处理后下一轮会继续抢
                state.reset_attempt(slot.slot_key)
                state.save()
                logger.info(f"自动挂号未执行（环境不可用）：{result.message}")
                if time.time() - env_notice_at > 600:
                    env_notice_at = time.time()
                    title = "自动挂号未执行：App 未登录" if "未登录" in result.message else "自动挂号未执行：环境不可用"
                    notify.notify(
                        cfg,
                        title,
                        result.message + "\n处理好后会自动继续，无需重启监控",
                    )
                continue
            if result.status == "nav_error":
                # 没走到确认页（弹窗遮挡、找不到入口等）：App 里没提交过订单，不算挂号尝试；
                # 但同一号源连续失败要有熔断，避免页面结构坏掉时每轮空转
                state.reset_attempt(slot.slot_key)
                state.save()
                fails = nav_failures[slot.slot_key] = nav_failures.get(slot.slot_key, 0) + 1
                slot_cooldown[slot.slot_key] = time.time() + APP_RETRY_SECONDS
                logger.info(f"自动挂号没走到确认页（该号源连续第 {fails} 次）：{result.message}")
                if fails >= MAX_NAV_FAILURES:
                    logger.info(f"{slot.describe()} 连续 {fails} 次没走到确认页，本次运行不再尝试该号源")
                    notify.notify(
                        cfg,
                        "自动挂号连续失败，暂停该号源",
                        f"{result.message}\n同一号源连续 {fails} 次没走到确认页，本次运行不再自动尝试；"
                        "处理后重启监控即可恢复。",
                    )
                elif time.time() - nav_notice_at > 600:
                    nav_notice_at = time.time()
                    notify.notify(cfg, "自动挂号没走到确认页", result.message + "\n先跳过，下一轮继续尝试")
                continue
            if result.status == "login_required":
                state.reset_attempt(slot.slot_key)
                state.save()
                logger.info(f"登录态失效：{result.message}")
                notify.notify(
                    cfg,
                    "自动挂号失败：登录态失效",
                    "在另一个终端运行 uv run health160 login 即可，监控无需重启\n" + result.message,
                )
                continue

            if result.status == "no_slot" and cfg.book_mode == "app":
                # 接口说有号、App 里却约满：不再跑 App，继续监控接口，
                # 等这个号源从接口消失（重新放号）时 app_full 标记会被自动清掉，才会再试
                state.mark_app_full(slot.slot_key)
                state.reset_attempt(slot.slot_key)
                state.save()
                logger.info(f"App 内该日期没号，先跳过该号源，继续监控接口：{result.message}")
                continue

            state.record_attempt(slot.slot_key, result.status, result.message)
            state.save()
            logger.info(f"自动挂号结果：{result.status} | {result.message}")

            if result.status == "success":
                state.record_order(slot.slot_key, {"order_id": result.order_id, "pay_url": result.pay_url})
                state.save()
                notify.notify(
                    cfg,
                    "挂号成功，请尽快支付",
                    f"{result.message}\n{result.pay_url or '请在健康160 App 内支付'}",
                    result.pay_url,
                    "去支付",
                )
                success = True
                break
            elif result.status == "dry_run":
                notify.notify(cfg, "DRY_RUN：可下单", result.message)
            else:
                confirm_url = _confirm_url(result.payload)
                text = result.message
                if confirm_url:
                    text += f"\n点此打开确认页手动预约（需拖动滑块）：{confirm_url}"
                notify.notify(cfg, "自动挂号失败，请手动预约", text, confirm_url, "打开确认页")

        return success

    return handle

def cmd_check(cfg: Config, _args: argparse.Namespace) -> int:
    client = Client(cfg)
    result = monitor.scan(cfg, client)
    for message in result.errors:
        logger.info(message)
    for line in result.lines:
        logger.info(line)
    if result.slots:
        for slot in result.slots:
            logger.info(f"可约：{slot.describe()}")
        return 0
    logger.info("当前没有符合条件的号源")
    return 0

def _login_expired_alert(cfg: Config) -> None:
    notify.notify(
        cfg,
        "健康160 登录态失效，监控已查不到号源",
        "Cookie 已过期。另开一个终端运行 uv run health160 login 重新登录即可，监控进程不需要重启。",
    )

def _startup_alert(cfg: Config, client: Client, app_status: str = "") -> None:
    logged_in = "正常" if client.is_logged_in() else "已失效，请运行 uv run health160 login"
    lines = [
        cfg.title(),
        "医生：" + "、".join(d.name for d in cfg.doctors),
        f"每 {cfg.interval} 秒检查一次，覆盖未来 {cfg.days} 天",
        "自动挂号：" + ("开启" if cfg.auto_book else "关闭"),
        f"登录态：{logged_in}",
    ]
    if app_status:
        lines.append(f"App 状态：{app_status}")
    lines.append(f"进程 PID {os.getpid()}，运行 uv run health160 status 可随时查看状态")
    body = "\n".join(lines)
    notify.notify(cfg, "健康160 监控已启动", body)

def _make_summary(cfg: Config, client: Client):
    """每 24 小时推送一条监控总结，让用户知道这段时间到底有没有号"""

    def send(stats: dict) -> None:
        elapsed = int(stats["elapsed"])
        if elapsed < 120:
            span, period = "刚启动", "启动后首轮"
        else:
            hours, minutes = divmod(elapsed // 60, 60)
            span = f"{hours} 小时 {minutes} 分钟" if hours else f"{minutes} 分钟"
            period = "距上次总结"
        try:
            logged_in = client.is_logged_in()
        except (ApiError, LoginRequired):
            logged_in = False
        lines = stats["lines"][:12] or ["未返回排班"]
        headline = (
            f"{period}发现 {stats['found']} 个新号源"
            if stats["found"]
            else f"{period}没有出现新号源"
        )
        body = "\n".join(
            (
                cfg.title(),
                f"监控已运行 {span}，扫描 {stats['rounds']} 轮",
                f"{headline}；当前可约 {stats['available']} 个，已下单 {stats['orders']} 单",
                "登录态：" + ("正常" if logged_in else "已失效，请运行 uv run health160 login"),
                "当前排班：",
                *lines,
            )
        )
        if stats["found"]:
            title = f"健康160 监控日报（发现号源 {stats['found']} 个）"
        elif stats["available"]:
            title = f"健康160 监控日报（有号 {stats['available']} 个）"
        else:
            title = "健康160 监控日报（暂无号源）"
        notify.notify(cfg, title, body)

    return send


def cmd_watch(cfg: Config, args: argparse.Namespace) -> int:
    try:
        lock = monitor.acquire_lock(cfg)
    except monitor.AlreadyRunning as exc:
        logger.info(str(exc))
        return EXIT_FAILED
    logger.info(f"已获取监控锁：{monitor.lock_file(cfg)}（PID {os.getpid()}）")
    if getattr(args, "clear", False):
        cleared = State(cfg.state_file)
        cleared.clear()
        cleared.save()
        logger.info(f"已清空挂号记录（{cfg.state_file}）：orders / attempts / alerted 归零，会重新自动挂号")
    try:
        client = Client(cfg)
        app_status = ""
        if cfg.auto_book and cfg.book_mode == "app":
            try:
                rpa.ensure_follow_list(cfg)
                app_status = "正常（已停在「我的关注」列表）"
            except rpa.EnvBlocked as exc:
                app_status = f"不可用：{exc}"
            except rpa.RpaError as exc:
                app_status = f"异常：{exc}"
        _startup_alert(cfg, client, app_status)
        monitor.watch(
            cfg,
            client,
            on_found=_make_handler(cfg, client),
            once=args.once,
            on_login_required=lambda: _login_expired_alert(cfg),
            on_summary=_make_summary(cfg, client),
        )
    finally:
        monitor.release_lock(lock)
        rpa.drop_awake()
    return 0

def _last_log_line(cfg: Config) -> str:
    try:
        with open(cfg.log_file, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return ""
    return lines[-1].strip() if lines else ""

def cmd_status(cfg: Config, _args: argparse.Namespace) -> int:
    last = _last_log_line(cfg)
    logger.setup(None)  # 状态查询只打印到终端，不写进监控日志
    info = monitor.lock_status(cfg)
    if info["running"]:
        uptime = int(time.time() - info["started"]) if info["started"] else 0
        if uptime >= 3600:
            span = f"{uptime // 3600} 小时 {uptime % 3600 // 60} 分钟"
        else:
            span = f"{max(uptime, 0) // 60} 分钟"
        logger.info(f"监控进程：运行中（PID {info['pid']}，已运行 {span}）")
    else:
        pids = monitor.watch_pids()
        if pids:
            logger.info(f"监控进程：运行中（PID {'、'.join(map(str, pids))}，未持单实例锁，建议重启以启用锁）")
        else:
            logger.info("监控进程：未运行")
    try:
        screen = rpa.AppBooking.lock_state()
        locked = "锁屏中" if screen.get("locked") else "已解锁"
        asleep = "，屏幕已熄" if screen.get("displayAsleep") else ""
        logger.info(f"屏幕：{locked}{asleep}（source={screen.get('source')}）")
    except rpa.RpaError as exc:
        logger.info(f"屏幕：状态未知（{exc}）")
    if last:
        logger.info(f"最近记录：{last}")
    logger.info(f"状态文件：{cfg.state_file}")
    return 0

def cmd_login(cfg: Config, args: argparse.Namespace) -> int:
    try:
        return login.run_login(cfg, timeout=args.timeout, browser=args.browser, keep_open=args.keep_open)
    except (RuntimeError, OSError) as exc:
        logger.info(f"登录未完成：{exc}")
        return EXIT_FAILED

def cmd_login_check(cfg: Config, _args: argparse.Namespace) -> int:
    session = load_session(cfg.session_file)
    if session:
        age = session.age
        when = f"{int(age // 60)} 分钟前" if age < 86400 else f"{int(age // 3600)} 小时前"
        logger.info(f"会话文件：{cfg.session_file}（{when}更新，权限 600）")
    else:
        logger.info(f"无会话文件（{cfg.session_file}），使用 .env 中的 Cookie")
    client = Client(cfg)
    status = client.login_status()
    if int(status.get("status") or 0) != 1:
        logger.info("未登录：请运行 uv run health160 login（监控中也可直接运行，无需重启）")
        return EXIT_LOGIN
    logger.info("已登录")
    try:
        for member in client.members():
            logger.info(
                "就诊人：%s member_id=%s 手机=%s"
                % (
                    member.get("true_name") or member.get("truename") or member.get("name"),
                    member.get("member_id"),
                    member.get("true_mobile") or member.get("mobile") or "-",
                )
            )
    except (ApiError, LoginRequired) as exc:
        logger.info(f"读取就诊人失败：{exc}")
    return 0

def cmd_doctors(cfg: Config, _args: argparse.Namespace) -> int:
    logger.info(cfg.title())
    for doctor in cfg.doctors:
        logger.info(f"{doctor.name} doctor_id={doctor.doctor_id} {doctor.page_url(cfg.unit_id, cfg.dep_id)}")
    return 0

def cmd_schedule(cfg: Config, args: argparse.Namespace) -> int:
    client = Client(cfg)
    doctor = cfg.doctor(args.doctor_id) or next(iter(cfg.doctors))
    try:
        slots = slots_from_schedule(client.doctor_schedule(doctor.doctor_id), doctor.doctor_id, doctor.name)
    except LoginRequired as exc:
        logger.info(f"需要登录：{exc}")
        return EXIT_LOGIN
    except ApiError as exc:
        logger.info(f"查询失败：{exc}")
        return EXIT_FAILED
    if not slots:
        logger.info("未解析到排班（可能没有号源，或登录态已失效）")
        return 0
    for slot in sorted(slots, key=lambda s: (s.date, s.time_text)):
        logger.info(f"{slot.date} {slot.time_text} {slot.state_msg or slot.state} sch_id={slot.sch_id} detl_id={slot.detl_id}")
    return 0

def cmd_book(cfg: Config, args: argparse.Namespace) -> int:
    client = Client(cfg)
    doctor = cfg.doctor(args.doctor_id) or next(iter(cfg.doctors))
    if args.doctor_id and doctor.doctor_id != str(args.doctor_id):
        doctor = Doctor(doctor_id=str(args.doctor_id), name=f"医生{args.doctor_id}")
    slot = Slot(
        doctor_id=doctor.doctor_id,
        doctor_name=doctor.name,
        date=args.date or date.today().isoformat(),
        sch_id="",
        detl_id="",
        state="有号",
        state_msg="",
    )
    logger.info(f"尝试挂号：{slot.describe()} dry_run={cfg.dry_run} mode={getattr(args, 'mode', '') or cfg.book_mode}")
    result = booker.attempt(cfg, client, slot, getattr(args, "mode", "") or cfg.book_mode)
    logger.info(f"结果：{result.status} | {result.message}")
    if result.pay_url:
        logger.info(f"支付链接：{result.pay_url}")
        notify.notify(cfg, "挂号成功，请尽快支付", result.message, result.pay_url, "去支付")
    if result.status == "login_required":
        return EXIT_LOGIN
    return 0 if result.ok else EXIT_FAILED

def cmd_book_app(cfg: Config, args: argparse.Namespace) -> int:
    doctor = args.doctor or (cfg.doctors[0].name if cfg.doctors else "")
    if not doctor:
        logger.info("请在 --doctor 指定医生姓名")
        return EXIT_CONFIG
    slot = Slot(
        doctor_id="",
        doctor_name=doctor,
        date=args.date or date.today().isoformat(),
        sch_id="",
        detl_id="",
        state="有号",
        state_msg="",
    )
    logger.info(f"App 内挂号：{doctor}（提交={'是' if not cfg.dry_run else '否，仅走到确认页'}）")
    try:
        result = rpa.book_in_app(cfg, slot, live=not cfg.dry_run)
    finally:
        rpa.drop_awake()
    logger.info(f"结果：{result.status} | {result.message}")
    if result.status == "success":
        notify.notify(cfg, "App 挂号已提交", f"{doctor}\n请尽快在 App 内支付")
    return 0 if result.ok else EXIT_FAILED

def cmd_test_notify(cfg: Config, _args: argparse.Namespace) -> int:
    notify.notify(cfg, "健康160 监控已就绪", "如果你看到这条通知，说明提醒通道正常")
    return 0

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="health160", description="健康160 号源监控与自动挂号")
    parser.add_argument("--env", help="指定 .env 文件路径")
    parser.add_argument("--interval", type=int, help="轮询间隔（秒），等价于 HEALTH160_INTERVAL")
    parser.add_argument("--days", type=int, help="监控未来几天，等价于 HEALTH160_DAYS")
    parser.add_argument("--once", action="store_true", help="只轮询一轮（默认命令为 watch 时）")
    parser.add_argument("--live", action="store_true", help="真实下单（关闭 DRY_RUN）")
    parser.add_argument("--dry-run", action="store_true", help="强制 DRY_RUN")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("check", help="单次检查号源")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("watch", help="持续监控（默认命令）")
    p.add_argument("--once", action="store_true", default=argparse.SUPPRESS, help="只轮询一轮")
    p.add_argument("--interval", type=int, default=argparse.SUPPRESS, help="轮询间隔（秒）")
    p.add_argument("--days", type=int, default=argparse.SUPPRESS, help="监控未来几天")
    p.add_argument("--live", action="store_true", default=argparse.SUPPRESS, help="发现号源后真实下单（关闭 DRY_RUN）")
    p.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS, help="强制 DRY_RUN")
    p.add_argument(
        "--clear",
        action="store_true",
        default=argparse.SUPPRESS,
        help="启动前清空挂号记录（orders/attempts/alerted），取消预约后可重新自动挂号",
    )
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("status", help="查看监控进程是否在运行、屏幕是否锁屏")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("login", help="打开本机浏览器登录，自动把 Cookie 写入 .env")
    p.add_argument("--timeout", type=int, default=300, help="等待登录的秒数，默认 300")
    p.add_argument("--browser", help="浏览器可执行文件路径，默认自动查找 Chrome/Edge/Brave")
    p.add_argument("--keep-open", action="store_true", help="完成后不关闭浏览器")
    p.set_defaults(func=cmd_login)

    p = sub.add_parser("login-check", help="检查登录态与就诊人")
    p.set_defaults(func=cmd_login_check)

    p = sub.add_parser("doctors", help="列出配置的医生与主页链接")
    p.set_defaults(func=cmd_doctors)

    p = sub.add_parser("schedule", help="查看某医生的排班（需要登录）")
    p.add_argument("--doctor-id", dest="doctor_id")
    p.set_defaults(func=cmd_schedule)

    p = sub.add_parser("book", help="立即尝试挂号")
    p.add_argument("--doctor-id", dest="doctor_id")
    p.add_argument("--date", help="就诊日期 YYYY-MM-DD，默认今天")
    p.add_argument("--live", action="store_true", help="真实提交订单")
    p.add_argument("--dry-run", action="store_true", help="只演练不提交")
    p.add_argument("--mode", choices=["api", "appapi"], help="api=H5 通道，appapi=App 通道直连")
    p.set_defaults(func=cmd_book)

    p = sub.add_parser("book-app", help="用界面自动化在健康160 App 内挂号")
    p.add_argument("--doctor", help="医生姓名，默认取配置里的第一位")
    p.add_argument("--date", help="就诊日期 YYYY-MM-DD，仅用于日志")
    p.add_argument("--live", action="store_true", default=argparse.SUPPRESS, help="真实提交订单")
    p.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS, help="只走到确认页不提交")
    p.set_defaults(func=cmd_book_app)

    p = sub.add_parser("test-notify", help="测试本机通知与飞书推送")
    p.set_defaults(func=cmd_test_notify)

    return parser

def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        args = parser.parse_args(["watch", *(argv if argv is not None else sys.argv[1:])])

    try:
        cfg = _build_config(args)
    except ValueError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return EXIT_CONFIG

    try:
        return int(args.func(cfg, args))
    except KeyboardInterrupt:
        logger.info("已停止")
        return 0

if __name__ == "__main__":
    raise SystemExit(main())
