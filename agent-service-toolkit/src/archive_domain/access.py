"""Source-level access control for the archive tools.

The demo tools are pure read-only SQLite lookups with no notion of caller. This module
adds an explicit, fail-closed scope that the *entry point* sets per request; offline
callers (tests, harness) may leave it unset, which is treated as unrestricted and is
documented as such.
"""
from __future__ import annotations

import sqlite3
from contextvars import ContextVar
from dataclasses import dataclass, field

ROLE_ALL = frozenset({'ADMIN', 'HR', 'REVIEWER'})


@dataclass(frozen=True)
class AccessScope:
    mode: str                                  # unrestricted | restricted | deny_all
    person_ids: frozenset[str] = frozenset()
    role: str | None = None
    reason: str | None = None

    @property
    def restricted(self) -> bool:
        return self.mode == 'restricted'

    @property
    def denies_all(self) -> bool:
        return self.mode == 'deny_all'


UNRESTRICTED = AccessScope('unrestricted')
DENY_ALL = AccessScope('deny_all', reason='no authorized person scope')

_CURRENT: ContextVar[AccessScope | None] = ContextVar('archive_access_scope', default=None)


def current_scope() -> AccessScope:
    """Unset scope means an offline caller; explicit scopes always win."""
    return _CURRENT.get() or UNRESTRICTED


def set_scope(scope: AccessScope):
    return _CURRENT.set(scope)


def reset_scope(token) -> None:
    _CURRENT.reset(token)


def scope_for_role(role: str | None, *, person_ids=None) -> AccessScope:
    """ADMIN/HR/REVIEWER see all; EMPLOYEE needs an explicit person mapping."""
    normalized = (role or '').strip().upper()
    if normalized in ROLE_ALL:
        return AccessScope('unrestricted', role=normalized)
    if normalized == 'EMPLOYEE':
        if person_ids:
            return AccessScope('restricted', frozenset(person_ids), role=normalized)
        return AccessScope('deny_all', role=normalized,
                           reason='employee has no person_id mapping')
    return AccessScope('deny_all', role=normalized or None, reason='unknown role')


def allowed_person(person_id, scope: AccessScope) -> bool:
    if scope.mode == 'unrestricted':
        return True
    if scope.mode == 'deny_all':
        return False
    return person_id in scope.person_ids


def forbidden_payload(resource: str) -> dict:
    return {'status': 'forbidden', 'data': [], 'message': '无权访问%s。' % resource,
            'authorization': 'denied'}


def source_owners(con: sqlite3.Connection, source_ids) -> dict[str, set[str]]:
    """source_id -> owning person ids (derived from events; sources carry no owner column)."""
    if not source_ids:
        return {}
    placeholders = ','.join('?' for _ in source_ids)
    rows = con.execute('SELECT source_id, person_id FROM events WHERE source_id IN ('
                       + placeholders + ')', list(source_ids)).fetchall()
    owners: dict[str, set[str]] = {}
    for row in rows:
        owners.setdefault(row['source_id'], set()).add(row['person_id'])
    return owners


def person_ids_for_employee(employee_id, *, db_path=None) -> frozenset[str]:
    """Map a business employee id to archive person ids via an optional table.

    The demo DB has no employee ids, so the table is optional; absence means
    "no mapping", which the caller must treat as deny-all.
    """
    if employee_id is None:
        return frozenset()
    import os
    import sqlite3
    from pathlib import Path as _Path
    if db_path is None:
        db_path = os.environ.get('ARCHIVE_DB_PATH')
        if not db_path:
            db_path = _Path(__file__).resolve().parents[2] / 'archive_data' / 'archive_demo.db'
    try:
        con = sqlite3.connect(_Path(db_path).resolve().as_uri() + '?mode=ro', uri=True)
    except sqlite3.Error:
        return frozenset()
    try:
        rows = con.execute(
            'SELECT person_id FROM person_employee_map WHERE employee_id=?', (int(employee_id),)
        ).fetchall()
    except sqlite3.Error:
        return frozenset()
    finally:
        con.close()
    return frozenset(str(row[0]) for row in rows)

_DENIALS: ContextVar[list | None] = ContextVar('archive_denials', default=None)


def start_denial_log() -> list:
    """Begin a per-request denial log; the caller resets the returned token."""
    log: list = []
    return [log, _DENIALS.set(log)]


def reset_denial_log(token) -> None:
    _DENIALS.reset(token[1])


def record_denial(tool: str, kind: str, ids=None) -> None:
    log = _DENIALS.get()
    if log is None:
        return
    log.append({'tool': tool, 'kind': kind, 'ids': [str(i) for i in (ids or [])]})


def collect_denials() -> list:
    log = _DENIALS.get()
    return list(log) if log else []
