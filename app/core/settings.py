from datetime import timedelta
from typing import Literal

from pydantic import PostgresDsn, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration comes from environment variables (or `.env` locally).

    Every value has a safe development default. In production the validator at
    the bottom refuses to boot while any secret still has its placeholder value.
    """

    # ---- App ---------------------------------------------------------------
    ENV: Literal["development", "production"] = "development"
    APP_NAME: str = "Starter"
    # Public URL, no trailing slash. Production must use https://.
    BASE_URL: str = "http://localhost:8000"
    # Public contact address shown on the site, legal pages and emails, and
    # the inbox the inbound support webhook listens for.
    SUPPORT_EMAIL: str = "support@example.com"
    # Where inbound support mail is forwarded (your personal/team inbox).
    # Leave empty to only log inbound support mail.
    SUPPORT_FORWARD_TO: str = ""

    CLEANUP_INTERVAL_SECONDS: int = 3600

    # ---- Secrets -----------------------------------------------------------
    SESSION_SECRET: SecretStr = SecretStr("default-session-secret-key-at-least-32-chars!")

    # ---- Database ----------------------------------------------------------
    DATABASE_URL: PostgresDsn | str = (
        "postgresql+asyncpg://postgres:postgres@localhost:5432/starter"
    )
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 5

    # ---- JWT ---------------------------------------------------------------
    JWT_ALGO: str = "HS256"
    JWT_SECRET: SecretStr = SecretStr("default-jwt-secret-key-at-least-32-chars-long!")
    # Access token: 1 week. Logout still works immediately, because every
    # request checks the token against the revocation list (auth_tokens).
    ACCESS_TTL_MIN: int = 60 * 24 * 7
    # Refresh token: 15 days. Users stay signed in while they visit at least
    # once every 15 days (each refresh issues a new pair).
    REFRESH_TTL_MIN: int = 60 * 24 * 15

    # ---- Google OAuth ------------------------------------------------------
    GOOGLE_CLIENT_ID: str = "google_client_id_default"
    GOOGLE_CLIENT_SECRET: SecretStr = SecretStr("google_client_secret_default")

    # ---- Paddle (one plan, billed monthly or yearly) -----------------------
    PADDLE_ENVIRONMENT: Literal["sandbox", "production"] = "sandbox"
    PADDLE_BASE_URL: str = "https://sandbox-api.paddle.com"
    PADDLE_API_KEY: SecretStr = SecretStr("paddle_api_key_default")
    PADDLE_WEBHOOK_SECRET: SecretStr = SecretStr("paddle_webhook_secret_default")
    PADDLE_CLIENT_TOKEN: SecretStr = SecretStr("paddle_client_token_default")
    PADDLE_PRICE_ID_MONTHLY: str = "pri_monthly_default"
    PADDLE_PRICE_ID_YEARLY: str = "pri_yearly_default"
    # Display only. Paddle checkout always shows the real, localised price.
    PLAN_NAME: str = "Premium"
    PRICE_MONTHLY_LABEL: str = "$19"
    PRICE_YEARLY_LABEL: str = "$199"

    # ---- Email (Resend) ----------------------------------------------------
    RESEND_API_KEY: SecretStr = SecretStr("resend_api_key_default")
    # Signing secret of the Resend inbound webhook ("whsec_..."). Inbound
    # webhooks are rejected until it is set.
    RESEND_WEBHOOK_SECRET: SecretStr = SecretStr("")
    FROM_EMAIL: str = "hello@example.com"
    FROM_NAME: str = "Starter"

    # ---- Rate limiting -----------------------------------------------------
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_PER_MINUTE: int = 100

    # ---- Security headers --------------------------------------------------
    CSP_ENABLED: bool = True

    @property
    def SECURE_COOKIES(self) -> bool:
        return str(self.BASE_URL).startswith("https://")

    @property
    def ACCESS_TTL(self) -> timedelta:
        return timedelta(minutes=self.ACCESS_TTL_MIN)

    @property
    def REFRESH_TTL(self) -> timedelta:
        return timedelta(minutes=self.REFRESH_TTL_MIN)

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", case_sensitive=False, extra="ignore"
    )

    @model_validator(mode="after")
    def require_production_secrets(self) -> "Settings":
        if self.ENV != "production":
            return self

        def placeholder(value: str | SecretStr) -> bool:
            raw = value.get_secret_value() if isinstance(value, SecretStr) else value
            return not raw or raw.startswith("default-") or raw.endswith("_default")

        insecure = {
            "SESSION_SECRET": placeholder(self.SESSION_SECRET),
            "JWT_SECRET": placeholder(self.JWT_SECRET),
            "GOOGLE_CLIENT_ID": placeholder(self.GOOGLE_CLIENT_ID),
            "GOOGLE_CLIENT_SECRET": placeholder(self.GOOGLE_CLIENT_SECRET),
            "PADDLE_WEBHOOK_SECRET": placeholder(self.PADDLE_WEBHOOK_SECRET),
            "BASE_URL (must be https://)": not self.SECURE_COOKIES,
        }
        missing = [name for name, invalid in insecure.items() if invalid]
        if missing:
            raise ValueError(
                "Production requires real values for: " + ", ".join(missing)
            )
        return self


settings = Settings()  # type: ignore
