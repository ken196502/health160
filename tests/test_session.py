from __future__ import annotations

import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from health160.client import Client
from health160.config import Config
from health160.session import Session, apply_session, load_session, save_session

def _cfg() -> Config:
    return replace(Config(), state_dir=Path(tempfile.mkdtemp()))

def test_save_and_load() -> None:
    cfg = _cfg()
    save_session(cfg.session_file, "user_key=aaa", "aaa", "123")
    loaded = load_session(cfg.session_file)
    assert loaded and loaded.cookie == "user_key=aaa" and loaded.member_id == "123"
    assert (cfg.session_file.stat().st_mode & 0o777) == 0o600

def test_apply_session_overrides_env() -> None:
    cfg = replace(_cfg(), cookie="user_key=env", member_id="1")
    merged = apply_session(cfg, Session(cookie="user_key=file", access_token="file", member_id="2"))
    assert merged.cookie == "user_key=file" and merged.member_id == "2"

def test_client_hot_reload() -> None:
    cfg = _cfg()
    client = Client(cfg)
    assert client.cfg.cookie == ""

    save_session(cfg.session_file, "user_key=first")
    client._sync_session()
    assert client.cfg.cookie == "user_key=first"

    save_session(cfg.session_file, "user_key=second", "second", "9")
    client._sync_session()
    assert client.cfg.cookie == "user_key=second" and client.cfg.access_token == "second"

if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
