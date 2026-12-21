from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Callable


class CliError(Exception):
    def __init__(self, msg: str, code: int = 1):
        super().__init__(msg)
        self.code = code


def warn(msg: str) -> None:
    print(f"claude-profile: {msg}", file=sys.stderr)


def die(msg: str, code: int = 1):
    raise CliError(msg, code)


def stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def atomic_write(path: Path, data: str | bytes, mode: int = 0o644,
                 unchanged: Callable[[], bool] | None = None) -> bool:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode("utf-8") if isinstance(data, str) else data)
        os.chmod(tmp, mode)
        if unchanged is not None and not unchanged():
            os.unlink(tmp)
            return False
        os.replace(tmp, path)
        return True
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json(path: Path, data, mode: int = 0o644) -> None:
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", mode)


def read_json(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def same_link(dst: Path, src: Path) -> bool:
    try:
        return os.path.islink(dst) and os.path.realpath(dst) == os.path.realpath(src)
    except OSError:
        return False
