from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path

from .config import Config

@dataclass(frozen=True)
class Session:
    cookie: str = ""
    access_token: str = ""
    member_id: str = ""
    updated_at: float = 0.0

    @property
    def age(self) -> float:
        return max(0.0, time.time() - self.updated_at) if self.updated_at else float("inf")

def load_session(path: Path) -> Session | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not payload.get("cookie"):
        return None
    return Session(
        cookie=str(payload.get("cookie") or ""),
        access_token=str(payload.get("access_token") or ""),
        member_id=str(payload.get("member_id") or ""),
        updated_at=float(payload.get("updated_at") or 0),
    )

def save_session(path: Path, cookie: str, access_token: str = "", member_id: str = "") -> Session:
    session = Session(cookie=cookie, access_token=access_token, member_id=member_id, updated_at=time.time())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(session.__dict__, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return session

def apply_session(cfg: Config, session: Session) -> Config:
    return replace(
        cfg,
        cookie=session.cookie or cfg.cookie,
        access_token=session.access_token or cfg.access_token,
        member_id=session.member_id or cfg.member_id,
    )
