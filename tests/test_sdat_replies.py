# SPDX-License-Identifier: AGPL-3.0-or-later
"""SDAT-CH Annex 1 replies: decision, deadline, ledger and idempotent send."""

import gzip
import logging
import os
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

import sdat_import
import sdat_replies
from sdat_replies import (
    ACCEPTANCE,
    FAILED,
    MODEL_ERROR,
    PENDING,
    SENT,
    SYNTAX_ERROR,
    Reply,
)

SAMPLE = (Path(__file__).parent / "fixtures/sdat_e66_sample.xml").read_bytes()
RECEIVER = "00X-TEST-RECV--P"
SENDER = "00X-TEST-SEN---H"
CONFIG = sdat_replies.ReplyConfig(frozenset({sdat_replies.Exchange(RECEIVER, "E66")}))
RECEIVED = datetime(2026, 1, 6, 9, 15, tzinfo=UTC)


class MemoryStore:
    """The ledger contract of store.sdat_replies, kept in memory."""

    def __init__(self):
        self.rows = {}

    def record_reply(self, *, territory, kind, reason, original, received_at, due_at):
        identity = (
            territory,
            original and original.sender_eic,
            original and original.document_id,
            kind,
        )
        if identity in self.rows:
            return False
        self.rows[identity] = Reply(
            id=len(self.rows) + 1,
            territory=territory,
            kind=kind,
            reason=reason,
            original=original,
            received_at=received_at,
            due_at=due_at,
            state="manual" if kind == SYNTAX_ERROR else PENDING,
        )
        return True

    def _update(self, reply_id, **changes):
        for key, reply in self.rows.items():
            if reply.id == reply_id:
                self.rows[key] = replace(reply, **changes)

    def unsent_replies(self):
        return [r for r in self.rows.values() if r.state in (PENDING, FAILED)]

    def mark_sent(self, reply_id, name):
        self._update(reply_id, state=SENT)

    def mark_failed(self, reply_id, code):
        self._update(reply_id, state=FAILED)


class FakeTransport:
    def __init__(self, fail_rename=False):
        self.files = {}
        self.uploads = 0
        self.fail_rename = fail_rename

    def exists(self, name):
        return name in self.files

    def upload(self, name, content):
        self.uploads += 1
        self.files[name] = content

    def rename(self, source, target):
        if self.fail_rename:
            raise ConnectionResetError("lost")
        self.files[target] = self.files.pop(source)


def test_the_header_gives_every_attribute_annex_1_requires():
    header = sdat_replies.read_header(SAMPLE)

    assert header == sdat_replies.ReceivedHeader(
        sender_eic=SENDER,
        sender_role="MDR",
        receiver_eic=RECEIVER,
        receiver_role="CEM",
        document_id="TESTDOC-1",
        document_type="E66",
        created_at=datetime(2026, 1, 6, 4, 30, tzinfo=UTC),
        business_domain="E02",
    )


@pytest.mark.parametrize(
    "content",
    [
        b"not xml at all",
        SAMPLE.replace(b"<rsm:DocumentID>TESTDOC-1</rsm:DocumentID>", b""),
        SAMPLE.replace(b"2026-01-06T04:30:00Z", b"yesterday"),
        SAMPLE.replace(b"<rsm:Role>MDR</rsm:Role>", b""),
    ],
)
def test_an_uninterpretable_header_is_a_syntax_error(content):
    header = sdat_replies.read_header(content)

    assert header is None
    assert sdat_replies.decide(header, structurally_valid=False).kind == SYNTAX_ERROR


@pytest.mark.parametrize(
    ("valid", "requested", "kind", "reason"),
    [
        (False, False, MODEL_ERROR, "E14"),
        (False, True, MODEL_ERROR, "E14"),
        (True, True, ACCEPTANCE, None),
        (True, False, None, None),
    ],
)
def test_the_decision_follows_annex_1(valid, requested, kind, reason):
    header = replace(sdat_replies.read_header(SAMPLE), acceptance_requested=requested)

    decision = sdat_replies.decide(header, structurally_valid=valid)

    assert (decision.kind, decision.reason) == (kind, reason)


@pytest.mark.parametrize(
    ("received", "due"),
    [
        # Tuesday 10:15 local -> Wednesday 10:15 local.
        (
            datetime(2026, 1, 6, 9, 15, tzinfo=UTC),
            datetime(2026, 1, 7, 9, 15, tzinfo=UTC),
        ),
        # Friday -> Monday, same local time.
        (
            datetime(2026, 1, 9, 9, 15, tzinfo=UTC),
            datetime(2026, 1, 12, 9, 15, tzinfo=UTC),
        ),
        # Saturday -> end of Monday local.
        (
            datetime(2026, 1, 10, 9, 0, tzinfo=UTC),
            datetime(2026, 1, 12, 22, 59, 59, tzinfo=UTC),
        ),
        # Thursday before a holiday Friday -> Monday.
        (
            datetime(2026, 7, 30, 8, 0, tzinfo=UTC),
            datetime(2026, 8, 3, 8, 0, tzinfo=UTC),
        ),
    ],
)
def test_the_deadline_is_one_working_day_at_the_seat(received, due):
    assert sdat_replies.due_at(received, {date(2026, 7, 31)}) == due


def test_the_config_names_exchanges_and_defaults_to_out():
    config = sdat_replies.load_config(
        {
            "OPENLEG_SDAT_REPLY_EXCHANGES": f" {RECEIVER}:e66 , 12X-OTHER:E31",
            "OPENLEG_SDAT_REPLY_HOLIDAYS": "2026-08-01",
        }
    )

    assert config.exchanges == {
        sdat_replies.Exchange(RECEIVER, "E66"),
        sdat_replies.Exchange("12X-OTHER", "E31"),
    }
    assert config.reply_dir == "/out"
    assert config.holidays == {date(2026, 8, 1)}
    assert sdat_replies.load_config({}).exchanges == frozenset()
    with pytest.raises(ValueError):
        sdat_replies.load_config({"OPENLEG_SDAT_REPLY_EXCHANGES": "no-type"})


def _record(store, content=SAMPLE, valid=False, config=CONFIG):
    return sdat_replies.record_for_file(
        store,
        config,
        territory="dietikon",
        content=content,
        structurally_valid=valid,
        received_at=RECEIVED,
    )


def test_only_configured_exchanges_are_answered():
    store = MemoryStore()
    other = sdat_replies.ReplyConfig(
        frozenset({sdat_replies.Exchange("12X-SOMEONE-ELSE", "E66")})
    )

    assert _record(store, config=other) is None
    assert _record(store, config=sdat_replies.ReplyConfig(frozenset())) is None
    assert store.rows == {}


def test_a_reply_is_recorded_once_with_its_deadline():
    store = MemoryStore()

    assert _record(store) == MODEL_ERROR
    assert _record(store) == MODEL_ERROR
    (reply,) = store.rows.values()
    assert reply.original.document_id == "TESTDOC-1"
    assert reply.due_at == datetime(2026, 1, 7, 9, 15, tzinfo=UTC)
    assert reply.state == PENDING


def test_an_accepted_message_without_request_records_nothing():
    store = MemoryStore()

    assert _record(store, valid=True) is None
    assert store.rows == {}


def test_an_unreadable_envelope_waits_for_manual_handling():
    store = MemoryStore()

    assert _record(store, content=b"<broken") == SYNTAX_ERROR
    (reply,) = store.rows.values()
    assert reply.state == "manual"
    assert store.unsent_replies() == []


def test_without_a_renderer_nothing_is_sent():
    store = MemoryStore()
    _record(store)
    transport = FakeTransport()

    counts = sdat_replies.send_due(store, transport)

    assert counts == {"sent": 0, "failed": 0, "waiting": 1}
    assert transport.files == {}
    assert store.unsent_replies()[0].state == PENDING


def test_an_interrupted_send_is_retried_under_the_same_name():
    store = MemoryStore()
    _record(store)
    transport = FakeTransport(fail_rename=True)

    first = sdat_replies.send_due(store, transport, renderer=lambda reply: b"<x/>")

    assert first == {"sent": 0, "failed": 1, "waiting": 0}
    assert all(name.endswith(".part") for name in transport.files)
    transport.fail_rename = False
    second = sdat_replies.send_due(store, transport, renderer=lambda reply: b"<x/>")
    assert second == {"sent": 1, "failed": 0, "waiting": 0}
    (name,) = transport.files
    assert name == sdat_replies.file_name(next(iter(store.rows.values())))
    assert store.unsent_replies() == []


def test_a_reply_already_on_the_server_is_not_uploaded_again():
    store = MemoryStore()
    _record(store)
    reply = store.unsent_replies()[0]
    transport = FakeTransport()
    transport.files[sdat_replies.file_name(reply)] = b"<x/>"

    counts = sdat_replies.send_due(store, transport, renderer=lambda reply: b"<x/>")

    assert counts["sent"] == 1
    assert transport.uploads == 0


def test_the_file_name_follows_the_sdat_convention():
    store = MemoryStore()
    _record(store)
    name = sdat_replies.file_name(store.unsent_replies()[0])

    stamp, time_part, sender, kind, receiver, free = name.removesuffix(".xml").split(
        "_"
    )
    assert (stamp, time_part) == ("20260106", "091500")
    assert (sender, kind, receiver) == (RECEIVER, "313", SENDER)
    assert len(free) == 20
    assert name == name.upper().replace(".XML", ".xml")


def test_the_datahub_transport_writes_to_the_reply_directory():
    calls = []

    class Client:
        def size(self, path):
            calls.append(("size", path))
            raise OSError("550")

        def storbinary(self, command, handle):
            calls.append(("stor", command, handle.read()))

        def rename(self, source, target):
            calls.append(("rename", source, target))

    transport = sdat_replies.DatahubTransport(Client())

    assert transport.exists("A.xml") is False
    transport.upload("A.xml.part", b"<x/>")
    transport.rename("A.xml.part", "A.xml")
    assert calls == [
        ("size", "/out/A.xml"),
        ("stor", "STOR /out/A.xml.part", b"<x/>"),
        ("rename", "/out/A.xml.part", "/out/A.xml"),
    ]


def test_an_import_report_records_structural_failures(tmp_path, caplog):
    invalid = tmp_path / "invalid.xml"
    invalid.write_bytes(SAMPLE.replace(b"</rsm:ValidatedMeteredData_16>", b""))
    imported = tmp_path / "imported.xml.gz"
    imported.write_bytes(gzip.compress(SAMPLE.replace(b"TESTDOC-1", b"TESTDOC-2")))
    junk = tmp_path / "junk.xml"
    junk.write_bytes(b"PK\x03\x04 spreadsheet")
    stored = tmp_path / "stored.xml"
    stored.write_bytes(SAMPLE.replace(b"TESTDOC-1", b"TESTDOC-3"))
    os.utime(invalid, (RECEIVED.timestamp(), RECEIVED.timestamp()))
    report = sdat_import.ImportReport(
        files=(
            sdat_import.FileOutcome(
                str(invalid),
                "invalid.xml",
                sdat_import.FAILED,
                diagnostics=(sdat_import.Diagnostic(sdat_import.INVALID_DOCUMENT),),
            ),
            sdat_import.FileOutcome(
                str(tmp_path / "imported.xml"), "imported.xml", sdat_import.IMPORTED
            ),
            sdat_import.FileOutcome(
                str(junk),
                "junk.xml",
                sdat_import.FAILED,
                diagnostics=(sdat_import.Diagnostic(sdat_import.UNREADABLE),),
            ),
            sdat_import.FileOutcome(
                str(stored),
                "stored.xml",
                sdat_import.FAILED,
                diagnostics=(
                    sdat_import.Diagnostic(sdat_import.INCOMPLETE_PERSISTENCE),
                ),
            ),
        )
    )
    store = MemoryStore()
    caplog.set_level(logging.DEBUG)

    assert sdat_replies.record_for_report(store, CONFIG, report, territory="t") == 1
    (reply,) = store.rows.values()
    assert (reply.kind, reply.original.document_id) == (MODEL_ERROR, "TESTDOC-1")
    assert reply.received_at == RECEIVED
    assert "TESTDOC" not in caplog.text


def test_send_logs_carry_no_document_content(caplog):
    store = MemoryStore()
    _record(store)
    caplog.set_level(logging.DEBUG)

    sdat_replies.send_due(
        store, FakeTransport(fail_rename=True), renderer=lambda reply: b"<x/>"
    )
    sdat_replies.send_due(store, FakeTransport(), renderer=lambda reply: b"<x/>")

    assert caplog.text
    for secret in (SENDER, RECEIVER, "TESTDOC-1", "<x/>"):
        assert secret not in caplog.text


REPLY_ENV = {"OPENLEG_SDAT_REPLY_EXCHANGES": f"{RECEIVER}:E66"}


class FakeClient(FakeTransport):
    def __init__(self):
        super().__init__()
        self.closed = False

    def size(self, path):
        if path not in self.files:
            raise OSError("550")
        return len(self.files[path])

    def storbinary(self, command, handle):
        self.upload(command.removeprefix("STOR "), handle.read())

    def quit(self):
        self.closed = True


def test_sending_does_not_connect_without_exchanges_or_renderer():
    def refuse():
        raise AssertionError("must not connect")

    store = MemoryStore()
    assert sdat_replies.send_configured(store, connect=refuse, env={}) == {
        "status": "not_configured"
    }
    assert sdat_replies.send_configured(store, connect=refuse, env=REPLY_ENV) == {
        "status": "renderer_unavailable"
    }


def test_sending_writes_due_replies_to_the_reply_directory_and_closes():
    store = MemoryStore()
    _record(store)
    client = FakeClient()

    result = sdat_replies.send_configured(
        store,
        renderer=lambda reply: b"<x/>",
        connect=lambda: client,
        env={**REPLY_ENV, "OPENLEG_SDAT_REPLY_DIR": "/acks"},
    )

    assert result == {"status": "ran", "sent": 1, "failed": 0, "waiting": 0}
    (name,) = client.files
    assert name.startswith("/acks/") and name.endswith(".xml")
    assert client.closed
    assert store.unsent_replies() == []


def test_an_unreachable_channel_leaves_replies_due(caplog):
    store = MemoryStore()
    _record(store)

    def unreachable():
        raise ConnectionRefusedError("secret-host password=hunter2")

    with caplog.at_level(logging.WARNING):
        result = sdat_replies.send_configured(
            store, renderer=lambda reply: b"<x/>", connect=unreachable, env=REPLY_ENV
        )

    assert result == {"status": "channel_unavailable"}
    assert len(store.unsent_replies()) == 1
    assert "hunter2" not in caplog.text
