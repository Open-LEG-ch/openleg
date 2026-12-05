# SPDX-License-Identifier: AGPL-3.0-or-later

import logging
import smtplib
import ssl
from unittest.mock import MagicMock

import pytest

import email_utils


def test_send_email_verifies_smtp_certificate_and_hostname(monkeypatch):
    monkeypatch.delenv("OPENLEG_SANDBOX_WORKER", raising=False)
    monkeypatch.setattr(email_utils, "EMAIL_ENABLED", True)
    smtp = MagicMock()
    monkeypatch.setattr(email_utils.smtplib, "SMTP", smtp)
    server = smtp.return_value.__enter__.return_value

    assert email_utils.send_email("recipient@example.ch", "Subject", "Body") is True

    server.starttls.assert_called_once()
    context = server.starttls.call_args.kwargs.get("context")
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def _smtp(monkeypatch):
    monkeypatch.delenv("OPENLEG_SANDBOX_WORKER", raising=False)
    monkeypatch.setattr(email_utils, "EMAIL_ENABLED", True)
    smtp = MagicMock()
    monkeypatch.setattr(email_utils.smtplib, "SMTP", smtp)
    return smtp.return_value.__enter__.return_value


def test_send_email_logs_in_only_after_starttls(monkeypatch):
    server = _smtp(monkeypatch)

    assert email_utils.send_email("recipient@example.ch", "Subject", "Body") is True

    names = [name for name, _args, _kwargs in server.method_calls]
    assert names == ["starttls", "login", "send_message"]


@pytest.mark.parametrize("private", [False, True])
def test_failed_starttls_stops_login_and_hides_the_reply(monkeypatch, caplog, private):
    server = _smtp(monkeypatch)
    server.starttls.side_effect = ssl.SSLCertVerificationError("reply-secret")

    with caplog.at_level(logging.ERROR, logger=email_utils.logger.name):
        sent = email_utils.send_email(
            "recipient@example.ch", "Subject", "Body", private=private
        )

    assert sent is False
    server.login.assert_not_called()
    server.send_message.assert_not_called()
    assert "reply-secret" not in caplog.text
    assert "SSLCertVerificationError" in caplog.text


def test_smtp_rejection_logs_status_without_reply_text(monkeypatch, caplog):
    server = _smtp(monkeypatch)
    server.login.side_effect = smtplib.SMTPAuthenticationError(535, b"user secret-pass")

    with caplog.at_level(logging.ERROR, logger=email_utils.logger.name):
        assert email_utils.send_email("recipient@example.ch", "S", "B") is False

    assert "secret-pass" not in caplog.text
    assert "SMTPAuthenticationError (535)" in caplog.text
