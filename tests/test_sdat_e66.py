# SPDX-License-Identifier: AGPL-3.0-or-later
"""Parser contract for Swiss ebIX E66 (ValidatedMeteredData_16) documents.

An E66 file carries one series per (metering point, direction, product
channel). The parser folds the three product channels of a (point, direction)
pair into one wide row, derives each timestamp from the block interval and the
observation sequence, and reports data problems as warnings rather than
refusing the file.
"""

import io
import os
import random
import re
import time
from datetime import UTC, datetime
from decimal import Decimal

import pytest

import sdat_e66
from sdat_eic import valid_eic

FIXTURES_DIR = os.path.join(os.path.dirname(__file__), "fixtures")

POINT_ONE = "CH000000000000000000000000000001"
POINT_TWO = "CH000000000000000000000000000002"


def _load_fixture(filename):
    with open(os.path.join(FIXTURES_DIR, filename), encoding="utf-8") as handle:
        return handle.read()


def _sample():
    return _load_fixture("sdat_e66_sample.xml")


def _parsed():
    document, errors = sdat_e66.parse_e66_xml(_sample())
    assert errors == [], errors
    return document


def _row(rows, point, direction, sequence):
    measured_at = datetime(2026, 1, 5, 23, 0, tzinfo=UTC)
    measured_at = measured_at.replace(minute=15 * (sequence - 1))
    for row in rows:
        if (
            row["metering_point_id"] == point
            and row["direction"] == direction
            and row["measured_at"] == measured_at
        ):
            return row
    raise AssertionError(f"no row for {point} {direction} seq {sequence}")


# ==== Document metadata ====


# ENTSO-E EIC Data Exchange Implementation Guide v1.2, pp. 20–21.
@pytest.mark.parametrize(
    "eic,expected",
    [
        ("11Y123456789012T", True),
        ("11XRWENET12345-2", True),
        ("10Z317973010277Q", False),
    ],
)
def test_validates_published_eic_checksum_examples(eic, expected):
    assert valid_eic(eic) is expected


def test_parses_document_metadata():
    document = _parsed()
    assert document["document_id"] == "TESTDOC-1"
    assert document["doc_type"] == "E66"
    assert document["vnb_community_id"] == "TEST-COMMUNITY"
    assert document["block_count"] == 9
    assert document["period_start"] == datetime(2026, 1, 5, 23, 0, tzinfo=UTC)
    assert document["period_end"] == datetime(2026, 1, 5, 23, 45, tzinfo=UTC)


def test_reports_the_distinct_metering_points():
    document = _parsed()
    assert document["point_ids"] == [POINT_ONE, POINT_TWO]


def test_folds_three_channels_per_pair_into_one_row_each():
    document = _parsed()
    assert len(document["rows"]) == 9


# ==== Timestamps ====


def test_derives_timestamps_from_sequence_and_resolution():
    rows = _parsed()["rows"]
    stamps = sorted(
        row["measured_at"] for row in rows if row["metering_point_id"] == POINT_ONE
    )
    assert stamps == [
        datetime(2026, 1, 5, 23, 0, tzinfo=UTC),
        datetime(2026, 1, 5, 23, 15, tzinfo=UTC),
        datetime(2026, 1, 5, 23, 30, tzinfo=UTC),
    ]


def test_every_timestamp_is_timezone_aware_utc():
    for row in _parsed()["rows"]:
        assert row["measured_at"].tzinfo is not None
        assert row["measured_at"].utcoffset() == UTC.utcoffset(None)


def test_rows_are_labelled_with_the_interval_start():
    rows = _parsed()["rows"]
    first = _row(rows, POINT_ONE, "consumption", 1)
    assert first["measured_at"] == datetime(2026, 1, 5, 23, 0, tzinfo=UTC)
    assert first["resolution_minutes"] == 15


# ==== Channel folding ====


def test_wide_row_carries_total_grid_and_community():
    row = _row(_parsed()["rows"], POINT_ONE, "consumption", 1)
    assert row["total_kwh"] == Decimal("0.100")
    assert row["grid_kwh"] == Decimal("0.060")
    assert row["community_kwh"] == Decimal("0.040")


def test_volumes_are_decimals_not_floats():
    row = _row(_parsed()["rows"], POINT_ONE, "consumption", 1)
    for field in ("total_kwh", "grid_kwh", "community_kwh"):
        assert isinstance(row[field], Decimal), f"{field} must stay Decimal"


# ==== The dual role point ====


def test_dual_role_point_yields_both_directions():
    rows = _parsed()["rows"]
    directions = {
        row["direction"] for row in rows if row["metering_point_id"] == POINT_TWO
    }
    assert directions == {"consumption", "production"}


def test_dual_role_point_rows_do_not_collide():
    rows = _parsed()["rows"]
    keys = {
        (row["metering_point_id"], row["direction"], row["measured_at"]) for row in rows
    }
    assert len(keys) == len(rows), "point, direction and time must be unique together"
    consumption = _row(rows, POINT_TWO, "consumption", 1)
    production = _row(rows, POINT_TWO, "production", 1)
    assert consumption["measured_at"] == production["measured_at"]
    assert consumption["total_kwh"] != production["total_kwh"]


# ==== Condition ====


def test_condition_rolls_up_from_a_non_total_channel():
    rows = _parsed()["rows"]
    flagged = [row for row in rows if row["condition_code"] is not None]
    assert len(flagged) == 1
    assert flagged[0]["condition_code"] == "21"
    assert flagged[0]["metering_point_id"] == POINT_TWO
    assert flagged[0]["direction"] == "production"


# ==== Balance validation ====


def test_rounding_inside_tolerance_does_not_warn():
    document = _parsed()
    balance_warnings = [w for w in document["warnings"] if "Kanalsumme" in w]
    assert balance_warnings == [], document["warnings"]


def test_channel_imbalance_warns_but_still_returns_rows():
    document, errors = sdat_e66.parse_e66_xml(E66_IMBALANCED)
    assert errors == []
    assert document["rows"], "an imbalance must not discard the data"
    assert any("Kanalsumme" in warning for warning in document["warnings"])


def test_missing_channel_is_null_and_warns():
    document, errors = sdat_e66.parse_e66_xml(E66_MISSING_CHANNEL)
    assert errors == []
    assert document["rows"][0]["community_kwh"] is None
    assert any("Kanal" in warning for warning in document["warnings"])


# ==== Hard errors ====


def test_unexpected_measure_unit_is_a_hard_error():
    document, errors = sdat_e66.parse_e66_xml(E66_BAD_UNIT)
    assert document == {}
    assert errors and "Masseinheit" in errors[0]


@pytest.mark.parametrize(
    ("profile", "old", "new"),
    [
        (
            "C40",
            "\n      <rsm:StartDateTime>2026-01-05T23:00:00Z",
            "\n      <rsm:StartDateTime>2026-01-05T23:15:00Z",
        ),
        # C40 allows only 15 minutes, so a mixed resolution needs another code.
        (
            "E44",
            "<rsm:Resolution>15</rsm:Resolution>",
            "<rsm:Resolution>30</rsm:Resolution>",
        ),
    ],
    ids=["start", "resolution"],
)
def test_one_series_cannot_mix_interval_definitions(profile, old, new):
    xml = _sample().replace(">C40<", f">{profile}<").replace(old, new, 1)
    assert old in _sample() and new in xml

    document, errors = sdat_e66.parse_e66_xml(xml)

    assert document == {}
    assert errors and "widersprüchliche Intervalle" in errors[0]


INVALID_FORMAT = "SDAT E66: Ungültiges Dateiformat."


@pytest.mark.parametrize(
    ("resolution", "unit"),
    [("-15", "MIN"), ("-1", "MIN"), ("-1", "HOUR"), ("0", "MIN"), ("-0", "HOUR")],
    ids=["minus-15-min", "minus-1-min", "minus-1-hour", "zero-min", "minus-zero-hour"],
)
def test_a_resolution_of_zero_or_less_is_an_invalid_format(resolution, unit):
    """A negative resolution ran the timestamps backwards before #1057."""
    xml = _sample().replace(
        "<rsm:Resolution>15</rsm:Resolution>\n      <rsm:Unit>MIN</rsm:Unit>",
        f"<rsm:Resolution>{resolution}</rsm:Resolution>\n"
        f"      <rsm:Unit>{unit}</rsm:Unit>",
    )
    assert xml != _sample()
    for include_evidence_metadata in (False, True):
        assert sdat_e66.parse_e66_xml(
            xml, include_evidence_metadata=include_evidence_metadata
        ) == ({}, [INVALID_FORMAT])


def test_one_negative_block_refuses_the_whole_document():
    xml = _sample().replace(
        "<rsm:Resolution>15</rsm:Resolution>",
        "<rsm:Resolution>-15</rsm:Resolution>",
        1,
    )
    assert sdat_e66.parse_e66_xml(xml) == ({}, [INVALID_FORMAT])


def _with_resolution(resolution, unit, end, profile="C40"):
    xml = (
        _sample()
        .replace(
            "<rsm:Resolution>15</rsm:Resolution>\n      <rsm:Unit>MIN</rsm:Unit>",
            f"<rsm:Resolution>{resolution}</rsm:Resolution>\n"
            f"      <rsm:Unit>{unit}</rsm:Unit>",
        )
        .replace(
            "<rsm:EndDateTime>2026-01-05T23:45:00Z</rsm:EndDateTime>",
            f"<rsm:EndDateTime>{end}</rsm:EndDateTime>",
        )
        .replace(
            "<rsm:VSENationalCode>C40</rsm:VSENationalCode>",
            f"<rsm:VSENationalCode>{profile}</rsm:VSENationalCode>",
        )
    )
    assert xml.count(f"<rsm:Resolution>{resolution}</rsm:Resolution>") == 9
    return xml


@pytest.mark.parametrize(
    ("resolution", "unit", "end"),
    [
        ("5", "MIN", "2026-01-05T23:15:00Z"),
        ("60", "MIN", "2026-01-06T02:00:00Z"),
        ("1", "HOUR", "2026-01-06T02:00:00Z"),
    ],
    ids=["5-min", "60-min", "1-hour"],
)
def test_a_c40_document_needs_a_quarter_hour_resolution(resolution, unit, end):
    """VSE SDAT-CH 2025 V2 §1.12.3 fixes C40 at 15 minutes (#1057)."""
    xml = _with_resolution(resolution, unit, end)
    for include_evidence_metadata in (False, True):
        assert sdat_e66.parse_e66_xml(
            xml, include_evidence_metadata=include_evidence_metadata
        ) == ({}, [INVALID_FORMAT])


@pytest.mark.parametrize("unit", ["MIN", "min"])
def test_a_c40_document_with_a_quarter_hour_resolution_parses(unit):
    xml = _with_resolution("15", unit, "2026-01-05T23:45:00Z")
    for include_evidence_metadata in (False, True):
        document, errors = sdat_e66.parse_e66_xml(
            xml, include_evidence_metadata=include_evidence_metadata
        )
        assert errors == []
        assert len(document["rows"]) == 9
        assert {row["resolution_minutes"] for row in document["rows"]} == {15}


def test_other_profiles_keep_their_resolution():
    """Only C40 is checked; other E66 codes parse as before."""
    xml = _with_resolution("5", "MIN", "2026-01-05T23:15:00Z", profile="E44")

    document, errors = sdat_e66.parse_e66_xml(xml)

    assert errors == []
    assert len(document["rows"]) == 9
    assert {row["resolution_minutes"] for row in document["rows"]} == {5}


def test_a_block_with_an_unsupported_resolution_unit_is_skipped_and_flagged():
    """E66 resolutions here are MIN or HOUR; another unit drops only its block."""
    xml = _sample().replace(
        "<rsm:Unit>MIN</rsm:Unit>",
        "<rsm:Unit>DAY</rsm:Unit>",
        1,
    )

    document, errors = sdat_e66.parse_e66_xml(xml)

    assert errors == []
    assert (
        "Messpunkt ...000001: Intervall oder Auflösung fehlt, Block übersprungen."
        in (document["warnings"])
    )
    assert (
        "Messpunkt ...000001 (consumption): Kanal total fehlt."
        in (document["warnings"])
    )
    assert all(row["total_kwh"] is None for row in document["rows"][:3])
    assert all(row["resolution_minutes"] == 15 for row in document["rows"])


_FIRST_RESOLUTION = (
    "    <rsm:Resolution>\n"
    "      <rsm:Resolution>15</rsm:Resolution>\n"
    "      <rsm:Unit>MIN</rsm:Unit>\n"
    "    </rsm:Resolution>\n"
)
_UNKNOWN_PRODUCT = "Messpunkt ...000001: unbekannter Produktcode übersprungen."
_NO_RESOLUTION = (
    "Messpunkt ...000001: Intervall oder Auflösung fehlt, Block übersprungen."
)


def _first_block(resolution, *, unknown_product):
    """Change the resolution of the first block, and maybe its product code."""
    xml = _sample().replace(_FIRST_RESOLUTION, resolution, 1)
    if unknown_product:
        xml = xml.replace(">8716867000030<", ">9999999999999<", 1)
    first_block = xml.split("</rsm:MeteringData>", 1)[0]
    assert resolution in first_block
    assert unknown_product == (">9999999999999<" in first_block)
    return xml


def _resolution(value, unit):
    return (
        "    <rsm:Resolution>\n"
        f"      <rsm:Resolution>{value}</rsm:Resolution>\n"
        f"      <rsm:Unit>{unit}</rsm:Unit>\n"
        "    </rsm:Resolution>\n"
    )


@pytest.mark.parametrize(
    "resolution",
    [_resolution("-15", "MIN"), _resolution("30", "MIN")],
    ids=["non-positive", "c40-not-15-min"],
)
def test_an_unknown_product_does_not_hide_a_bad_resolution(resolution):
    """A skipped block cannot let a partial delivery through (#1057)."""
    xml = _first_block(resolution, unknown_product=True)
    for include_evidence_metadata in (False, True):
        assert sdat_e66.parse_e66_xml(
            xml, include_evidence_metadata=include_evidence_metadata
        ) == ({}, [INVALID_FORMAT])


@pytest.mark.parametrize(
    ("resolution", "unknown_product", "warning"),
    [
        ("", True, _UNKNOWN_PRODUCT),
        (_resolution("1", "DAY"), True, _UNKNOWN_PRODUCT),
        ("", False, _NO_RESOLUTION),
        (_resolution("1", "DAY"), False, _NO_RESOLUTION),
    ],
    ids=[
        "missing-unknown-product",
        "day-unknown-product",
        "missing",
        "day",
    ],
)
def test_an_absent_or_unsupported_resolution_skips_only_its_block(
    resolution, unknown_product, warning
):
    """VSE marks Resolution [0..1], so such a block drops with a warning."""
    xml = _first_block(resolution, unknown_product=unknown_product)
    for include_evidence_metadata in (False, True):
        document, errors = sdat_e66.parse_e66_xml(
            xml, include_evidence_metadata=include_evidence_metadata
        )
        assert errors == []
        assert warning in document["warnings"]
        assert len(document["rows"]) == 9
        assert all(row["total_kwh"] is None for row in document["rows"][:3])


def test_empty_input_returns_an_error():
    document, errors = sdat_e66.parse_e66_xml("")
    assert document == {}
    assert errors


def test_malformed_xml_does_not_leak_the_input():
    secret = "sensitive test payload"
    document, errors = sdat_e66.parse_e66_xml(f"<broken>{secret}")
    assert document == {}
    assert errors
    assert all(secret not in message for message in errors)


def test_oversize_input_is_rejected(monkeypatch):
    monkeypatch.setattr(sdat_e66, "MAX_E66_BYTES", 100)
    document, errors = sdat_e66.parse_e66_xml(_sample())
    assert document == {}
    assert errors and "gross" in errors[0]


def test_parser_never_raises_on_truncated_input():
    """Not raising is half of it; the other half is saying what went wrong.

    The arity of the return value passed even for a parser that swallowed the
    truncation and answered with an empty document and no error, which the
    importer would have stored as a delivery containing nothing.
    """
    sample = _sample()
    for cut in range(0, len(sample), max(1, len(sample) // 12)):
        document, errors = sdat_e66.parse_e66_xml(sample[:cut])

        assert errors, f"truncation at {cut} reported no error"
        assert not document.get("rows"), (
            f"truncation at {cut} yielded rows the file does not contain"
        )


def test_duplicate_sequence_is_rejected():
    document, errors = sdat_e66.parse_e66_xml(E66_DUPLICATE_SEQUENCE)
    assert document == {}
    assert errors and "doppelte Sequenz" in errors[0]
    assert POINT_ONE not in errors[0]
    assert "...000001" in errors[0]


# ==== Document type detection ====


def test_recognises_an_e66_document():
    assert sdat_e66.is_e66_document(_sample()) is True


def test_does_not_recognise_an_e31_document():
    assert sdat_e66.is_e66_document(E31_SAMPLE) is False


def test_parsing_an_e31_document_returns_an_error_not_a_crash():
    document, errors = sdat_e66.parse_e66_xml(E31_SAMPLE)
    assert document == {}
    assert errors


def test_recognises_an_e31_document():
    assert sdat_e66.is_e31_document(E31_SAMPLE) is True


def test_an_e66_document_is_not_an_e31():
    assert sdat_e66.is_e31_document(_sample()) is False


def test_unknown_xml_is_neither_e66_nor_e31():
    # The importer treats an unrecognised file differently from a known E31
    # sibling, so "not E66" must not be read as "therefore E31".
    foreign = "<?xml version='1.0'?><something-else/>"
    assert sdat_e66.is_e66_document(foreign) is False
    assert sdat_e66.is_e31_document(foreign) is False


def test_empty_input_is_not_an_e31():
    assert sdat_e66.is_e31_document("") is False
    assert sdat_e66.is_e31_document(None) is False


# ==== Header type from the parsed header (#1092) ====


def _header_type(text):
    return sdat_e66.header_document_type(io.BytesIO(text.encode("utf-8")))


def test_header_type_reads_e66_and_e31():
    assert _header_type(_sample()) == "E66"
    assert _header_type(E31_SAMPLE) == "E31"


def test_header_type_ignores_markup_xml_ignores():
    # Padding pushes the real code past the substring checks, and the decoys
    # name the other type. Only the parsed header counts.
    padding = " " * 8192
    decoys = (
        f"<!-- AggregatedMeteredData_13 E31 {padding} -->",
        f"<?note AggregatedMeteredData_13 E31 {padding}?>",
    )
    sample = _sample().replace("ebIX E66 sample", "ebIX sample", 1)
    for decoy in decoys:
        e66 = sample.replace(
            "<rsm:InstanceDocument>", decoy + "<rsm:InstanceDocument>", 1
        )
        assert sdat_e66.is_e66_document(e66) is False
        assert _header_type(e66) == "E66"
    cdata = "<![CDATA[ E66 ]]>"
    e31 = E31_SAMPLE.replace("<rsm:InstanceDocument>", cdata + "<rsm:InstanceDocument>")
    assert _header_type(e31) == "E31"


def _block_before_header(text):
    block_start = text.index("<rsm:MeteringData>")
    block_end = text.index("</rsm:MeteringData>") + len("</rsm:MeteringData>")
    header = text.index("<rsm:ValidatedMeteredData_HeaderInformation>")
    return (
        text[:header]
        + text[block_start:block_end]
        + text[header:block_start]
        + text[block_end:]
    )


def test_header_type_reads_e66_wherever_the_full_parser_does():
    # parse_e66_xml takes the first HeaderInformation child of any root.
    variants = (
        _sample().replace("ValidatedMeteredData_", "AggregatedMeteredData_"),
        _block_before_header(_sample()),
    )
    for text in variants:
        document, errors = sdat_e66.parse_e66_xml(text)
        assert errors == [] and document["document_id"] == "TESTDOC-1"
        assert _header_type(text) == "E66"


def test_header_type_confirms_e31_only_from_the_first_child_of_its_root():
    late = E31_SAMPLE.replace(
        "<rsm:AggregatedMeteredData_HeaderInformation>",
        "<rsm:MeteringData/><rsm:AggregatedMeteredData_HeaderInformation>",
    )
    assert _header_type(late) is None
    assert sdat_e66.has_e31_header(late) is False
    wrong_root = E31_SAMPLE.replace(
        "AggregatedMeteredData_13", "ValidatedMeteredData_16"
    )
    assert _header_type(wrong_root) is None


def test_header_type_reads_the_first_instance_document_like_the_full_parser():
    first_is_e31 = _sample().replace(
        "<rsm:InstanceDocument>",
        "<rsm:InstanceDocument><rsm:DocumentType><rsm:ebIXCode>E31</rsm:ebIXCode>"
        "</rsm:DocumentType></rsm:InstanceDocument><rsm:InstanceDocument>",
        1,
    )
    assert sdat_e66.parse_e66_xml(first_is_e31)[1] != []
    assert _header_type(first_is_e31) is None


def test_header_type_memory_stays_flat_before_the_header(tmp_path):
    # Sol review of #1092: a large unknown file must not be held in memory.
    import gzip
    import tracemalloc

    path = tmp_path / "wide.xml.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write("<r><w>" + "<a><b/></a>" * 100_000 + "</w></r>")
    tracemalloc.start()
    try:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
            assert sdat_e66.header_document_type(handle) is None
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 4_000_000, f"{peak} bytes"


def test_header_type_memory_stays_flat_for_deep_nesting():
    # CodeRabbit on #1113: no element ends while the nesting deepens, so
    # every open ancestor stays alive. 100'000 levels fit in 700 kB.
    import tracemalloc

    deep = "<r>" + "<a>" * 100_000 + "</a>" * 100_000 + "</r>"
    tracemalloc.start()
    try:
        assert _header_type(deep) is None
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 4_000_000, f"{peak} bytes"


def test_header_type_reads_a_header_after_content_at_the_depth_limit():
    # Elements may nest up to the limit, counting the root as level one.
    levels = sdat_e66.MAX_HEADER_SCAN_DEPTH - 1
    header = "<rsm:ValidatedMeteredData_HeaderInformation>"

    def nested_before_header(count):
        junk = "<x>" * count + "</x>" * count
        return _sample().replace(header, junk + header, 1)

    assert _header_type(nested_before_header(levels)) == "E66"
    assert _header_type(nested_before_header(levels + 1)) is None


def test_header_type_stops_at_the_size_limit(tmp_path, monkeypatch):
    # Sol review of #1092: one large text node is buffered until it ends, so
    # the scan must stop at the size the full parser refuses anyway.
    import gzip
    import tracemalloc

    monkeypatch.setattr(sdat_e66, "MAX_E66_BYTES", 1_000_000)
    path = tmp_path / "text.xml.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write("<r><metadata>" + "x" * 8_000_000 + "</metadata></r>")
    tracemalloc.start()
    try:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as handle:
            assert sdat_e66.header_document_type(handle) is None
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 4_000_000, f"{peak} bytes"
    # Within the limit, a real header is still found.
    assert _header_type(_sample()) == "E66"


def test_header_type_is_none_for_anything_else():
    for text in (
        "",
        "not xml",
        "<?xml version='1.0'?><something-else/>",
        _sample()[:600],
        "<rsm:ValidatedMeteredData_16 xmlns:rsm='x'><rsm:Other/></rsm:ValidatedMeteredData_16>",
        '<?xml version="1.0" encoding="no-such-codec"?><a/>',
        '<?xml version="1.0" encoding="shift_jis"?><a/>',
    ):
        assert _header_type(text) is None


def test_header_type_stops_at_the_end_of_the_header():
    # Everything after the header may be broken; the type is already known.
    head_end = _sample().index("</rsm:ValidatedMeteredData_HeaderInformation>")
    cut = _sample()[: head_end + 60] + "<<<broken"
    assert _header_type(cut) == "E66"


# ==== Cheap identity ====


def test_extracts_the_header_document_id_not_a_block_one():
    # The fixture carries ten DocumentID elements: TESTDOC-1 in the header and
    # TESTDOC-1@1..@9 one per block. Three of them sit inside the first 4096
    # characters, so "the first match" is not a safe rule. Only the id inside
    # InstanceDocument identifies the delivery, and it is the ledger key.
    assert sdat_e66.extract_document_id(_sample()) == "TESTDOC-1"


def test_extracts_the_document_id_from_a_truncated_head():
    # The caller passes a bounded prefix, not the whole document.
    head = _sample()[:16384]
    assert sdat_e66.extract_document_id(head) == "TESTDOC-1"


def test_extracts_the_document_id_of_an_e31():
    assert sdat_e66.extract_document_id(E31_SAMPLE) == "AGG-1"


def test_returns_none_when_there_is_no_document_id():
    # None must make the caller do the full work rather than skip the file.
    assert sdat_e66.extract_document_id("<not-sdat/>") is None
    assert sdat_e66.extract_document_id("") is None
    assert sdat_e66.extract_document_id(None) is None


def test_returns_none_when_the_head_cuts_off_before_the_id():
    assert sdat_e66.extract_document_id(_sample()[:200]) is None


def test_ignores_a_document_id_outside_the_instance_document():
    # A block id alone must not be mistaken for the delivery id.
    orphan = (
        "<?xml version='1.0'?><rsm:ValidatedMeteredData_16 xmlns:rsm='x'>"
        "<rsm:MeteringData><rsm:DocumentID>BLOCK-ONLY@1</rsm:DocumentID>"
        "</rsm:MeteringData></rsm:ValidatedMeteredData_16>"
    )
    assert sdat_e66.extract_document_id(orphan) is None


DOCUMENT_ID_CASES = {
    "unprefixed": (
        "<InstanceDocument><DocumentID>PLAIN-1</DocumentID></InstanceDocument>",
        "PLAIN-1",
    ),
    "attributes-and-whitespace": (
        (
            '<rsm:InstanceDocument a="1">\n  <rsm:DocumentID schemeID="x">'
            "  ID-2\n</rsm:DocumentID ></rsm:InstanceDocument>"
        ),
        "ID-2",
    ),
    "first-id-in-the-instance-wins": (
        (
            "<rsm:InstanceDocument><rsm:Creation>2026</rsm:Creation>"
            "<rsm:DocumentID>FIRST</rsm:DocumentID><rsm:DocumentID>SECOND</rsm:DocumentID>"
            "</rsm:InstanceDocument>"
        ),
        "FIRST",
    ),
    "blank-id": (
        (
            "<rsm:InstanceDocument><rsm:DocumentID>  </rsm:DocumentID>"
            "<rsm:DocumentID>LATER</rsm:DocumentID></rsm:InstanceDocument>"
        ),
        None,
    ),
    "empty-id": (
        (
            "<rsm:InstanceDocument><rsm:DocumentID></rsm:DocumentID>"
            "<rsm:DocumentID>LATER</rsm:DocumentID></rsm:InstanceDocument>"
        ),
        "LATER",
    ),
    "id-after-the-instance-closes": (
        (
            "<rsm:InstanceDocument></rsm:InstanceDocument>"
            "<rsm:DocumentID>BLOCK@1</rsm:DocumentID>"
        ),
        None,
    ),
    "instance-never-closes": (
        "<rsm:InstanceDocument><rsm:DocumentID>OPEN</rsm:DocumentID>",
        None,
    ),
    "nested-element-in-the-id": (
        (
            "<rsm:InstanceDocument><rsm:DocumentID>A<b/>B</rsm:DocumentID>"
            "<rsm:DocumentID>NEXT</rsm:DocumentID></rsm:InstanceDocument>"
        ),
        "NEXT",
    ),
    "similar-names-do-not-match": (
        (
            "<rsm:InstanceDocumentX><rsm:DocumentIDs>NO</rsm:DocumentIDs>"
            "</rsm:InstanceDocumentX>"
        ),
        None,
    ),
    "self-closing-instance-then-a-real-one": (
        (
            "<rsm:InstanceDocument/><rsm:DocumentID>AFTER-EMPTY</rsm:DocumentID>"
            "</rsm:InstanceDocument>"
        ),
        "AFTER-EMPTY",
    ),
    # The old patterns let "[^>]*" run over "<", so markup that is not an
    # element still ends or opens a tag. Comments, CDATA and processing
    # instructions must not change that (#1058 review).
    "comment-closes-the-instance-early": (
        (
            "<rsm:InstanceDocument><!-- </InstanceDocument <example> "
            "<rsm:DocumentID>EXAMPLE</rsm:DocumentID> -->"
            "<rsm:DocumentID>REAL</rsm:DocumentID></rsm:InstanceDocument>"
        ),
        None,
    ),
    "cdata-closes-the-instance-early": (
        (
            "<rsm:InstanceDocument><![CDATA[ </InstanceDocument <x> "
            "<DocumentID>EXAMPLE</DocumentID> ]]>"
            "<rsm:DocumentID>REAL</rsm:DocumentID></rsm:InstanceDocument>"
        ),
        None,
    ),
    "processing-instruction-closes-the-instance-early": (
        (
            "<rsm:InstanceDocument><?pi </InstanceDocument <x> "
            "<DocumentID>EXAMPLE</DocumentID> ?>"
            "<rsm:DocumentID>REAL</rsm:DocumentID></rsm:InstanceDocument>"
        ),
        None,
    ),
    "closing-name-after-an-open-angle-bracket-opens": (
        (
            "<x </rsm:InstanceDocument><DocumentID>AFTER</DocumentID>"
            "</rsm:InstanceDocument>"
        ),
        "AFTER",
    ),
    "opening-name-after-a-closing-angle-bracket-opens": (
        (
            "</x <rsm:InstanceDocument><DocumentID>IN</DocumentID>"
            "</rsm:InstanceDocument>"
        ),
        "IN",
    ),
    "open-angle-bracket-before-the-id-tag": (
        "<InstanceDocument><x <DocumentID>ID</DocumentID></InstanceDocument>",
        "ID",
    ),
    "open-angle-bracket-inside-the-id-tag": (
        "<InstanceDocument><DocumentID <x>ID</DocumentID></InstanceDocument>",
        "ID",
    ),
    "open-angle-bracket-before-the-closing-id-name": (
        "<InstanceDocument><DocumentID>ID</x <DocumentID></InstanceDocument>",
        "ID",
    ),
    "close-angle-bracket-inside-the-id": (
        "<InstanceDocument><DocumentID>A>B</DocumentID></InstanceDocument>",
        "A>B",
    ),
}


@pytest.mark.parametrize(
    ("head", "expected"), DOCUMENT_ID_CASES.values(), ids=DOCUMENT_ID_CASES.keys()
)
def test_document_id_extraction_rules(head, expected):
    """The rules the importer's skip decision has relied on since #586."""
    assert sdat_e66.extract_document_id(head) == expected


def test_a_comment_that_ends_the_instance_early_leaves_the_id_unknown():
    """Review of #1058: a comment could hand the importer a false ledger key."""
    xml = _sample().replace(
        "<rsm:InstanceDocument>",
        "<rsm:InstanceDocument>\n      <!-- </InstanceDocument <example>\n"
        "      <rsm:DocumentID>EXAMPLE</rsm:DocumentID> -->",
        1,
    )
    assert xml != _sample()

    assert sdat_e66.extract_document_id(xml) is None
    document, errors = sdat_e66.parse_e66_xml(xml)
    assert errors == []
    assert document["document_id"] == "TESTDOC-1"
    assert len(document["rows"]) == 9


# The patterns extract_document_id replaced (#1058). They stay here as the
# oracle: the linear scan must return exactly what they returned.
_OLD_INSTANCE_DOCUMENT_RE = re.compile(
    r"<(?!/)[^>]*\bInstanceDocument\b[^>]*>(.*?)</[^>]*\bInstanceDocument\b[^>]*>",
    re.DOTALL,
)
_OLD_DOCUMENT_ID_RE = re.compile(
    r"<[^>]*\bDocumentID\b[^>]*>([^<]+)</[^>]*\bDocumentID\b[^>]*>"
)


def _old_extract_document_id(xml_content):
    if not xml_content:
        return None
    instance = _OLD_INSTANCE_DOCUMENT_RE.search(xml_content)
    if not instance:
        return None
    match = _OLD_DOCUMENT_ID_RE.search(instance.group(1))
    if not match:
        return None
    return match.group(1).strip() or None


_ORACLE_TOKENS = (
    "<",
    ">",
    "</",
    "/>",
    "<!--",
    "-->",
    "<![CDATA[",
    "]]>",
    "<?",
    "?>",
    "InstanceDocument",
    "DocumentID",
    "rsm:",
    "IDs",
    "<InstanceDocument>",
    "</InstanceDocument>",
    "<DocumentID>",
    "</DocumentID>",
    " ",
    "x",
    "\u00e9",
)


def test_document_id_extraction_matches_the_old_patterns():
    rng = random.Random(1058)
    heads = [_sample()[:length] for length in range(0, HEAD_LIMIT, 97)]
    heads += [
        "".join(rng.choice(_ORACLE_TOKENS) for _ in range(rng.randint(0, 30)))
        for _ in range(20000)
    ]
    mismatches = [
        head
        for head in heads
        if sdat_e66.extract_document_id(head) != _old_extract_document_id(head)
    ]
    assert mismatches == []


HEAD_LIMIT = 16384
# Heads that made the backtracking patterns quadratic (#1058). The worst took
# close to two seconds; a linear scan takes a few milliseconds.
PATHOLOGICAL_HEADS = {
    "angle-brackets": "<" * HEAD_LIMIT,
    "open-instance-then-angle-brackets": "<InstanceDocument>" + "<" * HEAD_LIMIT,
    "unclosed-instance-tags": "<InstanceDocument " * HEAD_LIMIT,
    "unclosed-tags": "<a" * HEAD_LIMIT,
    "spaced-angle-brackets": "< " * HEAD_LIMIT,
    "open-instance-then-unclosed-id-tags": "<InstanceDocument>"
    + "<DocumentID " * HEAD_LIMIT,
    "repeated-unclosed-instances": "<InstanceDocument><DocumentID>X</DocumentID>"
    * HEAD_LIMIT,
}
SCAN_BUDGET_SECONDS = 0.25


@pytest.mark.parametrize(
    "head", PATHOLOGICAL_HEADS.values(), ids=PATHOLOGICAL_HEADS.keys()
)
def test_document_id_extraction_is_fast_on_a_worst_case_head(head):
    head = head[:HEAD_LIMIT]
    started = time.perf_counter()
    assert sdat_e66.extract_document_id(head) is None
    elapsed = time.perf_counter() - started
    assert elapsed < SCAN_BUDGET_SECONDS, f"{elapsed:.3f} s for a 16 KB head"


# ==== Masking ====


def test_mask_point_id_hides_all_but_the_last_six_digits():
    masked = sdat_e66.mask_point_id(POINT_ONE)
    assert masked.endswith("000001")
    assert POINT_ONE not in masked
    assert len(masked) < len(POINT_ONE)


def test_mask_point_id_tolerates_short_and_empty_values():
    assert sdat_e66.mask_point_id("") == ""
    assert sdat_e66.mask_point_id(None) == ""
    assert sdat_e66.mask_point_id("abc") == "..."
    assert sdat_e66.mask_point_id("malformed\n00001") == "..."


# ==== Module boundary ====


def test_sdat_e66_does_not_import_meter_data():
    path = os.path.join(os.path.dirname(FIXTURES_DIR), "..", "sdat_e66.py")
    with open(os.path.abspath(path), encoding="utf-8") as handle:
        source = handle.read()
    assert "import meter_data" not in source, (
        "sdat_e66 and meter_data must stay decoupled; they model different grains"
    )


# ==== Inline edge case documents ====


def _document(blocks: str) -> str:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<rsm:ValidatedMeteredData_16 xmlns:rsm="http://www.strom.ch">
  <rsm:ValidatedMeteredData_HeaderInformation>
    <rsm:InstanceDocument>
      <rsm:DocumentID>EDGE-1</rsm:DocumentID>
      <rsm:DocumentType listAgencyID="260">
        <rsm:ebIXCode>E66</rsm:ebIXCode>
      </rsm:DocumentType>
      <rsm:Creation>2026-01-06T04:30:00Z</rsm:Creation>
    </rsm:InstanceDocument>
    <rsm:BusinessScopeProcess>
      <rsm:ReportPeriod>
        <rsm:StartDateTime>2026-01-05T23:00:00Z</rsm:StartDateTime>
        <rsm:EndDateTime>2026-01-05T23:15:00Z</rsm:EndDateTime>
      </rsm:ReportPeriod>
    </rsm:BusinessScopeProcess>
  </rsm:ValidatedMeteredData_HeaderInformation>
{blocks}
</rsm:ValidatedMeteredData_16>"""


def test_extract_document_id_does_not_treat_a_closing_tag_as_an_opening_tag():
    malformed = (
        "</rsm:InstanceDocument>"
        "<rsm:DocumentID>WRONG</rsm:DocumentID>"
        "</rsm:InstanceDocument>"
    )

    assert sdat_e66.extract_document_id(malformed) is None


def _block(product_xml: str, observations: str, unit: str = "KWH") -> str:
    return f"""  <rsm:MeteringData>
    <rsm:Interval>
      <rsm:StartDateTime>2026-01-05T23:00:00Z</rsm:StartDateTime>
      <rsm:EndDateTime>2026-01-05T23:15:00Z</rsm:EndDateTime>
    </rsm:Interval>
    <rsm:Resolution>
      <rsm:Resolution>15</rsm:Resolution>
      <rsm:Unit>MIN</rsm:Unit>
    </rsm:Resolution>
    <rsm:ConsumptionMeteringPoint>
      <rsm:VSENationalID>{POINT_ONE}</rsm:VSENationalID>
    </rsm:ConsumptionMeteringPoint>
    <rsm:Product>
      <rsm:ID>{product_xml}</rsm:ID>
      <rsm:MeasureUnit>{unit}</rsm:MeasureUnit>
    </rsm:Product>
    <rsm:Community>
      <rsm:CommunityID>TEST-COMMUNITY</rsm:CommunityID>
    </rsm:Community>
{observations}
  </rsm:MeteringData>"""


def _observation(sequence: int, volume: str) -> str:
    return f"""    <rsm:Observation>
      <rsm:Position><rsm:Sequence>{sequence}</rsm:Sequence></rsm:Position>
      <rsm:Volume>{volume}</rsm:Volume>
    </rsm:Observation>"""


TOTAL_ID = '<rsm:ebIXCode schemeAgencyID="9">8716867000030</rsm:ebIXCode>'
GRID_ID = (
    '<rsm:VSENationalCode schemeAgencyID="260">2404050010124</rsm:VSENationalCode>'
)
COMMUNITY_ID = (
    '<rsm:VSENationalCode schemeAgencyID="260">2404050010123</rsm:VSENationalCode>'
)

E66_IMBALANCED = _document(
    "\n".join(
        [
            _block(TOTAL_ID, _observation(1, "1.000")),
            _block(GRID_ID, _observation(1, "0.500")),
            _block(COMMUNITY_ID, _observation(1, "0.100")),
        ]
    )
)

E66_MISSING_CHANNEL = _document(
    "\n".join(
        [
            _block(TOTAL_ID, _observation(1, "1.000")),
            _block(GRID_ID, _observation(1, "1.000")),
        ]
    )
)

E66_BAD_UNIT = _document(_block(TOTAL_ID, _observation(1, "1.000"), unit="WH"))

E66_DUPLICATE_SEQUENCE = _document(
    _block(TOTAL_ID, _observation(1, "0.100") + "\n" + _observation(1, "0.900"))
)

E31_SAMPLE = """<?xml version="1.0" encoding="utf-8"?>
<rsm:AggregatedMeteredData_13 xmlns:rsm="http://www.strom.ch">
  <rsm:AggregatedMeteredData_HeaderInformation>
    <rsm:InstanceDocument>
      <rsm:DocumentID>AGG-1</rsm:DocumentID>
      <rsm:DocumentType listAgencyID="260">
        <rsm:ebIXCode>E31</rsm:ebIXCode>
      </rsm:DocumentType>
    </rsm:InstanceDocument>
  </rsm:AggregatedMeteredData_HeaderInformation>
  <rsm:MeteringData>
    <rsm:MeteringGridArea>
      <rsm:EICID schemeAgencyID="305">12Y-0000000041-T</rsm:EICID>
    </rsm:MeteringGridArea>
  </rsm:MeteringData>
</rsm:AggregatedMeteredData_13>"""


# ==== Veracity flags (#517) ====


def test_clean_series_produces_no_veracity_flags():
    document = _parsed()
    assert document["veracity_flags"] == []


def test_flatline_run_is_flagged_but_rows_still_import():
    observations = "\n".join(_observation(i, "0.750") for i in range(1, 41))
    document, errors = sdat_e66.parse_e66_xml(_document(_block(TOTAL_ID, observations)))

    assert errors == []
    assert len(document["rows"]) == 40, "a flag must not discard the data"
    kinds = [flag["kind"] for flag in document["veracity_flags"]]
    assert kinds == ["flatline"], kinds
    flag = document["veracity_flags"][0]
    assert flag["metering_point_id"] == POINT_ONE
    assert flag["direction"] == "consumption"
    assert flag["window_start"] < flag["window_end"]
    assert flag["detail"]


def test_short_constant_run_stays_unflagged():
    observations = "\n".join(_observation(i, "0.750") for i in range(1, 11))
    document, errors = sdat_e66.parse_e66_xml(_document(_block(TOTAL_ID, observations)))

    assert errors == []
    assert [
        flag for flag in document["veracity_flags"] if flag["kind"] == "flatline"
    ] == []


def test_zero_runs_are_not_flatlines():
    observations = "\n".join(_observation(i, "0.000") for i in range(1, 41))
    document, errors = sdat_e66.parse_e66_xml(_document(_block(TOTAL_ID, observations)))

    assert errors == []
    assert document["veracity_flags"] == [], document["veracity_flags"]


def test_duplicate_window_with_conflicting_values_is_flagged():
    blocks = "\n".join(
        [
            _block(TOTAL_ID, _observation(1, "0.100")),
            _block(TOTAL_ID, _observation(1, "0.900")),
        ]
    )
    document, errors = sdat_e66.parse_e66_xml(_document(blocks))

    assert errors == []
    kinds = [flag["kind"] for flag in document["veracity_flags"]]
    assert "duplicate_window" in kinds, document["veracity_flags"]


def test_identical_duplicate_window_is_not_flagged():
    blocks = "\n".join(
        [
            _block(TOTAL_ID, _observation(1, "0.100")),
            _block(TOTAL_ID, _observation(1, "0.100")),
        ]
    )
    document, errors = sdat_e66.parse_e66_xml(_document(blocks))

    assert errors == []
    assert document["veracity_flags"] == []


def test_magnitude_jump_is_flagged_against_the_series_median():
    volumes = [("0.500" if i % 2 else "0.400") for i in range(1, 41)]
    volumes[10] = "50.000"
    observations = "\n".join(
        _observation(i, volume) for i, volume in enumerate(volumes, start=1)
    )
    document, errors = sdat_e66.parse_e66_xml(_document(_block(TOTAL_ID, observations)))

    assert errors == []
    jumps = [
        flag for flag in document["veracity_flags"] if flag["kind"] == "magnitude_jump"
    ]
    assert len(jumps) == 1, document["veracity_flags"]
    assert jumps[0]["detail"]


def test_magnitude_below_the_threshold_stays_unflagged():
    volumes = [("0.500" if i % 2 else "0.400") for i in range(1, 41)]
    volumes[10] = "10.000"
    observations = "\n".join(
        _observation(i, volume) for i, volume in enumerate(volumes, start=1)
    )
    document, errors = sdat_e66.parse_e66_xml(_document(_block(TOTAL_ID, observations)))

    assert errors == []
    assert document["veracity_flags"] == []


def test_detection_thresholds_are_named_constants():
    assert sdat_e66.E66_FLATLINE_INTERVALS == 32
    assert sdat_e66.E66_MAGNITUDE_JUMP_FACTOR == 20
    assert sdat_e66.E66_MAGNITUDE_JUMP_MIN_KWH == Decimal(20)
