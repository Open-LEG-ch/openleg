# SPDX-License-Identifier: AGPL-3.0-or-later
"""Dashboard readiness verb."""

import json
import logging
import math
from datetime import UTC, date, datetime
from decimal import Decimal
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import psycopg2

import billing_approval
import billing_lifecycle
import billing_policy
import billing_workspace
import community_access
import community_archive
import database as db
import formation_documents
import formation_wizard
import member_invoices
import member_savings
import operator_actor
import payment_reconciliation
import quartierakku
import security_utils
import telemetry
import vnb_exchange
import vnb_process_directory
from email_localization import gettext
from i18n import format_date_label, format_period_label, localized_url, ngettext
from i18n import gettext as _
from locale_policy import resolve_locale
from money_display import InvalidMoneyAmount, finite_decimal, format_amount
from operator_errors import IdempotencyConflict
from store.formation import PRE_ACTIVATION_STATUSES
from translation_markers import gettext_noop as _N

logger = logging.getLogger(__name__)


def _telemetry_time_label(value):
    return (
        telemetry.timestamp(value)
        .astimezone(ZoneInfo("Europe/Zurich"))
        .strftime("%d.%m.%Y %H:%M:%S %Z (%z)")
        if value
        else None
    )


def telemetry_view(installations):
    """Present source timestamps in Swiss local time, preserving their UTC value."""
    for installation in installations:
        for sample in installation["samples"]:
            sample["observed_label"] = _telemetry_time_label(sample["observed_at"])
        for notice in installation.get("notices", []):
            notice["snoozed_label"] = _telemetry_time_label(notice["snoozed_until"])
    return installations


def shared_telemetry_view(summary):
    """Present coverage and source times with the same Swiss timezone labels."""
    telemetry_view(summary["sources"])
    summary["as_of_label"] = _telemetry_time_label(summary["as_of"])
    for group in summary["groups"]:
        for field in ("earliest_observed_at", "latest_observed_at"):
            group[field + "_label"] = _telemetry_time_label(group[field])
    return summary


_PROFILE_EXPORT_FIELDS = (
    "building_id",
    "email",
    "phone",
    "address",
    "lat",
    "lon",
    "plz",
    "building_type",
    "annual_consumption_kwh",
    "potential_pv_kwp",
    "registered_at",
    "verified",
    "verified_at",
    "user_type",
    "city_id",
    "share_with_neighbors",
    "share_with_utility",
    "updates_opt_in",
    "consent_version",
    "preferred_locale",
)


def leg_dashboard_location(community_id: str) -> str:
    """Build the dashboard redirect target with untrusted values encoded.

    urlencode keeps the location a relative /leg/dashboard path no matter
    what the caller passes (no protocol-relative //host, no fragments).
    """
    return "/leg/dashboard?" + urlencode({"cid": community_id})


def leg_workspace_location(community_id: str, page: str) -> str:
    return "/leg/community/" + quote(community_id, safe="") + "/" + page


def _formation_vnb_process(community_id: str) -> dict | None:
    """The linked VNB process for the formation view of LEG administrators.

    ``community_id`` comes from the membership check in ``leg_overview``; the
    linked entry follows from it, never from the request. A failed read hides
    the section instead of failing the workspace page.
    """
    try:
        linked = db.get_linked_vnb_process_facts(community_id)
    except psycopg2.Error:
        logger.warning("VNB process facts unavailable for the formation view")
        return None
    if linked is None:
        return {"linked": False, "vnb_name": None, "facts": []}
    by_kind = {fact["kind"]: fact for fact in linked["facts"]}
    return {
        "linked": True,
        "vnb_name": linked["vnb_name"],
        "facts": [
            {
                "label": vnb_process_directory.FACT_KINDS[kind].label,
                "value": vnb_process_directory.display_value(kind, fact["value"]),
                "value_is_msgid": bool(vnb_process_directory.FACT_KINDS[kind].choices),
                "observed_on": fact["observed_on"],
                "status": fact["verification_status"],
                "status_label": vnb_process_directory.VERIFICATION_STATUSES[
                    fact["verification_status"]
                ],
            }
            for kind in vnb_process_directory.FACT_KINDS
            if (fact := by_kind.get(kind))
        ],
    }


def leg_formation_page(community: dict | None) -> str:
    return (
        "formation" if community and community.get("status") == "active" else "overview"
    )


def readiness(building_id: str, *, city_id=None, app_base_url: str = "") -> dict:
    """Compute readiness view for one building.

    Returns a dict with user, readiness_score, checks, neighbor_count,
    referral_link and error. On missing / unknown building_id, user is None
    and error is set.
    """
    if not building_id:
        return {"error": _N("Kein Profil angegeben."), "user": None}

    user = db.get_building_for_dashboard(building_id)
    if not user:
        return {"error": _N("Profil nicht gefunden."), "user": None}

    score = 0
    checks = []
    if user.get("verified"):
        score += 25
        checks.append((_N("E-Mail bestätigt"), True))
    else:
        checks.append((_N("E-Mail bestätigt"), False))
    if user.get("annual_consumption_kwh"):
        score += 25
        checks.append((_N("Verbrauchsdaten hinterlegt"), True))
    else:
        checks.append((_N("Verbrauchsdaten hinterlegt"), False))
    if user.get("share_with_utility"):
        score += 25
        checks.append((_N("EVU-Einwilligung erteilt"), True))
    else:
        checks.append((_N("EVU-Einwilligung erteilt"), False))
    if user.get("share_with_neighbors"):
        score += 25
        checks.append((_N("Nachbar-Einwilligung erteilt"), True))
    else:
        checks.append((_N("Nachbar-Einwilligung erteilt"), False))

    neighbor_count = 0
    lat = user.get("lat")
    lon = user.get("lon")
    if lat is not None and lon is not None:
        neighbor_count = db.get_neighbor_count_near(
            float(lat), float(lon), city_id=city_id
        )

    referral_link = ""
    ref_code = db.get_referral_code(building_id)
    if ref_code:
        referral_link = localized_url(f"{app_base_url}/?ref={ref_code}")

    return {
        "user": user,
        "readiness_score": score,
        "checks": checks,
        "neighbor_count": neighbor_count,
        "neighbor_box_half_width_m": int(db.NEIGHBOR_BOX_HALF_WIDTH_KM * 1000),
        "referral_link": referral_link,
        "error": None,
    }


def _with_german_labels(community: dict) -> dict:
    """Return a shallow copy with German display labels for rendering."""
    labeled = dict(community)
    labeled["status_label"] = formation_wizard.FORMATION_STATUS_LABELS.get(
        labeled.get("status"), _N("Status wird geprüft")
    )
    labeled["distribution_model_label"] = (
        formation_wizard.DISTRIBUTION_MODEL_LABELS.get(
            labeled.get("distribution_model"),
            _N("Verteilmodell wird geprüft"),
        )
    )
    labeled_members = []
    for member in labeled.get("members") or []:
        labeled_member = dict(member)
        labeled_member["role_label"] = formation_wizard.MEMBER_ROLE_LABELS.get(
            labeled_member.get("role"), _N("Rolle wird geprüft")
        )
        labeled_member["status_label"] = formation_wizard.MEMBER_STATUS_LABELS.get(
            labeled_member.get("status"), _N("Status wird geprüft")
        )
        labeled_members.append(labeled_member)
    labeled["members"] = labeled_members
    return labeled


def _battery_view(config: dict, members: list) -> dict:
    """Display-ready battery block for the LEG dashboard."""
    addresses = {
        member["building_id"]: member.get("address") or member["building_id"]
        for member in members or []
    }
    shares = [
        {
            "building_id": building_id,
            "address": addresses.get(building_id, building_id),
            "share_display": f"{share} %",
            "cost_display": _money_display(
                quartierakku.cost_share_chf(config["annual_cost_chf"], share)
            ),
        }
        for building_id, share in sorted(config["shares"].items())
    ]
    return {
        "capacity_display": f"{config['capacity_kwh']} kWh",
        "annual_cost_display": _money_display(config["annual_cost_chf"]),
        "shares": shares,
    }


def _money_display(value) -> str:
    try:
        return format_amount(value)
    except InvalidMoneyAmount:
        return _N("Unlesbar")


def leg_overview(
    community_id: str, building_id: str, *, workspace_page: str | None = "overview"
) -> dict:
    """Operator view of one community, gated on membership.

    Same capability-URL model as the resident dashboard: the caller must
    present a building_id that is a member of the community. Non-members
    get the error view, never another community's data.
    """
    if not community_id or not building_id:
        return {"error": _N("Kein Zugriff."), "community": None}

    status = formation_wizard.get_community_status(community_id, building_id)
    if not status:
        return {"error": _N("LEG nicht gefunden."), "community": None}

    member = next(
        (m for m in status["members"] or [] if m["building_id"] == building_id),
        None,
    )
    if not member:
        return {"error": _N("Kein Zugriff."), "community": None}
    if member.get("status") == "invited":
        return {
            "error": None,
            "community": None,
            "invitation_id": community_id,
            "is_admin": False,
        }
    if member.get("status") != "confirmed":
        return {"error": _N("Kein Zugriff."), "community": None}

    if workspace_page is None:
        workspace_page = leg_formation_page(status)
    capabilities = community_access.capabilities_for(member)
    can_audit_billing = community_access.AUDIT_BILLING in capabilities
    if workspace_page == "settings" and not can_audit_billing:
        return {"error": _N("Kein Zugriff."), "community": None}

    needs_start_evidence = (
        workspace_page == "overview"
        and status["status"] == "dso_submitted"
        and community_access.is_administrator(member)
    )
    correspondence = (
        db.list_correspondence(community_id)
        if workspace_page == "correspondence" or needs_start_evidence
        else []
    )
    operating = status["status"] == "active"
    show_formation = (workspace_page == "overview" and not operating) or (
        workspace_page == "formation" and operating
    )
    vnb_exchange_available = db.is_db_available()
    if vnb_exchange_available:
        try:
            vnb_submissions = (
                db.list_vnb_submission_cases(
                    community_id, prioritize_attention=operating
                )
                if show_formation
                else []
            )
            vnb_mutations = (
                db.list_vnb_mutations(community_id, prioritize_attention=operating)
                if workspace_page == "members"
                else []
            )
        except db.VnbExchangeStoreError:
            vnb_exchange_available = False
            vnb_submissions = []
            vnb_mutations = []
    else:
        vnb_submissions = []
        vnb_mutations = []
    retry_case_id = _current_vnb_retry_case(status, building_id, vnb_submissions)
    battery_unavailable = False
    try:
        battery = db.get_battery(community_id)
    except db.BillingStoreError:
        battery = None
        battery_unavailable = True
    battery_view = None
    battery_form_values = {}
    if battery:
        try:
            battery = quartierakku.validate_battery_config(
                {**battery, "community_id": community_id}
            )
        except quartierakku.InvalidBatteryConfig:
            battery_view = {
                "capacity_display": _N("Unvollständig"),
                "annual_cost_display": _N("Unvollständig"),
                "shares": [],
                "invalid": True,
            }
        else:
            battery_view = _battery_view(battery, status["members"])
            battery_form_values = {
                "participant_id": battery["participant_id"],
                "capacity_kwh": str(battery["capacity_kwh"]),
                "annual_cost_chf": str(battery["annual_cost_chf"]),
                **{
                    f"share:{building_id}": str(share)
                    for building_id, share in battery["shares"].items()
                },
            }
    attention = (
        leg_workspace_attention(
            community_id,
            building_id,
            member,
            require_dual_control=bool(status.get("require_dual_control")),
            include_ledger=True,
        )
        if workspace_page == "overview" and operating
        else None
    )
    is_admin = community_access.is_administrator(member)
    return {
        "error": None,
        "community": _with_german_labels(status),
        "vnb_process": _formation_vnb_process(community_id)
        if show_formation and is_admin and vnb_exchange_available
        else None,
        "attention": attention,
        "agent_requests": _open_agent_requests(community_id)
        if workspace_page == "overview" and is_admin
        else [],
        "minimum_community_size": formation_wizard.FORMATION_CONFIG[
            "min_community_size"
        ],
        "viewer_building_id": building_id,
        "is_admin": is_admin,
        "can_start_formation": (
            status["status"] in PRE_ACTIVATION_STATUSES
            and status.get("activated_at") is None
            and status.get("formation_started_at") is None
        ),
        "can_manage_members": community_access.MANAGE_MEMBERS in capabilities,
        "can_manage_documents": community_access.MANAGE_DOCUMENTS in capabilities,
        "can_prepare_billing": community_access.PREPARE_BILLING in capabilities,
        "can_approve_billing": community_access.APPROVE_BILLING in capabilities,
        "can_audit_billing": can_audit_billing,
        "access_role_labels": community_access.ROLE_LABELS,
        "leg_documents": db.list_leg_documents(community_id) if show_formation else [],
        "correspondence": correspondence,
        "vnb_submissions": vnb_submissions,
        "vnb_retry_case_id": retry_case_id,
        "vnb_mutations": vnb_mutations,
        "vnb_exchange_available": vnb_exchange_available,
        "battery": battery_view,
        "battery_unavailable": battery_unavailable,
        "battery_form_values": battery_form_values,
    }


def _current_vnb_retry_case(status, building_id, submissions):
    if status["status"] != "signatures_pending":
        return None
    candidates = [
        case
        for case in submissions
        if case.get("is_latest_attempt")
        and case["state"] == "failed"
        and case.get("retryable")
        and case.get("next_action") == "retry"
    ]
    if not candidates:
        return None
    preview = vnb_exchange.formation_submission_preview(
        status["community_id"], building_id
    )
    if preview is None:
        return None
    contract_version = (preview.canonical_payload or {}).get("contract_version")
    return next(
        (
            case["case_id"]
            for case in candidates
            if case["payload_fingerprint"] == preview.payload_fingerprint
            and case["contract_version"] == contract_version
        ),
        None,
    )


def _community_member(community_id: str, building_id: str):
    status = formation_wizard.get_community_status(community_id, building_id)
    if not status:
        return None
    return next(
        (m for m in status["members"] or [] if m["building_id"] == building_id),
        None,
    )


def _is_confirmed_admin(member) -> bool:
    return bool(
        member and member.get("role") == "admin" and member.get("status") == "confirmed"
    )


def _require_confirmed_admin(community_id: str, building_id: str):
    """Return the member row for a confirmed community admin, else None."""
    member = _community_member(community_id, building_id)
    return member if _is_confirmed_admin(member) else None


def leg_export_archive(community_id: str, building_id: str) -> bytes | None:
    """Export one LEG only for its confirmed administrator."""
    if not _require_confirmed_admin(community_id, building_id):
        return None
    return community_archive.export_community_archive(community_id)


def leg_restore_archive(
    community_id: str, building_id: str, archive: bytes, *, dry_run: bool
) -> dict | None:
    """Validate or restore one LEG archive under confirmed-admin control."""
    if not _require_confirmed_admin(community_id, building_id):
        return None
    try:
        payload = json.loads(archive)
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = {}
    manifest = payload.get("manifest", {}) if isinstance(payload, dict) else {}
    if not isinstance(manifest, dict):
        manifest = {}
    if manifest.get("community_id") not in {None, community_id}:
        return {
            "valid": False,
            "errors": ["Archive belongs to another community"],
            "conflicts": [],
        }
    return community_archive.restore_community_archive(archive, dry_run=dry_run)


def _require_capability(community_id: str, building_id: str, capability: str):
    """Return a confirmed member when the central access policy permits it."""
    member = _community_member(community_id, building_id)
    return member if community_access.allows(member, capability) else None


_BILLING_STATUS_LABELS = {
    "measurements": _N("Messdaten"),
    "draft": _N("Entwurf"),
    "prepared": _N("Vorbereitet"),
    "approved": _N("Freigegeben"),
    "delivered": _N("Zugestellt"),
    "paid": _N("Bezahlt"),
    "cancelled": _N("Storniert"),
    "invalidated": _N("Entwurf ungültig"),
}
InvoiceLifecycleError = billing_lifecycle.InvoiceLifecycleError


_BILLING_PAGE_SIZE = 50


def _billing_period_stage(period, progress):
    if progress.get("all_cancelled"):
        return "cancelled"
    if period["status"] == "issued":
        if progress.get("all_paid"):
            return "paid"
        if progress.get("all_delivered"):
            return "delivered"
        return "approved"
    if period["status"] == "draft" and _has_human_preparer(period):
        return "prepared"
    return period["status"]


def _ledger_cells(row):
    return [
        f"{row['invoices']:,}".replace(",", "'") if row.get("invoices") else "",
        *(
            _("Unlesbar")
            if row.get(field + "_unreadable")
            else _display_statement_amount(row[field])
            if row.get(field) is not None
            else ""
            for field in ("amount", "paid", "open")
        ),
    ]


def _workspace_tasks(community_id, facts, today):
    tasks = []

    def add(key, section, title, action, path):
        tasks.append(
            {
                "section": section,
                "count": facts[key]["count"],
                "title": title,
                "action": action,
                "href": leg_workspace_location(community_id, path),
            }
        )

    if row := facts.get("overdue"):
        count = row["count"]
        if row["unreadable"]:
            title = ngettext(
                "Eine Rechnung ist überfällig und ihr Betrag ist unlesbar.",
                "%(num)d Rechnungen sind überfällig und ihr Gesamtbetrag ist unlesbar.",
                count,
            )
        else:
            title = ngettext(
                "Eine Rechnung über CHF %(amount)s ist überfällig.",
                "%(num)d Rechnungen über insgesamt CHF %(amount)s sind überfällig.",
                count,
                amount=_display_statement_amount(row["amount"]),
            )
        add(
            "overdue",
            "payments",
            title,
            _("Überfällige Rechnungen prüfen"),
            "payments?overdue=1#open-invoices",
        )

    if row := facts.get("approve"):
        period = format_period_label(billing_workspace.period_label(row["at"]))
        title = ngettext(
            "%(period)s wartet auf Ihre Freigabe.",
            "%(num)d Abrechnungsperioden warten auf Ihre Freigabe, zuerst %(period)s.",
            row["count"],
            period=period,
        )
        add(
            "approve",
            "billing",
            title,
            _("Rechnungen freigeben"),
            f"billing/period/{row['target']}",
        )

    if row := facts.get("review_delivery"):
        title = ngettext(
            "Eine Rechnungszustellung muss geprüft werden.",
            "%(num)d Rechnungszustellungen müssen geprüft werden.",
            row["count"],
        )
        add(
            "review_delivery",
            "invoices",
            title,
            _("Zustellung prüfen"),
            f"invoices/{row['target']}",
        )

    if row := facts.get("deliver"):
        title = ngettext(
            "Eine Rechnung wartet auf Zustellung.",
            "%(num)d Rechnungen warten auf Zustellung.",
            row["count"],
        )
        add(
            "deliver",
            "invoices",
            title,
            _("Zustellen"),
            f"invoices/{row['target']}",
        )

    if row := facts.get("questions"):
        if row["at"]:
            title = ngettext(
                "Eine Rechnungsfrage ist bis %(date)s zu beantworten.",
                "Von %(num)d offenen Rechnungsfragen ist die nächste bis %(date)s zu beantworten.",
                row["count"],
                date=format_date_label(row["at"]),
            )
        else:
            title = ngettext(
                "Eine Rechnungsfrage ist offen.",
                "%(num)d Rechnungsfragen sind offen.",
                row["count"],
            )

        add(
            "questions",
            "invoices",
            title,
            _("Rechnungsfragen prüfen"),
            f"invoices/{row['target']}#questions",
        )
        if (
            row["at"]
            and row["at"].astimezone(ZoneInfo(billing_workspace.PERIOD_TIMEZONE)).date()
            <= today
        ):
            tasks.insert(0, tasks.pop())

    if row := facts.get("bank"):
        title = ngettext(
            "Eine Bankbuchung wartet auf Zuordnung.",
            "%(num)d Bankbuchungen warten auf Zuordnung.",
            row["count"],
        )
        add(
            "bank",
            "payments",
            title,
            _("Zahlungsabgleich prüfen"),
            "payments?assignable=1#statement-assignments",
        )

    if row := facts.get("prepare"):
        period = format_period_label(billing_workspace.period_label(row["at"]))
        title = ngettext(
            "%(period)s wartet auf Ihre Vorbereitung.",
            "%(num)d Abrechnungsperioden warten auf Ihre Vorbereitung, zuerst %(period)s.",
            row["count"],
            period=period,
        )
        add(
            "prepare",
            "billing",
            title,
            _("Zur Freigabe vorbereiten"),
            f"billing/period/{row['target']}",
        )

    if row := facts.get("submission"):
        title = ngettext(
            "Eine Anmeldung beim Netzbetreiber ist fehlgeschlagen.",
            "%(num)d Anmeldungen beim Netzbetreiber sind fehlgeschlagen.",
            row["count"],
        )
        add(
            "submission",
            "formation",
            title,
            _("Anmeldung beim Netzbetreiber prüfen"),
            "formation#vnb-submissions-title",
        )

    if row := facts.get("mutation"):
        title = ngettext(
            "Eine Mitgliedermutation beim Netzbetreiber ist fehlgeschlagen.",
            "%(num)d Mitgliedermutationen beim Netzbetreiber sind fehlgeschlagen.",
            row["count"],
        )
        add(
            "mutation",
            "members",
            title,
            _("Mitgliedermutationen prüfen"),
            "members#vnb-mutations-title",
        )

    return tasks


def _open_agent_requests(community_id):
    """Agent requests an admin can still confirm, as overview links (#1066)."""
    if not db.is_db_available():
        return []
    try:
        rows = db.list_open_agent_confirmation_requests(community_id)
    except psycopg2.Error:
        logger.exception("Could not load agent confirmation requests")
        return []
    return [
        {
            "kind": row["kind"],
            "agent": (row.get("actor") or {}).get("agent_label"),
            "expires": format_date_label(row["expires_at"]),
            "href": f"/leg/community/{quote(community_id, safe='')}"
            f"/operator-api/confirmations/{quote(row['request_id'], safe='')}",
        }
        for row in rows
    ]


def _workspace_today() -> date:
    return datetime.now(ZoneInfo(billing_workspace.PERIOD_TIMEZONE)).date()


def leg_workspace_attention(
    community_id,
    building_id,
    member,
    *,
    require_dual_control,
    include_ledger=False,
):
    """Use the same role-scoped tasks for overview content and navigation."""
    today = _workspace_today()
    capabilities = community_access.capabilities_for(member)
    task_capabilities = {
        "can_prepare": community_access.PREPARE_BILLING in capabilities,
        "can_approve": community_access.APPROVE_BILLING in capabilities,
        "can_manage_documents": community_access.MANAGE_DOCUMENTS in capabilities,
        "can_manage_members": community_access.MANAGE_MEMBERS in capabilities,
    }
    facts = {}
    unavailable = False
    if any(task_capabilities.values()):
        if not db.is_db_available():
            unavailable = True
        else:
            try:
                facts = db.get_workspace_attention(
                    community_id,
                    building_id,
                    today,
                    require_dual_control=require_dual_control,
                    **task_capabilities,
                )
            except db.BillingStoreError:
                logger.exception("Could not load workspace tasks")
                unavailable = True
    tasks = _workspace_tasks(community_id, facts, today)
    counts: dict[str, int] = {}
    for task in tasks:
        section = task["section"]
        counts[section] = counts.get(section, 0) + task["count"]

    result: dict = {
        "counts": counts,
        "bank_assignment_count": (
            facts.get("bank", {}).get("count", 0)
            if task_capabilities["can_prepare"] and not unavailable
            else None
        ),
    }
    if not include_ledger:
        return result

    next_month = (
        date(today.year, today.month + 1, 1)
        if today.month < 12
        else date(today.year + 1, 1, 1)
    )
    if tasks:
        title = tasks[0]["title"]
    elif unavailable:
        title = _("Offene Aufgaben sind derzeit nicht verfügbar.")
    elif (payment := facts.get("next_payment")) and payment["at"].astimezone(
        ZoneInfo(billing_workspace.PERIOD_TIMEZONE)
    ).date() <= next_month:
        title = _(
            "Derzeit ist nichts offen, die nächste Zahlung ist am %(date)s fällig.",
            date=format_date_label(payment["at"]),
        )
    else:
        title = _(
            "Derzeit ist nichts offen, die nächste Abrechnungsperiode beginnt am %(date)s.",
            date=format_date_label(next_month),
        )

    result.update(
        title=title,
        tasks=tasks,
        tasks_unavailable=unavailable,
        year=today.year,
        ledger=None,
        ledger_unavailable=False,
    )
    if community_access.AUDIT_BILLING in capabilities:
        if not db.is_db_available():
            result["ledger_unavailable"] = True
        else:
            try:
                result["ledger"] = _workspace_ledger(community_id, today.year)
            except db.BillingStoreError:
                result["ledger_unavailable"] = True
    return result


def _workspace_ledger(community_id, year):
    summaries = db.get_community_billing_ledger(
        community_id, date(year, 1, 1), date(year + 1, 1, 1)
    )
    by_month = {row["month"]: row for row in summaries}
    rows = []
    for month in range(1, 13):
        period = date(year, month, 1)
        row = by_month.get(period, {})
        stage = _billing_period_stage(row, row) if row.get("status") else None
        rows.append(
            {
                "period": period.isoformat()[:7],
                "label": format_date_label(period, pattern="LLLL"),
                "cells": _ledger_cells(row),
                "state": _(_BILLING_STATUS_LABELS.get(stage, "")) if stage else "",
            }
        )
    return {
        "rows": rows,
        "total": _ledger_cells(by_month.get(None, {})),
        "empty": not any(row["state"] or row["cells"][0] for row in rows),
    }


def _has_human_preparer(period):
    return period.get("prepared_by") not in (None, "", "system")


def _billing_workspace_period(period: dict, progress: dict) -> dict:
    """Compact display row for one billing period in the workspace."""
    stage = _billing_period_stage(period, progress)
    return {
        "id": period["id"],
        "status": period["status"],
        "stage": stage,
        "status_label": _BILLING_STATUS_LABELS.get(stage, _N("Nicht angegeben")),
        "period_label": billing_workspace.period_label(period.get("period_start")),
    }


def leg_billing_period_detail(community_id, building_id, period_id, *, after=None):
    member = db.fetch_community_viewer_membership(community_id, building_id)
    capabilities = community_access.capabilities_for(member)
    if community_access.AUDIT_BILLING not in capabilities:
        return {"error": _N("Kein Zugriff.")}
    period = db.get_billing_period(period_id, community_id, include_line_items=False)
    if not period:
        return {"error": None, "period": None}

    flag_count = db.count_billing_period_veracity_flags(community_id, [period_id]).get(
        period_id
    )
    progress = (
        db.get_community_billing_progress(
            community_id, [period_id], include_timestamps=True
        ).get(period_id, {})
        if period["status"] == "issued"
        else {}
    )
    summary = _billing_workspace_period(period, progress)
    flags = billing_workspace.readiness_flags(period)
    summary.update(
        **flags,
        veracity_flag_count=flag_count,
        prepared_by=period.get("prepared_by"),
        approved_by=period.get("approved_by"),
        approvable=period["status"] == "draft"
        and flags["reconciled"]
        and flags["source_count"] > 0,
    )
    draft_items = (
        db.list_billing_draft_items(
            community_id, period_id, limit=_BILLING_PAGE_SIZE + 1, after=after
        )
        if period["status"] in ("draft", "invalidated")
        else []
    )
    draft_invoices = billing_workspace.draft_invoice_rows(draft_items)
    policy = period.get("billing_policy_snapshot")
    version = policy.get("tariff_id") if isinstance(policy, dict) else None
    stage = summary["stage"]
    closed_delivered_at = progress.get("closed_delivered_at")
    drafted_at = period.get("created_at")
    if drafted_at is not None and drafted_at.tzinfo is None:
        drafted_at = drafted_at.replace(tzinfo=UTC)
    can_approve = community_access.APPROVE_BILLING in capabilities
    preparer_allows_approval = (
        can_approve
        and summary["approvable"]
        and billing_approval.dual_control_allows_approval(
            community_id,
            period.get("prepared_by"),
            building_id,
            require_dual_control=member["require_dual_control"],
        )
    )
    return {
        "error": None,
        "community_id": community_id,
        "period": summary,
        "policy_version": version if type(version) is int and version > 0 else None,
        "draft_invoices": draft_invoices[:_BILLING_PAGE_SIZE],
        "draft_after": after,
        "next_draft_after": (
            draft_invoices[_BILLING_PAGE_SIZE - 1]["participant"]
            if len(draft_invoices) > _BILLING_PAGE_SIZE
            else None
        ),
        "steps": [
            {
                "key": key,
                "label": _BILLING_STATUS_LABELS[key],
                "complete": complete,
                "at": at,
            }
            for key, complete, at in (
                ("measurements", summary["source_count"] > 0, None),
                ("draft", stage != "measurements", drafted_at),
                ("prepared", _has_human_preparer(period), period.get("prepared_at")),
                (
                    "approved",
                    period["status"] == "issued",
                    period.get("approved_at") or progress.get("approved_at"),
                ),
                (
                    "delivered",
                    stage in ("delivered", "paid")
                    or (stage == "cancelled" and closed_delivered_at is not None),
                    closed_delivered_at
                    if stage == "cancelled"
                    else progress.get("delivered_at"),
                ),
                ("paid", stage == "paid", progress.get("paid_at")),
                ("cancelled", stage == "cancelled", progress.get("cancelled_at")),
            )
            if key != "cancelled" or complete
        ],
        "can_prepare_billing": community_access.PREPARE_BILLING in capabilities,
        "can_approve_billing": can_approve and preparer_allows_approval,
        "awaiting_billing_preparation": can_approve and not preparer_allows_approval,
    }


def _display_gross_chf(invoice: dict) -> tuple[str, bool]:
    """Show the stored gross, or an explicit unreadable marker; never 0.00.

    The operator approves and records payments against this list, so a row
    whose totals are missing, null, or malformed is marked "Unlesbar" and
    carries no invented amount. This mirrors the member display layer's
    fail-closed honesty without failing the whole workspace closed.
    """
    try:
        return format_amount(invoice.get("gross_chf")), False
    except InvalidMoneyAmount:
        return _N("Unlesbar"), True


_INVOICE_FILTERS = {
    "all": _N("Alle"),
    "open": _N("Offen"),
    "paid": _N("Bezahlt"),
    "cancelled": _N("Storniert"),
    "with-question": _N("Mit Frage"),
}
_INVOICE_FILTER_STATES = {
    "open": ("issued", "delivered"),
    "paid": ("paid",),
    "cancelled": ("cancelled", "corrected"),
}


def _describe_leg_invoice(row):
    invoice = billing_lifecycle.describe_invoice(row)
    invoice["display_gross_chf"], invoice["gross_unreadable"] = _display_gross_chf(row)
    if row.get("period_start"):
        invoice["period_label"] = billing_workspace.period_label(row["period_start"])
    return invoice


def _describe_leg_invoice_details(invoice, events, queries, invoices):
    policy_snapshot = invoice.get("policy_snapshot")
    delivery_method = (
        policy_snapshot.get("delivery_method")
        if isinstance(policy_snapshot, dict)
        else None
    )
    invoice["delivery_method_label"] = billing_policy.DELIVERY_METHOD_LABELS.get(
        delivery_method, _N("Nicht angegeben")
    )
    invoice["display_unit_price_rp"] = billing_policy.rate_rp_text(
        policy_snapshot.get("internal_price_chf_per_kwh")
        if isinstance(policy_snapshot, dict)
        else None
    )
    invoice["events"] = [
        {
            **event,
            "previous_status_label": billing_lifecycle.STATE_LABELS.get(
                event.get("previous_state"), event.get("previous_state")
            ),
            "new_status_label": billing_lifecycle.STATE_LABELS.get(
                event.get("new_state"), event.get("new_state")
            ),
        }
        for event in events
    ]
    invoice["correction_candidates"] = [
        {
            "id": candidate["id"],
            "invoice_number": candidate["invoice_number"],
        }
        for candidate in invoices
        if candidate["id"] != invoice["id"]
        and candidate.get("participant_id") == invoice.get("participant_id")
        and candidate["lifecycle_state"] == "issued"
        and candidate.get("corrects_invoice_id") is None
    ]
    invoice["queries"] = queries


_INVOICE_PAGE_SIZE = 50


def leg_invoice_list(community_id, building_id, *, state, search, page=1):
    if not _require_capability(
        community_id, building_id, community_access.AUDIT_BILLING
    ):
        return {"error_status": 403}
    if page < 1 or "\x00" in search:
        return {"error_status": 400}

    state = state if state in _INVOICE_FILTERS else "all"
    search = search.strip()
    rows = db.page_community_invoices(
        community_id,
        states=_INVOICE_FILTER_STATES.get(state, ()),
        with_question=state == "with-question",
        search=search,
        limit=_INVOICE_PAGE_SIZE + 1,
        offset=(page - 1) * _INVOICE_PAGE_SIZE,
    )
    if page > 1 and not rows:
        return {"error_status": 404}

    return {
        "error_status": None,
        "community_id": community_id,
        "invoices": [_describe_leg_invoice(row) for row in rows[:_INVOICE_PAGE_SIZE]],
        "has_invoices": bool(rows)
        or (
            (state != "all" or bool(search)) and db.has_community_invoices(community_id)
        ),
        "filters": _INVOICE_FILTERS,
        "state": state,
        "search": search,
        "invoice_page": page,
        "has_next": len(rows) > _INVOICE_PAGE_SIZE,
    }


def leg_invoice_detail(community_id, building_id, invoice_id):
    member = _require_capability(
        community_id, building_id, community_access.AUDIT_BILLING
    )
    if not member:
        return {"error": _N("Kein Zugriff.")}
    rows = db.list_community_invoices(community_id, invoice_id=invoice_id)
    if not rows:
        return {"error": None, "invoice": None}

    invoice = _describe_leg_invoice(rows[0])
    can_prepare = community_access.allows(member, community_access.PREPARE_BILLING)
    candidates = (
        db.list_community_invoices(community_id)
        if can_prepare and invoice["lifecycle_state"] == "cancelled"
        else []
    )
    _describe_leg_invoice_details(
        invoice,
        db.list_invoice_events(invoice_id, community_id),
        db.list_invoice_queries(invoice_id, community_id=community_id),
        candidates,
    )
    return {
        "error": None,
        "community_id": community_id,
        "invoice": invoice,
        "can_prepare_billing": can_prepare,
    }


_DASHBOARD_PAYMENT_KEY_PREFIX = "dashboard-payment-"
_PAYMENT_REFUSALS = {
    "debit": (
        _N("Das ist eine Belastung, keine Gutschrift."),
        _N("Gleichen Sie die Belastung separat mit der Bank ab."),
    ),
    "reversal": (
        _N("Die Bank hat die Zahlung zurückgebucht."),
        _N(
            "Prüfen Sie die ursprüngliche Zahlung und klären Sie die Rückbuchung mit der Bank."
        ),
    ),
    "currency": (
        _N("Die Währung ist nicht CHF."),
        _N("Klären Sie die Währung mit der zahlenden Person."),
    ),
    "missing_reference": (
        _N("Die Zahlung hat keine Referenz."),
        _N("Fordern Sie bei der Bank einen Kontoauszug mit Zahlungsreferenz an."),
    ),
    "split_payment": (
        _N("Der Betrag ist zu tief."),
        _N(
            "Teilzahlungen bleiben unverbucht. Klären Sie den offenen Betrag mit der zahlenden Person."
        ),
    ),
    "overpayment": (
        _N("Der Betrag ist zu hoch."),
        _N(
            "Überzahlungen bleiben unverbucht. Klären Sie den überschüssigen Betrag mit der zahlenden Person."
        ),
    ),
    "booking_status": (
        _N("Der Auszug weist keine definitive Buchung aus."),
        _N("Importieren Sie den definitiven Kontoauszug."),
    ),
    "amount_basis": (
        _N("Der Auszug belegt den Betrag für diesen Eintrag nicht eindeutig."),
        _N("Fordern Sie einen Kontoauszug mit Einzelbeträgen an."),
    ),
    "invoice_state": (
        _N("Die Rechnung ist aktuell nicht zur Zahlung offen."),
        _N(
            "Stellen Sie die Rechnung zuerst zu oder wählen Sie eine andere zugestellte Rechnung."
        ),
    ),
    "invalid_invoice_total": (
        _N("Die Rechnung hat keinen gültigen Gesamtbetrag."),
        _N("Prüfen Sie die Rechnung oder wählen Sie eine andere zugestellte Rechnung."),
    ),
}
_PAYMENT_TITLES = {
    "unmatched": _N("Die Referenz passt zu keiner Rechnung."),
    "ambiguous": _N("Die Referenz passt zu mehreren Rechnungen."),
    "mismatch": _N("Die Angaben zur Zahlung passen nicht zur Rechnung."),
    "matched": _N("Die Zahlung ist verbucht."),
}


def _display_statement_amount(amount):
    try:
        return f"{finite_decimal(amount):,.2f}".replace(",", "'")
    except InvalidMoneyAmount:
        return _N("Unlesbar")


def _billing_statement_entry(entry, invoices_by_id):
    decision = entry["match_decision"]
    reviewable = decision in payment_reconciliation.REVIEWABLE_DECISIONS
    refusal = (
        payment_reconciliation.payment_entry_refusal(entry) if reviewable else decision
    )
    heading, recovery = _PAYMENT_REFUSALS.get(refusal, (None, None))
    if not heading and entry.get("likely_duplicate_invoice_number"):
        heading = _(
            "Wahrscheinlich bereits auf Rechnung %(invoice)s gebucht.",
            invoice=entry["likely_duplicate_invoice_number"],
        )
    if decision == "matched" and entry["confirmation_replay_available"]:
        heading = _N("Zahlung zugeordnet")
    related_invoice = invoices_by_id.get(entry["invoice_id"])
    shortfall = None
    display_amount = _display_statement_amount(entry.get("amount"))
    if (
        decision == "split_payment"
        and related_invoice
        and not related_invoice["gross_unreadable"]
        and display_amount != _N("Unlesbar")
    ):
        shortfall = _display_statement_amount(
            finite_decimal(related_invoice["gross_chf"])
            - finite_decimal(entry["amount"])
        )
    return {
        **entry,
        "heading": heading
        or (
            _N("Mögliche Doppelzahlung.")
            if entry.get("duplicate_reason")
            else _PAYMENT_TITLES[decision]
        ),
        "recovery": recovery,
        "display_amount": display_amount,
        "related_invoice": related_invoice,
        "shortfall": shortfall,
        "can_assign": reviewable and refusal is None,
    }


def leg_billing_workspace_view(
    community_id: str,
    building_id: str,
    *,
    period_before: int | None = None,
) -> dict:
    """Capability-gated view model for the billing approval workspace."""
    member = _require_capability(
        community_id, building_id, community_access.AUDIT_BILLING
    )
    if not member:
        return {"error": _N("Kein Zugriff.")}
    periods = db.list_community_billing_periods(
        community_id, limit=_BILLING_PAGE_SIZE + 1, before=period_before
    )
    has_older_periods = len(periods) > _BILLING_PAGE_SIZE
    periods = periods[:_BILLING_PAGE_SIZE]
    progress = db.get_community_billing_progress(
        community_id,
        [period["id"] for period in periods if period["status"] == "issued"],
    )
    return {
        "error": None,
        "community_id": community_id,
        "periods": [
            _billing_workspace_period(period, progress.get(period["id"], {}))
            for period in periods
        ],
        "period_before": period_before,
        "next_period_before": periods[-1]["id"] if has_older_periods else None,
    }


def _describe_payment_invoice(row):
    amount = _display_statement_amount(row.get("gross_chf"))
    return {
        **row,
        "statement_amount": amount,
        "gross_unreadable": amount == _N("Unlesbar"),
    }


_STATEMENT_REVIEW_PAGE_SIZE = 200


def leg_payments_view(
    community_id: str,
    building_id: str,
    *,
    statement_before: int | None = None,
    invoice_before: int | None = None,
    statement_upload: str | None = None,
    review_invoice_id: int | None = None,
    overdue_only: bool = False,
    assignable_only: bool = False,
) -> dict:
    """Read a bounded payment workspace for a member with billing audit access."""
    member = _require_capability(
        community_id, building_id, community_access.AUDIT_BILLING
    )
    if not member:
        return {"error": _N("Kein Zugriff.")}

    can_prepare = community_access.allows(member, community_access.PREPARE_BILLING)
    assignable_only = assignable_only and not overdue_only
    statement_entries = (
        db.list_bank_statement_entries(
            community_id,
            limit=_STATEMENT_REVIEW_PAGE_SIZE + 1,
            reviewable=True,
            assignable_only=assignable_only,
            before=statement_before,
        )
        if not overdue_only
        else []
    )
    next_statement_before = (
        statement_entries[_STATEMENT_REVIEW_PAGE_SIZE - 1]["id"]
        if len(statement_entries) > _STATEMENT_REVIEW_PAGE_SIZE
        else None
    )
    statement_entries = statement_entries[:_STATEMENT_REVIEW_PAGE_SIZE]
    statement_history = (
        db.list_bank_statement_entries(
            community_id,
            reviewable=False,
            confirmation_key_prefix=_DASHBOARD_PAYMENT_KEY_PREFIX,
        )
        if statement_before is None and not (overdue_only or assignable_only)
        else []
    )
    invoice_ids = {
        entry["invoice_id"]
        for entry in statement_entries + statement_history
        if entry["invoice_id"] is not None
    }
    if can_prepare and not overdue_only and review_invoice_id is not None:
        invoice_ids.add(review_invoice_id)
    related_invoices = {
        row["id"]: _describe_payment_invoice(row)
        for row in db.list_community_invoice_payment_rows(
            community_id, list(invoice_ids)
        )
    }
    review_invoice = related_invoices.get(review_invoice_id)
    if review_invoice and (
        review_invoice["lifecycle_state"] != "delivered"
        or review_invoice["gross_unreadable"]
    ):
        review_invoice = None

    today = _workspace_today()
    open_invoice_rows = db.page_open_payment_invoices(
        community_id,
        limit=_BILLING_PAGE_SIZE + 1,
        before=invoice_before,
        overdue_before=today if overdue_only else None,
    )
    open_invoices = []
    for row in open_invoice_rows[:_BILLING_PAGE_SIZE]:
        invoice = _describe_payment_invoice(row)
        due_date = invoice["due_date"]
        invoice["overdue"] = due_date is not None and due_date < today
        invoice["due_today"] = due_date == today
        open_invoices.append(invoice)

    return {
        "error": None,
        "community_id": community_id,
        "statement_entries": [
            _billing_statement_entry(entry, related_invoices)
            for entry in statement_entries
        ],
        "statement_history": [
            _billing_statement_entry(entry, related_invoices)
            for entry in statement_history
        ],
        "statement_invoice_candidates": [
            invoice for invoice in open_invoices if not invoice["gross_unreadable"]
        ]
        if can_prepare and not overdue_only
        else [],
        "review_invoice": review_invoice,
        "statement_before": statement_before,
        "next_statement_before": next_statement_before,
        "statement_upload": statement_upload,
        "statement_summary": db.get_bank_statement_summary(
            community_id, statement_upload, building_id
        ),
        "open_invoices": open_invoices,
        "overdue_only": overdue_only,
        "assignable_only": assignable_only,
        "invoice_before": invoice_before,
        "next_invoice_before": (
            open_invoices[-1]["id"]
            if len(open_invoice_rows) > _BILLING_PAGE_SIZE
            else None
        ),
        "can_prepare_billing": can_prepare,
        "can_import_bank_statement": _is_confirmed_admin(member),
    }


def leg_import_bank_statement(
    community_id, building_id, source_name, content, *, upload_id
):
    """Import a statement only for a confirmed administrator of the LEG."""
    if not _require_confirmed_admin(community_id, building_id):
        return {"error": _N("Kein Zugriff.")}
    result = payment_reconciliation.import_statement(
        community_id, building_id, source_name, content, db, upload_id=upload_id
    )
    return {"error": None, **result}


def _payment_review_row(row):
    bank_reference = next(iter(row["bank_references"]), "")
    return {
        **row,
        "review_reference": row["payment_reference"] or bank_reference,
        "display_amount": _display_statement_amount(row["amount"]),
    }


def leg_payment_duplicate_review(community_id, entry_id):
    duplicate = db.read_payment_duplicate_review(community_id, entry_id)
    if duplicate is None:
        return {"error": _N("Prüfen Sie die Buchung erneut.")}
    return {
        "error": _N("Mögliche Doppelzahlung."),
        "reviewed_duplicates": duplicate.review,
        "candidate": _payment_review_row(duplicate.entry),
        "matches": [_payment_review_row(row) for row in duplicate.matches],
    }


def leg_assign_bank_payment(
    community_id,
    building_id,
    entry_id,
    invoice_id,
    confirmed,
    *,
    reviewed_duplicates=None,
):
    """Submit a signed-in billing preparer's reviewed payment."""
    if not _require_capability(
        community_id, building_id, community_access.PREPARE_BILLING
    ):
        return {"error_status": 403}
    if not confirmed:
        return {
            "error_status": 400,
            "error": _N(
                "Bestätigen Sie die Prüfung mit dem Kontrollkästchen und senden Sie die Zuordnung erneut."
            ),
        }
    if not invoice_id or invoice_id < 1:
        return {
            "error_status": 400,
            "error": _N(
                "Die Rechnungsauswahl fehlt oder ist ungültig. Wählen Sie eine zugestellte Rechnung."
            ),
        }
    try:
        # A dashboard session belongs to a building and has no API client.
        with operator_actor.acting_as({"id": None, "actor_kind": "human"}):
            result = db.confirm_operator_payment_match(
                entry_id,
                invoice_id,
                community_id,
                building_id,
                f"{_DASHBOARD_PAYMENT_KEY_PREFIX}{entry_id}",
                reviewed_duplicates=reviewed_duplicates,
                person_review=True,
            )
    except payment_reconciliation.BankPaymentDuplicate:
        return {
            "error_status": 409,
            "error": _N("Mögliche Doppelzahlung."),
            "duplicate_review_required": True,
        }
    except payment_reconciliation.PaymentMatchRefused as exc:
        error, recovery = _PAYMENT_REFUSALS[exc.detail]
        return {"error_status": 409, "error": error, "recovery": recovery}
    except InvoiceLifecycleError as exc:
        return {
            "error_status": 409,
            "error": str(exc),
            "recovery": _N(
                "Prüfen Sie den Kontoauszug oder wählen Sie eine andere zugestellte Rechnung dieser LEG."
            ),
        }
    except IdempotencyConflict:
        result = None
    if not result:
        return {
            "error_status": 409,
            "error": _N(
                "Dieser Eintrag ist nicht mehr zur Zuordnung verfügbar. Prüfen Sie den aktuellen Zahlungsabgleich unten."
            ),
        }
    return {"error_status": None}


def leg_deliver_invoice(
    community_id, building_id, invoice_id, *, send_email, invoice_url
):
    """Reserve and complete one idempotent portal or email delivery."""
    if not _require_capability(
        community_id, building_id, community_access.PREPARE_BILLING
    ):
        return {"error": "Kein Zugriff."}
    delivery = db.prepare_invoice_delivery(invoice_id, community_id, building_id)
    if delivery.get("already_delivered"):
        return {"error": None, **delivery}
    if delivery.get("confirmation_required"):
        return {"error": None, **delivery}
    if delivery["delivery_method"] == "email":
        recipient = delivery.get("recipient_email")
        locale = resolve_locale(delivery.get("recipient_locale"))
        sent = bool(
            recipient
            and send_email(
                recipient,
                gettext(
                    "Ihre Rechnung %(invoice_number)s",
                    invoice_number=delivery["invoice_number"],
                    locale=locale,
                ),
                gettext(
                    "Ihre neue LEG-Rechnung ist im geschützten OpenLEG-Dashboard "
                    "verfügbar: %(invoice_url)s",
                    invoice_url=localized_url(invoice_url, locale),
                    locale=locale,
                ),
            )
        )
        if not sent:
            error = "E-Mail-Versand fehlgeschlagen"
            db.fail_invoice_delivery(invoice_id, community_id, building_id, error)
            return {
                "error": _N("Die Rechnung konnte nicht per E-Mail zugestellt werden.")
            }
    completed = db.complete_invoice_delivery(invoice_id, community_id, building_id)
    return {"error": None, **completed}


def leg_confirm_invoice_delivery(community_id, building_id, invoice_id):
    """Let an admin resolve an uncertain send without repeating the email."""
    if not _require_capability(
        community_id, building_id, community_access.PREPARE_BILLING
    ):
        return {"error": _N("Kein Zugriff.")}
    confirmed = db.confirm_invoice_delivery(invoice_id, community_id, building_id)
    return {"error": None, **confirmed}


def leg_record_invoice_payment(
    community_id, building_id, invoice_id, paid_date, reference
):
    if not _require_capability(
        community_id, building_id, community_access.PREPARE_BILLING
    ):
        return {"error": _N("Kein Zugriff.")}
    try:
        parsed_date = date.fromisoformat(paid_date)
    except (TypeError, ValueError):
        raise InvoiceLifecycleError(
            _N("Ein gültiges Zahlungsdatum ist erforderlich.")
        ) from None
    db.record_invoice_payment(
        invoice_id, community_id, building_id, parsed_date, reference
    )
    return {"error": None}


def leg_cancel_invoice(community_id, building_id, invoice_id, reason):
    if not _require_capability(
        community_id, building_id, community_access.PREPARE_BILLING
    ):
        return {"error": _N("Kein Zugriff.")}
    db.cancel_invoice(invoice_id, community_id, building_id, reason)
    return {"error": None}


def leg_correct_invoice(
    community_id, building_id, invoice_id, corrected_invoice_id, reason
):
    if not _require_capability(
        community_id, building_id, community_access.PREPARE_BILLING
    ):
        return {"error": _N("Kein Zugriff.")}
    try:
        corrected_id = int(corrected_invoice_id)
    except (TypeError, ValueError):
        raise InvoiceLifecycleError(
            _N("Eine gültige Ersatzrechnung ist erforderlich.")
        ) from None
    db.correct_invoice(invoice_id, corrected_id, community_id, building_id, reason)
    return {"error": None}


DUAL_CONTROL_APPROVAL_MESSAGE = _N(
    "Vorbereitung und Freigabe müssen durch verschiedene Personen erfolgen."
)


def leg_approve_billing_period(
    community_id: str, building_id: str, period_id: int
) -> dict:
    """Issue invoices for one reconciled draft; only the confirmed admin may."""
    if not _require_capability(
        community_id, building_id, community_access.APPROVE_BILLING
    ):
        return {"error": _N("Kein Zugriff."), "invoices": []}
    status = formation_wizard.get_community_status(community_id, building_id) or {}
    if status.get("require_dual_control"):
        period = db.get_billing_period(
            period_id, community_id, include_line_items=False
        )
        if not period:
            return {
                "error": _N(
                    "Abrechnungsperiode nicht gefunden oder nicht mehr im Entwurf."
                ),
                "error_status": 404,
                "invoices": [],
            }
        if not billing_approval.dual_control_allows_approval(
            community_id,
            period.get("prepared_by"),
            building_id,
            require_dual_control=period.get("status") == "draft",
        ):
            return {
                "error": DUAL_CONTROL_APPROVAL_MESSAGE,
                "dual_control_denied": True,
                "invoices": [],
            }
    invoices = billing_approval.approve_billing_period(
        period_id,
        community_id,
        approver_id=building_id,
        require_approver_capability=True,
    )
    return {"error": None, "invoices": invoices}


def leg_prepare_billing_period(
    community_id: str, building_id: str, period_id: int
) -> dict:
    """Record the confirmed human who submits a draft for approval."""
    if not _require_capability(
        community_id, building_id, community_access.PREPARE_BILLING
    ):
        return {"error": _N("Kein Zugriff."), "error_status": 403}
    try:
        recorded = db.record_billing_period_preparer(
            period_id, community_id, building_id
        )
        if not recorded and not db.get_billing_period(
            period_id, community_id, include_line_items=False
        ):
            return {
                "error": _N(
                    "Abrechnungsperiode nicht gefunden oder nicht mehr im Entwurf."
                ),
                "error_status": 404,
            }
    except db.BillingStoreError:
        return {
            "error": _N("Abrechnung vorübergehend nicht verfügbar."),
            "error_status": 503,
        }
    if not recorded:
        return {
            "error": _N(
                "Abrechnungsperiode nicht gefunden oder nicht mehr im Entwurf."
            ),
            "error_status": 409,
        }
    return {"error": None}


def leg_billing_policy_location(community_id: str) -> str:
    """Build the billing policy path; quote keeps it a relative path."""
    return leg_workspace_location(community_id, "billing-policy")


def _internal_price_band(community_id: str, building_id: str) -> dict | None:
    """ElCom-based band for the internal price; None without usable data.

    Advisory only: the ceiling is the utility's H4 total price minus the
    settlement fee of the newest policy version, the floor is the feed-in
    default the kalkulator documents. Missing data hides the suggestion
    instead of guessing.
    """
    try:
        building = db.get_building(building_id)
        bfs = building.get("bfs_number") if building else None
        if not isinstance(bfs, int) or bfs <= 0:
            return None
        tariffs = db.get_elcom_tariffs(bfs)
        if not tariffs:
            return None
        year = tariffs[0].get("year")
        h4 = next(
            (
                tariff
                for tariff in tariffs
                if tariff.get("year") == year
                and str(tariff.get("category") or "").startswith("H4")
                and tariff.get("total_rp_kwh") is not None
            ),
            None,
        )
        if not h4:
            return None
        versions = db.list_billing_policies(community_id)
        settlement_fee_rp = (
            Decimal(str(versions[0]["settlement_fee_chf_per_kwh"])) * 100
            if versions and versions[0].get("settlement_fee_chf_per_kwh") is not None
            else None
        )
        band = billing_policy.suggest_price_band(
            grid_total_rp=h4.get("total_rp_kwh"),
            settlement_fee_rp=settlement_fee_rp,
            feed_in_floor_rp=formation_wizard.DEFAULT_GRID_SELL_PRICE_RP,
        )
        if band:
            band["year"] = year
        return band
    except db.BillingStoreError:
        raise
    except Exception:
        logger.exception("Internal price band suggestion failed")
        return None


def leg_billing_policy_view(community_id: str, building_id: str, **extra) -> dict:
    """Admin-gated view model for the versioned billing policy page."""
    if not _require_capability(
        community_id, building_id, community_access.PREPARE_BILLING
    ):
        return {"error": _N("Kein Zugriff.")}
    versions = db.list_billing_policies(community_id)
    view = {
        "error": None,
        "community_id": community_id,
        "policy_versions": [
            billing_policy.describe_version(version) for version in versions
        ],
        "policy_disclaimer": billing_policy.POLICY_DISCLAIMER,
        "price_band": _internal_price_band(community_id, building_id),
        "policy_labels": {
            "network_level": billing_policy.NETWORK_LEVEL_LABELS,
            "distribution_model": billing_policy.DISTRIBUTION_MODEL_LABELS,
            "vat_mode": billing_policy.VAT_MODE_LABELS,
            "delivery_method": billing_policy.DELIVERY_METHOD_LABELS,
        },
        "form_errors": {},
        "form_values": {},
        "policy_saved": False,
    }
    view.update(extra)
    return view


def leg_save_battery(community_id: str, building_id: str, form) -> dict:
    """Record or update the Quartierakku; only billing preparation may write."""
    if not _require_capability(
        community_id, building_id, community_access.PREPARE_BILLING
    ):
        return {"error": _N("Kein Zugriff."), "errors": {}}
    status = formation_wizard.get_community_status(community_id, building_id)
    if not status:
        return {"error": _N("LEG nicht gefunden."), "errors": {}}
    member_ids = [
        member["building_id"]
        for member in status["members"] or []
        if member.get("status") == "confirmed"
    ]
    result = quartierakku.validate_battery_form(form, member_ids)
    if result["errors"]:
        return {"error": None, "errors": result["errors"]}
    db.save_battery(community_id, result["battery"])
    return {"error": None, "errors": {}}


def leg_save_billing_policy(community_id: str, building_id: str, form) -> dict:
    """Validate and persist one new policy version; only the admin may write."""
    if not _require_capability(
        community_id, building_id, community_access.PREPARE_BILLING
    ):
        return {"error": _N("Kein Zugriff."), "errors": {}}
    result = billing_policy.validate_policy_form(form)
    if result["errors"]:
        return {"error": None, "errors": result["errors"]}
    try:
        db.save_billing_policy(community_id, result["policy"])
    except db.BillingPolicyConflict:
        return {
            "error": None,
            "errors": {
                "effective_from": (
                    _N("Für dieses Gültig-ab-Datum existiert bereits eine Version.")
                )
            },
        }
    return {"error": None, "errors": {}}


MemberInvoiceDataError = member_invoices.MemberInvoiceDataError


def member_invoices_view(building_id: str) -> dict:
    """Own issued invoices only, newest first. Thin seam over member_invoices."""
    return member_invoices.list_view(building_id)


def member_invoice_detail(invoice_id: int, building_id: str) -> dict | None:
    """One own issued invoice, or None for a missing or another member's id."""
    invoice = member_invoices.detail_view(invoice_id, building_id)
    if invoice:
        invoice["queries"] = db.list_invoice_queries(
            invoice_id, participant_id=building_id
        )
    return invoice


def member_open_invoice_query(
    invoice_id: int,
    building_id: str,
    category: str,
    message: str,
    attachment_filename: str = "",
    attachment_data: bytes | None = None,
) -> dict:
    """Open a question against the caller's own immutable invoice."""
    try:
        query_id = db.open_invoice_query(
            invoice_id,
            building_id,
            category,
            message,
            attachment_filename,
            attachment_data,
        )
    except ValueError as exc:
        return {"error": str(exc), "query_id": None}
    if not query_id:
        return {"error": _N("Rechnung nicht gefunden."), "query_id": None}
    return {"error": None, "query_id": query_id}


def member_reply_invoice_query(query_id: int, building_id: str, message: str) -> dict:
    """Append a member reply only inside that member's case scope."""
    try:
        changed = db.add_invoice_query_message(
            query_id, building_id, message, participant_id=building_id
        )
    except ValueError as exc:
        return {"error": str(exc)}
    return {"error": None if changed else _N("Kein Zugriff.")}


def operator_update_invoice_query(
    community_id: str,
    building_id: str,
    query_id: int,
    *,
    message: str = "",
    status: str = "",
) -> dict:
    """Reply to or transition a case through billing-preparer authority."""
    if not _require_capability(
        community_id, building_id, community_access.PREPARE_BILLING
    ):
        return {"error": _N("Kein Zugriff."), "error_status": 403}
    if not (message or "").strip() and not (status or "").strip():
        return {
            "error": _N("Antwort oder Status ist erforderlich."),
            "error_status": 400,
        }
    invoice_id = db.invoice_id_for_query(query_id, community_id)
    if invoice_id is None:
        return {"error": _N("Rechnung nicht gefunden."), "error_status": 404}
    try:
        if not db.update_invoice_query(
            query_id,
            community_id,
            building_id,
            message=message,
            target_status=status,
        ):
            return {"error": _N("Rechnung nicht gefunden."), "error_status": 404}
    except ValueError as exc:
        return {"error": str(exc), "error_status": 400}
    return {"error": None, "invoice_id": invoice_id}


def member_invoice_pdf_bytes(invoice: dict) -> bytes:
    """Render the exact detail view dict as a printable PDF."""
    return member_invoices.render_pdf(invoice)


MemberSavingsDataError = member_savings.MemberSavingsDataError


def member_invoice_savings_view(invoice_id: int, building_id: str) -> dict | None:
    """Realized savings behind one own invoice, from metered E66 readings.

    Thin seam over member_savings. Returns None for a missing or another
    member's invoice id; raises MemberSavingsDataError when the stored
    billing or metering data cannot be shown honestly.
    """
    return member_savings.invoice_savings_view(invoice_id, building_id)


def leg_create(name: str, building_id: str, distribution_model: str) -> dict:
    """Create a community with building_id as admin."""
    name = (name or "").strip()
    if not name or not building_id:
        return {"error": _N("Name und Profil sind erforderlich."), "community_id": None}
    if distribution_model not in ("simple", "proportional", "custom"):
        distribution_model = "simple"
    created = formation_wizard.create_community(name, building_id, distribution_model)
    if not created:
        return {
            "error": _N("LEG konnte nicht erstellt werden."),
            "community_id": None,
        }
    return {"error": None, "community_id": created["community_id"]}


def leg_invite(community_id: str, building_id: str, invite_building_id: str) -> dict:
    """Invite a building; only the community admin may invite."""
    if not _require_capability(
        community_id, building_id, community_access.MANAGE_MEMBERS
    ):
        return {"error": _N("Nur die Administration kann einladen.")}
    if not invite_building_id:
        return {"error": _N("Kein Profil zum Einladen angegeben.")}
    ok = formation_wizard.invite_member(community_id, invite_building_id, building_id)
    if not ok:
        return {"error": _N("Einladung nicht möglich (bereits Mitglied?).")}
    return {"error": None}


def leg_invite_by_email(community_id: str, building_id: str, invite_email: str) -> dict:
    """Invite a known profile by email without exposing profile identifiers.

    A valid address always gets the same response. This prevents the operator
    dashboard from becoming an email-enumeration surface.
    """
    if not _require_capability(
        community_id, building_id, community_access.MANAGE_MEMBERS
    ):
        return {"error": _N("Nur die Administration kann einladen.")}
    valid, normalized, error = security_utils.validate_email_address(invite_email)
    if not valid or not normalized:
        return {
            "error": error or _N("Bitte geben Sie eine gültige E-Mail-Adresse ein.")
        }

    for profile in db.get_building_by_email(normalized) or []:
        invite_building_id = (profile.get("building_id") or "").strip()
        if not invite_building_id or invite_building_id == building_id:
            continue
        formation_wizard.invite_member(community_id, invite_building_id, building_id)
        break
    return {"error": None}


def leg_set_member_roles(
    community_id: str, building_id: str, member_building_id: str, roles
) -> dict:
    """Replace one member's scoped roles through the formation repository."""
    if not _require_capability(
        community_id, building_id, community_access.MANAGE_MEMBERS
    ):
        return {"error": _N("Nur die Administration kann Rollen ändern.")}
    try:
        changed = db.set_member_access_roles(
            community_id, member_building_id, roles, building_id
        )
    except ValueError as exc:
        return {"error": str(exc)}
    if not changed:
        return {
            "error": (
                _N(
                    "Die Rollen konnten nicht geändert werden. "
                    "Mindestens eine Administration muss bestehen bleiben."
                )
            )
        }
    return {"error": None}


def leg_set_dual_control(community_id: str, building_id: str, enabled: bool) -> dict:
    """Change the community billing approval policy as an administrator."""
    member = _require_capability(
        community_id, building_id, community_access.MANAGE_MEMBERS
    )
    if not community_access.is_administrator(member):
        return {
            "error": _N("Nur die Administration kann das Vier-Augen-Prinzip ändern.")
        }
    if not db.set_community_dual_control(community_id, enabled, building_id):
        return {"error": _N("Das Vier-Augen-Prinzip konnte nicht geändert werden.")}
    return {"error": None}


def export_profile(building_id: str) -> dict:
    """Return an explicit, JSON-safe export of one resident-owned profile."""
    profile = db.get_building(building_id) or {}
    exported = {}
    for field in _PROFILE_EXPORT_FIELDS:
        value = profile.get(field)
        if isinstance(value, float) and not math.isfinite(value):
            continue
        if value is None or isinstance(value, (str, int, float, bool)):
            exported[field] = value
        elif hasattr(value, "isoformat"):
            exported[field] = value.isoformat()
        elif field in {"lat", "lon", "annual_consumption_kwh", "potential_pv_kwp"}:
            numeric_value = float(value)
            if math.isfinite(numeric_value):
                exported[field] = numeric_value
    return exported


def leg_confirm(community_id: str, building_id: str) -> dict:
    """Confirm one's own invited membership."""
    if not community_id or not building_id:
        return {"error": _N("Kein Zugriff.")}
    ok = formation_wizard.confirm_membership(community_id, building_id)
    if not ok:
        return {"error": _N("Keine offene Einladung gefunden.")}
    return {"error": None}


def leg_start_formation(community_id: str, building_id: str) -> dict:
    """Start formal formation; only the community admin may start."""
    if not _require_capability(
        community_id, building_id, community_access.MANAGE_MEMBERS
    ):
        return {"error": _N("Nur die Administration kann die Gründung starten.")}
    ok = formation_wizard.start_formation(community_id)
    if not ok:
        return {
            "error": _N(
                "Die Gründung lässt sich nur einmal, vor dem Betriebsstart und mit genügend bestätigten Mitgliedern starten."
            )
        }
    return {"error": None}


def leg_generate_documents(community_id: str, building_id: str) -> dict:
    """Generate the complete document bundle through its domain seam."""
    return formation_documents.generate(community_id, building_id)


def leg_submit_vnb_formation(
    community_id: str, building_id: str, retry_of: str | None = None
) -> dict:
    """Prepare or deliver the signed formation package through the VNB seam.

    ``retry_of`` names the failed case the administrator retries.
    """
    try:
        outcome = vnb_exchange.submit_formation(
            vnb_exchange.FormationSubmission(community_id, building_id),
            **({"retry_of": retry_of} if retry_of else {}),
        )
    except vnb_exchange.FormationSubmissionForbidden:
        return {
            "error": _N("Keine Berechtigung für die Netzbetreiber-Anmeldung."),
            "error_status": 403,
        }
    except vnb_exchange.FormationSubmissionInvalid as error:
        return {"error": str(error), "error_status": 409}
    except db.VnbSubmissionConflict as error:
        return {"error": str(error), "error_status": 409}
    except db.VnbExchangeStoreError:
        return {
            "error": _N("Netzbetreiber-Anmeldung vorübergehend nicht verfügbar."),
            "error_status": 503,
        }
    return {
        "error": None,
        "state": outcome.state,
        "case_id": outcome.case_id,
        "event_id": outcome.event_id,
    }


def leg_submit_vnb_mutation(
    community_id: str,
    building_id: str,
    mutation_id: str,
    participant_id: str,
    mutation_type: str,
    effective_date: str,
    source_agreement_id: str,
    after: dict,
) -> dict:
    """Submit a participant change while leaving the LEG record untouched."""
    try:
        outcome = vnb_exchange.submit_membership_mutation(
            vnb_exchange.ParticipantMutationSubmission(
                mutation_id.strip(),
                community_id,
                participant_id.strip(),
                building_id,
                mutation_type.strip(),
                effective_date.strip(),
                source_agreement_id.strip(),
                after,
            )
        )
    except vnb_exchange.FormationSubmissionForbidden:
        return {
            "error": _N("Keine Berechtigung für Mitgliedermutationen."),
            "error_status": 403,
        }
    except (
        vnb_exchange.ParticipantMutationInvalid,
        ValueError,
        db.VnbSubmissionConflict,
    ) as error:
        return {"error": str(error), "error_status": 409}
    except db.VnbExchangeStoreError:
        return {
            "error": _N("VNB-Mutation vorübergehend nicht verfügbar."),
            "error_status": 503,
        }
    return {
        "error": None,
        "state": outcome.state,
        "case_id": outcome.case_id,
        "event_id": outcome.event_id,
    }


def leg_vnb_mutation_manual_package(community_id: str, case_id: str, building_id: str):
    if not _require_capability(
        community_id, building_id, community_access.MANAGE_MEMBERS
    ):
        return None
    return db.get_vnb_mutation_manual_package(community_id, case_id)


def leg_mark_vnb_mutation_delivered(
    community_id: str, case_id: str, building_id: str
) -> dict:
    if not _require_capability(
        community_id, building_id, community_access.MANAGE_MEMBERS
    ):
        return {"error": _N("Keine Berechtigung."), "error_status": 403}
    try:
        row = db.mark_vnb_mutation_manual_delivered(community_id, case_id, building_id)
    except db.VnbExchangeStoreError as error:
        return {"error": str(error)}
    return {"error": None, "state": row["state"]}


def leg_vnb_manual_package(community_id: str, case_id: str, building_id: str):
    """Return a private manual handover package to an authorized operator."""
    if not _require_capability(
        community_id, building_id, community_access.MANAGE_DOCUMENTS
    ):
        return None
    return db.get_vnb_manual_package(community_id, case_id)


def leg_mark_vnb_manual_delivered(
    community_id: str, case_id: str, building_id: str
) -> dict:
    """Confirm a manual VNB handover through the domain seam."""
    try:
        outcome = vnb_exchange.mark_manual_delivered(
            vnb_exchange.ManualDeliveryConfirmation(community_id, case_id, building_id)
        )
    except (
        vnb_exchange.FormationSubmissionForbidden,
        db.VnbExchangeStoreError,
    ) as error:
        return {
            "error": str(error) or _N("Manuelle Zustellung fehlgeschlagen."),
            "error_status": (
                403
                if isinstance(error, vnb_exchange.FormationSubmissionForbidden)
                else 409
            ),
        }
    return {"error": None, "state": outcome.state}


def leg_document_for_member(doc_id: int, building_id: str):
    """Return a stored document only if building_id belongs to its community."""
    doc = db.get_leg_document(doc_id)
    if not doc:
        return None
    status = formation_wizard.get_community_status(doc["community_id"], building_id)
    if not status:
        return None
    is_member = any(
        m["building_id"] == building_id and m.get("status") == "confirmed"
        for m in status["members"] or []
    )
    return doc if is_member else None


def leg_log_correspondence(
    community_id: str,
    building_id: str,
    direction: str,
    channel: str,
    counterparty: str,
    subject: str,
    notes: str = "",
    attachment_filename: str = "",
    attachment_data: bytes | None = None,
) -> dict:
    """Append a ledger entry for a confirmed member."""
    status = formation_wizard.get_community_status(community_id, building_id)
    if not status or not any(
        m["building_id"] == building_id and m.get("status") == "confirmed"
        for m in status["members"] or []
    ):
        return {"error": _N("Kein Zugriff.")}

    if attachment_data is not None:
        if not attachment_filename.lower().endswith(".pdf"):
            return {"error": _N("Anhänge müssen PDF-Dateien sein.")}
        if not attachment_data.startswith(b"%PDF-"):
            return {"error": _N("Der Anhang ist keine gültige PDF-Datei.")}
        if len(attachment_data) > 2 * 1024 * 1024:
            return {"error": _N("Der PDF-Anhang darf höchstens 2 MB gross sein.")}

    entry_id = db.log_correspondence(
        community_id=community_id,
        direction=direction,
        channel=channel,
        counterparty=(counterparty or "").strip(),
        subject=(subject or "").strip(),
        notes=(notes or "").strip(),
        logged_by=building_id,
        attachment_filename=attachment_filename,
        attachment_mime="application/pdf" if attachment_data else "",
        attachment_data=attachment_data,
    )
    if entry_id is None:
        return {"error": _N("Eintrag ungültig (Richtung oder Kanal unbekannt).")}
    return {"error": None, "entry_id": entry_id}


def leg_correspondence_attachment(
    entry_id: int, community_id: str, building_id: str
) -> dict | None:
    """Return a correspondence attachment only to a current LEG member."""
    status = formation_wizard.get_community_status(community_id, building_id)
    if not status or not any(
        member["building_id"] == building_id and member.get("status") == "confirmed"
        for member in status["members"] or []
    ):
        return None
    return db.get_correspondence_attachment(entry_id, community_id)


def leg_demo_overview() -> dict:
    """Fake, click-through LEG operator dashboard data for demos."""
    community = {
        "community_id": "demo-leg",
        "name": "LEG Musterweg",
        "status": "formation_started",
        "distribution_model": "proportional",
        "member_count": {"total": 5, "confirmed": 4, "invited": 1},
        "readiness_score": 60,
        "members": [
            {
                "building_id": "demo-building",
                "role": "admin",
                "status": "confirmed",
                "address": "Musterweg 1, 5400 Baden",
            },
            {
                "building_id": "demo-2",
                "role": "member",
                "status": "confirmed",
                "address": "Musterweg 3, 5400 Baden",
            },
            {
                "building_id": "demo-3",
                "role": "member",
                "status": "confirmed",
                "address": "Musterweg 5, 5400 Baden",
            },
            {
                "building_id": "demo-4",
                "role": "member",
                "status": "confirmed",
                "address": "Musterweg 7, 5400 Baden",
            },
            {
                "building_id": "demo-5",
                "role": "member",
                "status": "invited",
                "address": "Musterweg 9, 5400 Baden",
            },
        ],
        "documents": None,
    }
    community["next_steps"] = formation_wizard._get_next_steps(
        community["status"], community["member_count"]["confirmed"]
    )
    return {
        "error": None,
        "viewer_building_id": "demo-building",
        "is_admin": True,
        "minimum_community_size": formation_wizard.FORMATION_CONFIG[
            "min_community_size"
        ],
        "community": _with_german_labels(community),
        "battery": {
            "capacity_display": "45 kWh",
            "annual_cost_display": "960.00",
            "shares": [
                {
                    "building_id": "demo-building",
                    "address": "Musterweg 1, 5400 Baden",
                    "share_display": "12.5 %",
                    "cost_display": "120.00",
                }
            ],
        },
    }


def demo_readiness() -> dict:
    """Fake, click-through dashboard data for demos."""
    return {
        "user": {
            "building_id": "demo-building",
            "address": "Mellingerstrasse 12, 5400 Baden",
            "annual_consumption_kwh": 4200,
            "potential_pv_kwp": 8.5,
            "referral_count": 4,
        },
        "readiness_score": 75,
        "checks": [
            (_N("E-Mail bestätigt"), True),
            (_N("Verbrauchsdaten hinterlegt"), True),
            (_N("EVU-Einwilligung erteilt"), False),
            (_N("Nachbar-Einwilligung erteilt"), True),
        ],
        "neighbor_count": 18,
        "neighbor_box_half_width_m": int(db.NEIGHBOR_BOX_HALF_WIDTH_KM * 1000),
        "referral_link": "https://openleg.ch/?ref=DEMO-LEG",
        "error": None,
    }


def update_profile(
    building_id: str,
    *,
    annual_consumption_kwh: str | None = None,
    potential_pv_kwp: str | None = None,
    share_with_utility: bool = False,
    share_with_neighbors: bool = False,
) -> dict:
    """Validate and delegate a dashboard profile update.

    Returns ``{"error": None}`` on success or ``{"error": "..."}``
    when validation fails.  Invalid input never reaches the store.
    """
    try:
        consumption = (
            float(annual_consumption_kwh)
            if annual_consumption_kwh not in (None, "")
            else None
        )
    except (TypeError, ValueError):
        return {"error": _N("Bitte geben Sie einen gültigen Jahresverbrauch ein.")}

    if (
        consumption is None
        or not math.isfinite(consumption)
        or consumption <= 0
        or consumption > 9_999_999_999.99
    ):
        return {"error": _N("Bitte geben Sie einen gültigen Jahresverbrauch ein.")}

    try:
        pv = float(potential_pv_kwp) if potential_pv_kwp not in (None, "") else None
    except (TypeError, ValueError):
        return {"error": _N("Bitte geben Sie eine gültige Solarleistung ein.")}

    if pv is not None and (not math.isfinite(pv) or pv < 0 or pv > 999_999.99):
        return {"error": _N("Bitte geben Sie eine gültige Solarleistung ein.")}

    saved = db.update_dashboard_profile(
        building_id,
        annual_consumption_kwh=consumption,
        potential_pv_kwp=pv,
        share_with_utility=share_with_utility,
        share_with_neighbors=share_with_neighbors,
    )
    if not saved:
        return {
            "error": _N(
                "Das Energieprofil konnte nicht gespeichert werden. "
                "Bitte versuchen Sie es erneut."
            )
        }
    return {"error": None}
