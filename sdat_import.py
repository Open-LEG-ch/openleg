# SPDX-License-Identifier: AGPL-3.0-or-later
"""SDAT E66 import shared by the import command and scheduled ingestion.

``import_paths`` owns discovery, document ordering, ledger replay, parsing,
persistence checks, compression and totals. It returns an ``ImportReport`` of
structured outcomes. ``scripts/import_sdat.py`` turns them into German text and
an exit code; ``sdat_ingestion`` turns them into safe counts. This module never
prints and never touches process-wide streams.

Storage goes through the ``database`` facade and its connection pool. A caller
that already runs a live pool passes nothing; the command passes
``initialize`` to open one.

Packing: once the rows are in the database, the import stores the XML as
``.gz`` and removes the original. ``.xml.gz`` is read directly, so ``force``
still works after packing.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import secrets
import shutil
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

import sdat_e66

GZ_SUFFIX = ".gz"

# Enough for the document type and the E31 header in an ordinary delivery.
# Generous so a long header still fits; cheap next to a parse. When the head is
# inconclusive, the parsed header decides; the ledger key, the DocumentID,
# comes only from the full parse (#1092).
HEAD_LIMIT = 16384

# File outcomes.
IMPORTED = "imported"
ALREADY = "already"
SKIPPED = "skipped"
FAILED = "failed"
STATUSES = (IMPORTED, ALREADY, SKIPPED, FAILED)

# Run diagnostics.
MISSING_PATH = "missing_path"
STORAGE_UNAVAILABLE = "storage_unavailable"
LEDGER_UNREADABLE = "ledger_unreadable"

# File diagnostics. The last two are warnings.
UNREADABLE = "unreadable"
INVALID_DOCUMENT = "invalid_document"
TERRITORY_BINDING_FAILED = "territory_binding_failed"
INCOMPLETE_PERSISTENCE = "incomplete_persistence"
LEDGER_NOT_RECORDED = "ledger_not_recorded"
LEDGER_TERRITORY_CONFLICT = "ledger_territory_conflict"
LEDGER_VNB_LEG_CONFLICT = "ledger_vnb_leg_conflict"
LEDGER_PARTY_CONFLICT = "ledger_party_conflict"
VERACITY_FLAGS_NOT_RECORDED = "veracity_flags_not_recorded"
COMPRESSION_FAILED = "compression_failed"

# zlib.error is what a broken deflate stream raises; it is not an OSError.
_READ_ERRORS = (OSError, EOFError, gzip.BadGzipFile, zlib.error, UnicodeDecodeError)
_PACK_ERRORS = (OSError, EOFError, gzip.BadGzipFile, zlib.error)


@dataclass(frozen=True)
class Diagnostic:
    """One machine-readable finding. ``detail`` is for the operator's console."""

    code: str
    detail: str = ""


@dataclass(frozen=True)
class DocumentSummary:
    """What a parsed E66 contained, without its rows."""

    doc_type: str
    document_id: str
    period_start: Any
    period_end: Any
    point_count: int
    block_count: int
    row_count: int
    warnings: tuple[str, ...]
    veracity_flag_count: int


@dataclass(frozen=True)
class ReadingCounts:
    """How storage classified written readings.

    ``samples`` holds unmasked ``(metering_point_id, direction, measured_at)``
    keys of corrected readings; mask them before display. ``source_only``
    counts readings whose values stayed the same and that only moved to a newer
    source document, as overlapping daily deliveries do.
    """

    new: int = 0
    corrected: int = 0
    source_only: int = 0
    unchanged: int = 0
    samples: tuple[tuple[Any, ...], ...] = ()


@dataclass(frozen=True)
class FileOutcome:
    """The settled result of one file. ``name`` drops the ``.gz`` suffix."""

    path: str
    name: str
    status: str
    document: DocumentSummary | None = None
    readings: ReadingCounts | None = None
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True)
class ImportReport:
    """Every file outcome and run diagnostic of one ``import_paths`` call."""

    files: tuple[FileOutcome, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()

    def count(self, status: str) -> int:
        return sum(outcome.status == status for outcome in self.files)

    @property
    def readings(self) -> ReadingCounts:
        written = [outcome.readings for outcome in self.files if outcome.readings]
        return ReadingCounts(
            new=sum(item.new for item in written),
            corrected=sum(item.corrected for item in written),
            source_only=sum(item.source_only for item in written),
            unchanged=sum(item.unchanged for item in written),
        )

    @property
    def storage_unavailable(self) -> bool:
        return any(item.code == STORAGE_UNAVAILABLE for item in self.diagnostics)

    @property
    def ledger_unreadable(self) -> bool:
        return any(item.code == LEDGER_UNREADABLE for item in self.diagnostics)

    @property
    def succeeded(self) -> bool:
        """No missing path, no unavailable storage or ledger, no failed file."""
        return self.count(FAILED) == 0 and not any(
            item.code in (MISSING_PATH, STORAGE_UNAVAILABLE, LEDGER_UNREADABLE)
            for item in self.diagnostics
        )


Reporter = Callable[[FileOutcome | Diagnostic], None]


@dataclass(frozen=True)
class _Options:
    dry_run: bool
    force: bool
    compress: bool
    territory: str | None
    skip_settled: bool


def import_paths(
    paths: Iterable[str],
    *,
    dry_run: bool = False,
    force: bool = False,
    compress: bool = True,
    territory: str | None = None,
    skip_settled: bool = False,
    initialize: Callable[[], bool] | None = None,
    reporter: Reporter | None = None,
) -> ImportReport:
    """Import every SDAT file below ``paths`` and return what happened.

    Files run oldest first so the last write wins. Each file persists on its
    own, so one bad file never undoes the rest of the batch. A dry run and a
    run without files never touch storage. ``initialize`` runs once, only when
    a live import with files needs storage; a false result stops the run, and
    so does an unreadable ledger unless ``force`` is set.
    A scoped import checks the LEG territory of every assigned point and can
    stage unassigned readings. Without a scope, every point needs an existing
    territory unless the ledger already binds the document to a territory.
    Scheduled imports use ``skip_settled`` to bypass admissions for exact
    copies in the same territory and refusals under the current party settings.
    ``reporter`` receives each run diagnostic and file outcome as it settles;
    the returned report never depends on it.
    """
    options = _Options(dry_run, force, compress, territory or None, skip_settled)
    files, missing = _candidate_files(paths)
    run_diagnostics: list[Diagnostic] = []

    def note(diagnostic: Diagnostic) -> None:
        run_diagnostics.append(diagnostic)
        if reporter is not None:
            reporter(diagnostic)

    for path in missing:
        note(Diagnostic(MISSING_PATH, path))

    storage = None
    import_index = {}
    if files and not dry_run:
        if initialize is not None and not initialize():
            note(Diagnostic(STORAGE_UNAVAILABLE))
            return ImportReport(diagnostics=tuple(run_diagnostics))
        storage = _storage()
        if not force:
            try:
                import_index = storage.get_sdat_import_index()
            except Exception:
                # An unreadable ledger is not an empty one. Replaying a settled
                # delivery could overwrite its later correction (#941).
                note(Diagnostic(LEDGER_UNREADABLE))
                return ImportReport(diagnostics=tuple(run_diagnostics))

    outcomes = []
    for path in sorted(files, key=_sort_key):
        outcome = _import_file(path, options, storage, import_index)
        outcomes.append(outcome)
        if reporter is not None:
            reporter(outcome)
    return ImportReport(files=tuple(outcomes), diagnostics=tuple(run_diagnostics))


def compress_imported_file(path: str | Path) -> Path | None:
    """Store the imported XML as ``.gz`` and remove the original.

    Returns the archive path, or ``None`` when the file is already packed.
    Write, verify, then delete: the file is the only local copy of the
    delivery, so it disappears only against an archive that demonstrably
    unpacks again.
    """
    path = Path(path)
    if path.name.lower().endswith(GZ_SUFFIX):
        return None

    target = path.with_name(path.name + GZ_SUFFIX)
    if target.exists():
        raise FileExistsError(f"Archiv existiert bereits: {target.name}")
    original_size = path.stat().st_size
    with _partial_archive(target) as (partial, raw):
        with (
            open(path, "rb") as source,
            gzip.GzipFile(filename=path.name, mode="wb", fileobj=raw) as sink,
        ):
            shutil.copyfileobj(source, sink)
        raw.close()
        written = 0
        with gzip.open(partial, "rb") as handle:
            while chunk := handle.read(1024 * 1024):
                written += len(chunk)
        if written != original_size:
            raise OSError(
                f"Archiv unvollständig: {target.name} "
                f"({written} statt {original_size} Bytes)"
            )
        # A hard link instead of replace: if the target appeared since the
        # check above, this fails atomically and neither delivery is lost.
        try:
            os.link(partial, target)
        except FileExistsError as exc:
            raise FileExistsError(f"Archiv existiert bereits: {target.name}") from exc

    path.unlink(missing_ok=True)
    return target


@contextmanager
def _partial_archive(target: Path) -> Iterator[tuple[Path, BinaryIO]]:
    """This call's own temporary archive next to ``target``, removed on exit.

    Each call creates a random name exclusively, so concurrent imports of one
    delivery never write, link or delete each other's unfinished archive; a
    name collision fails the pack and leaves the other file alone. The
    26-character name stays within any file-name limit, whatever the delivery
    is called.
    """
    partial = target.with_name(f"sdat-{secrets.token_hex(8)}.part")
    name = os.fspath(partial)
    try:
        # Only C code runs from here to the exclusive create (barring Python
        # audit hooks), so an interrupt caught below landed after it.
        raw = open(name, "xb")  # noqa: SIM115 - the with below owns it
    except Exception:
        raise  # The create failed; whatever holds the name is not ours.
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    with raw:
        try:
            yield partial, raw
        finally:
            partial.unlink(missing_ok=True)


def _storage() -> Any:
    """The database facade, imported only when a live import needs it."""
    import database

    return database


def _is_sdat_file(name: str) -> bool:
    return name.lower().endswith((".xml", ".xml" + GZ_SUFFIX))


def _plain_name(name: str) -> str:
    """``foo.xml.gz`` is ``foo.xml`` in outcomes and the ledger.

    Compression is packaging, not identity: one delivery keeps one name
    whether packed or not.
    """
    return name[: -len(GZ_SUFFIX)] if name.lower().endswith(GZ_SUFFIX) else name


def _candidate_files(paths: Iterable[str]) -> tuple[list[str], list[str]]:
    """Collect files; search directories for *.xml and *.xml.gz."""
    files, missing = [], []
    for raw in paths:
        if os.path.isdir(raw):
            for name in sorted(os.listdir(raw)):
                if _is_sdat_file(name):
                    files.append(os.path.join(raw, name))
        elif os.path.isfile(raw):
            files.append(raw)
        else:
            missing.append(raw)
    return files, missing


def _sort_key(path: str) -> str:
    """Sort by the chronological base file name.

    Last write wins only when older documents run first. File names start with
    YYYYMMDD_HHMMSS and therefore sort chronologically.
    """
    return os.path.basename(path)


def _read_text(path: str) -> str:
    """Read UTF-8 XML without changing the bytes used to verify identity."""
    opener = gzip.open if path.lower().endswith(GZ_SUFFIX) else open
    with opener(path, "rt", encoding="utf-8", newline="") as handle:
        return handle.read()


def _read_head(path: str, limit: int = HEAD_LIMIT) -> str:
    """Read only the start, enough for the type and the ID.

    For ``.gz`` this unpacks the first blocks, not the whole file.
    """
    if path.lower().endswith(GZ_SUFFIX):
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return handle.read(limit)
    with open(path, encoding="utf-8") as handle:
        return handle.read(limit)


def _header_document_type(path: str) -> str | None:
    """Parse only as far as the header ends; see ``sdat_e66.header_document_type``.

    Decodes exactly like ``_read_text``, so the answer matches the full parse,
    which ignores the encoding the XML declaration names.
    """
    opener = gzip.open if path.lower().endswith(GZ_SUFFIX) else open
    with opener(path, "rt", encoding="utf-8", newline="") as handle:
        return sdat_e66.header_document_type(handle)


def _compress(path: str, options: _Options) -> tuple[Diagnostic, ...]:
    """Pack after import. A failure costs disk space, not data."""
    if options.dry_run or not options.compress:
        return ()
    try:
        compress_imported_file(path)
    except _PACK_ERRORS as exc:
        return (Diagnostic(COMPRESSION_FAILED, str(exc)),)
    return ()


def _summary(document: dict[str, Any]) -> DocumentSummary:
    return DocumentSummary(
        doc_type=document["doc_type"],
        document_id=document["document_id"],
        period_start=document.get("period_start"),
        period_end=document.get("period_end"),
        point_count=len(document.get("point_ids", [])),
        block_count=document.get("block_count", 0),
        row_count=len(document.get("rows", [])),
        warnings=tuple(document.get("warnings", [])),
        veracity_flag_count=len(document.get("veracity_flags", [])),
    )


def _import_file(
    path: str,
    options: _Options,
    storage: Any,
    import_index: dict,
) -> FileOutcome:
    """Settle one file, reusing a scoped admission for exact XML copies."""
    name = _plain_name(os.path.basename(path))

    def outcome(status: str, *diagnostics: Diagnostic, **fields: Any) -> FileOutcome:
        return FileOutcome(path, name, status, diagnostics=diagnostics, **fields)

    try:
        head = _read_head(path)
    except _READ_ERRORS as exc:
        return outcome(FAILED, Diagnostic(UNREADABLE, str(exc)))

    is_e66 = sdat_e66.is_e66_document(head)
    verified_admissions = import_index.get("verified_admissions", {})
    is_e31 = sdat_e66.is_e31_document(head)
    e31_confirmed = is_e31 and sdat_e66.has_e31_header(head)
    if not is_e66 and not e31_confirmed:
        # The substring checks see only the first characters, and a comment
        # can push a real E66 header past them. Before such a file is skipped
        # or packed as E31, its parsed header gets a say (#1092). Only an E66
        # is recovered this way; packing an E31 still needs the bounded
        # header check above.
        try:
            document_type = _header_document_type(path)
        except UnicodeDecodeError:
            # Not UTF-8 before the header ends: the full parse cannot read
            # it either, and an unknown file stays as it was.
            document_type = None
        except _READ_ERRORS as exc:
            return outcome(FAILED, Diagnostic(UNREADABLE, str(exc)))
        if document_type == "E66":
            is_e66, is_e31 = True, False
    # Only a confirmed E31 header can bypass the scoped digest lookup.
    content = None
    try:
        if is_e66 or (options.territory and verified_admissions and not e31_confirmed):
            content = _read_text(path)
    except _READ_ERRORS as exc:
        if is_e66:
            return outcome(FAILED, Diagnostic(UNREADABLE, str(exc)))

    content_sha256 = None
    admission = None
    if content is not None and not options.dry_run:
        content_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
        admission = verified_admissions.get((options.territory, content_sha256))
        if options.skip_settled and admission is not None:
            return outcome(ALREADY, *_compress(path, options))

    if content is None or (not is_e66 and admission is None):
        # Pack E31 siblings and leave other unknown files readable for review.
        if is_e31:
            return outcome(SKIPPED, *_compress(path, options))
        return outcome(SKIPPED)
    if options.skip_settled and (options.territory, content_sha256) in import_index.get(
        "rejected_files", ()
    ):
        return outcome(SKIPPED)

    document, errors = sdat_e66.parse_e66_xml(content)
    if errors:
        return outcome(
            FAILED, *(Diagnostic(INVALID_DOCUMENT, str(error)) for error in errors)
        )

    document["file_name"] = name
    document["admitted_territory"] = options.territory
    document["admitted_content_sha256"] = content_sha256
    summary = _summary(document)
    if options.dry_run:
        return outcome(IMPORTED, document=summary)
    if admission is not None:
        try:
            with storage.get_connection() as connection:
                diagnostic = _check_party_eics(
                    storage, document, options.territory, connection
                )
        except Exception:
            return outcome(FAILED, Diagnostic(INCOMPLETE_PERSISTENCE))
        if diagnostic:
            return outcome(FAILED, diagnostic)
        return outcome(ALREADY, *_compress(path, options))

    result, diagnostic = _persist_document(storage, options, document)
    if diagnostic:
        return outcome(FAILED, diagnostic, document=summary)
    if result is None:
        return outcome(ALREADY, *_compress(path, options), document=summary)

    # Veracity flags (#517) block nothing. If recording them fails, the import
    # stays valid; only their visibility is missing.
    diagnostics: list[Diagnostic] = []
    if not storage.record_sdat_veracity_flags(
        document["document_id"], document.get("veracity_flags", [])
    ):
        diagnostics.append(Diagnostic(VERACITY_FLAGS_NOT_RECORDED))

    readings = ReadingCounts(
        new=result["new"],
        corrected=result["corrected"],
        source_only=result.get("source_only", 0),
        unchanged=result["unchanged"],
        samples=tuple(tuple(sample) for sample in result.get("samples", ())),
    )
    diagnostics.extend(_compress(path, options))
    return outcome(IMPORTED, *diagnostics, document=summary, readings=readings)


def _persist_document(storage, options, document):
    document_id = document["document_id"]
    rows = document["rows"]
    failure = LEDGER_NOT_RECORDED
    try:
        with storage.get_connection() as connection:
            previous = storage.lock_sdat_import(
                document_id, document["declared_point_ids"], connection=connection
            )
            failure = INCOMPLETE_PERSISTENCE
            territory = options.territory
            if previous is not None and territory is None:
                territory = previous["admitted_territory"]
            if diagnostic := _check_party_eics(
                storage, document, territory, connection
            ):
                return None, diagnostic
            if territory and (
                diagnostic := _check_bindings(storage, document, territory, connection)
            ):
                return None, diagnostic

            if previous is not None:
                previous_territory = previous["admitted_territory"]
                if previous_territory is not None and previous_territory != territory:
                    return None, Diagnostic(LEDGER_TERRITORY_CONFLICT)
                if previous_territory is not None and (
                    previous["vnb_community_id"] != document.get("vnb_community_id")
                ):
                    return None, Diagnostic(LEDGER_VNB_LEG_CONFLICT)
                if previous.get("party_eics_verified") and (
                    previous["sender_id"] != document["sender_id"]
                    or previous["receiver_id"] != document["receiver_id"]
                ):
                    return None, Diagnostic(LEDGER_PARTY_CONFLICT)
                # A legacy document ID does not prove a scoped admission.
                if not options.force and (
                    territory is None or previous_territory is not None
                ):
                    return None, None

            result = storage.save_metering_point_readings(
                rows,
                source_document_id=document_id,
                source_territory=territory,
                refresh_precedence=options.force and territory is not None,
                connection=connection,
            )
            persisted = (
                result["new"]
                + result["corrected"]
                + result.get("source_only", 0)
                + result["unchanged"]
            )
            if persisted != len(rows):
                raise RuntimeError(failure)

            failure = LEDGER_NOT_RECORDED
            if not storage.record_sdat_import(
                {
                    **document,
                    "admitted_territory": territory,
                    "party_eics_verified": True,
                    "admitted_content_sha256": document["admitted_content_sha256"]
                    if territory
                    else None,
                    "row_count": len(rows),
                    "new_count": result["new"],
                    "corrected_count": result["corrected"],
                },
                connection=connection,
            ):
                raise RuntimeError(failure)
    except Exception:
        return None, Diagnostic(failure)
    return result, None


def _check_party_eics(storage, document, territory, connection):
    territories = (
        [territory]
        if territory
        else storage.get_sdat_point_territories(
            document["declared_point_ids"], connection=connection
        )
    )
    failure = storage.check_sdat_party_eics(
        territories, territory=territory, document=document, connection=connection
    )
    return Diagnostic(*failure) if failure else None


def _check_bindings(storage, document, territory, connection):
    failures = storage.get_sdat_import_binding_failures(
        document["declared_point_ids"], territory, connection=connection
    )
    if not failures:
        return None
    details = []
    for binding in failures[:10]:
        point = sdat_e66.mask_point_id(binding["metering_point_id"])
        leg = binding["community_id"]
        reason = (
            "administrator territory unresolved"
            if binding["unresolved"]
            else "assigned to another territory"
        )
        details.append(f"Point {point}, LEG {leg}, {reason}")
    if len(failures) > 10:
        details.append(f"{len(failures) - 10} more points")
    return Diagnostic(TERRITORY_BINDING_FAILED, ". ".join(details))
