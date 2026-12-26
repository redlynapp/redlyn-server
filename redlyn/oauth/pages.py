"""The Redlyn sign-in and consent page that Claude's connector opens, and its error page.

Plain server-rendered HTML: no scripts, no inline styles, no outside fonts or images, so the page
runs under a strict Content-Security-Policy, including a proxy's `style-src 'self'`. The look is in
branding/assets/connector.css. Everything put into it is escaped.
"""

from __future__ import annotations

from html import escape

from ..branding import ICON_LINKS, STYLESHEET_LINK

# Redlyn's r mark. The stem and bowl follow the text color so the mark
# works in dark mode; the red tip is the logo red in every theme.
_MARK = (
    '<svg class="mark" viewBox="226 226 572 572" aria-hidden="true">'
    '<path d="M282 226V798" stroke="currentColor" stroke-width="112" fill="none"/>'
    '<path d="M282.0 512.0A230 230 0 0 1 713.2 400.5" stroke="currentColor" stroke-width="112" '
    'fill="none"/>'
    '<path d="M725.3 425.8A230 230 0 0 1 728.1 590.7" stroke="#E5281E" stroke-width="112" '
    'fill="none"/></svg>'
)


def _page(title: str, body: str) -> str:
    return (
        "<!doctype html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex">'
        f"{ICON_LINKS}"
        f"<title>{escape(title)}</title>{STYLESHEET_LINK}</head>"
        '<body><main><header class="brand">'
        f'<div class="mark-tile">{_MARK}</div><div class="brand-copy">'
        '<picture><source media="(prefers-color-scheme: dark)" '
        'srcset="/assets/brand/redlyn-wordmark-white.svg">'
        '<img class="wordmark" src="/assets/brand/redlyn-wordmark.svg" '
        'width="658" height="211" alt="Redlyn"></picture>'
        '<p class="brand-note">Draws the line on every drive</p></div></header>'
        f'<div class="card">{body}</div></main>'
        "</body></html>"
    )


def page_headers(form_action: str) -> dict[str, str]:
    """Only same-origin stylesheets and assets; never scripts or frames."""
    return {
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
        "Content-Security-Policy": (
            "default-src 'none'; script-src 'none'; style-src 'self'; "
            "font-src 'self'; img-src 'self'; manifest-src 'self'; "
            f"form-action {form_action}; frame-ancestors 'none'; base-uri 'none'"
        ),
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }


def authorize_page(
    *,
    client_name: str | None,
    redirect_host: str,
    loopback: bool,
    server_host: str,
    hidden: dict[str, str],
    email: str = "",
    error: str | None = None,
) -> str:
    """The sign-in + consent page. `hidden` carries the authorization request back on submit."""
    app = escape(client_name or "An app")
    host = escape(redirect_host)
    fields = "".join(
        f'<input type="hidden" name="{escape(name)}" value="{escape(value)}">'
        for name, value in hidden.items()
    )
    warning = ""
    if loopback:
        warning = (
            '<p class="notice">This app runs on your own computer. Only allow it if you just '
            "started connecting from Claude Code or another app on this computer.</p>"
        )
    problem = f'<p class="notice error" role="alert">{escape(error)}</p>' if error else ""
    body = f"""
<p class="eyebrow">Account connection</p>
<h1>Your miles, connected.</h1>
<p><span class="who">{app}</span> wants to read your drives, totals and reports,
plus your cars and reminders.</p>
<div class="server"><span>Your Redlyn server</span>
<span class="who">{escape(server_host)}</span></div>
<span class="read-only">Read-only access</span>
<h2>What you’re sharing</h2>
<ul class="permissions">
<li><span class="number" aria-hidden="true">01</span><div><strong>Drives by date</strong>
<p>Places, addresses (or coordinates), miles, tags, business purposes and notes.</p></div></li>
<li><span class="number" aria-hidden="true">02</span><div><strong>Mileage totals</strong>
<p>By category and car, with Schedule C lines and deductions.</p></div></li>
<li><span class="number" aria-hidden="true">03</span><div><strong>Drives needing an answer</strong>
<p>Unsorted drives and Redlyn’s suggested tags.</p></div></li>
<li><span class="number" aria-hidden="true">04</span><div><strong>Cars and garage status</strong>
<p>Car details (including VIN and plate), odometer, service, recalls,
to-dos and fuel economy.</p></div></li>
<li><span class="number" aria-hidden="true">05</span><div><strong>Upcoming reminders</strong>
<p>Service due dates and registration, insurance and smog expiries.</p></div></li>
<li><span class="number" aria-hidden="true">06</span><div><strong>Month and year reports</strong>
<p>Mileage, deductions, month-close readings and year-end checks.</p></div></li>
</ul>
<p class="muted">It can only read. It can't add, change or delete anything.</p>
{warning}{problem}
<form method="post" action="authorize" autocomplete="on">
{fields}
<div class="signin"><h2>Sign in to allow access</h2>
<p class="muted">Use your account on this Redlyn server.</p>
<label for="email">Email</label>
<input id="email" name="email" type="email" autocomplete="username" required maxlength="254"
 value="{escape(email)}"{" autofocus" if error and not email else ""}>
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password"
 required maxlength="1024"{" autofocus" if error and email else ""}>
</div>
<div class="buttons">
<button class="allow" type="submit" name="decision" value="allow">Allow</button>
<button type="submit" name="decision" value="deny" formnovalidate>Cancel</button>
</div>
</form>
<p class="muted return">After you allow access, you go back to <span class="who">{host}</span>.</p>
<footer class="muted">You can disconnect later by removing the connector in Claude.</footer>
"""
    return _page("Connect to Redlyn", body)


def error_page(message: str) -> str:
    body = (
        '<p class="eyebrow">Connection paused</p>'
        "<h1>This link doesn't work</h1>"
        f'<p class="notice error" role="alert">{escape(message)}</p>'
        '<p class="muted">Nothing was shared. Close this window and try connecting again.</p>'
    )
    return _page("Redlyn sign-in", body)
