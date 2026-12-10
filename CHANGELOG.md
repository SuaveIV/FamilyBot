# Changelog

## Added

- **CI/CD & Tooling**:
    - Integrated static analysis and CI tools.
    - Added a Justfile for cross-platform task management and setup automation.
    - Implemented a comprehensive version management system.
    - Changed to pre-commit for version bump hooks.
- **Price Population & Deals**:
    - Implemented a cache-then-write pattern for async price population to resolve database concurrency issues.
    - Enhanced price population scripts with performance tiers and optimized processing methods.
    - Implemented an optimized price population script with concurrent processing and adaptive rate limiting.
    - Enhanced rate limiting with retry logic for API requests in the `steam_family` plugin.
    - Integrated Steam WebAPI for enhanced game data retrieval in `populate_database` and `populate_prices` scripts.
    - Added debug scripts for deal detection and detailed wishlist analysis.
    - Added a debug script to investigate database structure and content.
    - Enhanced deal messaging to handle both formatted and unformatted lowest prices.
- **Core Functionality**:
    - Enhanced the `profile` command to support vanity URL resolution with improved handling for Steam community links.
    - Enhanced the `profile` command to support SteamID64 and vanity URL resolution with improved error handling.
    - Added `audioop-lts` dependency to the project.
- **Documentation**:
    - Added a comprehensive Pylint error remediation plan.
    - Enhanced the README with detailed descriptions for scripts and functionalities.
    - Added Steam integration details to third-party attributions.

### Changed

- **Refactoring**:
    - Applied linting fixes and code formatting.
    - Refactored `token_sender` and `api` modules.
    - Reorganized imports and enhanced error handling in `FamilyBot.py`.
    - Improved logging configuration and streamlined log message formatting.
    - Refactored imports across multiple scripts for consistency and clarity.
    - Removed trailing whitespace and enforced consistent formatting across Python files.
- **Price Population & Deals**:
    - Completed Phase 2 ITAD enhancement with Steam library assistance.
    - Completed Phase 1 Steam library price enhancement, including fallback for failed Store API calls, price source tracking, and improved error handling.
    - Removed the limit on games checked for deals in the `steam_family` plugin.
- **Dependencies**:
    - Updated dependencies and enhanced Steam API integration in the `steam_family` plugin.

### Fixed

- **Dependencies (Security)**:
    - Removed `orjson` from the dependency resolution. orjson has unpatched critical vulnerabilities (`CVE-2026-111182`, `CVE-2026-111186`, `CVE-2026-111189`, `CVE-2026-120505`, `CVE-2026-120506`) covering arbitrary code execution during serialization and forged results from `loads()`, with no patched upstream release. It reached us only transitively through `camoufox` and `fpgen`, so `meteorjson[orjson]` now provides the `orjson` module they import, and `[tool.uv] exclude-dependencies` keeps the real package out of the lock.
    - Bumped `filelock` to `>=4.3.0`, resolving the 30 advisories in 4.2.4 and restoring a clean `uv audit`.
    - Documented the swap, the verification steps and the **2027-05-31** fork sunset in `doc/SUPPLY_CHAIN_SECURITY.md`.
- **Steam Token Renewal**:
    - Restored `token_sender`: Steam's December 2026 store change moved the `webapi_token` out of the `pointssummary/ajaxgetasyncconfig` response body and into a `steamLoginSecure` cookie set by the new `/login/settoken` redirect hop. Renewal now extracts the JWT from that cookie, keeping the page-body regex as a legacy fallback. See `doc/STEAM_TOKEN_HANDOFF_CHANGE.md`.
    - Applied the same cookie-first extraction to the Camoufox fallback so it no longer depends on page scraping.
    - Scoped the "session expired" error to Steam's explicit `{"success":1,"data":[]}` payload instead of reporting it whenever the token was missing.
    - `token_manager` now honours `token_save_path` from `config.yml` instead of hard-coding `tokens/`, so the reader and the writer cannot resolve different directories.
    - Added `tests/test_token_service.py`, which imitates the new redirect chain locally and covers both the cookie and legacy body paths.
- **Scripts**:
    - Resolved `justfile` script path and error handling issues.
- **Core Functionality**:
    - Improved error handling in ITAD name search.
- **Versioning**:
    - Bumped version to 1.0.13 and added `pylint` dependency.
