# SPDX-License-Identifier: AGPL-3.0-or-later
"""Atheris harness for the E66 and meter-data parsers (#1046).

Every input, however malformed, must end in one of the documented results:

* ``sdat_e66.parse_e66_xml`` returns ``(document, [])`` or ``({}, errors)``
  where every error is a ``"SDAT E66: ..."`` message;
* ``e66_evidence.parse_source`` returns a document or raises
  ``E66EvidenceError``;
* the head checks return a bool, ``extract_document_id`` a string or None, and
  ``header_document_type`` "E66", "E31" or None;
* ``meter_data.parse_sdat_xml`` returns ``(readings, [])`` or
  ``([], [one of its three messages])``;
* ``meter_data.parse_meter_csv`` returns ``(readings, errors)`` with
  ``(timestamp, consumption, production, feed_in)`` readings and text errors.

E66 row volumes and meter readings are finite numbers, and every E66 row
has a positive resolution.

``meter_data.ingest_file`` picks one of the last two by the first character;
the harness gives every input to both.

Anything else, including an unhandled exception, fails the run. libFuzzer then
writes the input to ``-artifact_prefix``. ``tests/test_e66_fuzz.py`` runs this
harness for a bounded number of inputs. For a longer local campaign:

    PYTHONPATH=. python tests/fuzz_e66.py -max_total_time=600 <corpus-dir>

Without a corpus directory the harness seeds itself from the valid fixtures.
To replay a saved input, pass its file instead of a directory.
"""

import io
import math
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import atheris

with atheris.instrument_imports(include=["sdat_e66", "e66_evidence", "meter_data"]):
    import e66_evidence
    import meter_data
    import sdat_e66

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FIXTURE = FIXTURES / "sdat_e66_sample.xml"
# The valid fixtures copied into the scratch corpus.
SAMPLES = [
    FIXTURE,
    *(FIXTURES / f"{utility}_sample.csv" for utility in ("bkw", "ckw", "ekz", "ewz")),
]
# A strict-profile evidence seed and every saved reproducer.
SEEDS = FIXTURES / "e66_fuzz"
# sdat_import reads at most this much before it parses the whole file.
HEAD_LIMIT = 16384
ERROR_PREFIX = "SDAT E66: "
METER_SDAT_ERRORS = {
    "Leere SDAT-Datei",
    "SDAT-Startzeit fehlt",
    "SDAT Parse-Fehler: Ungültiges Dateiformat.",
}


def seed_corpus_dirs(scratch):
    """The valid samples plus the saved seeds and reproducers.

    libFuzzer writes new inputs into the first directory only, so the samples
    go into ``scratch`` and the checked-in directory stays read-only.
    """
    scratch = Path(scratch)
    for sample in SAMPLES:
        (scratch / sample.name).write_bytes(sample.read_bytes())
    return [scratch, SEEDS]


def _check_parse_result(result):
    assert isinstance(result, tuple) and len(result) == 2, type(result).__name__
    document, errors = result
    assert isinstance(document, dict) and isinstance(errors, list)
    if errors:
        assert document == {}, "an error result must carry an empty document"
        for error in errors:
            assert isinstance(error, str) and error.startswith(ERROR_PREFIX), error
    else:
        assert "rows" in document and "warnings" in document
        for row in document["rows"]:
            assert row["resolution_minutes"] > 0, row["resolution_minutes"]
            for field in ("total_kwh", "grid_kwh", "community_kwh"):
                assert row[field] is None or row[field].is_finite(), row[field]


def _check_readings(readings):
    assert isinstance(readings, list)
    for reading in readings:
        assert isinstance(reading, tuple) and len(reading) == 4, reading
        timestamp, *values = reading
        assert isinstance(timestamp, datetime) and timestamp.tzinfo is None
        assert all(isinstance(value, int | float) for value in values), reading
        assert all(math.isfinite(value) for value in values), reading


def _check_meter_sdat_result(result):
    assert isinstance(result, tuple) and len(result) == 2, type(result).__name__
    readings, errors = result
    _check_readings(readings)
    assert isinstance(errors, list)
    if errors:
        assert readings == [], "an error result must carry no readings"
        assert len(errors) == 1 and errors[0] in METER_SDAT_ERRORS, errors


def _check_meter_csv_result(result):
    assert isinstance(result, tuple) and len(result) == 2, type(result).__name__
    readings, errors = result
    _check_readings(readings)
    assert isinstance(errors, list)
    assert all(isinstance(error, str) and error for error in errors), errors


def check_contract(data):
    """Fail an assertion, or let the parser's own exception escape."""
    # Every caller decodes before parsing: sdat_import strictly, the evidence
    # path below too. Replacement keeps the text domain those callers produce.
    text = data.decode("utf-8", errors="replace")
    head = text[:HEAD_LIMIT]

    assert isinstance(sdat_e66.is_e66_document(head), bool)
    assert isinstance(sdat_e66.is_e31_document(head), bool)
    document_id = sdat_e66.extract_document_id(head)
    assert document_id is None or isinstance(document_id, str)
    assert sdat_e66.header_document_type(io.BytesIO(data)) in (None, "E66", "E31")

    for include_evidence_metadata in (False, True):
        _check_parse_result(
            sdat_e66.parse_e66_xml(
                text, include_evidence_metadata=include_evidence_metadata
            )
        )

    try:
        document = e66_evidence.parse_source(data)
    except e66_evidence.E66EvidenceError as error:
        assert error.args and isinstance(error.args[0], str) and error.args[0]
    else:
        assert isinstance(document, dict) and "evidence_sha256" in document

    _check_meter_sdat_result(meter_data.parse_sdat_xml(text))
    _check_meter_csv_result(meter_data.parse_meter_csv(text))


def test_one_input(data):
    check_contract(data)


def main(argv):
    if all(arg.startswith("-") for arg in argv[1:]):
        scratch = tempfile.mkdtemp(prefix="e66-corpus-")
        argv = [*argv, *map(str, seed_corpus_dirs(scratch))]
    atheris.Setup(argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main(sys.argv)
