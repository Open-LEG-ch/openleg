# SPDX-License-Identifier: AGPL-3.0-or-later
"""The application configuration, as a value.

Reading the environment, bounding a TTL and validating `PUBLIC_SITE_URL` have
nothing to do with Flask, and building an application to reach them made every
test of a hostname rule pay for one. `build_config` takes the environment and
any explicit overrides and returns the mapping `create_app` hands to Flask.

`PUBLIC_SITE_URL` is the security boundary here: templates interpolate it into
links, so `validated_public_site_url` reduces it to a bare origin and refuses
anything carrying credentials, a path, a query or a fragment.
"""

import ipaddress
import logging
import os
import re
from datetime import timedelta
from urllib.parse import urlsplit

import release_identity

logger = logging.getLogger(__name__)

DEFAULT_APP_BASE_URL = "http://localhost:5003"
DEFAULT_PUBLIC_SITE_URL = "https://openleg.ch"
DEFAULT_ADMIN_EMAIL = "hallo@openleg.ch"
DEFAULT_ALLOWED_HOSTS = "localhost,127.0.0.1"
DEFAULT_REDIS_URL = "redis://redis:6379/1"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MIN_TOKEN_TTL_SECONDS = 60
MAX_TOKEN_TTL_SECONDS = 86_400
TRUTHY = {"true", "1", "yes", "on"}

_DNS_LABEL_RE = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")


def parse_ttl_seconds(raw, default):
    """Parse a token TTL from the environment, bounded to a minute and a day."""
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("Invalid dashboard TTL value %r, using default %s", raw, default)
        return default
    return max(MIN_TOKEN_TTL_SECONDS, min(value, MAX_TOKEN_TTL_SECONDS))


def _contains_invalid_characters(value):
    return any(char.isspace() or ord(char) < 32 for char in value)


def _is_valid_hostname(hostname):
    if not hostname or "%" in hostname:
        return False
    if _contains_invalid_characters(hostname):
        return False
    if "[" in hostname or "]" in hostname:
        return False
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    try:
        ascii_hostname = hostname.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    ascii_hostname = ascii_hostname.removesuffix(".")
    if len(ascii_hostname) > 253:
        return False
    return all(_DNS_LABEL_RE.match(label) for label in ascii_hostname.split("."))


def _canonical_origin(parsed):
    hostname = parsed.hostname
    host = f"[{hostname}]" if ":" in hostname else hostname
    if parsed.port is not None:
        return f"{parsed.scheme}://{host}:{parsed.port}"
    return f"{parsed.scheme}://{host}"


def validated_public_site_url(value):
    """Reduce PUBLIC_SITE_URL to a bare origin, or refuse it."""
    if _contains_invalid_characters(value):
        raise ValueError("PUBLIC_SITE_URL must be an absolute HTTP(S) URL")
    if "?" in value or "#" in value or ";" in value:
        raise ValueError("PUBLIC_SITE_URL must not contain credentials or suffixes")
    try:
        parsed = urlsplit(value)
    except ValueError as error:
        raise ValueError("PUBLIC_SITE_URL must be an absolute HTTP(S) URL") from error
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or not parsed.hostname
    ):
        raise ValueError("PUBLIC_SITE_URL must be an absolute HTTP(S) URL")
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("PUBLIC_SITE_URL must not contain credentials or suffixes")
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("PUBLIC_SITE_URL must have a valid port") from error
    if parsed.netloc.endswith(":") or (port is not None and port < 1):
        raise ValueError("PUBLIC_SITE_URL must have a valid port")
    if not _is_valid_hostname(parsed.hostname):
        raise ValueError("PUBLIC_SITE_URL must have a valid hostname")
    return _canonical_origin(parsed)


def validated_sandbox_url(value):
    """Return the practice village entry URL, or "" when none is published.

    The village runs as a separate service. Only its bare origin is accepted;
    the fixed `/sandbox` entry path is appended here so a template never
    interpolates an operator-supplied path.
    """
    normalized = "" if value is None else str(value).strip()
    if not normalized:
        return ""
    try:
        origin = validated_public_site_url(normalized)
    except ValueError as error:
        raise ValueError("OPENLEG_SANDBOX_URL must be a bare HTTP(S) origin") from error
    return origin + "/sandbox"


def validated_matomo_site_id(value):
    """Return the cookieless Matomo site id, or refuse a malformed one.

    An empty value disables tracking entirely. A configured value must be a
    positive integer without padding, because it is interpolated into an
    inline script on every rendered page.
    """
    normalized = "" if value is None else str(value).strip()
    if normalized and (not normalized.isdigit() or normalized.startswith("0")):
        raise ValueError("MATOMO_SITE_ID must be a positive integer")
    return normalized


def validated_trusted_proxy_hops(value):
    """Return 0 or 1 for the OPENLEG_TRUSTED_PROXY_HOPS value, or refuse it.

    Only the exact strings "0"/"1" and the exact ints 0/1 are accepted.
    Booleans, whitespace, empty strings and higher hop counts all fail closed,
    because forwarded-header trust is only safe behind a known topology.
    """
    if type(value) is int and value in (0, 1):
        return value
    if type(value) is str and value in ("0", "1"):
        return int(value)
    raise ValueError("OPENLEG_TRUSTED_PROXY_HOPS must be 0 or 1")


# Values published in .env.example and SECURITY.md. Anyone can read them, so a
# session or operator webhook signed with one of them is forgeable.
PLACEHOLDER_SECRET_KEYS = frozenset(
    {"your-secret-key-here", "generate-a-strong-random-key-here"}
)


def validated_secret_key(value):
    """Return SECRET_KEY, or refuse a value copied from the published examples."""
    key_text = (
        value.decode("utf-8", errors="replace")
        if isinstance(value, (bytes, bytearray))
        else str(value)
    )
    if key_text.strip() in PLACEHOLDER_SECRET_KEYS:
        raise ValueError("SECRET_KEY is a documented placeholder; set a random value")
    return value


def build_config(env=None, overrides=None):
    """The mapping create_app hands to Flask, from the environment and overrides.

    Cookie security has three sources, in order: an explicit override wins, then
    SESSION_COOKIE_SECURE from the environment, then an https APP_BASE_URL.

    Display-language strings are trimmed after applying overrides. Empty strings
    retain the German installation default; unsupported values are still refused
    by i18n initialization rather than silently changed to a supported language.
    """
    env = os.environ if env is None else env
    app_base_url = env.get("APP_BASE_URL", DEFAULT_APP_BASE_URL)
    secure_cookie_env = env.get("SESSION_COOKIE_SECURE")
    session_cookie_secure = app_base_url.startswith("https://")
    if secure_cookie_env is not None:
        session_cookie_secure = secure_cookie_env.strip().lower() in TRUTHY

    config = {
        "JSON_SORT_KEYS": False,
        "SECRET_KEY": env.get("SECRET_KEY") or os.urandom(32).hex(),
        "SESSION_COOKIE_SECURE": session_cookie_secure,
        "SESSION_COOKIE_HTTPONLY": True,
        "SESSION_COOKIE_SAMESITE": env.get("SESSION_COOKIE_SAMESITE", "Lax"),
        "PERMANENT_SESSION_LIFETIME": timedelta(
            seconds=int(env.get("PERMANENT_SESSION_LIFETIME", "3600"))
        ),
        "DASHBOARD_ACCESS_TOKEN_TTL_SECONDS": parse_ttl_seconds(
            env.get("DASHBOARD_ACCESS_TOKEN_TTL_SECONDS"), 900
        ),
        "DASHBOARD_EMAIL_TOKEN_TTL_SECONDS": parse_ttl_seconds(
            env.get("DASHBOARD_EMAIL_TOKEN_TTL_SECONDS"), 86_400
        ),
        "MAX_CONTENT_LENGTH": MAX_UPLOAD_BYTES,
        "APP_BASE_URL": app_base_url,
        "SITE_URL": app_base_url.rstrip("/"),
        "PUBLIC_SITE_URL": env.get("PUBLIC_SITE_URL", DEFAULT_PUBLIC_SITE_URL),
        "PUBLIC_ADDRESS_MOCK_FALLBACK": env.get(
            "OPENLEG_PUBLIC_ADDRESS_MOCK_FALLBACK", ""
        )
        .strip()
        .lower()
        in TRUTHY,
        "ALLOWED_HOSTS": env.get("ALLOWED_HOSTS", DEFAULT_ALLOWED_HOSTS).split(","),
        "TRUSTED_PROXY_HOPS": env.get("OPENLEG_TRUSTED_PROXY_HOPS", "0"),
        "ADMIN_EMAIL": env.get("ADMIN_EMAIL", DEFAULT_ADMIN_EMAIL),
        "CRON_SECRET": env.get("CRON_SECRET", "").strip(),
        "RATELIMIT_STORAGE_URI": env.get("REDIS_URL", DEFAULT_REDIS_URL),
        "MATOMO_SITE_ID": env.get("MATOMO_SITE_ID", "").strip(),
        "SANDBOX_URL": env.get("OPENLEG_SANDBOX_URL", "").strip(),
        "BABEL_DEFAULT_LOCALE": env.get("BABEL_DEFAULT_LOCALE", "de_CH"),
        "SITE_RELEASE_ENABLED": env.get("OPENLEG_SITE_RELEASE_ENABLED", "").lower()
        in TRUTHY,
        "SITE_TRANSLATIONS_APPROVED": env.get(
            "OPENLEG_SITE_TRANSLATIONS_APPROVED", ""
        ).lower()
        in TRUTHY,
        "VEREIN_ACCEPTING_APPLICATIONS": env.get(
            "VEREIN_ACCEPTING_APPLICATIONS", ""
        ).lower()
        in TRUTHY,
        **{
            key: env.get(key, "").strip()
            for key in (
                "VEREIN_FORMATION_DATE",
                "VEREIN_CONTACT_ADDRESS",
                "VEREIN_PRIVACY_VERSION",
                "VEREIN_STATUTES_URL",
                "VEREIN_DATA_CONTROLLER",
            )
        },
    }

    for key in (
        "OPENLEG_RELEASE_TAG",
        "OPENLEG_RELEASE_SHA",
        "OPENLEG_RELEASE_IMAGE_DIGEST",
    ):
        config[key] = env.get(key, "")

    if overrides:
        config.update(overrides)
        if "APP_BASE_URL" in overrides and "SITE_URL" not in overrides:
            config["SITE_URL"] = overrides["APP_BASE_URL"].rstrip("/")
        if (
            "SESSION_COOKIE_SECURE" not in overrides
            and secure_cookie_env is None
            and config["APP_BASE_URL"].startswith("https://")
        ):
            config["SESSION_COOKIE_SECURE"] = True

    production = env.get("FLASK_ENV", "").strip().lower() == "production" or config[
        "APP_BASE_URL"
    ].startswith("https://")
    if production and not config.get("TESTING"):
        configured_key = (overrides or {}).get("SECRET_KEY", env.get("SECRET_KEY"))
        if (
            not isinstance(configured_key, str)
            or len(configured_key.strip()) < 32
            or configured_key.strip() in PLACEHOLDER_SECRET_KEYS
        ):
            raise ValueError(
                "Production requires an explicit SECRET_KEY of at least 32 characters"
            )

    config["SECRET_KEY"] = validated_secret_key(config["SECRET_KEY"])
    config["TRUSTED_PROXY_HOPS"] = validated_trusted_proxy_hops(
        config["TRUSTED_PROXY_HOPS"]
    )

    locale = config["BABEL_DEFAULT_LOCALE"]
    if isinstance(locale, str):
        config["BABEL_DEFAULT_LOCALE"] = locale.strip() or "de_CH"

    config["RELEASE_IDENTITY"] = release_identity.from_config(config)
    return config
