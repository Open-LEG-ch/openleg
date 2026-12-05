# SPDX-License-Identifier: AGPL-3.0-or-later
"""Concurrent first use must create one connection pool, and keep it.

The tests hold the first initialisation open until the second caller has
either started waiting for the initialisation lock or, without a lock,
finished its own initialisation. No step depends on sleeps.
"""

import threading
from contextlib import contextmanager
from typing import ClassVar

import database

WAIT = 5


class _FakePool:
    created: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        self.closed = False
        _FakePool.created.append(self)

    def closeall(self):
        self.closed = True


class _ObservedLock:
    """Wraps the init lock and reports when another thread tries to take it."""

    def __init__(self, inner, owner, attempted):
        self._inner = inner
        self._owner = owner
        self._attempted = attempted

    def __enter__(self):
        if threading.current_thread() is not self._owner():
            self._attempted.set()
        return self._inner.__enter__()

    def __exit__(self, *exc):
        return self._inner.__exit__(*exc)


def _install(monkeypatch, prepare, second_ready):
    _FakePool.created = []
    first = {}
    monkeypatch.setattr(database, "HAS_POSTGRES", True)
    monkeypatch.setattr(database, "DATABASE_URL", "postgresql://example/openleg")
    monkeypatch.setattr(database.pool, "ThreadedConnectionPool", _FakePool)
    monkeypatch.setattr(database, "_connection_pool", None)
    monkeypatch.setattr(database, "_pool_pid", None)
    monkeypatch.setattr(database, "_db_initialized", False)
    monkeypatch.setattr(database, "seed_default_tenant", lambda: None)
    inner = getattr(database, "_init_lock", None) or threading.RLock()
    monkeypatch.setattr(
        database,
        "_init_lock",
        _ObservedLock(inner, lambda: first.get("thread"), second_ready),
        raising=False,
    )

    @contextmanager
    def connection():
        yield object()

    monkeypatch.setattr(database, "get_connection", connection)
    monkeypatch.setattr(database, "prepare_runtime", prepare)
    return first


def _thread(target):
    result = {}
    thread = threading.Thread(
        target=lambda: result.setdefault("value", target()), daemon=True
    )
    return thread, result


def _wait_for(condition):
    deadline = threading.Event()
    for _ in range(int(WAIT / 0.01)):
        if condition():
            return
        deadline.wait(0.01)
    raise AssertionError("first caller never reached initialisation")


def _finish(*threads):
    for thread in threads:
        thread.join(WAIT)
        assert not thread.is_alive(), "initialisation deadlocked"


def test_concurrent_first_use_creates_one_pool(monkeypatch):
    second_ready = threading.Event()
    calls = []

    def prepare(conn, read_only):
        calls.append(threading.current_thread())
        if len(calls) == 1:
            # Second caller is now waiting for the lock, or (without one) has
            # finished initialising on its own.
            assert second_ready.wait(WAIT)
        else:
            second_ready.set()

    first = _install(monkeypatch, prepare, second_ready)
    first_thread, first_result = _thread(database.is_db_available)
    first["thread"] = first_thread
    first_thread.start()
    _wait_for(lambda: calls)
    second_thread, second_result = _thread(database.is_db_available)
    second_thread.start()
    _finish(first_thread, second_thread)

    assert first_result["value"] is True and second_result["value"] is True
    assert len(_FakePool.created) == 1
    assert database._connection_pool is _FakePool.created[0]
    assert not _FakePool.created[0].closed


def test_failed_init_cannot_clear_a_pool_installed_meanwhile(monkeypatch):
    second_ready = threading.Event()
    calls = []
    overlapped = []

    def prepare(conn, read_only):
        calls.append(threading.current_thread())
        if len(calls) == 1:
            # init_db swallows exceptions, so record the handshake for the
            # pytest thread instead of asserting here.
            overlapped.append(second_ready.wait(WAIT))
            raise RuntimeError("first start fails")
        second_ready.set()

    first = _install(monkeypatch, prepare, second_ready)
    failing, failing_result = _thread(database.init_db)
    first["thread"] = failing
    failing.start()
    _wait_for(lambda: calls)
    succeeding, succeeding_result = _thread(database.init_db)
    succeeding.start()
    _finish(failing, succeeding)

    assert overlapped == [True], "the two initialisations never overlapped"
    assert failing_result["value"] is False
    assert succeeding_result["value"] is True
    assert database._connection_pool is _FakePool.created[-1]
    assert not database._connection_pool.closed
