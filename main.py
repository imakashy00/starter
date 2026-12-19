import asyncio
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.middleware.sessions import SessionMiddleware

from app.core.db import AsyncSessionLocal, engine
from app.core.logger import setup_logger
from app.core.middlewares.exception_handlers import register_exception_handlers
from app.core.middlewares.middleware import register_middlewares
from app.core.middlewares.rate_limit import cleanup_expired_buckets, rate_limit
from app.core.security import SecurityHeadersMiddleware
from app.core.settings import settings
from app.routes.account import account_router
from app.routes.auth import auth_router
from app.routes.dashboard import dash_router
from app.routes.page import page_router
from app.routes.resend_email import email_router
from app.routes.subscription import user_router
from app.services.blacklist import cleanup_expired

log = setup_logger()


async def _cleanup_loop():
    """Hourly: delete expired auth tokens and stale rate-limit buckets."""
    while True:
        try:
            async with AsyncSessionLocal() as db:
                tokens_deleted = await cleanup_expired(db)
                buckets_deleted = await cleanup_expired_buckets(db)
            if tokens_deleted or buckets_deleted:
                log.info(
                    f"Cleanup: removed {tokens_deleted} expired auth_tokens, "
                    f"{buckets_deleted} stale rate_limit_buckets."
                )
        except Exception as e:
            log.warning(f"Cleanup task skipped or failed: {e}")
        await asyncio.sleep(settings.CLEANUP_INTERVAL_SECONDS)


async def verify_database() -> bool:
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        log.info("Database connection OK.")
        return True
    except Exception as exc:
        log.error("Database check failed ({}). Is DATABASE_URL right?", type(exc).__name__)
        if settings.ENV != "development":
            raise
        return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info(f"Starting {settings.APP_NAME} ({settings.ENV})")
    tasks = []
    if await verify_database():
        tasks.append(asyncio.create_task(_cleanup_loop()))
    try:
        yield
    finally:
        log.info("Shutting down...")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await engine.dispose()


is_prod = settings.ENV == "production"

app = FastAPI(
    lifespan=lifespan,
    title=settings.APP_NAME,
    docs_url=None if is_prod else "/docs",
    redoc_url=None if is_prod else "/redoc",
    openapi_url=None if is_prod else "/openapi.json",
    debug=not is_prod,
    dependencies=[
        Depends(rate_limit(limit=settings.RATE_LIMIT_PER_MINUTE, per_user=True))
    ],
)

register_exception_handlers(app)

# Order matters: middleware added later runs earlier. SessionMiddleware must
# wrap SecurityHeadersMiddleware so the CSRF token can live in the session.
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.SESSION_SECRET.get_secret_value(),
    https_only=settings.SECURE_COOKIES,
    same_site="lax",
)

app.include_router(auth_router)
app.include_router(page_router)
app.include_router(dash_router)
app.include_router(account_router)
app.include_router(user_router)
app.include_router(email_router)
app.mount("/static", StaticFiles(directory="app/static"), name="static")

# Auth (JWT cookie) + request logging middlewares
register_middlewares(app)


@app.get("/health", include_in_schema=False)
async def health_check() -> Response:
    return Response(status_code=200, content="OK")
