"""Portable tests for bounded 30s debounce of pure flat-task review wakes to Codex."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from native_team.availability import Availability
from native_team.outbox import Outbox, REVIEW_DEBOUNCE_SECONDS
from native_team.peer_decisions import PeerDecisions
from native_team.peer_tasks import PeerTasks
from native_team.peers import PeerStore
from native_team.schema import migrate
from native_team.store import Store


class ReviewWakeFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.store = Store(self.root / "state")
        self.members = {}
        for provider, alias in [
            ("agy", "agy1"),
            ("agy", "agy2"),
            ("codex", "code2"),
            ("codex", "code3"),
        ]:
            self.members[alias] = self.store.join(
                provider,
                alias,
                self.root,
                str(uuid.uuid4()) if provider == "codex" else None,
            )["id"]
        migrate(self.store)
        self.peers = PeerStore(self.store)
        self.tasks = PeerTasks(self.peers)
        self.decisions = PeerDecisions(self.peers)
        self.availability = Availability(self.store)
        self.outbox = Outbox(self.store)
        self.team = self.peers.create(
            self.members["agy1"],
            "ReviewWake",
            "Verify bounded Codex review wake debounce",
            list(self.members),
            "review-wake-team",
        )
        for alias in self.members:
            self.sync(alias)

    def sync(self, alias, team_id=None):
        tid = team_id or self.team["id"]
        actor = self.members[alias]
        result = self.peers.sync(actor, tid)
        self.peers.acknowledge(actor, tid, result["team"]["epoch"], result["cursor"])
        return result

    def create_claimed_task(
        self,
        key,
        *,
        creator="agy1",
        owner="agy2",
        reviewer="code3",
        team_id=None,
    ):
        tid = team_id or self.team["id"]
        self.tasks.create(
            self.members[creator],
            tid,
            owner,
            reviewer,
            f"Brief for {key}",
            f"Acceptance for {key}",
            key,
        )
        self.sync(owner, tid)
        claimed = self.tasks.take(self.members[owner], tid)
        self.sync(reviewer, tid)
        if creator != reviewer:
            self.sync(creator, tid)
        return claimed

    def submit_review(
        self, task, at, *, owner="agy2", blocked=False, text="Review evidence"
    ):
        with patch("time.time", return_value=at):
            return self.tasks.report(
                self.members[owner],
                task["id"],
                task["revision"],
                text,
                text,
                blocked=blocked,
            )

    def reserve_at(self, actor, at, *, outbox=None):
        target = outbox or self.outbox
        with patch("native_team.outbox.time.time", return_value=at):
            return target.reserve_notice(actor)

    def wake_batch_count(self, actor):
        with self.store.readonly() as db:
            return db.execute(
                "SELECT count(*) FROM wake_batches WHERE recipient=?", (actor,)
            ).fetchone()[0]

    def batch_items(self, batch_id):
        with self.store.readonly() as db:
            return db.execute(
                "SELECT origin, item_id FROM wake_items WHERE batch_id=?", (batch_id,)
            ).fetchall()


class ReviewWakeDebounceTests(ReviewWakeFixture):
    def test_8_75s_and_28_52s_peer_sync_suppresses_review_wake(self):
        reviewer = self.members["code3"]
        # Case 1: reviewer syncs at 8.75s (empirical replay 1)
        t1 = self.create_claimed_task("rev-875")
        self.submit_review(t1, 1000.0)
        self.assertIsNone(self.reserve_at(reviewer, 1000.0))
        self.assertIsNone(self.reserve_at(reviewer, 1008.74))
        with patch("native_team.peers.time.time", return_value=1008.75):
            self.sync("code3")
        for check_at in (1008.75, 1030.0, 1060.0):
            self.assertIsNone(self.reserve_at(reviewer, check_at))
        self.assertEqual(self.wake_batch_count(reviewer), 0)

        # Case 2: reviewer syncs at 28.52s (empirical replay 2)
        t2 = self.create_claimed_task("rev-2852")
        self.submit_review(t2, 2000.0)
        self.assertIsNone(self.reserve_at(reviewer, 2000.0))
        self.assertIsNone(self.reserve_at(reviewer, 2028.51))
        with patch("native_team.peers.time.time", return_value=2028.52):
            self.sync("code3")
        for check_at in (2028.52, 2030.0, 2060.0):
            self.assertIsNone(self.reserve_at(reviewer, check_at))
        self.assertEqual(self.wake_batch_count(reviewer), 0)

    def test_unread_review_wakes_once_at_30s_and_does_not_repeat(self):
        reviewer = self.members["code3"]
        task = self.create_claimed_task("rev-unread")
        self.submit_review(task, 1000.0)
        for check_at in (1000.0, 1015.0, 1029.99):
            self.assertIsNone(self.reserve_at(reviewer, check_at))
        self.assertEqual(self.wake_batch_count(reviewer), 0)

        wake = self.reserve_at(reviewer, 1000.0 + REVIEW_DEBOUNCE_SECONDS)
        self.assertIsNotNone(wake)
        self.assertEqual(len(self.batch_items(wake["id"])), 1)
        self.outbox.notice_result(wake["id"], "queued", "Native queue accepted")

        # Never sends a second wake while queued/unread.
        self.assertIsNone(self.reserve_at(reviewer, 1031.0))
        self.assertIsNone(self.reserve_at(reviewer, 1065.0))
        self.assertEqual(self.wake_batch_count(reviewer), 1)

    def test_review_burst_anchors_to_earliest_and_coalesces_into_one_wake(self):
        reviewer = self.members["code3"]
        # Assign 3 tasks upfront and sync reviewer once so only the 3 review reports arrive later.
        for key in ("burst-1", "burst-2", "burst-3"):
            self.tasks.create(
                self.members["agy1"],
                self.team["id"],
                "agy2",
                "code3",
                f"Brief {key}",
                f"Accept {key}",
                key,
            )
        self.sync("agy2")
        self.sync("code3")

        for ts in (1000.0, 1015.0, 1029.0):
            claimed = self.tasks.take(self.members["agy2"], self.team["id"])
            self.submit_review(claimed, ts)

        # Later review reports must NOT extend the 1000.0 + 30.0 deadline.
        self.assertIsNone(self.reserve_at(reviewer, 1029.99))
        wake = self.reserve_at(reviewer, 1030.0)
        self.assertIsNotNone(wake)
        self.assertEqual(len(self.batch_items(wake["id"])), 3)
        self.outbox.notice_result(wake["id"], "queued", "Coalesced burst")
        self.assertIsNone(self.reserve_at(reviewer, 1045.0))
        self.assertIsNone(self.reserve_at(reviewer, 1060.0))
        self.assertEqual(self.wake_batch_count(reviewer), 1)

    def test_monitor_restart_preserves_deadline_and_never_retries_uncertain(self):
        reviewer = self.members["code3"]
        t1 = self.create_claimed_task("restart-1")
        self.submit_review(t1, 1000.0)
        self.assertIsNone(self.reserve_at(reviewer, 1012.0))

        # Monitor restarts at 1020.0; deadline remains anchored to 1000.0 + 30.0.
        restarted = Outbox(self.store)
        restarted.recover_notices(reviewer)
        self.assertIsNone(self.reserve_at(reviewer, 1029.99, outbox=restarted))
        wake = self.reserve_at(reviewer, 1030.0, outbox=restarted)
        self.assertIsNotNone(wake)

        # Monitor crashes mid-send ('sending') -> restart marks uncertain and does not retry.
        restarted_again = Outbox(self.store)
        restarted_again.recover_notices(reviewer)
        with self.store.readonly() as db:
            state = db.execute(
                "SELECT state FROM wake_batches WHERE id=?", (wake["id"],)
            ).fetchone()[0]
            self.assertEqual(state, "uncertain")
        self.peers.message(
            self.members["agy1"],
            self.team["id"],
            "direct",
            "Ping",
            "after-uncertain",
            ["code3"],
        )
        self.assertIsNone(self.reserve_at(reviewer, 1035.0, outbox=restarted_again))
        self.assertEqual(self.wake_batch_count(reviewer), 1)

    def test_mixed_priority_notifications_wake_immediately_and_coalesce_review(self):
        scenarios = [
            "user_instruction",
            "blocker",
            "direct",
            "handoff",
            "milestone_normal",
            "proposal",
            "membership",
            "task_assigned",
            "task_blocked_report",
            "task_revise",
            "task_accept",
            "task_released",
            "task_cancelled",
            "legacy_notice",
            "lifecycle_same_team",
            "lifecycle_other_team",
        ]
        for idx, scenario in enumerate(scenarios):
            with self.subTest(scenario=scenario):
                base = 5000.0 + idx * 200.0
                sub = ReviewWakeFixture("run")
                sub.setUp()
                try:
                    sub_rev = sub.members["code3"]
                    # Pre-stage any extra task/team BEFORE submitting the buffered review so
                    # code3's inbox holds ONLY the buffered review at base + 4.0.
                    t_extra = None
                    team2 = None
                    if scenario in ("task_blocked_report", "task_released"):
                        sub.tasks.create(
                            sub.members["agy1"],
                            sub.team["id"],
                            "agy2",
                            "code3",
                            "First task",
                            "Done",
                            f"rev-{scenario}",
                        )
                        sub.tasks.create(
                            sub.members["agy1"],
                            sub.team["id"],
                            "agy2",
                            "code3",
                            "Second task",
                            "Done",
                            f"extra-{scenario}",
                        )
                        sub.sync("agy2")
                        sub.sync("code3")
                        t1 = sub.tasks.take(sub.members["agy2"], sub.team["id"])
                    elif scenario in ("task_revise", "task_accept"):
                        t_extra = sub.create_claimed_task(
                            f"own-{scenario}", owner="code3", reviewer="agy1"
                        )
                        sub.tasks.report(
                            sub_rev, t_extra["id"], t_extra["revision"], "Done", "Ev"
                        )
                        sub.sync("agy1")
                        t1 = sub.create_claimed_task(f"rev-{scenario}")
                    elif scenario == "lifecycle_other_team":
                        team2 = sub.peers.create(
                            sub.members["agy1"],
                            "TeamTwo",
                            "Secondary team",
                            list(sub.members),
                            "team-two-life",
                        )
                        for alias in sub.members:
                            sub.sync(alias, team2["id"])
                        t1 = sub.create_claimed_task(f"rev-{scenario}")
                    else:
                        t1 = sub.create_claimed_task(f"rev-{scenario}")

                    sub.submit_review(t1, base)
                    self.assertIsNone(sub.reserve_at(sub_rev, base + 4.0))

                    t_arr = base + 5.0
                    expected_min_items = 2
                    with patch("time.time", return_value=t_arr):
                        if scenario in ("user_instruction", "blocker"):
                            sub.peers.message(
                                sub.members["agy1"],
                                sub.team["id"],
                                scenario,
                                "Urgent",
                                f"k-{scenario}",
                            )
                        elif scenario in ("direct", "handoff"):
                            sub.peers.message(
                                sub.members["agy1"],
                                sub.team["id"],
                                scenario,
                                "Need you",
                                f"k-{scenario}",
                                ["code3"],
                            )
                        elif scenario == "milestone_normal":
                            sub.peers.message(
                                sub.members["agy1"],
                                sub.team["id"],
                                "milestone",
                                "FYI",
                                "k-ms",
                            )
                        elif scenario == "proposal":
                            sub.decisions.propose(
                                sub.members["agy1"],
                                sub.team["id"],
                                "Design",
                                "Proposal",
                                ["code3"],
                                "k-prop",
                            )
                        elif scenario == "membership":
                            sub.peers.update_member(
                                sub.members["agy1"],
                                sub.team["id"],
                                "agy1",
                                1,
                                lane="Updated lane",
                            )
                        elif scenario == "task_assigned":
                            sub.tasks.create(
                                sub.members["agy1"],
                                sub.team["id"],
                                "code3",
                                "agy1",
                                "Work",
                                "Done",
                                "k-assign",
                            )
                        elif scenario == "task_blocked_report":
                            t2 = sub.tasks.take(sub.members["agy2"], sub.team["id"])
                            sub.submit_review(
                                t2, t_arr, blocked=True, text="review blocked"
                            )
                        elif scenario == "task_revise":
                            sub.tasks.review(
                                sub.members["agy1"],
                                t_extra["id"],
                                t_extra["revision"] + 1,
                                "revise",
                                "Fix X",
                            )
                        elif scenario == "task_accept":
                            sub.tasks.review(
                                sub.members["agy1"],
                                t_extra["id"],
                                t_extra["revision"] + 1,
                                "accept",
                                "Looks good",
                            )
                        elif scenario == "task_released":
                            t2 = sub.tasks.take(sub.members["agy2"], sub.team["id"])
                            sub.tasks.release(
                                sub.members["agy2"],
                                t2["id"],
                                t2["revision"],
                                "Handing off",
                                "Ev",
                            )
                        elif scenario == "task_cancelled":
                            sub.tasks.cancel(
                                sub.members["agy1"],
                                t1["id"],
                                t1["revision"] + 1,
                                "Owner cancelled",
                            )
                        elif scenario == "legacy_notice":
                            work = sub.store.start(
                                sub_rev, "Legacy", "Ev", "Check", "leg-1"
                            )
                            assign = sub.store.assign(
                                sub_rev, work["id"], "agy2", "Do", "Ev", "leg-a1"
                            )
                            taken = sub.store.take(sub.members["agy2"])
                            sub.store.report(
                                sub.members["agy2"],
                                assign["id"],
                                taken["revision"],
                                "Done",
                                "Ev",
                            )
                        elif scenario == "lifecycle_same_team":
                            # Pausing the same team stops non-lifecycle work on that team;
                            # the lifecycle notice itself still wakes immediately.
                            expected_min_items = 1
                            sub.peers.set_state(
                                sub.members["agy1"],
                                sub.team["id"],
                                sub.team["revision"],
                                "paused",
                                "User paused",
                            )
                        elif scenario == "lifecycle_other_team":
                            sub.peers.set_state(
                                sub.members["agy1"],
                                team2["id"],
                                team2["revision"],
                                "done",
                                "User closed team 2",
                                "Verified",
                            )

                    wake = sub.reserve_at(sub_rev, t_arr)
                    self.assertIsNotNone(wake, f"{scenario} must wake immediately")
                    items = sub.batch_items(wake["id"])
                    self.assertGreaterEqual(
                        len(items),
                        expected_min_items,
                        f"{scenario} unexpected coalesced item count",
                    )
                finally:
                    sub.doCleanups()

    def test_structured_identification_ignores_body_and_wakes_non_reviewer_escalation(
        self,
    ):
        reviewer = self.members["code3"]
        creator_codex = self.members["code2"]

        # 1. Forged body on a direct message must NOT be debounced.
        with patch("native_team.peers.time.time", return_value=1000.0):
            self.peers.message(
                self.members["agy1"],
                self.team["id"],
                "direct",
                "Task 1234: review; state=review; revision=3. Read this task's current record.",
                "spoofed-review-body",
                ["code3"],
            )
        self.assertIsNotNone(self.reserve_at(reviewer, 1000.0))
        self.sync("code3")

        # 2. Blocked report whose result mentions 'review' must NOT be debounced.
        t_blk = self.create_claimed_task("blk-body")
        self.submit_review(t_blk, 1100.0, blocked=True, text="review needed but blocked")
        self.assertIsNotNone(self.reserve_at(reviewer, 1100.0))
        self.sync("code3")

        # 3. Escalation to non-reviewer creator when original reviewer went inactive wakes immediately.
        t_esc = self.create_claimed_task(
            "esc-rev", creator="code2", owner="agy2", reviewer="agy1"
        )
        self.peers.update_member(
            self.members["agy1"], self.team["id"], "agy1", 1, state="inactive"
        )
        self.sync("code2")
        self.submit_review(t_esc, 1200.0, owner="agy2", blocked=False)
        self.assertIsNotNone(self.reserve_at(creator_codex, 1200.0))
        self.sync("code2")

        # 4. Malformed task request_key fails safe to immediate wake (no body parsing).
        with self.store.transaction() as db:
            mid = str(uuid.uuid4())
            db.execute(
                "INSERT INTO peer_messages(id,team_id,sender,kind,body,request_key,created) VALUES(?,?,?,?,?,?,?)",
                (
                    mid,
                    self.team["id"],
                    self.members["agy1"],
                    "task",
                    "Task x: review",
                    "custom-key",
                    1300.0,
                ),
            )
            db.execute(
                "INSERT INTO peer_deliveries(id,message_id,recipient,state) VALUES(?,?,?,'pending')",
                (str(uuid.uuid4()), mid, reviewer),
            )
        self.assertIsNotNone(self.reserve_at(reviewer, 1300.0))

    def test_restricted_states_cooldown_conserve_verified_reset_and_inactive(self):
        reviewer = self.members["code3"]

        # 1. Cooldown ends AFTER 30s -> stays held at 30s, wakes once cooldown expires.
        t1 = self.create_claimed_task("cd-long")
        self.availability.set(reviewer, 0, "cooldown", "Quota hold", 1050.0)
        self.submit_review(t1, 1000.0)
        self.assertIsNone(self.reserve_at(reviewer, 1030.0))
        self.assertIsNone(self.reserve_at(reviewer, 1049.9))
        self.assertIsNotNone(self.reserve_at(reviewer, 1050.0))
        self.sync("code3")
        self.availability.set(reviewer, 1, "ready", "Recovered")

        # 2. Cooldown ends BEFORE 30s -> still waits until review reaches 30s.
        t2 = self.create_claimed_task("cd-short")
        self.availability.set(reviewer, 2, "cooldown", "Short pause", 2010.0)
        self.submit_review(t2, 2000.0)
        self.assertIsNone(self.reserve_at(reviewer, 2010.0))
        self.assertIsNone(self.reserve_at(reviewer, 2029.99))
        self.assertIsNotNone(self.reserve_at(reviewer, 2030.0))
        self.sync("code3")
        self.availability.set(reviewer, 3, "ready", "Recovered")

        # 3. Verified Codex quota reset still ahead blocks wake even after 30s & cooldown expiry.
        t3 = self.create_claimed_task("cd-verified")
        self.availability.set(reviewer, 4, "cooldown", "Explicit cooldown", 3010.0)
        snap = json.dumps(
            {
                "source": "Codex native",
                "ordinary_allowed": False,
                "windows": [
                    {
                        "bucket": "codex/primary",
                        "group": "codex",
                        "remaining": 0,
                        "blocked": True,
                        "resets_at": 3200.0,
                    }
                ],
            }
        )
        with self.store.transaction() as db:
            db.execute(
                """INSERT INTO native_quota_sources(
                       member_id,source_id,provider,connection,session_key,
                       account_key,model,observed_at,received_at,snapshot,association
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    reviewer,
                    "codex-src-1",
                    "codex",
                    "app-server",
                    "sess-1",
                    "acct-1",
                    "gpt-5",
                    3020.0,
                    3020.0,
                    snap,
                    "verified",
                ),
            )
        self.submit_review(t3, 3000.0)
        self.assertIsNone(self.reserve_at(reviewer, 3035.0))
        self.sync("code3")
        with self.store.transaction() as db:
            db.execute("DELETE FROM native_quota_sources WHERE member_id=?", (reviewer,))
        self.availability.set(reviewer, 5, "ready", "Reset done")

        # 4. Conserve posture: deferred milestone must NOT break 30s review debounce; coalesces at 30s.
        self.availability.record(reviewer, 6, "conserve", "Low weekly quota")
        t4 = self.create_claimed_task("conserve-rev")
        with patch("native_team.peers.time.time", return_value=3990.0):
            self.peers.message(
                self.members["agy1"], self.team["id"], "milestone", "FYI", "fyi-conserve"
            )
        self.submit_review(t4, 4000.0)
        self.assertIsNone(self.reserve_at(reviewer, 4005.0))
        self.assertIsNone(self.reserve_at(reviewer, 4029.99))
        wake4 = self.reserve_at(reviewer, 4030.0)
        self.assertIsNotNone(wake4)
        self.assertEqual(len(self.batch_items(wake4["id"])), 2)
        self.sync("code3")
        self.availability.record(reviewer, 7, "normal", "Quota normal")

        # 5. Escalate to the active creator without buffering a reviewer wake.
        t5 = self.create_claimed_task("inactive-rev", creator="code2")
        self.peers.update_member(
            reviewer, self.team["id"], "code3", 1, state="inactive"
        )
        self.sync("code2")
        report = self.submit_review(t5, 5000.0)
        self.assertEqual(report["reviewer_handoff_needed"], 1)
        self.assertIsNotNone(self.reserve_at(self.members["code2"], 5000.0))
        self.assertIsNone(self.reserve_at(reviewer, 5060.0))
        self.peers.update_member(reviewer, self.team["id"], "code3", 2, state="active")
        self.assertIsNone(self.reserve_at(reviewer, 5060.0))
        page = self.sync("code3")
        self.assertEqual(page["messages"], [])
        self.assertIn(t5["id"], [task["id"] for task in page["tasks"]])

    def test_malformed_revision_does_not_stop_the_dispatcher(self):
        reviewer = self.members["code3"]
        for value in ("²", "9" * 25, "03"):
            with self.subTest(revision=value):
                task = self.create_claimed_task("invalid-" + value)
                report = self.submit_review(task, 1000.0)
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE peer_messages SET request_key=? WHERE request_key=?",
                        (f"task:{task['id']}:{value}", f"task:{task['id']}:{report['revision']}"),
                    )
                self.assertIsNotNone(self.reserve_at(reviewer, 1001.0))
                self.sync("code3")

    def test_ack_time_ordering_does_not_bypass_grace(self):
        reviewer = self.members["code3"]
        task = self.create_claimed_task("ack-order")
        # Ledger timestamps may be slightly ahead of the local clock to order events.
        self.submit_review(task, 1000.015)
        self.assertIsNone(self.reserve_at(reviewer, 1000.0))
        self.assertIsNotNone(self.reserve_at(reviewer, 1030.015))

    def test_writer_transaction_final_recheck_blocks_stale_wake(self):
        reviewer = self.members["code3"]

        # Case A: peer_sync arrives between readonly() precheck and writer transaction().
        t1 = self.create_claimed_task("race-sync")
        self.submit_review(t1, 1000.0)
        orig_tx = self.store.transaction
        injected = {"done": False}

        def tx_after_sync():
            if not injected["done"]:
                injected["done"] = True
                self.sync("code3")
            return orig_tx()

        with patch.object(self.store, "transaction", side_effect=tx_after_sync):
            self.assertIsNone(self.reserve_at(reviewer, 1030.0))
        self.assertEqual(self.wake_batch_count(reviewer), 0)

        # Case B: cooldown arrives between readonly() precheck and writer transaction().
        t2 = self.create_claimed_task("race-cooldown")
        self.submit_review(t2, 2000.0)
        injected_cd = {"done": False}

        def tx_after_cooldown():
            if not injected_cd["done"]:
                injected_cd["done"] = True
                self.availability.set(
                    reviewer, 0, "cooldown", "Entered cooldown", 2100.0
                )
            return orig_tx()

        with patch.object(self.store, "transaction", side_effect=tx_after_cooldown):
            self.assertIsNone(self.reserve_at(reviewer, 2030.0))
        self.assertEqual(self.wake_batch_count(reviewer), 0)
        self.sync("code3")
        self.availability.set(reviewer, 1, "ready", "Cleared")

        # Case C: non-review delivery cleared between readonly() and writer transaction(),
        # leaving only a fresh (<30s) review; writer transaction recheck must still debounce.
        t3 = self.create_claimed_task("race-window")
        self.submit_review(t3, 3000.0)
        with patch("native_team.peers.time.time", return_value=3005.0):
            direct = self.peers.message(
                self.members["agy1"],
                self.team["id"],
                "direct",
                "Transient direct",
                "race-direct-clear",
                ["code3"],
            )
        injected_clr = {"done": False}

        def tx_after_direct_received():
            if not injected_clr["done"]:
                injected_clr["done"] = True
                with orig_tx() as db:
                    db.execute(
                        "UPDATE peer_deliveries SET received_at=3005.0, state='suppressed' WHERE message_id=? AND recipient=?",
                        (direct["id"], reviewer),
                    )
            return orig_tx()

        with patch.object(self.store, "transaction", side_effect=tx_after_direct_received):
            self.assertIsNone(self.reserve_at(reviewer, 3005.0))
        self.assertTrue(injected_clr["done"])
        self.assertEqual(self.wake_batch_count(reviewer), 0)

    def test_backward_clock_skew_fails_safe_and_multi_team_reviews_anchor_earliest(self):
        reviewer = self.members["code3"]

        # 1. Backward clock skew (stamp < created) fails safe to immediate wake.
        t_skew = self.create_claimed_task("clock-skew")
        self.submit_review(t_skew, 1000.0)
        self.assertIsNotNone(self.reserve_at(reviewer, 900.0))
        self.sync("code3")

        # 2. Two active teams both send pure review to the same Codex reviewer -> single wake at earliest+30.
        team2 = self.peers.create(
            self.members["agy1"],
            "SecondTeam",
            "Cross-team review burst",
            list(self.members),
            "review-wake-team-2",
        )
        for alias in self.members:
            self.sync(alias, team2["id"])
        ta = self.create_claimed_task("team-a-rev", team_id=self.team["id"])
        tb = self.create_claimed_task("team-b-rev", team_id=team2["id"])
        self.submit_review(ta, 2000.0)
        self.submit_review(tb, 2012.0)
        self.assertIsNone(self.reserve_at(reviewer, 2029.99))
        wake_both = self.reserve_at(reviewer, 2030.0)
        self.assertIsNotNone(wake_both)
        self.assertEqual(len(self.batch_items(wake_both["id"])), 2)


if __name__ == "__main__":
    unittest.main()
