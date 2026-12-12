from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import Config
from .session import apply_session, load_session

GATE = "https://wechatgate.91160.com"
UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1 MicroMessenger/8.0.44 NetType/WIFI"
)

AUTH_ERROR_CODES = {"10001", "10021"}

class ApiError(RuntimeError):
    def __init__(self, message: str, code: object = None, payload: object = None):
        super().__init__(message)
        self.code = code
        self.payload = payload

class LoginRequired(ApiError):
    pass

class Client:
    def __init__(self, cfg: Config, timeout: int = 15, retries: int = 3):
        self.cfg = cfg
        self.timeout = timeout
        self.retries = max(1, retries)
        self._ssl = ssl.create_default_context()
        self._session_mtime = 0.0
        self._sync_session()

    def _sync_session(self) -> None:
        path = self.cfg.session_file
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return
        if mtime <= self._session_mtime:
            return
        session = load_session(path)
        if session:
            self.cfg = apply_session(self.cfg, session)
            self._session_mtime = mtime

    def _headers(self) -> dict[str, str]:
        headers = {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://weixin.91160.com/",
            "X-Requested-With": "XMLHttpRequest",
            "X-Accept-Language": "zh-CN",
        }
        if self.cfg.cookie:
            headers["Cookie"] = self.cfg.cookie
        return headers

    def _url(self, path: str, params: dict) -> str:
        query = {k: v for k, v in params.items() if v is not None and v != ""}
        query.setdefault("cid", self.cfg.cid)
        if self.cfg.access_token and query.get("accessToken") is None:
            query["accessToken"] = self.cfg.access_token
        return f"{GATE}{path}?{urllib.parse.urlencode(query)}"

    def request(self, path: str, params: dict | None = None, data: dict | None = None) -> object:
        self._sync_session()
        params = dict(params or {})
        url = self._url(path, params)
        method = "GET" if data is None else "POST"
        body = None
        headers = self._headers()
        if data is not None:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"

        last_error: Exception | None = None
        for attempt in range(self.retries):
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout, context=self._ssl) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                break
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt + 1 < self.retries:
                    time.sleep(1.5 * (attempt + 1))
        else:
            raise ApiError(f"请求失败 {path}: {last_error}")

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ApiError(f"接口返回非 JSON {path}: {raw[:200]}") from exc

        code = str(payload.get("error_code", ""))
        if payload.get("result_code") == 1:
            return payload.get("data")
        message = payload.get("error_msg") or payload.get("msg") or f"error_code={code}"
        if code in AUTH_ERROR_CODES:
            raise LoginRequired(f"{path}: {message}", code, payload)
        raise ApiError(f"{path}: {message}", code, payload)

    def login_status(self) -> dict:
        data = self.request("/patient_wechat/v1/user/islogined")
        return data if isinstance(data, dict) else {}

    def is_logged_in(self) -> bool:
        try:
            return int(self.login_status().get("status") or 0) == 1
        except ApiError:
            return False

    def date_doctors(self, day: str) -> list[dict]:
        data = self.request(
            "/guahao/v1/dep/date-doctors",
            {"unit_id": self.cfg.unit_id, "dep_id": self.cfg.dep_id, "date": day},
        )
        items = (data or {}).get("list") if isinstance(data, dict) else data
        return [item for item in (items or []) if isinstance(item, dict)]

    def members(self) -> list[dict]:
        data = self.request("/guahao/v1/mini_member_list")
        if isinstance(data, list):
            return [m for m in data if isinstance(m, dict)]
        if isinstance(data, dict):
            for key in ("list", "member_list", "members"):
                items = data.get(key)
                if isinstance(items, list):
                    return [m for m in items if isinstance(m, dict)]
        return []

    def default_member_id(self) -> str:
        if self.cfg.member_id:
            return self.cfg.member_id
        for member in self.members():
            value = member.get("member_id") or member.get("id")
            if value:
                return str(value)
        raise ApiError("未能获取就诊人，请在 .env 设置 HEALTH160_MEMBER_ID")

    def doctor_schedule(self, doctor_id: str) -> object:
        return self.request(
            "/guahao/v1-1/sch/union/doctor",
            {
                "unit_id": self.cfg.unit_id,
                "dep_id": self.cfg.dep_id,
                "doctor_id": doctor_id,
            },
        )

    def confirm_sch_detl(self, sch_id: str, detl_id: str, doctor_id: str, member_id: str) -> dict:
        data = self.request(
            "/guahao/v1/order/confirm_sch_detl",
            {
                "unit_id": self.cfg.unit_id,
                "dep_id": self.cfg.dep_id,
                "doctor_id": doctor_id,
                "sch_id": sch_id,
                "detl_id": detl_id,
                "member_id": member_id,
            },
        )
        return data if isinstance(data, dict) else {}

    def submit_order(self, payload: dict) -> dict:
        data = self.request("/guahao/v1/order/submit", data=payload)
        return data if isinstance(data, dict) else {}
