from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import RedirectResponse, Response
from loguru import logger as log
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.htmx import is_htmx
from app.core.security import csrf_protect
from app.models.user import User
from app.schemas.error import AuthenticationError, TokenGenerationError
from app.schemas.user import RegisterUser
from app.services.auth import decode
from app.services.blacklist import revoke
from app.services.cookies import clear_auth_cookies, set_auth_cookies
from app.services.dependencies import (
    _exchange_google_token,
    _issue_and_store_tokens,
    _validate_userinfo,
    current_user,
)
from app.services.email_service import send_welcome_email
from app.services.oauth import get_oauth_redirect_uri, oauth
from app.services.user import register_user

auth_router = APIRouter(tags=["auth"])


def _redirect(request: Request, url: str) -> Response:
    """htmx can't follow redirects to another origin; tell it to navigate instead."""
    if is_htmx(request):
        return Response(status_code=200, headers={"HX-Redirect": url})
    return RedirectResponse(url=url, status_code=303)


@auth_router.post("/auth", dependencies=[Depends(csrf_protect)])
async def login(request: Request):
    redirect_uri = get_oauth_redirect_uri(request, "auth_callback")
    response = await oauth.google.authorize_redirect(request, redirect_uri)
    # Keep Authlib's session/state, but let the browser itself navigate to Google.
    return _redirect(request, response.headers["location"])


@auth_router.get("/auth/callback")
async def auth_callback(
    request: Request,
    background: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    # 1. Token exchange and user info validation
    try:
        token = await _exchange_google_token(request)
        user_data = _validate_userinfo(token)
    except AuthenticationError:
        return RedirectResponse(url="/?error=signin", status_code=303)

    # 2. Find or create the user (and their trial subscription)
    try:
        user_id, created = await register_user(
            userinfo=RegisterUser(**user_data), db=db
        )
    except SQLAlchemyError:
        log.critical("Database error during sign-in", exc_info=True)
        return RedirectResponse(url="/?error=signin", status_code=303)

    # 3. Issue and store tokens
    try:
        access_token, refresh_token = await _issue_and_store_tokens(
            db, user_id=user_id, email=user_data["email"]
        )
    except TokenGenerationError:
        return RedirectResponse(url="/?error=signin", status_code=303)

    if created:
        background.add_task(send_welcome_email, user_data["email"], user_data["name"])

    resp = RedirectResponse(url="/", status_code=303)
    set_auth_cookies(resp, access_token, refresh_token)
    return resp


@auth_router.post("/logout", dependencies=[Depends(csrf_protect)])
async def logout(
    request: Request,
    user: Annotated[User | None, Depends(current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    resp = _redirect(request, "/")
    if user is not None:
        # Best effort: revoke the access and refresh tokens if present.
        for name in ("access_token", "refresh_token"):
            token = request.cookies.get(name)
            if not token:
                continue
            try:
                payload = decode(token)
            except Exception:
                continue
            await revoke(
                db,
                payload["jti"],
                payload["exp"],
                user.id,
                user.email,
                delete_refresh_whitelist=payload.get("type") == "refresh",
            )
    clear_auth_cookies(resp)
    return resp
