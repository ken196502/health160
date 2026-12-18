from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        values[key] = value
    return values

def load_env(explicit: str | None = None) -> Path | None:
    candidates = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    if os.environ.get("HEALTH160_ENV_FILE"):
        candidates.append(Path(os.environ["HEALTH160_ENV_FILE"]).expanduser())
    candidates += [Path.cwd() / ".env", PROJECT_ROOT / ".env"]

    for path in candidates:
        if path.is_file():
            for key, value in _parse_env_file(path).items():
                os.environ.setdefault(key, value)
            return path
    return None

def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()

def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是整数，当前为 {raw!r}") from exc

def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "y", "on"}

@dataclass(frozen=True)
class Doctor:
    doctor_id: str
    name: str

    def page_url(self, unit_id: str, dep_id: str) -> str:
        return (
            "https://weixin.91160.com/h5/register/doctor/detail.html"
            f"?unit_id={unit_id}&dep_id={dep_id}&doc_id={self.doctor_id}&type=guahao"
        )

def parse_doctors(raw: str) -> tuple[Doctor, ...]:
    doctors: list[Doctor] = []
    for item in raw.replace("，", ",").split(","):
        item = item.strip()
        if not item:
            continue
        doctor_id, _, name = item.partition(":")
        doctor_id = doctor_id.strip()
        if not doctor_id.isdigit():
            raise ValueError(f"HEALTH160_DOCTORS 中的医生 ID 非法: {item!r}")
        doctors.append(Doctor(doctor_id=doctor_id, name=name.strip() or f"医生{doctor_id}"))
    return tuple(doctors)

@dataclass(frozen=True)
class Config:
    unit_id: str = field(default_factory=lambda: _env("HEALTH160_UNIT_ID"))
    dep_id: str = field(default_factory=lambda: _env("HEALTH160_DEP_ID"))
    unit_name: str = field(default_factory=lambda: _env("HEALTH160_UNIT_NAME"))
    dep_name: str = field(default_factory=lambda: _env("HEALTH160_DEP_NAME"))
    doctors: tuple[Doctor, ...] = field(default_factory=lambda: parse_doctors(_env("HEALTH160_DOCTORS")))

    days: int = field(default_factory=lambda: _env_int("HEALTH160_DAYS", 7))
    interval: int = field(default_factory=lambda: _env_int("HEALTH160_INTERVAL", 300))
    jitter: int = field(default_factory=lambda: _env_int("HEALTH160_JITTER", 15))
    wanted_dates: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            d.strip() for d in _env("HEALTH160_WANTED_DATES").replace("，", ",").split(",") if d.strip()
        )
    )
    schedule_retry: int = field(default_factory=lambda: _env_int("HEALTH160_SCHEDULE_RETRY", 3))
    # 每隔多久推送一次监控总结（秒），0 表示关闭
    summary_interval: int = field(default_factory=lambda: _env_int("HEALTH160_SUMMARY_INTERVAL", 86400))

    cookie: str = field(default_factory=lambda: _env("HEALTH160_COOKIE"))
    access_token: str = field(default_factory=lambda: _env("HEALTH160_ACCESS_TOKEN"))
    cid: str = field(default_factory=lambda: _env("HEALTH160_CID", "16"))
    member_id: str = field(default_factory=lambda: _env("HEALTH160_MEMBER_ID"))

    # App 通道（patientgate）直连下单用：从 App 抓包得到，会过期。
    # 现状（已验证）：直连提交会报「验证失败，请刷新预约页面重新提交订单!」。
    # 根因不是 csrf 缺失——用 CDP 打开真实 H5 确认页，页面自身请求 confirm_sch_detl
    # 也只返回 is_sch_detl_active=false、csrf_token 为空，前端随即提示「排班号源已过期」；
    # app_token 是渠道标识（base64 => "24_fouson@290_IOS"），并非 csrf。
    # 更可能是 App 的 order/check 预锁缺失（真正的 check 在 patientgate，需活的
    # NYKJSHADOW_v2 会话，约 2 小时过期）。生产下单请继续用 HEALTH160_BOOK_MODE=app。
    app_token: str = field(default_factory=lambda: _env("HEALTH160_APP_TOKEN"))
    app_user_key: str = field(default_factory=lambda: _env("HEALTH160_APP_USER_KEY"))
    app_mid: str = field(default_factory=lambda: _env("HEALTH160_APP_MID"))
    app_mobile: str = field(default_factory=lambda: _env("HEALTH160_APP_MOBILE"))
    app_cid: str = field(default_factory=lambda: _env("HEALTH160_APP_CID") or "24")
    app_version: str = field(default_factory=lambda: _env("HEALTH160_APP_VERSION") or "7.9.2.3")
    app_device_id: str = field(
        default_factory=lambda: _env("HEALTH160_APP_DEVICE_ID") or "550334a624ad436eaef0bba2db015022"
    )

    auto_book: bool = field(default_factory=lambda: _env_bool("HEALTH160_AUTO_BOOK", False))
    dry_run: bool = field(default_factory=lambda: _env_bool("HEALTH160_DRY_RUN", True))
    book_mode: str = field(default_factory=lambda: (_env("HEALTH160_BOOK_MODE") or "api").lower())
    max_book_attempts: int = field(default_factory=lambda: _env_int("HEALTH160_MAX_BOOK_ATTEMPTS", 2))

    notify_webhook: str = field(default_factory=lambda: _env("HEALTH160_NOTIFY_WEBHOOK"))
    feishu_webhook: str = field(default_factory=lambda: _env("HEALTH160_FEISHU_WEBHOOK"))
    feishu_secret: str = field(default_factory=lambda: _env("HEALTH160_FEISHU_SECRET"))
    feishu_app_id: str = field(default_factory=lambda: _env("HEALTH160_FEISHU_APP_ID"))
    feishu_app_secret: str = field(default_factory=lambda: _env("HEALTH160_FEISHU_APP_SECRET"))
    feishu_receive_id: str = field(default_factory=lambda: _env("HEALTH160_FEISHU_RECEIVE_ID"))
    feishu_receive_id_type: str = field(
        default_factory=lambda: _env("HEALTH160_FEISHU_RECEIVE_ID_TYPE") or "chat_id"
    )
    open_on_alert: bool = field(default_factory=lambda: _env_bool("HEALTH160_OPEN_ON_ALERT", False))
    state_dir: Path = field(
        default_factory=lambda: Path(_env("HEALTH160_STATE_DIR") or PROJECT_ROOT / ".health160").expanduser()
    )

    @property
    def state_file(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def log_file(self) -> Path:
        return Path(_env("HEALTH160_LOG_FILE") or self.state_dir / "health160.log").expanduser()

    @property
    def session_file(self) -> Path:
        raw = _env("HEALTH160_SESSION_FILE")
        return Path(raw).expanduser() if raw else self.state_dir / "session.json"

    def doctor(self, doctor_id: str) -> Doctor | None:
        return next((d for d in self.doctors if d.doctor_id == str(doctor_id)), None)

    def validate(self) -> None:
        missing = [
            name
            for name, value in (
                ("HEALTH160_UNIT_ID", self.unit_id),
                ("HEALTH160_DEP_ID", self.dep_id),
                ("HEALTH160_DOCTORS", self.doctors),
            )
            if not value
        ]
        if missing:
            raise ValueError("缺少环境变量: " + ", ".join(missing) + "（参考 .env.example）")

    def title(self) -> str:
        parts = [p for p in (self.unit_name, self.dep_name) if p]
        return " · ".join(parts) if parts else f"unit_id={self.unit_id} dep_id={self.dep_id}"
