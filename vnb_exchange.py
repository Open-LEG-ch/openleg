# SPDX-License-Identifier: AGPL-3.0-or-later
"""Versioned VNB exchange for LEG formation packages."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import zipfile
from dataclasses import dataclass
from datetime import date
from typing import Protocol

import psycopg2

import community_access
import database as db
from operator_errors import ErrorCode

logger = logging.getLogger(__name__)

FORMATION_SUBMISSION = "formation_submission"
SUPPORTED_CONTRACT_VERSION = "vnb-formation/1"
MEMBERSHIP_CONTRACT_VERSION = "vnb-membership/1"
PARTICIPANT_JOIN = "participant_join"
PARTICIPANT_EXIT = "participant_exit"
PARTICIPANT_CHANGE = "participant_change"
MUTATION_CAPABILITIES = {
    "join": PARTICIPANT_JOIN,
    "exit": PARTICIPANT_EXIT,
    "change": PARTICIPANT_CHANGE,
}
FINAL_STATES = frozenset({"acknowledged", "rejected"})


@dataclass(frozen=True)
class ExchangeContract:
    adapter_key: str
    contract_version: str
    capabilities: frozenset[str]
    recipient_description: str | None = None


@dataclass(frozen=True)
class PackageDocument:
    document_id: int
    document_type: str
    filename: str
    content: bytes


@dataclass(frozen=True)
class FormationPackage:
    community_id: str
    documents: tuple[PackageDocument, ...]


@dataclass(frozen=True)
class FormationSubmission:
    community_id: str
    actor_building_id: str


@dataclass(frozen=True)
class ParticipantMutation:
    mutation_id: str
    community_id: str
    participant_id: str
    mutation_type: str
    effective_date: str
    source_agreement_id: str
    before: dict
    after: dict


@dataclass(frozen=True)
class ParticipantMutationSubmission:
    mutation_id: str
    community_id: str
    participant_id: str
    actor_building_id: str
    mutation_type: str
    effective_date: str
    source_agreement_id: str
    after: dict


@dataclass(frozen=True)
class ManualDeliveryConfirmation:
    community_id: str
    case_id: str
    actor_building_id: str


@dataclass(frozen=True)
class DeliveryResult:
    state: str
    request_id: str | None = None
    response_status: str | None = None
    evidence: bytes | None = None
    retryable: bool = False
    failure_code: str | None = None


@dataclass(frozen=True)
class SubmissionClaim:
    community_id: str
    actor_building_id: str
    adapter_key: str
    contract_version: str
    capability_snapshot: tuple[str, ...]
    payload_fingerprint: str
    document_ids: tuple[int, ...] = ()
    retry_of: str | None = None


@dataclass(frozen=True)
class SubmissionOutcome:
    case_id: str
    state: str
    contract_version: str
    payload_fingerprint: str
    next_action: str
    request_id: str | None = None
    response_status: str | None = None
    manual_package: bytes | None = None
    evidence: bytes | None = None
    retryable: bool = False
    failure_code: str | None = None
    event_id: str | None = None


@dataclass(frozen=True)
class SubmissionPreview:
    intended_action: str
    payload_fingerprint: str
    recipient: str
    canonical_payload: dict | None = None
    adapter_key: str | None = None


def _preview(contract, capability, fingerprint, manifest=None):
    return SubmissionPreview(
        intended_action=(
            "send_through_adapter"
            if capability in contract.capabilities
            else "prepare_manual_package"
        ),
        payload_fingerprint=fingerprint,
        canonical_payload=manifest,
        adapter_key=contract.adapter_key,
        recipient=contract.recipient_description or "manual / not configured",
    )


@dataclass(frozen=True)
class MutationClaim:
    mutation_id: str
    community_id: str
    participant_id: str
    actor_building_id: str
    mutation_type: str
    effective_date: str
    source_agreement_id: str
    before: dict
    after: dict
    adapter_key: str
    contract_version: str
    capability_snapshot: tuple[str, ...]
    payload_fingerprint: str


@dataclass(frozen=True)
class MutationOutcome(SubmissionOutcome):
    mutation_id: str = ""


class VnbAdapter(Protocol):
    def contract(self) -> ExchangeContract: ...

    def submit(
        self, package: FormationPackage, *, idempotency_key: str
    ) -> DeliveryResult: ...

    def submit_mutation(
        self, mutation: ParticipantMutation, *, idempotency_key: str
    ) -> DeliveryResult: ...


class ManualHandoverAdapter:
    """Declare a tracked handover when no automated VNB transport is configured."""

    def contract(self) -> ExchangeContract:
        return ExchangeContract(
            adapter_key="manual-handover",
            contract_version=SUPPORTED_CONTRACT_VERSION,
            capabilities=frozenset(),
        )

    def submit(
        self, package: FormationPackage, *, idempotency_key: str
    ) -> DeliveryResult:
        raise RuntimeError("Manual handover has no automated transport")


ADAPTERS: dict[str, VnbAdapter] = {"manual-handover": ManualHandoverAdapter()}


def adapter_for(adapter_key: str | None) -> VnbAdapter:
    """Resolve an explicitly configured adapter."""
    key = adapter_key or "manual-handover"
    if key not in ADAPTERS:
        raise KeyError(key)
    return ADAPTERS[key]


class SubmissionCases(Protocol):
    def get_retry_outcome(self, community_id: str, retry_of: str) -> dict | None: ...

    def check_submission(self, submission: SubmissionClaim) -> None: ...

    def claim(self, submission: SubmissionClaim) -> dict: ...

    def record_outcome(self, case_id: str, outcome: SubmissionOutcome) -> dict: ...

    def mark_manual_delivered(
        self, community_id: str, case_id: str, actor_building_id: str
    ) -> dict: ...


class FormationSubmissionForbidden(PermissionError):
    """The actor cannot submit formation documents for this community."""

    reason = ErrorCode.CAPABILITY_DENIED


class FormationSubmissionInvalid(RuntimeError):
    """The community or its documents are not ready for submission."""

    reason = ErrorCode.INVALID_FORMATION


class ParticipantMutationIncomplete(ValueError):
    """A participant mutation lacks the identity or facts its manifest needs."""

    reason = ErrorCode.INVALID_MEMBERSHIP


class ParticipantMutationInvalid(RuntimeError):
    """A participant mutation is invalid or conflicts with pending work."""

    reason = ErrorCode.INVALID_MEMBERSHIP


def _manifest(package: FormationPackage, contract: ExchangeContract) -> dict:
    documents = [
        {
            "document_id": document.document_id,
            "document_type": document.document_type,
            "filename": document.filename,
            "sha256": hashlib.sha256(document.content).hexdigest(),
        }
        for document in sorted(package.documents, key=lambda item: item.document_id)
    ]
    return {
        "adapter_key": contract.adapter_key,
        "community_id": package.community_id,
        "contract_version": contract.contract_version,
        "documents": documents,
    }


def _fingerprint(manifest: dict) -> str:
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _manual_package(package: FormationPackage, manifest: dict) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        entries = [
            ("manifest.json", json.dumps(manifest, sort_keys=True, indent=2).encode())
        ]
        entries.extend(
            (f"documents/document-{document.document_id}.pdf", document.content)
            for document in sorted(package.documents, key=lambda item: item.document_id)
        )
        for filename, content in entries:
            info = zipfile.ZipInfo(filename, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content)
    return output.getvalue()


def _outcome_from_row(row: dict) -> SubmissionOutcome:
    allowed = SubmissionOutcome.__dataclass_fields__
    return SubmissionOutcome(
        **{key: value for key, value in row.items() if key in allowed}
    )


def _mutation_outcome_from_row(row: dict) -> MutationOutcome:
    allowed = MutationOutcome.__dataclass_fields__
    return MutationOutcome(
        **{key: value for key, value in row.items() if key in allowed}
    )


def recorded_mutation_outcome(command) -> MutationOutcome:
    """Read an exact replay's recorded outcome without claiming or sending."""
    row = db.get_vnb_mutation(command.community_id, command.mutation_id)
    if row is None or row["state"] == "claimed":
        raise db.VnbSubmissionConflict("Diese Mutation wird noch verarbeitet.")
    return _mutation_outcome_from_row(row)


def _mutation_manifest(
    mutation: ParticipantMutation, contract: ExchangeContract
) -> dict:
    if mutation.mutation_type not in MUTATION_CAPABILITIES:
        raise ParticipantMutationIncomplete("Unsupported participant mutation type")
    if not all(
        (
            mutation.mutation_id,
            mutation.community_id,
            mutation.participant_id,
            mutation.effective_date,
            mutation.source_agreement_id,
        )
    ):
        raise ParticipantMutationIncomplete(
            "Participant mutation identity is incomplete"
        )
    if not mutation.before or not mutation.after:
        raise ParticipantMutationIncomplete(
            "Participant mutation requires before and after facts"
        )
    return {
        "adapter_key": contract.adapter_key,
        "contract_version": MEMBERSHIP_CONTRACT_VERSION,
        "mutation_id": mutation.mutation_id,
        "community_id": mutation.community_id,
        "participant_id": mutation.participant_id,
        "mutation_type": mutation.mutation_type,
        "effective_date": mutation.effective_date,
        "source_agreement_id": mutation.source_agreement_id,
        "before": mutation.before,
        "after": mutation.after,
    }


def _manual_mutation_package(manifest: dict) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        info = zipfile.ZipInfo("manifest.json", date_time=(1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, json.dumps(manifest, sort_keys=True, indent=2).encode())
    return output.getvalue()


def submit_participant_mutation(
    mutation: ParticipantMutation,
    actor_building_id: str,
    adapter: VnbAdapter,
    cases,
    *,
    recorded_fingerprint: str | None = None,
    dry_run: bool = False,
) -> MutationOutcome | SubmissionPreview:
    """Deliver a mutation; authorized recovery retains its recorded fingerprint."""
    contract = adapter.contract()
    manifest = _mutation_manifest(mutation, contract)
    fingerprint = (
        recorded_fingerprint
        if recorded_fingerprint is not None
        else _fingerprint(manifest)
    )
    submission = MutationClaim(
        **mutation.__dict__,
        actor_building_id=actor_building_id,
        adapter_key=contract.adapter_key,
        contract_version=MEMBERSHIP_CONTRACT_VERSION,
        capability_snapshot=tuple(sorted(contract.capabilities)),
        payload_fingerprint=fingerprint,
    )
    if dry_run:
        cases.check_mutation(submission)
        return _preview(
            contract,
            MUTATION_CAPABILITIES[mutation.mutation_type],
            fingerprint,
            manifest,
        )
    row = cases.claim_mutation(submission)
    if row["state"] != "claimed":
        return _mutation_outcome_from_row(row)
    capability = MUTATION_CAPABILITIES[mutation.mutation_type]
    if capability not in contract.capabilities:
        outcome = MutationOutcome(
            case_id=row["case_id"],
            mutation_id=mutation.mutation_id,
            state="prepared",
            contract_version=MEMBERSHIP_CONTRACT_VERSION,
            payload_fingerprint=fingerprint,
            next_action="download_and_deliver",
            manual_package=_manual_mutation_package(manifest),
        )
    else:
        try:
            delivered = adapter.submit_mutation(mutation, idempotency_key=fingerprint)
        except Exception:
            delivered = DeliveryResult(
                state="failed", retryable=True, failure_code="transport_error"
            )
        next_actions = {
            "acknowledged": "none",
            "rejected": "review_rejection",
            "failed": "retry" if delivered.retryable else "contact_vnb",
            "delivered": "await_acknowledgement",
        }
        if delivered.state not in next_actions:
            raise ValueError("Adapter returned an unsupported delivery state")
        if delivered.state in {"acknowledged", "rejected"} and not all(
            (delivered.request_id, delivered.response_status, delivered.evidence)
        ):
            raise ValueError("Adapter mutation response evidence is incomplete")
        if delivered.state == "delivered" and not all(
            (delivered.request_id, delivered.response_status)
        ):
            raise ValueError("Adapter mutation delivery evidence is incomplete")
        if delivered.state == "failed" and not delivered.failure_code:
            raise ValueError("Adapter failure code is missing")
        outcome = MutationOutcome(
            case_id=row["case_id"],
            mutation_id=mutation.mutation_id,
            state=delivered.state,
            contract_version=MEMBERSHIP_CONTRACT_VERSION,
            payload_fingerprint=fingerprint,
            next_action=next_actions[delivered.state],
            request_id=delivered.request_id,
            response_status=delivered.response_status,
            evidence=delivered.evidence,
            retryable=delivered.retryable,
            failure_code=delivered.failure_code,
        )
    return _mutation_outcome_from_row(
        cases.record_mutation_outcome(row["case_id"], outcome)
    )


def _mutation_after(before, command):
    """Apply the requested mutation to either current or recorded facts."""
    after = dict(before)
    if command.mutation_type == "join":
        after["status"] = "confirmed"
    elif command.mutation_type == "exit":
        after["status"] = "exited"
    elif command.mutation_type == "change":
        if not command.after:
            raise ParticipantMutationInvalid("Änderungsdaten fehlen.")
        unknown = set(command.after) - {"status", "role", "access_roles"}
        if unknown:
            raise ParticipantMutationInvalid(
                "Änderungsdaten enthalten unbekannte Felder: "
                + ", ".join(sorted(unknown))
            )
        after.update(command.after)
    else:
        raise ParticipantMutationInvalid("Mutationstyp ist unbekannt.")
    return after


def submit_membership_mutation(
    command: ParticipantMutationSubmission,
    adapter: VnbAdapter | None = None,
    *,
    cases=None,
    dry_run: bool = False,
) -> MutationOutcome | SubmissionPreview:
    """Authorize a mutation and snapshot the LEG record without changing it."""
    community = db.fetch_community_with_members(command.community_id)
    actor = next(
        (
            member
            for member in (community or {}).get("members") or []
            if member.get("building_id") == command.actor_building_id
            and member.get("status") == "confirmed"
        ),
        None,
    )
    if not community_access.allows(actor, community_access.MANAGE_MEMBERS):
        raise FormationSubmissionForbidden
    try:
        effective_date = date.fromisoformat(command.effective_date)
    except ValueError as error:
        raise ParticipantMutationInvalid("Wirksamkeitsdatum ist ungültig.") from error
    # Reject malformed requested changes before reading a stored command.
    _mutation_after({}, command)
    previous = (
        cases.get_mutation(command.community_id, command.mutation_id)
        if cases is not None
        else db.get_vnb_mutation(command.community_id, command.mutation_id)
    )
    if previous:
        if (
            previous["participant_id"] != command.participant_id
            or previous["mutation_type"] != command.mutation_type
            or str(previous["effective_date"]) != effective_date.isoformat()
            or previous["source_agreement_id"] != command.source_agreement_id
            or _fingerprint(_mutation_after(previous["before_facts"], command))
            != _fingerprint(previous["after_facts"])
        ):
            raise db.VnbSubmissionConflict(
                "Diese Mutations-ID bezeichnet bereits einen anderen Inhalt."
            )
        if previous["state"] != "claimed":
            if not dry_run:
                return _mutation_outcome_from_row(previous)
            # A real replay returns before adapter availability checks. Describe
            # its recorded intent without adding a new validation failure.
            recorded_adapter = adapter or ADAPTERS.get(previous["adapter_key"])
            recipient = (
                recorded_adapter.contract().recipient_description
                if recorded_adapter
                else None
            )
            return _preview(
                ExchangeContract(
                    previous["adapter_key"],
                    previous["contract_version"],
                    frozenset(previous["capability_snapshot"]),
                    recipient,
                ),
                MUTATION_CAPABILITIES[command.mutation_type],
                previous["payload_fingerprint"],
            )
        before = previous["before_facts"]
        after = previous["after_facts"]
    else:
        participant = next(
            (
                member
                for member in community.get("members") or []
                if member.get("building_id") == command.participant_id
            ),
            None,
        )
        if not participant:
            raise ParticipantMutationInvalid(
                "Teilnehmende Person gehört nicht zu dieser LEG."
            )
        if command.mutation_type == "join" and participant.get("status") != "invited":
            raise ParticipantMutationInvalid(
                "Beitritt setzt eine offene Einladung voraus."
            )
        if command.mutation_type == "exit" and participant.get("status") != "confirmed":
            raise ParticipantMutationInvalid(
                "Austritt setzt eine bestätigte Teilnahme voraus."
            )
        before = {
            key: participant.get(key)
            for key in ("building_id", "status", "role", "access_roles")
            if key in participant
        }
        after = _mutation_after(before, command)
    if adapter is None:
        try:
            adapter = adapter_for(
                previous["adapter_key"]
                if previous
                else community.get("vnb_adapter_key")
            )
        except KeyError as error:
            raise ParticipantMutationInvalid(
                "Konfigurierter VNB-Adapter fehlt."
            ) from error
    if previous:
        contract = adapter.contract()
        if contract.adapter_key != previous["adapter_key"] or set(
            contract.capabilities
        ) != set(previous["capability_snapshot"]):
            raise ParticipantMutationInvalid(
                "Der ursprüngliche VNB-Adapter ist für die Wiederholung nicht verfügbar."
            )
    if cases is None:
        from store import vnb_exchange as cases
    return submit_participant_mutation(
        ParticipantMutation(
            mutation_id=command.mutation_id,
            community_id=command.community_id,
            participant_id=command.participant_id,
            mutation_type=command.mutation_type,
            effective_date=effective_date.isoformat(),
            source_agreement_id=command.source_agreement_id,
            before=before,
            after=after,
        ),
        command.actor_building_id,
        adapter,
        cases,
        recorded_fingerprint=previous["payload_fingerprint"] if previous else None,
        dry_run=dry_run,
    )


def submit_package(
    package: FormationPackage,
    actor_building_id: str,
    adapter: VnbAdapter,
    cases: SubmissionCases,
    *,
    dry_run: bool = False,
    retry_of: str | None = None,
) -> SubmissionOutcome | SubmissionPreview:
    """Claim and deliver one immutable formation package idempotently.

    ``retry_of`` names the failed case a person chose to retry. Only the latest
    retryable failure starts a new attempt; a repeated retry delivers nothing.
    """
    contract = adapter.contract()
    if contract.contract_version != SUPPORTED_CONTRACT_VERSION:
        raise ValueError("Unsupported VNB exchange contract version")
    if not package.documents:
        raise ValueError("Formation package has no documents")

    manifest = _manifest(package, contract)
    fingerprint = _fingerprint(manifest)
    submission = SubmissionClaim(
        community_id=package.community_id,
        actor_building_id=actor_building_id,
        adapter_key=contract.adapter_key,
        contract_version=contract.contract_version,
        capability_snapshot=tuple(sorted(contract.capabilities)),
        payload_fingerprint=fingerprint,
        document_ids=tuple(
            sorted(document.document_id for document in package.documents)
        ),
        retry_of=retry_of,
    )
    if dry_run:
        cases.check_submission(submission)
        return _preview(contract, FORMATION_SUBMISSION, fingerprint, manifest)
    row = cases.claim(submission)
    if row["state"] != "claimed" or row.get("replayed"):
        return _outcome_from_row(row)

    if FORMATION_SUBMISSION not in contract.capabilities:
        outcome = SubmissionOutcome(
            case_id=row["case_id"],
            state="prepared",
            contract_version=contract.contract_version,
            payload_fingerprint=fingerprint,
            next_action="download_and_deliver",
            manual_package=_manual_package(package, manifest),
        )
    else:
        try:
            delivered = adapter.submit(package, idempotency_key=fingerprint)
        except Exception:
            delivered = DeliveryResult(
                state="failed", retryable=True, failure_code="transport_error"
            )
        next_actions = {
            "acknowledged": "none",
            "rejected": "review_rejection",
            "failed": "retry" if delivered.retryable else "contact_vnb",
            "delivered": "await_acknowledgement",
        }
        if delivered.state not in next_actions:
            raise ValueError("Adapter returned an unsupported delivery state")
        if delivered.state == "acknowledged" and not all(
            (delivered.request_id, delivered.response_status, delivered.evidence)
        ):
            raise ValueError("Adapter acknowledgement evidence is incomplete")
        if delivered.state == "delivered" and not all(
            (delivered.request_id, delivered.response_status)
        ):
            raise ValueError("Adapter delivery evidence is incomplete")
        if delivered.state == "rejected" and not all(
            (delivered.request_id, delivered.response_status, delivered.evidence)
        ):
            raise ValueError("Adapter rejection evidence is incomplete")
        if delivered.state == "failed" and not delivered.failure_code:
            raise ValueError("Adapter failure code is missing")
        outcome = SubmissionOutcome(
            case_id=row["case_id"],
            state=delivered.state,
            contract_version=contract.contract_version,
            payload_fingerprint=fingerprint,
            next_action=next_actions[delivered.state],
            request_id=delivered.request_id,
            response_status=delivered.response_status,
            evidence=delivered.evidence,
            retryable=delivered.retryable,
            failure_code=delivered.failure_code,
        )
    return _outcome_from_row(cases.record_outcome(row["case_id"], outcome))


def formation_submission_preview(
    community_id: str, actor_building_id: str
) -> SubmissionPreview | None:
    """Return the current bundle identity only if the read-only preview passes."""
    try:
        preview = submit_formation(
            FormationSubmission(community_id, actor_building_id), dry_run=True
        )
    except (
        FormationSubmissionForbidden,
        FormationSubmissionInvalid,
        ValueError,
        db.VnbExchangeStoreError,
    ):
        return None
    except psycopg2.Error:
        # The page still renders; it only leaves out the retry offer.
        logger.exception("VNB submission preview failed")
        return None
    return preview if isinstance(preview, SubmissionPreview) else None


def may_submit_formation(community_id: str, actor_building_id: str) -> bool:
    """Report whether the submission's read-only preview passes."""
    return formation_submission_preview(community_id, actor_building_id) is not None


def submit_formation(
    command: FormationSubmission,
    adapter: VnbAdapter | None = None,
    *,
    cases: SubmissionCases | None = None,
    dry_run: bool = False,
    retry_of: str | None = None,
) -> SubmissionOutcome | SubmissionPreview:
    """Authorize, assemble and submit one community's signed formation bundle."""
    community = db.fetch_community_with_members(command.community_id)
    if not community:
        raise FormationSubmissionInvalid("Community was not found")
    actor = next(
        (
            member
            for member in community.get("members") or []
            if member.get("building_id") == command.actor_building_id
            and member.get("status") == "confirmed"
        ),
        None,
    )
    if not community_access.allows(actor, community_access.MANAGE_DOCUMENTS):
        raise FormationSubmissionForbidden
    if cases is None:
        from store import vnb_exchange as cases

    if retry_of is not None and not dry_run:
        replay = cases.get_retry_outcome(command.community_id, retry_of)
        if replay is not None:
            return _outcome_from_row(replay)
    if community.get("status") != "signatures_pending":
        raise FormationSubmissionInvalid("Formation signatures are not complete")

    metadata = db.list_leg_documents(command.community_id)
    if not metadata or any(
        document.get("signing_status") != "completed" for document in metadata
    ):
        raise FormationSubmissionInvalid("Formation documents are not fully signed")
    if adapter is None:
        try:
            adapter = adapter_for(community.get("vnb_adapter_key"))
        except KeyError as error:
            raise FormationSubmissionInvalid(
                "Configured VNB adapter is unavailable"
            ) from error
    if any(item.get("has_participant_receipts") for item in metadata):
        try:
            db.validate_formation_signature_receipts(
                command.community_id,
                command.actor_building_id,
                **({"snapshot": True} if dry_run else {}),
            )
        except db.SignatureDenied as error:
            raise FormationSubmissionForbidden from error
        except db.SignatureConflict as error:
            # Delivery can advance the community after the first replay lookup.
            if retry_of is not None and not dry_run:
                replay = cases.get_retry_outcome(command.community_id, retry_of)
                if replay is not None:
                    return _outcome_from_row(replay)
            raise FormationSubmissionInvalid(str(error)) from error
    documents = []
    for item in metadata:
        stored = db.get_leg_document(item["id"])
        if (
            not stored
            or stored.get("community_id", command.community_id) != command.community_id
        ):
            raise FormationSubmissionInvalid("Formation document was not found")
        documents.append(
            PackageDocument(
                document_id=item["id"],
                document_type=item["doc_type"],
                filename=item["filename"],
                content=stored["pdf_data"],
            )
        )
    return submit_package(
        FormationPackage(command.community_id, tuple(documents)),
        command.actor_building_id,
        adapter,
        cases,
        **({"dry_run": True} if dry_run else {}),
        **({"retry_of": retry_of} if retry_of else {}),
    )


def mark_manual_delivered(
    command: ManualDeliveryConfirmation,
    *,
    cases: SubmissionCases | None = None,
) -> SubmissionOutcome:
    """Confirm a manual handover and its guarded formation transition."""
    community = db.fetch_community_with_members(command.community_id)
    actor = next(
        (
            member
            for member in (community or {}).get("members") or []
            if member.get("building_id") == command.actor_building_id
            and member.get("status") == "confirmed"
        ),
        None,
    )
    if not community_access.allows(actor, community_access.MANAGE_DOCUMENTS):
        raise FormationSubmissionForbidden
    if cases is None:
        from store import vnb_exchange as cases
    row = cases.mark_manual_delivered(
        command.community_id, command.case_id, command.actor_building_id
    )
    return _outcome_from_row(row)
