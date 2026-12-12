from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from health160.login import _access_token, cookie_header

COOKIES = [
    {"domain": ".91160.com", "name": "user_key", "value": "abc123"},
    {"domain": "wechatgate.91160.com", "name": "user_id", "value": "999"},
    {"domain": ".example.com", "name": "other", "value": "x"},
]

def test_cookie_header_filters_domain() -> None:
    assert cookie_header(COOKIES) == "user_key=abc123; user_id=999"
    assert _access_token(COOKIES) == "abc123"

if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
