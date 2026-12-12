from __future__ import annotations

import base64
import os
import socket
import subprocess
import time
from dataclasses import replace
from pathlib import Path

from . import logger
from .cdp import CDP, CDPError, http_json
from .client import ApiError, Client
from .config import Config
from .session import save_session

LOGIN_URL = "https://weixin.91160.com/user/login.html"
GATE = "https://wechatgate.91160.com"
BROWSERS = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
]
LOGIN_JS = (
    "(async()=>{try{const r=await fetch('%s/patient_wechat/v1/user/islogined?cid=16',"
    "{credentials:'include'});const j=await r.json();"
    "return (j&&j.result_code===1&&j.data&&j.data.status)||0}catch(e){return -1}})()" % GATE
)

def find_browser(explicit: str | None = None) -> str:
    for candidate in (explicit, os.environ.get("HEALTH160_BROWSER"), *BROWSERS):
        if candidate and Path(candidate).is_file():
            return candidate
    raise RuntimeError("未找到 Chrome / Edge / Brave，可用 --browser 指定可执行文件路径")

def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0

def devtools_port(profile_dir: Path, timeout: float = 20.0) -> int:
    marker = profile_dir / "DevToolsActivePort"
    deadline = time.time() + timeout
    stale_removed = False
    while time.time() < deadline:
        if marker.is_file():
            try:
                port = int(marker.read_text().splitlines()[0].strip())
            except (OSError, ValueError, IndexError):
                port = 0
            if port and _port_open(port):
                return port
            if not stale_removed:
                marker.unlink(missing_ok=True)
                stale_removed = True
        time.sleep(0.3)
    raise RuntimeError("浏览器调试端口未就绪，请关闭健康160登录窗口后重试")

def _pick_page(port: int) -> dict:
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            pages = [
                p
                for p in http_json(f"http://127.0.0.1:{port}/json/list")
                if p.get("type") == "page" and p.get("webSocketDebuggerUrl")
            ]
        except OSError:
            time.sleep(0.3)
            continue
        for page in pages:
            if "91160" in (page.get("url") or ""):
                return page
        if pages:
            return pages[0]
        time.sleep(0.3)
    raise RuntimeError("未找到可用的浏览器标签页")

def cookie_header(cookies: list[dict]) -> str:
    parts: dict[str, str] = {}
    for cookie in cookies:
        domain = str(cookie.get("domain") or "")
        name = str(cookie.get("name") or "")
        if "91160" not in domain or not name:
            continue
        parts[name] = str(cookie.get("value") or "")
    return "; ".join(f"{name}={value}" for name, value in parts.items())

def _access_token(cookies: list[dict]) -> str:
    for cookie in cookies:
        if str(cookie.get("domain") or "").endswith("91160.com") and cookie.get("name") in (
            "user_key_v2",
            "user_key",
            "access_token",
            "accessToken",
        ):
            value = str(cookie.get("value") or "")
            try:
                # user_key_v2 存的是 base64(token)，接口需要解码后的值
                decoded = base64.b64decode(value, validate=True).decode()
            except (ValueError, UnicodeDecodeError):
                return value
            return decoded if decoded.isprintable() else value
    return ""

def _close_browser(port: int, process: subprocess.Popen) -> None:
    try:
        version = http_json(f"http://127.0.0.1:{port}/json/version")
        CDP(version["webSocketDebuggerUrl"], timeout=5).call("Browser.close")
    except (OSError, CDPError, KeyError):
        pass
    try:
        process.terminate()
    except OSError:
        pass

def _page_url(cdp: CDP) -> str:
    try:
        return str(cdp.evaluate("location.href") or "未知")
    except CDPError:
        return "页面连接已断开"

def _reconnect(cdp: CDP, port: int) -> CDP:
    cdp.close()
    page = _pick_page(port)
    logger.info(f"已重新连接页面：{page.get('url') or page.get('id')}")
    return CDP(page["webSocketDebuggerUrl"], timeout=30)

def run_login(cfg: Config, timeout: int = 300, browser: str | None = None, keep_open: bool = False) -> int:
    executable = find_browser(browser)
    profile_dir = cfg.state_dir / "browser"
    profile_dir.mkdir(parents=True, exist_ok=True)

    logger.info(f"启动浏览器：{executable}")
    process = subprocess.Popen(
        [
            executable,
            f"--user-data-dir={profile_dir}",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1100,900",
            LOGIN_URL,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    port = devtools_port(profile_dir)
    page = _pick_page(port)
    cdp = CDP(page["webSocketDebuggerUrl"], timeout=30)
    logger.info("请在弹出的浏览器里完成健康160登录（微信扫码或手机验证码）…")

    deadline = time.time() + timeout
    status = 0
    last_hint = 0.0
    try:
        while time.time() < deadline:
            try:
                status = int(cdp.evaluate(LOGIN_JS, await_promise=True) or 0)
                # 接口返回结构可能变化，Cookie 里出现 user_key 也算登录成功
                if status != 1 and _access_token(cdp.cookies()):
                    status = 1
            except (CDPError, OSError, TypeError, ValueError) as exc:
                logger.info(f"页面连接异常，重新连接：{exc}")
                status = 0
                cdp = _reconnect(cdp, port)

            if status == 1:
                break
            if time.time() - last_hint >= 10:
                logger.info(f"等待登录中…（当前页面：{_page_url(cdp)}）")
                last_hint = time.time()
            time.sleep(1.5)
        else:
            logger.info("等待登录超时，未写入登录信息")
            return 1

        cookies = cdp.cookies()
        header = cookie_header(cookies)
        token = _access_token(cookies)
        if not header:
            logger.info("登录成功但没取到 91160 Cookie，请重试")
            return 1
    finally:
        cdp.close()
        if not keep_open:
            _close_browser(port, process)

    session_path = cfg.session_file
    save_session(session_path, header, token)
    logger.info(f"登录成功，Cookie 已写入会话文件：{session_path}（权限 600，已 gitignore）")

    fresh = replace(cfg, cookie=header, access_token=token or cfg.access_token)
    try:
        members = Client(fresh).members()
    except (ApiError, RuntimeError):
        members = []
    if members:
        member = members[0]
        member_id = str(member.get("member_id") or member.get("id") or "")
        if member_id:
            save_session(session_path, header, token, member_id)
        logger.info(
            "就诊人：%s（member_id=%s）；共 %d 位"
            % (member.get("true_name") or member.get("truename") or member.get("name") or "-", member_id or "-", len(members))
        )
    else:
        logger.info("未读取到就诊人，可稍后运行 health160 login-check 查看")

    logger.info("正在运行的 watch 会用新 Cookie；下一步：uv run health160 book --doctor-id <id> --date <YYYY-MM-DD>（先 DRY_RUN 验证）")
    return 0
