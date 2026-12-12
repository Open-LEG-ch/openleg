# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scheduled SDAT ingestion orchestration.

Transport remains in :mod:`sdat_datahub`; parsing and persistence live in
:mod:`sdat_import`, shared with the import command. This module owns
scheduling, retry, locking and the small operational report returned to
callers.
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import sdat_datahub
import sdat_eic
import sdat_import
import sdat_replies

logger = logging.getLogger(__name__)
DEFAULT_LOCAL_DIR = "data/sdat"


class IngestionError(RuntimeError):
    """A pipeline stage failed with a safe operator-facing error code."""

    def __init__(self, code: str, counts: dict | None = None, *, reason=None):
        super().__init__(code)
        self.code = code
        self.counts = counts or {}
        self.reason = reason


class DatabaseStore:
    """Database adapter for locks and run reports."""

    def acquire(self, territory):
        import database as db

        return db.acquire_sdat_ingestion_lock(territory)

    def release(self, territory):
        import database as db

        db.release_sdat_ingestion_lock(territory)

    def record(self, territory, report):
        import database as db

        db.record_sdat_ingestion_run(territory, report)


def _default_fetch(directory: str) -> dict:
    config = sdat_datahub.load_config()
    config.local_dir = directory
    return sdat_datahub.fetch_latest(config)


_TENANT_PART = re.compile(r"[A-Za-z0-9._-]+")


def validate_tenant_directory(territory: str, configured: str | None = None) -> None:
    """Reject tenant delivery names that can escape the SDAT root.

    Pure string validation so request values never reach a filesystem
    operation; the caller resolves the accepted path from stored state.
    """
    value = configured if configured is not None else territory
    if not isinstance(value, str) or not value or os.path.isabs(value):
        raise IngestionError("invalid_local_dir")
    parts = Path(value).parts
    if not parts or any(part in ("..", "") for part in parts):
        raise IngestionError("invalid_local_dir")
    if not all(_TENANT_PART.fullmatch(part) for part in parts):
        raise IngestionError("invalid_local_dir")


def resolve_tenant_directory(territory: str, configured: str | None = None) -> str:
    """Confine a tenant's delivery directory below the configured SDAT root."""
    validate_tenant_directory(territory, configured)
    root = Path(os.getenv("SWISSELDEX_SDAT_DIR", DEFAULT_LOCAL_DIR)).resolve()
    relative = Path(configured or territory)
    candidate = (root / relative).resolve()
    if candidate == root:
        raise IngestionError("invalid_local_dir")
    try:
        candidate.relative_to(root)
    except ValueError as error:
        raise IngestionError("invalid_local_dir") from error
    return str(candidate)


def _default_import(directory: str, *, territory: str) -> dict:
    """Import one tenant directory through the shared SDAT import.

    Reuses the application's live pool and reports counts and safe error codes.
    """
    if not territory:
        raise IngestionError(sdat_import.TERRITORY_BINDING_FAILED)
    report = sdat_import.import_paths(
        [directory], territory=territory, skip_settled=True
    )
    readings = report.readings
    counts = {
        "files_imported": report.count(sdat_import.IMPORTED),
        "files_existing": report.count(sdat_import.ALREADY),
        "readings_imported": readings.new + readings.corrected,
    }
    _record_replies(report, territory)
    if not report.succeeded:
        for file in report.files:
            for diagnostic in file.diagnostics:
                if diagnostic.code in sdat_eic.NON_RETRYABLE:
                    raise IngestionError(
                        diagnostic.code, counts, reason=diagnostic.detail
                    )
        binding_failures = [
            diagnostic.detail
            for file in report.files
            for diagnostic in file.diagnostics
            if diagnostic.code == sdat_import.TERRITORY_BINDING_FAILED
        ]
        for code in (
            sdat_import.LEDGER_TERRITORY_CONFLICT,
            sdat_import.LEDGER_VNB_LEG_CONFLICT,
            sdat_import.LEDGER_PARTY_CONFLICT,
        ):
            if any(
                diagnostic.code == code
                for file in report.files
                for diagnostic in file.diagnostics
            ):
                raise IngestionError(code, counts)
        if binding_failures:
            for detail in binding_failures:
                if detail:
                    logger.warning(
                        "SDAT territory binding for tenant %s. %s", territory, detail
                    )
            raise IngestionError(sdat_import.TERRITORY_BINDING_FAILED, counts)
        raise IngestionError("import_failed", counts)
    return counts


def _record_replies(report, territory: str) -> None:
    """Record owed SDAT replies; a ledger fault never fails the import."""
    try:
        config = sdat_replies.load_config()
        if not config.exchanges:
            return
        from store.sdat_replies import DatabaseReplyStore

        sdat_replies.record_for_report(
            DatabaseReplyStore(), config, report, territory=territory
        )
    except Exception as exc:
        logger.warning(
            "SDAT replies not recorded for tenant %s: %s", territory, type(exc).__name__
        )


def run(
    territory: str,
    schedule: dict,
    *,
    store=None,
    fetcher=None,
    importer=None,
    sleeper=time.sleep,
) -> dict:
    """Fetch and import one tenant's delivery, with bounded retry."""
    store = store or DatabaseStore()
    max_attempts = max(1, min(int(schedule.get("max_attempts", 3)), 5))
    retry_seconds = max(0, min(int(schedule.get("retry_seconds", 30)), 300))
    directory = resolve_tenant_directory(territory, schedule.get("local_dir"))
    fetcher = fetcher or _default_fetch
    importer = importer or partial(_default_import, territory=territory)
    if not store.acquire(territory):
        return {"status": "locked", "territory": territory}

    started_at = datetime.now(UTC)
    report = None
    downloaded_names = set()
    imported_totals = {
        "files_imported": 0,
        "files_existing": 0,
        "readings_imported": 0,
    }
    try:
        for attempt in range(1, max_attempts + 1):
            stage = "fetch"
            try:
                fetched = fetcher(directory)
                downloaded_names.update(fetched.get("downloaded", ()))
                if fetched.get("failed"):
                    raise IngestionError("fetch_partial_failure")
                stage = "import"
                imported = importer(directory)
                for key in imported_totals:
                    imported_totals[key] += imported.get(key, 0)
                report = {
                    "status": "success",
                    "territory": territory,
                    "started_at": started_at,
                    "finished_at": datetime.now(UTC),
                    "attempts": attempt,
                    "downloaded_files": len(downloaded_names),
                    "existing_downloads": len(fetched.get("skipped", ())),
                    "imported_files": imported_totals["files_imported"],
                    "existing_files": imported_totals["files_existing"],
                    "imported_readings": imported_totals["readings_imported"],
                    "error": None,
                }
                break
            except Exception as exc:
                invalid_config = isinstance(exc, sdat_datahub.ConfigError)
                if invalid_config:
                    code = "config_invalid"
                    logger.warning("SDAT ingestion for tenant %s: %s", territory, exc)
                elif isinstance(exc, IngestionError):
                    code = exc.code
                    for key in imported_totals:
                        imported_totals[key] += exc.counts.get(key, 0)
                else:
                    code = f"{stage}_failed"
                if attempt == max_attempts or code in sdat_eic.NON_RETRYABLE:
                    report = {
                        "status": "failure",
                        "territory": territory,
                        "started_at": started_at,
                        "finished_at": datetime.now(UTC),
                        "attempts": attempt,
                        "downloaded_files": len(downloaded_names),
                        "existing_downloads": 0,
                        "imported_files": imported_totals["files_imported"],
                        "existing_files": imported_totals["files_existing"],
                        "imported_readings": imported_totals["readings_imported"],
                        "error": code,
                    }
                    if isinstance(exc, IngestionError) and exc.reason:
                        report["reason"] = exc.reason
                    logger.warning(
                        "SDAT ingestion failed for tenant %s: %s", territory, code
                    )
                    break
                sleeper(min(retry_seconds * (2 ** (attempt - 1)), 300))
        store.record(territory, report)
        return report
    finally:
        store.release(territory)


def is_due(schedule: dict, now: datetime | None = None) -> bool:
    """Return whether the tenant's once-daily local schedule is due."""
    if not schedule.get("enabled"):
        return False
    now = now or datetime.now(UTC)
    try:
        local_now = now.astimezone(ZoneInfo(schedule.get("timezone", "Europe/Zurich")))
    except ZoneInfoNotFoundError:
        return False
    try:
        raw_time = schedule["local_time"]
        if hasattr(raw_time, "hour"):
            hour, minute = raw_time.hour, raw_time.minute
        else:
            hour, minute = (int(part) for part in raw_time.split(":"))
    except (KeyError, TypeError, ValueError):
        return False
    if (local_now.hour, local_now.minute) < (hour, minute):
        # On the spring DST jump, 02:xx does not exist. The first 03:xx tick
        # still compares later and runs the job.
        return False
    last = schedule.get("last_started_at")
    return not last or last.astimezone(local_now.tzinfo).date() < local_now.date()


def run_due(schedules: list[dict], *, now=None, runner=run) -> dict:
    """Run every due tenant schedule and return aggregate cron counts."""
    due = [schedule for schedule in schedules if is_due(schedule, now)]
    results = []
    for schedule in due:
        try:
            results.append(runner(schedule["territory"], schedule))
        except Exception:
            # Keep one unavailable tenant from starving every schedule. Do not
            # log exception text because connector failures can contain secrets.
            logger.error(
                "Unexpected SDAT ingestion failure for tenant %s",
                schedule["territory"],
            )
            results.append({"status": "failure"})
    return {
        "due": len(due),
        "succeeded": sum(item["status"] == "success" for item in results),
        "failed": sum(item["status"] == "failure" for item in results),
        "locked": sum(item["status"] == "locked" for item in results),
    }
