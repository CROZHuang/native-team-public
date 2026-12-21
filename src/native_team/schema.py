"""Add flat-team state without changing tables used by already-open pair clients."""

from contextlib import closing
import os
import sqlite3
import time
import uuid

from .checkouts import has_checkouts
from .store import LedgerTooNew, check_ledger_version, has_model_providers
from .store import SCHEMA_VERSION as VERSION  # when (not) to change it: see store.py

__all__ = ["LedgerTooNew", "VERSION", "available", "migrate"]
AVAILABILITY_TABLE = """CREATE TABLE member_availability (
    member_id TEXT PRIMARY KEY REFERENCES members(id),
    status TEXT NOT NULL CHECK(status IN ('ready','cooldown')),
    resume_after REAL, reason TEXT NOT NULL,
    revision INTEGER NOT NULL, updated REAL NOT NULL, recorded_by TEXT NOT NULL
)"""
QUOTA_TABLE = """CREATE TABLE member_quota (
    member_id TEXT PRIMARY KEY REFERENCES members(id),
    posture TEXT NOT NULL CHECK(posture IN ('unknown','normal','conserve','cooldown')),
    availability_revision INTEGER NOT NULL,
    observations TEXT NOT NULL DEFAULT '[]'
)"""
NATIVE_QUOTA_TABLES = [
    """CREATE TABLE IF NOT EXISTS native_quota_sources (
        member_id TEXT PRIMARY KEY REFERENCES members(id), source_id TEXT NOT NULL,
        provider TEXT NOT NULL, connection TEXT NOT NULL, session_key TEXT NOT NULL,
        account_key TEXT, model TEXT NOT NULL, observed_at REAL NOT NULL,
        received_at REAL NOT NULL, snapshot TEXT NOT NULL, association TEXT NOT NULL DEFAULT 'verified'
    )""",
    """CREATE TABLE IF NOT EXISTS native_quota_policy (
        member_id TEXT PRIMARY KEY REFERENCES members(id), posture TEXT NOT NULL,
        reason TEXT NOT NULL, resets_at REAL, updated REAL NOT NULL,
        evidence_at REAL NOT NULL, blocking_source TEXT, revision INTEGER NOT NULL,
        blocking_windows TEXT NOT NULL DEFAULT '[]'
    )""",
]
# A quota hold the monitor derives (W1) and the posture it last announced (W1b).
# Waits only read it; a missing table means no automatic hold and the old notices.
QUOTA_HOLDS_TABLE = """CREATE TABLE native_quota_holds (
    member_id TEXT PRIMARY KEY REFERENCES members(id), hold_until REAL, kind TEXT,
    binding TEXT NOT NULL DEFAULT '[]', evidence_at REAL, notified_posture TEXT,
    notified_reset REAL, updated REAL NOT NULL
)"""
# Per team member: when it last read the team (peer_sync), and the read its latest
# acknowledgement covered. The since_last_ack digest lists changes after `acked_at`;
# without the table it falls back to delivery timestamps.
SYNC_MARKS_TABLE = """CREATE TABLE peer_sync_marks (
    team_id TEXT NOT NULL REFERENCES peer_teams(id),
    member_id TEXT NOT NULL REFERENCES members(id),
    synced_at REAL, acked_at REAL, PRIMARY KEY(team_id, member_id)
)"""
# Model history from each session's own client only (never shared, standalone or probe
# readings): one row per stretch of one conversation on one model, from its first to its last
# first-hand reading. Consecutive stretches of the same conversation with different models are
# a switch. Only the newest few stretches per member stay.
MODEL_TABLES = [
    """CREATE TABLE IF NOT EXISTS native_model_spans (
        id INTEGER PRIMARY KEY AUTOINCREMENT, member_id TEXT NOT NULL REFERENCES members(id),
        provider TEXT NOT NULL, session_key TEXT NOT NULL, model TEXT NOT NULL,
        first_at REAL NOT NULL, last_at REAL NOT NULL, updated REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS native_model_spans_member ON native_model_spans(member_id, id)",
]
# The model family each member's connection config declared (decision a39903cc). A row exists
# only for an explicit declaration; no row means the client kind's default family. Older code
# never reads it, so it changes nothing those processes do.
MODEL_PROVIDERS_TABLE = """CREATE TABLE member_model_providers (
    member_id TEXT PRIMARY KEY REFERENCES members(id), provider TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'config', created REAL NOT NULL, updated REAL NOT NULL
)"""
RECOVERY_TABLE = """CREATE TABLE native_quota_recovery (
    member_id TEXT PRIMARY KEY REFERENCES members(id), incident TEXT NOT NULL,
    due_at REAL, target TEXT, offered_at REAL, received_at REAL, confirmed_at REAL,
    state TEXT NOT NULL, detail TEXT NOT NULL, watch_count INTEGER NOT NULL,
    updated REAL NOT NULL
)"""
TABLES = [
    """CREATE TABLE peer_teams (
        id TEXT PRIMARY KEY, project TEXT NOT NULL, name TEXT NOT NULL,
        purpose TEXT NOT NULL, created_by TEXT NOT NULL REFERENCES members(id),
        state TEXT NOT NULL DEFAULT 'active', revision INTEGER NOT NULL DEFAULT 1,
        epoch INTEGER NOT NULL DEFAULT 1, request_key TEXT NOT NULL,
        created REAL NOT NULL, updated REAL NOT NULL, UNIQUE(created_by, request_key)
    )""",
    """CREATE TABLE peer_members (
        team_id TEXT NOT NULL REFERENCES peer_teams(id), member_id TEXT NOT NULL REFERENCES members(id),
        lane TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'active',
        paths TEXT NOT NULL DEFAULT '[]', revision INTEGER NOT NULL DEFAULT 1,
        seen_epoch INTEGER NOT NULL DEFAULT 0, acked_epoch INTEGER NOT NULL DEFAULT 0,
        read_seq INTEGER NOT NULL DEFAULT 0, acked_seq INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(team_id, member_id)
    )""",
    """CREATE TABLE peer_boards (
        team_id TEXT NOT NULL, member_id TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
        current TEXT NOT NULL, next_step TEXT NOT NULL, blockers TEXT NOT NULL,
        handoffs TEXT NOT NULL, updated REAL NOT NULL,
        PRIMARY KEY(team_id, member_id),
        FOREIGN KEY(team_id, member_id) REFERENCES peer_members(team_id, member_id)
    )""",
    """CREATE TABLE peer_messages (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
        team_id TEXT NOT NULL REFERENCES peer_teams(id), sender TEXT NOT NULL REFERENCES members(id),
        kind TEXT NOT NULL, body TEXT NOT NULL, request_key TEXT NOT NULL, created REAL NOT NULL,
        UNIQUE(team_id, sender, request_key)
    )""",
    """CREATE TABLE peer_deliveries (
        id TEXT PRIMARY KEY, message_id TEXT NOT NULL REFERENCES peer_messages(id),
        recipient TEXT NOT NULL REFERENCES members(id), state TEXT NOT NULL DEFAULT 'pending',
        detail TEXT NOT NULL DEFAULT '', received_at REAL, acked_at REAL,
        UNIQUE(message_id, recipient)
    )""",
    """CREATE TABLE peer_tasks (
        id TEXT PRIMARY KEY, team_id TEXT NOT NULL REFERENCES peer_teams(id),
        created_by TEXT NOT NULL REFERENCES members(id), owner TEXT NOT NULL REFERENCES members(id),
        reviewer TEXT NOT NULL REFERENCES members(id), brief TEXT NOT NULL, acceptance TEXT NOT NULL,
        paths TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL DEFAULT 'ready',
        revision INTEGER NOT NULL DEFAULT 1, rounds INTEGER NOT NULL DEFAULT 0,
        instruction TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '',
        evidence TEXT NOT NULL DEFAULT '', handoff_needed INTEGER NOT NULL DEFAULT 0,
        reviewer_handoff_needed INTEGER NOT NULL DEFAULT 0,
        request_key TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
        UNIQUE(team_id, created_by, request_key), CHECK(owner != reviewer)
    )""",
    """CREATE TABLE peer_decisions (
        id TEXT PRIMARY KEY, team_id TEXT NOT NULL REFERENCES peer_teams(id),
        proposed_by TEXT NOT NULL REFERENCES members(id), topic TEXT NOT NULL,
        proposal TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'proposed',
        revision INTEGER NOT NULL DEFAULT 1, request_key TEXT NOT NULL, created REAL NOT NULL,
        supersedes TEXT REFERENCES peer_decisions(id), authority TEXT NOT NULL DEFAULT '',
        UNIQUE(team_id, proposed_by, request_key)
    )""",
    """CREATE TABLE peer_task_history (
        task_id TEXT NOT NULL REFERENCES peer_tasks(id), revision INTEGER NOT NULL,
        actor TEXT NOT NULL REFERENCES members(id), kind TEXT NOT NULL,
        snapshot TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(task_id, revision)
    )""",
    """CREATE TABLE peer_votes (
        decision_id TEXT NOT NULL REFERENCES peer_decisions(id), member_id TEXT NOT NULL REFERENCES members(id),
        response TEXT, note TEXT NOT NULL DEFAULT '', updated REAL,
        PRIMARY KEY(decision_id, member_id)
    )""",
    """CREATE TABLE wake_batches (
        id TEXT PRIMARY KEY, recipient TEXT NOT NULL REFERENCES members(id),
        state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created REAL NOT NULL, updated REAL NOT NULL
    )""",
    """CREATE TABLE wake_items (
        batch_id TEXT NOT NULL REFERENCES wake_batches(id), origin TEXT NOT NULL,
        item_id TEXT NOT NULL, PRIMARY KEY(batch_id, origin, item_id)
    )""",
    "CREATE INDEX peer_delivery_inbox ON peer_deliveries(recipient, received_at, state)",
    "CREATE INDEX peer_task_owner ON peer_tasks(owner, state)",
]


def available(db):
    """Whether the flat-team schema is in place; False before migration.

    A ledger upgraded by newer code raises LedgerTooNew instead of looking unmigrated.
    """
    return check_ledger_version(db) == VERSION


def has_availability(db):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='member_availability'"
        ).fetchone()
        is not None
    )


def has_quota(db):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='member_quota'"
        ).fetchone()
        is not None
    )


def has_native_quota(db):
    return (
        db.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('native_quota_sources','native_quota_policy')"
        ).fetchone()[0]
        == 2
    )


def has_recovery(db):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_quota_recovery'"
        ).fetchone()
        is not None
    )


def has_quota_holds(db):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_quota_holds'"
        ).fetchone()
        is not None
    )


def has_sync_marks(db):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='peer_sync_marks'"
        ).fetchone()
        is not None
    )


def has_model_history(db):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_model_spans'"
        ).fetchone()
        is not None
    )


def has_task_changes(db):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='peer_task_changes'"
        ).fetchone()
        is not None
    )


def has_active_delivery_guard(db):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='active_peer_delivery'"
        ).fetchone()
        is not None
    )


def verified_backup(store, prefix):
    """Copy the ledger into <state>/backups while the caller holds the writer lock.

    The copy uses a separate read connection, so backup() never runs on the connection
    that holds the write transaction. It must pass SQLite's integrity check and keep
    every table's row count, or it is removed and the error propagates.
    """
    directory = store.state / "backups"
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    backup = directory / f"{prefix}-{int(time.time())}-{uuid.uuid4().hex[:8]}.sqlite3"
    os.close(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        with (
            closing(sqlite3.connect(store.path)) as source,
            closing(sqlite3.connect(backup)) as target,
        ):
            source.backup(target)
            if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Ledger backup integrity check failed")
            for (table,) in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ):
                quoted = '"' + table.replace('"', '""') + '"'
                if (
                    source.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
                    != target.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
                ):
                    raise ValueError("Ledger backup record count differs")
    except Exception:
        backup.unlink(missing_ok=True)
        raise
    return backup


def migrate(store):
    """Explicit, idempotent migration; a stable live backup precedes all DDL."""
    backup = None
    with store.transaction() as db:
        version = check_ledger_version(db)  # never touch a ledger from newer code
        if (
            version == VERSION
            and has_availability(db)
            and has_quota(db)
            and has_native_quota(db)
            and has_recovery(db)
            and has_quota_holds(db)
            and has_sync_marks(db)
            and has_task_changes(db)
            and has_model_history(db)
            and has_checkouts(db)
            and has_model_providers(db)
            and has_active_delivery_guard(db)
            and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='reset_task_checkout'"
            ).fetchone()
        ):
            return None
        if version not in (0, VERSION):
            raise ValueError(f"Unsupported ledger schema version {version}")
        # The writer lock above freezes changes while a separate connection copies the WAL.
        backup = verified_backup(store, "before-native-team")
        if version == 0:
            for statement in TABLES:
                db.execute(statement)
        if not has_availability(db):
            db.execute(AVAILABILITY_TABLE)
        if not has_quota(db):
            db.execute(QUOTA_TABLE)
        if not has_native_quota(db):
            for statement in NATIVE_QUOTA_TABLES:
                db.execute(statement)
        if not has_recovery(db):
            db.execute(RECOVERY_TABLE)
        if not has_quota_holds(db):
            db.execute(QUOTA_HOLDS_TABLE)
        if not has_sync_marks(db):
            db.execute(SYNC_MARKS_TABLE)
        if not has_checkouts(db):
            db.execute("""CREATE TABLE IF NOT EXISTS member_checkouts(member_id TEXT PRIMARY KEY REFERENCES members(id),
                checkout TEXT NOT NULL, branch TEXT NOT NULL DEFAULT '', updated REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS task_checkouts(task_id TEXT PRIMARY KEY REFERENCES peer_tasks(id),
                checkout TEXT NOT NULL, branch TEXT NOT NULL DEFAULT '', updated REAL NOT NULL)""")
        # Old MCP processes also transfer and claim work. Clear stale locations
        # inside their transaction; new clients record the verified location after claiming.
        db.execute("""CREATE TRIGGER IF NOT EXISTS reset_task_checkout AFTER UPDATE OF owner,state ON peer_tasks
            WHEN NEW.owner != OLD.owner OR (NEW.state='working' AND OLD.state!='working')
            BEGIN DELETE FROM task_checkouts WHERE task_id=NEW.id; END""")
        # Already-open clients still expand broadcasts to the full roster. Reject
        # named-only sends and skip individual inactive rows for shared events.
        db.execute("""CREATE TRIGGER IF NOT EXISTS active_peer_delivery
            BEFORE INSERT ON peer_deliveries
            WHEN EXISTS (
                SELECT 1 FROM peer_messages m JOIN peer_members p ON p.team_id=m.team_id
                WHERE m.id=NEW.message_id AND p.member_id=NEW.recipient AND p.state!='active'
            )
            BEGIN
                SELECT CASE WHEN kind IN ('direct', 'handoff')
                    THEN RAISE(ABORT, 'Cannot send to an inactive team member')
                    ELSE RAISE(IGNORE) END
                FROM peer_messages WHERE id=NEW.message_id;
            END""")
        if not has_task_changes(db):
            db.execute("""CREATE TABLE peer_task_changes(task_id TEXT NOT NULL REFERENCES peer_tasks(id),
                revision INTEGER NOT NULL, manifest TEXT NOT NULL, created REAL NOT NULL,
                PRIMARY KEY(task_id,revision))""")
        if not has_model_history(db):
            for statement in MODEL_TABLES:
                db.execute(statement)
        if not has_model_providers(db):
            db.execute(MODEL_PROVIDERS_TABLE)
        db.execute(f"PRAGMA user_version={VERSION}")
    return backup
