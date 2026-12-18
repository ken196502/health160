from __future__ import annotations

import base64
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from . import sm4
from .config import Config
from .session import apply_session, load_session

GATE = "https://wechatgate.91160.com"
UNIGATE = "https://unigate.91160.com"
APP_GATE = "https://patientgate.91160.com"
UNI_KEY = base64.b64decode("WLeO6ojQ/p6Mb2zpYSX0aQ==")
UNI_IV = base64.b64decode("w/j23iT13YyrsnBKwkg1sg==")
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
        self._user_id = ""
        self._city_id = ""
        self._auth_loaded = False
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
            self._auth_loaded = False

    def _ensure_auth(self) -> None:
        """补全 unigate 需要的 user_id / city_id（islogined 接口可取到）。"""
        if self._auth_loaded or not self.cfg.access_token:
            return
        self._auth_loaded = True
        try:
            info = self.login_status()
        except (ApiError, OSError):
            return
        user_info = info.get("user_info") if isinstance(info.get("user_info"), dict) else {}
        self._user_id = str(user_info.get("user_id") or "")
        self._city_id = str(info.get("city_id") or "")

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
        if self.cfg.access_token:
            # 站点在 query 里同时带 user_key 与 accessToken（值相同）
            query.setdefault("accessToken", self.cfg.access_token)
            query.setdefault("user_key", self.cfg.access_token)
        if self._user_id:
            query.setdefault("user_id", self._user_id)
        return f"{GATE}{path}?{urllib.parse.urlencode(query)}"

    def _send(self, path: str, url: str, data: dict | None = None, json_body: bytes | None = None) -> str:
        method = "GET" if data is None and json_body is None else "POST"
        body = json_body
        headers = self._headers()
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        elif data is not None:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        headers["traceid"] = self._trace_id()

        last_error: Exception | None = None
        # 显式禁用系统代理：抓包工具（Charles 等）开着时会导致 SSL 校验失败，
        # 监控不能因为本机开了代理就全盲
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=self._ssl),
        )
        for attempt in range(self.retries):
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with opener.open(req, timeout=self.timeout) as resp:
                    return resp.read().decode("utf-8", "replace")
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt + 1 < self.retries:
                    time.sleep(1.5 * (attempt + 1))
        raise ApiError(f"请求失败 {path}: {last_error}")

    @staticmethod
    def _trace_id() -> str:
        parts = [os.urandom(n).hex() for n in (4, 2, 2, 2, 6)]
        return "_".join(parts + [str(int(time.time() * 1000))])

    @staticmethod
    def _parse(path: str, raw: str) -> object:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ApiError(f"接口返回非 JSON {path}: {raw[:200]}") from exc
        if not isinstance(payload, dict):
            raise ApiError(f"接口返回结构异常 {path}: {raw[:200]}")

        code = str(payload.get("error_code", ""))
        if payload.get("result_code") == 1:
            return payload.get("data")
        message = payload.get("error_msg") or payload.get("msg") or payload.get("messages") or f"error_code={code}"
        if code in AUTH_ERROR_CODES or str(payload.get("code", "")) in AUTH_ERROR_CODES:
            raise LoginRequired(f"{path}: {message}", code, payload)
        raise ApiError(f"{path}: {message}", code, payload)

    def request(self, path: str, params: dict | None = None, data: dict | None = None) -> object:
        self._sync_session()
        self._ensure_auth()
        url = self._url(path, dict(params or {}))
        return self._parse(path, self._send(path, url, data))

    def _unigate_params(self) -> dict:
        return {
            "cid": self.cfg.cid,
            "city_id": self._city_id,
            "sc_distinct_id": self._user_id,
            "trace_id": self._trace_id(),
            "accessToken": self.cfg.access_token,
            "user_key": self.cfg.access_token,
        }

    def _unigate_query(self, params: dict) -> str:
        query = {k: v for k, v in {**params, **self._unigate_params()}.items() if v not in (None, "")}
        plain = "&".join(
            f"{urllib.parse.quote(key, safe='')}={urllib.parse.quote(str(query[key]), safe='')}"
            for key in sorted(query)
        )
        return base64.b64encode(sm4.cbc_encrypt(plain.encode(), UNI_KEY, UNI_IV)).decode()

    def _unigate(self, path: str, params: dict) -> object:
        """部分鉴权接口（如就诊人列表）只接受 unigate 的 SM4 加密参数。"""
        self._sync_session()
        self._ensure_auth()
        cipher = self._unigate_query(params)
        url = f"{UNIGATE}{path}?secUniGetData={urllib.parse.quote(cipher, safe='')}"
        raw = self._send(path, url)
        return self._parse(path, self._unwrap(raw))

    def _unigate_post(self, path: str, params: dict, payload: dict) -> object:
        """下单等写接口需要同时带 secUniGetData（query）与 secUniPostData（JSON body）。"""
        self._sync_session()
        self._ensure_auth()
        cipher = self._unigate_query(params)
        url = f"{UNIGATE}{path}?secUniGetData={urllib.parse.quote(cipher, safe='')}"
        body = json.dumps(
            {"secUniPostData": base64.b64encode(sm4.cbc_encrypt(json.dumps(payload).encode(), UNI_KEY, UNI_IV)).decode()}
        ).encode()
        raw = self._send(path, url, json_body=body)
        return self._parse(path, self._unwrap(raw))

    @staticmethod
    def _unwrap(raw: str) -> str:
        try:
            envelope = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        data = envelope.get("data") if isinstance(envelope, dict) else None
        if isinstance(data, str):
            return sm4.cbc_decrypt(base64.b64decode(data), UNI_KEY, UNI_IV).decode()
        return raw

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
        self._sync_session()
        self._ensure_auth()
        data = self._unigate(
            "/wechatgate/guahao/v1/mini_member_list",
            {
                "user_id": self._user_id,
                "sc_distinct_id": self._user_id,
                "city_id": self._city_id,
                "user_key": self.cfg.access_token,
            },
        )
        if isinstance(data, list):
            return [m for m in data if isinstance(m, dict)]
        if isinstance(data, dict):
            for key in ("member_info", "list", "member_list", "members"):
                items = data.get(key)
                if isinstance(items, list):
                    return [m for m in items if isinstance(m, dict)]
        return []

    def default_member_id(self) -> str:
        if self.cfg.member_id:
            return self.cfg.member_id
        members = self.members()
        for member in members:
            if str(member.get("is_default") or 0) == "1":
                value = member.get("member_id") or member.get("id")
                if value:
                    return str(value)
        for member in members:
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
        data = self._unigate_post("/wechatgate/guahao/v1/order/submit", {}, payload)
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------ App 通道（patientgate）
    def _app_sm4(self, params: dict) -> str:
        query = {k: v for k, v in params.items() if v not in (None, "")}
        plain = "&".join(
            f"{urllib.parse.quote(key, safe='')}={urllib.parse.quote(str(query[key]), safe='')}"
            for key in sorted(query)
        )
        return base64.b64encode(sm4.cbc_encrypt(plain.encode(), UNI_KEY, UNI_IV)).decode()

    def _app_params(self) -> dict:
        return {
            "cid": self.cfg.app_cid,
            "version": self.cfg.app_version,
            "city_id": self._city_id,
            "sc_distinct_id": self._user_id or str(self.cfg.member_id),
            "accessToken": self.cfg.access_token,
            "user_key": self.cfg.app_user_key or self.cfg.access_token,
            "trace_id": self._trace_id(),
        }

    @staticmethod
    def _app_parse(path: str, raw: str) -> object:
        """patientgate 的信封是 {"code":1,"data":"<SM4 密文>"}"""
        try:
            envelope = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ApiError(f"接口返回非 JSON {path}: {raw[:200]}") from exc
        if not isinstance(envelope, dict):
            raise ApiError(f"接口返回结构异常 {path}: {raw[:200]}")
        # 两种信封：{"result_code":1,"error_code":"200"} 与 {"code":1,"data":"<密文>"}
        ok = str(envelope.get("result_code", envelope.get("code"))) in {"1", "0"}
        if not ok:
            message = envelope.get("error_msg") or envelope.get("msg") or envelope.get("message") or raw[:200]
            raise ApiError(f"{path}: {message}", str(envelope.get("error_code") or envelope.get("code") or ""), envelope)
        data = envelope.get("data")
        if isinstance(data, str) and data:
            try:
                return json.loads(Client._unwrap(raw))
            except (ApiError, ValueError, json.JSONDecodeError):
                return data
        return data

    def app_order_check(self, payload: dict) -> object:
        """App 的号源校验接口，失败不占号，用来验证 token 是否仍然有效"""
        self._sync_session()
        self._ensure_auth()
        params = {**self._app_params(), "sch_id": payload.get("sch_id"), "detl_id": payload.get("detl_id"),
                  "doctor_id": payload.get("doctor_id"), "to_date": payload.get("to_date"),
                  "unit_id": payload.get("unit_id"), "dep_id": payload.get("dep_id"),
                  "mid": payload.get("mid"), "token": self.cfg.app_token}
        cipher = self._app_sm4(params)
        url = (
            f"{UNIGATE}/patientgate/guahao/v1/order/check?"
            + urllib.parse.urlencode({"cid": self.cfg.app_cid, "version": self.cfg.app_version,
                                      "secUniGetData": cipher})
        )
        return self._app_parse("/patientgate/guahao/v1/order/check",
                               self._send("/patientgate/guahao/v1/order/check", url))

    def app_submit_order(self, payload: dict) -> dict:
        self._sync_session()
        self._ensure_auth()
        url = (
            f"{UNIGATE}/patientgate/guahao/v1/order/submit?"
            + urllib.parse.urlencode({"cid": self.cfg.app_cid, "version": self.cfg.app_version,
                                      "user_key": self.cfg.app_user_key or self.cfg.access_token})
        )
        body = json.dumps(
            {"secUniPostData": base64.b64encode(
                sm4.cbc_encrypt(json.dumps(payload).encode(), UNI_KEY, UNI_IV)).decode()}
        ).encode()
        data = self._app_parse("/patientgate/guahao/v1/order/submit",
                               self._send("/patientgate/guahao/v1/order/submit", url, json_body=body))
        return data if isinstance(data, dict) else {"data": data}
