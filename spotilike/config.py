"""Settings and secrets, stored as private JSON files in the state directory."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# Must match a Redirect URI registered on the Spotify app.
DEFAULT_REDIRECT_URI = "http://127.0.0.1:9000"

CLIENT_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
ACTIONS = ("like", "next", "previous", "playpause", "none")
DEFAULT_GESTURES = {"press": "like", "double": "next", "triple": "previous", "hold": "playpause"}
TAP_WINDOW_MS = (150, 1000)
HOLD_MS = (400, 3000)  # below the 5 s Wi-Fi setup hold
PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i


def default_state_dir() -> Path:
    env = os.environ.get("STATE_DIRECTORY")
    if env:
        return Path(env.split(":")[0])
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "spotilike"


def generate_password() -> str:
    chars = "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(12))
    return "-".join(chars[i : i + 4] for i in range(0, 12, 4))


def _clamped_int(value: Any, default: int, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return max(low, min(high, value))


def valid_redirect_uri(uri: str) -> bool:
    return bool(
        re.match(r"^https://[^\s/?#]+(/[^\s?#]*)?$", uri)
        or re.match(r"^http://(127\.0\.0\.1|\[::1\])(:\d{1,5})?(/[^\s?#]*)?$", uri)
    )


@dataclass
class Settings:
    client_id: str = ""
    redirect_uri: str = DEFAULT_REDIRECT_URI
    brightness: int = 80
    serial_port: str = ""  # empty: auto-detect
    hotspot_password: str = ""
    gestures: dict = field(default_factory=lambda: dict(DEFAULT_GESTURES))
    tap_window_ms: int = 350
    hold_ms: int = 1000

    def cleaned(self) -> Settings:
        s = Settings(**asdict(self))
        if not isinstance(s.client_id, str) or not CLIENT_ID_RE.match(s.client_id):
            s.client_id = ""
        if not isinstance(s.redirect_uri, str) or not valid_redirect_uri(s.redirect_uri):
            s.redirect_uri = DEFAULT_REDIRECT_URI
        s.brightness = _clamped_int(s.brightness, 80, 8, 255)
        gestures = s.gestures if isinstance(s.gestures, dict) else {}
        s.gestures = {g: gestures[g] if gestures.get(g) in ACTIONS else a for g, a in DEFAULT_GESTURES.items()}
        s.tap_window_ms = _clamped_int(s.tap_window_ms, 350, *TAP_WINDOW_MS)
        s.hold_ms = _clamped_int(s.hold_ms, 1000, *HOLD_MS)
        if not isinstance(s.serial_port, str):
            s.serial_port = ""
        if not isinstance(s.hotspot_password, str) or not 8 <= len(s.hotspot_password) <= 63:
            s.hotspot_password = ""
        return s


def write_private(path: Path, data: Any) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # created 0600
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    # fsync the directory so the rename survives a power cut
    with contextlib.suppress(OSError):
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning("Ignoring unreadable %s: %s", path.name, e)
        return None


class Store:
    def __init__(self, directory: Path):
        self.dir = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)
        self.settings = self._load_settings()

    def _load_settings(self) -> Settings:
        raw = read_json(self.dir / "settings.json")
        known = {f.name for f in fields(Settings)}
        values = {k: v for k, v in raw.items() if k in known} if isinstance(raw, dict) else {}
        settings = Settings(**values).cleaned()
        if not settings.hotspot_password:
            settings.hotspot_password = generate_password()
        if asdict(settings) != values:
            self.settings = settings
            self.save_settings()
        return settings

    def save_settings(self) -> None:
        write_private(self.dir / "settings.json", asdict(self.settings))

    def load_token(self) -> dict | None:
        token = read_json(self.dir / "token.json")
        return token if isinstance(token, dict) else None

    def save_token(self, token: dict | None) -> None:
        path = self.dir / "token.json"
        if token is None:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
        else:
            write_private(path, token)

    def load_last_device(self) -> str | None:
        state = read_json(self.dir / "playback.json")
        device = state.get("device_id") if isinstance(state, dict) else None
        return device if isinstance(device, str) and device else None

    def save_last_device(self, device_id: str) -> None:
        write_private(self.dir / "playback.json", {"device_id": device_id})

    def load_sessions(self) -> dict:
        sessions = read_json(self.dir / "sessions.json")
        return sessions if isinstance(sessions, dict) else {}

    def save_sessions(self, sessions: dict) -> None:
        write_private(self.dir / "sessions.json", sessions)
