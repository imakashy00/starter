# auth/cookies.py
from fastapi import Response

from app.core.settings import settings


def _cookie_kwargs() -> dict:
    # Lax: sent on top-level navigation (incl. the OAuth return), never on
    # cross-site POSTs or iframes, which blocks most CSRF on its own.
    return {
        "httponly": True,
        "secure": settings.SECURE_COOKIES,
        "samesite": "lax",
        "path": "/",
    }


def set_auth_cookies(resp: Response, access: str, refresh: str):
    opts = _cookie_kwargs()
    resp.set_cookie(
        "access_token", access, max_age=int(settings.ACCESS_TTL.total_seconds()), **opts
    )
    resp.set_cookie(
        "refresh_token",
        refresh,
        max_age=int(settings.REFRESH_TTL.total_seconds()),
        **opts,
    )


def clear_auth_cookies(resp: Response):
    for name in ("access_token", "refresh_token"):
        resp.delete_cookie(name, path="/")
