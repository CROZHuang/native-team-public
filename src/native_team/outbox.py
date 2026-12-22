"""One durable wake per native Codex recipient, across old and flat-team work."""

import json
import time

from .quota_store import applicable
from .schema import available, has_native_quota
from .store import TeamError, new_id
from .availability import message_time, read_availability

# Only ordinary updates can wait for the current conversation to read them.
SELF_RECEIPT_SECONDS = 30.0
ORDINARY_MESSAGES = frozenset({"direct", "user_instruction", "milestone"})


def _can_wait_for_receipt(db, actor, row):
    """Keep urgent and unrecognized events immediate, independent of message text."""
    if row["kind"] != "task":
        return row["kind"] in ORDINARY_MESSAGES
    # Resolve the exact event written by PeerTasks._record in this team.
    key = row["request_key"]
    if not isinstance(key, str) or not key.startswith("task:"):
        return False
    task_id, _, revision = key[5:].partition(":")
    # Bind the revision as text. Unknown or noncanonical keys should wake normally,
    # even if their revision would overflow a SQLite integer.
    event = db.execute(
        """SELECT h.revision FROM peer_task_history h
           JOIN peer_tasks t ON t.id=h.task_id
           WHERE h.task_id=? AND h.revision=? AND t.team_id=?
             AND ((h.kind='review' AND t.reviewer=? AND t.reviewer_handoff_needed=0)
               OR (h.kind='accept' AND t.state='accepted' AND t.revision=h.revision
                   AND ? IN (t.owner, t.created_by)))""",
        (task_id, revision, row["team_id"], actor, actor),
    ).fetchone()
    return event is not None and str(event["revision"]) == revision


def _defer_peer_wake(db, actor, availability, legacy, peers, stamp):
    """Apply the same eligibility rules before and inside the reservation transaction."""
    if legacy:
        return False
    conserve = availability["posture"] == "conserve"
    for row in peers:
        if conserve and row["kind"] == "milestone":
            continue  # Retain FYIs for the next actionable wake.
        created = message_time(row["msg_created"])
        if created is None:
            return False
        # Each unread event has its own fixed deadline, even across teams and
        # restarts. Allow only the ~20 ms ordering adjustment by _after_latest_ack.
        if not -0.021 <= stamp - created < SELF_RECEIPT_SECONDS:
            return False
        if not _can_wait_for_receipt(db, actor, row):
            return False
    return True


def _codex_reset_still_ahead(db, actor, availability, stamp):
    """Defer waking an expired explicit cooldown if verified quota readings show resets_at is still ahead."""
    if (
        availability.get("status") != "cooldown"
        or not availability.get("resume_due")
        or not has_native_quota(db)
    ):
        return False
    own = db.execute(
        "SELECT * FROM native_quota_sources WHERE member_id=? AND provider='codex' AND association='verified'",
        (actor,),
    ).fetchone()
    if own is None:
        return False
    sources = [own]
    if own["account_key"]:
        sources = db.execute(
            "SELECT * FROM native_quota_sources WHERE provider='codex' AND association='verified' AND (member_id=? OR account_key=?)",
            (actor, own["account_key"]),
        ).fetchall()
    newest = max(sources, key=lambda r: r["observed_at"])
    try:
        meta = json.loads(newest["snapshot"])
    except (ValueError, TypeError):
        return False
    ordinary_blocked = meta.get("ordinary_allowed") is False
    for window in meta.get("windows", []):
        if not isinstance(window, dict) or not applicable(window, "codex", own["model"]):
            continue
        reset = window.get("resets_at")
        exhausted = (
            ordinary_blocked
            or bool(window.get("blocked"))
            or window.get("remaining") == 0
        )
        if exhausted and isinstance(reset, (int, float)) and reset > stamp:
            return True
    return False


class Outbox:
    def __init__(self, store):
        self.store, self.state = store, store.state

    def recipients(self):
        with self.store.readonly() as db:
            result = {
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT w.lead FROM work w JOIN members m ON m.id=w.lead WHERE w.state='active' AND m.provider='codex'"
                )
            }
            if available(db):
                result.update(
                    r[0]
                    for r in db.execute(
                        "SELECT DISTINCT p.member_id FROM peer_members p JOIN peer_teams t ON t.id=p.team_id JOIN members m ON m.id=p.member_id WHERE p.state='active' AND m.provider='codex' AND (t.state='active' OR EXISTS(SELECT 1 FROM peer_messages msg JOIN peer_deliveries d ON d.message_id=msg.id WHERE msg.team_id=t.id AND msg.kind='lifecycle' AND d.recipient=p.member_id AND d.received_at IS NULL))"
                    )
                )
            return result

    def watch_work(self, actor):
        self.store.watch_work(actor)

    def reserve_notice(self, actor):
        with self.store.readonly() as db:
            modern = available(db)
            stamp = time.time()
            availability = read_availability(db, actor, now=stamp)
            if availability["held"] or _codex_reset_still_ahead(
                db, actor, availability, stamp
            ):
                return None
            if modern:
                legacy_states = [
                    row[0]
                    for row in db.execute(
                        "SELECT n.state FROM notices n JOIN work w ON w.id=n.work_id WHERE n.recipient=? AND n.received_at IS NULL AND w.state='active' AND n.state IN ('pending','sending','queued','queued_warning','uncertain')",
                        (actor,),
                    )
                ]
                peer_rows = db.execute(
                    "SELECT d.state,msg.kind,msg.team_id,msg.request_key,msg.created AS msg_created FROM peer_deliveries d JOIN peer_messages msg ON msg.id=d.message_id JOIN peer_members p ON p.team_id=msg.team_id AND p.member_id=d.recipient JOIN peer_teams t ON t.id=msg.team_id WHERE d.recipient=? AND d.received_at IS NULL AND p.state='active' AND (t.state='active' OR msg.kind='lifecycle') AND d.state IN ('pending','sending','queued','queued_warning','uncertain')",
                    (actor,),
                ).fetchall()
                if not legacy_states and not peer_rows:
                    return None
                if any(s != "pending" for s in legacy_states) or any(
                    r["state"] != "pending" for r in peer_rows
                ):
                    return None
                if _defer_peer_wake(
                    db, actor, availability, legacy_states, peer_rows, stamp
                ):
                    return None
            else:
                if not db.execute(
                    "SELECT 1 FROM notices n JOIN work w ON w.id=n.work_id WHERE n.recipient=? AND n.state='pending' AND n.received_at IS NULL AND w.state='active' LIMIT 1",
                    (actor,),
                ).fetchone():
                    return None
        if not modern:
            return self.store.reserve_notice(actor)
        with self.store.transaction() as db:
            member = self.store.member(db, actor, "codex")
            # Recheck under the same writer transaction that reserves the send. A cooldown,
            # peer_sync receipt, or change in the oldest unread event between inspections
            # must be decided atomically before inserting a wake batch.
            stamp = time.time()
            availability = read_availability(db, actor, now=stamp)
            if availability["held"] or _codex_reset_still_ahead(
                db, actor, availability, stamp
            ):
                return None
            # An accepted or uncertain native enqueue may still wake the same conversation.
            # New messages remain durable but do not produce a storm while receipt is unknown.
            legacy = db.execute(
                "SELECT n.* FROM notices n JOIN work w ON w.id=n.work_id WHERE n.recipient=? AND n.received_at IS NULL AND w.state='active' AND n.state IN ('pending','sending','queued','queued_warning','uncertain') ORDER BY n.created",
                (actor,),
            ).fetchall()
            peers = db.execute(
                "SELECT d.*,msg.kind,msg.team_id,msg.request_key,msg.created AS msg_created FROM peer_deliveries d JOIN peer_messages msg ON msg.id=d.message_id JOIN peer_members p ON p.team_id=msg.team_id AND p.member_id=d.recipient JOIN peer_teams t ON t.id=msg.team_id WHERE d.recipient=? AND d.received_at IS NULL AND p.state='active' AND (t.state='active' OR msg.kind='lifecycle') AND d.state IN ('pending','sending','queued','queued_warning','uncertain') ORDER BY msg.seq",
                (actor,),
            ).fetchall()
            if any(row["state"] != "pending" for row in [*legacy, *peers]):
                return None
            if _defer_peer_wake(
                db, actor, availability, legacy, peers, stamp
            ):
                return None
            items = [("legacy", row["id"]) for row in legacy[:200]] + [
                ("peer", row["id"]) for row in peers[:200]
            ]
            if not items:
                return None
            identity = new_id()
            db.execute(
                "INSERT INTO wake_batches(id,recipient,state,created,updated) VALUES(?,?,'sending',?,?)",
                (identity, actor, stamp, stamp),
            )
            for origin, item in items:
                table = "notices" if origin == "legacy" else "peer_deliveries"
                db.execute(
                    f"UPDATE {table} SET state='sending' WHERE id=? AND state='pending'",
                    (item,),
                )
                db.execute(
                    "INSERT INTO wake_items VALUES(?,?,?)", (identity, origin, item)
                )
            return {"id": identity, "native_id": member["native_id"]}

    def notice_result(self, notice_id, state, detail):
        if state not in {"queued", "queued_warning", "uncertain", "failed"}:
            raise TeamError("Unsupported notification result")
        with self.store.transaction() as db:
            batch = (
                db.execute(
                    "SELECT 1 FROM wake_batches WHERE id=?", (notice_id,)
                ).fetchone()
                if available(db)
                else None
            )
            if batch:
                db.execute(
                    "UPDATE wake_batches SET state=?,detail=?,updated=? WHERE id=? AND state='sending'",
                    (state, detail, time.time(), notice_id),
                )
                for item in db.execute(
                    "SELECT * FROM wake_items WHERE batch_id=?", (notice_id,)
                ):
                    table = (
                        "notices" if item["origin"] == "legacy" else "peer_deliveries"
                    )
                    db.execute(
                        f"UPDATE {table} SET state=?,detail=? WHERE id=? AND state='sending'",
                        (state, detail, item["item_id"]),
                    )
        if not batch:
            self.store.notice_result(notice_id, state, detail)

    def recover_notices(self, actor):
        self.store.recover_notices(actor)
        with self.store.transaction() as db:
            if available(db):
                detail = "Sender stopped during native enqueue; inspect receipt before retrying"
                db.execute(
                    "UPDATE peer_deliveries SET state='uncertain',detail=? WHERE recipient=? AND state='sending'",
                    (detail, actor),
                )
                db.execute(
                    "UPDATE wake_batches SET state='uncertain',detail=?,updated=? WHERE recipient=? AND state='sending'",
                    (detail, time.time(), actor),
                )
