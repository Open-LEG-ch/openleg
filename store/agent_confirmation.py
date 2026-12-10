# SPDX-License-Identifier: AGPL-3.0-or-later
"""Durable identities for agent requests; no domain submission on insertion."""

import uuid
from contextlib import contextmanager
from dataclasses import asdict

import psycopg2.errors
from psycopg2.extras import Json

import operator_actor
from store.vnb_exchange import VnbSubmissionConflict


@contextmanager
def _storable_command():
    """A command JSONB cannot hold (a NUL character, NaN) matches no request.

    Neither does one nested too deeply for ``asdict`` to copy. It could never
    have been stored, so it gets the same 409 as any other command that
    differs from the one bound to its identity.
    """
    try:
        yield
    except (
        psycopg2.errors.UntranslatableCharacter,
        psycopg2.errors.InvalidTextRepresentation,
        RecursionError,
    ) as exc:
        raise VnbSubmissionConflict("Command cannot be stored") from exc


# PostgreSQL compares the stored command with the new one as JSONB. That keeps
# true and 1 apart, and compares numbers by value, as JSONB stored them (1e20
# comes back as 100000000000000000000).
_SELECT_MATCHING = """SELECT *, command = %s::jsonb AS same_command
    FROM agent_confirmation_requests"""


def create_request(kind, command, client, preview):
    import database as db

    identity = (
        preview.payload_fingerprint if kind == "formation" else command.mutation_id
    )
    public_preview = {
        key: getattr(preview, key)
        for key in ("intended_action", "payload_fingerprint", "recipient")
    }
    with _storable_command(), db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO agent_confirmation_requests
            (request_id,community_id,client_id,kind,identity,command,canonical_payload,
             payload_fingerprint,adapter_key,preview,actor)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (community_id,kind,identity) DO NOTHING""",
            (
                str(uuid.uuid4()),
                command.community_id,
                client["id"],
                kind,
                identity,
                Json(asdict(command)),
                Json(preview.canonical_payload),
                preview.payload_fingerprint,
                preview.adapter_key,
                Json(public_preview),
                Json(operator_actor.snapshot()),
            ),
        )
        cur.execute(
            _SELECT_MATCHING + " WHERE community_id=%s AND kind=%s AND identity=%s",
            (Json(asdict(command)), command.community_id, kind, identity),
        )
        return _bound(dict(cur.fetchone()), client, preview)


def _bound(row, client, preview=None):
    """Only the originating credential may replay the exact same intent.

    A settled request passes no preview: its decision stands whatever today's
    facts would preview.
    """
    if (
        row.pop("same_command") is not True
        or row["client_id"] != client["id"]
        or (
            preview is not None
            and row["payload_fingerprint"] != preview.payload_fingerprint
        )
    ):
        raise VnbSubmissionConflict("Pending identity already bound")
    return row


def find_mutation_request(command, client, preview):
    """An existing membership request for this mutation ID, checked, or None."""
    import database as db

    with _storable_command(), db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            _SELECT_MATCHING
            + " WHERE community_id=%s AND kind='membership' AND identity=%s",
            (Json(asdict(command)), command.community_id, command.mutation_id),
        )
        row = cur.fetchone()
        return _bound(dict(row), client, preview) if row else None


def find_settled_mutation_request(command, client):
    """A rejected or expired membership request for this mutation ID, or None.

    Its decision stands, so an exact replay gets it back even when today's
    membership facts would preview differently. Only the originating
    credential may replay, and only the same command.
    """
    import database as db

    with _storable_command(), db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            _SELECT_MATCHING
            + """ WHERE community_id=%s AND kind='membership' AND identity=%s
              AND state IN ('rejected','expired')""",
            (Json(asdict(command)), command.community_id, command.mutation_id),
        )
        row = cur.fetchone()
    return _bound(dict(row), client) if row else None


def list_open_requests(community_id):
    """Requests an admin can still confirm, oldest first, without their facts."""
    import database as db

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT request_id,kind,actor,created_at,expires_at
                 FROM agent_confirmation_requests
                WHERE community_id=%s AND state='awaiting_confirmation'
                  AND expires_at>now()
                ORDER BY created_at, request_id""",
            (community_id,),
        )
        return [dict(row) for row in cur.fetchall()]


def get_request(community_id, request_id):
    import database as db

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM agent_confirmation_requests WHERE community_id=%s AND request_id=%s",
            (community_id, request_id),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def _expire(cur, row):
    from store.operator_api import enqueue_event

    cur.execute(
        "UPDATE agent_confirmation_requests SET state='expired' WHERE request_id=%s",
        (row["request_id"],),
    )
    enqueue_event(
        cur,
        row["kind"] + ".confirmation.expired",
        row["request_id"],
        row["community_id"],
        {"request_id": row["request_id"], "state": "expired"},
        actor=row["actor"],
    )
    row["state"] = "expired"


def expire_requests():
    import database as db

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM agent_confirmation_requests WHERE state='awaiting_confirmation' AND expires_at<=clock_timestamp() ORDER BY request_id FOR UPDATE SKIP LOCKED"
        )
        rows = cur.fetchall()
        for row in rows:
            _expire(cur, row)
        return len(rows)


def _locked_for_admin(cur, community_id, request_id, building_id):
    """Lock the request, then hold the deciding administrator's membership."""
    import community_access

    cur.execute(
        "SELECT * FROM agent_confirmation_requests WHERE community_id=%s AND request_id=%s FOR UPDATE",
        (community_id, request_id),
    )
    row = cur.fetchone()
    if row is None:
        raise LookupError
    cur.execute(
        "SELECT * FROM community_members WHERE community_id=%s AND building_id=%s FOR SHARE",
        (community_id, building_id),
    )
    member = cur.fetchone()
    if (
        not member
        or member["status"] != "confirmed"
        or not community_access.is_administrator(member)
    ):
        raise PermissionError
    return row


def _past_deadline(cur, request_id):
    cur.execute(
        "SELECT expires_at<=clock_timestamp() AS expired FROM agent_confirmation_requests WHERE request_id=%s",
        (request_id,),
    )
    return cur.fetchone()["expired"]


def reject(community_id, request_id, building_id):
    """Reject a pending request as an administrator and return its state.

    Shares the request lock with confirmation and expiry, so exactly one of
    them settles a request. A settled request keeps its state.
    """
    import database as db
    from store.operator_api import enqueue_event

    with db.get_connection() as conn, conn.cursor() as cur:
        row = _locked_for_admin(cur, community_id, request_id, building_id)
        if row["state"] == "awaiting_confirmation":
            if _past_deadline(cur, request_id):
                _expire(cur, row)
            else:
                cur.execute(
                    """UPDATE agent_confirmation_requests
                       SET state='rejected', rejected_by=%s, rejected_at=clock_timestamp()
                       WHERE request_id=%s""",
                    (building_id, request_id),
                )
                enqueue_event(
                    cur,
                    row["kind"] + ".confirmation.rejected",
                    request_id,
                    community_id,
                    {"request_id": request_id, "state": "rejected"},
                    actor={**row["actor"], "rejecting_building_id": building_id},
                )
                row["state"] = "rejected"
        return {"state": row["state"]}


@contextmanager
def confirmation(community_id, request_id, building_id):
    """Serialize confirmation and expiry; hold authorization rows through execution."""
    import database as db

    with db.get_connection() as conn, conn.cursor() as cur:
        row = _locked_for_admin(cur, community_id, request_id, building_id)
        if row["state"] == "awaiting_confirmation":
            if _past_deadline(cur, request_id):
                _expire(cur, row)
            else:
                cur.execute(
                    "SELECT * FROM operator_api_clients WHERE id=%s AND community_id=%s FOR SHARE",
                    (row["client_id"], community_id),
                )
                client = cur.fetchone()
                if (
                    not client
                    or not client["active"]
                    or client["actor_kind"] != "agent"
                    or row["kind"] + ".mutate" not in client["capabilities"]
                ):
                    raise PermissionError
        from store.vnb_exchange import confirmation_transaction

        with confirmation_transaction(conn):
            yield row
        if row["state"] == "confirmed":
            cur.execute(
                "UPDATE agent_confirmation_requests SET state='confirmed',confirmed_by=%s,result=%s WHERE request_id=%s",
                (row["confirmed_by"], Json(row["result"]), request_id),
            )
