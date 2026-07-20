"""Marketing Radar — Phase 6 Telegram bot RBAC auth.

Owns the `telegram_users` table and the `telegram_invite_codes` atomic
consumption.

Public surface:

- `User` dataclass — the in-memory representation of a row.
- `resolve(telegram_id)` — looks up a user. Returns None for unknown.
  **Never raises.** Data exposure is structurally zero.
- `register(telegram_id, role, username, full_name, invite_code=None)` —
  creates a row. `admin` requires a valid unused invite code.
- `switch_role(telegram_id, new_role, confirm=False)` — updates an
  existing user's role. admin → non-admin requires an explicit confirm
  phrase to discourage accidental de-admin.
- `list_active_invites()` — admin-only inspection helper.
- `audit_role_change()` — append to telegram_role_history.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from app.config import BASE_DIR

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"

VALID_ROLES = ("admin", "product", "sales", "marketing")
SWITCH_CONFIRM_PHRASE = "CONFIRM_DROP_ADMIN"


class AuthError(Exception):
    """Base class for auth-flow rejections."""


class UnknownUserError(AuthError):
    """The `telegram_id` has no row in telegram_users."""


class InvalidRoleError(AuthError):
    """Role not in VALID_ROLES."""


class InvalidInviteCodeError(AuthError):
    """Invite code is missing / used / expired / wrong role."""


class AdminDowngradeConfirmError(AuthError):
    """admin → non-admin requires SWITCH_CONFIRM_PHRASE."""


@dataclass(frozen=True)
class User:
    telegram_id: int
    username: Optional[str]
    full_name: Optional[str]
    role: str
    is_active: bool
    admin_invite_code_used: Optional[str]
    created_at: Optional[str]
    updated_at: Optional[str]

    def to_dict(self) -> dict:
        return asdict(self)


# ============================================================ Helpers

def _conn(db_path: Optional[Path] = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path or DB_PATH), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _row_to_user(row: sqlite3.Row) -> User:
    return User(
        telegram_id=int(row["telegram_id"]),
        username=row["username"],
        full_name=row["full_name"],
        role=row["role"],
        is_active=bool(row["is_active"]),
        admin_invite_code_used=row["admin_invite_code_used"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# ============================================================ Resolve

def resolve(telegram_id: int, db_path: Optional[Path] = None) -> Optional[User]:
    """Return the User row for telegram_id, or None for unknown.

    NEVER raises — `resolve` is the structural guard against data
    exposure. Returning None on unknown telegram_id is the contract.
    """
    if telegram_id is None:
        return None
    conn = _conn(db_path)
    try:
        cur = conn.execute(
            """SELECT telegram_id, username, full_name, role, is_active,
                      admin_invite_code_used, created_at, updated_at
                 FROM telegram_users WHERE telegram_id = ?""",
            (int(telegram_id),),
        )
        row = cur.fetchone()
        return _row_to_user(row) if row else None
    finally:
        conn.close()


# ============================================================ Admin invite

def _consume_admin_invite(
    code: str,
    telegram_id: int,
    db_path: Optional[Path] = None,
) -> str:
    """Atomically consume the admin invite.

    Returns the code that was consumed (for audit / DB column).
    Raises InvalidInviteCodeError if absent, role-mismatched, already
    used, or expired.

    The atomic gate is `UPDATE ... WHERE code=? AND used_at IS NULL`
    — concurrent registrations race on the row's `used_at` and exactly
    one wins (rowcount == 1).
    """
    if not code or not isinstance(code, str) or len(code) < 6:
        raise InvalidInviteCodeError("admin invite code required")
    conn = _conn(db_path)
    try:
        cur = conn.execute(
            "SELECT code, role, used_at, expires_at FROM telegram_invite_codes "
            "WHERE code = ?",
            (code,),
        )
        row = cur.fetchone()
        if not row:
            raise InvalidInviteCodeError("admin invite code not found")
        if row["role"] != "admin":
            raise InvalidInviteCodeError(
                f"invite role mismatch: {row['role']!r} != 'admin'"
            )
        if row["used_at"]:
            raise InvalidInviteCodeError("admin invite code already used")
        if row["expires_at"] and row["expires_at"] <= _now_iso():
            raise InvalidInviteCodeError("admin invite code expired")

        now_iso = _now_iso()
        cur = conn.execute(
            """UPDATE telegram_invite_codes
                  SET used_by_telegram_id = ?, used_at = ?
                WHERE code = ? AND used_at IS NULL""",
            (int(telegram_id), now_iso, code),
        )
        conn.commit()
        if cur.rowcount != 1:
            # Lost the race — another caller consumed it.
            raise InvalidInviteCodeError(
                "admin invite code already used (race)"
            )
        return code
    finally:
        conn.close()


def list_active_users_by_roles(
    roles: list[str] | tuple[str, ...] | None = None,
    db_path: Optional[Path] = None,
) -> list[User]:
    """Return all active users, optionally filtered by role membership.

    Used by Phase 9 ``recipients_for()`` to resolve the Telegram push
    routing matrix. ``roles=None`` returns every active user. An empty
    roles list returns nothing (no role filter = no recipients).

    NEVER raises — returns an empty list on schema mismatch (older
    installations) so a missing table does not break the daily chain.
    """
    conn = _conn(db_path)
    try:
        if roles:
            placeholders = ",".join("?" for _ in roles)
            sql = (
                f"SELECT telegram_id, username, full_name, role, is_active, "
                f"admin_invite_code_used, created_at, updated_at "
                f"FROM telegram_users "
                f"WHERE is_active = 1 AND role IN ({placeholders}) "
                f"ORDER BY telegram_id"
            )
            cur = conn.execute(sql, [str(r) for r in roles])
        else:
            cur = conn.execute(
                """SELECT telegram_id, username, full_name, role, is_active,
                          admin_invite_code_used, created_at, updated_at
                     FROM telegram_users
                    WHERE is_active = 1
                    ORDER BY telegram_id"""
            )
        return [_row_to_user(r) for r in cur.fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def list_active_invites(db_path: Optional[Path] = None) -> list[dict]:
    """Return open invites for admin tooling. NEVER echoes the code."""
    conn = _conn(db_path)
    try:
        cur = conn.execute(
            """SELECT role, created_by, created_at, used_by_telegram_id,
                      used_at, expires_at, notes
                 FROM telegram_invite_codes
                WHERE used_at IS NULL""",
        )
        out = []
        for r in cur.fetchall():
            out.append({
                "role": r["role"],
                "created_by": r["created_by"],
                "created_at": r["created_at"],
                "used_by_telegram_id": r["used_by_telegram_id"],
                "used_at": r["used_at"],
                "expires_at": r["expires_at"],
                "notes": r["notes"],
            })
        return out
    finally:
        conn.close()


# ============================================================ Register

def register(
    telegram_id: int,
    role: str,
    *,
    username: Optional[str] = None,
    full_name: Optional[str] = None,
    invite_code: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> User:
    """Create a new telegram_users row.

    - `role` MUST be in VALID_ROLES (else `InvalidRoleError`).
    - `role='admin'` REQUIRES a valid unused invite_code (else
      `InvalidInviteCodeError`).
    - Re-registration of an existing telegram_id is refused (the user
      should call `switch_role()` instead). Raises `AuthError`.
    """
    if role not in VALID_ROLES:
        raise InvalidRoleError(f"role must be one of {VALID_ROLES}; got {role!r}")
    if telegram_id is None:
        raise AuthError("telegram_id is required")

    code_consumed: Optional[str] = None
    if role == "admin":
        if not invite_code:
            raise InvalidInviteCodeError(
                "admin role requires an invite_code; non-admin roles do not"
            )
        # Consume atomically BEFORE we touch telegram_users. If the
        # telegram_users INSERT later fails, the code is wasted but
        # never re-usable — secure-but-strict.
        code_consumed = _consume_admin_invite(invite_code, telegram_id, db_path)

    conn = _conn(db_path)
    try:
        existing = conn.execute(
            "SELECT 1 FROM telegram_users WHERE telegram_id = ?",
            (int(telegram_id),),
        ).fetchone()
        if existing:
            raise AuthError(
                f"telegram_id {telegram_id} already registered; "
                "use switch_role to change the role"
            )
        now_iso = _now_iso()
        conn.execute(
            """INSERT INTO telegram_users
                   (telegram_id, username, full_name, role,
                    admin_invite_code_used, is_active, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 1, ?, ?)""",
            (
                int(telegram_id),
                username,
                full_name,
                role,
                code_consumed,  # only set for admin
                now_iso,
                now_iso,
            ),
        )
        conn.commit()
        # Side-effect: log role change for admin /whoami.
        _audit_role_change(
            int(telegram_id), old_role=None, new_role=role,
            changed_by=int(telegram_id), reason="registration", db_path=db_path,
        )
    finally:
        conn.close()

    user = resolve(int(telegram_id), db_path=db_path)
    if user is None:
        # Extremely unlikely — race between INSERT and re-read.
        raise AuthError("registration succeeded but user not resolvable")
    return user


# ============================================================ Switch

def switch_role(
    telegram_id: int,
    new_role: str,
    *,
    confirm: str = "",
    changed_by: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> User:
    """Switch an existing user to a new role.

    - admin -> non-admin REQUIRES confirm == SWITCH_CONFIRM_PHRASE.
    - Non-admin -> admin: NOT allowed through this method (admin
      promotion must come through a fresh invite code path in Phase 2;
      Phase 1 simply rejects).
    - Switching to the SAME role is a no-op that returns the user.
    """
    if new_role not in VALID_ROLES:
        raise InvalidRoleError(f"role must be one of {VALID_ROLES}; got {new_role!r}")

    user = resolve(telegram_id, db_path=db_path)
    if user is None:
        raise UnknownUserError(f"telegram_id {telegram_id} not registered")

    if user.role == new_role:
        return user

    if user.role == "admin" and new_role != "admin":
        if confirm != SWITCH_CONFIRM_PHRASE:
            raise AdminDowngradeConfirmError(
                "dropping admin role requires explicit confirmation: "
                f"pass confirm='{SWITCH_CONFIRM_PHRASE}'"
            )

    if user.role != "admin" and new_role == "admin":
        # No sneak upgrades through /switch — admin role must be
        # granted via fresh invite code (Phase 2 hook).
        raise AuthError(
            "upgrade to admin is not allowed through /switch; "
            "admin must be granted via an invite code"
        )

    conn = _conn(db_path)
    try:
        now_iso = _now_iso()
        cur = conn.execute(
            """UPDATE telegram_users
                  SET role = ?, updated_at = ?
                WHERE telegram_id = ?""",
            (new_role, now_iso, int(telegram_id)),
        )
        conn.commit()
        if cur.rowcount != 1:
            raise AuthError("failed to update telegram_users row")
        _audit_role_change(
            int(telegram_id), old_role=user.role, new_role=new_role,
            changed_by=changed_by or int(telegram_id),
            reason=("admin_downgrade" if user.role == "admin" else "switch"),
            db_path=db_path,
        )
    finally:
        conn.close()

    refreshed = resolve(int(telegram_id), db_path=db_path)
    if refreshed is None:
        raise AuthError("role switch succeeded but user not resolvable")
    return refreshed


# ============================================================ Audit

def _audit_role_change(
    telegram_id: int,
    *,
    old_role: Optional[str],
    new_role: str,
    changed_by: int,
    reason: str,
    db_path: Optional[Path] = None,
) -> None:
    """Append a row to telegram_role_history (append-only)."""
    conn = _conn(db_path)
    try:
        conn.execute(
            """INSERT INTO telegram_role_history
                   (telegram_id, old_role, new_role, changed_by, reason)
               VALUES (?, ?, ?, ?, ?)""",
            (int(telegram_id), old_role, new_role, int(changed_by), reason),
        )
        conn.commit()
    finally:
        conn.close()


# ============================================================ CLI

def _build_parser():
    import argparse
    p = argparse.ArgumentParser(
        prog="python -m app.services.telegram_auth",
        description="Marketing Radar — Phase 6 bot auth helpers CLI.",
    )
    sub = p.add_subparsers(dest="cmd", required=False)

    p_resolve = sub.add_parser("resolve", help="Resolve a telegram_id")
    p_resolve.add_argument("telegram_id", type=int)

    p_invites = sub.add_parser("list-invites", help="List open invite codes (no plaintext)")

    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.cmd == "resolve":
        u = resolve(args.telegram_id)
        if u is None:
            print("not registered")
            return 1
        print(json.dumps(u.to_dict(), ensure_ascii=False))
        return 0
    elif args.cmd == "list-invites":
        invites = list_active_invites()
        print(json.dumps(invites, ensure_ascii=False, indent=2))
        return 0
    else:
        # No subcommand: dump summary stats
        conn = _conn()
        try:
            users = conn.execute("SELECT COUNT(*) FROM telegram_users").fetchone()[0]
            invites = conn.execute(
                "SELECT COUNT(*) FROM telegram_invite_codes WHERE used_at IS NULL"
            ).fetchone()[0]
        finally:
            conn.close()
        print(json.dumps({
            "telegram_users": users,
            "open_invites": invites,
        }, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
