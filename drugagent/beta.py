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
import secrets
from http.cookies import SimpleCookie, CookieError
from collections import defaultdict, deque
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit, parse_qs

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

_SESSION_COOKIE = "__Host-drugagent_session"
_SESSION_SECONDS = 28800
_LOGIN_MAX_BYTES = 4096
_LOGIN_NONCE_COOKIE = "__Host-drugagent_login_nonce"


async def _login_page(send, status=200, error=False):
    notice = '<p class="error" role="alert">账号或密码错误，请重试。</p>' if error else ""
    nonce = secrets.token_urlsafe(32)
    body = ("""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DrugAgent 内测登录</title>
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:#f1f5f9;color:#172b3a;font:16px system-ui,sans-serif;padding:24px}
main{width:min(100%,440px);background:white;border:1px solid #dbe5e9;border-radius:18px;padding:34px;box-shadow:0 10px 35px #183b4e12}
.brand{color:#167e78;font-size:14px;font-weight:700;letter-spacing:.08em}
h1{font-size:28px;margin:12px 0}p{color:#506675;line-height:1.6}label{display:block;font-weight:600;margin:18px 0 6px}
input{width:100%;font:inherit;padding:12px;border:1px solid #a9bdc8;border-radius:8px}
button{width:100%;font:inherit;font-weight:700;margin-top:24px;padding:12px;border:0;background:#167e78;color:white;border-radius:8px;cursor:pointer}
button:focus-visible,input:focus-visible{outline:3px solid #42b8aa;outline-offset:2px}.note{font-size:13px;margin-top:24px}.error{color:#b91c1c}
</style></head><body><main><div class="brand">DrugAgent · Research Preview</div>
<h1>欢迎体验 DrugAgent</h1><p>使用发放给你的专属内测账号登录。</p>
""" + notice + """
<form action="/beta/login" method="post">
<input type="hidden" name="nonce" value="__LOGIN_NONCE__">
<label for="name">用户名</label><input name="name" id="name" required autocomplete="username" maxlength="40">
<label for="password">邀请密码</label><input name="password" id="password" type="password" required autocomplete="current-password" maxlength="256">
<button type="submit">进入研究工作台</button></form>
<p class="note">科研用途，仅供邀测。不提供医疗建议；请勿输入个人健康资料或未公开研究数据。每个账号初始提供 3 次完整分析机会。</p>
</main></body></html>""").replace("__LOGIN_NONCE__", nonce).encode("utf-8")
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"text/html; charset=utf-8"),
        (b"cache-control", b"no-store"),
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"strict-origin-when-cross-origin"),
        (b"set-cookie", f"{_LOGIN_NONCE_COOKIE}={nonce}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=600".encode("ascii")),
        (b"content-security-policy", b"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"),
    ]})
    await send({"type": "http.response.body", "body": body})


async def _redirect(send, cookie, clear_login_cookie=False):
    await send({"type": "http.response.start", "status": 303, "headers": [
        (b"location", b"/"),
        *([(b"set-cookie", f"{_LOGIN_NONCE_COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0".encode("ascii"))] if clear_login_cookie else []),
        (b"set-cookie", cookie.encode("ascii")),
        (b"cache-control", b"no-store"),
    ]})
    await send({"type": "http.response.body", "body": b""})


class PreviewGateway:
    """ASGI boundary: unique credentials, separated app instances, bounded pilot usage.

    Quotas are process-local. In particular, a free ephemeral host restart resets
    them. Set a hard spending limit at the upstream model provider as well.
    """

    def __init__(self, users, app_factory, *, per_user=3, total=30,
                 concurrent=1, api_requests_per_minute=120, public_origin=None):
        self._users = dict(users)
        self._public_origin = public_origin.rstrip('/') if public_origin else None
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
        self._sessions = {}  # token -> (user, expiry); restart invalidates sessions
        self._login_recent = deque()

    def _valid_credentials(self, name: str, password: str) -> bool:
        expected = self._users.get(name)
        return expected is not None and hmac.compare_digest(
            password.encode("utf-8"), expected.encode("utf-8")
        )

    def _cookie_token(self, headers, cookie_name=_SESSION_COOKIE) -> str:
        try:
            cookie = SimpleCookie()
            cookie.load(headers.get(b"cookie", b"").decode("ascii"))
            item = cookie.get(cookie_name)
            return item.value if item else ""
        except (CookieError, UnicodeError, ValueError):
            return ""

    def _authorize(self, headers) -> str | None:
        token = self._cookie_token(headers)
        if token:
            session = self._sessions.get(token)
            if session and session[1] > monotonic():
                return session[0]
        # Retain explicit Basic authorization for non-browser clients; do not
        # send a WWW-Authenticate challenge that forces browser-native dialogs.
        auth = headers.get(b"authorization", b"")
        try:
            scheme, encoded = auth.split(b" ", 1)
            if scheme.lower() != b"basic":
                return None
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
            name, password = decoded.split(":", 1)
        except (ValueError, UnicodeError, binascii.Error):
            return None
        return name if self._valid_credentials(name, password) else None

    async def _login(self, headers, receive, send):
        # Browsers can send an opaque or empty Origin on form navigations.
        # A same-origin form nonce and Secure __Host- cookie are independently
        # required below. Explicitly foreign non-opaque origins stay blocked.
        origin = headers.get(b"origin", b"")
        if origin not in (b"", b"null") and self._cross_site(headers):
            await _json(send, 403, {"detail": "Cross-site login refused"})
            return
        if headers.get(b"content-type", b"").split(b";", 1)[0].strip() != b"application/x-www-form-urlencoded":
            await _json(send, 415, {"detail": "Use the sign-in form"})
            return
        async with self._lock:
            now = monotonic()
            while self._login_recent and self._login_recent[0] <= now - 60:
                self._login_recent.popleft()
            if len(self._login_recent) >= 60:
                await _json(send, 429, {"detail": "请稍后再试"})
                return
            self._login_recent.append(now)
        data = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            data.extend(message.get("body", b""))
            if len(data) > _LOGIN_MAX_BYTES:
                await _json(send, 413, {"detail": "Sign-in form too large"})
                return
            if not message.get("more_body", False):
                break
        try:
            fields = parse_qs(bytes(data).decode("utf-8"), strict_parsing=True, max_num_fields=3)
            name, = fields["name"]
            password, = fields["password"]
            nonce, = fields["nonce"]
        except (ValueError, KeyError, UnicodeError):
            await _login_page(send, 401, error=True)
            return
        expected_nonce = self._cookie_token(headers, _LOGIN_NONCE_COOKIE)
        if not expected_nonce or not hmac.compare_digest(nonce.encode("utf-8"), expected_nonce.encode("utf-8")):
            await _json(send, 403, {"detail": "Login form expired. Reopen the home page."})
            return
        if not self._valid_credentials(name, password):
            await _login_page(send, 401, error=True)
            return
        async with self._lock:
            now = monotonic()
            self._sessions = {key: value for key, value in self._sessions.items() if value[1] > now}
            # A bounded number of sessions per account prevents unbounded state.
            active = [key for key, value in self._sessions.items() if value[0] == name]
            for old in active[:-3]:
                self._sessions.pop(old, None)
            self._sessions.pop(self._cookie_token(headers), None)
            token = secrets.token_urlsafe(32)
            self._sessions[token] = (name, now + _SESSION_SECONDS)
        await _redirect(send, f"{_SESSION_COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age={_SESSION_SECONDS}", clear_login_cookie=True)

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

    def _cross_site(self, headers) -> bool:
        origin = headers.get(b"origin", b"")
        if origin:
            try:
                value = origin.decode("ascii")
                # The public origin is configured independently of the internal
                # Host header rewritten by the hosting proxy. Never trust a
                # client-supplied forwarded-host header.
                if self._public_origin:
                    return value != self._public_origin
                parsed = urlsplit(value)
                return not (
                    parsed.scheme in ("http", "https")
                    and parsed.netloc.lower().encode("ascii") == headers.get(b"host", b"").lower()
                )
            except (UnicodeError, ValueError):
                return True
        return headers.get(b"sec-fetch-site", b"").lower() == b"cross-site"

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
        if path == "/beta/login":
            if method == "GET":
                await _login_page(send)
            elif method == "POST":
                await self._login(headers, receive, send)
            else:
                await _json(send, 405, {"detail": "Method not allowed"})
            return
        if path == "/beta/logout" and method == "POST":
            if self._cross_site(headers):
                await _json(send, 403, {"detail": "Cross-site logout refused"})
                return
            async with self._lock:
                self._sessions.pop(self._cookie_token(headers), None)
            await _redirect(send, f"{_SESSION_COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0")
            return
        user = self._authorize(headers)
        if user is None:
            if method == "GET" and path == "/":
                await _login_page(send)
            else:
                await _json(send, 401, {"detail": "Invitation credentials required"})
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
        public_origin=os.environ.get('DRUGAGENT_BETA_ORIGIN') or os.environ.get('RENDER_EXTERNAL_URL'),
    ), settings


def main():
    import uvicorn
    app, settings = build_preview()
    port = int(os.environ.get("PORT", str(settings.port)))
    uvicorn.run(app, host="0.0.0.0", port=port, lifespan="on",
                workers=1, access_log=False)


if __name__ == "__main__":
    main()
