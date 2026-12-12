from __future__ import annotations

import json
import subprocess
import sys
import urllib.request

from .config import Config
from . import logger

def _mac_notify(title: str, body: str) -> None:
    script = 'display notification %s with title %s sound name "Glass"' % (
        json.dumps(body, ensure_ascii=False),
        json.dumps(title, ensure_ascii=False),
    )
    try:
        subprocess.run(["osascript", "-e", script], check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass

def _webhook(url: str, title: str, body: str) -> None:
    payload = json.dumps({"title": title, "text": f"{title}\n{body}"}, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST"
    )
    try:
        urllib.request.urlopen(req, timeout=10).close()
    except OSError as exc:
        logger.info(f"webhook 推送失败: {exc}")

def open_url(url: str) -> None:
    if not url:
        return
    try:
        if sys.platform == "darwin":
            subprocess.run(["open", url], check=False, timeout=10)
        elif sys.platform.startswith("linux"):
            subprocess.run(["xdg-open", url], check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass

def notify(cfg: Config, title: str, body: str, url: str = "") -> None:
    if sys.platform == "darwin":
        _mac_notify(title, body)
    else:
        print("\a", end="", flush=True)
    if cfg.notify_webhook:
        _webhook(cfg.notify_webhook, title, body)
    if url and cfg.open_on_alert:
        open_url(url)
    logger.info(f"【提醒】{title} | {body.replace(chr(10), ' ')}")
