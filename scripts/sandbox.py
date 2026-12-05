#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run a bounded, disposable Sonnwil sandbox without production services."""

import argparse
import fcntl
import json
import logging
import os
import signal
import sys
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from private_http import protect_request_logs
from sandbox_lifecycle import ScratchOwner
from sandbox_runtime import create_gateway, require_private_directory


def process_start(pid):
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


def runner_identity(record):
    """Return a live runner identity, never a reused PID or a zombie."""
    try:
        identity = json.loads(record.read_text())
        pid = identity["pid"]
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if pid > 1 and fields[19] == identity["start"] and fields[0] != "Z":
            return identity
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


@contextmanager
def runner_lease(directory):
    """Keep startup publication and stale-record repair exclusive."""
    descriptor = os.open(directory / ".runner.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "w") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(
                "sandbox runner is already active for this directory"
            ) from None
        yield


def stop(directory):
    require_private_directory(directory)
    record = directory / "runner.json"
    identity = runner_identity(record)
    if not identity:
        with runner_lease(directory):
            record.unlink(missing_ok=True)
        raise SystemExit("no active sandbox runner")
    os.kill(identity["pid"], signal.SIGTERM)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default=".scratch/sandbox")
    parser.add_argument("--port", type=int, default=5090)
    parser.add_argument("--max-workspaces", type=int, default=4)
    parser.add_argument("--max-upload-mib", type=int, default=2)
    parser.add_argument(
        "--stop",
        action="store_true",
        help="stop this scratch runtime and clean its villages",
    )
    parser.add_argument("--lifetime-seconds", type=int, default=3600)
    parser.add_argument("--inactivity-seconds", type=int, default=900)
    parser.add_argument(
        "--origin", help="public origin; defaults to the local listening URL"
    )
    parser.add_argument(
        "--postgres-bin",
        default=os.environ.get(
            "OPENLEG_SANDBOX_POSTGRES_BIN", "/usr/lib/postgresql/16/bin"
        ),
    )
    args = parser.parse_args()
    directory = Path(args.directory).resolve()
    if args.stop:
        stop(directory)
        return
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    require_private_directory(directory)
    with runner_lease(directory):
        run(args, directory)


def run(args, directory):
    """Own one runner record for the full gateway lifetime."""
    record = directory / "runner.json"
    if runner_identity(record):
        raise SystemExit("sandbox runner is already active for this directory")

    stopping = False

    def shutdown(_signal, _frame):
        nonlocal stopping
        if stopping:
            return
        stopping = True
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    if signal.getsignal(signal.SIGINT) != signal.SIG_IGN:
        signal.signal(signal.SIGINT, shutdown)
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
        signal.signal(signal.SIGHUP, shutdown)
    web = None
    try:
        web = create_gateway(
            directory,
            postgres_bin=args.postgres_bin,
            max_workspaces=args.max_workspaces,
            max_upload_bytes=args.max_upload_mib * 1024 * 1024,
            lifetime_seconds=args.lifetime_seconds,
            inactivity_seconds=args.inactivity_seconds,
            origin=args.origin or f"http://127.0.0.1:{args.port}",
        )
        ScratchOwner.write(
            record, {"pid": os.getpid(), "start": process_start(os.getpid())}
        )
        # Parser errors can include credential URLs before Flask handles a request.
        protect_request_logs("werkzeug")
        logging.getLogger("werkzeug").setLevel(logging.WARNING)
        web.run(
            host="127.0.0.1",
            port=args.port,
            debug=False,
            load_dotenv=False,
            use_reloader=False,
            threaded=True,
        )
    finally:
        stopping = True
        if web:
            web.extensions["villages"].close()
            record.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
