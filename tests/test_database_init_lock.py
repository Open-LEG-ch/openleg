# SPDX-License-Identifier: AGPL-3.0-or-later
"""Concurrent first use must create one connection pool, and keep it."""

import threading
import time
from contextlib import contextmanager
from typing import ClassVar

import database


class _FakePool:
    created: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        self.closed = False
        _FakePool.created.append(self)

    def closeall(self):
        self.closed = True


def _install(monkeypatch, prepare):
    _FakePool.created = []
    monkeypatch.setattr(database, "HAS_POSTGRES", True)
    monkeypatch.setattr(database, "DATABASE_URL", "postgresql://example/openleg")
    monkeypatch.setattr(database.pool, "ThreadedConnectionPool", _FakePool)
    monkeypatch.setattr(database, "_connection_pool", None)
    monkeypatch.setattr(database, "_pool_pid", None)
    monkeypatch.setattr(database, "_db_initialized", False)
    monkeypatch.setattr(database, "seed_default_tenant", lambda: None)

    @contextmanager
    def connection():
        yield object()

    monkeypatch.setattr(database, "get_connection", connection)
    monkeypatch.setattr(database, "prepare_runtime", prepare)


def test_concurrent_first_use_creates_one_pool(monkeypatch):
    _install(monkeypatch, lambda conn, read_only: time.sleep(0.2))
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(database.is_db_available()))
        for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results == [True, True]
    assert len(_FakePool.created) == 1
    assert database._connection_pool is _FakePool.created[0]
    assert not _FakePool.created[0].closed


def test_failed_init_cannot_clear_a_pool_installed_meanwhile(monkeypatch):
    started = threading.Event()
    calls = []

    def prepare(conn, read_only):
        calls.append(threading.current_thread().name)
        if len(calls) == 1:
            started.set()
            time.sleep(0.2)
            raise RuntimeError("first start fails")

    _install(monkeypatch, prepare)
    failing = threading.Thread(target=database.init_db, name="failing")
    failing.start()
    started.wait(1)
    assert database.init_db() is True
    failing.join()

    assert database._connection_pool is _FakePool.created[-1]
    assert not database._connection_pool.closed
