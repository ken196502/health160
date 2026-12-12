from __future__ import annotations

import time
from pathlib import Path

_log_file: Path | None = None

def setup(path: Path | None) -> None:
    global _log_file
    _log_file = path
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)

def info(message: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {message}"
    print(line, flush=True)
    if not _log_file:
        return
    try:
        with open(_log_file, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass
