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
    second_started = threading.Event()

    def prepare(conn, read_only):
        # Hold the first initialisation open until the second caller has
        # started, then give it time to reach the initialisation path.
        assert second_started.wait(2)
        time.sleep(0.1)

    _install(monkeypatch, prepare)
    results = []
    first = threading.Thread(target=lambda: results.append(database.is_db_available()))
    first.start()

    def second_call():
        second_started.set()
        results.append(database.is_db_available())

    second = threading.Thread(target=second_call)
    second.start()
    for thread in (first, second):
        thread.join(5)
        assert not thread.is_alive()

    assert results == [True, True]
    assert len(_FakePool.created) == 1
    assert database._connection_pool is _FakePool.created[0]
    assert not _FakePool.created[0].closed


def test_failed_init_cannot_clear_a_pool_installed_meanwhile(monkeypatch):
    first_inside = threading.Event()
    second_started = threading.Event()
    calls = []

    def prepare(conn, read_only):
        calls.append(threading.current_thread().name)
        if len(calls) == 1:
            first_inside.set()
            assert second_started.wait(2)
            time.sleep(0.1)
            raise RuntimeError("first start fails")

    _install(monkeypatch, prepare)
    failing = threading.Thread(target=database.init_db, name="failing")
    failing.start()
    assert first_inside.wait(2)
    second_started.set()
    assert database.init_db() is True
    failing.join(5)
    assert not failing.is_alive()

    assert database._connection_pool is _FakePool.created[-1]
    assert not database._connection_pool.closed
