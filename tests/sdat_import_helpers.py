# SPDX-License-Identifier: AGPL-3.0-or-later
"""In-memory SDAT storage for tests of the shared import.

The import reaches storage through the ``database`` facade. ``use_storage``
replaces those functions for one test, so the import module, the command and
scheduled ingestion all run their real code against the same ledger.
"""

from contextlib import nullcontext
from pathlib import Path

import database

FIXTURE = Path(__file__).with_name("fixtures") / "sdat_e66_sample.xml"
DOCUMENT_ID = "TESTDOC-1"
SENDER_EIC = "00X-TEST-SEN---H"
RECEIVER_EIC = "00X-TEST-RECV--P"
OTHER_EIC = "00X-TEST-OTHER-Q"

STORAGE_FUNCTIONS = (
    "get_connection",
    "init_db",
    "get_sdat_import",
    "get_sdat_import_index",
    "get_sdat_point_territories",
    "check_sdat_party_eics",
    "lock_sdat_import",
    "save_metering_point_readings",
    "record_sdat_import",
    "record_sdat_veracity_flags",
    "get_sdat_import_binding_failures",
)

# Point 1's first community interval. 0.041 still balances within the parser's
# tolerance, so the changed file imports as one corrected reading.
_COMMUNITY_FIRST_INTERVAL = """    <rsm:Observation>
      <rsm:Position><rsm:Sequence>1</rsm:Sequence></rsm:Position>
      <rsm:Volume>0.040</rsm:Volume>
    </rsm:Observation>"""

# Every column the upsert's WHERE guard compares, apart from the source document.
_VALUES = (
    "total_kwh",
    "grid_kwh",
    "community_kwh",
    "condition_code",
    "resolution_minutes",
)


class ImportStorageStub:
    """Transaction and territory assertions use the PostgreSQL tests."""

    get_connection = staticmethod(nullcontext)

    def get_sdat_point_territories(self, point_ids, *, connection):
        return ["dietikon"]

    def check_sdat_party_eics(self, territories, *, territory, document, connection):
        from sdat_eic import check_parties

        return check_parties(
            territories,
            {name: [SENDER_EIC] for name in territories},
            document["sender_id"],
            document["receiver_id"],
        )

    def get_sdat_import_binding_failures(self, point_ids, territory, *, connection):
        return []

    def lock_sdat_import(self, document_id, point_ids, *, connection):
        return None


class MemoryLedger(ImportStorageStub):
    """Readings and the import ledger, classified the way store/metering does."""

    def __init__(self):
        self.readings = {}
        self.documents = {}
        self.saved = []
        self.point_queries = []
        self.init_calls = 0

    def init_db(self):
        self.init_calls += 1
        return True

    def get_sdat_import(self, document_id):
        self.point_queries.append(document_id)
        return self.documents.get(document_id)

    def get_sdat_import_index(self):
        return {
            "document_ids": frozenset(self.documents),
            "admitted_files": frozenset(
                (entry["admitted_territory"], entry["admitted_content_sha256"])
                for entry in self.documents.values()
                if entry["admitted_territory"] and entry["admitted_content_sha256"]
            ),
            "file_names": frozenset(
                entry["file_name"] for entry in self.documents.values()
            ),
        }

    def lock_sdat_import(self, document_id, point_ids, *, connection):
        return self.documents.get(document_id)

    def save_metering_point_readings(
        self,
        rows,
        source_document_id=None,
        *,
        source_territory=None,
        refresh_precedence=False,
        connection=None,
    ):
        self.saved.append(source_document_id)
        result = {
            "new": 0,
            "corrected": 0,
            "source_only": 0,
            "unchanged": 0,
            "samples": [],
        }
        for row in rows:
            key = (row["metering_point_id"], row["direction"], row["measured_at"])
            values = tuple(row[name] for name in _VALUES)
            scope_key = (*key, source_territory)
            previous = self.readings.get(scope_key)
            self.readings[scope_key] = (values, source_document_id)
            if previous is None:
                result["new"] += 1
            elif refresh_precedence or previous[0] != values:
                result["corrected"] += 1
                result["samples"].append(key)
            elif previous[1] != source_document_id:
                result["source_only"] += 1
            else:
                result["unchanged"] += 1
        return result

    def record_sdat_import(self, document, *, connection):
        self.documents[document["document_id"]] = {
            "document_id": document["document_id"],
            "file_name": document.get("file_name"),
            "vnb_community_id": document.get("vnb_community_id"),
            "admitted_territory": document.get("admitted_territory"),
            "admitted_content_sha256": document.get("admitted_content_sha256"),
        }
        return True

    def record_sdat_veracity_flags(self, document_id, flags):
        return True


def use_storage(monkeypatch, storage):
    """Route the database functions the import calls to ``storage``."""
    monkeypatch.setenv("SDAT_E66_RECEIVER_EIC", RECEIVER_EIC)
    for name in STORAGE_FUNCTIONS:
        monkeypatch.setattr(database, name, getattr(storage, name))
    return storage


def delivery(directory, name="sample.xml", *, document_id=DOCUMENT_ID, corrected=False):
    """Write the fixture E66 as ``name``; ``corrected`` changes one reading."""
    content = FIXTURE.read_text(encoding="utf-8")
    assert _COMMUNITY_FIRST_INTERVAL in content, "fixture shape changed"
    if corrected:
        content = content.replace(
            _COMMUNITY_FIRST_INTERVAL,
            _COMMUNITY_FIRST_INTERVAL.replace("0.040", "0.041"),
            1,
        )
    content = content.replace(DOCUMENT_ID, document_id)
    target = Path(directory) / name
    target.write_text(content, encoding="utf-8")
    return target


def broken_delivery(directory, name="broken.xml"):
    """Write a truncated E66 that the parser rejects."""
    content = FIXTURE.read_text(encoding="utf-8").replace(DOCUMENT_ID, "BROKEN-1")
    target = Path(directory) / name
    target.write_text(content[:2000], encoding="utf-8")
    return target


FIXTURE_READINGS = 9
