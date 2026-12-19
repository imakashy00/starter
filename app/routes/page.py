from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from app.core.settings import settings
from app.core.templates import temp

page_router = APIRouter()


@page_router.get("/favicon.ico", include_in_schema=False)
def favicon_ico():
    return FileResponse("app/static/favicon.svg", media_type="image/svg+xml")


@page_router.get("/robots.txt", include_in_schema=False)
def robots_txt():
    base = settings.BASE_URL.rstrip("/")
    body = "\n".join(
        [
            "User-agent: *",
            "Allow: /",
            "Disallow: /auth",
            "Disallow: /logout",
            "Disallow: /account",
            "Disallow: /billing/",
            "Disallow: /webhook/",
            "",
            f"Sitemap: {base}/sitemap.xml",
            "",
        ]
    )
    return Response(body, media_type="text/plain")


@page_router.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml():
    base = settings.BASE_URL.rstrip("/")
    urls = "".join(
        f"<url><loc>{base}{path}</loc></url>"
        for path in ("/", "/privacy-policy", "/terms-of-service")
    )
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
    )
    return Response(body, media_type="application/xml")


@page_router.get("/terms", include_in_schema=False)
async def terms_redirect():
    return RedirectResponse(url="/terms-of-service", status_code=301)


@page_router.get("/privacy", include_in_schema=False)
async def privacy_redirect():
    return RedirectResponse(url="/privacy-policy", status_code=301)


@page_router.get("/privacy-policy", response_class=HTMLResponse)
async def privacy_policy(request: Request):
    return temp.TemplateResponse(request, "privacy_policy.html")


@page_router.get("/terms-of-service", response_class=HTMLResponse)
async def terms_of_service(request: Request):
    return temp.TemplateResponse(request, "terms_of_service.html")
