# SPDX-License-Identifier: AGPL-3.0-or-later
"""Territory-scoped Netzbetreiber intake credentials and their audit trail.

A credential belongs to one utility client and one territory and carries an
explicit set of intake capabilities. The table stores a public key ID and a
SHA-256 digest of the secret, never the secret itself. Rotation revokes the old
credential and issues its replacement in one transaction.
"""

from psycopg2 import errors

CAPABILITIES = ("metering:e66", "metering:calculated_values")

_PUBLIC_COLUMNS = (
    "id, key_id, client_id, territory, capabilities, created_at, created_by, "
    "rotated_from, revoked_at, revoked_by, last_used_at"
)


class UtilityIntakeScopeInvalid(ValueError):
    """The utility client or territory does not exist."""


def _get_connection():
    import database

    return database.get_connection()


def _capabilities(values):
    selected = sorted(set(values or ()))
    if not selected or not set(selected) <= set(CAPABILITIES):
        raise ValueError("invalid_capabilities")
    return selected


def create(
    client_id: str,
    territory: str,
    capabilities,
    *,
    key_id: str,
    secret_hash: str,
    created_by: str,
) -> dict:
    """Store a new credential and return its public fields."""
    selected = _capabilities(capabilities)
    try:
        with _get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO utility_intake_credentials
                    (key_id, client_id, territory, capabilities, secret_hash, created_by)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING {_PUBLIC_COLUMNS}
                """,
                (key_id, client_id, territory, selected, secret_hash, created_by),
            )
            return dict(cur.fetchone())
    except errors.ForeignKeyViolation:
        raise UtilityIntakeScopeInvalid("unknown_scope") from None


def get_for_authentication(key_id: str) -> dict | None:
    """Return one credential including its secret digest, for token checks."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {_PUBLIC_COLUMNS}, secret_hash FROM utility_intake_credentials WHERE key_id = %s",
            (key_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def list_credentials(client_id: str | None = None) -> list[dict]:
    """List public credential fields, newest first, optionally for one client."""
    with _get_connection() as conn, conn.cursor() as cur:
        if client_id is None:
            cur.execute(
                f"SELECT {_PUBLIC_COLUMNS} FROM utility_intake_credentials ORDER BY id DESC"
            )
        else:
            cur.execute(
                f"SELECT {_PUBLIC_COLUMNS} FROM utility_intake_credentials WHERE client_id = %s ORDER BY id DESC",
                (client_id,),
            )
        return [dict(row) for row in cur.fetchall()]


def revoke(
    key_id: str, *, revoked_by: str, client_id: str | None = None
) -> dict | None:
    """Revoke a credential; return it, or None if it is not in scope.

    Revoking an already revoked credential keeps the first revocation.
    """
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            UPDATE utility_intake_credentials
            SET revoked_at = clock_timestamp(), revoked_by = %s
            WHERE key_id = %s AND revoked_at IS NULL
                AND (%s::TEXT IS NULL OR client_id = %s)
            RETURNING {_PUBLIC_COLUMNS}
            """,
            (revoked_by, key_id, client_id, client_id),
        )
        row = cur.fetchone()
        if row is None:
            cur.execute(
                f"""
                SELECT {_PUBLIC_COLUMNS} FROM utility_intake_credentials
                WHERE key_id = %s AND (%s::TEXT IS NULL OR client_id = %s)
                """,
                (key_id, client_id, client_id),
            )
            row = cur.fetchone()
        return dict(row) if row else None


def rotate(
    key_id: str,
    *,
    client_id: str,
    new_key_id: str,
    new_secret_hash: str,
    actor: str,
) -> dict | None:
    """Revoke an active credential and issue its replacement atomically.

    The replacement keeps the client, territory and capabilities. Returns None
    when the credential is unknown, belongs to another client or is revoked.
    """
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE utility_intake_credentials
            SET revoked_at = clock_timestamp(), revoked_by = %s
            WHERE key_id = %s AND client_id = %s AND revoked_at IS NULL
            RETURNING id, client_id, territory, capabilities
            """,
            (actor, key_id, client_id),
        )
        old = cur.fetchone()
        if old is None:
            return None
        cur.execute(
            f"""
            INSERT INTO utility_intake_credentials
                (key_id, client_id, territory, capabilities, secret_hash,
                 created_by, rotated_from)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING {_PUBLIC_COLUMNS}
            """,
            (
                new_key_id,
                old["client_id"],
                old["territory"],
                list(old["capabilities"]),
                new_secret_hash,
                actor,
                old["id"],
            ),
        )
        return dict(cur.fetchone())


def record_intake(
    credential: dict,
    capability: str,
    event: str,
    outcome_status: int | None,
    evidence_sha256: str | None,
) -> None:
    """Append one intake audit row and mark the credential as used.

    ``received`` is written before processing and has no status; ``completed``
    and ``refused`` carry the HTTP status returned to the client.
    """
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO utility_intake_events
                (credential_id, key_id, client_id, territory, capability,
                 event, outcome_status, evidence_sha256)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                credential["id"],
                credential["key_id"],
                credential["client_id"],
                credential["territory"],
                capability,
                event,
                outcome_status,
                evidence_sha256,
            ),
        )
        cur.execute(
            "UPDATE utility_intake_credentials SET last_used_at = clock_timestamp() WHERE id = %s",
            (credential["id"],),
        )


def list_intake_events(credential_id: int) -> list[dict]:
    """Return the audit rows of one credential, newest first."""
    with _get_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, credential_id, key_id, client_id, territory, capability,
                event, outcome_status, evidence_sha256, recorded_at
            FROM utility_intake_events WHERE credential_id = %s ORDER BY id DESC
            """,
            (credential_id,),
        )
        return [dict(row) for row in cur.fetchall()]
