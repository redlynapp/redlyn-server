"""The pages the daily email's confirmation link opens (same look as the connector's sign-in)."""

from __future__ import annotations

from html import escape

from ..oauth.pages import _page


def confirm_page(token: str) -> str:
    body = f"""
<h1>Confirm your daily email</h1>
<p>Redlyn will send the daily driving summary to this inbox once you confirm it.</p>
<form method="post" action="confirm">
<input type="hidden" name="token" value="{escape(token)}">
<div class="buttons"><button class="allow" type="submit">Confirm this address</button></div>
</form>
<p class="muted">Didn't ask for this? Close this page and nothing will be sent here.</p>
"""
    return _page("Confirm your daily email", body)


def confirmed(address: str) -> str:
    body = (
        "<h1>Address confirmed</h1>"
        f'<p>The daily summary will go to <span class="who">{escape(address)}</span>.</p>'
        '<p class="muted">You can close this page.</p>'
    )
    return _page("Address confirmed", body)


def confirm_failed() -> str:
    body = (
        "<h1>This link doesn't work</h1>"
        '<p class="notice error" role="alert">It was already used, it expired (links work for '
        "7 days), or the address was changed since. Send a test email from the app's "
        "settings to get a new one.</p>"
    )
    return _page("Redlyn", body)
