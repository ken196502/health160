from __future__ import annotations

from dataclasses import dataclass, field

from . import logger
from .client import ApiError, Client, LoginRequired
from .config import Config
from .slots import Slot, pick_slot, slots_from_schedule

@dataclass
class BookResult:
    status: str
    message: str
    pay_url: str = ""
    order_id: str = ""
    payload: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in {"success", "dry_run"}

def _member(client: Client, member_id: str) -> dict:
    try:
        for member in client.members():
            if str(member.get("member_id") or member.get("id")) == member_id:
                return member
    except (ApiError, LoginRequired):
        pass
    return {}

def _int(value: object, default: int = 0) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default

def build_payload(cfg: Config, slot: Slot, member_id: str, member: dict, confirm: dict) -> dict:
    sch_detl = confirm.get("sch_detl") if isinstance(confirm.get("sch_detl"), dict) else {}
    to_date = sch_detl.get("to_date") or confirm.get("to_date") or slot.date
    return {
        "mid": _int(member_id),
        "unit_id": _int(cfg.unit_id),
        "sch_id": sch_detl.get("sch_id") or slot.sch_id,
        "dep_id": _int(sch_detl.get("dep_id") or cfg.dep_id),
        "detl_id": sch_detl.get("detl_id") or slot.detl_id,
        "to_date": str(to_date)[:10],
        "doctor_id": _int(sch_detl.get("doctor_id") or slot.doctor_id),
        "disease_id": 0,
        "inte_code": member.get("inte_code") or "",
        "mobile": member.get("true_mobile") or member.get("mobile") or "",
        "is_today_guahao": 0,
        "is_buy_ping_equity": 0,
        "visit": _int(sch_detl.get("srcext_type")),
    }

def build_app_payload(cfg: Config, payload: dict, client: Client, member_id: str) -> dict:
    """在通用 payload 上补齐 App 通道（patientgate）要求的字段"""
    import time as _time

    return {
        **payload,
        "f_id": _int(client._user_id),
        "sc_distinct_id": _int(client._user_id),
        "mid": _int(member_id),
        "token": cfg.app_token,
        "user_key": cfg.app_user_key or cfg.access_token,
        "mobile": cfg.app_mobile or payload.get("mobile") or "",
        "inte_code": payload.get("inte_code") or "+86",
        "version": cfg.app_version,
        "device_id": cfg.app_device_id,
        "device_no": "iPad8,6",
        "manufacturer": "Apple",
        "system_version": "17.0",
        "network_type": 1,
        "network_operator": "unknown",
        "curpageid": "reginfo_confirm",
        "query_times": 1,
        "rand_str": "",
        "ticket": "",
        "service_environment": "",
        "idfa": "",
        "pushtime": int(_time.time() * 1000),
        "current_areaid": 8,
        "current_city": 5,
        "custom_city": 5,
        "custom_lat": 22.53710515779491,
        "custom_lng": 113.95357637475854,
        "gh_dep_id": 0,
        "yuyue_user_type": 0,
        "emergency_contact": "",
        "emergency_contactphone": "",
    }


def attempt(cfg: Config, client: Client, slot: Slot, mode: str = "") -> BookResult:
    mode = (mode or cfg.book_mode or "api").lower()
    if not client.is_logged_in():
        return BookResult("login_required", "登录态无效，请更新 HEALTH160_COOKIE / HEALTH160_ACCESS_TOKEN")

    chosen: Slot | None = None
    payload: dict = {}
    try:
        member_id = client.default_member_id()
        member = _member(client, member_id)

        schedule = client.doctor_schedule(slot.doctor_id)
        candidates = slots_from_schedule(schedule, slot.doctor_id, slot.doctor_name)
        chosen = next((s for s in candidates if slot.detl_id and s.detl_id == slot.detl_id), None)
        chosen = chosen or pick_slot(candidates, slot.date)
        if not chosen:
            return BookResult("no_slot", f"{slot.doctor_name} {slot.date} 未查到可约时段")

        confirm = client.confirm_sch_detl(chosen.sch_id, chosen.detl_id, chosen.doctor_id, member_id)
        if confirm.get("is_sch_detl_active") is False:
            # 服务端可能因号源刷新而标记失效，仍尝试提交，由最终结果决定
            logger.info(f"{chosen.describe()} 确认接口返回失效，继续尝试提交")

        payload = build_payload(cfg, chosen, member_id, member, confirm)
        if mode == "appapi":
            payload = build_app_payload(cfg, payload, client, member_id)
        if cfg.dry_run:
            if mode == "appapi":
                # 只做 App 的号源校验，不提交，用来验证 token 是否还有效
                check = client.app_order_check(payload)
                logger.info(f"[dry-run] App 校验结果: {str(check)[:400]}")
                return BookResult("dry_run", f"DRY_RUN，App 通道可下单 {chosen.describe()}", payload=payload)
            masked = {**payload, "mobile": "***"}
            logger.info(f"[dry-run] 下单参数: {masked}")
            return BookResult("dry_run", f"DRY_RUN，可下单 {chosen.describe()}", payload=payload)
    except LoginRequired as exc:
        return BookResult("login_required", str(exc))
    except ApiError as exc:
        return BookResult("failed", str(exc))

    try:
        data = client.app_submit_order(payload) if mode == "appapi" else client.submit_order(payload)
    except LoginRequired as exc:
        return BookResult("login_required", str(exc), payload=payload)
    except ApiError as exc:
        return BookResult("failed", str(exc), payload=payload)

    pay_url = str(data.get("url") or "")
    order_id = str(data.get("yuyue_id") or data.get("order_id") or "")
    if pay_url or order_id:
        where = chosen.describe() if chosen else slot.describe()
        return BookResult("success", f"挂号成功 {where}", pay_url, order_id, payload)
    state = data.get("state")
    message = str(data.get("msg") or "下单失败（原因未知）")
    return BookResult("failed", f"下单失败 state={state} {message}", payload=payload)
