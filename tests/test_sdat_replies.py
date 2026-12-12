# SPDX-License-Identifier: AGPL-3.0-or-later
"""SDAT-CH Annex 1 replies: decision, deadline, ledger and idempotent send."""

import contextlib
import ftplib
import gzip
import hashlib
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
    MANUAL,
    MODEL_ERROR,
    PENDING,
    PUBLISHING,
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
        self.errors = {}
        self.busy = False

    def record_reply(
        self, *, territory, kind, reason, original, received_at, due_at, fingerprint
    ):
        identity = (
            territory,
            original and original.sender_eic,
            original.document_id if original else f"unreadable:{fingerprint}",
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

    def _update(self, reply_id, expected, **changes):
        for key, reply in self.rows.items():
            if reply.id == reply_id and reply.state in expected:
                self.rows[key] = replace(reply, **changes)
                return True
        return False

    def unsent_replies(self):
        return [
            r for r in self.rows.values() if r.state in (PENDING, FAILED, PUBLISHING)
        ]

    def mark_publishing(self, reply_id, expected):
        allowed = {expected} & {PENDING, FAILED}
        self.errors.pop(reply_id, None)
        return self._update(reply_id, allowed, state=PUBLISHING)

    def mark_sent(self, reply_id, name, expected):
        allowed = {expected} & {PENDING, FAILED, PUBLISHING}
        moved = self._update(reply_id, allowed, state=SENT)
        if moved:
            self.errors.pop(reply_id, None)
        return moved

    def mark_failed(self, reply_id, code, expected):
        return self._update(reply_id, {expected} & {PENDING, FAILED}, state=FAILED)

    def mark_unconfirmed(self, reply_id, code):
        moved = self._update(reply_id, {PUBLISHING})
        if moved:
            self.errors[reply_id] = code
        return moved

    @contextlib.contextmanager
    def exclusive_pass(self):
        yield None if self.busy else self


class FakeTransport:
    def __init__(self, fail_rename=False, fail_upload=False):
        self.files = {}
        self.uploads = 0
        self.fail_rename = fail_rename
        self.fail_upload = fail_upload

    def exists(self, name):
        return name in self.files

    def upload(self, name, content):
        if self.fail_upload:
            raise ConnectionResetError("lost")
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
        SAMPLE.replace(b"2026-01-06T04:30:00Z", b"9999-12-31T23:59:59-01:00"),
        SAMPLE.replace(b"2026-01-06T04:30:00Z", b"0001-01-01T00:00:00+01:00"),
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

    assert counts == {
        "sent": 0,
        "failed": 0,
        "waiting": 1,
        "unconfirmed": 0,
        "skipped": 0,
    }
    assert transport.files == {}
    assert store.unsent_replies()[0].state == PENDING


def test_an_interrupted_upload_is_retried_under_the_same_name():
    store = MemoryStore()
    _record(store)
    transport = FakeTransport(fail_upload=True)

    first = sdat_replies.send_due(store, transport, renderer=lambda reply: b"<x/>")

    assert first == {
        "sent": 0,
        "failed": 1,
        "waiting": 0,
        "unconfirmed": 0,
        "skipped": 0,
    }
    assert store.unsent_replies()[0].state == FAILED
    transport.fail_upload = False
    second = sdat_replies.send_due(store, transport, renderer=lambda reply: b"<x/>")
    assert second == {
        "sent": 1,
        "failed": 0,
        "waiting": 0,
        "unconfirmed": 0,
        "skipped": 0,
    }
    (name,) = transport.files
    assert name == sdat_replies.file_name(next(iter(store.rows.values())))
    assert store.unsent_replies() == []


class ConsumingTransport(FakeTransport):
    """A receiver that takes the final file away as soon as it appears."""

    def __init__(self):
        super().__init__()
        self.consumed = []

    def rename(self, source, target):
        self.consumed.append(target)
        self.files.pop(source)


def test_a_reply_is_marked_publishing_before_its_final_name_appears():
    store = MemoryStore()
    _record(store)
    seen = []

    class Watching(FakeTransport):
        def rename(self, source, target):
            seen.append(store.unsent_replies()[0].state)
            super().rename(source, target)

    sdat_replies.send_due(store, Watching(), renderer=lambda reply: b"<x/>")

    assert seen == [PUBLISHING]


def test_an_uncertain_publish_is_never_sent_twice():
    store = MemoryStore()
    _record(store)
    store.mark_sent = lambda *_: (_ for _ in ()).throw(ConnectionResetError())
    transport = ConsumingTransport()

    with pytest.raises(ConnectionResetError):
        sdat_replies.send_due(store, transport, renderer=lambda reply: b"<x/>")
    del store.mark_sent
    (reply,) = store.rows.values()
    assert reply.state == PUBLISHING

    for _ in range(3):
        counts = sdat_replies.send_due(store, transport, renderer=lambda reply: b"<x/>")
        assert counts == {
            "sent": 0,
            "failed": 0,
            "waiting": 0,
            "unconfirmed": 1,
            "skipped": 0,
        }

    assert transport.uploads == 1
    (reply,) = store.rows.values()
    # Absent is never proof the receiver did not take it: an operator decides.
    assert reply.state == PUBLISHING
    assert store.errors[reply.id] == "publish_unconfirmed"


def test_a_failed_rename_is_reconciled_instead_of_resent():
    store = MemoryStore()
    _record(store)
    transport = FakeTransport(fail_rename=True)

    first = sdat_replies.send_due(store, transport, renderer=lambda reply: b"<x/>")

    assert first["unconfirmed"] == 1
    (reply,) = store.unsent_replies()
    assert reply.state == PUBLISHING
    assert store.errors[reply.id] == "ConnectionResetError"
    transport.fail_rename = False
    second = sdat_replies.send_due(store, transport, renderer=lambda reply: b"<x/>")
    assert second["unconfirmed"] == 1
    assert store.unsent_replies()[0].state == PUBLISHING
    assert transport.uploads == 1


class LateRenameTransport(FakeTransport):
    """A rename whose RNTO reaches the server only when ``land`` is called."""

    def __init__(self):
        super().__init__()
        self.pending = []

    def rename(self, source, target):
        self.pending.append((source, target))
        raise TimeoutError("no reply to RNTO")

    def land(self):
        for source, target in self.pending:
            self.files[target] = self.files.pop(source)
        self.pending.clear()


def test_a_late_rename_from_a_dead_pass_is_never_handed_to_manual():
    store = MemoryStore()
    _record(store)
    transport = LateRenameTransport()

    first = sdat_replies.send_due(store, transport, renderer=lambda r: b"<x/>")
    assert first["unconfirmed"] == 1

    # Later passes find nothing yet, however long the rename takes.
    for _ in range(3):
        counts = sdat_replies.send_due(store, transport, renderer=lambda r: b"<x/>")
        assert counts["unconfirmed"] == 1
        assert {r.state for r in store.rows.values()} == {PUBLISHING}

    transport.land()
    last = sdat_replies.send_due(store, transport, renderer=lambda r: b"<x/>")

    assert last["sent"] == 1
    assert {r.state for r in store.rows.values()} == {SENT}
    assert transport.uploads == 1


def test_a_published_reply_found_on_the_server_is_marked_sent():
    store = MemoryStore()
    _record(store)
    reply = store.unsent_replies()[0]
    store.mark_publishing(reply.id, PENDING)
    transport = FakeTransport()
    transport.files[sdat_replies.file_name(reply)] = b"<x/>"

    counts = sdat_replies.send_due(store, transport, renderer=lambda reply: b"<x/>")

    assert counts["sent"] == 1
    assert transport.uploads == 0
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
        def voidcmd(self, command):
            calls.append(("cmd", command))

        def mlsd(self, path, facts=()):
            calls.append(("mlsd", path))
            return iter([("B.xml", {"type": "file"})])

        def storbinary(self, command, handle):
            calls.append(("stor", command, handle.read()))

        def rename(self, source, target):
            calls.append(("rename", source, target))

    transport = sdat_replies.DatahubTransport(Client())

    assert transport.exists("A.xml") is False
    transport.upload("A.xml.part", b"<x/>")
    transport.rename("A.xml.part", "A.xml")
    assert calls == [
        ("mlsd", "/out"),
        ("stor", "STOR /out/A.xml.part", b"<x/>"),
        ("rename", "/out/A.xml.part", "/out/A.xml"),
    ]


@pytest.mark.parametrize(
    "error",
    [
        ftplib.error_perm("550 Permission denied"),
        ftplib.error_perm("550 No such file or directory"),
        ftplib.error_temp("450 busy"),
        ConnectionResetError("lost"),
    ],
)
def test_an_uncertain_existence_check_sends_nothing(error):
    uploads = []

    class Client:
        def voidcmd(self, command):
            pass

        def size(self, path):
            raise ftplib.error_perm("550 Permission denied")

        def mlsd(self, path, facts=()):
            raise error

        def nlst(self, path):
            raise error

        def storbinary(self, command, handle):
            uploads.append(command)

        def rename(self, source, target):
            uploads.append(source)

    store = MemoryStore()
    _record(store)

    counts = sdat_replies.send_due(
        store, sdat_replies.DatahubTransport(Client()), renderer=lambda r: b"<x/>"
    )

    assert counts["failed"] == 1
    assert uploads == []
    assert store.unsent_replies()[0].state == FAILED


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

    def voidcmd(self, command):
        assert command == "TYPE I"

    def size(self, path):
        raise ftplib.error_perm("550 Permission denied")

    def mlsd(self, path, facts=()):
        prefix = path.rstrip("/") + "/"
        for name in list(self.files):
            if name.startswith(prefix) and "/" not in name[len(prefix) :]:
                yield name[len(prefix) :], {"type": "file"}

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

    assert result == {
        "status": "ran",
        "sent": 1,
        "failed": 0,
        "waiting": 0,
        "unconfirmed": 0,
        "skipped": 0,
    }
    (name,) = client.files
    assert name.startswith("/acks/") and name.endswith(".xml")
    assert client.closed
    assert store.unsent_replies() == []


@pytest.mark.parametrize("tail", ["invalid", "split"])
def test_a_bad_byte_after_the_header_keeps_the_header(tail):
    if tail == "invalid":
        content = SAMPLE + b"<!-- \xff -->"
    else:
        pad = sdat_replies.HEADER_SCAN_BYTES - len(SAMPLE) - 1
        content = SAMPLE + b" " * pad + "é".encode()
        assert content[: sdat_replies.HEADER_SCAN_BYTES].endswith(b"\xc3")

    assert sdat_replies.read_header(content) == sdat_replies.read_header(SAMPLE)


def test_text_and_bytes_share_the_byte_scan_limit():
    preamble = "<!--" + "é" * (sdat_replies.HEADER_SCAN_BYTES // 2) + "-->"
    text = SAMPLE.decode("utf-8").replace("<!--", preamble + "\n<!--", 1)
    assert len(text) < sdat_replies.HEADER_SCAN_BYTES
    assert len(text.encode()) > sdat_replies.HEADER_SCAN_BYTES

    assert sdat_replies.read_header(text) is None
    assert sdat_replies.read_header(text.encode()) is None


def test_a_failed_quit_still_closes_the_reply_channel():
    store = MemoryStore()
    _record(store)
    client = FakeClient()

    def broken_quit():
        raise ftplib.error_temp("421 closing")

    client.quit = broken_quit
    client.close = lambda: setattr(client, "closed", True)

    result = sdat_replies.send_configured(
        store,
        renderer=lambda reply: b"<x/>",
        connect=lambda: client,
        env=REPLY_ENV,
    )

    assert result["status"] == "ran"
    assert client.closed


def test_the_header_is_read_as_utf8_whatever_the_declaration_names():
    assert SAMPLE.startswith(b"<?xml")
    declared = SAMPLE.replace(b'encoding="utf-8"', b'encoding="UTF-16"', 1)
    assert declared != SAMPLE

    assert sdat_replies.read_header(declared) == sdat_replies.read_header(SAMPLE)
    assert sdat_replies.read_header(declared.decode("utf-8")) is not None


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


def _outcome(path, status, *codes):
    return sdat_import.FileOutcome(
        str(path),
        path.name.removesuffix(".gz"),
        status,
        diagnostics=tuple(sdat_import.Diagnostic(code) for code in codes),
    )


# An envelope cut off before its type: the importer skips it as unknown.
TRUNCATED = (
    b'<?xml version="1.0" encoding="utf-8"?>\n'
    b'<rsm:ValidatedMeteredData_16 xmlns:rsm="urn:test">'
    b"<rsm:HeaderInformation><rsm:InstanceDocument><rsm:DocumentID>X"
)


def _manual_rows(store):
    return [r for r in store.rows.values() if r.kind == SYNTAX_ERROR]


def test_unreadable_deliveries_reach_the_ledger(tmp_path):
    truncated = tmp_path / "truncated.xml"
    truncated.write_bytes(TRUNCATED)
    corrupt = tmp_path / "corrupt.xml.gz"
    corrupt.write_bytes(b"\x1f\x8b\x08\x00garbage")
    notes = tmp_path / "notes.txt"
    notes.write_bytes(b"plain text, not a delivery")
    other_gz = tmp_path / "archive.zip"
    other_gz.write_bytes(b"\x1f\x8b\x08\x00garbage")
    for path in (truncated, corrupt):
        os.utime(path, (RECEIVED.timestamp(), RECEIVED.timestamp()))
    report = sdat_import.ImportReport(
        files=(
            _outcome(truncated, sdat_import.SKIPPED),
            _outcome(corrupt, sdat_import.FAILED, sdat_import.UNREADABLE),
            _outcome(notes, sdat_import.SKIPPED),
            _outcome(other_gz, sdat_import.FAILED, sdat_import.UNREADABLE),
        )
    )
    store = MemoryStore()

    assert sdat_replies.record_for_report(store, CONFIG, report, territory="t") == 2
    rows = _manual_rows(store)
    assert len(rows) == 2
    assert {r.state for r in rows} == {MANUAL}


def test_a_readable_skipped_file_gets_no_reply(tmp_path):
    other = tmp_path / "other.xml"
    other.write_bytes(SAMPLE.replace(b">E66<", b">E31<"))
    report = sdat_import.ImportReport(files=(_outcome(other, sdat_import.SKIPPED),))
    store = MemoryStore()

    assert sdat_replies.record_for_report(store, CONFIG, report, territory="t") == 0


def test_the_real_importer_outcomes_reach_the_ledger(tmp_path):
    truncated = tmp_path / "truncated.xml"
    truncated.write_bytes(TRUNCATED)
    corrupt = tmp_path / "corrupt.xml.gz"
    corrupt.write_bytes(b"\x1f\x8b\x08\x00garbage")
    report = sdat_import.import_paths(
        [str(truncated), str(corrupt)], dry_run=True, compress=False
    )
    assert {f.status for f in report.files} == {sdat_import.SKIPPED, sdat_import.FAILED}
    store = MemoryStore()

    assert sdat_replies.record_for_report(store, CONFIG, report, territory="t") == 2


def test_manual_cases_are_keyed_by_the_delivered_bytes(tmp_path):
    first = tmp_path / "a.xml"
    first.write_bytes(b"<broken one")
    second = tmp_path / "b.xml"
    second.write_bytes(b"<broken two")
    for path in (first, second):
        os.utime(path, (RECEIVED.timestamp(), RECEIVED.timestamp()))
    report = sdat_import.ImportReport(
        files=(
            _outcome(first, sdat_import.SKIPPED),
            _outcome(second, sdat_import.SKIPPED),
        )
    )
    store = MemoryStore()

    assert sdat_replies.record_for_report(store, CONFIG, report, territory="t") == 2
    later = RECEIVED.timestamp() + 3600
    os.utime(first, (later, later))
    assert sdat_replies.record_for_report(store, CONFIG, report, territory="t") == 0
    assert len(_manual_rows(store)) == 2
    keys = {key[2] for key in store.rows}
    assert keys == {
        f"unreadable:{hashlib.sha256(b'<broken one').hexdigest()}",
        f"unreadable:{hashlib.sha256(b'<broken two').hexdigest()}",
    }


def test_one_bad_file_does_not_stop_the_batch(tmp_path, caplog):
    overflow = tmp_path / "overflow.xml"
    overflow.write_bytes(
        SAMPLE.replace(b"2026-01-06T04:30:00Z", b"9999-12-31T23:59:59-01:00")
    )
    failing = tmp_path / "failing.xml"
    failing.write_bytes(SAMPLE.replace(b"TESTDOC-1", b"TESTDOC-5"))
    invalid = tmp_path / "invalid.xml"
    invalid.write_bytes(SAMPLE)
    report = sdat_import.ImportReport(
        files=(
            _outcome(overflow, sdat_import.FAILED, sdat_import.INVALID_DOCUMENT),
            _outcome(failing, sdat_import.FAILED, sdat_import.INVALID_DOCUMENT),
            _outcome(invalid, sdat_import.FAILED, sdat_import.INVALID_DOCUMENT),
        )
    )
    store = MemoryStore()
    original = store.record_reply

    def flaky(**kwargs):
        if kwargs["original"] and kwargs["original"].document_id == "TESTDOC-5":
            raise RuntimeError("TESTDOC-5 secret detail")
        return original(**kwargs)

    store.record_reply = flaky
    caplog.set_level(logging.DEBUG)

    assert sdat_replies.record_for_report(store, CONFIG, report, territory="t") == 2
    kinds = sorted(r.kind for r in store.rows.values())
    assert kinds == [MODEL_ERROR, SYNTAX_ERROR]
    assert "RuntimeError" in caplog.text
    assert "secret detail" not in caplog.text


def test_a_reply_another_pass_already_moved_is_not_renamed():
    store = MemoryStore()
    _record(store)
    (reply,) = store.unsent_replies()
    store.mark_publishing = lambda *_: False
    transport = FakeTransport()

    counts = sdat_replies.send_due(store, transport, renderer=lambda r: b"<x/>")

    assert counts["skipped"] == 1 and counts["sent"] == 0
    assert sdat_replies.file_name(reply) not in transport.files
    assert store.unsent_replies()[0].state == PENDING


def test_a_reconciled_reply_another_pass_settled_is_not_counted_twice():
    store = MemoryStore()
    _record(store)
    (reply,) = store.unsent_replies()
    store.mark_publishing(reply.id, PENDING)
    store.mark_sent = lambda *_: False
    transport = FakeTransport()
    transport.files[sdat_replies.file_name(reply)] = b"<x/>"

    counts = sdat_replies.send_due(store, transport, renderer=lambda r: b"<x/>")

    assert counts["skipped"] == 1 and counts["sent"] == 0


def test_a_busy_send_pass_does_nothing():
    store = MemoryStore()
    _record(store)
    store.busy = True

    def refuse():
        raise AssertionError("must not connect")

    result = sdat_replies.send_configured(
        store, renderer=lambda r: b"<x/>", connect=refuse, env=REPLY_ENV
    )

    assert result == {"status": "busy"}
    assert store.unsent_replies()[0].state == PENDING


@pytest.mark.parametrize(
    ("listing", "expected"),
    [
        ([("A.xml", {"type": "file"}), ("B.xml", {"type": "file"})], True),
        ([("B.xml", {"type": "file"})], False),
        ([], False),
    ],
)
def test_existence_needs_a_successful_listing(listing, expected):
    class Client:
        def voidcmd(self, command):
            pass

        def mlsd(self, path, facts=()):
            assert path == "/out"
            return iter(listing)

    assert sdat_replies.DatahubTransport(Client()).exists("A.xml") is expected


class NlstOnly:
    """A server without MLSD: NLST names entries but not their types."""

    def __init__(self, names=()):
        self.names = list(names)
        self.uploads = []

    def mlsd(self, path, facts=()):
        raise ftplib.error_perm("500 Unknown command")

    def nlst(self, path):
        return list(self.names)

    def storbinary(self, command, handle):
        self.uploads.append(command)

    def rename(self, source, target):
        self.uploads.append(source)


def test_nlst_proves_absence_but_never_presence():
    transport = sdat_replies.DatahubTransport(NlstOnly(["/out/B.xml", "A.xml"]))

    with pytest.raises(sdat_replies.ListingUnclear):
        transport.exists("A.xml")
    assert transport.exists("C.xml") is False


def test_a_matching_nlst_name_never_marks_a_reply_sent():
    store = MemoryStore()
    _record(store)
    _record(store, content=SAMPLE.replace(b"TESTDOC-1", b"TESTDOC-2"))
    publishing, pending = store.unsent_replies()
    store.mark_publishing(publishing.id, PENDING)
    # Both names exist on the server, perhaps as directories.
    client = NlstOnly([sdat_replies.file_name(r) for r in (publishing, pending)])

    counts = sdat_replies.send_due(
        store, sdat_replies.DatahubTransport(client), renderer=lambda r: b"<x/>"
    )

    assert counts["sent"] == 0
    assert counts["unconfirmed"] == 1 and counts["failed"] == 1
    assert client.uploads == []
    states = {r.id: r.state for r in store.rows.values()}
    assert states == {publishing.id: PUBLISHING, pending.id: FAILED}


def test_an_absent_name_in_nlst_lets_a_pending_reply_upload():
    store = MemoryStore()
    _record(store)
    client = NlstOnly()

    counts = sdat_replies.send_due(
        store, sdat_replies.DatahubTransport(client), renderer=lambda r: b"<x/>"
    )

    assert counts["sent"] == 1
    assert len(client.uploads) == 2


class MlsdServer(ftplib.FTP):
    """ftplib's own MLSD parsing over scripted server replies."""

    def __init__(self, lines, *, opts_reply="502 Command not implemented"):
        super().__init__()
        self.lines = lines
        self.opts_reply = opts_reply
        self.commands = []

    def sendcmd(self, cmd):
        self.commands.append(cmd)
        if cmd.startswith("OPTS"):
            raise ftplib.error_perm(self.opts_reply)
        return "200 OK"

    def retrlines(self, cmd, callback=None):
        self.commands.append(cmd)
        for line in self.lines:
            callback(line)
        return "226 Done"

    def nlst(self, *args):
        raise AssertionError("must not fall back to NLST")


def test_mlsd_runs_without_asking_for_facts():
    client = MlsdServer(["type=file;size=4; A.xml", "type=dir; B.xml"])
    transport = sdat_replies.DatahubTransport(client)

    assert transport.exists("A.xml") is True
    with pytest.raises(sdat_replies.ListingUnclear):
        transport.exists("B.xml")
    assert transport.exists("C.xml") is False
    assert not [c for c in client.commands if c.startswith("OPTS")]


def test_an_mlsd_entry_without_a_type_leaves_the_reply_publishing():
    store = MemoryStore()
    _record(store)
    (reply,) = store.unsent_replies()
    store.mark_publishing(reply.id, PENDING)
    client = MlsdServer([f"size=4; {sdat_replies.file_name(reply)}"])

    counts = sdat_replies.send_due(
        store, sdat_replies.DatahubTransport(client), renderer=lambda r: b"<x/>"
    )

    assert counts["unconfirmed"] == 1 and counts["sent"] == 0
    assert store.unsent_replies()[0].state == PUBLISHING


def test_an_unconfirmed_publish_with_an_unreadable_listing_stays_publishing():
    store = MemoryStore()
    _record(store)
    (reply,) = store.unsent_replies()
    store.mark_publishing(reply.id, PENDING)
    client = FakeClient()
    client.mlsd = lambda *_a, **_k: (_ for _ in ()).throw(
        ftplib.error_perm("550 Permission denied")
    )

    counts = sdat_replies.send_due(
        store, sdat_replies.DatahubTransport(client), renderer=lambda r: b"<x/>"
    )

    assert counts["unconfirmed"] == 1 and counts["sent"] == 0
    assert store.unsent_replies()[0].state == PUBLISHING
    assert store.errors[reply.id] == "error_perm"
    assert client.uploads == 0


def test_an_uppercase_gz_delivery_that_fails_to_parse_gets_a_model_error(tmp_path):
    packed = tmp_path / "broken.xml.GZ"
    packed.write_bytes(
        gzip.compress(SAMPLE.replace(b"</rsm:ValidatedMeteredData_16>", b""))
    )
    report = sdat_import.ImportReport(
        files=(_outcome(packed, sdat_import.FAILED, sdat_import.INVALID_DOCUMENT),)
    )
    store = MemoryStore()

    assert sdat_replies.record_for_report(store, CONFIG, report, territory="t") == 1
    (reply,) = store.rows.values()
    assert (reply.kind, reply.original.document_id) == (MODEL_ERROR, "TESTDOC-1")


@pytest.mark.parametrize("kind", ["dir", "cdir", "pdir", "OS.unix=slink", None])
def test_a_matching_entry_that_is_not_a_file_leaves_existence_unknown(kind):
    listed = {} if kind is None else {"type": kind}

    class Client:
        def mlsd(self, path, facts=()):
            return iter([("A.xml", listed), ("B.xml", {"type": "file"})])

        def storbinary(self, command, handle):
            raise AssertionError("must not upload")

    transport = sdat_replies.DatahubTransport(Client())
    with pytest.raises(sdat_replies.ListingUnclear):
        transport.exists("A.xml")
    assert transport.exists("B.xml") is True
    assert transport.exists("C.xml") is False

    store = MemoryStore()
    _record(store)
    (reply,) = store.unsent_replies()
    name = sdat_replies.file_name(reply)

    class Directory(Client):
        def mlsd(self, path, facts=()):
            return iter([(name, listed)])

    counts = sdat_replies.send_due(
        store, sdat_replies.DatahubTransport(Directory()), renderer=lambda r: b"<x/>"
    )
    assert counts["failed"] == 1 and counts["sent"] == 0
    assert store.unsent_replies()[0].state == FAILED
