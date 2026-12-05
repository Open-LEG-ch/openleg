# SPDX-License-Identifier: AGPL-3.0-or-later
"""Swisseldex Datahub SDAT retrieval (ftpes://datahub.swisseldex.ch).

The connector pulls the SDAT files a VNB drops into our Datahub outbox over
FTP with explicit TLS. Every test here runs against a fake FTP client, so the
suite needs no network, no credentials, and no live Datahub account.
"""

import ftplib
import os
import runpy
import ssl
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import sdat_datahub

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# === Fake FTP client ===


class FakeFTP:
    """Minimal stand-in for ftplib.FTP_TLS covering the calls we make."""

    def __init__(self, files, *, supports_mlsd=True):
        # files: {name: (payload_bytes, "YYYYMMDDHHMMSS")}
        self.files = dict(files)
        self.supports_mlsd = supports_mlsd
        self.cwd_calls = []
        self.deleted = []
        self.quit_called = False
        self.close_called = False

    def cwd(self, path):
        self.cwd_calls.append(path)

    def mlsd(self, path="", facts=None):
        """List one directory of the tree keyed by relative path."""
        if not self.supports_mlsd:
            raise ftplib.error_perm("500 Unknown command MLSD")
        base = "" if path in ("", ".", "/") else path.strip("/")
        prefix = f"{base}/" if base else ""
        yield ".", {"type": "cdir"}
        seen_dirs = set()
        for name, (payload, modify) in self.files.items():
            if not name.startswith(prefix):
                continue
            rest = name[len(prefix) :]
            if "/" in rest:
                subdir = rest.split("/", 1)[0]
                if subdir not in seen_dirs:
                    seen_dirs.add(subdir)
                    yield subdir, {"type": "dir"}
            else:
                yield (
                    rest,
                    {"type": "file", "size": str(len(payload)), "modify": modify},
                )

    def nlst(self, *args):
        return list(self.files)

    def size(self, name):
        return len(self.files[name][0])

    def sendcmd(self, command):
        if command.startswith("MDTM "):
            return f"213 {self.files[command[5:]][1]}"
        return "200 OK"

    def retrbinary(self, command, callback, blocksize=8192):
        name = command.removeprefix("RETR ")
        payload = self.files[name][0]
        for offset in range(0, len(payload), blocksize):
            callback(payload[offset : offset + blocksize])
        return "226 Transfer complete"

    def delete(self, name):
        self.deleted.append(name)
        del self.files[name]

    def quit(self):
        self.quit_called = True

    def close(self):
        self.close_called = True


SDAT_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<rsm:ValidatedMeteredData_02 xmlns:rsm="http://www.strom.ch/SDAT">
  <rsm:MeteringData><rsm:DocumentID>SDAT-1</rsm:DocumentID></rsm:MeteringData>
</rsm:ValidatedMeteredData_02>
"""


@pytest.fixture
def config(tmp_path):
    return sdat_datahub.DatahubConfig(
        host="datahub.swisseldex.ch",
        port=21,
        user="leg-user",
        password="secret",
        remote_dir="/outbox",
        local_dir=str(tmp_path / "sdat"),
    )


# === Configuration ===


class TestLoadConfig:
    def test_reads_credentials_from_environment(self):
        env = {
            "SWISSELDEX_FTPS_USER": "leg-user",
            "SWISSELDEX_FTPS_PASSWORD": "secret",
            "SWISSELDEX_FTPS_REMOTE_DIR": "/outbox",
            "SWISSELDEX_SDAT_DIR": "/var/data/sdat",
        }
        config = sdat_datahub.load_config(env)
        assert config.host == "datahub.swisseldex.ch"
        assert config.port == 21
        assert config.user == "leg-user"
        assert config.password == "secret"
        assert config.remote_dir == "/outbox"
        assert config.local_dir == "/var/data/sdat"

    def test_missing_credentials_raise_config_error(self):
        with pytest.raises(sdat_datahub.ConfigError):
            sdat_datahub.load_config({"SWISSELDEX_FTPS_USER": "leg-user"})

    @pytest.mark.parametrize("value", ["0", "false", "no", "off", " FaLsE ", "invalid"])
    def test_rejects_legacy_values_that_disabled_tls_verification(self, value):
        env = {
            "SWISSELDEX_FTPS_USER": "leg-user",
            "SWISSELDEX_FTPS_PASSWORD": "secret",
            "SWISSELDEX_FTPS_VERIFY_TLS": value,
        }
        with pytest.raises(
            sdat_datahub.ConfigError,
            match=r"TLS-Prüfung ist für den Datahub erforderlich\. "
            r"Entfernen Sie SWISSELDEX_FTPS_VERIFY_TLS",
        ):
            sdat_datahub.load_config(env)

    @pytest.mark.parametrize("value", ["", "1", " TrUe ", "yes", "on"])
    def test_accepts_legacy_values_that_kept_tls_verification(self, value):
        config = sdat_datahub.load_config(
            {
                "SWISSELDEX_FTPS_USER": "leg-user",
                "SWISSELDEX_FTPS_PASSWORD": "secret",
                "SWISSELDEX_FTPS_VERIFY_TLS": value,
            }
        )
        assert config.user == "leg-user"

    def test_password_is_never_in_the_repr(self, config):
        assert "secret" not in repr(config)


class TestConnectTLS:
    @pytest.fixture(autouse=True)
    def stub_ftp_commands(self, monkeypatch):
        def open_control(client, *, host, port, timeout):
            client.host = host

        monkeypatch.setattr(ftplib.FTP_TLS, "connect", open_control)
        monkeypatch.setattr(ftplib.FTP_TLS, "auth", Mock())
        monkeypatch.setattr(ftplib.FTP_TLS, "login", Mock())
        monkeypatch.setattr(ftplib.FTP_TLS, "voidcmd", Mock())

    def test_default_context_requires_certificates_and_hostnames(self, config):
        client = sdat_datahub.connect(config)

        assert client.context.verify_mode == ssl.CERT_REQUIRED
        assert client.context.check_hostname is True

    def test_configured_ca_bundle_is_loaded(self, tmp_path, monkeypatch):
        ca_bundle = str(tmp_path / "private-ca.pem")
        config = sdat_datahub.load_config(
            {
                "SWISSELDEX_FTPS_USER": "leg-user",
                "SWISSELDEX_FTPS_PASSWORD": "secret",
                "SWISSELDEX_FTPS_CA_BUNDLE": ca_bundle,
            }
        )
        load_ca = Mock()
        monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", load_ca)

        client = sdat_datahub.connect(config)

        load_ca.assert_called_once_with(ca_bundle, None, None)
        assert client.context.verify_mode == ssl.CERT_REQUIRED
        assert client.context.check_hostname is True

    def test_data_channel_wrap_uses_the_configured_host_and_session(
        self, config, monkeypatch
    ):
        client = sdat_datahub.connect(config)
        session = object()
        client.sock = SimpleNamespace(session=session)
        data_socket = object()
        monkeypatch.setattr(
            ftplib.FTP, "ntransfercmd", Mock(return_value=(data_socket, 1))
        )
        wrap_socket = Mock()
        monkeypatch.setattr(client.context, "wrap_socket", wrap_socket)

        wrapped, size = client.ntransfercmd("RETR sample.xml")

        wrap_socket.assert_called_once_with(
            data_socket, server_hostname=config.host, session=session
        )
        assert wrapped is wrap_socket.return_value
        assert size == 1


# === Listing ===


class TestListRemoteFiles:
    def test_remote_file_normalizes_a_naive_modified_time_to_utc(self):
        naive = datetime(2026, 8, 8, 12, 0, tzinfo=UTC).replace(tzinfo=None)
        remote = sdat_datahub.RemoteFile("new.xml", modified=naive)
        older = sdat_datahub.RemoteFile(
            "old.xml", modified=datetime(2026, 8, 7, 12, 0, tzinfo=UTC)
        )

        assert remote.modified == naive.replace(tzinfo=UTC)
        assert sdat_datahub.sort_newest_first([older, remote]) == [remote, older]

    @pytest.mark.parametrize(
        "name",
        ("line\nbreak.xml", "tab\tname.xml", "delete\x7fname.xml"),
    )
    def test_rejects_control_characters_in_remote_names(self, name):
        assert sdat_datahub._is_safe_name(name) is False

    def test_parses_mlsd_facts_and_skips_directories(self):
        client = FakeFTP(
            {
                "a.xml": (SDAT_XML, "20260807120000"),
                "archive/old.xml": (SDAT_XML, "20260101120000"),
            }
        )
        files = sdat_datahub.list_remote_files(client, "/outbox")

        assert client.cwd_calls == ["/outbox"]
        assert [f.name for f in files] == ["a.xml"]
        assert files[0].size == len(SDAT_XML)
        assert files[0].modified == datetime(2026, 8, 7, 12, 0, 0, tzinfo=UTC)

    def test_recursive_descends_into_subfolders(self):
        client = FakeFTP(
            {
                "a.xml": (SDAT_XML, "20260807120000"),
                "2026/08/b.xml": (SDAT_XML, "20260808120000"),
            }
        )
        files = sdat_datahub.list_remote_files(client, "/outbox", recursive=True)

        assert [f.path for f in files] == ["2026/08/b.xml", "a.xml"]
        assert [f.name for f in files] == ["b.xml", "a.xml"]

    def test_one_unreadable_subfolder_does_not_lose_the_rest(self):
        client = FakeFTP(
            {
                "a.xml": (SDAT_XML, "20260807120000"),
                "locked/secret.xml": (SDAT_XML, "20260808120000"),
            }
        )
        real_mlsd = client.mlsd

        def mlsd(path="", facts=None):
            if path == "locked":
                raise ftplib.error_perm("550 Permission denied")
            yield from real_mlsd(path=path, facts=facts)

        client.mlsd = mlsd
        files = sdat_datahub.list_remote_files(client, "/outbox", recursive=True)

        assert [f.path for f in files] == ["a.xml"]

    def test_recursive_depth_limit_reports_skipped_subdirectories(self, caplog):
        client = FakeFTP({"deeper/a.xml": (SDAT_XML, "20260807120000")})

        with caplog.at_level("WARNING", logger="sdat_datahub"):
            files = sdat_datahub._walk_mlsd(
                client,
                recursive=True,
                depth=sdat_datahub.MAX_RECURSION_DEPTH,
            )

        assert files == []
        assert "Maximale Tiefe" in caplog.text
        assert "deeper" in caplog.text

    def test_falls_back_to_nlst_when_mlsd_is_unsupported(self):
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")}, supports_mlsd=False)
        files = sdat_datahub.list_remote_files(client, "/outbox")

        assert [f.name for f in files] == ["a.xml"]
        assert files[0].size == len(SDAT_XML)
        assert files[0].modified == datetime(2026, 8, 7, 12, 0, 0, tzinfo=UTC)

    def test_rejects_names_that_escape_the_download_directory(self):
        client = FakeFTP(
            {
                "../../etc/passwd": (b"root:x:0:0", "20260807120000"),
                "good.xml": (SDAT_XML, "20260807120000"),
            }
        )
        assert [f.name for f in sdat_datahub.list_remote_files(client)] == ["good.xml"]


# === Transfer plan ===


class TestPlanTransfers:
    def test_undated_files_stay_eligible_and_limit_applies_after_filtering(self):
        """Selection rules decide on explicit local-size facts alone.

        The same plan result must come out of plain facts with no files on
        disk: the plan performs no filesystem reads.
        """
        old = sdat_datahub.RemoteFile(
            "old.xml", size=1, modified=datetime(2026, 1, 1, tzinfo=UTC)
        )
        undated = sdat_datahub.RemoteFile("undated.xml", size=len(SDAT_XML))
        existing = sdat_datahub.RemoteFile(
            "existing.xml",
            size=len(SDAT_XML),
            modified=datetime(2026, 8, 8, 12, 0, tzinfo=UTC),
        )
        local_sizes = {"existing.xml": len(SDAT_XML)}

        pending, skipped = sdat_datahub.plan_transfers(
            [old, undated, existing],
            local_sizes,
            since=datetime(2026, 8, 1, tzinfo=UTC),
            limit=1,
        )

        assert skipped == ["existing.xml"]
        assert [f.path for f in pending] == ["undated.xml"]

    def test_unsafe_paths_never_enter_the_plan(self):
        evil = sdat_datahub.RemoteFile("evil.xml", size=1, path="../evil.xml")
        good = sdat_datahub.RemoteFile("good.xml", size=1)

        pending, skipped = sdat_datahub.plan_transfers([evil, good], {})

        assert skipped == []
        assert [f.path for f in pending] == ["good.xml"]

    def test_local_size_facts_decide_skip_and_redownload(self):
        """Same plan result from explicit local-size facts, no files created."""
        complete = sdat_datahub.RemoteFile("complete.xml", size=len(SDAT_XML))
        changed = sdat_datahub.RemoteFile("changed.xml", size=len(SDAT_XML))
        missing = sdat_datahub.RemoteFile("missing.xml", size=len(SDAT_XML))
        unknown = sdat_datahub.RemoteFile("unknown.xml", size=0)
        local_sizes = {
            "complete.xml": len(SDAT_XML),
            "changed.xml": 3,
            "unknown.xml": len(SDAT_XML),
        }

        pending, skipped = sdat_datahub.plan_transfers(
            [complete, changed, missing, unknown], local_sizes
        )

        assert skipped == ["complete.xml"]
        assert [f.path for f in pending] == [
            "changed.xml",
            "missing.xml",
            "unknown.xml",
        ]

        pending, skipped = sdat_datahub.plan_transfers(
            [complete, changed, missing, unknown], local_sizes, force=True
        )

        assert skipped == []
        assert [f.path for f in pending] == [
            "complete.xml",
            "changed.xml",
            "missing.xml",
            "unknown.xml",
        ]

    def test_local_file_sizes_is_the_only_filesystem_effect(self, tmp_path):
        """The effect helper collects exactly the facts the plan consumes."""
        existing = sdat_datahub.RemoteFile("sub/existing.xml", size=1)
        missing = sdat_datahub.RemoteFile("missing.xml", size=1)
        unsafe = sdat_datahub.RemoteFile("evil.xml", size=1, path="../evil.xml")
        target = tmp_path / "sub" / "existing.xml"
        target.parent.mkdir(parents=True)
        target.write_bytes(SDAT_XML)

        sizes = sdat_datahub._local_file_sizes(tmp_path, [existing, missing, unsafe])

        assert sizes == {"sub/existing.xml": len(SDAT_XML)}


# === Download ===


class TestFetchLatest:
    def test_downloads_every_remote_file_into_the_local_directory(self, config):
        client = FakeFTP(
            {
                "a.xml": (SDAT_XML, "20260807120000"),
                "b.xml": (SDAT_XML, "20260808120000"),
            }
        )
        result = sdat_datahub.fetch_latest(config, client=client)

        assert sorted(result["downloaded"]) == ["a.xml", "b.xml"]
        assert result["bytes"] == 2 * len(SDAT_XML)
        target = sdat_datahub.Path(config.local_dir) / "a.xml"
        assert target.read_bytes() == SDAT_XML

    def test_recursive_download_mirrors_the_remote_folders(self, config):
        client = FakeFTP({"2026/08/b.xml": (SDAT_XML, "20260808120000")})
        result = sdat_datahub.fetch_latest(config, client=client, recursive=True)

        assert result["downloaded"] == ["2026/08/b.xml"]
        target = sdat_datahub.Path(config.local_dir) / "2026" / "08" / "b.xml"
        assert target.read_bytes() == SDAT_XML

    def test_subfolders_are_left_alone_without_recursive(self, config):
        client = FakeFTP({"2026/08/b.xml": (SDAT_XML, "20260808120000")})
        result = sdat_datahub.fetch_latest(config, client=client)

        assert result["listed"] == 0
        assert result["downloaded"] == []

    def test_skips_files_already_downloaded(self, config):
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})
        sdat_datahub.fetch_latest(config, client=client)

        again = sdat_datahub.fetch_latest(config, client=client)
        assert again["downloaded"] == []
        assert again["skipped"] == ["a.xml"]

    def test_force_redownloads_existing_files(self, config):
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})
        sdat_datahub.fetch_latest(config, client=client)

        again = sdat_datahub.fetch_latest(config, client=client, force=True)
        assert again["downloaded"] == ["a.xml"]

    def test_limit_keeps_the_newest_files(self, config):
        client = FakeFTP(
            {
                "old.xml": (SDAT_XML, "20260101120000"),
                "new.xml": (SDAT_XML, "20260808120000"),
            }
        )
        result = sdat_datahub.fetch_latest(config, client=client, limit=1)
        assert result["downloaded"] == ["new.xml"]

    def test_limit_zero_downloads_nothing(self, config):
        client = FakeFTP({"a.xml": (SDAT_XML, "20260808120000")})

        result = sdat_datahub.fetch_latest(config, client=client, limit=0)

        assert result["pending"] == []
        assert result["downloaded"] == []
        assert not (Path(config.local_dir) / "a.xml").exists()

    def test_since_filters_out_older_files(self, config):
        client = FakeFTP(
            {
                "old.xml": (SDAT_XML, "20260101120000"),
                "new.xml": (SDAT_XML, "20260808120000"),
            }
        )
        result = sdat_datahub.fetch_latest(
            config, client=client, since=datetime(2026, 8, 1, tzinfo=UTC)
        )
        assert result["downloaded"] == ["new.xml"]

    def test_dry_run_writes_nothing(self, config):
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})
        result = sdat_datahub.fetch_latest(config, client=client, dry_run=True)

        assert result["pending"] == ["a.xml"]
        assert result["downloaded"] == []
        assert not (sdat_datahub.Path(config.local_dir) / "a.xml").exists()

    def test_keeps_remote_files_by_default(self, config):
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})
        sdat_datahub.fetch_latest(config, client=client)
        assert client.deleted == []

    def test_deletes_remote_files_only_when_asked(self, config):
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})
        result = sdat_datahub.fetch_latest(config, client=client, delete_remote=True)

        assert client.deleted == ["a.xml"]
        assert result["deleted"] == ["a.xml"]

    def test_an_unverified_byte_count_keeps_the_remote_file(self, config, monkeypatch):
        """A download that appears successful but reports a byte count that
        contradicts the remote size must not be deleted: only the
        _transfer_is_complete guard in fetch_latest can catch this case."""
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})

        def lying_download(client, remote, target):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(SDAT_XML)
            return len(SDAT_XML) - 1  # claims one byte less than remote.size

        monkeypatch.setattr(sdat_datahub, "download_file", lying_download)

        result = sdat_datahub.fetch_latest(config, client=client, delete_remote=True)

        assert result["downloaded"] == ["a.xml"]
        assert result["deleted"] == []
        assert client.deleted == []
        assert "a.xml" in client.files

    def test_a_short_transfer_is_failed_for_both_delete_remote_false_and_true(
        self, config, caplog
    ):
        """A truncated download must be marked failed, target removed, never deleted."""
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})

        def short(command, callback, blocksize=8192):
            callback(SDAT_XML[:10])
            return "226 Transfer complete"

        client.retrbinary = short

        with caplog.at_level("WARNING", logger="sdat_datahub"):
            for delete_remote in (False, True):
                result = sdat_datahub.fetch_latest(
                    config, client=client, delete_remote=delete_remote
                )
                assert result["failed"] == ["a.xml"], f"delete_remote={delete_remote}"
                assert result["downloaded"] == [], f"delete_remote={delete_remote}"
                assert result["bytes"] == 0, f"delete_remote={delete_remote}"
                assert client.deleted == [], f"delete_remote={delete_remote}"
                target = sdat_datahub.Path(config.local_dir) / "a.xml"
                assert not target.exists(), f"delete_remote={delete_remote}"

        assert "unvollständig" in caplog.text

    def test_a_short_forced_retry_preserves_the_existing_complete_file(self, config):
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})
        target = Path(config.local_dir) / "a.xml"
        target.parent.mkdir(parents=True)
        target.write_bytes(SDAT_XML)

        def short(command, callback, blocksize=8192):
            callback(b"truncated")
            return "226 Transfer complete"

        client.retrbinary = short
        result = sdat_datahub.fetch_latest(config, client=client, force=True)

        assert result["failed"] == ["a.xml"]
        assert result["downloaded"] == []
        assert target.read_bytes() == SDAT_XML

    def test_a_transfer_without_a_verifiable_remote_size_is_failed(
        self, config, monkeypatch
    ):
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})
        remote = sdat_datahub.RemoteFile("a.xml", size=0)
        client.size = lambda path: (_ for _ in ()).throw(
            ftplib.error_perm("SIZE unavailable")
        )
        monkeypatch.setattr(
            sdat_datahub, "list_remote_files", lambda *args, **kwargs: [remote]
        )

        result = sdat_datahub.fetch_latest(config, client=client)

        target = Path(config.local_dir) / "a.xml"
        assert result["failed"] == ["a.xml"]
        assert result["downloaded"] == []
        assert not target.exists()

    def test_unknown_remote_size_never_marks_an_existing_file_complete(self):
        remote = sdat_datahub.RemoteFile("a.xml", size=0)

        assert sdat_datahub._already_downloaded(len(SDAT_XML), remote) is False

    def test_a_failing_remote_delete_keeps_the_verified_download(self, config):
        """When the Datahub refuses the delete, the local file stays put and
        the summary reports the download without claiming a deletion."""
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})

        def refusing_delete(name):
            raise ftplib.error_perm("550 Delete operation failed")

        client.delete = refusing_delete

        result = sdat_datahub.fetch_latest(config, client=client, delete_remote=True)

        assert result["downloaded"] == ["a.xml"]
        assert result["deleted"] == []
        assert "a.xml" in client.files
        target = Path(config.local_dir) / "a.xml"
        assert target.read_bytes() == SDAT_XML

    def test_an_owned_client_is_quit_after_a_successful_fetch(
        self, config, monkeypatch
    ):
        """Without an injected client, fetch_latest connects itself and must
        hand the connection back politely once the work is done."""
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})
        monkeypatch.setattr(sdat_datahub, "connect", lambda _config: client)

        result = sdat_datahub.fetch_latest(config)

        assert result["downloaded"] == ["a.xml"]
        assert client.quit_called is True
        assert client.close_called is False

    def test_an_owned_client_falls_back_to_close_when_quit_fails(
        self, config, monkeypatch
    ):
        """A refused QUIT must not strand the owned connection or mask the
        fetch result: close is the last-resort cleanup."""
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})

        def failing_quit():
            raise ftplib.error_temp("421 Service not available")

        client.quit = failing_quit
        monkeypatch.setattr(sdat_datahub, "connect", lambda _config: client)

        result = sdat_datahub.fetch_latest(config)

        assert result["downloaded"] == ["a.xml"]
        assert client.close_called is True

    def test_an_injected_client_remains_caller_owned(self, config):
        """A caller-supplied client is never closed by fetch_latest; its
        lifecycle stays with the caller."""
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})

        result = sdat_datahub.fetch_latest(config, client=client)

        assert result["downloaded"] == ["a.xml"]
        assert client.quit_called is False
        assert client.close_called is False

    def test_repr_and_connected_log_omit_user(self, config, monkeypatch, caplog):
        assert "leg-user" not in repr(config)

        class FakeFTP_TLS:
            def __init__(self, context):
                pass

            def connect(self, *, host, port, timeout):
                return self

            def auth(self):
                return self

            def login(self, *, user, passwd):
                return self

            def prot_p(self):
                return self

            def set_pasv(self, val):
                return self

            def quit(self):
                pass

        monkeypatch.setattr(sdat_datahub, "_SessionReusingFTP_TLS", FakeFTP_TLS)
        with caplog.at_level("INFO", logger="sdat_datahub"):
            sdat_datahub.connect(config)
        assert "leg-user" not in caplog.text
        assert "Verbunden mit" in caplog.text

    def test_connect_closes_client_when_session_setup_fails(self, config, monkeypatch):
        class FailingFTP:
            def __init__(self, context):
                self.closed = False

            def connect(self, *, host, port, timeout):
                return self

            def auth(self):
                raise ftplib.error_temp("TLS setup failed")

            def close(self):
                self.closed = True

        client = None

        def build_client(context):
            nonlocal client
            client = FailingFTP(context)
            return client

        monkeypatch.setattr(sdat_datahub, "_SessionReusingFTP_TLS", build_client)

        with pytest.raises(ftplib.error_temp, match="TLS setup failed"):
            sdat_datahub.connect(config)

        assert client is not None
        assert client.closed is True

    def test_a_failed_transfer_leaves_no_partial_file(self, config):
        client = FakeFTP({"a.xml": (SDAT_XML, "20260807120000")})

        def boom(command, callback, blocksize=8192):
            callback(b"<?xml")
            raise ftplib.error_temp("426 Transfer aborted")

        client.retrbinary = boom
        result = sdat_datahub.fetch_latest(config, client=client)

        assert result["downloaded"] == []
        assert result["failed"] == ["a.xml"]
        local = sdat_datahub.Path(config.local_dir)
        assert list(local.glob("*")) == []


# === Broken sessions ===


class TestSessionRecovery:
    """Ein abgerissener Transfer darf nur die eine Datei kosten.

    Stirbt ein RETR mittendrin, bleibt die Antwort auf dem Kontrollkanal
    ungelesen: ftplib liest danach fremde Antworten oder läuft in den halb
    geschlossenen TLS-Socket. Ohne neue Sitzung scheitert jede weitere Datei
    an einem Fehler, der nichts über sie aussagt.
    """

    def _outbox(self, count):
        return {
            f"{index:02d}.xml": (SDAT_XML, f"202608{index:02d}120000")
            for index in range(1, count + 1)
        }

    def test_a_dead_transfer_costs_one_file_not_the_rest(self, config, monkeypatch):
        """Nur die Datei, an der die Sitzung starb, darf als Fehler zählen."""
        outbox = self._outbox(4)
        sessions = []

        def connect_stub(_config):
            client = FakeFTP(outbox)
            original = client.retrbinary
            failed = {"done": False}

            def retrbinary(command, callback, blocksize=8192):
                # Die zweite Datei dieser Sitzung reisst den Kanal ab, danach
                # antwortet die Sitzung auf nichts mehr.
                if client.transfers >= 1 and not failed["done"]:
                    failed["done"] = True
                    client.dead = True
                if client.dead:
                    raise ftplib.error_temp("426 Data connection closed")
                client.transfers += 1
                return original(command, callback, blocksize)

            client.transfers = 0
            client.dead = False
            client.retrbinary = retrbinary
            sessions.append(client)
            return client

        monkeypatch.setattr(sdat_datahub, "connect", connect_stub)

        result = sdat_datahub.fetch_latest(config)

        # Jede Sitzung liefert eine Datei, dann wird neu verbunden.
        assert sorted(result["downloaded"]) == sorted(outbox)
        assert result["failed"] == []
        assert len(sessions) > 1

    def test_an_unreachable_datahub_stops_the_run_and_reports_every_open_file(
        self, config, monkeypatch, caplog
    ):
        """Ist der Datahub weg, wird nicht 38-mal vergeblich neu verbunden."""
        outbox = self._outbox(4)
        first = FakeFTP(outbox)

        def dead(command, callback, blocksize=8192):
            raise ftplib.error_temp("426 Data connection closed")

        first.retrbinary = dead
        connects = {"n": 0}

        def connect_stub(_config):
            connects["n"] += 1
            if connects["n"] == 1:
                return first
            raise OSError("Network is unreachable")

        monkeypatch.setattr(sdat_datahub, "connect", connect_stub)

        with caplog.at_level("ERROR"):
            result = sdat_datahub.fetch_latest(config)

        assert result["downloaded"] == []
        assert sorted(result["failed"]) == sorted(outbox)
        assert connects["n"] == 2, "nach einem toten Datahub wird nicht weiter gewählt"
        assert "Sitzung verloren" in caplog.text

    def test_invalid_ca_bundle_on_reconnect_remains_a_configuration_error(
        self, config, tmp_path, monkeypatch
    ):
        config.ca_bundle = str(tmp_path / "missing-ca.pem")
        first = FakeFTP(self._outbox(1))
        first.retrbinary = Mock(side_effect=ftplib.error_temp("426 Connection closed"))
        connect = sdat_datahub.connect
        sessions = iter([first])
        monkeypatch.setattr(
            sdat_datahub,
            "connect",
            lambda config: next(sessions, None) or connect(config),
        )
        open_control = Mock(side_effect=AssertionError("Unexpected FTP connection"))
        monkeypatch.setattr(ftplib.FTP_TLS, "connect", open_control)

        with pytest.raises(sdat_datahub.ConfigError, match="SWISSELDEX_FTPS_CA_BUNDLE"):
            sdat_datahub.fetch_latest(config)

        assert first.close_called
        open_control.assert_not_called()

    def test_a_retry_reopens_the_configured_remote_directory(self, config, monkeypatch):
        """Remote-Pfade sind relativ: die neue Sitzung muss zurück ins Outbox."""
        outbox = self._outbox(1)
        sessions = []

        def connect_stub(_config):
            client = FakeFTP(outbox)
            original = client.retrbinary

            def retrbinary(command, callback, blocksize=8192):
                if not sessions[0].dead:
                    sessions[0].dead = True
                    raise ftplib.error_temp("426 Data connection closed")
                return original(command, callback, blocksize)

            client.dead = False
            client.retrbinary = retrbinary
            sessions.append(client)
            return client

        monkeypatch.setattr(sdat_datahub, "connect", connect_stub)

        result = sdat_datahub.fetch_latest(config)

        assert result["downloaded"] == ["01.xml"]
        assert sessions[-1].cwd_calls == ["/outbox"]

    def test_an_injected_client_is_never_replaced(self, config, monkeypatch):
        """Eine fremde Sitzung gehört dem Aufrufer; sie wird nicht ersetzt."""
        client = FakeFTP(self._outbox(2))

        def dead(command, callback, blocksize=8192):
            raise ftplib.error_temp("426 Data connection closed")

        client.retrbinary = dead

        def forbidden(_config):
            raise AssertionError("fetch_latest darf hier nicht neu verbinden")

        monkeypatch.setattr(sdat_datahub, "connect", forbidden)

        result = sdat_datahub.fetch_latest(config, client=client)

        assert result["downloaded"] == []
        assert sorted(result["failed"]) == ["01.xml", "02.xml"]

    def test_a_failed_cwd_never_leaks_the_fresh_session(self, config, monkeypatch):
        """Scheitert das Zurückwechseln ins Outbox, darf die neue Sitzung nicht
        offen liegen bleiben: erreichen kann sie danach niemand mehr, aber auf
        dem Datahub belegt sie bis zum Server-Timeout einen Platz."""
        opened = []

        def connect_stub(_config):
            client = FakeFTP(self._outbox(1))

            def refuse_cwd(path):
                raise ftplib.error_perm("550 Failed to change directory")

            client.cwd = refuse_cwd
            opened.append(client)
            return client

        monkeypatch.setattr(sdat_datahub, "connect", connect_stub)
        dead = FakeFTP({})

        with pytest.raises(sdat_datahub.SessionLost, match="550"):
            sdat_datahub._reconnect(dead, config)

        assert len(opened) == 1
        assert opened[0].close_called is True

    def test_a_local_disk_error_never_drops_a_healthy_session(
        self, config, monkeypatch
    ):
        """Eine volle Platte ist kein Grund, eine gesunde Sitzung wegzuwerfen.

        Der Transfer ist durch und quittiert; nur das lokale Umbenennen
        scheitert. Neu zu verbinden macht die Datei nicht schreibbar und würde
        beim nächsten misslungenen Verbindungsversuch den Rest des Laufs
        kosten -- gemeldet als Datahub-Fehler, obwohl der Datahub liefert.
        """
        outbox = self._outbox(2)
        connects = {"n": 0}

        def connect_stub(_config):
            connects["n"] += 1
            return FakeFTP(outbox)

        def full_disk(src, dst):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(sdat_datahub, "connect", connect_stub)
        monkeypatch.setattr(sdat_datahub.os, "replace", full_disk)

        result = sdat_datahub.fetch_latest(config)

        assert result["downloaded"] == []
        assert sorted(result["failed"]) == ["01.xml", "02.xml"]
        assert connects["n"] == 1, "die Sitzung war gesund und bleibt bestehen"

    def test_an_unwritable_target_is_a_local_error_not_a_transfer_error(
        self, config, tmp_path
    ):
        """Schlägt schon das Öffnen fehl, ist kein FTP-Kommando abgesetzt."""
        client = FakeFTP(self._outbox(1))
        remote = sdat_datahub.RemoteFile(name="01.xml", size=len(SDAT_XML))
        target = tmp_path / "fehlt" / "01.xml"

        with pytest.raises(sdat_datahub.LocalStorageError):
            sdat_datahub.download_file(client, remote, target)

    def test_retries_are_configurable_and_never_negative(self):
        env = {
            "SWISSELDEX_FTPS_USER": "leg-user",
            "SWISSELDEX_FTPS_PASSWORD": "secret",
            "SWISSELDEX_FTPS_RETRIES": "-3",
        }
        assert sdat_datahub.load_config(env).retries == 0
        assert (
            sdat_datahub.load_config(env | {"SWISSELDEX_FTPS_RETRIES": "5"}).retries
            == 5
        )
        assert (
            sdat_datahub.load_config(
                {k: v for k, v in env.items() if k != "SWISSELDEX_FTPS_RETRIES"}
            ).retries
            == sdat_datahub.DEFAULT_RETRIES
        )


# === Repository contract ===


class TestDatahubContract:
    def test_env_example_documents_the_datahub_credentials(self):
        content = Path(PROJECT_ROOT, ".env.example").read_text(encoding="utf-8")
        for key in (
            "SWISSELDEX_FTPS_HOST",
            "SWISSELDEX_FTPS_USER",
            "SWISSELDEX_FTPS_PASSWORD",
            "SWISSELDEX_FTPS_REMOTE_DIR",
            "SWISSELDEX_SDAT_DIR",
        ):
            assert f"{key}=" in content, f"{key} fehlt in .env.example"

    def test_env_example_ships_no_real_datahub_password(self):
        content = Path(PROJECT_ROOT, ".env.example").read_text(encoding="utf-8")
        for line in content.splitlines():
            if line.startswith("SWISSELDEX_FTPS_PASSWORD="):
                assert line.strip() == "SWISSELDEX_FTPS_PASSWORD="

    def test_downloaded_sdat_files_stay_out_of_git(self):
        ignored = Path(PROJECT_ROOT, ".gitignore").read_text(encoding="utf-8")
        assert "/data/*" in ignored

    def test_manual_fetch_script_exists_and_is_executable(self):
        script = Path(PROJECT_ROOT, "scripts", "fetch_sdat.py")
        assert script.exists()
        assert os.access(script, os.X_OK)

    @pytest.mark.parametrize("setting", ["tls_opt_out", "missing_pem", "malformed_pem"])
    def test_cli_reports_invalid_tls_configuration(
        self, setting, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setenv("SWISSELDEX_FTPS_USER", "test-user")
        monkeypatch.setenv("SWISSELDEX_FTPS_PASSWORD", "test-password")
        monkeypatch.setenv("SWISSELDEX_FTPS_VERIFY_TLS", "true")
        monkeypatch.setenv("SWISSELDEX_FTPS_CA_BUNDLE", "")
        open_control = Mock(side_effect=AssertionError("Unexpected FTP connection"))
        monkeypatch.setattr(ftplib.FTP_TLS, "connect", open_control)
        if setting == "tls_opt_out":
            monkeypatch.setenv("SWISSELDEX_FTPS_VERIFY_TLS", "false")
            expected = (
                "Die TLS-Prüfung ist für den Datahub erforderlich. "
                "Entfernen Sie SWISSELDEX_FTPS_VERIFY_TLS. "
                "Verwenden Sie SWISSELDEX_FTPS_CA_BUNDLE für eine private CA."
            )
        else:
            bundle = tmp_path / "private-ca.pem"
            if setting == "malformed_pem":
                bundle.write_text("kein Zertifikat", encoding="utf-8")
            monkeypatch.setenv("SWISSELDEX_FTPS_CA_BUNDLE", str(bundle))
            expected = (
                "Prüfen Sie, ob die PEM-Datei für SWISSELDEX_FTPS_CA_BUNDLE "
                "existiert, lesbar ist und Zertifikate enthält."
            )

        script = Path(PROJECT_ROOT, "scripts", "fetch_sdat.py")
        namespace = runpy.run_path(str(script))

        assert namespace["main"](["--list"]) == 2
        assert capsys.readouterr().err == expected + "\n"
        open_control.assert_not_called()

    def test_since_days_zero_remains_an_explicit_filter(self, monkeypatch):
        script = Path(PROJECT_ROOT, "scripts", "fetch_sdat.py")
        namespace = runpy.run_path(str(script))
        captured = {}
        config = sdat_datahub.DatahubConfig(
            host="example.invalid",
            port=21,
            user="test",
            password="test",
            remote_dir="/outbox",
            local_dir="data/sdat",
        )

        monkeypatch.setattr(namespace["sdat_datahub"], "load_config", lambda: config)

        def fetch_latest(_config, **kwargs):
            captured.update(kwargs)
            return {
                "listed": 0,
                "pending": [],
                "downloaded": [],
                "skipped": [],
                "failed": [],
                "deleted": [],
                "bytes": 0,
            }

        monkeypatch.setattr(namespace["sdat_datahub"], "fetch_latest", fetch_latest)

        assert namespace["main"](["--since-days", "0", "--list"]) == 0
        assert captured["since"] is not None

    def test_since_days_rejects_negative_values(self):
        script = Path(PROJECT_ROOT, "scripts", "fetch_sdat.py")
        namespace = runpy.run_path(str(script))

        with pytest.raises(SystemExit):
            namespace["build_parser"]().parse_args(["--since-days", "-1"])

    def test_since_days_accepts_zero(self):
        script = Path(PROJECT_ROOT, "scripts", "fetch_sdat.py")
        namespace = runpy.run_path(str(script))

        args = namespace["build_parser"]().parse_args(["--since-days", "0"])

        assert args.since_days == 0

    def test_limit_rejects_negative_values(self):
        script = Path(PROJECT_ROOT, "scripts", "fetch_sdat.py")
        namespace = runpy.run_path(str(script))

        with pytest.raises(SystemExit):
            namespace["build_parser"]().parse_args(["--limit", "-1"])

    def test_limit_accepts_zero(self):
        script = Path(PROJECT_ROOT, "scripts", "fetch_sdat.py")
        namespace = runpy.run_path(str(script))

        args = namespace["build_parser"]().parse_args(["--limit", "0"])

        assert args.limit == 0
