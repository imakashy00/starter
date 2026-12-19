from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.security import get_csrf_token
from app.core.settings import settings
from app.core.templates import temp
from app.models.user import User
from app.services.account import get_account_billing_data
from app.services.dependencies import current_user
from app.services.subscription import secret_value

account_router = APIRouter()


@account_router.get("/account", response_class=HTMLResponse)
async def handle_get_account_details(
    request: Request,
    user: Annotated[User, Depends(current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    if user is None:
        raise HTTPException(401, "Authentication required")
    token = get_csrf_token(request)
    billing = await get_account_billing_data(db=db, user=user)
    client_token = secret_value(settings.PADDLE_CLIENT_TOKEN)
    response = temp.TemplateResponse(
        request,
        "account.html",
        {
            "user": user,
            "page": "account",
            "csrf_token": token,
            "paddle_client_token": client_token,
            "paddle_environment": settings.PADDLE_ENVIRONMENT,
            "checkout_configured": bool(
                client_token and not client_token.endswith("_default")
            ),
            **billing,
        },
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response
