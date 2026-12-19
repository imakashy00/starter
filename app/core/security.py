"""CSRF protection and security headers.

CSRF: every session gets a random token (stored in the signed session cookie,
exposed to templates as `csrf_token` and in `<meta name="csrf-token">`).
State-changing routes depend on `csrf_protect`, which accepts the token from
the `X-CSRF-Token` header (htmx/fetch; see static/js/app.js) or a
`csrf_token` form field (plain HTML forms), and also rejects cross-site
requests by Origin / Sec-Fetch-Site.
"""

from __future__ import annotations

import secrets
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.settings import settings

CSRF_SESSION_KEY = "csrf_token"

# Pages with per-user content: never cached by browsers or proxies.
PRIVATE_PATHS = ("/", "/account", "/billing")

_CSP = "; ".join(
    [
        "default-src 'self'",
        # Paddle.js (checkout overlay) is the only third-party script.
        "script-src 'self' https://cdn.paddle.com https://public.profitwell.com",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: https://lh3.googleusercontent.com https://*.paddle.com",
        "font-src 'self' data:",
        "connect-src 'self' https://*.paddle.com https://public.profitwell.com",
        "frame-src https://*.paddle.com",
        "form-action 'self' https://accounts.google.com",
        "frame-ancestors 'none'",
        "base-uri 'self'",
        "object-src 'none'",
    ]
)


def get_csrf_token(request: Request) -> str:
    session = request.scope.get("session")
    if session is None:
        return ""
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = session[CSRF_SESSION_KEY] = secrets.token_urlsafe(32)
    return token


def _same_origin(request: Request) -> bool:
    if request.headers.get("sec-fetch-site") == "cross-site":
        return False
    origin = request.headers.get("origin")
    if not origin:
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return (parsed.scheme, parsed.netloc) == (request.url.scheme, request.url.netloc)


async def csrf_protect(request: Request) -> None:
    """FastAPI dependency for every state-changing, cookie-authenticated route."""
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    expected = request.scope.get("session", {}).get(CSRF_SESSION_KEY, "")
    supplied = request.headers.get("x-csrf-token", "")
    if not supplied:
        content_type = request.headers.get("content-type", "")
        if content_type.startswith(
            ("application/x-www-form-urlencoded", "multipart/form-data")
        ):
            form = await request.form()
            value = form.get("csrf_token")
            supplied = value if isinstance(value, str) else ""
    if (
        not expected
        or not supplied
        or not secrets.compare_digest(supplied.encode(), expected.encode())
        or not _same_origin(request)
    ):
        raise HTTPException(403, "Security check failed. Reload the page and try again.")


class SecurityHeadersMiddleware:
    """Adds security headers to every response and `no-store` to private pages.

    Install *inside* SessionMiddleware so the CSRF token can be created before
    templates render.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        path: str = scope["path"]
        if "session" in scope:
            get_csrf_token(Request(scope))
        private = path in PRIVATE_PATHS or path.startswith(PRIVATE_PATHS[1:])
        is_static = path.startswith("/static/")

        async def send_with_headers(message: Message):
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if not (private and k.lower() == b"cache-control")
                ]
                headers += [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"strict-origin-when-cross-origin"),
                    (
                        b"permissions-policy",
                        b"camera=(), microphone=(), geolocation=(), payment=(self)",
                    ),
                ]
                if settings.SECURE_COOKIES:
                    headers.append(
                        (b"strict-transport-security", b"max-age=31536000; includeSubDomains")
                    )
                if settings.CSP_ENABLED and not is_static:
                    headers.append((b"content-security-policy", _CSP.encode()))
                if private:
                    headers.append((b"cache-control", b"private, no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
