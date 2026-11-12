from __future__ import annotations

import os
import shutil
import sys

from .config import COLOR_CODES, PACKAGE_ROOT, Config, install_root


def tag(cfg: Config, env=None) -> str:
    cur = cfg.current(env)
    r, g, b = COLOR_CODES.get(cur["color"], COLOR_CODES["magenta"])
    return f"\x1b[1m\x1b[38;2;{r};{g};{b}m[{cur['name']}]\x1b[0m"


def _drain_stdin() -> None:
    try:
        if not sys.stdin.isatty():
            sys.stdin.read()
    except (OSError, ValueError, AttributeError):
        pass


def dashboard_script():
    for root in (PACKAGE_ROOT, install_root()):
        script = root / "statusline" / "dashboard.js"
        if script.is_file():
            return script
    return None


def run(cfg: Config, mode: str) -> int:
    if mode == "full":
        node, script = shutil.which("node"), dashboard_script()
        if node and script:
            sys.stdout.flush()
            os.execv(node, [node, str(script)])
    _drain_stdin()
    print(tag(cfg))
    return 0
