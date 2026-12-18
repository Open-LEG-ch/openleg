# SPDX-License-Identifier: AGPL-3.0-or-later
"""Seed villages through the real worker once per process, then copy them.

Seeding runs a month of billing and dominates a village's start. The village
fixture therefore starts its PostgreSQL cluster from a copy that already holds
seeded template databases. The worker still starts, migrates and checks each
copied village itself.

A seeded village's registration codes are part of its billing evidence, so a
copy keeps them. Each cluster hands every template out once and seeds any
further village from scratch: two villages of one gateway never share a code.
Mark a test fresh_village to seed all of its villages from scratch.
"""

import atexit
import functools
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import make_dsn

import sandbox_runtime

# The village fixture allows two villages per gateway.
TEMPLATES = ("ols_golden_1", "ols_golden_2")


@dataclass(frozen=True)
class Golden:
    """A stopped cluster and the fixture.json of each template database."""

    data: Path
    password: str
    manifests: dict[str, bytes]


def _admin(postgres, **overrides):
    connection = psycopg2.connect(make_dsn(postgres.dsn, **overrides))
    connection.autocommit = True
    return connection


@functools.cache
def golden(postgres_bin):
    """Seed the template villages with the product's own gateway and worker."""
    root = Path(tempfile.mkdtemp(prefix="golden-"))
    owner = os.getpid()
    # A forked child inherits this hook but must not delete the parent's copy.
    atexit.register(
        lambda: os.getpid() == owner and shutil.rmtree(root, ignore_errors=True)
    )
    try:
        return _seed(root, postgres_bin)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise


def _seed(root, postgres_bin):
    manager = sandbox_runtime.Villages(
        root / "villages",
        postgres_bin=postgres_bin,
        max_workspaces=len(TEMPLATES),
        lifetime_seconds=3600,
    )
    try:
        postgres = manager.postgres
        manifests = {}
        for template in TEMPLATES:
            workspace = manager.create("http://localhost")
            manifests[template] = (workspace["directory"] / "fixture.json").read_bytes()
            manager.owner.stop_workspace(workspace["directory"])
            workspace["process"].wait(timeout=5)
            workspace["worker_stopped"] = True
            _keep_as_template(postgres, workspace["name"], template)
            if not manager.destroy(workspace["id"]):
                raise RuntimeError("seeding worker cleanup failed")
        # A clean shutdown leaves files that can be copied without recovery.
        subprocess.run(
            [
                str(postgres.bin / "pg_ctl"),
                "-D",
                str(postgres.data),
                "stop",
                "-m",
                "fast",
                "-w",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=60,
        )
        shutil.copytree(postgres.data, root / "data")
        _drop_spare_logs(postgres.bin, root / "data")
        return Golden(root / "data", postgres.password, manifests)
    finally:
        manager.close()


def _drop_spare_logs(postgres_bin, data):
    """Keep only the WAL segment a cleanly stopped cluster starts from.

    The others are 16 MB each, and test runs may hold every copy in memory.
    """
    control = subprocess.run(
        [str(postgres_bin / "pg_controldata"), "-D", str(data)],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C"},
        timeout=60,
    ).stdout
    needed = control.split("REDO WAL file:")[1].split()[0]
    segments = [path for path in (data / "pg_wal").iterdir() if path.is_file()]
    if needed not in {path.name for path in segments}:
        raise RuntimeError(f"seeded cluster has no WAL segment {needed}")
    for path in segments:
        if path.name != needed:
            path.unlink()


def _keep_as_template(postgres, village, template):
    old, new = sql.Identifier(village), sql.Identifier(template)
    admin = _admin(postgres)
    try:
        with admin.cursor() as cursor:
            cursor.execute(sql.SQL("ALTER DATABASE {} RENAME TO {}").format(old, new))
            cursor.execute(sql.SQL("ALTER ROLE {} RENAME TO {}").format(old, new))
            cursor.execute(sql.SQL("ALTER ROLE {} NOLOGIN PASSWORD NULL").format(new))
    finally:
        admin.close()


class GoldenPostgres(sandbox_runtime.LocalPostgres):
    """The product cluster, started from a copy of the seeded one."""

    def _initialize_data(self):
        seeded = golden(os.fspath(self.bin))
        self.password = seeded.password
        self.unused = list(seeded.manifests.items())
        shutil.copytree(seeded.data, self.data, copy_function=shutil.copyfile)
        self.data.chmod(0o700)

    def create_database(self, cursor, workspace):
        # A restore destination starts without seeded households.
        if workspace.get("restore_parent"):
            return super().create_database(cursor, workspace)
        try:
            template, manifest = self.unused.pop()
        except IndexError:
            return super().create_database(cursor, workspace)
        source, village = sql.Identifier(template), sql.Identifier(workspace["name"])
        # The cluster is already a copy, so its template can become the village.
        cursor.execute(
            sql.SQL("ALTER DATABASE {} RENAME TO {}").format(source, village)
        )
        connection = _admin(self, dbname=workspace["name"])
        try:
            with connection.cursor() as clone:
                # This hands over the database as well as what is in it.
                clone.execute(
                    sql.SQL("REASSIGN OWNED BY {} TO {}").format(source, village)
                )
        finally:
            connection.close()
        path = workspace["directory"] / "fixture.json"
        path.touch(mode=0o600, exist_ok=False)
        path.write_bytes(manifest)
        return None


def install(monkeypatch, postgres_bin):
    """Make gateways created by this test start from the seeded copy."""
    golden(os.fspath(Path(postgres_bin)))
    monkeypatch.setattr(sandbox_runtime, "LocalPostgres", GoldenPostgres)
