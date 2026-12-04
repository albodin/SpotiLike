"""Pairing browsers with a button press, and the sessions that result."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import secrets
import time
from collections.abc import Callable

from .config import Store

PAIRING_TTL = 60
COLLECT_TTL = 30
MAX_SESSIONS = 20
SESSION_IDLE_LIMIT = 180 * 24 * 3600
LAST_SEEN_WRITE_EVERY = 3600
TEMPORARY_SESSION_LIMIT = 3600


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class Pairing:
    """One request at a time, so a press can't approve a browser the presser didn't start."""

    def __init__(self, on_change: Callable[[], None] | None = None):
        self.on_change = on_change or (lambda: None)
        self._request: dict | None = None

    def _expire(self) -> None:
        r = self._request
        if r and time.monotonic() > r["expires"]:
            self._request = None
            self.on_change()

    def pending(self) -> bool:
        self._expire()
        return bool(self._request and not self._request["approved"])

    def start(self) -> str | None:
        """Returns the browser's secret, or None if another request is waiting."""
        if self.pending():
            return None
        token = secrets.token_urlsafe(32)
        self._request = {
            "hash": _hash(token),
            "expires": time.monotonic() + PAIRING_TTL,
            "approved": False,
        }
        self.on_change()
        with contextlib.suppress(RuntimeError):  # no event loop in some tests
            asyncio.get_running_loop().call_later(PAIRING_TTL + 0.1, self._expire)
        return token

    def approve(self) -> bool:
        if not self.pending():
            return False
        assert self._request is not None
        self._request["approved"] = True
        self._request["expires"] = time.monotonic() + COLLECT_TTL
        self.on_change()
        return True

    def _matches(self, token: str) -> bool:
        return bool(self._request and token and hmac.compare_digest(self._request["hash"], _hash(token)))

    def check(self, token: str) -> str:
        """'approved' (exactly once), 'waiting', or 'expired'."""
        self._expire()
        if not self._matches(token):
            return "expired"
        assert self._request is not None
        if self._request["approved"]:
            self._request = None
            return "approved"
        return "waiting"

    def cancel(self, token: str) -> None:
        if self._matches(token):
            self._request = None
            self.on_change()

    def seconds_left(self) -> int:
        self._expire()
        return int(self._request["expires"] - time.monotonic()) if self._request else 0


def describe_user_agent(ua: str) -> str:
    device = next(
        (name for key, name in (
            ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
            ("Macintosh", "Mac"), ("Windows", "Windows"), ("CrOS", "Chromebook"), ("Linux", "Linux"),
        ) if key in ua),
        "Unknown device",
    )
    browser = next(
        (name for key, name in (
            ("Edg/", "Edge"), ("Firefox/", "Firefox"), ("FxiOS", "Firefox"), ("CriOS", "Chrome"),
            ("Chrome/", "Chrome"), ("Safari/", "Safari"),
        ) if key in ua),
        "",
    )
    return f"{browser} on {device}" if browser else device


class Sessions:
    def __init__(self, store: Store):
        self.store = store
        self._sessions: dict[str, dict] = {
            sid: s
            for sid, s in store.load_sessions().items()
            if isinstance(s, dict) and isinstance(s.get("hash"), str)
        }
        self.drop_temporary()

    def _save(self) -> None:
        self.store.save_sessions(self._sessions)

    def _prune(self) -> None:
        now = time.time()
        for sid in [sid for sid, s in self._sessions.items() if now - s.get("last_seen", 0) > SESSION_IDLE_LIMIT]:
            del self._sessions[sid]
        while len(self._sessions) > MAX_SESSIONS:
            oldest = min(self._sessions, key=lambda sid: self._sessions[sid].get("last_seen", 0))
            del self._sessions[oldest]

    def create(self, label: str, temporary: bool = False) -> str:
        """Returns the cookie value.

        Temporary sessions come from the Wi-Fi setup hotspot, whose captive-portal
        browser discards cookies; they're dropped when the hotspot closes.
        """
        sid = secrets.token_hex(8)
        secret = secrets.token_urlsafe(32)
        now = time.time()
        self._sessions[sid] = {
            "hash": _hash(secret),
            "label": label[:80],
            "created": now,
            "last_seen": now,
            "temporary": temporary,
        }
        self._prune()
        self._save()
        return f"{sid}.{secret}"

    def verify(self, cookie: str | None) -> str | None:
        """Returns the session id if the cookie is valid."""
        if not cookie:
            return None
        sid, _, secret = cookie.partition(".")
        session = self._sessions.get(sid)
        if not session or not secret or not hmac.compare_digest(session["hash"], _hash(secret)):
            return None
        now = time.time()
        if now - session.get("last_seen", 0) > SESSION_IDLE_LIMIT:
            return None
        if session.get("temporary") and now - session.get("created", 0) > TEMPORARY_SESSION_LIMIT:
            return None
        if now - session.get("last_seen", 0) > LAST_SEEN_WRITE_EVERY:
            session["last_seen"] = now
            self._save()
        return sid

    def drop_temporary(self) -> None:
        temporary = [sid for sid, s in self._sessions.items() if s.get("temporary")]
        for sid in temporary:
            del self._sessions[sid]
        if temporary:
            self._save()

    def revoke(self, sid: str) -> bool:
        if self._sessions.pop(sid, None) is None:
            return False
        self._save()
        return True

    def list(self) -> list[dict]:
        return [
            {
                "id": sid,
                "label": s.get("label", ""),
                "created": s.get("created"),
                "last_seen": s.get("last_seen"),
                "temporary": bool(s.get("temporary")),
            }
            for sid, s in sorted(self._sessions.items(), key=lambda kv: -kv[1].get("last_seen", 0))
        ]
