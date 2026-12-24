"""SQLite persistence for Discord-to-Steam allowlist links with write-ahead reservation."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime

from ...db import Database

# Short SQLite lock wait per attempt so Northland retries asynchronously on the event loop.
_WRITE_BUSY_TIMEOUT_MS = 50


@dataclass(frozen=True)
class AllowlistLink:
    discord_user_id: str
    steam_id: str
    steam_name: str | None
    linked_at: str
    synced_at: str | None
    status: str = "confirmed"
    pending_steam_id: str | None = None
    pending_name: str | None = None
    pending_op_id: str | None = None
    pending_kind: str | None = None
    pending_uncertain: bool = False

    @property
    def is_pending(self) -> bool:
        return self.status != "confirmed" or self.pending_steam_id is not None


@dataclass(frozen=True)
class ReservedOp:
    op_id: str
    kind: str  # "create", "refresh", "override", or "sync"
    discord_user_id: str
    steam_id: str
    steam_name: str | None
    previous_steam_id: str | None
    had_prior_uncertainty: bool = False


class LinkConflictError(ValueError):
    """Raised when a user or Steam ID violates the 1-to-1 link rule or another op is active."""


_SELECT_COLS = """
    discord_user_id, steam_id, steam_name, linked_at, synced_at,
    status, pending_steam_id, pending_name, pending_op_id, pending_kind,
    pending_uncertain
"""


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_link(row: object) -> AllowlistLink:
    return AllowlistLink(
        discord_user_id=str(row["discord_user_id"]),  # type: ignore[index]
        steam_id=str(row["steam_id"]),  # type: ignore[index]
        steam_name=row["steam_name"],  # type: ignore[index]
        linked_at=str(row["linked_at"]),  # type: ignore[index]
        synced_at=row["synced_at"],  # type: ignore[index]
        status=str(row["status"]),  # type: ignore[index]
        pending_steam_id=row["pending_steam_id"],  # type: ignore[index]
        pending_name=row["pending_name"],  # type: ignore[index]
        pending_op_id=row["pending_op_id"],  # type: ignore[index]
        pending_kind=row["pending_kind"],  # type: ignore[index]
        pending_uncertain=bool(row["pending_uncertain"]),  # type: ignore[index]
    )


def _is_live_in_flight(
    link: AllowlistLink, active_op_ids: Collection[str] | None
) -> bool:
    if link.pending_op_id is None:
        return False
    if active_op_ids is None:
        return True
    return link.pending_op_id in active_op_ids


def get_by_discord_user(db: Database, discord_user_id: str) -> AllowlistLink | None:
    row = db.conn.execute(
        f"SELECT {_SELECT_COLS} FROM northland_allowlist WHERE discord_user_id = ?",
        (discord_user_id,),
    ).fetchone()
    return _row_to_link(row) if row is not None else None


def get_by_steam_id(db: Database, steam_id: str) -> AllowlistLink | None:
    row = db.conn.execute(
        f"""
        SELECT {_SELECT_COLS}
        FROM northland_allowlist
        WHERE steam_id = ? OR pending_steam_id = ?
        """,
        (steam_id, steam_id),
    ).fetchone()
    return _row_to_link(row) if row is not None else None


def release_stale_in_flight_ops(db: Database) -> int:
    """Clear in-flight op IDs left behind by a crash while marking pending rows uncertain."""
    with db.write_transaction(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
        cur = conn.execute(
            """
            UPDATE northland_allowlist
            SET pending_op_id = NULL,
                pending_uncertain = CASE
                    WHEN status != 'confirmed'
                         OR (pending_steam_id IS NOT NULL AND pending_steam_id != steam_id)
                    THEN 1
                    ELSE pending_uncertain
                END,
                pending_steam_id = CASE
                    WHEN status = 'confirmed' AND pending_steam_id = steam_id THEN NULL
                    ELSE pending_steam_id
                END,
                pending_name = CASE
                    WHEN status = 'confirmed' AND pending_steam_id = steam_id THEN NULL
                    ELSE pending_name
                END,
                pending_kind = CASE
                    WHEN status = 'confirmed' AND pending_steam_id = steam_id THEN NULL
                    ELSE pending_kind
                END
            WHERE pending_op_id IS NOT NULL
            """
        )
        return cur.rowcount


def check_self_link(
    db: Database,
    discord_user_id: str,
    steam_id: str,
    *,
    active_op_ids: Collection[str] | None = None,
) -> AllowlistLink | None:
    """Read-only pre-check for /northland join before showing a confirmation prompt."""
    existing = get_by_discord_user(db, discord_user_id)
    if existing is not None:
        if _is_live_in_flight(existing, active_op_ids):
            raise LinkConflictError(
                "An allowlist update for your account is already in progress. "
                "Try again in a moment."
            )
        if existing.pending_steam_id is not None and existing.pending_steam_id != steam_id:
            raise LinkConflictError(
                f"Your account has a pending update for Steam ID `{existing.pending_steam_id}`. "
                "Ask an admin to reconcile it or try again once it completes."
            )
        if existing.steam_id == steam_id:
            return existing
        raise LinkConflictError(
            f"Your Discord account is already linked to Steam ID `{existing.steam_id}`. "
            "Ask an admin if you entered the wrong ID."
        )
    owner = get_by_steam_id(db, steam_id)
    if owner is not None and owner.discord_user_id != discord_user_id:
        raise LinkConflictError("That Steam ID is already linked to another Discord account.")
    return None


def begin_self_link(
    db: Database,
    discord_user_id: str,
    steam_id: str,
    steam_name: str | None,
    *,
    active_op_ids: Collection[str] | None = None,
    require_existing: bool = False,
) -> ReservedOp:
    """Atomically validate and reserve a self-service link or refresh before POSTing to lobby."""
    now = _now_iso()
    op_id = uuid.uuid4().hex
    with db.write_transaction(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
        existing = get_by_discord_user(db, discord_user_id)
        if existing is None and require_existing:
            raise LinkConflictError(
                "Your previous link was removed while syncing. "
                "Run `/northland join` again if you want to link a Steam account."
            )
        if existing is not None:
            if _is_live_in_flight(existing, active_op_ids):
                raise LinkConflictError(
                    "An allowlist update for your account is already in progress. "
                    "Try again in a moment."
                )
            if existing.pending_steam_id is not None and existing.pending_steam_id != steam_id:
                raise LinkConflictError(
                    f"Your account has a pending update for Steam ID `{existing.pending_steam_id}`."
                )
            if existing.steam_id != steam_id:
                raise LinkConflictError(
                    f"Your Discord account is already linked to Steam ID `{existing.steam_id}`. "
                    "Ask an admin if you entered the wrong ID."
                )
            # An abandoned in-flight create counts as prior uncertainty so a 4xx retry never
            # erases a reservation whose earlier POST may already have succeeded.
            abandoned = existing.pending_op_id is not None
            had_uncertainty = existing.pending_uncertain or (
                abandoned and existing.status != "confirmed"
            )
            kind = "create" if existing.status != "confirmed" else "refresh"
            conn.execute(
                """
                UPDATE northland_allowlist
                SET pending_steam_id = ?,
                    pending_name = COALESCE(?, steam_name),
                    pending_op_id = ?,
                    pending_kind = ?,
                    pending_uncertain = ?
                WHERE discord_user_id = ?
                """,
                (steam_id, steam_name, op_id, kind, int(had_uncertainty), discord_user_id),
            )
            return ReservedOp(
                op_id=op_id,
                kind=kind,
                discord_user_id=discord_user_id,
                steam_id=steam_id,
                steam_name=steam_name or existing.steam_name,
                previous_steam_id=existing.steam_id if kind == "refresh" else None,
                had_prior_uncertainty=had_uncertainty,
            )

        owner = get_by_steam_id(db, steam_id)
        if owner is not None:
            raise LinkConflictError("That Steam ID is already linked to another Discord account.")

        conn.execute(
            """
            INSERT INTO northland_allowlist (
                discord_user_id, steam_id, steam_name, linked_at, synced_at,
                status, pending_steam_id, pending_name, pending_op_id,
                pending_kind, pending_uncertain
            ) VALUES (?, ?, ?, ?, NULL, 'pending', ?, ?, ?, 'create', 0)
            """,
            (discord_user_id, steam_id, steam_name, now, steam_id, steam_name, op_id),
        )
        return ReservedOp(
            op_id=op_id,
            kind="create",
            discord_user_id=discord_user_id,
            steam_id=steam_id,
            steam_name=steam_name,
            previous_steam_id=None,
            had_prior_uncertainty=False,
        )


def begin_admin_set(
    db: Database,
    discord_user_id: str,
    steam_id: str,
    steam_name: str | None,
    *,
    active_op_ids: Collection[str] | None = None,
) -> ReservedOp:
    """Atomically reserve an operator override before POSTing to lobby.

    Preserves any existing confirmed assignment until the override is acknowledged, and refuses
    to silently overwrite an unresolved uncertain target for a different Steam ID.
    """
    now = _now_iso()
    op_id = uuid.uuid4().hex
    with db.write_transaction(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
        owner = get_by_steam_id(db, steam_id)
        if owner is not None and owner.discord_user_id != discord_user_id:
            raise LinkConflictError(
                f"Steam ID `{steam_id}` is already linked to <@{owner.discord_user_id}>. "
                "Unlink them first if you want to reassign it."
            )
        existing = get_by_discord_user(db, discord_user_id)
        if existing is not None:
            if _is_live_in_flight(existing, active_op_ids):
                raise LinkConflictError(
                    "An allowlist update for that user is already in progress. "
                    "Try again in a moment."
                )
            abandoned = existing.pending_op_id is not None
            unresolved_target = (
                existing.pending_steam_id
                if (
                    existing.pending_uncertain
                    or (abandoned and existing.pending_steam_id is not None)
                )
                else (
                    existing.steam_id
                    if existing.status != "confirmed" and (existing.pending_uncertain or abandoned)
                    else None
                )
            )
            if unresolved_target is not None and unresolved_target != steam_id:
                raise LinkConflictError(
                    f"That user has an unresolved pending update for Steam ID "
                    f"`{unresolved_target}`. Run `/northlandadmin sync` or "
                    "`/northlandadmin unlink` first to reconcile it."
                )

            had_uncertainty = unresolved_target == steam_id
            previous = existing.steam_id if existing.status == "confirmed" else None
            kind = "override" if existing.status == "confirmed" else "create"
            conn.execute(
                """
                UPDATE northland_allowlist
                SET pending_steam_id = ?,
                    pending_name = ?,
                    pending_op_id = ?,
                    pending_kind = ?,
                    pending_uncertain = ?
                WHERE discord_user_id = ?
                """,
                (steam_id, steam_name, op_id, kind, int(had_uncertainty), discord_user_id),
            )
            return ReservedOp(
                op_id=op_id,
                kind=kind,
                discord_user_id=discord_user_id,
                steam_id=steam_id,
                steam_name=steam_name,
                previous_steam_id=previous,
                had_prior_uncertainty=had_uncertainty,
            )

        conn.execute(
            """
            INSERT INTO northland_allowlist (
                discord_user_id, steam_id, steam_name, linked_at, synced_at,
                status, pending_steam_id, pending_name, pending_op_id,
                pending_kind, pending_uncertain
            ) VALUES (?, ?, ?, ?, NULL, 'pending', ?, ?, ?, 'create', 0)
            """,
            (discord_user_id, steam_id, steam_name, now, steam_id, steam_name, op_id),
        )
        return ReservedOp(
            op_id=op_id,
            kind="create",
            discord_user_id=discord_user_id,
            steam_id=steam_id,
            steam_name=steam_name,
            previous_steam_id=None,
            had_prior_uncertainty=False,
        )


def complete_op(db: Database, op: ReservedOp) -> AllowlistLink | None:
    """Finalise a reserved operation after the lobby acknowledges the Steam ID.

    Returns None if the row was unlinked or superseded while the HTTP request was in flight.
    """
    now = _now_iso()
    with db.write_transaction(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
        row = conn.execute(
            f"""
            SELECT {_SELECT_COLS}
            FROM northland_allowlist
            WHERE discord_user_id = ? AND pending_op_id = ?
            """,
            (op.discord_user_id, op.op_id),
        ).fetchone()
        if row is None:
            return None
        current = _row_to_link(row)
        target_id = current.pending_steam_id or op.steam_id
        same_id = current.steam_id == target_id
        if same_id:
            target_name = (
                current.pending_name if current.pending_name is not None else current.steam_name
            )
        else:
            # Never inherit an old Steam account's persona when switching to a different ID.
            target_name = current.pending_name
        changed = current.status != "confirmed" or not same_id
        new_linked_at = now if changed else current.linked_at
        conn.execute(
            """
            UPDATE northland_allowlist
            SET steam_id = ?, steam_name = ?, linked_at = ?, synced_at = ?,
                status = 'confirmed', pending_steam_id = NULL, pending_name = NULL,
                pending_op_id = NULL, pending_kind = NULL, pending_uncertain = 0
            WHERE discord_user_id = ? AND pending_op_id = ?
            """,
            (target_id, target_name, new_linked_at, now, op.discord_user_id, op.op_id),
        )
        return AllowlistLink(
            discord_user_id=op.discord_user_id,
            steam_id=target_id,
            steam_name=target_name,
            linked_at=new_linked_at,
            synced_at=now,
            status="confirmed",
        )


def abort_op(db: Database, op: ReservedOp) -> bool:
    """Release a fresh reservation after a definite 4xx lobby refusal.

    Returns True when the reservation was released, or False when a prior uncertain grant
    was preserved (so a later 4xx retry never erases an earlier ambiguous POST).
    """
    with db.write_transaction(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
        row = conn.execute(
            f"""
            SELECT {_SELECT_COLS}
            FROM northland_allowlist
            WHERE discord_user_id = ? AND pending_op_id = ?
            """,
            (op.discord_user_id, op.op_id),
        ).fetchone()
        if row is None:
            return True
        current = _row_to_link(row)
        if current.pending_uncertain or op.had_prior_uncertainty:
            conn.execute(
                """
                UPDATE northland_allowlist
                SET pending_op_id = NULL, pending_uncertain = 1
                WHERE discord_user_id = ? AND pending_op_id = ?
                """,
                (op.discord_user_id, op.op_id),
            )
            return False
        if current.status != "confirmed" and current.synced_at is None:
            conn.execute(
                "DELETE FROM northland_allowlist WHERE discord_user_id = ? AND pending_op_id = ?",
                (op.discord_user_id, op.op_id),
            )
            return True
        conn.execute(
            """
            UPDATE northland_allowlist
            SET pending_steam_id = NULL, pending_name = NULL,
                pending_op_id = NULL, pending_kind = NULL, pending_uncertain = 0
            WHERE discord_user_id = ? AND pending_op_id = ?
            """,
            (op.discord_user_id, op.op_id),
        )
        return True


def mark_op_uncertain(db: Database, op: ReservedOp) -> None:
    """Clear the in-flight lock on an ambiguous failure while marking the reservation uncertain."""
    with db.write_transaction(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
        if op.kind == "refresh":
            # Existing confirmed link stays confirmed, only drop the in-flight marker.
            conn.execute(
                """
                UPDATE northland_allowlist
                SET pending_steam_id = NULL, pending_name = NULL,
                    pending_op_id = NULL, pending_kind = NULL
                WHERE discord_user_id = ? AND pending_op_id = ?
                """,
                (op.discord_user_id, op.op_id),
            )
            return
        conn.execute(
            """
            UPDATE northland_allowlist
            SET pending_op_id = NULL, pending_uncertain = 1
            WHERE discord_user_id = ? AND pending_op_id = ?
            """,
            (op.discord_user_id, op.op_id),
        )


def admin_unlink(
    db: Database,
    discord_user_id: str,
    *,
    active_op_ids: Collection[str] | None = None,
) -> AllowlistLink | None:
    """Remove a Discord user's allowlist link from ROnergate's DB.

    Refuses with LinkConflictError if an HTTP allowlist request for this user is actively
    in flight so the database and lobby cannot diverge mid-request.
    """
    with db.write_transaction(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
        existing = get_by_discord_user(db, discord_user_id)
        if existing is None:
            return None
        if _is_live_in_flight(existing, active_op_ids):
            raise LinkConflictError(
                "An allowlist request for that user is currently in flight. "
                "Try again in a moment."
            )
        conn.execute(
            "DELETE FROM northland_allowlist WHERE discord_user_id = ?",
            (discord_user_id,),
        )
        return existing


def list_all_links(db: Database) -> list[AllowlistLink]:
    rows = db.conn.execute(
        f"""
        SELECT {_SELECT_COLS}
        FROM northland_allowlist
        ORDER BY linked_at DESC, discord_user_id ASC
        """
    ).fetchall()
    return [_row_to_link(r) for r in rows]


def begin_sync_batch(
    db: Database,
    seen_users: set[str],
    limit: int,
    *,
    active_op_ids: Collection[str] | None = None,
) -> tuple[list[ReservedOp], int]:
    """Reserve up to `limit` current rows immediately before sending a sync batch.

    Returns (reserved_ops, skipped_active_count). Re-reads SQLite fresh for each batch so any
    row unlinked during an earlier batch is never posted, and locks each reserved row with an
    op ID so concurrent unlink/set cannot race the batch POST.
    """
    reserved: list[ReservedOp] = []
    skipped_active = 0
    with db.write_transaction(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
        rows = conn.execute(
            f"""
            SELECT {_SELECT_COLS}
            FROM northland_allowlist
            ORDER BY discord_user_id ASC
            """
        ).fetchall()
        for row in rows:
            link = _row_to_link(row)
            if link.discord_user_id in seen_users:
                continue
            if _is_live_in_flight(link, active_op_ids):
                skipped_active += 1
                seen_users.add(link.discord_user_id)
                continue
            if len(reserved) >= limit:
                break
            op_id = uuid.uuid4().hex
            target_id = link.pending_steam_id or link.steam_id
            had_uncertainty = link.pending_uncertain or (
                link.pending_op_id is not None
                and (
                    link.status != "confirmed"
                    or (
                        link.pending_steam_id is not None
                        and link.pending_steam_id != link.steam_id
                    )
                )
            )
            conn.execute(
                """
                UPDATE northland_allowlist
                SET pending_op_id = ?,
                    pending_kind = COALESCE(pending_kind, 'sync'),
                    pending_uncertain = ?
                WHERE discord_user_id = ?
                """,
                (op_id, int(had_uncertainty), link.discord_user_id),
            )
            seen_users.add(link.discord_user_id)
            reserved.append(
                ReservedOp(
                    op_id=op_id,
                    kind="sync",
                    discord_user_id=link.discord_user_id,
                    steam_id=target_id,
                    steam_name=link.pending_name if link.pending_steam_id else link.steam_name,
                    previous_steam_id=link.steam_id,
                    had_prior_uncertainty=had_uncertainty,
                )
            )
    return reserved, skipped_active


def complete_sync_batch(db: Database, ops: list[ReservedOp]) -> tuple[int, int]:
    """Apply an acknowledged sync batch only to rows whose op IDs still match.

    Returns (applied_count, skipped_changed_count).
    """
    if not ops:
        return 0, 0
    now = _now_iso()
    applied = 0
    skipped = 0
    with db.write_transaction(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
        for op in ops:
            row = conn.execute(
                f"""
                SELECT {_SELECT_COLS}
                FROM northland_allowlist
                WHERE discord_user_id = ? AND pending_op_id = ?
                """,
                (op.discord_user_id, op.op_id),
            ).fetchone()
            if row is None:
                skipped += 1
                continue
            current = _row_to_link(row)
            target_id = current.pending_steam_id or current.steam_id
            same_id = current.steam_id == target_id
            if same_id:
                target_name = (
                    current.pending_name
                    if current.pending_name is not None
                    else current.steam_name
                )
            else:
                # Never carry over an old Steam ID's persona name onto a different Steam ID.
                target_name = current.pending_name
            changed = current.status != "confirmed" or not same_id
            new_linked_at = now if changed else current.linked_at
            conn.execute(
                """
                UPDATE northland_allowlist
                SET steam_id = ?,
                    steam_name = ?,
                    linked_at = ?,
                    synced_at = ?,
                    status = 'confirmed',
                    pending_steam_id = NULL,
                    pending_name = NULL,
                    pending_op_id = NULL,
                    pending_kind = NULL,
                    pending_uncertain = 0
                WHERE discord_user_id = ? AND pending_op_id = ?
                """,
                (
                    target_id,
                    target_name,
                    new_linked_at,
                    now,
                    op.discord_user_id,
                    op.op_id,
                ),
            )
            applied += 1
    return applied, skipped


def release_sync_batch(db: Database, ops: list[ReservedOp]) -> None:
    """Release sync op locks after a batch failure while keeping any pending targets intact."""
    if not ops:
        return
    with db.write_transaction(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
        for op in ops:
            conn.execute(
                """
                UPDATE northland_allowlist
                SET pending_op_id = NULL,
                    pending_kind = CASE WHEN pending_kind = 'sync' THEN NULL ELSE pending_kind END
                WHERE discord_user_id = ? AND pending_op_id = ?
                """,
                (op.discord_user_id, op.op_id),
            )
