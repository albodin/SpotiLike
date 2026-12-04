"""Minimal async Spotify Web API client with PKCE login.

Saving uses /me/library: the /me/tracks save/remove/contains endpoints were
removed for development-mode apps in 2026.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp

from .config import Store

log = logging.getLogger(__name__)

CONTROL_SCOPE = "user-modify-playback-state"
STATE_SCOPE = "user-read-playback-state"
SCOPES = f"user-read-currently-playing user-library-read user-library-modify {CONTROL_SCOPE} {STATE_SCOPE}"
LOGIN_TTL = 15 * 60


class SpotifyError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class AuthRequired(SpotifyError):
    pass


class RateLimited(SpotifyError):
    def __init__(self, retry_after: float):
        super().__init__(f"Spotify rate limit; retry in {retry_after:.0f}s", 429)
        self.retry_after = retry_after


@dataclass
class Playback:
    is_playing: bool
    uri: str | None  # None when it can't be liked (ad, local file, podcast)
    name: str
    artists: str
    progress_ms: int
    duration_ms: int
    device_id: str | None = None  # the active device; None if unknown or none is active

    @property
    def remaining(self) -> float:
        return max(0.0, (self.duration_ms - self.progress_ms) / 1000)


@dataclass
class PendingLogin:
    state: str
    verifier: str
    client_id: str
    redirect_uri: str
    expires: float


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _short(text: str, limit: int = 200) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


class Spotify:
    accounts_url = "https://accounts.spotify.com"
    api_url = "https://api.spotify.com/v1"

    def __init__(self, session: aiohttp.ClientSession, store: Store):
        self.session = session
        self.store = store
        self.token = store.load_token()
        self.pending: PendingLogin | None = None
        self._completed_state: str | None = None
        self._refresh_lock = asyncio.Lock()

    @property
    def logged_in(self) -> bool:
        return bool(self.token and self.token.get("refresh_token"))

    @property
    def can_control(self) -> bool:
        """False for logins made before playback control needed its own permissions."""
        return self._has_scope(CONTROL_SCOPE) and self._has_scope(STATE_SCOPE)

    def _has_scope(self, scope: str) -> bool:
        return self.logged_in and scope in self.token.get("scope", "").split()

    def start_login(self, redirect_uri: str | None = None) -> str:
        s = self.store.settings
        if not s.client_id:
            raise SpotifyError("Add your Spotify app's Client ID first.")
        redirect_uri = redirect_uri or s.redirect_uri
        self.pending = PendingLogin(
            state=secrets.token_urlsafe(24),
            verifier=secrets.token_urlsafe(64),
            client_id=s.client_id,
            redirect_uri=redirect_uri,
            expires=time.monotonic() + LOGIN_TTL,
        )
        query = urlencode(
            {
                "client_id": s.client_id,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "scope": SCOPES,
                "state": self.pending.state,
                "code_challenge_method": "S256",
                "code_challenge": _challenge(self.pending.verifier),
            }
        )
        return f"{self.accounts_url}/authorize?{query}"

    async def finish_login(self, callback_url: str) -> None:
        params = parse_qs(urlsplit(callback_url.strip()).query)
        code = params.get("code", [""])[0]
        state = params.get("state", [""])[0]
        completed = self._completed_state
        if self.logged_in and completed and state and hmac.compare_digest(state, completed):
            return  # callback page reloaded after a successful login
        pending = self.pending
        if pending is None or time.monotonic() > pending.expires:
            raise SpotifyError("That login has expired. Start again.")
        if "error" in params:
            raise SpotifyError(f"Spotify said: {params['error'][0]}")
        if not code or not state:
            raise SpotifyError(
                "That doesn't look like the right address. Copy the whole address "
                "of the page you landed on (it starts with http://127.0.0.1)."
            )
        if not hmac.compare_digest(state, pending.state):
            raise SpotifyError("That address is from a different login attempt. Start again.")
        token = await self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": pending.redirect_uri,
                "client_id": pending.client_id,
                "code_verifier": pending.verifier,
            }
        )
        granted = set(token.get("scope", "").split())
        missing = set(SCOPES.split()) - granted
        if missing:
            raise SpotifyError(f"Spotify didn't grant: {', '.join(sorted(missing))}")
        self.pending = None
        self._completed_state = pending.state
        self._store_token(token, pending.client_id, previous_refresh=None)
        log.info("Spotify connected")

    def logout(self) -> None:
        self.token = None
        self.pending = None
        self._completed_state = None
        self.store.save_token(None)
        log.info("Spotify disconnected")

    def _store_token(self, token: dict, client_id: str, previous_refresh: str | None) -> None:
        self.token = {
            "access_token": token["access_token"],
            # PKCE refresh tokens rotate, but Spotify may omit the new one
            "refresh_token": token.get("refresh_token") or previous_refresh,
            "expires_at": time.time() + int(token.get("expires_in", 3600)) - 60,
            "client_id": client_id,
            "scope": token.get("scope", ""),
        }
        self.store.save_token(self.token)

    async def _token_request(self, form: dict) -> dict:
        try:
            async with self.session.post(f"{self.accounts_url}/api/token", data=form) as r:
                body = await r.json(content_type=None)
                if r.status == 200 and isinstance(body, dict) and "access_token" in body:
                    return body
                error = body.get("error", "") if isinstance(body, dict) else ""
                detail = body.get("error_description", "") if isinstance(body, dict) else ""
                if error == "invalid_grant" and form["grant_type"] == "refresh_token":
                    raise AuthRequired("Spotify login expired or was revoked")
                raise SpotifyError(
                    f"Spotify login failed: {error or r.status} {detail}".strip(), r.status
                )
        except (TimeoutError, aiohttp.ClientError, ValueError) as e:
            raise SpotifyError(f"Can't reach Spotify: {e.__class__.__name__}") from e

    async def _access_token(self) -> str:
        if not self.logged_in:
            raise AuthRequired("Spotify isn't connected")
        assert self.token is not None
        if time.time() < self.token.get("expires_at", 0):
            return self.token["access_token"]
        async with self._refresh_lock:
            token = self.token
            if token is None:
                raise AuthRequired("Spotify isn't connected")
            if time.time() < token.get("expires_at", 0):  # refreshed while we waited
                return token["access_token"]
            try:
                fresh = await self._token_request(
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": token["refresh_token"],
                        "client_id": token["client_id"],
                    }
                )
            except AuthRequired:
                self.logout()
                raise
            self._store_token(fresh, token["client_id"], token["refresh_token"])
            return self.token["access_token"]

    async def _request(
        self, method: str, path: str, params: dict | None = None, body: dict | None = None, retry: bool = True
    ):
        access = await self._access_token()
        try:
            async with self.session.request(
                method,
                self.api_url + path,
                params=params,
                json=body,
                headers={"Authorization": f"Bearer {access}"},
            ) as r:
                if r.status == 401 and retry and self.token:
                    self.token["expires_at"] = 0  # force a refresh, then retry once
                    return await self._request(method, path, params, body, retry=False)
                if r.status == 429:
                    try:
                        retry_after = float(r.headers.get("Retry-After", "30"))
                    except ValueError:
                        retry_after = 30.0
                    raise RateLimited(retry_after)
                if r.status == 204:
                    return None
                if r.status >= 400:
                    text = await r.text()
                    if r.status == 403 and "PREMIUM_REQUIRED" in text:
                        raise SpotifyError("That needs Spotify Premium.", 403)
                    if r.status == 404 and "NO_ACTIVE_DEVICE" in text:
                        raise SpotifyError("No Spotify device is active. Start playing in the Spotify app first.", 404)
                    if r.status == 403:
                        raise SpotifyError(
                            "Spotify refused (403). In development mode the app owner needs "
                            "Premium and this account must be added under User Management "
                            f"in the Spotify developer dashboard. ({_short(text, 120)})",
                            403,
                        )
                    raise SpotifyError(f"Spotify {method} {path}: HTTP {r.status} {_short(text)}", r.status)
                if method != "GET":
                    return None  # commands' replies carry nothing we use, and aren't always JSON
                text = await r.text()
                return json.loads(text) if text.strip() else None
        except ValueError as e:
            raise SpotifyError(f"Spotify sent a response we couldn't read: {e}") from e
        except (TimeoutError, aiohttp.ClientError) as e:
            raise SpotifyError(f"Can't reach Spotify: {e.__class__.__name__}") from e

    async def currently_playing(self) -> Playback | None:
        path = "/me/player" if self._has_scope(STATE_SCOPE) else "/me/player/currently-playing"
        data = await self._request("GET", path)
        if not isinstance(data, dict):
            return None
        item = data.get("item") or {}
        likeable = item.get("type") == "track" and not item.get("is_local") and item.get("uri")
        return Playback(
            is_playing=bool(data.get("is_playing")),
            uri=item.get("uri") if likeable else None,
            name=item.get("name") or ("Advertisement" if data.get("currently_playing_type") == "ad" else ""),
            artists=", ".join(a.get("name", "") for a in item.get("artists") or []),
            progress_ms=int(data.get("progress_ms") or 0),
            duration_ms=int(item.get("duration_ms") or 0),
            device_id=(data.get("device") or {}).get("id"),
        )

    async def is_saved(self, uri: str) -> bool:
        data = await self._request("GET", "/me/library/contains", {"uris": uri})
        return bool(isinstance(data, list) and data and data[0])

    async def save(self, uri: str) -> None:
        await self._request("PUT", "/me/library", {"uris": uri})

    async def remove(self, uri: str) -> None:
        await self._request("DELETE", "/me/library", {"uris": uri})

    async def devices(self) -> list[str]:
        data = await self._request("GET", "/me/player/devices")
        devices = data.get("devices", []) if isinstance(data, dict) else []
        return [d["id"] for d in devices if isinstance(d, dict) and d.get("id")]

    async def skip_next(self, device_id: str | None = None) -> None:
        await self._request("POST", "/me/player/next", _device(device_id))

    async def skip_previous(self, device_id: str | None = None) -> None:
        await self._request("POST", "/me/player/previous", _device(device_id))

    async def pause(self) -> None:
        await self._request("PUT", "/me/player/pause")

    async def resume(self, device_id: str | None = None) -> None:
        """With a device_id, resume there even if Spotify no longer counts it as active."""
        if device_id:
            await self._request("PUT", "/me/player", body={"device_ids": [device_id], "play": True})
        else:
            await self._request("PUT", "/me/player/play")


def _device(device_id: str | None) -> dict | None:
    return {"device_id": device_id} if device_id else None
