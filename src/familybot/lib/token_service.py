"""Steam Web API token acquisition and renewal service.

Provides pure HTTP token renewal using the durable `steamRefresh_steam`
cookie as well as browser-based fallback extraction via Camoufox.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import re
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import aiohttp
from aiohttp.abc import AbstractCookieJar
from yarl import URL

from familybot.config import (
    BROWSER_PROFILE_PATH,
    PROJECT_ROOT,
    TOKEN_SAVE_PATH,
)
from familybot.lib.logging_config import get_logger

try:
    from camoufox.async_api import AsyncCamoufox

    CAMOUFOX_AVAILABLE = True
except ImportError:
    CAMOUFOX_AVAILABLE = False
    AsyncCamoufox = None  # type: ignore[assignment, misc]

logger = get_logger("token_service")

# Regex to extract webapi_token from Steam page/JSON responses.
# Kept as a fallback: Steam stopped embedding the token in the page body in
# December 2026 (see STEAM_LOGIN_COOKIE below).
TOKEN_PATTERN = re.compile(r'"webapi_token"\s*:\s*"([^"]+)"')
STEAM_REFRESH_ENDPOINT = (
    "https://login.steampowered.com/jwt/refresh?"
    "redir=https%3A%2F%2Fstore.steampowered.com%2Fpointssummary%2Fajaxgetasyncconfig"
)
STORE_POINTS_URL = "https://store.steampowered.com/pointssummary/ajaxgetasyncconfig"

# Steam changed the store token hand-off in December 2026. `/jwt/refresh` no
# longer redirects straight to `redir` with a body of
# `{"success":1,"data":{"webapi_token":"..."}}`. It now redirects through
# `https://store.steampowered.com/login/settoken?steamID=...&nonce=...&redir=...&auth=...&ipauth=...`
# which delivers the token as a `steamLoginSecure` cookie. The destination page
# (the points summary JSON, or the storefront when the session is stale) no
# longer contains `webapi_token` at all, which is why the regex-only extraction
# broke.
#
# The cookie value is URL-encoded and shaped `<steamid64>||<jwt>`. The JWT is
# the same `web:store` audience token that used to be published in the body, so
# it is a drop-in replacement for the stored `webapi_token`.
STEAM_LOGIN_COOKIE = "steamLoginSecure"

# Endpoints that can answer with a `steamLoginSecure` cookie for this account.
# The storefront host is the one that actually sets it during the redirect chain.
_COOKIE_SCOPE_URLS: tuple[URL, ...] = (
    URL("https://store.steampowered.com/"),
    URL("https://login.steampowered.com/"),
)


def extract_token_from_login_cookie(cookie_value: str | None) -> str | None:
    """Pull the webapi_token JWT out of a `steamLoginSecure` cookie value.

    Args:
        cookie_value: Raw (possibly URL-encoded) cookie value, shaped
            `<steamid64>||<jwt>`.

    Returns:
        The JWT usable as a webapi_token, or None if the value is unusable.

    """
    if not cookie_value:
        return None

    decoded = unquote(cookie_value).strip()
    token = decoded.split("||", 1)[1] if "||" in decoded else decoded
    token = token.strip()
    if not token:
        return None

    # A real webapi_token is a JWT with at least a header and a payload.
    if len(token.split(".")) < 2:
        return None
    return token


def _login_cookie_from_jar(jar: AbstractCookieJar) -> str | None:
    """Return the `steamLoginSecure` value currently held for the Steam hosts."""
    for scope_url in _COOKIE_SCOPE_URLS:
        try:
            cookies = jar.filter_cookies(scope_url)
        except (ValueError, AttributeError):  # pragma: no cover - defensive
            continue
        morsel = cookies.get(STEAM_LOGIN_COOKIE)
        if morsel is not None and morsel.value:
            return str(morsel.value)
    return None


def _login_cookie_from_browser_cookies(cookies: Any) -> str | None:
    """Return `steamLoginSecure` from a Playwright/Camoufox `context.cookies()` list."""
    if not isinstance(cookies, list):
        return None
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        if cookie.get("name") != STEAM_LOGIN_COOKIE:
            continue
        value = cookie.get("value")
        if value:
            return str(value)
    return None


async def read_browser_context_cookies(context: Any) -> list[Any]:
    """Read cookies from a Camoufox context, tolerating a bare Browser handle.

    ``AsyncCamoufox`` is typed as ``Browser | BrowserContext``, but only a
    BrowserContext exposes ``cookies()``. The plugin always launches with
    ``persistent_context=True`` when a profile exists, so this normally returns
    a real list; the empty result just means the caller falls back to parsing
    the page body.

    Args:
        context: The value yielded by ``AsyncCamoufox``.

    Returns:
        The cookie list, or an empty list when unavailable.

    """
    getter: Callable[[], Awaitable[Any]] | None = getattr(context, "cookies", None)
    if getter is None:
        return []
    try:
        cookies = await getter()
    except Exception as e:  # pylint: disable=broad-exception-caught
        # A cookie read failure must not abort the page-body fallback.
        logger.debug("Could not read browser cookies: %s", e)
        return []
    return cookies if isinstance(cookies, list) else []


def _looks_like_expired_session(text: str) -> bool:
    """Detect Steam's explicit "no data for you" payloads."""
    return '{"success":1,"data":[]}' in text or (len(text) < 200 and '"success":1' in text)


def resolve_token_save_dir(token_dir: Path | str | None = None) -> Path:
    """Resolve the directory used for storing token files.

    Args:
        token_dir: Optional explicit path. Defaults to configured TOKEN_SAVE_PATH.

    Returns:
        Absolute Path to the token storage directory.

    """
    if token_dir:
        path = Path(token_dir)
        return path if path.is_absolute() else Path(PROJECT_ROOT) / path
    configured = Path(TOKEN_SAVE_PATH) if TOKEN_SAVE_PATH else Path("tokens")
    return configured if configured.is_absolute() else Path(PROJECT_ROOT) / configured


def resolve_browser_profile_path(profile_path: Path | str | None = None) -> Path | None:
    """Resolve the path to the browser profile directory.

    Args:
        profile_path: Optional explicit profile path.

    Returns:
        Resolved Path if configured, else None.

    """
    raw_path = profile_path or BROWSER_PROFILE_PATH
    if not raw_path:
        return None
    path = Path(raw_path)
    return path if path.is_absolute() else Path(PROJECT_ROOT) / path


def _extract_from_sqlite(sqlite_path: Path) -> str | None:
    """Read steamRefresh_steam cookie from a Firefox/Camoufox cookies.sqlite."""
    if not sqlite_path.is_file():
        return None
    try:
        uri = f"file:{sqlite_path.resolve().as_posix()}?mode=ro"
        with sqlite3.connect(uri, uri=True) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT value FROM moz_cookies WHERE name = 'steamRefresh_steam' "
                "ORDER BY expiry DESC LIMIT 1"
            )
            row = cursor.fetchone()
            if row and row[0]:
                logger.debug("Loaded steamRefresh_steam from cookies.sqlite")
                return str(row[0])
    except sqlite3.Error as e:
        logger.warning("Failed reading cookies.sqlite in %s: %s", sqlite_path.parent, e)
    return None


def _extract_from_storage_state(storage_json: Path) -> str | None:
    """Read steamRefresh_steam cookie from Playwright storage_state.json."""
    if not storage_json.is_file():
        return None
    try:
        data = json.loads(storage_json.read_text(encoding="utf-8"))
        for cookie in data.get("cookies", []):
            if cookie.get("name") == "steamRefresh_steam" and cookie.get("value"):
                logger.debug("Loaded steamRefresh_steam from storage_state.json")
                return str(cookie["value"])
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("Failed reading storage_state.json in %s: %s", storage_json.parent, e)
    return None


def _extract_from_file(refresh_file: Path) -> str | None:
    """Read refresh token from a file on disk."""
    if refresh_file.is_file():
        try:
            val = refresh_file.read_text(encoding="utf-8").strip()
            if val:
                logger.debug("Loaded steamRefresh_steam from %s", refresh_file)
                return val
        except OSError as e:
            logger.warning("Could not read %s: %s", refresh_file, e)
    return None


def _extract_from_profile(resolved_profile: Path | None) -> str | None:
    """Read refresh token from browser profile SQLite or storage state."""
    if not resolved_profile or not resolved_profile.is_dir():
        logger.debug("No browser profile directory found at %s", resolved_profile)
        return None

    from_sqlite = _extract_from_sqlite(resolved_profile / "cookies.sqlite")
    if from_sqlite:
        return from_sqlite

    return _extract_from_storage_state(resolved_profile / "storage_state.json")


def extract_refresh_token(
    profile_path: Path | str | None = None,
    token_dir: Path | str | None = None,
    *,
    prefer_profile: bool = False,
) -> str | None:
    """Extract the durable steamRefresh_steam value from files or browser profile.

    By default, checks sources in order:
    1. tokens/refresh_token file.
    2. cookies.sqlite in the browser profile.
    3. storage_state.json in the browser profile.

    When prefer_profile=True, checks browser profile first before falling
    back to tokens/refresh_token.

    Args:
        profile_path: Optional browser profile path.
        token_dir: Optional token directory path.
        prefer_profile: Check browser profile before disk file if True.

    Returns:
        The refresh token string if found, else None.

    """
    save_dir = resolve_token_save_dir(token_dir)
    refresh_file = save_dir / "refresh_token"
    resolved_profile = resolve_browser_profile_path(profile_path)

    if prefer_profile:
        return _extract_from_profile(resolved_profile) or _extract_from_file(refresh_file)
    return _extract_from_file(refresh_file) or _extract_from_profile(resolved_profile)


async def refresh_webapi_token_http(
    refresh_token: str,
    *,
    session: aiohttp.ClientSession | None = None,
    timeout_seconds: float = 15.0,
) -> tuple[str, str]:
    """Exchange a steamRefresh_steam cookie for a fresh webapi_token via HTTP.

    Args:
        refresh_token: The steamRefresh_steam cookie value.
        session: Optional existing ClientSession.
        timeout_seconds: Timeout for the HTTP request.

    Returns:
        Tuple of (extracted_webapi_token, effective_refresh_token).

    Raises:
        ValueError: If token was not found or Steam session is expired.
        aiohttp.ClientError: If network request fails.

    """
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    jar = aiohttp.CookieJar()
    jar.update_cookies(
        {"steamRefresh_steam": refresh_token},
        response_url=URL("https://login.steampowered.com"),
    )

    async def _perform_request(sess: aiohttp.ClientSession) -> tuple[str, str]:
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with sess.get(
            STEAM_REFRESH_ENDPOINT,
            headers=headers,
            allow_redirects=True,
            timeout=timeout,
        ) as resp:
            resp.raise_for_status()
            text = await resp.text()

        # Steam's current flow returns the token in the `steamLoginSecure`
        # cookie set by the `/login/settoken` hop. The page body is only a
        # fallback for the older behaviour.
        cookie_token = extract_token_from_login_cookie(_login_cookie_from_jar(sess.cookie_jar))

        body_match = TOKEN_PATTERN.search(text)
        body_token = body_match.group(1).strip() if body_match else ""

        extracted = cookie_token or body_token
        if not extracted:
            if _looks_like_expired_session(text):
                msg = (
                    "Steam returned empty data response. Session expired or refresh token invalid."
                )
            else:
                msg = (
                    "Could not find 'webapi_token' in Steam response, nor a usable "
                    f"'{STEAM_LOGIN_COOKIE}' cookie."
                )
            raise ValueError(msg)

        effective_refresh = refresh_token
        for cookie in sess.cookie_jar:
            if cookie.key == "steamRefresh_steam" and cookie.value:
                effective_refresh = cookie.value

        return extracted, effective_refresh

    if session:
        session.cookie_jar.update_cookies(
            {"steamRefresh_steam": refresh_token},
            response_url=URL("https://login.steampowered.com"),
        )
        return await _perform_request(session)

    async with aiohttp.ClientSession(cookie_jar=jar) as new_session:
        return await _perform_request(new_session)


async def refresh_webapi_token_browser(
    profile_path: Path | str | None = None,
) -> str:
    """Extract Steam webapi_token using Camoufox browser automation.

    Args:
        profile_path: Path to the browser profile directory.

    Returns:
        The extracted webapi_token string.

    Raises:
        RuntimeError: If Camoufox is not available or extraction fails.

    """
    if not CAMOUFOX_AVAILABLE or AsyncCamoufox is None:
        msg = "Camoufox is not installed. Run 'uv add camoufox && uv run camoufox fetch'."
        raise RuntimeError(msg)

    resolved_profile = resolve_browser_profile_path(profile_path)
    kwargs: dict[str, Any] = {"headless": True}
    if resolved_profile and resolved_profile.is_dir():
        kwargs["persistent_context"] = True
        kwargs["user_data_dir"] = str(resolved_profile)
        logger.info("Launching Camoufox with profile: %s", resolved_profile)
    else:
        logger.info("Launching Camoufox without profile")

    async with AsyncCamoufox(**kwargs) as context:
        page = await context.new_page()
        try:
            await page.goto(STORE_POINTS_URL)
            await page.wait_for_load_state("networkidle")
            content = await page.content()

            # Preferred path: the token lives in the `steamLoginSecure` cookie
            # that the store sets during the login/token hand-off.
            context_cookies = await read_browser_context_cookies(context)

            cookie_value = _login_cookie_from_browser_cookies(context_cookies)
            cookie_token = extract_token_from_login_cookie(cookie_value)
            if cookie_token:
                logger.info("Extracted Steam token from %s cookie", STEAM_LOGIN_COOKIE)
                return cookie_token

            if _looks_like_expired_session(content):
                msg = (
                    "Steam returned empty data response in browser. "
                    "Session expired. Run setup_browser.py."
                )
                raise ValueError(msg)

            try:
                rawdata_tab = page.locator("#rawdata-tab")
                if await rawdata_tab.count() > 0:
                    await rawdata_tab.click()
                    await page.wait_for_timeout(1000)
                    content = await page.content()
            except Exception as e:
                logger.debug("Could not click rawdata-tab: %s", e)

            match = TOKEN_PATTERN.search(content)
            if not match:
                msg = (
                    "Could not find 'webapi_token' in browser page content, nor a usable "
                    f"'{STEAM_LOGIN_COOKIE}' cookie."
                )
                raise ValueError(msg)

            extracted = match.group(1).strip()
            if not extracted:
                msg = "Extracted webapi_token from browser is empty."
                raise ValueError(msg)

            return extracted
        finally:
            await page.close()


async def _try_http_refresh(
    refresh_token: str,
    token_dir: Path | str | None = None,
) -> str | None:
    """Attempt HTTP refresh and persist any rotated refresh token."""
    try:
        logger.info("Attempting fast HTTP token refresh...")
        token, effective_refresh = await refresh_webapi_token_http(refresh_token)
        if effective_refresh and effective_refresh != refresh_token:
            logger.info("Steam rotated refresh token; updating saved refresh token")
            save_refresh_token_file(effective_refresh, token_save_dir=token_dir)
        logger.info("Successfully refreshed Steam token via HTTP")
        return token
    except Exception as e:
        logger.warning("HTTP token refresh failed: %s", e)
        return None


async def _try_browser_refresh(profile_path: Path | str | None = None) -> str | None:
    """Attempt browser token extraction via Camoufox."""
    if not CAMOUFOX_AVAILABLE:
        return None
    try:
        logger.info("Attempting token extraction via Camoufox...")
        token = await refresh_webapi_token_browser(profile_path=profile_path)
        logger.info("Successfully extracted Steam token via Camoufox")
        return token
    except Exception as e:
        logger.warning("Browser token extraction failed: %s", e)
        return None


async def acquire_fresh_token(
    profile_path: Path | str | None = None,
    token_dir: Path | str | None = None,
    *,
    prefer_http: bool = True,
) -> tuple[str, str]:
    """Acquire a fresh Steam webapi_token using HTTP first, with browser fallback.

    Args:
        profile_path: Optional browser profile path.
        token_dir: Optional token storage directory.
        prefer_http: If True, attempts HTTP refresh before browser fallback.

    Returns:
        Tuple of (token_string, method_used), where method_used is 'http' or 'camoufox'.

    Raises:
        RuntimeError: If all token acquisition methods fail.

    """
    if prefer_http:
        refresh_token = extract_refresh_token(profile_path=profile_path, token_dir=token_dir)
        if refresh_token:
            token = await _try_http_refresh(refresh_token, token_dir=token_dir)
            if token:
                return token, "http"
            logger.info("HTTP refresh unsuccessful. Falling back to browser...")
        else:
            logger.info("No refresh token found. Falling back to browser...")

        token = await _try_browser_refresh(profile_path=profile_path)
        if token:
            return token, "camoufox"
    else:
        token = await _try_browser_refresh(profile_path=profile_path)
        if token:
            return token, "camoufox"

        refresh_token = extract_refresh_token(profile_path=profile_path, token_dir=token_dir)
        if refresh_token:
            token = await _try_http_refresh(refresh_token, token_dir=token_dir)
            if token:
                return token, "http"

    msg = (
        "Failed to acquire Steam token. Please log into Steam using "
        "'uv run python scripts/setup_browser.py'."
    )
    raise RuntimeError(msg)


def decode_token_expiry(token: str) -> float:
    """Decode a Steam JWT token and return its expiration Unix timestamp.

    Args:
        token: The raw JWT string.

    Returns:
        Expiration timestamp as a float.

    Raises:
        ValueError: If token cannot be decoded or lacks 'exp' field.

    """
    parts = token.split(".")
    if len(parts) < 2:
        msg = "Token is not a valid JWT (missing segments)."
        raise ValueError(msg)

    padded = parts[1].replace("-", "+").replace("_", "/")
    padded += "=" * (-len(padded) % 4)

    try:
        data = json.loads(base64.b64decode(padded).decode("utf-8"))
        if "exp" not in data:
            msg = "JWT payload missing 'exp' field."
            raise ValueError(msg)
        return float(data["exp"])
    except (json.JSONDecodeError, binascii.Error, UnicodeDecodeError) as e:
        msg = f"Failed to decode token JWT: {e}"
        raise ValueError(msg) from e


def _atomic_write_text(target_path: Path, content: str, encoding: str = "utf-8") -> None:
    """Write text to target_path atomically using a temporary file in the same directory."""
    parent_dir = target_path.parent
    parent_dir.mkdir(parents=True, exist_ok=True)
    temp_file = parent_dir / f".{target_path.name}.{uuid.uuid4().hex}.tmp"
    try:
        temp_file.write_text(content, encoding=encoding)
        temp_file.replace(target_path)
    finally:
        with contextlib.suppress(OSError):
            temp_file.unlink(missing_ok=True)


def save_token_files(
    token: str,
    token_save_dir: Path | str | None = None,
) -> tuple[bool, float]:
    """Save webapi_token and token_exp files to disk atomically.

    Args:
        token: The raw webapi_token string.
        token_save_dir: Path to directory for saving token files.

    Returns:
        Tuple of (has_token_changed: bool, exp_timestamp: float).

    """
    save_dir = resolve_token_save_dir(token_save_dir)
    save_dir.mkdir(parents=True, exist_ok=True)

    token_path = save_dir / "token"
    exp_path = save_dir / "token_exp"

    exp_timestamp = decode_token_expiry(token)
    expected_exp_str = str(int(exp_timestamp))

    existing_token = ""
    if token_path.is_file():
        try:
            existing_token = token_path.read_text(encoding="utf-8").strip()
        except OSError as e:
            logger.warning("Could not read existing token from %s: %s", token_path, e)

    existing_exp = ""
    if exp_path.is_file():
        try:
            existing_exp = exp_path.read_text(encoding="utf-8").strip()
        except OSError as e:
            logger.warning("Could not read existing expiry from %s: %s", exp_path, e)

    if existing_token == token and existing_exp == expected_exp_str:
        logger.debug("Token and expiry unchanged. No disk write required.")
        return False, exp_timestamp

    _atomic_write_text(token_path, token)
    _atomic_write_text(exp_path, expected_exp_str)
    exp_dt = datetime.fromtimestamp(exp_timestamp, tz=UTC)
    logger.info("Saved new Steam token (expires: %s)", exp_dt)
    return True, exp_timestamp


def save_refresh_token_file(
    refresh_token: str,
    token_save_dir: Path | str | None = None,
) -> Path:
    """Save the durable steamRefresh_steam value to disk atomically for headless renewals.

    Args:
        refresh_token: The raw steamRefresh_steam cookie string.
        token_save_dir: Path to directory for saving token files.

    Returns:
        Path to the saved refresh_token file.

    """
    save_dir = resolve_token_save_dir(token_save_dir)
    save_dir.mkdir(parents=True, exist_ok=True)

    refresh_file = save_dir / "refresh_token"
    _atomic_write_text(refresh_file, refresh_token.strip())
    logger.info("Saved durable refresh token to %s", refresh_file)
    return refresh_file
