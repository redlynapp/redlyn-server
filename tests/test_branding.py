"""Public assets, self-contained HTML, and the consent form's security contract."""

from __future__ import annotations

import hashlib
import json
import re
from html import escape
from html.parser import HTMLParser

import pytest
from connector_helpers import authorize_params, pkce, register, submit

from redlyn.branding import ASSETS
from redlyn.emailer import pages as email_pages
from redlyn.oauth import pages


@pytest.mark.parametrize(
    "route,source,content_type",
    [
        ("/favicon.ico", "favicon.ico", "image/x-icon"),
        ("/favicon.svg", "favicon.svg", "image/svg+xml"),
        ("/apple-touch-icon.png", "apple-touch-icon.png", "image/png"),
        ("/icon-512.png", "icon-512.png", "image/png"),
    ],
)
def test_root_icons_are_public_exact_brand_bytes(client, route, source, content_type):
    response = client.get(route)
    assert response.status_code == 200
    assert response.headers["content-type"] == content_type
    assert response.headers["cache-control"] == "public, max-age=604800"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.content == (ASSETS / source).read_bytes()


def test_manifest_is_public_and_its_icons_resolve(client):
    response = client.get("/site.webmanifest")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/manifest+json"
    assert response.headers["cache-control"] == "public, max-age=604800"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.json()["name"] == "Redlyn"
    for icon in response.json()["icons"]:
        assert client.get("/" + icon["src"]).headers["content-type"] == icon["type"]


@pytest.mark.parametrize("filename", ["redlyn-wordmark.svg", "redlyn-wordmark-white.svg"])
def test_wordmarks_are_exact_brand_bytes(client, filename):
    response = client.get("/assets/brand/" + filename)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/svg+xml"
    assert response.headers["cache-control"] == "public, max-age=604800"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.content == (ASSETS / filename).read_bytes()


@pytest.mark.parametrize("family", ["instrument-sans", "saira", "saira-condensed"])
def test_fonts_are_public_packaged_woff2_with_recorded_checksums(client, family):
    filename = f"{family}-latin.woff2"
    response = client.get("/assets/brand/fonts/" + filename)
    assert response.status_code == 200
    assert response.headers["content-type"] == "font/woff2"
    assert response.headers["cache-control"] == "public, max-age=604800"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.content.startswith(b"wOF2")
    assert response.content == (ASSETS / "fonts" / filename).read_bytes()
    sources = json.loads((ASSETS / "fonts" / "sources.json").read_text())
    assert hashlib.sha256(response.content).hexdigest() == sources[filename]["sha256"]
    for license_path in (ASSETS / "fonts").glob("*-OFL.txt"):
        assert "SIL OPEN FONT LICENSE Version 1.1" in license_path.read_text()


@pytest.mark.parametrize(
    "path",
    ["missing.svg", "fonts/sources.json", "fonts/README.md", "%2e%2e/%2e%2e/core/config.py"],
)
def test_asset_route_only_serves_allowlisted_public_files(client, path):
    assert client.get("/assets/brand/" + path).status_code == 404


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def elements(self, tag):
        return [attrs for name, attrs in self.tags if name == tag]


def assert_icons(html):
    links = Page(html).elements("link")
    assert {"rel": "icon", "href": "/favicon.svg", "type": "image/svg+xml", "sizes": "any"} in links
    assert any(link.get("href") == "/favicon.ico" for link in links)
    assert any(link.get("href") == "/icon-512.png" for link in links)
    assert any(link.get("rel") == "apple-touch-icon" for link in links)
    assert any(link.get("rel") == "manifest" for link in links)


def assert_strict_page(response, form_action):
    assert response.headers["content-type"].startswith("text/html")
    csp = response.headers["content-security-policy"]
    assert "style-src 'self'" in csp and "sha256-" not in csp
    # No inline styles at all, so a proxy's `style-src 'self'` leaves the look alone.
    assert "<style" not in response.text and " style=" not in response.text
    links = Page(response.text).elements("link")
    assert any(
        link.get("rel") == "stylesheet"
        and link.get("href", "").startswith("/assets/brand/connector.css")
        for link in links
    )
    for directive in (
        "default-src 'none'",
        "script-src 'none'",
        "font-src 'self'",
        "img-src 'self'",
        "manifest-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        f"form-action {form_action}",
    ):
        assert directive in csp
    assert "unsafe-inline" not in csp and "data:" not in csp
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    page = Page(response.text)
    assert not page.elements("script")
    assert {"name": "robots", "content": "noindex"} in page.elements("meta")
    assert all(not key.startswith("on") for _, attrs in page.tags for key in attrs)
    assert_icons(response.text)


def test_authorize_states_keep_strict_csp_and_public_assets(client):
    params = authorize_params(register(client)["client_id"], pkce()[1])
    signin = client.get("/oauth/authorize", params=params)
    assert signin.status_code == 200
    assert_strict_page(signin, "'self' https://claude.ai")
    retry = submit(client, params, email='"><img src=x onerror=alert(1)>@example.com')
    assert retry.status_code == 401
    assert_strict_page(retry, "'self' https://claude.ai")
    assert "<img src=x" not in retry.text
    assert "&quot;&gt;&lt;img" in retry.text
    failure = client.get("/oauth/authorize")
    assert failure.status_code == 400
    assert_strict_page(failure, "'none'")
    assert not Page(failure.text).elements("form")
    # Every referenced resource resolves on this server, with no external dependencies.
    page = Page(signin.text)
    urls = [tag["href"] for tag in page.elements("link")]
    urls += [tag["src"] for tag in page.elements("img")]
    urls += [tag["srcset"] for tag in page.elements("source")]
    urls += re.findall(r'url\("([^"]+)"\)', signin.text)
    for url in urls:
        assert url.startswith("/") and not url.startswith("//")
        assert client.get(url).status_code == 200


@pytest.mark.parametrize("email", ["", "alex@example.com", '"><script>alert("x")</script>'])
def test_form_preserves_fields_order_escaping_and_autofocus(email):
    hostile = '"><img src=x onerror=alert("x")>&'
    hidden = authorize_params("sample", "challenge", state=hostile)
    html = pages.authorize_page(
        client_name=hostile,
        redirect_host=hostile,
        server_host=hostile,
        hidden=hidden,
        loopback=True,
        email=email,
        error=hostile,
    )
    assert escape(hostile) in html
    assert hostile not in html
    assert "This app runs on your own computer" in html
    page = Page(html)
    assert page.elements("form") == [
        {"method": "post", "action": "authorize", "autocomplete": "on"}
    ]
    inputs = page.elements("input")
    assert inputs[: len(hidden)] == [
        {"type": "hidden", "name": key, "value": value} for key, value in hidden.items()
    ]
    assert [i["name"] for i in inputs] == [*hidden, "email", "password"]
    fields = {i["name"]: i for i in inputs}
    assert fields["email"]["value"] == email
    assert fields["email"]["autocomplete"] == "username"
    assert fields["password"]["autocomplete"] == "current-password"
    assert "value" not in fields["password"]
    assert "required" in fields["email"] and "required" in fields["password"]
    # After a failed sign-in the cursor waits in the field to fix; a first visit opens at the
    # top (autofocus would scroll a phone straight past what the app is asking for).
    assert [i["name"] for i in inputs if "autofocus" in i] == ["password" if email else "email"]
    first = Page(
        pages.authorize_page(
            client_name="Claude",
            redirect_host="claude.ai",
            server_host="redlyn.example.com",
            hidden=hidden,
            loopback=False,
            email=email,
        )
    )
    assert not [i for i in first.elements("input") if "autofocus" in i]
    assert [b["value"] for b in page.elements("button")] == ["allow", "deny"]
    assert "formnovalidate" in page.elements("button")[1]
    assert {label["for"] for label in page.elements("label")} == {"email", "password"}


def test_error_and_confirmation_functions_escape_messages_and_addresses():
    hostile = '<script>alert("x")</script>'
    for html in (
        pages.error_page(hostile),
        email_pages.confirmed(hostile),
        email_pages.confirm_page(hostile),
        email_pages.confirm_failed(),
    ):
        assert hostile not in html
        assert not Page(html).elements("script")
        assert_icons(html)
    assert escape(hostile) in pages.error_page(hostile)
    assert escape(hostile) in email_pages.confirmed(hostile)


@pytest.mark.parametrize("path", ["/api/docs", "/docs/oauth2-redirect", "/email/confirm"])
def test_all_other_html_routes_have_brand_icons(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert_icons(response.text)
    if path == "/email/confirm":
        assert_strict_page(response, "'self'")
        assert_strict_page(client.post(path, data={"token": "invalid"}), "'self'")


def test_the_connector_stylesheet_is_served_with_the_app_and_keeps_the_look(client):
    href = next(
        link["href"]
        for link in Page(client.get("/oauth/authorize").text).elements("link")
        if link.get("rel") == "stylesheet"
    )
    response = client.get(href)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")
    assert response.headers["x-content-type-options"] == "nosniff"
    css = response.text
    for piece in ("--red:#C41E16", "button.allow", "prefers-color-scheme:dark", ".mark-tile"):
        assert piece in css
    # The fonts resolve next to the stylesheet, on the app's own origin.
    for font in re.findall(r'url\("([^"]+)"\)', css):
        assert client.get("/assets/brand/" + font).status_code == 200
    assert "http" not in css
