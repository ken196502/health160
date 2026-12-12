from __future__ import annotations

import base64
import hashlib
import hmac
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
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

FEISHU_API = "https://open.feishu.cn/open-apis"

# tenant_access_token 有效期 2 小时，按 app_id 缓存，过期前 60 秒刷新
_token_cache: dict[str, tuple[str, float]] = {}

def _post(url: str, payload: dict, headers: dict[str, str] | None = None) -> str:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json; charset=utf-8", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise OSError(f"HTTP {exc.code} {detail[:300]}") from exc
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    code = data.get("code", data.get("StatusCode"))
    if code not in (None, 0):
        raise OSError(f"code={code} {data.get('msg') or data.get('StatusMessage') or raw[:300]}")
    return raw

# 卡片标题颜色：绿色=成功，红色=失败，橙色=有新号源，其余蓝色
_FEISHU_TEMPLATES = (("成功", "green"), ("失败", "red"), ("失效", "red"), ("有号", "orange"))

def _feishu_template(title: str) -> str:
    for keyword, template in _FEISHU_TEMPLATES:
        if keyword in title:
            return template
    return "blue"

def _feishu_sign(secret: str) -> dict[str, str]:
    """飞书自定义机器人签名校验：以 "{timestamp}\\n{secret}" 为密钥对空消息做 HMAC-SHA256。"""
    timestamp = str(int(time.time()))
    digest = hmac.new(f"{timestamp}\n{secret}".encode(), b"", digestmod=hashlib.sha256).digest()
    return {"timestamp": timestamp, "sign": base64.b64encode(digest).decode()}

def _feishu_card(title: str, body: str, url: str, action_text: str) -> dict:
    """返回卡片 JSON 本体，webhook 与发消息接口对 content 的包装方式不同。"""
    elements: list[dict] = [{"tag": "div", "text": {"tag": "lark_md", "content": body}}]
    if url:
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "type": "primary",
                        "text": {"tag": "plain_text", "content": action_text},
                        "url": url,
                    }
                ],
            }
        )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": _feishu_template(title),
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": elements,
    }

def _feishu(webhook: str, secret: str, title: str, body: str, url: str, action_text: str) -> None:
    payload: dict = {"msg_type": "interactive", "card": _feishu_card(title, body, url, action_text)}
    if secret:
        payload.update(_feishu_sign(secret))
    _post(webhook, payload)

def _feishu_token(app_id: str, app_secret: str) -> str:
    cached = _token_cache.get(app_id)
    if cached and cached[1] > time.time():
        return cached[0]
    raw = _post(
        f"{FEISHU_API}/auth/v3/tenant_access_token/internal",
        {"app_id": app_id, "app_secret": app_secret},
    )
    data = json.loads(raw)
    token = data.get("tenant_access_token")
    if not token:
        raise OSError(f"获取 tenant_access_token 失败: code={data.get('code')} {data.get('msg')}")
    expire = int(data.get("expire") or 7200)
    _token_cache[app_id] = (token, time.time() + max(expire - 60, 60))
    return token

def _feishu_app(
    app_id: str,
    app_secret: str,
    receive_id: str,
    receive_id_type: str,
    title: str,
    body: str,
    url: str,
    action_text: str,
) -> None:
    """企业自建应用机器人发消息，手机端只需把应用机器人加进群，不受自定义机器人入口限制。"""
    token = _feishu_token(app_id, app_secret)
    payload = {
        "receive_id": receive_id,
        "msg_type": "interactive",
        "content": json.dumps(_feishu_card(title, body, url, action_text), ensure_ascii=False),
    }
    query = urllib.parse.urlencode({"receive_id_type": receive_id_type or "chat_id"})
    _post(
        f"{FEISHU_API}/im/v1/messages?{query}",
        payload,
        headers={"Authorization": f"Bearer {token}"},
    )

def _webhook(url: str, title: str, body: str, link: str, action_text: str) -> None:
    """按 webhook 域名适配常见推送机器人，方便把提醒发到手机。"""
    text = f"{title}\n{body}"
    host = urllib.parse.urlsplit(url).netloc.lower()
    try:
        if "feishu" in host or "larksuite" in host:
            _feishu(url, "", title, body, link, action_text)
        elif "dingtalk" in host or "weixin" in host:
            _post(url, {"msgtype": "text", "text": {"content": text}})
        elif "day.app" in host:
            _post(url, {"title": title, "body": body, "group": "健康160", "level": "timeSensitive"})
        else:
            _post(url, {"title": title, "text": text})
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

def notify(cfg: Config, title: str, body: str, url: str = "", action_text: str = "查看详情") -> None:
    if sys.platform == "darwin":
        _mac_notify(title, body)
    else:
        print("\a", end="", flush=True)
    if cfg.feishu_webhook:
        try:
            _feishu(cfg.feishu_webhook, cfg.feishu_secret, title, body, url, action_text)
        except OSError as exc:
            logger.info(f"飞书推送失败: {exc}")
    elif cfg.feishu_app_id and cfg.feishu_app_secret and cfg.feishu_receive_id:
        try:
            _feishu_app(
                cfg.feishu_app_id,
                cfg.feishu_app_secret,
                cfg.feishu_receive_id,
                cfg.feishu_receive_id_type,
                title,
                body,
                url,
                action_text,
            )
        except (OSError, ValueError) as exc:
            logger.info(f"飞书应用推送失败: {exc}")
    if cfg.notify_webhook and cfg.notify_webhook != cfg.feishu_webhook:
        _webhook(cfg.notify_webhook, title, body, url, action_text)
    if url and cfg.open_on_alert:
        open_url(url)
    logger.info(f"【提醒】{title} | {body.replace(chr(10), ' ')}")
