"""Public, packaged Redlyn artwork and fonts. No user content is served here."""

import hashlib
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

router = APIRouter(tags=["branding"])
ASSETS = Path(__file__).with_name("assets")
# These stable URLs may be replaced in a future release: cache for a week, not forever.
CACHE_HEADERS = {"Cache-Control": "public, max-age=604800", "X-Content-Type-Options": "nosniff"}
ICON_LINKS = (
    '<link rel="icon" href="/favicon.ico" type="image/x-icon" sizes="32x32">'
    '<link rel="icon" href="/favicon.svg" type="image/svg+xml" sizes="any">'
    '<link rel="apple-touch-icon" href="/apple-touch-icon.png" sizes="180x180">'
    '<link rel="icon" href="/icon-512.png" type="image/png" sizes="512x512">'
    '<link rel="manifest" href="/site.webmanifest">'
)

# The connector pages' stylesheet, under the page's `style-src 'self'`. The version changes with its
# content, so a browser holding last week's copy (CACHE_HEADERS) gets the new look with the update.
_STYLESHEET_VERSION = hashlib.sha256((ASSETS / "connector.css").read_bytes()).hexdigest()[:12]
STYLESHEET_LINK = (
    f'<link rel="stylesheet" href="/assets/brand/connector.css?v={_STYLESHEET_VERSION}">'
)


def _file(name: str, media_type: str) -> FileResponse:
    return FileResponse(ASSETS / name, media_type=media_type, headers=CACHE_HEADERS)


@router.get("/favicon.ico", include_in_schema=False)
def favicon_ico() -> FileResponse:
    return _file("favicon.ico", "image/x-icon")


@router.get("/favicon.svg", include_in_schema=False)
def favicon_svg() -> FileResponse:
    return _file("favicon.svg", "image/svg+xml")


@router.get("/apple-touch-icon.png", include_in_schema=False)
def apple_touch_icon() -> FileResponse:
    return _file("apple-touch-icon.png", "image/png")


@router.get("/icon-512.png", include_in_schema=False)
def icon_512() -> FileResponse:
    return _file("icon-512.png", "image/png")


@router.get("/site.webmanifest", include_in_schema=False)
def manifest() -> FileResponse:
    return _file("site.webmanifest", "application/manifest+json")


_BRAND_FILES = {
    "connector.css": "text/css; charset=utf-8",
    "redlyn-wordmark.svg": "image/svg+xml",
    "redlyn-wordmark-white.svg": "image/svg+xml",
    "fonts/instrument-sans-latin.woff2": "font/woff2",
    "fonts/saira-latin.woff2": "font/woff2",
    "fonts/saira-condensed-latin.woff2": "font/woff2",
}


@router.get("/assets/brand/{name:path}", include_in_schema=False)
def brand_asset(name: str) -> FileResponse:
    # An exact allowlist, so neither traversal nor an added private file can expose anything.
    if name not in _BRAND_FILES:
        raise HTTPException(status_code=404)
    return _file(name, _BRAND_FILES[name])
