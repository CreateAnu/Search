"""Regression test for build_login_url's login_hint param.

Before this fix, connecting Drive always opened Google's authorize URL
with no `login_hint`, so a signed-in tenant hit Google's full account-
chooser/re-login step again for the Drive-connect popup — even though
the app already knows exactly which Google account they are (that's
what signing in established in the first place). `login_hint` is
Google's own documented mechanism for skipping that redundant step: it
doesn't bypass consent (prompt=consent below still forces that, on
purpose — this route is a *permission* grant, not just an identity
check) but Google can skip asking "which account?" for one it's already
told is the account this popup is for.
"""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

from config import Settings
from controllers.drive_auth_controller import build_login_url


def _config() -> Settings:
    return Settings(
        GOOGLE_OAUTH_WEB_CLIENT_ID="test-client-id",
        GOOGLE_OAUTH_WEB_CLIENT_SECRET="test-client-secret",
        GOOGLE_OAUTH_WEB_REDIRECT_URI="https://api.example.com/auth/google/callback",
    )


def test_login_hint_included_when_given():
    url = build_login_url(_config(), state="test-state", login_hint="person@example.com")
    query = parse_qs(urlparse(url).query)
    assert query["login_hint"] == ["person@example.com"]
    # Consent must still be forced — login_hint is about *which account*,
    # never about skipping the drive.file permission grant itself.
    assert query["prompt"] == ["consent"]


def test_login_hint_omitted_when_not_given():
    """No email on file (or none passed) must produce a URL Google's own
    parser treats identically to before this fix existed — an omitted
    param, not `login_hint=` with an empty value that could theoretically
    behave differently from omitting it entirely."""
    url = build_login_url(_config(), state="test-state")
    query = parse_qs(urlparse(url).query)
    assert "login_hint" not in query
