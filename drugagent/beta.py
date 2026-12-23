"""Invite-only, isolated pilot entrypoint for DrugAgent.

This module is deliberately separate from the normal self-hosted application.
It never receives or stores a model secret in source control.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import os
import re
from collections import defaultdict, deque
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from drugagent.api import create_app
from drugagent.config import Settings


def load_users(raw: str) -> dict[str, str]:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError("DRUGAGENT_BETA_USERS_JSON must be a JSON object") from None
    if not isinstance(value, dict) or not 1 <= len(value) <= 10:
        raise ValueError("Configure between 1 and 10 beta invite accounts")
    for name, password in value.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
            raise ValueError("Beta usernames must be simple ASCII identifiers")
        if not isinstance(password, str) or not 16 <= len(password) <= 256:
            raise ValueError("Beta passwords must contain at least 16 characters")
    return value


def _setting(name: str, default: int, lower: int, upper: int) -> int:
    result = int(os.environ.get(name, str(default)))
    if not lower <= result <= upper:
        raise ValueError(f"{name} must be in [{lower}, {upper}]")
    return result


async def _json(send, status: int, payload: dict, extra_headers=()):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"cache-control", b"no-store"),
            (b"x-content-type-options", b"nosniff"),
            *extra_headers,
        ],
    })
    await send({"type": "http.response.body", "body": body})


class PreviewGateway:
    """ASGI boundary: unique credentials, separated app instances, bounded pilot usage.

    Quotas are process-local. In particular, a free ephemeral host restart resets
    them. Set a hard spending limit at the upstream model provider as well.
    """

    def __init__(self, users, app_factory, *, per_user=3, total=30,
                 concurrent=1, api_requests_per_minute=120):
        self._users = dict(users)
        self._factory = app_factory
        self._apps = {}
        self._counts = defaultdict(int)
        self._total_count = 0
        self._active = 0
        self._per_user = per_user
        self._total = total
        self._concurrent = concurrent
        self._api_limit = api_requests_per_minute
        self._recent = defaultdict(deque)
        self._lock = asyncio.Lock()

    def _authorize(self, headers) -> str | None:
        auth = headers.get(b"authorization", b"")
        try:
            scheme, encoded = auth.split(b" ", 1)
            if scheme.lower() != b"basic":
                return None
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
            name, password = decoded.split(":", 1)
        except (ValueError, UnicodeError, binascii.Error):
            return None
        expected = self._users.get(name)
        if expected is None or not hmac.compare_digest(
            password.encode("utf-8"), expected.encode("utf-8")
        ):
            return None
        return name

    async def _lifetime(self, receive, send):
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                for app in self._apps.values():
                    container = getattr(getattr(app, "state", None), "container", None)
                    if container:
                        await container.aclose()
                await send({"type": "lifespan.shutdown.complete"})
                return

    @staticmethod
    def _cross_site(headers) -> bool:
        if headers.get(b"sec-fetch-site", b"").lower() == b"cross-site":
            return True
        origin = headers.get(b"origin", b"")
        if not origin:
            return False
        try:
            parsed = urlsplit(origin.decode("ascii"))
            return not (
                parsed.scheme in ("http", "https")
                and parsed.netloc.lower().encode("ascii") == headers.get(b"host", b"").lower()
            )
        except (UnicodeError, ValueError):
            return True

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self._lifetime(receive, send)
            return
        if scope["type"] != "http":
            return
        method = scope["method"].upper()
        path = scope["path"].rstrip("/") or "/"
        if method == "GET" and path == "/healthz":
            await _json(send, 200, {"status": "ok", "mode": "invite-only-preview"})
            return

        headers = dict(scope.get("headers", []))
        user = self._authorize(headers)
        if user is None:
            await _json(send, 401, {"detail": "Invitation credentials required"},
                        [(b"www-authenticate", b'Basic realm="DrugAgent beta", charset="UTF-8"')])
            return

        # Do not allow legacy GET analysis: state-changing calls must be POST.
        if method == "GET" and path == "/api/run":
            await _json(send, 405, {"detail": "Use POST /api/runs"})
            return
        if method in {"POST", "PUT", "PATCH", "DELETE"} and self._cross_site(headers):
            await _json(send, 403, {"detail": "Cross-site mutating request refused"})
            return
        if method == "POST":
            try:
                length = int(headers.get(b"content-length", b"0"))
            except ValueError:
                await _json(send, 400, {"detail": "Invalid content length"})
                return
            if length > 65536:
                await _json(send, 413, {"detail": "Beta request is too large"})
                return

        is_run = method == "POST" and path == "/api/runs"
        async with self._lock:
            if path.startswith("/api/"):
                now = monotonic()
                window = self._recent[user]
                while window and window[0] <= now - 60:
                    window.popleft()
                if len(window) >= self._api_limit:
                    await _json(send, 429, {"detail": "请稍后再试：体验版请求过于频繁"})
                    return
                window.append(now)
            if is_run:
                if self._counts[user] >= self._per_user or self._total_count >= self._total:
                    await _json(send, 429, {"detail": "当前内测分析次数已用完，请联系管理员"})
                    return
                if self._active >= self._concurrent:
                    await _json(send, 429, {"detail": "当前有分析正在运行，请稍后重试"})
                    return
                self._counts[user] += 1
                self._total_count += 1
                self._active += 1
            try:
                if user not in self._apps:
                    self._apps[user] = self._factory(user)
                selected = self._apps[user]
            except Exception:
                if is_run:
                    self._active -= 1
                raise
        try:
            await selected(scope, receive, send)
        finally:
            if is_run:
                async with self._lock:
                    self._active -= 1


def build_preview():
    settings = Settings.from_env()
    users = load_users(os.environ.get("DRUGAGENT_BETA_USERS_JSON", ""))
    root = Path(os.environ.get(
        "DRUGAGENT_BETA_STATE_DIR", str(settings.reports_dir.parent / "beta")
    ))
    root.mkdir(parents=True, exist_ok=True)

    def app_for_user(user: str):
        # Independent history, reports, and caches even if users use the same topic.
        workspace = root / hashlib.sha256(user.encode("utf-8")).hexdigest()
        reports = workspace / "reports"
        cache = workspace / "cache"
        reports.mkdir(parents=True, exist_ok=True)
        cache.mkdir(parents=True, exist_ok=True)
        user_settings = settings.model_copy(update={
            "reports_dir": reports,
            "cache_dir": cache,
            "history_db_path": workspace / "history.db",
            # BM25 local search avoids separately billed external embedding requests.
            "embedding": None,
        })
        return create_app(settings=user_settings)

    return PreviewGateway(
        users, app_for_user,
        per_user=_setting("DRUGAGENT_BETA_RUNS_PER_USER", 3, 1, 10),
        total=_setting("DRUGAGENT_BETA_TOTAL_RUNS", 30, 1, 100),
        concurrent=1,
    ), settings


def main():
    import uvicorn
    app, settings = build_preview()
    port = int(os.environ.get("PORT", str(settings.port)))
    uvicorn.run(app, host="0.0.0.0", port=port, lifespan="on",
                workers=1, access_log=False)


if __name__ == "__main__":
    main()
