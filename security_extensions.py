# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared Flask security extensions used across blueprints."""

import hmac
import logging
from heapq import heappop, heappush
from threading import Lock
from time import monotonic
from weakref import WeakKeyDictionary

from flask import current_app, has_request_context, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from limits import RateLimitItemPerDay, RateLimitItemPerHour
from limits.errors import StorageError
from limits.storage import MemoryStorage, RedisStorage
from psycopg2 import Error as DatabaseError
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

# Surface classes (#524). Jede Klasse hat eine benannte Grenze mit Begründung;
# Routen dekorieren mit diesen Konstanten, nie mit magischen Strings.
#
# ANONYMOUS_READ: oeffentliche Leseflaechen (Verzeichnisse, Rangliste,
# Gemeindeprofile, API-Doku, oeffentliche API-GETs). Grosszuegig: kein
# Mensch und kein geteiltes Frontend stoesst hier an; Scraping- und
# Missbrauchsmuster schon.
RATE_LIMIT_ANONYMOUS_READ = "240 per minute"
# CALCULATOR: Rechen-POSTs, die pro Anfrage Geoencoder- oder Datenabfragen
# ausloesen koennen. Enger, aber weit ueber interaktiver Nutzung.
RATE_LIMIT_CALCULATOR = "30 per minute"
# RETRY_HINT (#524): die kuerzeste angewandte Regelung gouverniert; ein
# frueher Retry-after kann hoechstens eine weitere 429 kosten.
RATE_LIMIT_RETRY_AFTER_SECONDS = 60


class RedisFallbackLoggingLimiter(Limiter):
    def __init__(self, *args, **kwargs):
        self._fallback_lock = Lock()
        self._backend_unavailable = False
        super().__init__(*args, **kwargs)

    # Flask-Limiter 4.1.1 has no transition hook. It assigns this flag in
    # both request and response handling and owns the recovery probe/backoff.
    @property
    def _storage_dead(self) -> bool:
        return self._backend_unavailable

    @_storage_dead.setter
    def _storage_dead(self, value: bool) -> None:
        with self._fallback_lock:
            if self._backend_unavailable == value:
                return
            self._backend_unavailable = value
            if self.initialized and isinstance(self.storage, RedisStorage):
                if value:
                    logger.warning("[SECURITY] RATE_LIMIT_REDIS_FALLBACK_ACTIVE")
                else:
                    logger.info("[SECURITY] RATE_LIMIT_REDIS_RECOVERED")


limiter = RedisFallbackLoggingLimiter(
    get_remote_address,
    default_limits=["500 per hour"],
    strategy="fixed-window",
    # Fail open (#524, im Einklang mit #529): ist der Speicher (Redis)
    # unerreichbar, weicht der Limiter auf prozesslokalen Speicher aus,
    # statt Anfragen fehlschlagen zu lassen. Ein Bewohner wird nie wegen
    # eines Cache-Ausfalls ausgesperrt.
    in_memory_fallback_enabled=True,
)


def rate_limit(rule: str):
    """Decorate a route with a required Flask-Limiter rule."""
    return limiter.limit(rule)


_RECIPIENT_MAIL_LIMITS = (RateLimitItemPerHour(3), RateLimitItemPerDay(8))
_RECIPIENT_MAIL_LOCK = Lock()
_RECIPIENT_MAIL_CLEANUP_BATCH = 64
_RECIPIENT_MAIL_MAX_WINDOWS = 65_536
_RESERVE_MAIL_SCRIPT = """
local capped = false
for i, key in ipairs(KEYS) do
    local count = tonumber(redis.call("GET", key) or "0")
    if redis.call("TTL", key) == -1 then
        redis.call("EXPIRE", key, ARGV[2 * i])
    end
    if count >= tonumber(ARGV[2 * i - 1]) then
        capped = true
    end
end
if capped then
    return {}
end
local expirations = {}
for i, key in ipairs(KEYS) do
    redis.call("SET", key, 0, "EX", ARGV[2 * i], "NX")
    redis.call("INCR", key)
    expirations[i] = redis.call("PEXPIRETIME", key)
end
return expirations
"""
# The expiry identifies the fixed window even if a request spans its rollover.
_RELEASE_MAIL_SCRIPT = """
for i, key in ipairs(KEYS) do
    if redis.call("PEXPIRETIME", key) == tonumber(ARGV[i])
        and tonumber(redis.call("GET", key) or "0") > 0 then
        redis.call("DECR", key)
    end
end
"""


class _RecipientMailMemory:
    """Process-local fixed windows, accessed under _RECIPIENT_MAIL_LOCK."""

    def __init__(self):
        self.counters: dict[str, tuple[int, float]] = {}
        self.expirations: list[tuple[float, str]] = []

    def reserve(self, windows):
        now = monotonic()
        for _ in range(_RECIPIENT_MAIL_CLEANUP_BATCH):
            if not self.expirations or self.expirations[0][0] > now:
                break
            expiry, key = heappop(self.expirations)
            # A request can renew an expired counter before cleanup reaches it.
            if self.counters.get(key, (0, None))[1] == expiry:
                del self.counters[key]

        updates = {}
        new_expirations = []
        for key, limit in windows:
            count, expiry = self.counters.get(key, (0, now))
            if expiry <= now:
                count, expiry = 0, now + limit.get_expiry()
                new_expirations.append((expiry, key))
            if count >= limit.amount:
                return []
            updates[key] = (count + 1, expiry)

        # Keep existing windows enforceable even when the store is full.
        if len(self.expirations) + len(new_expirations) > _RECIPIENT_MAIL_MAX_WINDOWS:
            return []
        for expiration in new_expirations:
            heappush(self.expirations, expiration)
        self.counters.update(updates)
        return [(key, expiry) for key, (_, expiry) in updates.items()]

    def release(self, windows):
        now = monotonic()
        for key, expiry in windows:
            if expiry > now:
                count, current_expiry = self.counters.get(key, (0, now))
                if count > 0 and current_expiry == expiry:
                    self.counters[key] = (count - 1, expiry)


# Keep the configured memory backend and Flask-Limiter fallback independent.
_RECIPIENT_MAIL_MEMORY: WeakKeyDictionary[MemoryStorage, _RecipientMailMemory] = (
    WeakKeyDictionary()
)


def _reserve_mail_windows(storage, windows):
    if isinstance(storage, RedisStorage):
        keys = [storage.prefixed_key(key) for key, _ in windows]
        args = [
            value
            for _, limit in windows
            for value in (limit.amount, limit.get_expiry())
        ]
        expirations = storage.get_connection().eval(
            _RESERVE_MAIL_SCRIPT, len(keys), *keys, *args
        )
        return list(zip(keys, expirations))
    if isinstance(storage, MemoryStorage):
        with _RECIPIENT_MAIL_LOCK:
            memory = _RECIPIENT_MAIL_MEMORY.get(storage)
            if memory is None:
                memory = _RECIPIENT_MAIL_MEMORY[storage] = _RecipientMailMemory()
            return memory.reserve(windows)
    return []


def _release_mail_windows(storage, windows):
    if isinstance(storage, RedisStorage):
        keys, expirations = zip(*windows)
        storage.get_connection().eval(
            _RELEASE_MAIL_SCRIPT, len(keys), *keys, *expirations
        )
    elif isinstance(storage, MemoryStorage):
        with _RECIPIENT_MAIL_LOCK:
            memory = _RECIPIENT_MAIL_MEMORY.get(storage)
            if memory is not None:
                memory.release(windows)


def _postgres_lower(email, cursor=None):
    if cursor is not None:
        cursor.execute("SELECT LOWER(%s) AS email", (email,))
        return cursor.fetchone()["email"]

    import database as db

    with db.get_connection() as conn, conn.cursor() as cur:
        return _postgres_lower(email, cur)


class RecipientMailAttempt:
    """Return unused quota on exit, using the original backend and windows."""

    def __init__(self, *, verein_application=False, purpose=None):
        self.verein_application = verein_application
        self.purpose = purpose
        self.capped = False
        self._storage = None
        self._windows = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.release()

    def _log_target(self):
        return self.purpose or (
            request.endpoint if has_request_context() else "<no request>"
        )

    def reserve(self, email: str, *, cursor=None) -> bool:
        """Reserve one mail delivery without exposing its quota in HTTP."""
        if not limiter.enabled or limiter not in current_app.extensions.get(
            "limiter", ()
        ):
            return True

        secret = current_app.secret_key
        if isinstance(secret, str):
            secret = secret.encode()
        # Use Flask-Limiter's selected backend, including an active memory fallback.
        # Direct storage calls keep recipient quotas out of response headers.
        storage = limiter.limiter.storage
        try:
            submitted = email.strip()
            # PostgreSQL and Python lower() can differ on Unicode (e.g. final sigma).
            address = (
                submitted.lower()
                if submitted.isascii()
                else _postgres_lower(submitted, cursor)
            )
            identities = [("public-mail-recipient", address)]
            if self.verein_application:
                identities.append(("verein-mail-application", submitted.casefold()))

            windows = []
            for scope, identity in identities:
                key = hmac.digest(
                    secret, f"{scope}:{identity}".encode(), "sha256"
                ).hex()
                windows.extend(
                    (limit.key_for(scope, key), limit)
                    for limit in _RECIPIENT_MAIL_LIMITS
                )
            self._windows = _reserve_mail_windows(storage, windows)
            if not self._windows:
                self.capped = True
                current_app.logger.warning(
                    "Recipient mail limit reached at %s",
                    self._log_target(),
                )
                return False
            self._storage = storage
        except (RedisError, StorageError, DatabaseError):
            current_app.logger.warning(
                "Recipient mail limiter unavailable at %s",
                self._log_target(),
            )
            if self.purpose:
                raise RuntimeError("Recipient mail limiter unavailable") from None
            return False
        return True

    def send(self, sender, *args, **kwargs):
        """Count the attempt even if the mail sender raises or reports failure."""
        self._windows = []
        return sender(*args, **kwargs)

    def release(self):
        windows, self._windows = self._windows, []
        if windows:
            try:
                _release_mail_windows(self._storage, windows)
            except (RedisError, StorageError):
                logging.getLogger(__name__).warning(
                    "Recipient mail quota release failed"
                )
