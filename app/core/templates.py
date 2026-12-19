from datetime import UTC, datetime

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.core.security import get_csrf_token
from app.core.settings import settings
from app.models.user import TRIAL_DAYS


def strftime_filter(value, fmt="%B %d, %Y"):
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        value = datetime.fromtimestamp(value, tz=UTC)
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.strftime(fmt)


def _globals(request: Request) -> dict:
    return {"csrf_token": get_csrf_token(request)}


temp = Jinja2Templates(directory="app/templates", context_processors=[_globals])

temp.env.filters["strftime"] = strftime_filter
temp.env.globals.update(
    app_name=settings.APP_NAME,
    support_email=settings.SUPPORT_EMAIL,
    base_url=settings.BASE_URL.rstrip("/"),
    plan_name=settings.PLAN_NAME,
    price_monthly=settings.PRICE_MONTHLY_LABEL,
    price_yearly=settings.PRICE_YEARLY_LABEL,
    trial_days=TRIAL_DAYS,
    current_year=datetime.now(UTC).year,
)
