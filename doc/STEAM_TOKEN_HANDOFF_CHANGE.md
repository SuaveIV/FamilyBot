# Steam Store Token Hand-off Change (December 2026)

Steam silently changed how the store hands out the `webapi_token`, which broke the
`token_sender` plugin. Both the HTTP refresh path and the Camoufox fallback failed with
`Could not find 'webapi_token' in Steam response.`

## What changed

### Before

`login.steampowered.com/jwt/refresh?redir=…` redirected straight to the `redir` target, and
the resulting page body carried the token as JSON:

```html
<pre>{"success":1,"data":{"webapi_token":"eyAidHlwIjog…"}}</pre>
```

This is the shape captured in `steam_page_content.html`, and it is what
`token_service.TOKEN_PATTERN` was written against.

### After

The refresh endpoint now inserts an extra hop through a **new** endpoint,
`store.steampowered.com/login/settoken`, which delivers the credential as a cookie instead of
in the body:

```text
GET login.steampowered.com/jwt/refresh?redir=…ajaxgetasyncconfig
  302 → store.steampowered.com/login/settoken?steamID=…&nonce=…&redir=…&auth=…&ipauth=…
  302 → store.steampowered.com/pointssummary/ajaxgetasyncconfig
        Set-Cookie: steamLoginSecure=<steamid64>%7C%7C<JWT>
  200 → HTML account page
```

Two consequences broke the plugin:

1. `ajaxgetasyncconfig` no longer publishes `webapi_token` in its response at all. The final
   body is an HTML account page, or the full storefront when the session is unauthenticated.
2. The URL-encoded `steamLoginSecure` cookie value is `<steamid64>||<jwt>`, and that JWT is
   the same `aud: ["web:store"]` token that used to appear in the body. It is a drop-in
   replacement for the stored `webapi_token`.

## How the fix works

`familybot.lib.token_service` now prefers the cookie and keeps the old regex as a fallback:

- `extract_token_from_login_cookie()` URL-decodes the cookie and takes the JWT after `||`.
- `_login_cookie_from_jar()` reads `steamLoginSecure` from the aiohttp cookie jar, filtered
  against the Steam hosts, after the redirect chain has run.
- `read_browser_context_cookies()` and `_login_cookie_from_browser_cookies()` do the same for
  the Camoufox context, so the browser fallback no longer depends on page scraping.
- `_looks_like_expired_session()` keeps the "session expired" diagnosis to Steam's explicit
  `{"success":1,"data":[]}` payloads instead of firing on any missing token.

`token_manager` also now resolves `token_save_path` from `config.yml` (it previously
hard-coded `tokens/`), so the writer and the reader cannot diverge.

## Verifying

```bash
just test-token     # non-destructive, uses a temp directory
just force-token    # writes tokens/token and tokens/token_exp
```

A decoded token should carry `aud: ["web:store"]`, and this call should return `HTTP 200`:

```text
https://api.steampowered.com/IFamilyGroupsService/GetSharedLibraryApps/v1/
  ?access_token=<token>&family_groupid=<id>&include_own=true&format=json
```

The renewal is browserless: with `CAMOUFOX_AVAILABLE` forced to `False`,
`acquire_fresh_token(prefer_http=True)` still returns a valid token in roughly 0.5 s, purely
from the `steamRefresh_steam` cookie in `FamilyBotBrowserProfile/cookies.sqlite`.

Regression coverage lives in `tests/test_token_service.py`, which imitates the new redirect
chain locally so it needs no credentials and no network access.

## If this breaks again

The extraction is deliberately layered: cookie first, page body second. If Steam moves the
token again, the fastest diagnosis is to trace where the credential actually lands:

```bash
curl -s -v -L --compressed -c /tmp/jar.txt \
  -b "steamRefresh_steam=<value from cookies.sqlite>" \
  "https://login.steampowered.com/jwt/refresh?redir=https%3A%2F%2Fstore.steampowered.com%2Fpointssummary%2Fajaxgetasyncconfig" 2>&1 \
  | grep -E '^(<|>) (HTTP|Location|Set-Cookie)'
```

Any new `Set-Cookie` on a `302` in that chain is the likely new home of the token. A `302` to
`store.steampowered.com/` with no `steamLoginSecure` means the `steamRefresh_steam` cookie is
no longer valid and `scripts/setup_browser.py` needs to be re-run.
