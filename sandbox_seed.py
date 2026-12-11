# SPDX-License-Identifier: AGPL-3.0-or-later
"""Versioned fictional village fixtures, used only inside disposable workers."""

import json
import tempfile
from pathlib import Path

from translation_markers import gettext_noop as _N

SEED_VERSION = "sonnwil/3"
PERSONAS = (
    ("sonnwil-resident", "Musterweg 1, Sonnwil", 4500, False),
    ("sonnwil-producer", "Musterweg 2, Sonnwil", 5000, True),
    ("sonnwil-founder", "Musterweg 3, Sonnwil", 6000, True),
    ("sonnwil-operator", "Musterweg 4, Sonnwil", 4000, False),
    ("sonnwil-private", "Musterweg 5, Sonnwil", 3000, False),
    ("sonnwil-neighbour", "Musterweg 6, Sonnwil", 4800, False),
)

ACCOUNTS = {
    "resident": {
        "name": "Lea Muster",
        "role": _N("Haushalt"),
        "scope": "Musterweg 1, Sonnwil",
        "building_id": "sonnwil-resident",
        "destination": "/dashboard",
        "scenario": _N("Energieprofil ändern"),
        "starting_state": _N("Sie sind als Haushalt am Musterweg 1 angemeldet."),
        "instructions": _N(
            "Ändern Sie den Jahresverbrauch im Energieprofil und speichern Sie."
        ),
        "expected": _N(
            "Nach dem Neuladen ist Ihr gespeicherter Jahresverbrauch weiterhin sichtbar."
        ),
    },
    "producer": {
        "name": "Noah Beispiel",
        "role": _N("Haushalt mit Solaranlage"),
        "scope": "Musterweg 2, Sonnwil",
        "building_id": "sonnwil-producer",
        "destination": "/dashboard",
        "scenario": _N("Verbrauch und Solaranlage ansehen"),
        "starting_state": _N("Ihr Haushalt am Musterweg 2 hat eine Solaranlage."),
        "instructions": _N("Ändern Sie Verbrauch oder PV-Leistung im Energieprofil."),
        "expected": _N("Die gespeicherten Angaben erscheinen nach dem Neuladen."),
    },
    "founder": {
        "name": "Mira Muster",
        "role": _N("LEG gründen"),
        "scope": "Musterweg 3, Sonnwil",
        "building_id": "sonnwil-founder",
        "destination": "/leg/community/create",
        "scenario": _N("Eine neue LEG gründen"),
        "starting_state": _N(
            "Sie haben ein bestätigtes Profil und noch keine eigene LEG."
        ),
        "instructions": _N(
            "Geben Sie Ihrer neuen LEG einen Namen und wählen Sie ein Verteilmodell."
        ),
        "expected": _N("Die neue LEG erscheint in Ihrem LEG-Dashboard."),
    },
    "administrator": {
        "name": "Robin Muster",
        "role": _N("LEG-Administration"),
        "scope": "LEG Sonnwil",
        "building_id": "sonnwil-neighbour",
        "destination": "/leg/dashboard?cid=sonnwil-operating-leg",
        "scenario": _N("Mitglieder und LEG-Einstellungen verwalten"),
        "starting_state": _N(
            "Die LEG Sonnwil ist aktiv. Sie verwalten die Gemeinschaft."
        ),
        "instructions": _N(
            "Ändern Sie die Regel für die gemeinsame Freigabe von Abrechnungen."
        ),
        "expected": _N("Die gewählte Freigaberegel bleibt nach dem Neuladen erhalten."),
    },
    "operator": {
        "name": "Sam Beispiel",
        "role": _N("Beschränkter LEG-Betrieb"),
        "scope": "LEG Sonnwil",
        "building_id": "sonnwil-operator",
        "destination": "/leg/dashboard?cid=sonnwil-operating-leg",
        "scenario": _N("Quartierakku erfassen"),
        "starting_state": _N(
            "Sie dürfen Abrechnungen vorbereiten. Die Administration bleibt einem anderen Konto vorbehalten."
        ),
        "instructions": _N(
            "Erfassen Sie einen Quartierakku mit Kapazität, Jahreskosten und Kostenanteilen."
        ),
        "expected": _N(
            "Der Quartierakku bleibt gespeichert. Die Freigaberegel können Sie mit diesem Konto nicht ändern."
        ),
    },
    "municipality": {
        "name": "Jules Beispiel",
        "role": _N("Gemeindeverwaltung"),
        "scope": "Sonnwil",
        "email": "sonnwil-municipality@example.org",
        "destination": "/gemeinde/dashboard",
        "scenario": _N("Interesse ansehen und Oberflächensprache ändern"),
        "starting_state": _N(
            "Sechs bestätigte Haushalte interessieren sich für eine LEG."
        ),
        "instructions": _N(
            "Wählen Sie eine andere Oberflächensprache und laden Sie das Dashboard neu."
        ),
        "expected": _N("Die Sprache bleibt bis zur nächsten Auswahl erhalten."),
    },
    "utility": {
        "name": "Kim Muster",
        "role": _N("Netzbetreiber"),
        "scope": "Sonnwil Energie (Simulation)",
        "email": "sonnwil-utility@example.org",
        "destination": "/utility/dashboard",
        "scenario": _N("E-Mail-Sprache und Zugang für Messdaten verwalten"),
        "starting_state": _N(
            "Ihr fiktiver Netzbetreiber ist aktiv und hat einen Zugang für Messdaten im Netzgebiet Sonnwil."
        ),
        "instructions": _N(
            "Ändern Sie die E-Mail-Sprache oder erneuern und widerrufen Sie den Zugang für Messdaten."
        ),
        "expected": _N(
            "Die gespeicherte E-Mail-Sprache und der Zugangsstatus bleiben beim Kontowechsel erhalten."
        ),
    },
}
for account in ACCOUNTS.values():
    if "building_id" in account:
        account["email"] = account["building_id"] + "@example.org"


FIXTURE_MANIFEST = {
    "version": SEED_VERSION,
    "personas": {
        "resident": "sonnwil-resident",
        "producer": "sonnwil-producer",
        "founder": "sonnwil-founder",
        "operator": "sonnwil-operator",
        "private_household": "sonnwil-private",
        "neighbour": "sonnwil-neighbour",
        "administrator": "sonnwil-neighbour",
        "municipality": "sonnwil-municipality",
        "utility": "sonnwil-utility",
    },
    "reserved_states": {
        "new_household": "unverified",
        "sonnwil-forming-leg": "collecting_interest",
        "sonnwil-operating-leg": "active",
        "billing_period": "2026-09",
        "billing_draft": "2026-08",
        "mail": "workspace-local",
        "webhooks": "workspace-local",
    },
    "available_scenarios": [
        "community-archive-private-restore",
        "invoice-question",
        "operator-api-signed-local-delivery",
        "household-telemetry",
        "resident-profile",
        "resident-onboarding",
        "neighbour-consent",
        "neighbour-contact",
        "profile-export-deletion",
        "access-email",
        "persona-switch",
        "role-scope",
        "community-create",
        "community-formation",
        "participant-signatures",
        "vnb-formation-response",
        "confirmed-operating-start",
        "dated-participant-join",
        "metering-intake",
        "metering-correction-withdrawal",
        "scheduled-metering-retry",
        "billing-immutable-invoices",
        "fictional-payment-reconciliation",
        "municipality-demand",
        "display-language",
        "utility-preferences",
        "utility-credentials",
    ],
}


def _seed_tenant(db):
    with db.get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(
            """INSERT INTO white_label_configs (territory, utility_name, config)
               VALUES ('zurich', 'Sonnwil Energie (Simulation)', %s)
               ON CONFLICT (territory) DO NOTHING""",
            (
                json.dumps(
                    {
                        "city_name": "Sonnwil",
                        "platform_name": "OpenLEG",
                        "ga4_id": "",
                        "seed_version": SEED_VERSION,
                    }
                ),
            ),
        )


def seed_village(db, directory):
    """Seed fictional accounts and metering assignments, then save registration proofs."""
    manifest = Path(directory) / "fixture.json"
    if manifest.exists():
        fixture = json.loads(manifest.read_text())
        if fixture["version"] != SEED_VERSION:
            raise RuntimeError("sandbox fixture version mismatch")
        identities = fixture.get("household_identities")
        if (
            not isinstance(identities, dict)
            or set(identities) != {identifier for identifier, *_ in PERSONAS}
            or any(
                not isinstance(proof, str) or not proof for proof in identities.values()
            )
        ):
            raise RuntimeError("sandbox fixture identity unavailable; reset required")
        _seed_tenant(db)
        return identities
    with db.get_connection() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT EXISTS (SELECT 1 FROM buildings) AS has_buildings")
        if cursor.fetchone()["has_buildings"]:
            raise RuntimeError("sandbox fixture identity unavailable; reset required")
    for index, (identifier, address, consumption, solar) in enumerate(PERSONAS, 1):
        if not db.save_building(
            identifier,
            identifier + "@example.org",
            {
                "address": address,
                "annual_consumption_kwh": consumption,
                "lat": 47.1 + index / 10000,
                "lon": 8.1 + index / 10000,
                "potential_pv_kwp": 8 if solar else None,
                "municipality_name": "Sonnwil (fiktiv)",
                "bfs_number": 999999,
                "plz": "0000",
                "canton": "ZH",
            },
            {
                "share_with_neighbors": identifier != "sonnwil-private",
                "share_with_utility": False,
            },
            city_id="zurich",
            verified=True,
            has_solar=solar,
        ):
            raise RuntimeError("fictional village seed failed")
    _seed_tenant(db)
    seed_accounts(db)
    from sandbox_metering_fixtures import configure_sender, seed_metering

    configure_sender(db)
    seed_metering(db, "2026-08")
    seed_billing_draft(db)
    # August evidence freezes its dated mapping; leave September ready for intake.
    seed_metering(db)
    identities = {
        identifier: db.get_building(identifier)["referral_code"]
        for identifier, *_ in PERSONAS
    }
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory, prefix=".fixture-", delete=False
    ) as output:
        json.dump({**FIXTURE_MANIFEST, "household_identities": identities}, output)
        pending = Path(output.name)
    pending.replace(manifest)
    return identities


def seed_accounts(db):
    """Use ordinary community memberships and staff accounts in this private copy."""
    with db.get_connection() as connection, connection.cursor() as cursor:
        for identifier, name, owner in (
            ("sonnwil-operating-leg", "LEG Sonnwil", "sonnwil-neighbour"),
            ("sonnwil-private-leg", "LEG Privat (Simulation)", "sonnwil-private"),
        ):
            cursor.execute(
                """INSERT INTO communities(community_id,name,admin_building_id,status)
                   VALUES (%s,%s,%s,'active')""",
                (identifier, name, owner),
            )
        for community, building, roles in (
            ("sonnwil-operating-leg", "sonnwil-neighbour", ["admin"]),
            ("sonnwil-operating-leg", "sonnwil-resident", []),
            ("sonnwil-operating-leg", "sonnwil-producer", []),
            (
                "sonnwil-operating-leg",
                "sonnwil-operator",
                ["metering", "billing_preparer"],
            ),
            ("sonnwil-private-leg", "sonnwil-private", ["admin"]),
        ):
            cursor.execute(
                """INSERT INTO community_members(community_id,building_id,role,access_roles,status,confirmed_at)
                   VALUES (%s,%s,%s,%s::jsonb,'confirmed',CURRENT_TIMESTAMP)""",
                (
                    community,
                    building,
                    "admin" if "admin" in roles else "member",
                    json.dumps(roles),
                ),
            )
    claim_id = db.submit_municipality_claim(
        999999,
        "Sonnwil",
        "sonnwil-municipality@example.org",
        kanton="ZH",
        dso_name="Sonnwil Energie (Simulation)",
        population=600,
        subdomain="zurich",
    )
    if (
        not claim_id
        or not db.review_municipality_claim(
            claim_id, approve=True, reviewed_by="sandbox_seed"
        )
        or not db.update_municipality_status(999999, "active")
    ):
        raise RuntimeError("fictional municipality seed failed")
    if not db.save_utility_client(
        "sonnwil-utility",
        "Sonnwil Energie (Simulation)",
        "sonnwil-utility@example.org",
        contact_name="Kim Muster",
        vnb_name="Sonnwil Energie (Simulation)",
        population=600,
        kanton="ZH",
        preferred_locale="de_CH",
    ) or not db.update_utility_client_status("sonnwil-utility", "active"):
        raise RuntimeError("fictional utility seed failed")
    # The persona can rotate and revoke this credential; its secret is discarded.
    import utility_intake

    _, key_id, secret_hash = utility_intake.new_token()
    db.create_utility_intake_credential(
        "sonnwil-utility",
        "zurich",
        db.UTILITY_INTAKE_CAPABILITIES,
        key_id=key_id,
        secret_hash=secret_hash,
        created_by="sandbox_seed",
    )


def seed_billing_draft(db):
    """Prepare August using fictional simulation tariffs and accepted E66 evidence."""
    import gzip
    from datetime import datetime

    import billing_runner
    import e66_evidence
    from sandbox_metering_fixtures import (
        COMMUNITY,
        TERRITORY,
        fixture,
        period_window,
    )

    period = "2026-08"
    evidence = gzip.decompress(fixture("valid", period))
    accepted = db.ingest_e66_calculated_values(
        TERRITORY, e66_evidence.parse_source(evidence), evidence
    )
    if accepted["status"] != "accepted":
        raise RuntimeError("fictional August billing source rejected")
    # Simulation values only, unrelated to any real tariff or payment account.
    tariff_id = db.save_billing_policy(
        COMMUNITY,
        {
            "effective_from": "2026-07-31",
            "internal_price_chf_per_kwh": "0.12",
            "grid_fee_chf_per_kwh": "0.08",
            "settlement_fee_chf_per_kwh": "0",
            "network_level": "same",
            "distribution_model": "einfach",
            "vat_mode": "none",
            "vat_rate_pct": "0",
            "payment_days": 30,
            "invoice_prefix": "SIMULATION",
            "delivery_method": "download",
        },
    )
    start, end, _ = period_window(period)
    # Bound the fictional historical policy before the draft snapshots it.
    # September still requires an explicitly authored policy.
    with db.get_connection() as connection, connection.cursor() as cursor:
        cursor.execute(
            "UPDATE billing_tariffs SET effective_to=%s WHERE id=%s",
            (end, tariff_id),
        )
    billing_runner.run_billing_period(
        COMMUNITY, datetime.fromisoformat(start), datetime.fromisoformat(end)
    )
