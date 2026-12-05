# SPDX-License-Identifier: AGPL-3.0-or-later
"""E66 party expectations and safe operator diagnostics."""

import os
import re

from i18n import gettext as _

CONFIG_INVALID = "config_invalid"
EIC_REJECTED = "eic_rejected"
NON_RETRYABLE = frozenset({CONFIG_INVALID, EIC_REJECTED})
_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-"


def valid_eic(value):
    """Validate the ENTSO-E EIC alphabet, length and weighted check character."""
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Z0-9-]{15}[A-Z0-9]", value) is not None
        and sum(
            _ALPHABET.index(char) * weight for weight, char in enumerate(value[::-1], 1)
        )
        % 37
        == 0
    )


def configured_receiver_eic(expected_receiver=None):
    """Return the valid configured receiver, or an empty value if unavailable."""
    if expected_receiver is None:
        expected_receiver = os.getenv("SDAT_E66_RECEIVER_EIC", "").strip()
    return expected_receiver if valid_eic(expected_receiver) else ""


def check_parties(territories, senders, sender, receiver, *, expected_receiver=None):
    """Return a stable status and reason for a delivery that cannot be admitted."""
    expected_receiver = configured_receiver_eic(expected_receiver)
    if not expected_receiver:
        return CONFIG_INVALID, "receiver_not_configured"
    if not territories:
        return CONFIG_INVALID, "territory_required"
    if any(not senders.get(territory) for territory in territories):
        return CONFIG_INVALID, "sender_not_configured"
    if any(sender not in senders[territory] for territory in territories):
        return EIC_REJECTED, "sender_mismatch"
    if receiver != expected_receiver:
        return EIC_REJECTED, "receiver_mismatch"
    return None


def message(reason):
    if reason == "receiver_not_configured":
        return _("Hinterlegen Sie einen gültigen Empfänger-EIC für den E66-Import.")
    if reason == "territory_required":
        return _("Geben Sie das Gebiet für den E66-Import an.")
    if reason == "sender_not_configured":
        return _("Hinterlegen Sie die erwarteten Absender-EICs für das Gebiet.")
    if reason == "sender_mismatch":
        return _(
            "Der Absender-EIC der E66-Datei stimmt nicht mit der Gebietskonfiguration überein."
        )
    if reason == "receiver_mismatch":
        return _(
            "Der Empfänger-EIC der E66-Datei stimmt nicht mit der Konfiguration überein."
        )
    return reason
