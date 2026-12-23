"""Portable end-to-end checks for receipt opportunities and the native send boundary."""

import sqlite3
import unittest
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from native_team import notifications
from native_team.outbox import Outbox
from native_team.schema import available
from native_team.store import Store
from test_review_wake import ReviewWakeFixture


class LegacyNoticeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = Store(root / "legacy")
        self.outbox = Outbox(self.store)
        self.actor = self.store.join("codex", "worker", root, str(uuid.uuid4()))["id"]
        self.peer = self.store.join("agy", "peer", root)["id"]
        self.work = self.store.start(self.actor, "Review", "Evidence", "Next", "work")
        with self.store.readonly() as db:
            self.assertFalse(available(db))

    def reserve_report(self, key):
        task = self.store.assign(
            self.actor, self.work["id"], "peer", "Check", "Report", key
        )
        claim = self.store.take(self.peer)
        self.store.report(self.peer, task["id"], claim["revision"], "Done", "Observed")
        notice = self.outbox.reserve_notice(self.actor)
        self.assertIsNotNone(notice)
        self.assertEqual(notice["assignment_id"], task["id"])
        return notice

    def test_two_distinct_unmigrated_reports_keep_independent_wakes(self):
        for key in ("first", "second"):
            notice = self.reserve_report(key)
            self.assertTrue(self.outbox.confirm_notice(self.actor, notice))
            self.outbox.notice_result(notice["id"], "queued", "Accepted")
        self.assertIsNone(self.outbox.reserve_notice(self.actor))

    def test_unmigrated_report_read_before_send_is_suppressed(self):
        notice = self.reserve_report("read")
        self.store.receive(self.actor)
        self.assertFalse(self.outbox.confirm_notice(self.actor, notice))
        self.assertEqual(
            self.store.status(self.actor)["notifications"][0]["state"], "suppressed"
        )
        self.assertIsNone(self.outbox.reserve_notice(self.actor))


class ConversationTests(ReviewWakeFixture):
    @property
    def actor(self):
        return self.members["code3"]

    def message(self, sender, at, key, *, target="code3", kind="direct", team=None):
        with patch("time.time", return_value=at):
            return self.peers.message(
                self.members[sender],
                team or self.team["id"],
                kind,
                "No urgency derived from this text",
                key,
                None if kind == "user_instruction" else [target],
            )

    def exchange(self, *, start=1000.0, delay=125.0, kind="direct", key="exchange"):
        self.message("code3", start, key, target="agy1", kind=kind)
        with patch("time.time", return_value=start + 21):
            self.sync("agy1")
        return self.message("agy1", start + delay, key + "-reply")

    def outcome(self, response="agree", *, delay=252.0):
        with patch("time.time", return_value=1000.0):
            proposal = self.decisions.propose(
                self.actor,
                self.team["id"],
                "Plan",
                "Review",
                ["code3", "agy1"],
                "proposal",
            )
            self.sync("agy1")
        with patch("time.time", return_value=1013.0):
            voted = self.decisions.respond(
                self.actor, proposal["id"], 1, "agree", "Checked"
            )
        with patch("time.time", return_value=1000.0 + delay):
            self.decisions.respond(
                self.members["agy1"],
                proposal["id"],
                voted["revision"],
                response,
                "Checked",
            )

    def test_replies_read_after_the_ordinary_deadline_never_queue(self):
        for key, start, delay, read_after, kind in (
            ("shared", 1000.0, 125.0, 51.0, "user_instruction"),
            ("pair", 2000.0, 259.0, 120.0, "direct"),
        ):
            with self.subTest(kind=kind):
                event = self.exchange(start=start, delay=delay, kind=kind, key=key)
                at = event["created"]
                for elapsed in (0, 30, read_after - 0.01):
                    self.assertIsNone(self.reserve_at(self.actor, at + elapsed))
                with patch("time.time", return_value=at + read_after):
                    page = self.peers.sync(self.actor, self.team["id"])
                    self.assertEqual([m["id"] for m in page["messages"]], [event["id"]])
                self.assertIsNone(self.reserve_at(self.actor, at + 211))
                self.assertEqual(self.wake_batch_count(self.actor), 0)
                self.sync("code3")

    def test_agreement_read_by_its_proposer_at_189s_never_queues(self):
        self.outcome()
        for elapsed in (0, 30, 188.9):
            self.assertIsNone(self.reserve_at(self.actor, 1252 + elapsed))
        with patch("time.time", return_value=1441.0):
            self.assertEqual(self.sync("code3")["messages"][0]["kind"], "decision")
        self.assertIsNone(self.reserve_at(self.actor, 1500))
        self.assertEqual(self.wake_batch_count(self.actor), 0)

    def test_unread_agreement_wakes_at_its_cap_but_an_observer_wakes_now(self):
        self.outcome()
        self.assertIsNotNone(self.reserve_at(self.members["code2"], 1252))
        self.assertIsNone(self.reserve_at(self.actor, 1461.99))
        self.assertIsNotNone(self.reserve_at(self.actor, 1462))

    def test_dispute_even_on_own_proposal_is_immediate(self):
        self.outcome("object")
        self.assertIsNotNone(self.reserve_at(self.actor, 1252))

    def test_stale_agreement_is_immediate(self):
        self.outcome(delay=301)
        self.assertIsNotNone(self.reserve_at(self.actor, 1301))

    def test_unrecognized_decision_revision_cannot_defer(self):
        self.outcome()
        with self.store.transaction() as db:
            db.execute(
                "UPDATE peer_messages SET request_key=request_key || '0' WHERE kind='decision'"
            )
        self.assertIsNotNone(self.reserve_at(self.actor, 1252))

    def test_same_title_no_vote_on_this_proposal_wakes_immediately(self):
        with patch("time.time", return_value=1000.0):
            first = self.decisions.propose(
                self.actor, self.team["id"], "Plan", "One", ["code3", "agy1"], "first"
            )
            other = self.decisions.propose(
                self.actor, self.team["id"], "Plan", "Two", ["agy1"], "second"
            )
            self.sync("agy1")
        with patch("time.time", return_value=1010.0):
            self.decisions.respond(self.actor, first["id"], 1, "agree", "First only")
        with patch("time.time", return_value=1020.0):
            self.decisions.respond(
                self.members["agy1"], other["id"], 1, "agree", "Second"
            )
        self.assertIsNotNone(self.reserve_at(self.actor, 1020.0))

    def test_handoff_read_before_reply_includes_five_minute_boundary(self):
        self.exchange(kind="handoff", delay=300.0)
        self.assertIsNone(self.reserve_at(self.actor, 1509.999))
        self.assertIsNotNone(self.reserve_at(self.actor, 1510.0))

    def test_steady_traffic_and_restart_cannot_push_the_first_deadline(self):
        self.exchange()
        for i, at in enumerate((1155, 1210, 1290, 1334.99)):
            self.message("agy1", at, str(i))
            self.assertIsNone(self.reserve_at(self.actor, at))
        restarted = Outbox(self.store)
        restarted.recover_notices(self.actor)
        batch = self.reserve_at(self.actor, 1335, outbox=restarted)
        self.assertEqual(len(self.batch_items(batch["id"])), 5)
        restarted.notice_result(batch["id"], "uncertain", "No confirmation")
        self.message("agy1", 1340, "new")
        self.assertIsNone(self.reserve_at(self.actor, 2000))

    def test_later_outbound_or_late_read_cannot_extend_an_existing_window(self):
        self.message("code3", 900, "not-seen", target="agy1")
        self.message("agy1", 1000, "unrelated")
        self.message("code3", 1010, "after", target="agy1")
        with patch("time.time", return_value=1015):
            self.sync("agy1")
        self.assertIsNotNone(self.reserve_at(self.actor, 1030))

    def test_old_exchange_and_other_sender_keep_the_ordinary_deadline(self):
        self.exchange(delay=300.01)
        self.assertIsNotNone(self.reserve_at(self.actor, 1330.01))
        self.sync("code3")
        self.exchange(start=2000, key="again")
        self.message("agy2", 2130, "another")
        self.assertIsNone(self.reserve_at(self.actor, 2159.99))
        self.assertIsNotNone(self.reserve_at(self.actor, 2160))

    def test_other_team_keeps_its_deadline_and_unread_tail_survives(self):
        second = self.peers.create(
            self.members["agy1"],
            "Other",
            "Separate inbox",
            list(self.members),
            "second",
        )["id"]
        for alias in self.members:
            self.sync(alias, second)
        self.exchange()
        self.message("agy1", 1126, "other", team=second)
        with patch("time.time", return_value=1145):
            self.sync("code3")
        self.assertIsNone(self.reserve_at(self.actor, 1155.99))
        batch = self.reserve_at(self.actor, 1156)
        self.assertEqual(len(self.batch_items(batch["id"])), 1)

    def test_urgent_interrupts_even_a_recent_exchange(self):
        self.exchange()
        self.message("agy1", 1126, "urgent", kind="blocker")
        batch = self.reserve_at(self.actor, 1126)
        self.assertEqual(len(self.batch_items(batch["id"])), 2)

    def test_only_the_page_actually_read_is_suppressed(self):
        self.exchange()
        self.message("agy1", 1130, "second")
        with patch("time.time", return_value=1200):
            first = self.peers.sync(self.actor, self.team["id"], limit=1)
            self.assertTrue(first["more"])
        self.assertIsNone(self.reserve_at(self.actor, 1339))
        batch = self.reserve_at(self.actor, 1340)
        self.assertEqual(len(self.batch_items(batch["id"])), 1)


class LastCheckTests(ReviewWakeFixture):
    def setUp(self):
        super().setUp()
        self.actor = self.members["code3"]
        self.clock = patch("time.time", return_value=1000.0)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)

    def send(self, key, kind="handoff"):
        self.peers.message(
            self.members["agy1"], self.team["id"], kind, "Action", key, ["code3"]
        )

    def states(self):
        with self.store.readonly() as db:
            return [
                row[0]
                for row in db.execute(
                    """SELECT d.state FROM peer_deliveries d
                       JOIN peer_messages m ON m.id=d.message_id
                       WHERE d.recipient=? AND m.kind IN ('direct','handoff')
                       ORDER BY m.seq""",
                    (self.actor,),
                )
            ]

    def dispatch(self, after_reserve):
        worker = notifications.Dispatcher(self.outbox, self.actor, self.root / "fake")
        reserve = self.outbox.reserve_notice

        def intercept(actor):
            notice = reserve(actor)
            if notice:
                after_reserve()
            return notice

        with (
            patch.object(self.outbox, "reserve_notice", side_effect=intercept),
            patch.object(
                notifications, "send", return_value=("queued", "OK")
            ) as enqueue,
            patch.object(
                worker.stopping, "wait", side_effect=lambda _: worker.stopping.set()
            ),
        ):
            worker.run()
        self.assertIsNone(worker.failure)
        return enqueue.call_count

    def test_receipt_between_reservation_and_native_call_is_silent(self):
        self.send("first")
        self.assertEqual(
            self.dispatch(lambda: self.peers.sync(self.actor, self.team["id"])), 0
        )
        self.assertEqual(self.states(), ["suppressed"])
        self.outbox.recover_notices(self.actor)
        with self.store.readonly() as db:
            self.assertEqual(
                db.execute("SELECT state FROM wake_batches").fetchone()[0], "suppressed"
            )
        self.send("fresh")
        self.assertEqual(self.dispatch(lambda: None), 1)

    def test_partial_page_releases_remaining_fresh_message_to_its_deadline(self):
        self.send("urgent")
        self.send("later", kind="direct")
        self.assertEqual(
            self.dispatch(
                lambda: self.peers.sync(self.actor, self.team["id"], limit=1)
            ),
            0,
        )
        self.assertEqual(self.states(), ["suppressed", "pending"])
        self.now.return_value = 1030
        self.assertEqual(self.dispatch(lambda: None), 1)
        self.assertEqual(self.states(), ["suppressed", "queued"])

    def test_partial_page_still_sends_for_another_urgent_item(self):
        self.send("one")
        self.send("two")
        self.assertEqual(
            self.dispatch(
                lambda: self.peers.sync(self.actor, self.team["id"], limit=1)
            ),
            1,
        )
        self.assertEqual(self.states(), ["suppressed", "queued"])

    def test_hold_before_native_send_leaves_unread_pending_until_resume(self):
        self.send("action")
        self.assertEqual(
            self.dispatch(
                lambda: self.availability.set(
                    self.actor, 0, "cooldown", "Reset", 1500.0
                )
            ),
            0,
        )
        self.assertEqual(self.states(), ["pending"])
        self.now.return_value = 1499
        self.assertIsNone(self.outbox.reserve_notice(self.actor))
        self.now.return_value = 1500
        self.assertEqual(self.dispatch(lambda: None), 1)

    def test_membership_withdrawn_after_reservation_stays_silent(self):
        self.send("before")
        self.assertEqual(
            self.dispatch(
                lambda: self.peers.update_member(
                    self.actor, self.team["id"], "code3", 1, state="inactive"
                )
            ),
            0,
        )
        self.assertEqual(self.states(), ["pending"])
        self.assertIsNone(self.outbox.reserve_notice(self.actor))

    def test_preflight_lock_retries_only_the_unsent_notice(self):
        self.send("action")
        worker = notifications.Dispatcher(self.outbox, self.actor, self.root / "fake")
        confirm = self.outbox.confirm_notice
        calls = []

        def busy_once(actor, notice):
            calls.append(notice["id"])
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return confirm(actor, notice)

        with (
            patch.object(self.outbox, "confirm_notice", side_effect=busy_once),
            patch.object(
                notifications, "send", return_value=("queued", "OK")
            ) as enqueue,
            patch.object(worker.stopping, "wait") as wait,
        ):
            wait.side_effect = (
                lambda _: worker.stopping.set() if wait.call_count >= 2 else None
            )
            worker.run()
        self.assertIsNone(worker.failure)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(enqueue.call_count, 1)
        self.assertEqual(self.states(), ["queued"])

    def test_shutdown_during_confirmation_backoff_returns_unsent_work(self):
        self.send("action")
        worker = notifications.Dispatcher(self.outbox, self.actor, self.root / "fake")
        confirm = self.outbox.confirm_notice

        def locked(actor, notice, **options):
            if not options:
                raise sqlite3.OperationalError("database is locked")
            return confirm(actor, notice, **options)

        with (
            patch.object(self.outbox, "confirm_notice", side_effect=locked),
            patch.object(notifications, "send") as enqueue,
            patch.object(
                worker.stopping, "wait", side_effect=lambda _: worker.stopping.set()
            ),
        ):
            worker.run()
        enqueue.assert_not_called()
        self.assertEqual(self.states(), ["pending"])
        self.assertEqual(self.dispatch(lambda: None), 1)
