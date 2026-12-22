"""Durable RCS session shared by the Odoo workers of one company."""

import json
import time
from contextlib import contextmanager
from uuid import uuid4

from .protocol import RcsError

SESSION = "odoo_agv.session"
# A rotation can take two HTTP calls (refresh, then login on an expired refresh).
CLAIM_SECONDS = 60
WAIT_SECONDS = 25
RETRY_SECONDS = 30


def clear_session(cr, params):
    cr.execute("DELETE FROM ir_config_parameter WHERE key = %s", (params.key(SESSION),))


def _valid_state(state):
    if not isinstance(state, dict):
        return False

    def timestamp(name):
        value = state.get(name)
        return isinstance(value, (float, int)) and 0 <= value < 1e12

    if state.keys() == {"owner", "busy_until"}:
        return isinstance(state["owner"], str) and timestamp("busy_until")
    if state.keys() == {"retry_after"}:
        return timestamp("retry_after")
    return (
        state.keys() == {"access_token", "refresh_token", "expires_at"}
        and isinstance(state["access_token"], str) and bool(state["access_token"])
        and isinstance(state["refresh_token"], str) and timestamp("expires_at")
    )


class SessionStore:
    """Only this store accesses the session key. Bypass the ORM's parameter cache.

    Use a separate, short transaction for each change. A rollback of an order
    must never resurrect a refresh token already consumed by RCS-Web.
    """

    def __init__(self, registry, params):
        self.registry = registry
        self.company = params.company_id
        self.key = params.key(SESSION)
        self.prefix = params.key("odoo_agv.")
        names = ("rcs_url", "site_code", "rcs_user", "rcs_password")
        self.config = {
            self.prefix + name: params.get_str("odoo_agv." + name) or ""
            for name in names
        }

    def setting(self, name):
        return self.config[self.prefix + name]

    @contextmanager
    def locked(self):
        with self.registry.cursor() as cr:
            # Odoo normally uses REPEATABLE READ. Re-read after acquiring the
            # lock so a waiter sees the previous worker's committed result.
            cr.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            cr.execute("SELECT pg_advisory_xact_lock(hashtext('odoo_agv.session'), %s)", (self.company,))
            cr.execute("""
                SELECT key, value, id, xmin::text FROM ir_config_parameter
                 WHERE key = ANY(%s) ORDER BY id
            """, ([*self.config, self.key],))
            rows = cr.fetchall()
            current = {key: value or "" for key, value, _, _ in rows}
            if any(current.get(key, "") != value for key, value in self.config.items()):
                raise RcsError("RCS-Web connection settings changed", "login")
            # Bind to the configuration rows, including changes made outside
            # the settings page. Never put a password in the session record.
            revision = [[i, tx] for key, _, i, tx in rows if key != self.key]
            try:
                record = json.loads(current.get(self.key) or "{}")
            except ValueError:
                record = {}
            state = record.get("session") if isinstance(record, dict) and record.get("config") == revision else None
            if not _valid_state(state):
                state = {}
            before = state.copy()
            yield state
            if state != before:
                cr.execute("""
                    INSERT INTO ir_config_parameter (key, value, create_date, write_date)
                    VALUES (%s, %s, NOW(), NOW())
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, write_date = NOW()
                """, (self.key, json.dumps({"config": revision, "session": state})))


def access_token(store, exchange, rejected=None):
    """Spend a refresh token at most once, including on timeouts and crashes."""
    deadline = time.monotonic() + WAIT_SECONDS
    owner = uuid4().hex
    while True:
        with store.locked() as state:
            now = time.time()
            token = state.get("access_token")
            if token and token != rejected and state["expires_at"] > now:
                return token
            if state.get("retry_after", 0) > now:
                raise RcsError("RCS-Web authentication temporarily unavailable", "login")
            if state.get("busy_until", 0) <= now:
                refresh = state.get("refresh_token")
                # Commit the claim *without* the old token before sending it.
                # After a crash the next worker can log in once the claim expires.
                state.clear()
                state.update(owner=owner, busy_until=now + CLAIM_SECONDS)
                break
        if time.monotonic() >= deadline:
            raise RcsError("RCS-Web authentication still in progress", "login")
        time.sleep(0.1)

    # Keep network I/O outside the transaction and the advisory lock.
    try:
        pair = exchange(refresh)
    except RcsError:
        with store.locked() as state:
            if state.get("owner") == owner:
                state.clear()
                state["retry_after"] = time.time() + RETRY_SECONDS
        raise
    with store.locked() as state:
        if state.get("owner") != owner:
            raise RcsError("RCS-Web session changed during authentication", "login")
        state.clear()
        state.update(pair)
    return pair["access_token"]
