from __future__ import annotations

import os
import re
from pathlib import Path

from .util import die, read_json, write_json

FALLBACK_DEFAULT = "default"
COLORS = ("green", "magenta", "orange", "blue", "cyan", "yellow", "red")
COLOR_CODES = {
    "green": (80, 200, 120), "magenta": (220, 110, 230), "orange": (245, 150, 70), "blue": (120, 170, 255),
    "cyan": (80, 210, 220), "yellow": (235, 190, 60), "red": (240, 85, 85),
}
ROTATION_DEFAULTS = {"threshold_pct": 100, "poll_seconds": 15, "resume_margin_seconds": 60,
                     "error_cooldown_seconds": 900}
ROTATION_MIN = {"threshold_pct": 0, "poll_seconds": 1, "resume_margin_seconds": 0, "error_cooldown_seconds": 0}
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
PACKAGE_ROOT = Path(__file__).resolve().parents[2]


def home() -> Path:
    return Path(os.environ.get("HOME") or os.path.expanduser("~"))


def _xdg(var: str, *fallback: str) -> Path:
    raw = os.environ.get(var)
    return Path(raw) if raw and os.path.isabs(raw) else home().joinpath(*fallback)


def config_path() -> Path:
    raw = os.environ.get("CLAUDE_PROFILES_CONFIG")
    return Path(raw).expanduser() if raw else _xdg("XDG_CONFIG_HOME", ".config") / "claude-profiles" / "config.json"


def state_dir() -> Path:
    raw = os.environ.get("CLAUDE_PROFILES_STATE")
    return Path(raw).expanduser() if raw else _xdg("XDG_STATE_HOME", ".local", "state") / "claude-profiles"


def install_root() -> Path:
    return _xdg("XDG_DATA_HOME", ".local", "share") / "claude-profiles"


def default_bin_dir() -> Path:
    return home() / ".local" / "bin"


def bin_dir() -> Path:
    raw = os.environ.get("CLAUDE_PROFILE_BIN_DIR")
    if not raw:
        try:
            data = read_json(config_path())
            raw = data.get("bin_dir") if isinstance(data, dict) else None
        except (OSError, ValueError):
            raw = None
    return Path(raw).expanduser() if raw and isinstance(raw, str) else default_bin_dir()


def _absolute(path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def record_bin_dir(path) -> None:
    target = _absolute(path)
    p = config_path()
    try:
        data = read_json(p)
    except FileNotFoundError:
        data = {}
    if not isinstance(data, dict):
        return
    if target == default_bin_dir():
        if "bin_dir" not in data:
            return
        del data["bin_dir"]
    else:
        data["bin_dir"] = str(target)
    write_json(p, data)


def launcher() -> Path:
    return bin_dir() / "claude-profile-launch"


def command_path(name: str) -> Path:
    return bin_dir() / f"{name}-claude"


def self_command() -> Path:
    linked = bin_dir() / "claude-profile"
    if os.path.lexists(linked):
        return linked
    return PACKAGE_ROOT / "bin" / "claude-profile"


def default_base_dir() -> Path:
    return home() / ".claude"


def real(p) -> str:
    return os.path.realpath(os.path.expanduser(str(p)))


def check_name(name: str) -> None:
    if not NAME_RE.match(name or ""):
        die(f"bad profile name {name!r}: use lowercase letters, digits and '-', starting with a letter")


class Config:
    def __init__(self, data: dict | None = None, exists: bool = False):
        data = data if isinstance(data, dict) else {}
        self.exists = exists
        self.initialized = exists and "default_profile" in data
        self.data = data
        data["version"] = 1
        data.setdefault("default_profile", FALLBACK_DEFAULT)
        data.setdefault("base_dir", str(default_base_dir()))
        if not isinstance(data.get("profiles"), dict):
            data["profiles"] = {}
        shared = data.get("shared") if isinstance(data.get("shared"), dict) else {}
        shared.setdefault("extra", [])
        shared.setdefault("exclude", [])
        data["shared"] = shared
        data.setdefault("statusline", {"locale": None, "warn_pct": 60, "crit_pct": 85})
        default = data["profiles"].get(self.default)
        if not isinstance(default, dict):
            default = {"color": "green"}
            data["profiles"][self.default] = default
        default["config_dir"] = data["base_dir"]
        default.setdefault("color", "green")

    @property
    def default(self) -> str:
        return self.data["default_profile"]

    @property
    def base_dir(self) -> Path:
        return Path(self.data["base_dir"]).expanduser()

    @property
    def profiles(self) -> dict:
        return self.data["profiles"]

    def others(self) -> list[str]:
        return sorted(n for n, e in self.profiles.items()
                      if n != self.default and isinstance(e, dict) and e.get("config_dir"))

    def known(self, name: str) -> bool:
        return name == self.default or name in self.others()

    def profile_dir(self, name: str) -> Path | None:
        if name == self.default:
            return self.base_dir
        entry = self.profiles.get(name)
        if not isinstance(entry, dict) or not entry.get("config_dir"):
            return None
        return Path(entry["config_dir"]).expanduser()

    def launch_dir(self, name: str) -> Path | None:
        if name == self.default:
            return None if real(self.base_dir) == real(default_base_dir()) else self.base_dir
        return self.profile_dir(name)

    def herdr_agent(self) -> str | None:
        switch = self.data.get("switch")
        raw = switch.get("herdr_agent") if isinstance(switch, dict) else None
        return str(Path(raw).expanduser()) if isinstance(raw, str) and raw else None

    @property
    def rotation(self) -> dict:
        raw = self.data.get("rotation")
        raw = raw if isinstance(raw, dict) else {}
        out = {}
        for key, default in ROTATION_DEFAULTS.items():
            value = raw.get(key)
            if key == "threshold_pct":
                ok = isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= 100
            else:
                ok = isinstance(value, int) and not isinstance(value, bool) and value >= ROTATION_MIN[key]
            out[key] = value if ok else default
        return out

    def color_of(self, name: str) -> str:
        entry = self.profiles.get(name)
        if isinstance(entry, dict) and entry.get("color") in COLORS:
            return entry["color"]
        return "green" if name == self.default else "magenta"

    def current(self, env=None) -> dict:
        env = os.environ if env is None else env
        raw = env.get("CLAUDE_CONFIG_DIR")
        cur = real(raw) if raw else real(self.base_dir)
        if not raw or cur == real(self.base_dir):
            return {"name": self.default, "color": self.color_of(self.default), "config_dir": str(self.base_dir)}
        for name in self.others():
            if real(self.profiles[name]["config_dir"]) == cur:
                return {"name": name, "color": self.color_of(name), "config_dir": self.profiles[name]["config_dir"]}
        base = os.path.basename(cur.rstrip("/"))
        name = base[len(".claude-"):] if base.startswith(".claude-") else base
        return {"name": name, "color": "magenta", "config_dir": cur}

    def save(self) -> None:
        write_json(config_path(), self.data)
        self.exists = True
        self.initialized = True


def load() -> Config:
    path = config_path()
    try:
        return Config(read_json(path), True)
    except FileNotFoundError:
        return Config(None, False)
    except (OSError, ValueError) as e:
        die(f"cannot read {path}: {e}")
