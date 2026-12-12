from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import logger
from .booker import BookResult
from .config import PROJECT_ROOT, Config
from .slots import Slot

APP_NAME = "Health 160"
APP_BUNDLE = Path("/Applications/Health 160.app")
APP_PROCESS = "SeekDoctor160"  # 包装版 App 的可执行文件名，正常退出失败时兜底强杀
HELPER = PROJECT_ROOT / ".health160" / "bin" / "h160ui"
SWIFT_SRC = PROJECT_ROOT / "tools" / "h160ui.swift"


class RpaError(RuntimeError):
    """界面操作失败（找不到元素、页面不符合预期等）"""


class NoSlot(RpaError):
    """界面里没有可预约号源"""


@dataclass
class Text:
    text: str
    x: float
    y: float
    w: float
    h: float

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2


def _ensure_helper() -> None:
    if HELPER.exists() and (not SWIFT_SRC.exists() or HELPER.stat().st_mtime >= SWIFT_SRC.stat().st_mtime):
        return
    if not SWIFT_SRC.exists():
        raise RpaError(f"缺少界面工具源码：{SWIFT_SRC}")
    HELPER.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            ["swiftc", "-O", str(SWIFT_SRC), "-o", str(HELPER)],
            check=True,
            capture_output=True,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", b"")
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "ignore")
        raise RpaError(f"编译 h160ui 失败：{exc} {detail}".strip()) from exc


class AppBooking:
    """通过截图 + OCR 定位元素，再投递鼠标事件操作健康160 App（包装版）"""

    def __init__(self, cfg: Config, app: str = APP_NAME):
        self.cfg = cfg
        self.app = app
        self.shots = cfg.state_dir / "rpa"
        self.shots.mkdir(parents=True, exist_ok=True)
        self._win: dict = {}
        self._scale = 2.0
        self._img_h = 1082.0
        self._closed_points: set[tuple[float, float]] = set()
        self._awake: subprocess.Popen | None = None

    def _call(self, *args: object, timeout: int = 60) -> str:
        _ensure_helper()
        proc = subprocess.run(
            [str(HELPER), *[str(a) for a in args]],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        out = (proc.stdout or "").strip()
        if proc.returncode != 0:
            raise RpaError(f"h160ui {args[0]} 失败：{out or (proc.stderr or '').strip()}")
        return out

    def _try_info(self) -> dict | None:
        """窗口信息；App 还没起来时返回 None（不抛异常）"""
        _ensure_helper()
        proc = subprocess.run([str(HELPER), "info"], capture_output=True, text=True, timeout=30)
        try:
            info = json.loads((proc.stdout or "").strip() or "{}")
        except json.JSONDecodeError:
            return None
        return info if info.get("w") else None

    @staticmethod
    def _running() -> bool:
        return subprocess.run(["pgrep", "-f", APP_PROCESS], capture_output=True, timeout=10).returncode == 0

    # ---------------------------------------------------------------- 屏幕状态
    def keep_awake(self, seconds: int = 900) -> None:
        """熄屏时启动的 iOS 包装 App 不会生成窗口，点击也投递不到：先唤醒显示器并保持常亮"""
        if self._awake and self._awake.poll() is None:
            return
        try:
            self._awake = subprocess.Popen(
                ["caffeinate", "-d", "-i", "-u", "-t", str(seconds)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise RpaError(f"唤醒屏幕失败：{exc}") from exc
        time.sleep(1.5)

    def release_awake(self) -> None:
        proc, self._awake = self._awake, None
        if proc and proc.poll() is None:
            proc.terminate()

    @staticmethod
    def screen_locked() -> bool:
        try:
            out = subprocess.run(["ioreg", "-n", "Root", "-d1"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return False
        return '"IOConsoleLocked" = Yes' in out

    def quit(self, timeout: float = 6.0) -> None:
        """退出 App，等进程真正结束；包装版 App 常不响应退出事件，超时用 pkill 兜底"""
        if not self._running():
            return
        logger.info(f"退出 {APP_NAME}")
        try:
            subprocess.run(
                ["osascript", "-e", f'tell application "{APP_NAME}" to quit'],
                capture_output=True,
                timeout=4,
            )
        except subprocess.TimeoutExpired:
            pass
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self._running():
                time.sleep(1.0)
                return
            time.sleep(0.5)
        logger.info("正常退出没有响应，强制结束进程")
        subprocess.run(["pkill", "-f", APP_PROCESS], capture_output=True, timeout=10)
        time.sleep(1.5)
        if self._running():
            subprocess.run(["pkill", "-9", "-f", APP_PROCESS], capture_output=True, timeout=10)
            time.sleep(1.5)
        if self._running():
            raise RpaError(f"{APP_NAME} 无法退出，请手动结束后再运行")

    def _open(self) -> None:
        subprocess.run(["open", "-a", str(APP_BUNDLE)], capture_output=True, timeout=30)

    def _wait_window(self, timeout: float) -> bool:
        """等窗口出现；窗口被隐藏或在别的桌面时先激活，长时间没有窗口就重新 open 一次"""
        deadline = time.time() + timeout
        nudge = time.time() + 8
        while time.time() < deadline:
            info = self._try_info()
            if info and info.get("w") and info.get("onscreen", True):
                self._win = info
                self.activate()
                time.sleep(1.0)
                return True
            if time.time() >= nudge:
                nudge += 8
                self.activate()
                self._open()
            time.sleep(0.8)
        return False

    def launch(self, timeout: float = 45.0) -> None:
        """从 /Applications 启动包装版 App，等窗口出现；熄屏导致的窗口缺失会先唤醒屏幕"""
        if not APP_BUNDLE.exists():
            raise RpaError(f"没有找到 App：{APP_BUNDLE}")
        self.keep_awake()
        if self.screen_locked():
            raise RpaError("屏幕已锁定，App 自动化无法运行：请解锁屏幕（或在「系统设置 → 锁定屏幕」里关闭锁屏）后重试")
        for attempt in range(2):
            if attempt:
                logger.info(f"没有等到窗口，强制重启 {APP_NAME} 后再试一次")
                subprocess.run(["pkill", "-9", "-f", APP_PROCESS], capture_output=True, timeout=10)
                time.sleep(2.0)
            logger.info(f"启动 {APP_BUNDLE}")
            self._open()
            if self._wait_window(timeout):
                return
        raise RpaError("启动 App 后没有出现窗口（已唤醒屏幕并重启 App），请检查屏幕是否已锁定、App 是否被隐藏")

    def activate(self) -> None:
        try:
            subprocess.run(
                ["osascript", "-e", f'tell application "{self.app}" to activate'],
                capture_output=True,
                timeout=5,
            )
        except subprocess.TimeoutExpired:
            pass
        time.sleep(0.6)

    def window(self) -> dict:
        info = self._try_info()
        if not info:
            raise RpaError("没有找到健康160窗口，请先打开并登录 App")
        self._win = info
        return info

    def shot(self, name: str = "step") -> Path:
        path = self.shots / f"{name}.png"
        meta = json.loads(self._call("shot", path))
        if "error" in meta:
            raise RpaError(f"窗口截图失败：{meta['error']}")
        win = self._win or self.window()
        self._scale = meta["w"] / win["w"] if win.get("w") else 2.0
        self._img_h = float(meta["h"])
        return path

    def ocr(self, name: str = "ocr") -> list[Text]:
        path = self.shot(name)
        rows = json.loads(self._call("ocr", path) or "[]")
        return [Text(r["text"], r["x"], r["y"], r["w"], r["h"]) for r in rows]

    def tap_px(self, x: float, y: float) -> None:
        win = self._win or self.window()
        self._call("tap", round(win["x"] + x / self._scale), round(win["y"] + y / self._scale))
        time.sleep(0.7)

    def scroll(self, dy: int = -700, times: int = 3) -> None:
        self._call("scroll", dy, times)
        time.sleep(0.8)

    @staticmethod
    def find(rows: list[Text], needle: str, band: tuple[float, float] | None = None) -> Text | None:
        for row in rows:
            if needle in row.text and (band is None or band[0] <= row.cy <= band[1]):
                return row
        return None

    def _band(self, lo: float, hi: float) -> tuple[float, float]:
        return (lo * self._img_h, hi * self._img_h)

    def tap_text(self, needle: str, name: str = "tap", band: tuple[float, float] | None = None) -> None:
        row = self.find(self.ocr(name), needle, band)
        if not row:
            raise RpaError(f"界面上找不到「{needle}」，已保存截图 {self.shots / (name + '.png')}")
        self.tap_px(row.cx, row.cy)

    def wait_text(self, needle: str, timeout: float = 15, name: str = "wait") -> Text:
        deadline = time.time() + timeout
        while time.time() < deadline:
            row = self.find(self.ocr(name), needle)
            if row:
                return row
            time.sleep(0.8)
        raise RpaError(f"等待「{needle}」超时，已保存截图 {self.shots / (name + '.png')}")

    def _fill(self, keyword: str, field: tuple[float, float]) -> bool:
        for _ in range(3):
            rows = self.ocr("before_type")
            clear = next(
                (r for r in rows if r.text.strip() in {"×", "x", "✕"} and r.cy < 0.16 * self._img_h),
                None,
            )
            if clear and not self.find(rows, keyword, band=self._band(0.05, 0.16)):
                self.tap_px(clear.cx, clear.cy)
            self._call("paste", keyword)
            time.sleep(0.8)
            rows = self.ocr("typed_check")
            if self.find(rows, keyword, band=self._band(0.05, 0.16)):
                return True
            self.tap_px(*field)
            time.sleep(0.4)
        return False

    def search(self, keyword: str) -> None:
        rows = self.ocr("search_entry")
        button = self.find(rows, "搜索")
        if not button:
            raise RpaError("当前页面没有搜索框，请先把 App 切到首页或挂号页")
        chip = next(
            (r for r in rows if r.text.strip() == keyword and 0.17 * self._img_h < r.cy < 0.45 * self._img_h),
            None,
        )
        if chip:
            self.tap_px(chip.cx, chip.cy)
            time.sleep(1.2)
            return
        field = (button.cx - self._scale * 131, button.cy)  # 输入框在“搜索”左侧
        for attempt in range(3):
            self.tap_px(*field)
            time.sleep(1.0)
            rows = self.ocr(f"search_page{attempt}")
            if not self.find(rows, "搜索历史"):
                self.tap_px(*field)
                time.sleep(1.0)
            if self._fill(keyword, field):
                rows = self.ocr(f"search_ready{attempt}")
                btn = self.find(rows, "搜索")
                if not btn:
                    raise RpaError("输入关键词后找不到搜索按钮")
                self.tap_px(btn.cx, btn.cy)
                return
        raise RpaError(f"搜索框没有被填入「{keyword}」")

    def _doctor_card(self, rows: list[Text], doctor: str, hospital: str) -> Text:
        band = self._band(0.24, 1.0)
        candidates = [r for r in rows if doctor in r.text and band[0] <= r.cy <= band[1]]
        for row in candidates:
            if not hospital:
                return row
            for other in rows:
                if hospital in other.text and abs(other.cy - (row.cy + 0.045 * self._img_h)) < 0.09 * self._img_h:
                    return row
        raise RpaError(f"搜索结果里没有「{doctor}」（{hospital or '任意医院'}），可能当前无号源")

    @staticmethod
    def _back_button(rows: list[Text]) -> Text | None:
        for row in rows:
            text = row.text.strip()
            if len(text) <= 3 and any(mark in text for mark in ("<", "〈", "＜", "‹", "く")):
                return row
        return None

    def _wait_doctor_card(self, doctor: str, hospital: str, timeout: float = 25.0) -> Text:
        """搜索结果列表是懒加载的，等真实内容出来再找医生卡片"""
        deadline = time.time() + timeout
        reason = f"搜索结果里没有「{doctor}」（{hospital or '任意医院'}），可能当前无号源"
        while time.time() < deadline:
            rows = self.ocr("doctor_list")
            try:
                return self._doctor_card(rows, doctor, hospital)
            except RpaError as exc:
                reason = str(exc)
            if self.find(rows, "没有找到") or self.find(rows, "暂无结果"):
                raise NoSlot(f"搜索「{doctor}」没有结果")
            time.sleep(1.5)
        raise RpaError(reason)

    def ensure_search_page(self, tries: int = 6) -> None:
        rows = self.ocr("ensure_search")
        for _ in range(tries):
            if self.find(rows, "搜索"):
                return
            if not self._back():
                raise RpaError("无法返回上一页，请手动把 App 切到首页")
            rows = self.ocr("ensure_search")
        raise RpaError("连续返回后仍未找到搜索页，请手动把 App 切到首页")

    def dismiss_popups(self, name: str = "popup") -> bool:
        rows = self.ocr(name)
        for label in ("我知道了", "知道了", "关闭", "以后再说"):
            row = self.find(rows, label)
            if row:
                self.tap_px(row.cx, row.cy)
                time.sleep(0.8)
                return True
        return False

    @staticmethod
    def _page_signature(rows: list[Text]) -> str:
        return "|".join(sorted(r.text for r in rows))[:400]

    # ---------------------------------------------------------------- 启动与开屏广告
    _SKIP_WORDS = ("跳过", "关闭", "我知道了", "知道了", "以后再说", "暂不", "稍后再说", "不再提醒")
    _CLOSE_GLYPHS = ("×", "✕", "✖", "╳", "✗", "x", "X")

    @staticmethod
    def _login_page(rows: list[Text]) -> bool:
        return any(
            needle in row.text
            for row in rows
            for needle in ("获取验证码", "密码登录", "手机号登录")
        )

    def _is_home(self, rows: list[Text]) -> bool:
        tab = next((r for r in rows if r.text.strip() == "首页" and r.cy > 0.9 * self._img_h), None)
        return bool(tab and self.find(rows, "搜索"))

    def _has_tabbar(self, rows: list[Text]) -> bool:
        return any(r.text.strip() in {"首页", "我的"} and r.cy > 0.9 * self._img_h for r in rows)

    def _tap_close_button(self, name: str = "close_probe") -> bool:
        """点广告弹窗右上角那种圆形 X（OCR 认不出来的图形按钮）"""
        if len(self._closed_points) >= 8:
            return False
        data = json.loads(self._call("findclose", self.shot(name)) or "{}")
        if not data.get("found"):
            return False
        key = (round(data["x"] / 10), round(data["y"] / 10))
        if key in self._closed_points:
            return False
        self._closed_points.add(key)
        logger.info(f"关闭弹窗：点图形关闭按钮 ({data['x']:.0f},{data['y']:.0f})")
        self.tap_px(float(data["x"]), float(data["y"]))
        time.sleep(1.0)
        return True

    def _tap_popup(self, rows: list[Text], name: str = "popup") -> bool:
        """关掉当前挡住页面的弹窗，返回是否点了东西"""
        for word in self._SKIP_WORDS:
            row = self.find(rows, word)
            if row:
                logger.info(f"关闭弹窗：点「{row.text.strip()}」")
                self.tap_px(row.cx, row.cy)
                time.sleep(1.0)
                return True
        glyph = next(
            (r for r in rows if r.text.strip() in self._CLOSE_GLYPHS and r.cy < 0.8 * self._img_h),
            None,
        )
        if glyph:
            logger.info("关闭弹窗：点 X")
            self.tap_px(glyph.cx, glyph.cy)
            time.sleep(1.0)
            return True
        return self._tap_close_button(name)

    def wait_home(self, timeout: float = 180.0) -> None:
        """等 App 加载完，并一个一个关掉开屏广告 / 弹窗，直到停在首页"""
        deadline = time.time() + timeout
        tries = 0
        while time.time() < deadline:
            tries += 1
            rows = self.ocr(f"startup{tries}")
            if self._login_page(rows):
                raise RpaError("App 当前是未登录状态，请先在 App 内登录后再运行")
            if self._is_home(rows):
                logger.info("已进入首页，开屏广告已全部关闭")
                return
            if self._tap_popup(rows, f"startup{tries}"):
                continue
            if self._has_tabbar(rows):
                self._back()
                continue
            time.sleep(1.2)
        raise RpaError(f"启动后一直没回到首页，请查看截图目录 {self.shots}")

    def start(self) -> None:
        """退出 App → 从 /Applications 启动 → 等加载 → 关广告 → 停在首页"""
        self.keep_awake()
        self.quit()
        self._closed_points.clear()
        self.launch()
        self.wait_home()

    def _img_w(self) -> float:
        win = self._win or self.window()
        return self._scale * win["w"]

    def _back(self) -> bool:
        """返回上一页：优先点识别到的返回箭头，否则点固定位置，并校验页面确实变了。"""
        rows = self.ocr("back")
        before = self._page_signature(rows)
        arrow = self._back_button(rows)
        point = (arrow.cx, arrow.cy) if arrow else (0.055 * self._img_w(), 0.113 * self._img_h)
        self.tap_px(*point)
        time.sleep(1.3)
        return self._page_signature(self.ocr("back_after")) != before

    def _open_mine(self) -> None:
        rows = self.ocr("to_mine")
        for _ in range(6):
            tab = next((r for r in rows if r.text.strip() == "我的" and r.cy > 0.90 * self._img_h), None)
            if tab:
                self.tap_px(tab.cx, tab.cy)
                time.sleep(1.5)
                return
            if not self._back():
                break
            rows = self.ocr("to_mine")
        raise RpaError("找不到底部「我的」标签")

    def goto_doctor_via_follow(self, doctor: str, hospital: str = "") -> None:
        self._open_mine()
        self.tap_text("我的关注", name="mine_follow")
        time.sleep(1.5)
        rows = self.ocr("follow_list")
        tab = next((r for r in rows if r.text.strip() == "医生" and r.cy < 0.26 * self._img_h), None)
        if tab:
            self.tap_px(tab.cx, tab.cy)
            time.sleep(1.2)
            rows = self.ocr("follow_list")
        row = self._doctor_card(rows, doctor, hospital)
        self.tap_px(row.cx, row.cy)
        time.sleep(1.5)

    def _ensure_guahao_tab(self) -> None:
        for _ in range(3):
            rows = self.ocr("guahao_tab")
            if self.find(rows, "所有号源"):
                return
            button = self.find(rows, "去挂号") or next(
                (r for r in rows if r.text.strip() == "挂号"), None
            )
            if not button:
                raise RpaError("医生页找不到挂号入口")
            self.tap_px(button.cx, button.cy)
            time.sleep(1.5)
        if not self.find(self.ocr("guahao_check"), "所有号源"):
            raise RpaError("未能进入挂号排班页")

    _ACTION_WORDS = ("立即预约", "去预约", "挂号", "预约")

    def _slot_button(self, rows: list[Text]) -> Text | None:
        """按优先级找可预约按钮：先看明确的动作文字，再看带余量的号源行；
        顶部「挂号」标签和科室旁的「有号」角标位于上方，用 0.55 高度线排除"""
        actions = [r for r in rows if r.text.strip() in self._ACTION_WORDS and r.cy > 0.55 * self._img_h]
        if actions:
            return actions[0]
        return next(
            (r for r in rows if ("有号" in r.text or "余" in r.text) and r.cy > 0.55 * self._img_h),
            None,
        )

    def book(self, doctor: str, hospital: str = "", live: bool = False) -> BookResult:
        self.start()
        try:
            self.ensure_search_page()
            self.search(doctor)
            self.wait_text("推荐", timeout=25, name="search_result")
            self.tap_text("医生", name="tab_doctor", band=self._band(0.14, 0.22))
            card = self._wait_doctor_card(doctor, hospital)
            self.tap_px(card.cx, card.cy)
            time.sleep(1.5)
        except RpaError as exc:
            logger.info(f"搜索进入医生页失败（{exc}），改用关注列表")
            self.goto_doctor_via_follow(doctor, hospital)
        self._ensure_guahao_tab()
        self.dismiss_popups("popup_doctor")
        for _ in range(4):
            self.dismiss_popups("popup_schedule")
            rows = self.ocr("schedule")
            if any("会员中心" in r.text for r in rows):
                raise RpaError("误入会员中心，请把 App 切回医生页面后重试")
            if any("无号" in r.text for r in rows):
                raise NoSlot(f"{doctor} 在 App 内显示无号")
            slot = self._slot_button(rows)
            if slot:
                self.tap_px(slot.cx, slot.cy)
                try:
                    self.wait_text("就诊人", timeout=20, name="confirm_page")
                except RpaError:
                    logger.info(f"点「{slot.text.strip()}」没有进入确认页，继续找其他号源")
                    time.sleep(0.8)
                    continue
                if not live:
                    return BookResult("dry_run", f"{doctor} 已到确认页（未提交）")
                self.tap_text("确认", name="submit")
                self.wait_text("成功", timeout=30, name="submit_result")
                return BookResult("success", f"{doctor} App 内挂号已提交，请尽快支付")
            if any("约满" in r.text for r in rows):
                raise NoSlot(f"{doctor} 在 App 内当前日期段全部约满")
            self.scroll(-600, 2)
            time.sleep(0.6)
        raise NoSlot(f"{doctor} 在 App 内未找到可点击的预约按钮")


def book_in_app(cfg: Config, slot: Slot, live: bool) -> BookResult:
    hospital = cfg.unit_name or ""
    app = AppBooking(cfg)
    try:
        return app.book(slot.doctor_name, hospital, live=live)
    except NoSlot as exc:
        return BookResult("no_slot", str(exc))
    except RpaError as exc:
        logger.info(f"App 自动化失败：{exc}")
        return BookResult("failed", f"App 自动化失败：{exc}")
    finally:
        app.release_awake()
