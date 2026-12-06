# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contract for skipping SDAT files that are already in the database.

A municipality directory grows with every delivery and never shrinks, so the
cost of a run must stay far below a full parse of every file. The importer uses a bounded head read to classify the file and one bulk ledger
query to discover verified scoped admissions.

Anything whose identity cannot be established falls through to the full work.
Skipping a file the ledger does not know about would silently lose a delivery,
so every uncertain case costs time instead. An unreadable ledger is different:
it stops a live run that is not forced, because re-importing a settled delivery
could overwrite its later correction (#941).
"""

import gzip
import hashlib
import importlib.util
from pathlib import Path

import pytest

import sdat_import
from tests.sdat_import_helpers import ImportStorageStub, use_storage

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "import_sdat.py"
FIXTURE = ROOT / "tests" / "fixtures" / "sdat_e66_sample.xml"

DOCUMENT_ID = "TESTDOC-1"

E31_DOCUMENT = """<?xml version="1.0" encoding="utf-8"?>
<rsm:AggregatedMeteredData_13 xmlns:rsm="http://www.strom.ch">
  <rsm:AggregatedMeteredData_HeaderInformation>
    <rsm:InstanceDocument>
      <rsm:DocumentID>AGG-1</rsm:DocumentID>
      <rsm:DocumentType listAgencyID="260">
        <rsm:ebIXCode>E31</rsm:ebIXCode>
      </rsm:DocumentType>
    </rsm:InstanceDocument>
  </rsm:AggregatedMeteredData_HeaderInformation>
</rsm:AggregatedMeteredData_13>"""


@pytest.fixture
def importer():
    spec = importlib.util.spec_from_file_location("import_sdat_skip_module", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeDb(ImportStorageStub):
    """A ledger that already holds whatever the test says it holds."""

    def __init__(self, file_names=(), document_ids=()):
        self.index = {
            "file_names": frozenset(file_names),
            "document_ids": frozenset(document_ids),
        }
        self.index_calls = 0
        self.point_queries = []
        self.locked = []
        self.saved = []

    def get_sdat_import_index(self):
        self.index_calls += 1
        return self.index

    def get_sdat_import(self, document_id):
        self.point_queries.append(document_id)
        return (
            {"document_id": document_id}
            if document_id in self.index["document_ids"]
            else None
        )

    def lock_sdat_import(self, document_id, point_ids, *, connection):
        self.locked.append(document_id)
        return (
            {"admitted_territory": None}
            if document_id in self.index["document_ids"]
            else None
        )

    def save_metering_point_readings(
        self,
        rows,
        source_document_id=None,
        *,
        source_territory=None,
        refresh_precedence=False,
        connection,
    ):
        self.saved.append(source_document_id)
        return {"new": len(rows), "corrected": 0, "unchanged": 0, "samples": []}

    def record_sdat_import(self, document, *, connection):
        self.index["document_ids"] |= {document["document_id"]}
        return True

    def record_sdat_veracity_flags(self, document_id, flags):
        return True

    def init_db(self):
        return True


@pytest.fixture
def counted_reads(monkeypatch):
    """Count how much of each file the import actually touched."""
    counts = {"head": 0, "full": 0}
    real_head = sdat_import._read_head
    real_text = sdat_import._read_text

    def head(path, *args, **kwargs):
        counts["head"] += 1
        return real_head(path, *args, **kwargs)

    def text(path, *args, **kwargs):
        counts["full"] += 1
        return real_text(path, *args, **kwargs)

    monkeypatch.setattr(sdat_import, "_read_head", head)
    monkeypatch.setattr(sdat_import, "_read_text", text)
    return counts


def _fixture_bytes(document_id=DOCUMENT_ID):
    content = FIXTURE.read_text(encoding="utf-8").replace(DOCUMENT_ID, document_id)
    return content.encode()


def _staged(tmp_path, name="sample.xml", document_id=DOCUMENT_ID):
    target = tmp_path / name
    target.write_bytes(_fixture_bytes(document_id))
    return target


def _packed(tmp_path, name="sample.xml.gz", document_id=DOCUMENT_ID):
    target = tmp_path / name
    with gzip.open(target, "wb") as handle:
        handle.write(_fixture_bytes(document_id))
    return target


# ==== Identity comes from the document header, never the file name ====


def test_a_known_file_name_does_not_skip_a_different_document(
    importer, tmp_path, monkeypatch, counted_reads
):
    fake = _FakeDb(file_names=["sample.xml"])
    use_storage(monkeypatch, fake)
    _packed(tmp_path)

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 0
    assert fake.saved == [DOCUMENT_ID]
    assert counted_reads == {"head": 1, "full": 1}


def test_the_ledger_is_read_once_per_run(importer, tmp_path, monkeypatch):
    # One bulk query, not one per file. That is the whole point.
    fake = _FakeDb(file_names=["a.xml", "b.xml", "c.xml"])
    use_storage(monkeypatch, fake)
    for name in ("a.xml.gz", "b.xml.gz", "c.xml.gz"):
        _packed(tmp_path, name)

    importer.main([str(tmp_path)])

    assert fake.index_calls == 1
    assert fake.point_queries == [], "no unlocked per-file ledger query may remain"
    assert fake.locked == [DOCUMENT_ID] * 3, "recheck the identity before skipping"


def test_a_known_name_still_plain_is_packed_once(importer, tmp_path, monkeypatch):
    # Directories from before packing existed are full of plain imported XML.
    # Skipping must not mean they stay large forever.
    use_storage(monkeypatch, _FakeDb(file_names=["sample.xml"]))
    path = _staged(tmp_path)

    importer.main([str(tmp_path)])

    assert not path.exists()
    assert (tmp_path / "sample.xml.gz").exists()


def test_a_known_name_already_packed_is_left_untouched(importer, tmp_path, monkeypatch):
    use_storage(monkeypatch, _FakeDb(file_names=["sample.xml"]))
    archive = _packed(tmp_path)
    before = archive.read_bytes()

    importer.main([str(tmp_path)])

    assert archive.read_bytes() == before
    assert list(tmp_path.iterdir()) == [archive]


def test_the_summary_reports_what_was_skipped(importer, tmp_path, monkeypatch, capsys):
    use_storage(
        monkeypatch,
        _FakeDb(
            file_names=["a.xml", "b.xml"],
            document_ids=[DOCUMENT_ID],
        ),
    )
    _packed(tmp_path, "a.xml.gz")
    _packed(tmp_path, "b.xml.gz")

    importer.main([str(tmp_path)])

    out = capsys.readouterr().out
    assert "2 bereits importiert" in out, (
        "a run that skips work has to say so, or it looks like it did nothing"
    )


# ==== Party checks precede skipping by document ID ====


def test_a_renamed_file_checks_parties_before_skipping(
    importer, tmp_path, monkeypatch, counted_reads
):
    # The id inside the header matches, so it must not be parsed or imported again.
    fake = _FakeDb(file_names=["some-old-name.xml"], document_ids=[DOCUMENT_ID])
    use_storage(monkeypatch, fake)
    _staged(tmp_path, "renamed.xml")

    importer.main([str(tmp_path)])

    assert fake.saved == [], "a known document must not be stored twice"
    assert counted_reads["head"] == 1
    assert counted_reads["full"] == 1, "an ID alone cannot prove the claimed parties"


def test_an_e31_is_classified_from_the_head_alone(
    importer, tmp_path, monkeypatch, counted_reads
):
    use_storage(monkeypatch, _FakeDb())
    (tmp_path / "aggregate.xml").write_text(E31_DOCUMENT, encoding="utf-8")

    importer.main([str(tmp_path)])

    assert counted_reads["full"] == 0, "an E31 never needs its whole body"
    assert (tmp_path / "aggregate.xml.gz").exists()


def test_an_archived_e31_stays_header_only_with_verified_admissions(
    tmp_path, monkeypatch, counted_reads
):
    fake = _FakeDb()
    digest = hashlib.sha256(_fixture_bytes()).hexdigest()
    fake.index["verified_admissions"] = {("dietikon", digest): DOCUMENT_ID}
    use_storage(monkeypatch, fake)
    archive = tmp_path / "aggregate.xml.gz"
    with gzip.open(archive, "wt", encoding="utf-8") as handle:
        handle.write(E31_DOCUMENT)

    report = sdat_import.import_paths(
        [str(tmp_path)], territory="dietikon", skip_settled=True
    )

    assert [file.status for file in report.files] == [sdat_import.SKIPPED]
    assert counted_reads == {"head": 1, "full": 0}


def test_a_new_document_is_still_fully_imported(
    importer, tmp_path, monkeypatch, counted_reads
):
    fake = _FakeDb()
    use_storage(monkeypatch, fake)
    _staged(tmp_path)

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 0
    assert fake.saved == [DOCUMENT_ID]
    assert counted_reads["full"] == 1, "a new delivery has to be read in full"


# ==== Falling through when identity is unknown ====


def test_a_document_without_an_extractable_id_is_not_skipped(
    importer, tmp_path, monkeypatch, counted_reads
):
    # extract_document_id returning None must cost time, never correctness.
    fake = _FakeDb(document_ids=[DOCUMENT_ID])
    use_storage(monkeypatch, fake)
    monkeypatch.setattr(sdat_import.sdat_e66, "extract_document_id", lambda head: None)
    _staged(tmp_path)

    importer.main([str(tmp_path)])

    assert counted_reads["full"] == 1, "unknown identity means do the work"


def test_a_comment_in_the_header_cannot_supply_a_known_document_id(
    importer, tmp_path, monkeypatch, counted_reads
):
    # Review of #1058: a comment ending the InstanceDocument early once yielded
    # EXAMPLE as the head id, and the file was reported as already imported.
    fake = _FakeDb(document_ids=["EXAMPLE"])
    use_storage(monkeypatch, fake)
    content = (
        _fixture_bytes()
        .decode()
        .replace(
            "<rsm:InstanceDocument>",
            "<rsm:InstanceDocument>\n      <!-- </InstanceDocument <example>\n"
            "      <rsm:DocumentID>EXAMPLE</rsm:DocumentID> -->",
            1,
        )
    )
    (tmp_path / "commented.xml").write_text(content, encoding="utf-8")

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 0
    assert counted_reads["full"] == 1, "an uncertain head id means do the work"
    assert fake.saved == [DOCUMENT_ID]


# #1092: markup that XML ignores sits before the real DocumentID. Only the
# parsed ID may reach the ledger, whether or not the hidden ID is known.
HIDDEN_DOCUMENT_IDS = {
    "comment": "<!-- <rsm:DocumentID>{id}</rsm:DocumentID> -->",
    "cdata": "<![CDATA[<rsm:DocumentID>{id}</rsm:DocumentID>]]>",
    "processing-instruction": "<?note <rsm:DocumentID>{id}</rsm:DocumentID>?>",
}


@pytest.mark.parametrize("ledger_knows_hidden_id", [True, False])
@pytest.mark.parametrize(
    "markup", HIDDEN_DOCUMENT_IDS.values(), ids=HIDDEN_DOCUMENT_IDS.keys()
)
def test_a_hidden_document_id_never_becomes_the_ledger_key(
    importer, tmp_path, monkeypatch, markup, ledger_knows_hidden_id
):
    fake = _FakeDb(document_ids=["OLD-1"] if ledger_knows_hidden_id else [])
    use_storage(monkeypatch, fake)
    content = _fixture_bytes().decode()
    hidden = content.replace(
        "<rsm:InstanceDocument>",
        "<rsm:InstanceDocument>\n      " + markup.format(id="OLD-1"),
        1,
    )
    assert hidden != content
    (tmp_path / "hidden.xml").write_text(hidden, encoding="utf-8")

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 0
    assert fake.locked == [DOCUMENT_ID]
    assert fake.saved == [DOCUMENT_ID], "the delivery's readings must be stored"


def _pushed_past_the_type_scan(prefix=""):
    # The type scan reads 4096 characters. A long comment inside the header
    # pushes the E66 code beyond them; XML ignores the comment.
    content = _fixture_bytes().decode().replace("ebIX E66 sample", "ebIX sample", 1)
    padded = content.replace(
        "<rsm:InstanceDocument>",
        "<rsm:InstanceDocument>\n      <!-- <rsm:DocumentID>OLD-1</rsm:DocumentID>"
        + " " * 4096
        + "-->",
        1,
    )
    assert padded != content and "E66" not in padded[:4096]
    return padded.replace("?>\n", "?>\n" + prefix, 1)


@pytest.mark.parametrize("ledger_knows_hidden_id", [True, False])
@pytest.mark.parametrize("packed", [False, True])
def test_an_e66_whose_header_starts_late_is_still_imported(
    importer, tmp_path, monkeypatch, ledger_knows_hidden_id, packed
):
    fake = _FakeDb(document_ids=["OLD-1"] if ledger_knows_hidden_id else [])
    use_storage(monkeypatch, fake)
    content = _pushed_past_the_type_scan().encode()
    if packed:
        with gzip.open(tmp_path / "late.xml.gz", "wb") as handle:
            handle.write(content)
    else:
        (tmp_path / "late.xml").write_bytes(content)

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 0
    assert fake.saved == [DOCUMENT_ID], "a valid delivery must not be skipped"


@pytest.mark.parametrize("packed", [False, True])
def test_an_e66_with_a_block_before_its_header_is_still_imported(
    importer, tmp_path, monkeypatch, packed
):
    # Sol review of #1092: the full parser takes the first HeaderInformation
    # child wherever it sits, so the importer's type check must too.
    fake = _FakeDb()
    use_storage(monkeypatch, fake)
    content = _fixture_bytes().decode().replace("ebIX E66 sample", "ebIX sample", 1)
    block_start = content.index("<rsm:MeteringData>")
    block_end = content.index("</rsm:MeteringData>") + len("</rsm:MeteringData>")
    header = content.index("<rsm:ValidatedMeteredData_HeaderInformation>")
    moved = (
        content[:header]
        + content[block_start:block_end]
        + content[header:block_start]
        + content[block_end:]
    ).replace("?>\n", "?>\n<!--" + " " * 20480 + "-->\n", 1)
    assert "E66" not in moved[:4096]
    data = moved.encode()
    if packed:
        with gzip.open(tmp_path / "moved.xml.gz", "wb") as handle:
            handle.write(data)
    else:
        (tmp_path / "moved.xml").write_bytes(data)

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 0
    assert fake.saved == [DOCUMENT_ID]


@pytest.mark.parametrize("packed", [False, True])
def test_a_declared_encoding_does_not_change_the_type_check(
    importer, tmp_path, monkeypatch, packed
):
    # Sol review of #1092: the full parse reads UTF-8 text and ignores the
    # declared encoding, so the type check must decode the same way.
    fake = _FakeDb()
    use_storage(monkeypatch, fake)
    content = (
        _fixture_bytes()
        .decode()
        .replace("ebIX E66 sample", "ebIX sample", 1)
        .replace(
            'encoding="utf-8"?>\n',
            'encoding="Shift_JIS"?>\n<!--' + " " * 20480 + "-->\n",
            1,
        )
    )
    assert "Shift_JIS" in content and "E66" not in content[:4096]
    if packed:
        with gzip.open(tmp_path / "declared.xml.gz", "wb") as handle:
            handle.write(content.encode())
    else:
        (tmp_path / "declared.xml").write_bytes(content.encode())

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 0
    assert fake.saved == [DOCUMENT_ID]


def test_an_unknown_file_that_is_not_utf8_is_left_alone(
    importer, tmp_path, monkeypatch
):
    use_storage(monkeypatch, _FakeDb())
    path = tmp_path / "latin.xml"
    path.write_bytes(b"<?xml version='1.0'?><x>" + b" " * 20000 + b"\xe9</x>")

    report = sdat_import.import_paths([str(tmp_path)])

    assert [file.status for file in report.files] == [sdat_import.SKIPPED]
    assert path.exists()


def test_a_late_e31_header_does_not_pack_a_broken_file(importer, tmp_path, monkeypatch):
    # Sol review of #1092: only the bounded head check may make a file
    # eligible for packing as E31. A late header in a broken file must not.
    use_storage(monkeypatch, _FakeDb())
    broken = E31_DOCUMENT.replace(
        "?>\n", "?>\n<!--" + " " * 20480 + "-->\n", 1
    ).removesuffix("</rsm:AggregatedMeteredData_13>")
    path = tmp_path / "aggregate.xml"
    path.write_text(broken, encoding="utf-8")

    report = sdat_import.import_paths([str(tmp_path)])

    assert [file.status for file in report.files] == [sdat_import.SKIPPED]
    assert path.exists()
    assert not (tmp_path / "aggregate.xml.gz").exists()


def test_an_e31_marker_in_a_comment_does_not_pack_away_an_e66(
    importer, tmp_path, monkeypatch
):
    fake = _FakeDb()
    use_storage(monkeypatch, fake)
    decoy = "<!-- AggregatedMeteredData_13 E31 -->\n"
    source = tmp_path / "decoy.xml"
    source.write_text(_pushed_past_the_type_scan(decoy), encoding="utf-8")

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 0
    assert fake.saved == [DOCUMENT_ID]


def test_an_empty_ledger_processes_everything(importer, tmp_path, monkeypatch):
    # An empty ledger that was read successfully means "import", not "skip
    # everything".
    fake = _FakeDb()
    use_storage(monkeypatch, fake)
    _staged(tmp_path)

    importer.main([str(tmp_path)])

    assert fake.saved == [DOCUMENT_ID]


def test_duplicate_document_ids_in_one_run_are_written_once(
    importer, tmp_path, monkeypatch
):
    fake = _FakeDb()
    use_storage(monkeypatch, fake)
    _staged(tmp_path, "first.xml")
    _staged(tmp_path, "second.xml")

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 0
    assert fake.saved == [DOCUMENT_ID]


def test_failed_bulk_ledger_read_stops_before_any_file(
    importer, tmp_path, monkeypatch, counted_reads
):
    # #941: an unreadable ledger is not an empty one. Re-importing a settled
    # delivery could overwrite its later correction, so the run stops.
    fake = _FakeDb()
    fake.get_sdat_import_index = lambda: (_ for _ in ()).throw(
        RuntimeError("database read failed")
    )
    use_storage(monkeypatch, fake)
    path = _staged(tmp_path)

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 1
    assert fake.saved == []
    assert counted_reads == {"head": 0, "full": 0}
    assert list(tmp_path.iterdir()) == [path], "a stopped run packs nothing"


def test_force_bypasses_both_layers(importer, tmp_path, monkeypatch, counted_reads):
    fake = _FakeDb(file_names=["sample.xml"], document_ids=[DOCUMENT_ID])
    use_storage(monkeypatch, fake)
    _staged(tmp_path)

    importer.main([str(tmp_path), "--force"])

    assert fake.saved == [DOCUMENT_ID], "--force has to re-read a settled document"
    assert counted_reads["full"] == 1


def test_a_dry_run_needs_no_ledger(importer, tmp_path, monkeypatch):
    # --dry-run works with no database at all, so it must not ask for the index.
    fake = _FakeDb(file_names=["sample.xml"])
    use_storage(monkeypatch, fake)
    _staged(tmp_path)

    importer.main([str(tmp_path), "--dry-run"])

    assert fake.index_calls == 0


# ==== One pass over a real directory ====


def test_a_mixed_directory_only_works_on_what_is_new(
    importer, tmp_path, monkeypatch, counted_reads
):
    """The shape of a daily run once the archive has history."""
    fake = _FakeDb(
        file_names=["settled_plain.xml", "settled_packed.xml"],
        document_ids=["OLD-1", "OLD-2"],
    )
    use_storage(monkeypatch, fake)

    _staged(tmp_path, "new_delivery.xml")
    _staged(tmp_path, "settled_plain.xml", "OLD-1")
    _packed(tmp_path, "settled_packed.xml.gz", "OLD-2")
    (tmp_path / "aggregate.xml").write_text(E31_DOCUMENT, encoding="utf-8")
    (tmp_path / "unknown.xml").write_text("<not-sdat/>", encoding="utf-8")

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 0
    assert fake.saved == [DOCUMENT_ID], "only the new delivery reaches the database"
    assert counted_reads["full"] == 3, "all three E66 headers must be checked"
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "aggregate.xml.gz",
        "new_delivery.xml.gz",
        "settled_packed.xml.gz",
        "settled_plain.xml.gz",
        "unknown.xml",
    ]


# ==== Veracity flag wiring (#517) ====


class _VeracityDb(_FakeDb):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.veracity_calls = []

    def record_sdat_veracity_flags(self, document_id, flags):
        self.veracity_calls.append((document_id, flags))
        return True


def test_a_clean_delivery_records_no_flags(importer, tmp_path, monkeypatch):
    fake = _VeracityDb()
    use_storage(monkeypatch, fake)
    _staged(tmp_path)

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 0
    assert fake.veracity_calls == [("TESTDOC-1", [])]


def test_a_flagged_delivery_records_its_flags_and_still_imports(
    importer, tmp_path, monkeypatch
):
    # 32+ identical nonzero intervals: the parser flags a flatline but the
    # import must proceed and the ledger must carry the flag.
    from tests.sdat_import_helpers import RECEIVER_EIC, SENDER_EIC
    from tests.test_sdat_e66 import (
        POINT_ONE,
        TOTAL_ID,
        _block,
        _document,
        _observation,
    )

    observations = "\n".join(_observation(i, "0.750") for i in range(1, 41))
    source = _document(_block(TOTAL_ID, observations)).replace(
        "<rsm:InstanceDocument>",
        f'<rsm:Sender><rsm:ID><rsm:EICID schemeAgencyID="305">{SENDER_EIC}</rsm:EICID></rsm:ID></rsm:Sender>'
        f'<rsm:Receiver><rsm:ID><rsm:EICID schemeAgencyID="305">{RECEIVER_EIC}</rsm:EICID></rsm:ID></rsm:Receiver>'
        "<rsm:InstanceDocument>",
    )
    (tmp_path / "flat.xml").write_text(source, encoding="utf-8")

    fake = _VeracityDb()
    use_storage(monkeypatch, fake)

    exit_code = importer.main([str(tmp_path)])

    assert exit_code == 0, "a flagged delivery is still a successful import"
    assert fake.saved == ["EDGE-1"]
    document_id, flags = fake.veracity_calls[0]
    assert document_id == "EDGE-1"
    assert any(flag["kind"] == "flatline" for flag in flags)
    assert any(flag["metering_point_id"] == POINT_ONE for flag in flags)
