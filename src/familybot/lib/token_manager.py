"""Read the stored Steam webapi_token and its expiry from disk.

The token files are written by ``familybot.lib.token_service``. Both modules must resolve
the same directory, otherwise the plugin saves a fresh token that the rest of the bot never
reads. ``token_save_path`` from config.yml is therefore honoured here too, using the same
resolution rule as ``token_service.resolve_token_save_dir``.
"""

import logging
from datetime import UTC, datetime
from pathlib import Path

from familybot.config import PROJECT_ROOT, TOKEN_SAVE_PATH

# Setup logging for this specific module
logger = logging.getLogger(__name__)
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

# Resolve the configured token directory the same way token_service does: absolute paths are
# used as-is, relative ones are anchored at the project root.
_configured_token_dir = Path(TOKEN_SAVE_PATH) if TOKEN_SAVE_PATH else Path("tokens")
TOKEN_SAVE_DIR = (
    _configured_token_dir
    if _configured_token_dir.is_absolute()
    else Path(PROJECT_ROOT) / _configured_token_dir
)
TOKEN_FILE_PATH = TOKEN_SAVE_DIR / "token"
TOKEN_EXP_FILE_PATH = TOKEN_SAVE_DIR / "token_exp"

# Ensure the token directory exists when the module is loaded
try:
    TOKEN_SAVE_DIR.mkdir(parents=True, exist_ok=True)
    logger.info("Ensured token directory exists: %s", TOKEN_SAVE_DIR)
except OSError as e:
    logger.critical("Failed to create token directory %s: %s", TOKEN_SAVE_DIR, e)
    # In a real application, you might want to raise an error or exit here.


def check_token_exp() -> bool:
    """Check whether the stored webapi_token is still unexpired."""
    try:
        token_exp_str = TOKEN_EXP_FILE_PATH.read_text(encoding="utf-8").strip()
        if not token_exp_str:
            logger.warning(
                "Token expiration file %s is empty. Assuming expired.", TOKEN_EXP_FILE_PATH
            )
            return False
        token_exp_timestamp = int(token_exp_str)
    except FileNotFoundError:
        logger.warning(
            "Token expiration file not found at %s. Assuming expired.", TOKEN_EXP_FILE_PATH
        )
        return False
    except ValueError as e:
        logger.error(
            "Invalid timestamp in %s: '%s'. Error: %s. Assuming expired.",
            TOKEN_EXP_FILE_PATH,
            token_exp_str,
            e,
        )
        return False
    except OSError as e:
        logger.error(
            "Error checking token expiration from %s: %s. Assuming expired.", TOKEN_EXP_FILE_PATH, e
        )
        return False

    now_timestamp = int(datetime.now(tz=UTC).timestamp())
    if now_timestamp > token_exp_timestamp:
        logger.info("webapi_token is expired.")
        return False

    logger.debug(
        "webapi_token is valid. Expires at %s",
        datetime.fromtimestamp(token_exp_timestamp, tz=UTC),
    )
    return True


def get_token() -> str:
    """Return the stored webapi_token, or an empty string when it is unavailable."""
    try:
        token = TOKEN_FILE_PATH.read_text(encoding="utf-8").splitlines()[0].strip()
        logger.debug("Loaded webapi_token (length %s).", len(token))
        return token
    except FileNotFoundError:
        logger.warning("Token file not found at %s. Returning empty token.", TOKEN_FILE_PATH)
        return ""
    except (OSError, IndexError) as e:
        logger.error("Error reading token from %s: %s.", TOKEN_FILE_PATH, e)
        return ""


# All subprocess management of WebSocketServer has been removed from this file.
