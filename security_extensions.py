# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared Flask security extensions used across blueprints."""

import logging
from threading import Lock

from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from limits.storage import RedisStorage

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
