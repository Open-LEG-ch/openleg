# SPDX-License-Identifier: AGPL-3.0-or-later
"""Swisseldex Datahub SDAT retrieval over FTP with explicit TLS (ftpes://).

Pulls the SDAT files a VNB drops into our Datahub outbox at
``datahub.swisseldex.ch`` and stores them under a local directory. Parsing and
ingestion stay in :mod:`meter_data`; this module only moves bytes.

Credentials come from the environment (see ``.env.example``) and never appear
in logs or reprs. Downloaded files hold real citizen metering data, so the
default local directory sits under the gitignored ``data/`` tree.

Manual run: ``python scripts/fetch_sdat.py``
"""

import ftplib
import logging
import os
import ssl
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_HOST = "datahub.swisseldex.ch"
DEFAULT_PORT = 21
DEFAULT_REMOTE_DIR = "/"
DEFAULT_LOCAL_DIR = "data/sdat"
DEFAULT_TIMEOUT = 60
DEFAULT_RETRIES = 2
MAX_RECURSION_DEPTH = 8

_TRUE_VALUES = {"1", "true", "yes", "on"}


class ConfigError(RuntimeError):
    """Invalid Datahub settings with guidance safe to log."""


class TransferError(RuntimeError):
    """A download cannot be proven complete."""


class SessionLost(RuntimeError):
    """The Datahub session broke and could not be re-established."""


class LocalStorageError(RuntimeError):
    """The local disk refused a download while the session stayed healthy."""


@dataclass(repr=False)
class DatahubConfig:
    """Connection settings for the Swisseldex Datahub FTPS endpoint."""

    user: str
    password: str = field(repr=False)
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    remote_dir: str = DEFAULT_REMOTE_DIR
    local_dir: str = DEFAULT_LOCAL_DIR
    timeout: int = DEFAULT_TIMEOUT
    retries: int = DEFAULT_RETRIES
    passive: bool = True
    ca_bundle: str | None = None

    def __repr__(self) -> str:  # pragma: no cover - trivial, but keeps secrets out
        return (
            f"DatahubConfig(host={self.host!r}, port={self.port!r}, "
            f"remote_dir={self.remote_dir!r}, local_dir={self.local_dir!r}, "
            f"password=***)"
        )


@dataclass
class RemoteFile:
    """One file listed in the Datahub outbox.

    ``path`` is the location relative to the configured remote directory and
    equals ``name`` for a flat outbox. Subdirectories are mirrored under the
    local download directory.
    """

    name: str
    size: int = 0
    modified: datetime | None = None
    path: str = ""

    def __post_init__(self) -> None:
        if self.modified is not None and self.modified.utcoffset() is None:
            self.modified = self.modified.replace(tzinfo=UTC)
        if not self.path:
            self.path = self.name


def _flag(env: dict[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in _TRUE_VALUES


def _int(env: dict[str, str], key: str, default: int) -> int:
    raw = (env.get(key) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        logger.warning("[SDAT] %s ist keine Zahl, nutze %s", key, default)
        return default


def load_config(env: dict[str, str] | None = None) -> DatahubConfig:
    """Build a config from environment variables.

    Raises:
        ConfigError: if credentials are missing or a setting would disable TLS verification.
    """
    env = dict(os.environ if env is None else env)

    if not _flag(env, "SWISSELDEX_FTPS_VERIFY_TLS", True):
        raise ConfigError(
            "Die TLS-Prüfung ist für den Datahub erforderlich. "
            "Entfernen Sie SWISSELDEX_FTPS_VERIFY_TLS. "
            "Verwenden Sie SWISSELDEX_FTPS_CA_BUNDLE für eine private CA."
        )

    user = (env.get("SWISSELDEX_FTPS_USER") or "").strip()
    password = env.get("SWISSELDEX_FTPS_PASSWORD") or ""
    missing = [
        key
        for key, value in (
            ("SWISSELDEX_FTPS_USER", user),
            ("SWISSELDEX_FTPS_PASSWORD", password),
        )
        if not value
    ]
    if missing:
        raise ConfigError(
            "Datahub-Zugangsdaten fehlen: "
            + ", ".join(missing)
            + ". Bitte in .env eintragen (Vorlage: .env.example)."
        )

    return DatahubConfig(
        user=user,
        password=password,
        host=(env.get("SWISSELDEX_FTPS_HOST") or DEFAULT_HOST).strip(),
        port=_int(env, "SWISSELDEX_FTPS_PORT", DEFAULT_PORT),
        remote_dir=(
            env.get("SWISSELDEX_FTPS_REMOTE_DIR") or DEFAULT_REMOTE_DIR
        ).strip(),
        local_dir=(env.get("SWISSELDEX_SDAT_DIR") or DEFAULT_LOCAL_DIR).strip(),
        timeout=_int(env, "SWISSELDEX_FTPS_TIMEOUT", DEFAULT_TIMEOUT),
        retries=max(0, _int(env, "SWISSELDEX_FTPS_RETRIES", DEFAULT_RETRIES)),
        passive=_flag(env, "SWISSELDEX_FTPS_PASSIVE", True),
        ca_bundle=(env.get("SWISSELDEX_FTPS_CA_BUNDLE") or "").strip() or None,
    )


class _SessionReusingFTP_TLS(ftplib.FTP_TLS):
    """FTP_TLS that resumes the control-channel TLS session on data channels.

    Many managed FTPS endpoints (the Datahub included) require the data
    connection to resume the control connection's TLS session and drop
    transfers otherwise. Python's stdlib does not do this on its own.
    """

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            session = getattr(self.sock, "session", None)
            conn = self.context.wrap_socket(
                conn, server_hostname=self.host, session=session
            )
        return conn, size


def _build_ssl_context(config: DatahubConfig) -> ssl.SSLContext:
    if config.ca_bundle is None:
        return ssl.create_default_context()
    try:
        return ssl.create_default_context(cafile=config.ca_bundle)
    except OSError:
        raise ConfigError(
            "Prüfen Sie, ob die PEM-Datei für SWISSELDEX_FTPS_CA_BUNDLE "
            "existiert, lesbar ist und Zertifikate enthält."
        ) from None


def connect(config: DatahubConfig) -> ftplib.FTP_TLS:
    """Open an authenticated FTPS session with an encrypted data channel."""
    client = _SessionReusingFTP_TLS(context=_build_ssl_context(config))
    try:
        client.connect(host=config.host, port=config.port, timeout=config.timeout)
        client.auth()
        client.login(user=config.user, passwd=config.password)
        client.prot_p()
        client.set_pasv(config.passive)
    except Exception:
        client.close()
        raise
    logger.info("[SDAT] Verbunden mit %s:%s", config.host, config.port)
    return client


def _strip_dir_prefix(raw: str, remote_dir: str | None) -> str:
    """Drop the listed directory prefix some servers prepend in NLST output."""
    name = raw.strip()
    for prefix in filter(
        None, (remote_dir, remote_dir and remote_dir.rstrip("/"), ".")
    ):
        marker = prefix if prefix.endswith("/") else prefix + "/"
        if name.startswith(marker):
            return name[len(marker) :]
    return name


def _is_safe_name(name: str) -> bool:
    """Reject anything that could write outside the download directory."""
    if not name or name in (".", ".."):
        return False
    if any(ord(character) < 32 or ord(character) == 127 for character in name):
        return False
    if "/" in name or "\\" in name or "\x00" in name:
        return False
    return ".." not in name


def _is_safe_relpath(path: str) -> bool:
    """Every segment of a remote path must be a safe file or folder name."""
    segments = path.split("/")
    return bool(segments) and all(_is_safe_name(segment) for segment in segments)


def _parse_mlsd_time(value: str | None) -> datetime | None:
    if not value:
        return None
    # MDTM und die MLSD-Fact "modify" liefern UTC (RFC 3659). Ohne explizite
    # tzinfo vergleicht sich der Wert später gegen eine lokale Zeit und das
    # Fenster von --since-days verschiebt sich um den Offset.
    for fmt in ("%Y%m%d%H%M%S", "%Y%m%d%H%M%S.%f"):
        try:
            return datetime.strptime(value.strip(), fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _list_via_nlst(client, remote_dir: str | None) -> list[RemoteFile]:
    entries = []
    for raw in client.nlst():
        name = _strip_dir_prefix(raw, remote_dir)
        if not _is_safe_name(name):
            logger.warning("[SDAT] Eintrag übersprungen (unsicherer Name): %r", raw)
            continue
        size = 0
        modified = None
        try:
            size = int(client.size(name) or 0)
        except (*ftplib.all_errors, ValueError, TypeError):
            pass
        try:
            modified = _parse_mlsd_time(client.sendcmd(f"MDTM {name}").split()[-1])
        except (*ftplib.all_errors, IndexError):
            pass
        entries.append(RemoteFile(name=name, size=size, modified=modified))
    return entries


def _walk_mlsd(
    client, base: str = "", *, recursive: bool = False, depth: int = 0
) -> list[RemoteFile]:
    """List one directory via MLSD, optionally descending into subfolders."""
    entries: list[RemoteFile] = []
    subdirs: list[str] = []

    for name, facts in client.mlsd(path=base or ".", facts=["type", "size", "modify"]):
        kind = facts.get("type", "file")
        if kind in ("cdir", "pdir"):
            continue
        if not _is_safe_name(name):
            logger.warning("[SDAT] Eintrag übersprungen (unsicherer Name): %r", name)
            continue
        relative = f"{base}/{name}" if base else name
        if kind == "dir":
            subdirs.append(relative)
            continue
        if kind != "file":
            continue
        try:
            size = int(facts.get("size") or 0)
        except ValueError:
            size = 0
        entries.append(
            RemoteFile(
                name=name,
                size=size,
                modified=_parse_mlsd_time(facts.get("modify")),
                path=relative,
            )
        )

    if recursive and depth < MAX_RECURSION_DEPTH:
        for subdir in subdirs:
            try:
                entries.extend(
                    _walk_mlsd(client, subdir, recursive=True, depth=depth + 1)
                )
            except ftplib.all_errors as exc:
                # One unreadable folder must not cost us the rest of the outbox.
                logger.warning("[SDAT] Verzeichnis %s nicht lesbar: %s", subdir, exc)
    elif subdirs and recursive:
        logger.warning(
            "[SDAT] Maximale Tiefe %s erreicht, Unterverzeichnisse ausgelassen: %s",
            MAX_RECURSION_DEPTH,
            ", ".join(subdirs),
        )
    elif subdirs and not recursive:
        logger.info(
            "[SDAT] %s Unterverzeichnis(se) übersprungen, --recursive nutzen: %s",
            len(subdirs),
            ", ".join(subdirs),
        )

    return entries


def list_remote_files(
    client, remote_dir: str | None = None, recursive: bool = False
) -> list[RemoteFile]:
    """List the files in the outbox, newest first.

    Prefers MLSD (size and timestamp in one round trip) and falls back to
    NLST + SIZE/MDTM on servers that do not implement it. The NLST fallback
    covers the configured directory only and cannot recurse.
    """
    if remote_dir:
        client.cwd(remote_dir)

    try:
        entries = _walk_mlsd(client, recursive=recursive)
    except (ftplib.error_perm, ftplib.error_proto, AttributeError):
        if recursive:
            logger.warning("[SDAT] MLSD nicht unterstützt, --recursive wird ignoriert")
        else:
            logger.info("[SDAT] MLSD nicht unterstützt, nutze NLST")
        entries = _list_via_nlst(client, remote_dir)

    return sort_newest_first(entries)


def sort_newest_first(entries: Iterable[RemoteFile]) -> list[RemoteFile]:
    """Newest modification time first; entries without a timestamp sort last."""
    return sorted(
        entries,
        key=lambda f: (
            f.modified is not None,
            f.modified or datetime.min.replace(tzinfo=UTC),
            f.name,
        ),
        reverse=True,
    )


def plan_transfers(
    remote_files: Iterable[RemoteFile],
    local_sizes: dict[str, int],
    *,
    since: datetime | None = None,
    limit: int | None = None,
    pattern: str | None = None,
    force: bool = False,
) -> tuple[list[RemoteFile], list[str]]:
    """Decide which remote files to download. Pure and deterministic.

    No client, no writes, no filesystem reads: ``local_sizes`` carries the
    only local facts the decision needs, mapping each remote path that
    already exists locally to its size in bytes. Applies the pattern,
    timestamp, safe-path, existing-file and force rules; files without a
    modified timestamp stay eligible so an unavailable timestamp cannot hide
    a delivery. ``limit`` applies last, after all filtering. Returns
    ``(pending, skipped)`` where ``skipped`` holds the paths of files
    already present locally at the advertised size.
    """
    candidates = list(remote_files)
    if pattern:
        candidates = [f for f in candidates if _matches(f.name, pattern)]
    if since is not None:
        candidates = [
            f for f in candidates if f.modified is None or f.modified >= since
        ]

    pending: list[RemoteFile] = []
    skipped: list[str] = []
    for remote in candidates:
        if not _is_safe_relpath(remote.path):
            logger.warning("[SDAT] Pfad übersprungen (unsicher): %r", remote.path)
            continue
        if not force and _already_downloaded(local_sizes.get(remote.path), remote):
            skipped.append(remote.path)
            continue
        pending.append(remote)

    if limit is not None and limit >= 0:
        dropped = pending[limit:]
        pending = pending[:limit]
        if dropped:
            logger.info(
                "[SDAT] %s weitere Dateien wegen --limit ausgelassen", len(dropped)
            )

    return pending, skipped


def download_file(client, remote: RemoteFile, target: Path) -> int:
    """Download and verify one file atomically. Returns the byte count written.

    Raises:
        LocalStorageError: the local disk refused the file while no transfer
            was in flight, so the Datahub session stays usable. A write that
            fails mid-stream is not local news: it aborts the transfer and
            leaves the control channel out of step like any other break.
        TransferError: the download cannot be proven complete.
    """
    partial = target.with_name(target.name + ".part")
    written = 0
    opened = False
    try:
        try:
            with open(partial, "wb") as handle:
                opened = True

                def write_chunk(chunk: bytes) -> None:
                    nonlocal written
                    written += len(chunk)
                    handle.write(chunk)

                client.retrbinary(f"RETR {remote.path}", write_chunk)
        except OSError as exc:
            # Nur ein gescheitertes Öffnen ist rein lokal. Danach läuft ein
            # Transfer, und ein Riss mittendrin lässt den Kontrollkanal
            # ausser Tritt zurück wie jeder andere Abbruch auch.
            if opened:
                raise
            raise LocalStorageError(f"{partial} nicht schreibbar: {exc}") from exc
        expected = remote.size
        if not expected:
            try:
                expected = int(client.size(remote.path) or 0)
            except (*ftplib.all_errors, AttributeError, TypeError, ValueError):
                expected = 0
        if not expected:
            raise TransferError(f"Remote-Grösse für {remote.path} nicht verifizierbar.")
        if written != expected:
            raise TransferError(
                f"Download unvollständig für {remote.path}: "
                f"{written} statt {expected} Bytes."
            )
        remote.size = expected
        try:
            os.replace(partial, target)
        except OSError as exc:
            # Der Transfer ist durch und quittiert, nur das Umbenennen scheitert.
            raise LocalStorageError(f"{target} nicht ersetzbar: {exc}") from exc
        return written
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def _reconnect(client, config: DatahubConfig):
    """Replace a broken session with a fresh one, positioned as before.

    A transfer that dies mid-RETR leaves the control channel out of step: the
    transfer response stays unread, so every later command reads the wrong
    reply or runs into the half-closed TLS socket. ftplib cannot resynchronise
    a session in that state, and the errors that follow say nothing about the
    files they name. A new session is the only recovery, and it has to be put
    back into the configured remote directory because every remote path is
    relative to it.

    Raises:
        ConfigError: if TLS settings prevent opening a new session.
        SessionLost: if a new session cannot be opened.
    """
    try:
        client.close()
    except Exception as exc:  # pragma: no cover - closing a dead socket may throw
        logger.debug("[SDAT] Alte Sitzung liess sich nicht sauber schliessen: %s", exc)
    fresh = None
    try:
        fresh = connect(config)
        if config.remote_dir:
            fresh.cwd(config.remote_dir)
    except ConfigError:
        raise
    except Exception as exc:
        if fresh is not None:
            # Eine offene Sitzung, die von hier an niemand mehr erreicht,
            # belegt auf dem Datahub bis zum Server-Timeout einen Platz.
            try:
                fresh.close()
            except Exception as close_exc:  # pragma: no cover - dead socket
                logger.debug("[SDAT] Neue Sitzung blieb offen: %s", close_exc)
        raise SessionLost(str(exc) or exc.__class__.__name__) from exc
    return fresh


def _download_with_retry(
    client, config: DatahubConfig, remote: RemoteFile, target: Path, *, attempts: int
):
    """Download one file, opening a fresh session between attempts.

    Returns:
        ``(client, written)`` — the session to keep using, which is a new one
        whenever an attempt had to reconnect, and the byte count written.

    Raises:
        LocalStorageError: at once, without touching the session.
        SessionLost: if the session cannot be re-established.
        Exception: the last transfer error once the attempts are spent.
    """
    for attempt in range(1, attempts + 1):
        try:
            return client, download_file(client, remote, target)
        except LocalStorageError:
            # Nicht der Datahub, sondern die lokale Platte. Eine gesunde
            # Sitzung dafür wegzuwerfen macht die Datei nicht schreibbar und
            # kostet beim nächsten Fehler den ganzen Rest des Laufs.
            raise
        except Exception as exc:
            if attempt >= attempts:
                raise
            logger.warning(
                "[SDAT] Versuch %s/%s für %s fehlgeschlagen (%s), neue Sitzung",
                attempt,
                attempts,
                remote.path,
                exc,
            )
            client = _reconnect(client, config)


def fetch_latest(
    config: DatahubConfig | None = None,
    *,
    client=None,
    since: datetime | None = None,
    limit: int | None = None,
    pattern: str | None = None,
    recursive: bool = False,
    force: bool = False,
    dry_run: bool = False,
    delete_remote: bool = False,
) -> dict:
    """Download SDAT files from the Datahub outbox into ``config.local_dir``.

    Args:
        config: connection settings; loaded from the environment when omitted.
        client: an open FTP client; one is opened and closed when omitted. An
            own connection is re-opened after a broken transfer and each file
            gets ``config.retries`` further attempts; an injected client stays
            untouched and each file gets a single attempt.
        since: only take files modified at or after this time; files without a
            modified timestamp are included so an unavailable timestamp cannot
            hide a delivery.
        limit: only take the N newest files.
        pattern: glob matched against the file name (for example ``*.xml``).
        recursive: also descend into subfolders of the remote directory.
        force: re-download files that already exist locally.
        dry_run: list what would be downloaded, write nothing.
        delete_remote: delete each file on the Datahub after a successful
            download. Off by default: the outbox is the only copy until the
            local file is verified.

    Returns:
        A summary dict with the keys ``listed``, ``pending``, ``downloaded``,
        ``skipped``, ``failed``, ``deleted`` and ``bytes``.
    """
    config = config or load_config()
    owns_client = client is None
    if owns_client:
        client = connect(config)

    local_dir = Path(config.local_dir)
    summary: dict = {
        "local_dir": str(local_dir),
        "listed": 0,
        "pending": [],
        "downloaded": [],
        "skipped": [],
        "failed": [],
        "deleted": [],
        "bytes": 0,
    }

    try:
        remote_files = list_remote_files(client, config.remote_dir, recursive=recursive)
        summary["listed"] = len(remote_files)

        local_sizes = _local_file_sizes(local_dir, remote_files)
        pending, skipped = plan_transfers(
            remote_files,
            local_sizes,
            since=since,
            limit=limit,
            pattern=pattern,
            force=force,
        )
        summary["skipped"].extend(skipped)
        summary["pending"] = [f.path for f in pending]
        if dry_run:
            return summary

        # Ohne eigene Verbindung gehört die Sitzung dem Aufrufer: dann darf
        # sie hier nicht ersetzt werden und jede Datei hat genau einen Versuch.
        attempts = max(1, config.retries + 1) if owns_client else 1

        for index, remote in enumerate(pending):
            target = _target_for(local_dir, remote)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                client, written = _download_with_retry(
                    client, config, remote, target, attempts=attempts
                )
                summary["bytes"] += written
                summary["downloaded"].append(remote.path)
                logger.info("[SDAT] Geladen: %s", remote.path)
            except SessionLost as exc:
                # Der Datahub ist nicht mehr erreichbar. Weiterzulaufen hiesse,
                # jede offene Datei gegen eine tote Sitzung zu werfen und sie
                # mit einem Fehler zu melden, der nichts über sie aussagt.
                remaining = [f.path for f in pending[index:]]
                summary["failed"].extend(remaining)
                logger.error(
                    "[SDAT] Datahub-Sitzung verloren (%s), %s Datei(en) offen. "
                    "Der nächste Lauf holt sie nach.",
                    exc,
                    len(remaining),
                )
                break
            except ConfigError:
                raise
            except Exception as exc:
                summary["failed"].append(remote.path)
                logger.error(
                    "[SDAT] Download fehlgeschlagen für %s: %s", remote.path, exc
                )
                continue

            if delete_remote:
                # Nur löschen, wenn der lokale Stand nachweislich vollständig
                # ist. Ein Server kann den Datenkanal früh schliessen, ohne zu
                # melden; dann sieht der Transfer erfolgreich aus und nur die
                # Bytezahl verrät ihn. Die Datahub-Kopie ist die einzige andere
                # Kopie dieser Lieferung, darum ist Behalten der sichere Fehler.
                if not _transfer_is_complete(remote, written):
                    logger.error(
                        "[SDAT] %s bleibt auf dem Datahub: %s statt %s Bytes.",
                        remote.path,
                        written,
                        remote.size,
                    )
                    continue
                try:
                    client.delete(remote.path)
                    summary["deleted"].append(remote.path)
                except Exception as exc:
                    logger.error(
                        "[SDAT] Löschen auf dem Datahub fehlgeschlagen für %s: %s",
                        remote.path,
                        exc,
                    )

        summary["pending"] = []
        return summary
    finally:
        if owns_client:
            try:
                client.quit()
            except Exception:
                client.close()


def _transfer_is_complete(remote: RemoteFile, written: int) -> bool:
    """Ist die lokale Datei nachweislich vollständig?

    Ohne gemeldete Grösse gibt es nichts zu vergleichen. Dann gilt der Transfer
    als unbestätigt: die Datei bleibt auf dem Datahub liegen, statt auf ein
    Versprechen hin gelöscht zu werden.
    """
    if not remote.size:
        return False
    return written == remote.size


def _target_for(local_dir: Path, remote: RemoteFile) -> Path:
    """Local destination, mirroring the remote subfolder layout."""
    return local_dir.joinpath(*remote.path.split("/"))


def _matches(name: str, pattern: str) -> bool:
    from fnmatch import fnmatch

    return fnmatch(name.lower(), pattern.lower())


def _local_file_sizes(
    local_dir: Path, remote_files: Iterable[RemoteFile]
) -> dict[str, int]:
    """Filesystem effect: sizes of the local files a plan would compare against.

    Collects the minimal facts :func:`plan_transfers` needs so the plan itself
    stays free of filesystem reads: for each safe remote path, the size of the
    matching local target when it exists. Unsafe paths are never resolved, so
    no stat can escape the download directory.
    """
    sizes: dict[str, int] = {}
    for remote in remote_files:
        if not _is_safe_relpath(remote.path):
            continue
        try:
            sizes[remote.path] = _target_for(local_dir, remote).stat().st_size
        except OSError:
            continue
    return sizes


def _already_downloaded(local_size: int | None, remote: RemoteFile) -> bool:
    """A local file counts as done when it exists at the advertised size.

    ``local_size`` is ``None`` when no local file exists for the remote path.
    """
    if local_size is None:
        return False
    if not remote.size:
        logger.info("[SDAT] Remote-Grösse unbekannt, lade %s erneut", remote.name)
        return False
    if local_size != remote.size:
        logger.info("[SDAT] %s hat sich geändert, lade erneut", remote.name)
        return False
    return True
