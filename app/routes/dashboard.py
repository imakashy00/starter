from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.templates import temp
from app.models.user import User
from app.services.account import get_subscription_state_for_user
from app.services.dependencies import current_user

dash_router = APIRouter()


@dash_router.get("/", response_class=HTMLResponse)
async def home(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User | None, Depends(current_user)] = None,
):
    """Signed out: the landing page. Signed in: the dashboard."""
    if not user:
        return temp.TemplateResponse(
            request,
            "index.html",
            {"signin_error": request.query_params.get("error") == "signin"},
        )
    billing = await get_subscription_state_for_user(db, user)
    return temp.TemplateResponse(
        request, "dashboard.html", {"user": user, "page": "dashboard", **billing}
    )
