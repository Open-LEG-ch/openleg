# SPDX-License-Identifier: AGPL-3.0-or-later
"""Persist bounded telemetry decisions outside the request connection pool."""

import os
import re
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from queue import Empty, Full, Queue
from select import POLLIN, POLLOUT, poll
from threading import Lock, Thread
from time import monotonic, sleep, time
from uuid import uuid4

import psycopg2
from flask import g, request
from limits.storage import MemoryStorage
from psycopg2.extensions import POLL_OK, POLL_READ, parse_dsn
from psycopg2.extras import Json, execute_values

import database
from security_extensions import limiter

_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,64}")
_BUDGET_CAP = 60
_WINDOW_SECONDS = 60
_QUEUE_SIZE = 256
_BATCH_SIZE = 32
_worker = None
_worker_lock = Lock()
_inherited_connections = []


def _reset_worker():
    # Keep an inherited connection alive so the child cannot end its parent's session.
    global _worker, _worker_lock
    if _worker is not None and _worker.connection is not None:
        _inherited_connections.append(_worker.connection)
    _worker = None
    _worker_lock = Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_worker)


def _wait_for_connection(conn, timeout):
    # Bound the client wait even when PostgreSQL cannot send a timeout.
    deadline = monotonic() + timeout
    while (state := conn.poll()) != POLL_OK:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        watcher = poll()
        watcher.register(conn, POLLIN if state == POLL_READ else POLLOUT)
        if not watcher.poll(remaining * 1000):
            raise TimeoutError


@dataclass
class _DropSummary:
    count: int
    first_at: datetime
    last_at: datetime

    def row(self):
        return (
            datetime.now(UTC),
            "TELEMETRY_AUDIT_DROPPED",
            "dropped",
            None,
            None,
            None,
            None,
            None,
            None,
            "",
            Json(
                {
                    "count": self.count,
                    "first_dropped_at": self.first_at.isoformat(),
                    "last_dropped_at": self.last_at.isoformat(),
                }
            ),
        )


class _UnconfirmedWrite(Exception):
    """PostgreSQL may have committed the batch."""


class _AuditWorker:
    def __init__(self):
        self.queue = Queue(maxsize=_QUEUE_SIZE)
        self.connection = None
        self._retry_at = 0
        self._retry_delay = 1
        self._drop_lock = Lock()
        self._drops = None
        self._pending_drops = None

    def submit(self, details, ip, storage, window):
        try:
            self.queue.put_nowait((details, ip, storage, window))
        except Full:
            self._drop(1)

    def _drop(self, count):
        with self._drop_lock:
            now = datetime.fromtimestamp(time(), UTC)
            if self._drops is None:
                self._drops = _DropSummary(count, now, now)
            else:
                self._drops.count += count
                self._drops.last_at = now

    def _collect_drops(self):
        # Producers can keep counting while the drain thread waits for PostgreSQL.
        with self._drop_lock:
            drops, self._drops = self._drops, None
        if self._pending_drops is None:
            self._pending_drops = drops
        elif drops is not None:
            self._pending_drops.count += drops.count
            self._pending_drops.last_at = drops.last_at

    def run(self):
        while True:
            try:
                batch = [self.queue.get(timeout=1)]
            except Empty:
                continue
            while len(batch) < _BATCH_SIZE:
                try:
                    batch.append(self.queue.get_nowait())
                except Empty:
                    break
            try:
                self._process(batch)
            finally:
                for _ in batch:
                    self.queue.task_done()

    def _process(self, batch):
        if monotonic() < self._retry_at:
            self._drop(len(batch))
            return
        rows = [row for decision in batch for row in self._budgeted_rows(*decision)]
        if not rows:
            return
        self._collect_drops()
        event_rows = [(*row, str(uuid4())) for row in rows]
        if self._pending_drops is not None:
            event_rows.append((*self._pending_drops.row(), str(uuid4())))

        unconfirmed = False
        while True:
            try:
                self._write(event_rows)
            except (_UnconfirmedWrite, psycopg2.Error, OSError, ValueError) as exc:
                if self.connection is not None:
                    self.connection.close()
                    self.connection = None
                delay = self._retry_delay
                self._retry_at = monotonic() + delay
                self._retry_delay = min(2 * delay, 30)
                unconfirmed = unconfirmed or isinstance(exc, _UnconfirmedWrite)
                if not unconfirmed:
                    self._drop(len(rows))
                    return
                # A failed replay cannot settle an earlier attempt. Keep only
                # this batch in flight while the bounded queue absorbs new work.
                sleep(delay)
            else:
                self._pending_drops = None
                self._retry_at = 0
                self._retry_delay = 1
                return

    def _write(self, rows):
        if self.connection is None:
            if not database.DATABASE_URL:
                raise psycopg2.OperationalError
            options = parse_dsn(database.DATABASE_URL).get("options", "")
            self.connection = psycopg2.connect(
                database.DATABASE_URL,
                async_=True,
                application_name="openleg-telemetry-audit",
                options=f"{options} -c statement_timeout=500",
            )
            _wait_for_connection(self.connection, timeout=2)
        # Async psycopg2 connections use autocommit. The batch is one INSERT.
        # Omitting the conflict target keeps the writer independent of read access.
        with self.connection.cursor() as cur:
            execute_values(
                cur,
                """
                INSERT INTO telemetry_audit_events (
                    created_at, event_type, decision, reason, action, community_id,
                    installation_id, actor_type, actor_id, client_address, budget_details,
                    event_uuid
                ) VALUES %s
                ON CONFLICT DO NOTHING
                """,
                rows,
                page_size=len(rows),
            )
            try:
                _wait_for_connection(self.connection, timeout=1)
            except (OSError, ValueError) as exc:
                raise _UnconfirmedWrite from exc
            except psycopg2.Error as exc:
                # A PostgreSQL statement error on a live session confirms
                # rollback. A lost connection or unknown outcome does not.
                code = exc.pgcode
                if (
                    self.connection.closed
                    or code is None
                    or code.startswith("08")
                    or code == "40003"
                ):
                    raise _UnconfirmedWrite from exc
                raise

    def _budgeted_rows(self, details, ip, storage, window):
        if window != int(time()) // _WINDOW_SECONDS:
            self._drop(1)
            return
        allowed = details["decision"] == "allow"
        bucket = "allows" if allowed else "denials"
        key = f"openleg:telemetry:audit:{bucket}"
        try:
            count = storage.incr(f"{key}:{window}", expiry=2 * _WINDOW_SECONDS)
        except Exception:
            self._drop(1)
            return

        ip = ip.replace("\r", "").replace("\n", "")
        if count == 1:
            try:
                suppressed = storage.get(f"{key}:{window - 1}") - _BUDGET_CAP
            except Exception:
                suppressed = 0
            if suppressed > 0:
                yield self._budget_row(
                    f"TELEMETRY_{bucket.upper()}_SUPPRESSED",
                    details,
                    ip,
                    {
                        "scope": "worker"
                        if isinstance(storage, MemoryStorage)
                        else "global",
                        "window": window - 1,
                        "suppressed": suppressed,
                    },
                )
        if count <= _BUDGET_CAP:
            yield (
                details["time"],
                "TELEMETRY_ACCESS",
                details["decision"],
                details["reason"],
                details["action"],
                details["community_id"],
                details["installation_id"],
                details["actor_type"],
                details["actor_id"],
                ip,
                None,
            )
        elif count == _BUDGET_CAP + 1:
            event = (
                "TELEMETRY_ALLOW_BUDGET_EXHAUSTED"
                if allowed
                else "TELEMETRY_ACCESS_BUDGET_EXHAUSTED"
            )
            yield self._budget_row(
                event, details, ip, {"window": window, "cap": _BUDGET_CAP}
            )

    @staticmethod
    def _budget_row(event, details, ip, budget_details):
        return (
            details["time"],
            event,
            details["decision"],
            None,
            None,
            None,
            None,
            None,
            None,
            ip,
            Json(budget_details),
        )


def _get_worker():
    global _worker
    with _worker_lock:
        if _worker is None:
            worker = _AuditWorker()
            Thread(target=worker.run, name="telemetry-audit", daemon=True).start()
            _worker = worker
        return _worker


def _community_id(community_scoped):
    verified = getattr(g, "telemetry_verified_community", None)
    if isinstance(verified, str) and _IDENTIFIER.fullmatch(verified):
        return verified
    return "[unverified]" if community_scoped else None


def log_decision(response, *, action, actor, community_scoped=False, installation=None):
    allowed = response.status_code < 400
    code = getattr(g, "telemetry_denial_reason", None)
    if (
        action == "ingest"
        and allowed
        and not getattr(g, "telemetry_sample_ingest", False)
    ):
        return response
    now = datetime.now(UTC).isoformat()
    if code is None:
        code = (
            "session_required"
            if response.status_code == 401
            else f"http_{response.status_code}"
        )
    details = {
        "actor_type": "installation" if action == "ingest" else "building",
        "actor_id": str(actor) if actor else None,
        "installation_id": str(installation) if installation else None,
        "community_id": _community_id(community_scoped),
        "action": action,
        "decision": "allow" if allowed else "deny",
        "reason": "ok" if allowed else code,
        "time": now,
    }
    # Auditing is best effort, including when the worker cannot start.
    with suppress(Exception):
        # Selecting the HTTP limiter's active backend is a local property read.
        # Queue its reference and the request's UTC minute before they can change.
        storage = limiter.limiter.storage
        window = int(time()) // _WINDOW_SECONDS
        _get_worker().submit(details, request.remote_addr or "", storage, window)
    return response
