from urllib.parse import urlparse

from authlib.integrations.starlette_client import OAuth
from fastapi import Request

from app.core.settings import settings

oauth = OAuth()
oauth.register(
    name="google",
    client_id=settings.GOOGLE_CLIENT_ID,
    client_secret=settings.GOOGLE_CLIENT_SECRET.get_secret_value(),
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={
        "scope": "openid email profile",
        # Sign-in only: no Google API access after login, so no offline/refresh
        # token and no forced consent screen; returning users just pick an account.
        "prompt": "select_account",
    },
)


def get_oauth_redirect_uri(request: Request, name: str = "auth_callback") -> str:
    """
    Constructs a consistent HTTPS redirect URI for Google OAuth callbacks.
    Guarantees matching scheme and host across authorization redirects and direct token exchanges.
    """
    try:
        path = request.app.url_path_for(name)
    except Exception:
        path = "/auth/callback"

    # Production always uses the configured public URL, so the redirect URI
    # matches the one registered in Google Cloud exactly (no www/Host-header
    # variations) and cannot be influenced by request headers.
    if settings.ENV == "production":
        return f"{str(settings.BASE_URL).rstrip('/')}{path}"

    host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or request.url.netloc
    )
    base_url_str = str(settings.BASE_URL).rstrip("/")

    # If the app is accessed via a remote domain or BASE_URL is remote, use HTTPS
    if (
        ("localhost" in host or "127.0.0.1" in host)
        and "localhost" not in base_url_str
        and "127.0.0.1" not in base_url_str
    ):
        parsed = urlparse(base_url_str)
        if parsed.netloc:
            host = parsed.netloc

    scheme = (
        "https"
        if ("localhost" not in host and "127.0.0.1" not in host)
        else (request.headers.get("x-forwarded-proto") or request.url.scheme)
    )

    return f"{scheme}://{host}{path}"
