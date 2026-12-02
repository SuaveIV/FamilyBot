"""Tests for Steam webapi_token extraction in ``familybot.lib.token_service``.

Steam changed the store token hand-off in December 2026. ``/jwt/refresh`` used to redirect
straight to ``redir`` and the page body carried
``{"success":1,"data":{"webapi_token":"..."}}``. It now bounces through
``store.steampowered.com/login/settoken``, which only sets a ``steamLoginSecure`` cookie, and
the destination page contains no ``webapi_token`` at all. That silently broke the regex-only
extraction the token_sender plugin relied on, so these tests pin both the cookie path (the
new behaviour) and the page-body path (the legacy fallback).

The HTTP tests run a local aiohttp app that imitates the real redirect chain, so they need no
network access and no live Steam credentials.
"""

import asyncio
from urllib.parse import quote

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from familybot.lib import token_service

# Synthetic account id and JWT-shaped value. They only need to look real enough to exercise
# the parser; never paste a live credential in here.
STEAM_ID = "76561190000000001"
JWT = "ZmFrZS1oZWFkZXI.ZmFrZS1wYXlsb2Fk.ZmFrZS1zaWduYXR1cmU"

# The pre-December-2026 shape: the JWT was published in the page body.
POINTS_PAGE_EMBEDDING_JWT = (
    '<html><body><pre>{"success":1,"data":{"webapi_token":"TOKEN_FROM_BODY"}}</pre></body></html>'
)
# The current shape: an account page with no credential in it at all.
POINTS_PAGE_WITHOUT_JWT = "<html><body><title>Account</title>no credential here</body></html>"
EMPTY_DATA = '{"success":1,"data":[]}'


def _make_steam_app(*, jwt_in_body: bool = False, hand_over_cookie: bool = True) -> web.Application:
    """Build a fake Steam app that imitates the login -> settoken -> points chain."""

    async def refresh(_request: web.Request) -> web.StreamResponse:
        raise web.HTTPFound(location="/login/settoken")

    async def settoken(_request: web.Request) -> web.StreamResponse:
        response = web.HTTPFound(location="/pointssummary/ajaxgetasyncconfig")
        if hand_over_cookie:
            response.set_cookie(token_service.STEAM_LOGIN_COOKIE, f"{STEAM_ID}||{JWT}", path="/")
        raise response

    async def points(_request: web.Request) -> web.StreamResponse:
        return web.Response(
            text=POINTS_PAGE_EMBEDDING_JWT if jwt_in_body else POINTS_PAGE_WITHOUT_JWT
        )

    app = web.Application()
    app.router.add_get("/jwt/refresh", refresh)
    app.router.add_get("/login/settoken", settoken)
    app.router.add_get("/pointssummary/ajaxgetasyncconfig", points)
    return app


def _run_refresh(monkeypatch, *, jwt_in_body: bool = False, hand_over_cookie: bool = True) -> str:
    """Run an HTTP refresh against the fake Steam app and return the extracted token."""

    async def scenario() -> str:
        server = TestServer(
            _make_steam_app(jwt_in_body=jwt_in_body, hand_over_cookie=hand_over_cookie)
        )
        await server.start_server()
        try:
            monkeypatch.setattr(
                token_service, "STEAM_REFRESH_ENDPOINT", str(server.make_url("/jwt/refresh"))
            )
            # The real code filters cookies against the Steam hosts; point that at the
            # test server so the imitated hand-off is visible to it.
            monkeypatch.setattr(token_service, "_COOKIE_SCOPE_URLS", (server.make_url("/"),))
            # A jar refuses cookies from 127.0.0.1 unless explicitly marked unsafe, and
            # it must be built inside a running loop (aiohttp >= 3.12).
            jar = aiohttp.CookieJar(unsafe=True)
            async with aiohttp.ClientSession(cookie_jar=jar) as session:
                token, _ = await token_service.refresh_webapi_token_http(
                    "refresh-token-value", session=session
                )
                return token
        finally:
            await server.close()

    return asyncio.run(scenario())


class TestExtractFromLoginCookie:
    """The cookie carries ``<steamid64>||<jwt>``, URL-encoded by Steam."""

    def test_percent_encoded_value(self):
        assert token_service.extract_token_from_login_cookie(f"{STEAM_ID}{quote('||')}{JWT}") == JWT

    def test_raw_pipes(self):
        assert token_service.extract_token_from_login_cookie(f"{STEAM_ID}||{JWT}") == JWT

    def test_bare_jwt_is_accepted(self):
        assert token_service.extract_token_from_login_cookie(JWT) == JWT

    @pytest.mark.parametrize("value", [None, "", "   ", "not-a-jwt", f"{STEAM_ID}||"])
    def test_rejects_unusable_values(self, value):
        assert token_service.extract_token_from_login_cookie(value) is None


class TestCookieLookup:
    """Cookie lookup from an aiohttp jar and from Playwright-style cookie lists."""

    def test_jar_lookup(self):
        async def scenario():
            jar = aiohttp.CookieJar(unsafe=True)
            jar.update_cookies(
                {token_service.STEAM_LOGIN_COOKIE: f"{STEAM_ID}||{JWT}"},
                response_url=token_service._COOKIE_SCOPE_URLS[0],
            )
            return token_service._login_cookie_from_jar(jar)

        assert asyncio.run(scenario()) == f"{STEAM_ID}||{JWT}"

    def test_jar_lookup_without_cookie(self):
        async def scenario():
            return token_service._login_cookie_from_jar(aiohttp.CookieJar(unsafe=True))

        assert asyncio.run(scenario()) is None

    def test_browser_cookie_lookup(self):
        cookies = [
            {"name": "sessionid", "value": "abc"},
            {"name": token_service.STEAM_LOGIN_COOKIE, "value": f"{STEAM_ID}||{JWT}"},
        ]
        assert token_service._login_cookie_from_browser_cookies(cookies) == f"{STEAM_ID}||{JWT}"

    def test_browser_cookie_lookup_absent(self):
        cookies = [{"name": "sessionid", "value": "abc"}]
        assert token_service._login_cookie_from_browser_cookies(cookies) is None

    def test_read_context_cookies_without_cookies_method(self):
        """A bare Browser handle must degrade to an empty list, not raise."""
        assert asyncio.run(token_service.read_browser_context_cookies(object())) == []


class TestExpiredSessionDetection:
    """Only Steam's explicit "no data" payloads should be reported as expired."""

    @pytest.mark.parametrize("payload", [EMPTY_DATA, '{"success":1}'])
    def test_flags_empty_payloads(self, payload):
        assert token_service._looks_like_expired_session(payload) is True

    def test_normal_page_is_not_flagged(self):
        assert token_service._looks_like_expired_session(POINTS_PAGE_WITHOUT_JWT) is False


class TestHttpRefresh:
    """End-to-end refresh against the imitated Steam redirect chain."""

    def test_reads_jwt_from_settoken_cookie(self, monkeypatch):
        """The December 2026 flow: the page has no credential, the cookie does."""
        assert _run_refresh(monkeypatch) == JWT

    def test_falls_back_to_page_body(self, monkeypatch):
        """The legacy flow still works when no login cookie is handed over."""
        assert (
            _run_refresh(monkeypatch, jwt_in_body=True, hand_over_cookie=False) == "TOKEN_FROM_BODY"
        )

    def test_reports_expired_session_when_nothing_is_available(self, monkeypatch):
        async def scenario() -> None:
            async def refresh(_request: web.Request) -> web.StreamResponse:
                return web.Response(text=EMPTY_DATA)

            app = web.Application()
            app.router.add_get("/jwt/refresh", refresh)
            server = TestServer(app)
            await server.start_server()
            try:
                monkeypatch.setattr(
                    token_service, "STEAM_REFRESH_ENDPOINT", str(server.make_url("/jwt/refresh"))
                )
                jar = aiohttp.CookieJar(unsafe=True)
                async with aiohttp.ClientSession(cookie_jar=jar) as session:
                    with pytest.raises(ValueError, match="empty data response"):
                        await token_service.refresh_webapi_token_http("rt", session=session)
            finally:
                await server.close()

        asyncio.run(scenario())
