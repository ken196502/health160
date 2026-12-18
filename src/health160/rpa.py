from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import logger, notify
from .booker import BookResult
from .config import PROJECT_ROOT, Config
from .slots import Slot

APP_NAME = "Health 160"
APP_BUNDLE = Path("/Applications/Health 160.app")
APP_PROCESS = "SeekDoctor160"  # 包装版 App 的可执行文件名，正常退出失败时兜底强杀
HELPER = PROJECT_ROOT / ".health160" / "bin" / "h160ui"
SWIFT_SRC = PROJECT_ROOT / "tools" / "h160ui.swift"

_AWAKE: subprocess.Popen | None = None
_LOCK_ALERT_AT = 0.0


class RpaError(RuntimeError):
    """界面操作失败（找不到元素、页面不符合预期等）"""


class NoSlot(RpaError):
    """界面里没有可预约号源"""


class EnvBlocked(RpaError):
    """运行环境不可用（锁屏、窗口缺失等），重试后可恢复"""


class NavFailed(RpaError):
    """还没走到确认页的导航/识别失败（弹窗遮挡、找不到入口等）：
    App 里没有提交过任何订单，不算一次挂号尝试"""


def hold_awake(seconds: int = 900) -> None:
    """唤醒显示器并保持常亮，避免熄屏后系统自动锁屏；seconds<=0 表示一直保持到进程退出"""
    global _AWAKE
    if _AWAKE and _AWAKE.poll() is None:
        return
    # -w 绑定监控进程：进程被强杀时 caffeinate 也会退出，不会留下孤儿进程让屏幕整夜常亮
    args = ["caffeinate", "-d", "-i", "-u", "-w", str(os.getpid())]
    if seconds > 0:
        args += ["-t", str(seconds)]
    try:
        _AWAKE = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise RpaError(f"唤醒屏幕失败：{exc}") from exc
    time.sleep(1.5)


def drop_awake() -> None:
    global _AWAKE
    proc, _AWAKE = _AWAKE, None
    if proc and proc.poll() is None:
        proc.terminate()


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


@dataclass
class AxNode:
    """控件树节点。坐标是屏幕坐标，和截图的图像坐标不是同一套，两者不要混用"""

    role: str
    text: str
    x: float
    y: float
    w: float
    h: float
    actions: tuple[str, ...] = ()

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    @property
    def pressable(self) -> bool:
        return "AXPress" in self.actions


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
        self._activated = False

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
    @staticmethod
    def lock_state() -> dict:
        """优先用 CGSSessionScreenIsLocked（系统权威标记），失败时退回 ioreg"""
        try:
            _ensure_helper()
            proc = subprocess.run([str(HELPER), "lockstate"], capture_output=True, text=True, timeout=15)
            data = json.loads((proc.stdout or "").strip() or "{}")
            if proc.returncode == 0 and isinstance(data.get("locked"), bool):
                data["source"] = "cgssession"
                return data
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass
        try:
            out = subprocess.run(["ioreg", "-n", "Root", "-d1"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return {"locked": False, "source": "unknown"}
        return {"locked": '"IOConsoleLocked" = Yes' in out, "source": "ioreg"}

    @classmethod
    def screen_locked(cls) -> bool:
        return bool(cls.lock_state().get("locked"))

    def _wait_unlocked(self, timeout: float = 180.0) -> None:
        """锁屏后系统会拦截点击和截图，等用户解锁再继续，而不是直接放弃这一轮号源"""
        global _LOCK_ALERT_AT
        state = self.lock_state()
        if not state.get("locked"):
            return
        hold_awake()
        logger.info(
            f"检测到锁屏（source={state.get('source')} locked={state.get('locked')} "
            f"displayAsleep={state.get('displayAsleep')}），等待解锁"
        )
        if time.time() - _LOCK_ALERT_AT > 900:
            _LOCK_ALERT_AT = time.time()
            notify.notify(
                self.cfg,
                "电脑锁屏，自动挂号暂停",
                f"检测到屏幕已锁定，解锁后会自动继续（最多等 {int(timeout)} 秒）。号源仍在，请尽快解锁电脑",
            )
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.screen_locked():
                logger.info("屏幕已解锁，继续自动挂号")
                notify.notify(
                    self.cfg,
                    "屏幕已解锁，监控恢复正常",
                    "锁屏恢复后自动挂号继续运行中",
                )
                time.sleep(1.0)
                return
            hold_awake()
            time.sleep(3.0)
        raise EnvBlocked(f"屏幕一直处于锁定状态（等待 {int(timeout)} 秒），自动挂号无法进行")

    def quit(self, timeout: float = 6.0) -> None:
        """退出 App，等进程真正结束；包装版 App 常不响应退出事件，超时用 pkill 兜底"""
        if not self._running():
            self._activated = False
            return
        self._activated = False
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
            raise EnvBlocked(f"{APP_NAME} 无法退出，请手动结束后再运行")

    def _open(self) -> None:
        # -g 后台启动，避免冷启动时把窗口抢到前台
        subprocess.run(["open", "-g", "-a", str(APP_BUNDLE)], capture_output=True, timeout=30)

    def _wait_window(self, timeout: float) -> bool:
        """等窗口出现；窗口在别的桌面或被遮挡时只激活，不杀进程"""
        deadline = time.time() + timeout
        nudge = time.time() + 8
        offscreen_logged = False
        while time.time() < deadline:
            info = self._try_info()
            if info and info.get("w"):
                if info.get("onscreen", True):
                    self._win = info
                    time.sleep(1.0)
                    return True
                if not offscreen_logged:
                    offscreen_logged = True
                    logger.info(f"窗口已存在但不在当前屏幕（id={info.get('id')}），尝试激活")
                self.activate()
            if time.time() >= nudge:
                nudge += 8
                self._open()
            time.sleep(0.8)
        return False

    def launch(self, timeout: float = 60.0, extra: float = 90.0) -> None:
        """启动包装版 App 并等窗口；进程已经起来时绝不杀进程重开——
        包装版冷启动很慢，杀掉只会让加载前功尽弃，之前每轮都失败就是这个原因"""
        if not APP_BUNDLE.exists():
            raise EnvBlocked(f"没有找到 App：{APP_BUNDLE}")
        self._activated = False
        hold_awake()
        self._wait_unlocked()
        logger.info(f"启动 {APP_BUNDLE}")
        self._open()
        if self._wait_window(timeout):
            return
        if not self._running():
            logger.info("App 进程没有起来，重新启动一次")
            self._open()
            if self._wait_window(timeout):
                return
            raise EnvBlocked("启动 App 后没有出现窗口（已唤醒屏幕并重新启动 App），请检查 App 是否能正常打开")
        logger.info(f"App 进程在运行但还没有窗口，再等 {int(extra)} 秒（不重启进程）")
        if self._wait_window(extra):
            return
        raise EnvBlocked("App 进程在运行但一直没有出现可操作窗口（可能还在加载或窗口被最小化），稍后会自动重试")

    def activate(self) -> None:
        try:
            subprocess.run(
                ["osascript", "-e", f'tell application "{self.app}" to activate'],
                capture_output=True,
                timeout=5,
            )
        except subprocess.TimeoutExpired:
            pass
        self._activated = True
        time.sleep(0.6)

    def _ensure_active(self) -> None:
        if not self._activated:
            self.activate()

    def window(self) -> dict:
        info = self._try_info()
        if not info:
            raise EnvBlocked("没有找到健康160窗口，请先打开并登录 App")
        self._win = info
        return info

    def shot(self, name: str = "step") -> Path:
        path = self.shots / f"{name}.png"
        meta = json.loads(self._call("shot", path))
        if "error" in meta:
            raise EnvBlocked(f"窗口截图失败：{meta['error']}")
        win = self._win or self.window()
        self._scale = meta["w"] / win["w"] if win.get("w") else 2.0
        self._img_h = float(meta["h"])
        return path

    def ocr(self, name: str = "ocr") -> list[Text]:
        path = self.shot(name)
        rows = json.loads(self._call("ocr", path) or "[]")
        return [Text(r["text"], r["x"], r["y"], r["w"], r["h"]) for r in rows]

    # ---------------------------------------------------------------- 控件树
    def ax_nodes(self) -> list[AxNode]:
        """读窗口控件树；窗口不在或没有辅助功能权限时返回空列表（调用方据此退回截图方案）"""
        try:
            rows = json.loads(self._call("axtree", timeout=30) or "[]")
        except (RpaError, ValueError):
            return []
        if not isinstance(rows, list):
            return []
        return [
            AxNode(
                role=str(row.get("role") or ""),
                text=str(row.get("text") or ""),
                x=float(row.get("x") or 0.0),
                y=float(row.get("y") or 0.0),
                w=float(row.get("w") or 0.0),
                h=float(row.get("h") or 0.0),
                actions=tuple(row.get("actions") or ()),
            )
            for row in rows
            if isinstance(row, dict)
        ]

    def ax_press(self, needle: str, extra: str = "", exact: bool = False) -> bool:
        """按控件树文字点元素，不需要截图；exact=True 时要求去空白后精确匹配"""
        args: list[object] = ["axpress"]
        if exact:
            args.append("--exact")
        args.append(needle)
        if extra:
            args.append(extra)
        try:
            data = json.loads(self._call(*args, timeout=30) or "{}")
        except (RpaError, ValueError):
            return False
        return bool(isinstance(data, dict) and data.get("pressed"))

    def ax_press_at(self, x: float, y: float) -> bool:
        """按图像坐标对应的屏幕位置触发最近的可点击 AX 按钮（不移动鼠标）"""
        win = self._win or self.window()
        sx = round(win["x"] + x / self._scale)
        sy = round(win["y"] + y / self._scale)
        try:
            data = json.loads(self._call("axpressat", sx, sy, timeout=30) or "{}")
        except (RpaError, ValueError):
            return False
        return bool(isinstance(data, dict) and data.get("pressed"))

    def tap_px(self, x: float, y: float) -> None:
        self._ensure_active()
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

    def find_after_clearing(
        self,
        needle: str,
        name: str = "find",
        band: tuple[float, float] | None = None,
        tries: int = 3,
    ) -> Text | None:
        """找页面上的文字；找不到时先关掉挡住页面的活动弹窗（「口腔福利月」这类整屏广告）再找"""
        for _ in range(tries):
            rows = self.ocr(name)
            row = self.find(rows, needle, band)
            if row:
                return row
            if not self._tap_popup(rows, name):
                return None
        return None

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
            self.tap_px(*field)  # 先聚焦输入框，刚跳转过来的页面不点一下粘不进去
            time.sleep(0.6)
            self._call("paste", keyword)
            for _ in range(6):  # 页面渲染慢，轮询最多 ~2.4s
                time.sleep(0.4)
                rows = self.ocr("typed_check")
                if self.find(rows, keyword, band=self._band(0.05, 0.16)):
                    return True
        return False

    def search(self, keyword: str) -> None:
        rows = self.ocr("search_entry")
        button = self.find(rows, "搜索")
        if not button:
            raise NavFailed("当前页面没有搜索框，请先把 App 切到首页或挂号页")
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
            time.sleep(1.5)
            if self._fill(keyword, field):
                rows = self.ocr(f"search_ready{attempt}")
                btn = self.find(rows, "搜索")
                if not btn:
                    raise NavFailed("输入关键词后找不到搜索按钮")
                self.tap_px(btn.cx, btn.cy)
                return
        raise NavFailed(f"搜索框没有被填入「{keyword}」")

    def _doctor_card(self, rows: list[Text], doctor: str, hospital: str) -> Text:
        band = self._band(0.24, 1.0)
        candidates = [r for r in rows if doctor in r.text and band[0] <= r.cy <= band[1]]
        for row in candidates:
            if not hospital:
                return row
            for other in rows:
                if hospital in other.text and abs(other.cy - (row.cy + 0.045 * self._img_h)) < 0.09 * self._img_h:
                    return row
        raise NavFailed(f"搜索结果里没有「{doctor}」（{hospital or '任意医院'}），可能当前无号源")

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
        raise NavFailed(reason)

    def ensure_search_page(self, tries: int = 6) -> None:
        rows = self.ocr("ensure_search")
        for _ in range(tries):
            if self.find(rows, "搜索"):
                return
            if not self._back():
                raise NavFailed("无法返回上一页，请手动把 App 切到首页")
            rows = self.ocr("ensure_search")
        raise NavFailed("连续返回后仍未找到搜索页，请手动把 App 切到首页")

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
    _LOGIN_MARKERS = ("获取验证码", "密码登录", "手机号登录")
    _MODAL_HINTS = ("立即查看", "立即领取", "去看看")

    @classmethod
    def _login_page(cls, rows: list[Text]) -> bool:
        return any(needle in row.text for row in rows for needle in cls._LOGIN_MARKERS)

    @classmethod
    def _login_page_ax(cls, nodes: list[AxNode]) -> bool:
        return any(needle in node.text for node in nodes for needle in cls._LOGIN_MARKERS)

    @classmethod
    def _has_modal_text(cls, texts: list[str]) -> bool:
        return any(hint in text for text in texts for hint in cls._MODAL_HINTS)

    @staticmethod
    def _ax_tab(nodes: list[AxNode], label: str) -> AxNode | None:
        win = next((n for n in nodes if n.role == "AXWindow"), None)
        for node in nodes:
            if not node.pressable or node.text.strip() != label:
                continue
            if win and win.h > 0 and node.cy < win.y + 0.85 * win.h:
                continue
            return node
        return None

    def _is_home(self, rows: list[Text]) -> bool:
        if self._has_modal_text([r.text for r in rows]):
            return False
        tab = next((r for r in rows if r.text.strip() == "首页" and r.cy > 0.9 * self._img_h), None)
        return bool(tab and self.find(rows, "搜索"))

    def _is_home_ax(self, nodes: list[AxNode]) -> bool:
        if self._has_modal_text([n.text for n in nodes]):
            return False
        return bool(self._ax_tab(nodes, "首页") and any(n.text.strip() == "搜索" for n in nodes))

    def _tap_popup_ax(self, nodes: list[AxNode]) -> bool:
        """优先用控件树关弹窗；只点明确的跳过/关闭控件，避免误点信息流"""
        for node in nodes:
            if not node.pressable:
                continue
            text = node.text.strip()
            if not text:
                continue
            if text in self._CLOSE_GLYPHS:
                if self.ax_press(text, exact=True):
                    logger.info(f"关闭弹窗（AX）：点「{text}」")
                    time.sleep(1.0)
                    return True
                continue
            matched = next((w for w in self._SKIP_WORDS if w in text and len(text) <= len(w) + 6), None)
            if not matched:
                continue
            # 「跳过 3s」这类倒计时按钮数字会变化，用前缀关键词匹配；纯词则精确匹配以免误点其它按钮
            if self.ax_press(matched, exact=(text == matched)):
                logger.info(f"关闭弹窗（AX）：点「{text}」")
                time.sleep(1.0)
                return True
        return False

    def _tap_close_button(self, name: str = "close_probe") -> bool:
        """点广告弹窗右上角那种圆形 X（优先按坐标用 AX 触发，确认无效才退回鼠标点击）"""
        if len(self._closed_points) >= 8:
            return False
        data = json.loads(self._call("findclose", self.shot(name)) or "{}")
        if not data.get("found"):
            return False
        px, py = float(data["x"]), float(data["y"])
        key = (round(px / 10), round(py / 10))
        if key in self._closed_points:
            return False
        self._closed_points.add(key)
        if self.ax_press_at(px, py):
            time.sleep(0.8)
            again = json.loads(self._call("findclose", self.shot(f"{name}_check")) or "{}")
            again_key = (round(float(again["x"]) / 10), round(float(again["y"]) / 10)) if again.get("found") else None
            if again_key != key:
                logger.info(f"关闭弹窗（AX）：点图形关闭按钮 ({px:.0f},{py:.0f})")
                return True
        logger.info(f"关闭弹窗：点图形关闭按钮 ({px:.0f},{py:.0f})")
        self.tap_px(px, py)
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

    def _wait_home_step_ax(self) -> str:
        """用控件树处理启动页/弹窗/切回首页：返回 'home' | 'acted' | 'none'"""
        nodes = self.ax_nodes()
        if not nodes:
            return "none"
        if self._login_page_ax(nodes):
            raise EnvBlocked("App 当前是未登录状态，请先在 App 内登录后再运行")
        if self._is_home_ax(nodes):
            return "home"
        if self._tap_popup_ax(nodes):
            return "acted"
        if self._has_modal_text([n.text for n in nodes]) and self._tap_close_button("startup_ax"):
            return "acted"
        if self._ax_tab(nodes, "首页") and self.ax_press("首页", exact=True):
            time.sleep(1.2)
            return "acted"
        if self.ax_press("nav back"):
            time.sleep(1.2)
            return "acted"
        return "none"

    def wait_home(self, timeout: float = 180.0) -> None:
        """等 App 加载完，优先用控件树关掉开屏广告 / 回到首页，控件树不可用或图形弹窗时再退回截图点击"""
        deadline = time.time() + timeout
        tries = 0
        while time.time() < deadline:
            tries += 1
            ax_state = self._wait_home_step_ax()
            if ax_state == "home":
                logger.info("已进入首页，开屏广告已全部关闭")
                return
            if ax_state == "acted":
                continue
            rows = self.ocr(f"startup{tries}")
            if self._login_page(rows):
                raise EnvBlocked("App 当前是未登录状态，请先在 App 内登录后再运行")
            if self._is_home(rows):
                logger.info("已进入首页，开屏广告已全部关闭")
                return
            if self._tap_popup(rows, f"startup{tries}"):
                continue
            tab = next((r for r in rows if r.text.strip() == "首页" and r.cy > 0.9 * self._img_h), None)
            if tab:
                self.tap_px(tab.cx, tab.cy)
                time.sleep(1.2)
                continue
            # 医生页 / 排班页这类深层页面没有底部标签栏，只能点左上角返回
            if self._back():
                continue
            time.sleep(1.2)
        raise EnvBlocked(f"启动后一直没回到首页，请查看截图目录 {self.shots}")

    def start(self) -> None:
        """优先复用已经在跑的 App（窗口可用就不重启，避免包装版冷启动）；回不到首页才退出重开"""
        hold_awake()
        self._wait_unlocked()
        self._closed_points.clear()
        if self._try_info():
            logger.info("App 已在运行且窗口可用，直接复用")
            self.activate()
            try:
                self.wait_home(timeout=45.0)
                return
            except RpaError as exc:
                logger.info(f"复用 App 没能回到首页（{exc}），退出后重新启动")
        self.quit()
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
        raise NavFailed("找不到底部「我的」标签")

    def _on_follow_list(self, rows: list[Text]) -> bool:
        """关注列表页特征：顶部标题「关注」+「好友/医生/机构/科室」标签行（深层页面没有底部标签栏）"""
        title = next(
            (r for r in rows if r.text.strip() in {"关注", "我的关注"} and r.cy < 0.16 * self._img_h),
            None,
        )
        if not title:
            return False
        band = self._band(0.14, 0.24)
        tabs = sum(1 for word in ("好友", "医生", "机构", "科室") if self.find(rows, word, band=band))
        return tabs >= 2

    _FOLLOW_TABS = ("好友", "医生", "机构", "科室")

    def _follow_list_visible(self, nodes: list[AxNode] | None = None) -> bool:
        """控件树判断是否停在「我的关注」：顶部「关注」标题 + 至少两个关注分类标签"""
        nodes = self.ax_nodes() if nodes is None else nodes
        headed = any(n.text.strip() in {"关注", "我的关注"} for n in nodes)
        tabs = sum(1 for word in self._FOLLOW_TABS if any(n.text.strip() == word for n in nodes))
        return headed and tabs >= 2

    def _back_to_follow_list(self, tries: int = 4) -> bool:
        """用控件树的返回箭头逐级退回，直到识别到关注列表；全程不截图"""
        for _ in range(tries):
            if not self.ax_press("nav back"):
                return False
            time.sleep(1.2)
            if self._follow_list_visible():
                return True
        return False

    def _enter_follow_list_ax(self, tries: int = 6) -> bool:
        """优先用控件树完成「首页 -> 我的 -> 我的关注」，全程不抢鼠标、不激活窗口"""
        for _ in range(tries):
            nodes = self.ax_nodes()
            if not nodes:
                return False
            if self._follow_list_visible(nodes):
                return True
            if self._tap_popup_ax(nodes):
                continue
            if self._has_modal_text([n.text for n in nodes]) and self._tap_close_button("mine_follow"):
                continue
            if any(n.pressable and n.text.strip() == "我的关注" for n in nodes):
                if self.ax_press("我的关注", exact=True):
                    time.sleep(1.5)
                    if self._follow_list_visible():
                        return True
                    # 可能被活动弹窗挡住：尝试关闭后继续走控件树，不要直接放弃 AX
                    if self._tap_popup_ax(self.ax_nodes()) or self._tap_close_button("mine_follow"):
                        continue
                return False
            if self._ax_tab(nodes, "我的") and self.ax_press("我的", exact=True):
                time.sleep(1.5)
                continue
            if self.ax_press("nav back"):
                time.sleep(1.2)
                continue
            return False
        return False

    def _enter_follow_list(self, tries: int = 3) -> None:
        """退回「我的」页再点「我的关注」，点完校验确实停在关注列表"""
        for _ in range(tries):
            self._open_mine()
            row = self.find_after_clearing("我的关注", "mine_follow")
            if not row:
                time.sleep(1.5)
                continue
            self.tap_px(row.cx, row.cy)
            time.sleep(1.5)
            if self._on_follow_list(self.ocr("follow_list")):
                return
        raise NavFailed(
            f"「我的」页找不到「我的关注」入口（活动弹窗挡不住或未登录），"
            f"已保存截图 {self.shots / 'mine_follow.png'}"
        )

    def ensure_follow_list(self) -> None:
        """让 App 停在「我的关注」列表页。
        优先用控件树判断和返回（不需要屏幕录制权限），读不到控件树或退不回去时再走截图流程。
        监控每分钟调用一次：已经在关注列表时只读控件树就返回，不激活窗口，免得反复把 App 抢到前台。"""
        hold_awake()
        self._wait_unlocked()
        if not self._try_info():
            self.launch()
            self.wait_home()

        nodes = self.ax_nodes()
        if nodes:
            if any(hint in n.text for n in nodes for hint in self._LOGIN_HINTS):
                raise EnvBlocked("App 未登录：请先在 App 内登录后再运行")
            if self._follow_list_visible(nodes):
                return
            if self._back_to_follow_list():
                logger.info("已用控件树退回「我的关注」列表")
                return
            if self._enter_follow_list_ax():
                logger.info("已用控件树进入「我的关注」列表")
                return
        else:
            # 读不到控件树（窗口不在或没辅助功能权限）时退回截图判断
            rows = self.ocr("follow_check")
            if self._login_page(rows):
                raise EnvBlocked("App 未登录：请先在 App 内登录后再运行")
            if self._on_follow_list(rows):
                return

        self.activate()  # 后面要点「我的」页，先把窗口拿到前台
        try:
            self._enter_follow_list()
            logger.info("已退回「我的」页并进入「我的关注」列表")
            return
        except RpaError as exc:
            logger.info(f"退回「我的」页重进关注列表失败（{exc}），退出 App 重启后再进")
        self.quit()
        self.launch()
        self.wait_home()
        if self._enter_follow_list_ax():
            logger.info("重启 App 后已用控件树进入「我的关注」列表")
            return
        self._enter_follow_list()
        logger.info("重启 App 后已进入「我的关注」列表")

    def _doctor_page_visible(self) -> bool:
        """医生页特征：「去挂号」按钮或「挂号」标签页"""
        nodes = self.ax_nodes()
        return any(n.text.strip() == "去挂号" for n in nodes) or any(
            n.role == "AXHeading" and n.text.strip() == "挂号" for n in nodes
        )

    def _enter_doctor_ax(self, doctor: str, hospital: str = "", timeout: float = 10.0) -> None:
        """在关注列表里按控件树文字点医生卡片，并确认真的进了医生页"""
        if not self.ax_press(doctor, hospital):
            raise NavFailed(f"关注列表里没有可点击的「{doctor}」")
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._doctor_page_visible():
                return
            time.sleep(0.8)
        raise NavFailed(f"点「{doctor}」后没有进入医生页")

    def _enter_doctor_from_follow(self, doctor: str, hospital: str = "") -> None:
        if self._follow_list_visible():
            try:
                self._enter_doctor_ax(doctor, hospital)
                return
            except RpaError as exc:
                logger.info(f"控件树点医生失败（{exc}），改用截图查找")
        rows = self.ocr("follow_list")
        tab = next((r for r in rows if r.text.strip() == "医生" and r.cy < 0.26 * self._img_h), None)
        if tab:
            self.tap_px(tab.cx, tab.cy)
            time.sleep(1.2)
            rows = self.ocr("follow_list")
        row = self._doctor_card(rows, doctor, hospital)
        self.tap_px(row.cx, row.cy)
        time.sleep(1.5)

    def goto_doctor_via_follow(self, doctor: str, hospital: str = "") -> None:
        self._enter_follow_list()
        self._enter_doctor_from_follow(doctor, hospital)

    _LOGIN_HINTS = ("登录查看号源", "登录后查看", "请先登录", "立即登录", "登录/注册")

    def _logged_out(self, rows: list[Text]) -> bool:
        return any(hint in row.text for row in rows for hint in self._LOGIN_HINTS)

    def _ensure_guahao_tab(self) -> None:
        for _ in range(3):
            rows = self.ocr("guahao_tab")
            if self.find(rows, "所有号源"):
                return
            if self._logged_out(rows):
                raise EnvBlocked("App 未登录：医生页显示「登录查看号源」，请先在 App 内登录后再试")
            button = self.find(rows, "去挂号") or next(
                (r for r in rows if r.text.strip() == "挂号"), None
            )
            if not button:
                raise NavFailed("医生页找不到挂号入口")
            if not (self.ax_press("去挂号", exact=True) or self.ax_press("挂号", exact=True)):
                self.tap_px(button.cx, button.cy)
            time.sleep(1.5)
        rows = self.ocr("guahao_check")
        if self._logged_out(rows):
            raise EnvBlocked("App 未登录：医生页显示「登录查看号源」，请先在 App 内登录后再试")
        if not self.find(rows, "所有号源"):
            raise NavFailed("未能进入挂号排班页")

    _ACTION_WORDS = ("立即预约", "去预约", "挂号", "预约")
    # 日期标签形如「15」「今天 15」「周四17」；号源列表在标签条上方，标签条约在 0.76~0.86 高度
    _TAB_RE = re.compile(r"^(?:今天|明天|后天|周[一二三四五六日天])?\s*(\d{1,2})$")
    _TIME_RE = re.compile(r"^\d{1,2}:\d{2}-\d{1,2}:\d{2}$")

    def _schedule_anchor(self, rows: list[Text]) -> float | None:
        """排班区锚点：「所有号源」这一行。
        排班页的滚动位置每次都不同（同一按钮可能出现在 650 也可能在 954），
        所以所有位置都相对这个锚点算，绝不写死屏幕坐标"""
        row = next((r for r in rows if "所有号源" in r.text), None)
        return row.cy if row else None

    def _in_list(self, rows: list[Text]) -> list[Text]:
        """只看号源列表区域（日期条下方的上午/下午格子），避免日期角标干扰判断"""
        anchor = self._schedule_anchor(rows)
        if anchor is None:
            return []
        return [r for r in rows if anchor + 190 < r.cy < anchor + 420]

    def _date_tabs(self, rows: list[Text]) -> list[tuple[int, Text]]:
        anchor = self._schedule_anchor(rows)
        if anchor is None:
            return []
        out: list[tuple[int, Text]] = []
        for r in rows:
            m = self._TAB_RE.match(r.text.strip())
            if m and anchor + 40 < r.cy < anchor + 100:
                out.append((int(m.group(1)), r))
        return out

    def _book_buttons(self, rows: list[Text]) -> list[Text]:
        """日期条正下方那一排「挂号」按钮（相对「所有号源」定位）"""
        anchor = self._schedule_anchor(rows)
        if anchor is None:
            return []
        return [
            b
            for b in rows
            if b.text.strip() == "挂号" and anchor + 110 < b.cy < anchor + 190
        ]

    def _pick_book_button(self, rows: list[Text], target: str = "") -> Text | None:
        """按「日期列 x 对齐挂号按钮」配对；给了目标日期就只认那一列，
        点别的日期等于约错日子，宁可报无号；没给日期时才选最远（最右列）"""
        tabs = self._date_tabs(rows)
        pairs: list[tuple[int, Text]] = []
        for b in self._book_buttons(rows):
            near = [(d, t) for d, t in tabs if abs(t.cx - b.cx) < 70]
            if near:
                pairs.append((near[0][0], b))
        if not pairs:
            return None
        if target:
            day = int(target[-2:])
            return next((b for d, b in pairs if d == day), None)
        return max(pairs, key=lambda p: p[1].cx)[1]

    def _pick_time_slot(self, rows: list[Text]) -> Text | None:
        """时间段弹层：每个时段标签下面一行是「剩余：N」或「已约满：N」，
        只在还有剩余的中选最晚的（点已约满的格子不会生效，会落回弹层的默认时段）"""
        labels = [r for r in rows if self._TIME_RE.match(r.text.strip()) and r.cy > 0.6 * self._img_h]
        free = []
        for label in labels:
            status = next(
                (r for r in rows if abs(r.cx - label.cx) < 60 and 0 < r.cy - label.cy < 45),
                None,
            )
            if status and "约满" in status.text:
                continue
            free.append(label)
        if not free:
            return None
        return max(free, key=lambda r: self._minutes(r.text))

    @staticmethod
    def _minutes(span: str) -> int:
        """「10:30-11:00」→ 630，用于按时钟顺序比较时段早晚"""
        hour, minute = span.strip().split("-")[0].split(":")
        return int(hour) * 60 + int(minute)

    _DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
    _SPAN_RE = re.compile(r"(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})")

    def _confirm_summary(self, rows: list[Text]) -> tuple[str, str]:
        """确认页上的「就诊日期：2026-12-16」「就诊时间：周三 上午10:30-11:00」，用来核对没约错日子"""
        day = span = ""
        for r in rows:
            if "就诊日期" in r.text:
                m = self._DATE_RE.search(r.text)
                day = m.group(1) if m else day
            elif "就诊时间" in r.text:
                m = self._SPAN_RE.search(r.text)
                span = f"{m.group(1)}-{m.group(2)}" if m else span
        return day, span

    def book(self, doctor: str, hospital: str = "", live: bool = False, date: str = "") -> BookResult:
        entered = False
        try:
            if self._try_info() and self._follow_list_visible():
                # 监控期间 App 已停在关注列表：直接用控件树点医生卡片，省掉回首页 + 搜索的十几秒
                hold_awake()
                self._wait_unlocked()
                logger.info("App 已停在「我的关注」列表，直接进入医生页")
                self.activate()  # 后面要点医生卡片和号源，窗口必须在前台
                self._enter_doctor_from_follow(doctor, hospital)
                entered = True
        except RpaError as exc:
            logger.info(f"从关注列表直接进入医生页失败（{exc}），改走常规流程")
        if not entered:
            self.start()
            try:
                self.ensure_search_page()
                self.search(doctor)
                self.wait_text("推荐", timeout=25, name="search_result")
                tab = self.find_after_clearing("医生", "tab_doctor", band=self._band(0.14, 0.22))
                if not tab:
                    raise NavFailed(f"界面上找不到「医生」，已保存截图 {self.shots / 'tab_doctor.png'}")
                self.tap_px(tab.cx, tab.cy)
                card = self._wait_doctor_card(doctor, hospital)
                self.tap_px(card.cx, card.cy)
                time.sleep(1.5)
            except RpaError as exc:
                logger.info(f"搜索进入医生页失败（{exc}），改用关注列表")
                self.goto_doctor_via_follow(doctor, hospital)
        self._ensure_guahao_tab()
        self.dismiss_popups("popup_doctor")
        chosen_slot = None
        for _ in range(6):
            self.dismiss_popups("popup_schedule")
            rows = self.ocr("schedule")
            if any("会员中心" in r.text for r in rows):
                raise NavFailed("误入会员中心，请把 App 切回医生页面后重试")
            buttons = self._book_buttons(rows)
            btn = self._pick_book_button(rows, date)
            if not btn:
                if buttons and date:
                    # 有「挂号」按钮但目标日期那一列没有 → 这个日期确实没号，不能改约别的日子
                    raise NoSlot(f"{doctor} {date} 在 App 内约满（该日期列没有可点的「挂号」）")
                if date:
                    # 排班页刚打开时日期条/按钮还没渲染出来，等一下再看，别误判成约满
                    reason = "「所有号源」区域" if self._schedule_anchor(rows) is None else "「挂号」按钮"
                    logger.info(f"排班页还没渲染出{reason}，等一下再看")
                    time.sleep(1.5)
                    continue
                if any("无号" in r.text for r in self._in_list(rows)):
                    raise NoSlot(f"{doctor} 在 App 内显示无号")
                if any("约满" in r.text for r in self._in_list(rows)):
                    raise NoSlot(f"{doctor} 在 App 内当前日期段全部约满")
                self.scroll(-600, 2)
                time.sleep(0.6)
                continue
            logger.info(f"点日期列下的「挂号」（x={btn.cx:.0f}, y={btn.cy:.0f}）")
            self.tap_px(btn.cx, btn.cy)
            time.sleep(2.0)
            rows = self.ocr("slot_popup")
            if not self.find(rows, "就诊人"):
                # 弹层：先选时间段，再点「确认」；个别医生可能没有时间段直接进确认页
                slot_row = self._pick_time_slot(rows)
                if slot_row is None:
                    # 所有时段都已约满：底部「确认」置灰点不动，关掉弹层直接报约满，别空等确认页
                    self._tap_popup(rows, "slot_full")
                    raise NoSlot(f"{doctor} {date or ''} 在 App 内所有时段都已约满")
                logger.info(f"选时间段「{slot_row.text}」（仅剩有号时段，取最晚）")
                self.tap_px(slot_row.cx, slot_row.cy)
                chosen_slot = slot_row.text.strip()
                time.sleep(1.0)
                rows = self.ocr("slot_picked")
                confirm = next((r for r in rows if r.text.strip() == "确认"), None)
                if not confirm:
                    raise NavFailed(
                        f"点「挂号」后没有出现时间段或确认按钮，已保存截图 {self.shots / 'slot_popup.png'}"
                    )
                logger.info("点弹层「确认」")
                self.tap_px(confirm.cx, confirm.cy)
            try:
                self.wait_text("就诊人", timeout=20, name="confirm_page")
            except RpaError:
                logger.info("点「确认」没有进入就诊人页，继续找其他号源")
                time.sleep(0.8)
                continue
            day, span = self._confirm_summary(self.ocr("confirm_page"))
            if date and day and day != date:
                # 硬保险：确认页的就诊日期和目标不一致，绝不点「下一步」
                raise NavFailed(f"确认页就诊日期是 {day}，不是目标的 {date}，已中止提交")
            if chosen_slot and span and span != chosen_slot:
                logger.info(f"确认页就诊时间是 {span}，与所选的 {chosen_slot} 不一致，按确认页为准")
            if not live:
                return BookResult("dry_run", f"{doctor} {day or date} {span} 已到确认页（未提交）")
            self.tap_text("下一步", name="submit")
            self.wait_text("成功", timeout=30, name="submit_result")
            return BookResult("success", f"{doctor} {day or date} {span} App 内挂号已提交，请尽快支付")
        raise NoSlot(f"{doctor} 在 App 内未找到可点击的预约按钮")


def ensure_follow_list(cfg: Config) -> None:
    """监控期间让 App 停在「我的关注」列表页，发现号源后可以直接点进去挂号"""
    AppBooking(cfg).ensure_follow_list()


def book_in_app(cfg: Config, slot: Slot, live: bool) -> BookResult:
    hospital = cfg.unit_name or ""
    app = AppBooking(cfg)
    try:
        return app.book(slot.doctor_name, hospital, live=live, date=slot.date)
    except EnvBlocked as exc:
        # 锁屏、窗口缺失等属于环境问题，稍后可以重试，不应算作挂号尝试
        logger.info(f"App 自动化环境不可用：{exc}")
        return BookResult("env_error", f"App 自动化环境不可用：{exc}")
    except NavFailed as exc:
        # 还没走到确认页（弹窗遮挡、找不到入口等）：App 里没提交过订单，同样不算挂号尝试
        logger.info(f"App 自动化没走到确认页：{exc}")
        return BookResult("nav_error", f"App 自动化没走到确认页：{exc}")
    except NoSlot as exc:
        return BookResult("no_slot", str(exc))
    except RpaError as exc:
        # 已经点过「下一步」或结果不确定：必须算一次尝试，避免重复下单
        logger.info(f"App 自动化失败：{exc}")
        return BookResult("failed", f"App 自动化失败：{exc}")
