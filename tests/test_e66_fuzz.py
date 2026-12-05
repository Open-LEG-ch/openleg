# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unexpected E66 and meter-data input ends in documented results (#1046).

``tests/fuzz_e66.py`` mutates the valid fixtures with Atheris. This module runs
it for a bounded number of inputs and keeps every input that once escaped the
documented results as a deterministic case.

    parse_e66_xml   -> (document, []) or ({}, ["SDAT E66: ..."])
    parse_source    -> document, or E66EvidenceError with a diagnostic code
    parse_sdat_xml  -> (readings, []) or ([], ["SDAT Parse-Fehler: ..."])
    parse_meter_csv -> (readings, errors)
"""

import base64
import decimal
import importlib.util
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import e66_evidence
import meter_data
import sdat_e66

ROOT = Path(__file__).resolve().parent.parent
HARNESS = ROOT / "tests" / "fuzz_e66.py"
FIXTURES = ROOT / "tests" / "fixtures"
SAMPLE = (FIXTURES / "sdat_e66_sample.xml").read_text(encoding="utf-8")
SAMPLE_BODY = SAMPLE.split("?>", 1)[1]

INVALID = "SDAT E66: Ungültiges Dateiformat."
NO_DATA = "SDAT E66: Keine Messpunkt-Daten gefunden."

# About ten seconds on a CI runner; raise the runs for a local campaign.
# Atheris runs with the same seed can still differ, so a failure is replayed
# from the input it saves, not by rerunning with the seed.
FUZZ_RUNS = int(os.environ.get("OPENLEG_E66_FUZZ_RUNS", "20000"))
FUZZ_SEED = int(os.environ.get("OPENLEG_E66_FUZZ_SEED", "1046"))
FUZZ_MAX_SECONDS = 90
INPUT_TIMEOUT_SECONDS = 10
# Atheris is not in requirements-dev.txt: it has no wheel for every Python and
# platform contributors use. CI installs it and sets this variable, so there a
# missing Atheris fails the run instead of skipping it.
REQUIRE_ATHERIS = os.environ.get("OPENLEG_REQUIRE_ATHERIS") == "1"


# A strict-profile evidence seed, shared with the harness corpus.
EVIDENCE = (FIXTURES / "e66_fuzz" / "evidence_seed.xml").read_text(encoding="utf-8")


def _evidence_code(data):
    with pytest.raises(e66_evidence.E66EvidenceError) as refused:
        e66_evidence.parse_source(data)
    return str(refused.value)


def test_the_evidence_seed_passes_the_strict_profile():
    document = e66_evidence.parse_source(EVIDENCE.encode())
    assert len(document["rows"]) == 1


# ==== Deterministic regression cases ====


def test_empty_input_is_an_empty_file_error():
    assert sdat_e66.parse_e66_xml("") == ({}, ["SDAT E66: Leere Datei."])
    assert _evidence_code(b"") == "invalid_e66"


def test_truncated_document_is_an_invalid_format():
    assert sdat_e66.parse_e66_xml(SAMPLE[: len(SAMPLE) // 2]) == ({}, [INVALID])
    assert _evidence_code(EVIDENCE.encode()[:-40]) == "invalid_e66"


def test_a_wrong_encoding_declaration_does_not_change_decoded_text():
    """Callers decode as UTF-8 before parsing; the declaration has no say."""
    declared = '<?xml version="1.0" encoding="UTF-16"?>'
    document, errors = sdat_e66.parse_e66_xml(declared + SAMPLE_BODY)
    expected, _ = sdat_e66.parse_e66_xml(SAMPLE)
    assert errors == []
    assert document["rows"] == expected["rows"]

    evidence = EVIDENCE.replace('encoding="utf-8"', 'encoding="UTF-16"')
    assert len(e66_evidence.parse_source(evidence.encode())["rows"]) == 1


def test_bytes_that_contradict_a_utf8_declaration_are_refused():
    latin1 = EVIDENCE.replace("FUZZ-E66-1", "FUZZ-E66-é").encode("latin-1")
    assert _evidence_code(latin1) == "invalid_e66"


def test_very_deep_nesting_ends_in_a_documented_error():
    deep = "<a>" * 100_000 + "</a>" * 100_000
    assert sdat_e66.parse_e66_xml(deep) == ({}, [NO_DATA])
    assert _evidence_code(deep.encode()) == "invalid_e66"

    nested_volume = SAMPLE.replace(
        "<rsm:Volume>0.300</rsm:Volume>",
        "<rsm:Volume>" + "<v>" * 50_000 + "</v>" * 50_000 + "</rsm:Volume>",
        1,
    )
    document, errors = sdat_e66.parse_e66_xml(nested_volume)
    assert errors == []
    assert len(document["rows"]) == 9


@pytest.mark.parametrize(
    "doctype",
    [
        "<!DOCTYPE ValidatedMeteredData_16>",
        '<!DOCTYPE x [<!ENTITY a "aaaa">]>',
        '<!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/passwd">]>',
        '<!DOCTYPE x SYSTEM "http://example.invalid/e66.dtd">',
    ],
    ids=["plain", "internal-entity", "external-entity", "external-dtd"],
)
def test_a_doctype_declaration_is_refused(doctype):
    """E66 is defined by an XML schema; no delivery needs a DTD."""
    declaration = '<?xml version="1.0" encoding="utf-8"?>'
    assert sdat_e66.parse_e66_xml(declaration + doctype + SAMPLE_BODY) == (
        {},
        [INVALID],
    )
    evidence = EVIDENCE.replace("?>\n", "?>\n" + doctype + "\n", 1)
    assert _evidence_code(evidence.encode()) == "invalid_e66"


# Inputs that raised out of parse_e66_xml before #1046. Atheris found the zero
# resolution (seed 1046, about 117,000 runs); the rest came from probing the
# same arithmetic by hand.
ESCAPED_INPUTS = {
    "zero-resolution": SAMPLE.replace(
        "<rsm:Resolution>15</rsm:Resolution>", "<rsm:Resolution>0</rsm:Resolution>"
    ),
    "sequence-beyond-timedelta": SAMPLE.replace(
        "<rsm:Sequence>2</rsm:Sequence>",
        "<rsm:Sequence>99999999999999999</rsm:Sequence>",
        1,
    ),
    "interval-start-before-year-1-utc": SAMPLE.replace(
        "2026-01-05T23:00:00Z", "0001-01-01T00:00:00+01:00"
    ),
    "timestamps-beyond-year-9999": SAMPLE.replace(
        "2026-01-05T23:00:00Z", "9999-12-31T23:59:00Z"
    ),
}


@pytest.mark.parametrize("xml", ESCAPED_INPUTS.values(), ids=ESCAPED_INPUTS.keys())
def test_out_of_range_arithmetic_is_an_invalid_format(xml):
    for include_evidence_metadata in (False, True):
        assert sdat_e66.parse_e66_xml(
            xml, include_evidence_metadata=include_evidence_metadata
        ) == ({}, [INVALID])
    assert _evidence_code(xml.encode()) == "invalid_e66"


@pytest.mark.parametrize(
    "error",
    [decimal.InvalidOperation, decimal.Overflow, OverflowError, ZeroDivisionError],
)
def test_the_observed_arithmetic_errors_are_an_invalid_format(monkeypatch, error):
    def fail(root, **_):
        raise error("probe")

    monkeypatch.setattr(sdat_e66, "_parse_document", fail)
    assert sdat_e66.parse_e66_xml(SAMPLE) == ({}, [INVALID])


def test_another_arithmetic_error_still_escapes(monkeypatch):
    """Only the observed types are a format error; a new defect stays visible."""

    def fail(root, **_):
        raise FloatingPointError("probe")

    monkeypatch.setattr(sdat_e66, "_parse_document", fail)
    with pytest.raises(FloatingPointError):
        sdat_e66.parse_e66_xml(SAMPLE)


def test_the_saved_negative_resolution_reproducer_is_an_invalid_format():
    """It parsed into rows that ran backwards in time before #1057."""
    data = (FIXTURES / "e66_fuzz" / "negative_resolution.xml").read_bytes()
    assert sdat_e66.parse_e66_xml(data.decode("utf-8")) == ({}, [INVALID])
    assert _evidence_code(data) == "invalid_e66"


def test_the_saved_atheris_reproducer_is_an_invalid_format():
    data = (FIXTURES / "e66_fuzz" / "zero_resolution.xml").read_bytes()
    text = data.decode("utf-8", errors="replace")
    assert sdat_e66.parse_e66_xml(text) == ({}, [INVALID])
    assert _evidence_code(data) == "invalid_e66"


# ==== Meter-data parsers behind meter_data.ingest_file ====

METER_INVALID = "SDAT Parse-Fehler: Ungültiges Dateiformat."
METER_CSV_SAMPLES = [
    f"{utility}_sample.csv" for utility in ("bkw", "ckw", "ekz", "ewz")
]
METER_SDAT = (
    "<r><StartDateTime>2026-01-01T00:00:00Z</StartDateTime>"
    "<Resolution>{resolution}</Resolution>"
    "<Observation><Sequence>{sequence}</Sequence><Volume>1.5</Volume></Observation>"
    "</r>"
)


METER_SDAT_REPRODUCER = "meter_sdat_sequence_overflow.xml"


def test_the_checked_in_meter_sdat_seed_parses():
    seed = (FIXTURES / "e66_fuzz" / "meter_sdat_seed.xml").read_text(encoding="utf-8")
    readings, errors = meter_data.parse_sdat_xml(seed)
    assert errors == []
    assert [reading[0].isoformat() for reading in readings] == [
        "2026-01-01T00:00:00",
        "2026-01-01T00:15:00",
    ]


def test_the_meter_sdat_seed_parses():
    readings, errors = meter_data.parse_sdat_xml(
        METER_SDAT.format(resolution=15, sequence=3)
    )
    assert errors == []
    # meter_data stores naive UTC wall time.
    assert readings == [(datetime.fromisoformat("2026-01-01T00:30"), 1.5, 0.0, 0.0)]


@pytest.mark.parametrize(
    ("xml", "error"),
    [
        ("", "Leere SDAT-Datei"),
        ("  \n", "Leere SDAT-Datei"),
        ("<r/>", "SDAT-Startzeit fehlt"),
        ("<r><StartDateTime/></r>", "SDAT-Startzeit fehlt"),
        ("<r>", METER_INVALID),
    ],
    ids=["empty", "blank", "no-start", "empty-start", "truncated"],
)
def test_meter_sdat_errors_are_the_documented_messages(xml, error):
    """The harness accepts exactly these three messages from parse_sdat_xml."""
    assert meter_data.parse_sdat_xml(xml) == ([], [error])


@pytest.mark.parametrize(
    ("resolution", "minutes"),
    [("<Resolution>1</Resolution>", 1), ("<Resolution>0</Resolution>", 15), ("", 15)],
    ids=["one-minute", "zero-falls-back", "missing-falls-back"],
)
def test_meter_sdat_resolution_spaces_the_readings(resolution, minutes):
    xml = METER_SDAT.format(resolution=1, sequence=2).replace(
        "<Resolution>1</Resolution>", resolution
    )
    readings, errors = meter_data.parse_sdat_xml(xml)
    assert errors == []
    assert readings[0][0] == datetime.fromisoformat("2026-01-01T00:00") + timedelta(
        minutes=minutes
    )


METER_SDAT_OVERFLOWS = {
    "sequence-beyond-timedelta": METER_SDAT.format(
        resolution=15, sequence=99999999999999999
    ),
    "sequence-beyond-year-9999": METER_SDAT.format(resolution=15, sequence=999999999),
    "negative-sequence-beyond-timedelta": METER_SDAT.format(
        resolution=15, sequence=-99999999999
    ),
    "resolution-beyond-timedelta": METER_SDAT.format(
        resolution=99999999999999999999, sequence=2
    ),
    "start-at-the-end-of-year-9999": METER_SDAT.format(
        resolution=15, sequence=3
    ).replace("2026-01-01T00:00:00Z", "9999-12-31T23:59:00Z"),
}


@pytest.mark.parametrize(
    "xml", METER_SDAT_OVERFLOWS.values(), ids=METER_SDAT_OVERFLOWS.keys()
)
def test_out_of_range_meter_sdat_timestamps_are_an_invalid_format(xml):
    """These raised OverflowError out of meter_data.ingest_file before #1046."""
    assert meter_data.parse_sdat_xml(xml) == ([], [METER_INVALID])


NON_FINITE_VOLUMES = ["inf", "-inf", "nan", "Infinity", "-Infinity", "NaN"]


@pytest.mark.parametrize("volume", NON_FINITE_VOLUMES)
def test_a_non_finite_meter_sdat_volume_is_an_invalid_format(volume):
    """float() reads these; they reached ingest_file as readings before #1059."""
    xml = METER_SDAT.format(resolution=15, sequence=1).replace(
        "<Volume>1.5</Volume>", f"<Volume>{volume}</Volume>"
    )
    assert meter_data.parse_sdat_xml(xml) == ([], [METER_INVALID])


@pytest.mark.parametrize("volume", NON_FINITE_VOLUMES)
def test_a_non_finite_e66_volume_is_an_invalid_format(volume):
    """Decimal reads these; the strict evidence profile already refused them."""
    xml = SAMPLE.replace(
        "<rsm:Volume>0.300</rsm:Volume>", f"<rsm:Volume>{volume}</rsm:Volume>", 1
    )
    assert xml != SAMPLE
    for include_evidence_metadata in (False, True):
        assert sdat_e66.parse_e66_xml(
            xml, include_evidence_metadata=include_evidence_metadata
        ) == ({}, [INVALID])


def test_the_saved_non_finite_reproducers_are_an_invalid_format():
    e66 = (FIXTURES / "e66_fuzz" / "e66_infinite_volume.xml").read_text("utf-8")
    assert sdat_e66.parse_e66_xml(e66) == ({}, [INVALID])
    meter = (FIXTURES / "e66_fuzz" / "meter_sdat_nan_volume.xml").read_text("utf-8")
    assert meter_data.parse_sdat_xml(meter) == ([], [METER_INVALID])


def test_the_saved_meter_sdat_reproducer_is_an_invalid_format():
    data = (FIXTURES / "e66_fuzz" / METER_SDAT_REPRODUCER).read_bytes()
    text = data.decode("utf-8", errors="replace")
    assert meter_data.parse_sdat_xml(text) == ([], [METER_INVALID])
    # The upload route's parser: the failure is reported, nothing is stored.
    assert meter_data.ingest_file("building-1", text) == {
        "success": False,
        "readings_count": 0,
        "errors": [METER_INVALID],
    }


@pytest.mark.parametrize("sample", METER_CSV_SAMPLES)
def test_the_meter_csv_seeds_parse(sample):
    readings, errors = meter_data.parse_meter_csv(
        (FIXTURES / sample).read_text(encoding="utf-8")
    )
    assert readings and errors == []


# ==== Bounded Atheris run ====


def test_scorecard_recognises_the_harness():
    """OpenSSF Scorecard's Fuzzing check looks for `import atheris` in *.py."""
    assert re.search(r"^import atheris$", HARNESS.read_text(), re.MULTILINE)


def _require_atheris():
    if importlib.util.find_spec("atheris") is None:
        if REQUIRE_ATHERIS:
            pytest.fail("OPENLEG_REQUIRE_ATHERIS=1 but atheris is not installed")
        pytest.skip("pip install atheris==3.0.0 to run the bounded campaign")


def _load_harness():
    _require_atheris()
    spec = importlib.util.spec_from_file_location("fuzz_e66", HARNESS)
    harness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(harness)
    return harness


def test_the_harness_accepts_the_valid_fixtures():
    harness = _load_harness()
    for sample in ["sdat_e66_sample.xml", *METER_CSV_SAMPLES]:
        harness.check_contract((FIXTURES / sample).read_bytes())
    harness.check_contract((FIXTURES / "e66_fuzz" / "meter_sdat_seed.xml").read_bytes())


NOON = datetime.fromisoformat("2026-01-01T12:00")


@pytest.mark.parametrize(
    ("parser", "result"),
    [
        ("parse_sdat_xml", ([], ["SDAT: anything"])),
        ("parse_sdat_xml", ([(NOON, 1.0, 0.0, 0.0)], [METER_INVALID])),
        ("parse_sdat_xml", ([("2026-01-01", 1.0, 0.0, 0.0)], [])),
        ("parse_meter_csv", ([(NOON, "1,0", 0.0, 0.0)], [])),
        ("parse_meter_csv", ([], [None])),
        ("parse_meter_csv", ([(NOON, 1.0, 0.0)], [])),
        ("parse_sdat_xml", ([(NOON, float("nan"), 0.0, 0.0)], [])),
        ("parse_meter_csv", ([(NOON, 1.0, float("inf"), 0.0)], [])),
    ],
    ids=[
        "unknown-sdat-message",
        "sdat-error-with-readings",
        "sdat-text-timestamp",
        "csv-text-value",
        "csv-empty-error",
        "csv-three-field-reading",
        "sdat-nan-volume",
        "csv-infinite-value",
    ],
)
def test_the_harness_rejects_a_meter_result_outside_the_contract(
    monkeypatch, parser, result
):
    harness = _load_harness()
    monkeypatch.setattr(harness.meter_data, parser, lambda _text: result)
    with pytest.raises(AssertionError):
        harness.check_contract(SAMPLE.encode())


E66_ROW = {
    "measured_at": NOON,
    "resolution_minutes": 15,
    "total_kwh": decimal.Decimal("0.300"),
    "grid_kwh": decimal.Decimal("0.200"),
    "community_kwh": None,
}
E66_ROWS_OUTSIDE_THE_CONTRACT = {
    "infinite-volume": {**E66_ROW, "total_kwh": decimal.Decimal("Infinity")},
    "nan-volume": {**E66_ROW, "grid_kwh": decimal.Decimal("NaN")},
    "negative-resolution": {**E66_ROW, "resolution_minutes": -15},
    "zero-resolution": {**E66_ROW, "resolution_minutes": 0},
}


@pytest.mark.parametrize(
    "row",
    E66_ROWS_OUTSIDE_THE_CONTRACT.values(),
    ids=E66_ROWS_OUTSIDE_THE_CONTRACT.keys(),
)
def test_the_harness_rejects_an_e66_row_outside_the_contract(monkeypatch, row):
    harness = _load_harness()
    document = {"rows": [row], "warnings": []}
    monkeypatch.setattr(
        harness.sdat_e66, "parse_e66_xml", lambda _text, **_: (document, [])
    )
    with pytest.raises(AssertionError):
        harness.check_contract(SAMPLE.encode())


def test_fuzzed_input_stays_within_the_documented_results(tmp_path):
    _require_atheris()
    corpus = tmp_path / "corpus"
    artifacts = tmp_path / "artifacts"
    corpus.mkdir()
    artifacts.mkdir()
    for sample in ["sdat_e66_sample.xml", *METER_CSV_SAMPLES]:
        (corpus / sample).write_bytes((FIXTURES / sample).read_bytes())

    command = [
        sys.executable,
        str(HARNESS),
        f"-runs={FUZZ_RUNS}",
        f"-seed={FUZZ_SEED}",
        f"-max_total_time={FUZZ_MAX_SECONDS}",
        f"-timeout={INPUT_TIMEOUT_SECONDS}",
        "-max_len=20000",
        f"-artifact_prefix={artifacts}/",
        str(corpus),
        str(FIXTURES / "e66_fuzz"),
    ]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            filter(None, (str(ROOT), os.getenv("PYTHONPATH")))
        ),
    }
    result = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=FUZZ_MAX_SECONDS + 60,
        check=False,
    )

    saved = sorted(artifacts.iterdir())
    reproducers = "\n".join(
        f"{path} base64={base64.b64encode(path.read_bytes()).decode()}"
        for path in saved
    )
    assert result.returncode == 0 and not saved, (
        f"Atheris exit {result.returncode}. Reproducing input:\n{reproducers}\n"
        f"Replay: PYTHONPATH=. python tests/fuzz_e66.py <file>\n"
        f"{result.stdout[-2000:]}\n{result.stderr[-4000:]}"
    )
    assert re.search(r"^Done \d+ runs in \d+ second", result.stderr, re.MULTILINE), (
        result.stderr[-2000:]
    )


def test_huge_finite_volume_returns_the_documented_error():
    assert "0.300" in SAMPLE
    huge = SAMPLE.replace("0.300", "1E+1000000", 1)
    for evidence in (False, True):
        assert sdat_e66.parse_e66_xml(huge, include_evidence_metadata=evidence) == (
            {},
            [INVALID],
        )
