"""A shared-account window that has ended never returns, and a restart changes nothing.

Recorded 12-10 to 12-12: whenever a Claude session's own five-hour window ended and its
client stopped painting it, the collector copied a standalone five-hour reading from 12-08,
whose reset had passed days before, into that session's reading.
"""
from contextlib import closing
import os
from unittest.mock import patch
import tempfile
import time
from pathlib import Path
import unittest
import uuid

from native_team.claude_quota import capture as capture_claude
from native_team.peers import PeerStore
from native_team.quota_capture import atomic_json, capture_agy, read_json
from native_team.quota_collector import (
    QuotaCollector,
    merge_late_claude,
    merge_standalone_claude,
    set_enabled,
    standalone_claude_windows,
)
from native_team.quota_native import capture_directory
from native_team.quota_store import FRESH_SECONDS, QuotaStore
from native_team.schema import migrate
from native_team.store import Store
from test_model_history import all_switches
from test_quota_store import QuotaFixture


def standalone(*windows):
    return {"observed_at": 0, "received_at": 0, "metadata": {"windows": list(windows)}}


class EligibleWindowTests(unittest.TestCase):
    """The rule itself, at its boundaries (portable)."""

    def test_a_window_counts_only_while_its_reset_is_ahead_or_while_an_undated_one_is_fresh(self):
        now = 10_000
        found = standalone_claude_windows(
            standalone(
                {"bucket": "five_hour", "remaining": 80, "resets_at": now, "observed_at": now - 10},
                {"bucket": "seven_day", "remaining": 50, "resets_at": now + 1, "observed_at": now - 9000},
            ),
            now,
        )
        self.assertEqual(list(found), ["seven_day"])  # a reset exactly now has passed
        for age, kept in [(FRESH_SECONDS - 1, True), (FRESH_SECONDS, False)]:
            found = standalone_claude_windows(
                standalone({"bucket": "five_hour", "remaining": 80, "resets_at": None, "observed_at": now - age}),
                now,
            )
            self.assertEqual(bool(found), kept, age)
        for window in [
            {"bucket": "five_hour", "remaining": 101, "resets_at": now + 60, "observed_at": now - 5},
            {"bucket": "five_hour", "remaining": -1, "resets_at": now + 60, "observed_at": now - 5},
            {"bucket": "five_hour", "remaining": 80, "resets_at": now + 60, "observed_at": now - 5, "x": 1},
            {"bucket": "five_hour", "remaining": None, "resets_at": now + 60, "observed_at": now - 5},
            {"bucket": "five_hour", "remaining": 80, "resets_at": now + 60},
            {"bucket": "five_hour", "remaining": 80, "resets_at": now + 60, "observed_at": now + 3},
            {"bucket": "other", "remaining": 80, "resets_at": now + 60, "observed_at": now - 5},
        ]:
            self.assertEqual(standalone_claude_windows(standalone(window), now), {}, window)

    def test_only_a_newer_standalone_window_replaces_the_sessions_own(self):
        other = {"bucket": "five_hour", "remaining": 3, "resets_at": 900, "observed_at": 50}
        for mine, took in [
            ({"bucket": "five_hour", "remaining": 90, "resets_at": 900, "observed_at": 40}, True),
            ({"bucket": "five_hour", "remaining": 90, "resets_at": 900, "observed_at": 50}, False),
            ({"bucket": "five_hour", "remaining": None, "resets_at": None}, True),
            (None, True),
        ]:
            merged, taken = merge_standalone_claude({"five_hour": mine} if mine else {}, {"five_hour": other})
            self.assertEqual(taken, took, mine)
            self.assertEqual(merged[0], other if took else mine)
            self.assertEqual(
                merged[1], {"bucket": "seven_day", "remaining": None, "resets_at": None}
            )


    def test_a_late_callback_joins_the_stored_reading_window_by_window(self):
        low = {"bucket": "five_hour", "remaining": 3, "resets_at": 900, "observed_at": 50}
        week = {"bucket": "seven_day", "remaining": 80, "resets_at": 9000, "observed_at": 50}
        empty = {"bucket": "five_hour", "remaining": None, "resets_at": None}
        mine = {"bucket": "seven_day", "remaining": 60, "resets_at": 9000}
        for stored, own, expected in [
            ([low, week], {"seven_day": {**mine, "observed_at": 50}}, [low, {**mine, "observed_at": 50}]),
            ([low, week], {"seven_day": {**mine, "observed_at": 49}}, [low, week]),
            ([low, week], {"seven_day": {"bucket": "seven_day", "remaining": None, "resets_at": None}}, [low, week]),
            ([low, week], {}, [low, week]),
            ([empty, week], {"five_hour": {**low, "observed_at": 10}}, [{**low, "observed_at": 10}, week]),
            ([week], {"five_hour": {**low, "observed_at": 10}}, [week, {**low, "observed_at": 10}]),
        ]:
            self.assertEqual(merge_late_claude(stored, own), expected, own)


class ClaudeReplayTests(unittest.TestCase):
    """Through the real status-line capture, collector and reconcile, as the monitor runs them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / "state"
        self.store = Store(self.state)
        migrate(self.store)
        set_enabled(self.state, True)
        self.session = str(uuid.uuid4())
        self.other = str(uuid.uuid4())  # an unenrolled session on the same account
        self.actor = self.store.join("claude", "claude-rules", self.home, self.session)["id"]
        directory = capture_directory(self.state)
        atomic_json(directory / "claude-shared-account.json", {"scope": "machine"})
        os.chmod(directory / "claude-shared-account.json", 0o600)
        partner = self.store.join("agy", "friend", self.home)["id"]
        PeerStore(self.store).create(partner, "Team", "Share", ["friend", "claude-rules"], "team")
        self.now = int(time.time())
        self.quota = QuotaStore(self.store)

    def paint(self, session, at, model="claude-opus-5-5", **windows):
        """One status-line callback; each window is (used %, reset or None)."""
        limits = {}
        for bucket, (used, reset) in windows.items():
            limits[bucket] = {"used_percentage": used}
            if reset is not None:
                limits[bucket]["resets_at"] = reset
        capture_claude(
            {"session_id": session, "model": {"id": model}, "rate_limits": limits},
            self.state,
            now=at,
        )

    def settle(self, collector, at):
        collector.collect_claude(now=at)
        self.quota.reconcile(now=at, threshold=7, include_claude=True)

    def five_hour(self):
        with closing(self.store.connect()) as db:
            row = db.execute(
                "SELECT snapshot FROM native_quota_sources WHERE member_id=?", (self.actor,)
            ).fetchone()
        import json

        return next(w for w in json.loads(row[0])["windows"] if w["bucket"] == "five_hour")

    def posture(self):
        with closing(self.store.connect()) as db:
            return db.execute(
                "SELECT posture FROM native_quota_policy WHERE member_id=?", (self.actor,)
            ).fetchone()[0]

    def everything(self):
        """All that a pass may change: stored readings, postures, model history, notices."""
        with closing(self.store.connect()) as db:
            return [
                [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")]
                for table in ("native_quota_sources", "native_quota_policy", "native_model_spans")
            ] + [db.execute("SELECT count(*) FROM peer_messages").fetchone()[0]]

    def test_an_ended_shared_window_never_fills_a_window_the_session_stopped_painting(self):
        now, week = self.now, self.now + 86400
        old = now - 3 * 86400  # the 12-08 reading: 83% left, reset three days ago
        self.paint(self.other, old, five_hour=(17, old + 3600), seven_day=(40, week))
        self.paint(self.session, now - 60, seven_day=(40, week))  # its five-hour is gone
        collector = QuotaCollector(self.store)
        self.settle(collector, now)
        self.assertIsNone(self.five_hour()["remaining"])
        self.assertEqual(self.posture(), "normal")
        before = self.everything()
        self.settle(QuotaCollector(self.store), now + 5)  # the monitor restarts
        self.settle(collector, now + 10)
        self.assertEqual(self.everything(), before)

    def test_a_session_repaint_keeps_the_shared_window_and_a_restart_changes_nothing(self):
        now, week = self.now, self.now + 86400
        self.paint(self.session, now - 100, seven_day=(40, week))
        self.paint(self.other, now - 50, five_hour=(97, now + 3600), seven_day=(40, week))
        collector = QuotaCollector(self.store)
        self.settle(collector, now - 40)
        self.assertEqual(self.five_hour()["remaining"], 3)
        self.assertEqual(self.posture(), "conserve")
        # The session repaints its own (unchanged) view; the shared low window must stay.
        self.paint(self.session, now - 20, seven_day=(40, week))
        self.settle(collector, now - 10)
        self.assertEqual(self.five_hour()["remaining"], 3)
        self.assertEqual(self.posture(), "conserve")
        before = self.everything()
        self.settle(QuotaCollector(self.store), now - 5)  # the monitor restarts
        self.settle(collector, now)
        self.assertEqual(self.everything(), before)

    def test_no_write_ever_stores_the_reading_without_the_shared_low_window(self):
        # The codex loop reconciles concurrently: a write without the window, even one put
        # right again in the same pass, can flip the posture and send notices.
        now, week = self.now, self.now + 86400
        self.paint(self.session, now - 100, seven_day=(40, week))
        self.paint(self.other, now - 50, five_hour=(97, now + 3600), seven_day=(40, week))
        collector = QuotaCollector(self.store)
        self.settle(collector, now - 40)
        stored = []
        real = QuotaStore.ingest

        def ingest(service, member_id, *args, **kwargs):
            stored.append((member_id, args[4]))
            return real(service, member_id, *args, **kwargs)

        with patch.object(QuotaStore, "ingest", ingest):
            self.paint(self.session, now - 20, seven_day=(40, week))
            self.settle(collector, now - 10)
            self.settle(QuotaCollector(self.store), now - 5)
        written = [
            next(w for w in snapshot["windows"] if w["bucket"] == "five_hour")["remaining"]
            for member, snapshot in stored
            if member == self.actor
        ]
        self.assertTrue(written)
        self.assertEqual(set(written), {3})

    def test_a_restart_rereads_no_callback_the_row_already_holds(self):
        # codex-system #2259/#2262: the shared session stops painting its five-hour window. A
        # running collector keeps the low window it merged; a restarted one must do the same,
        # whichever of the two callbacks came first.
        # #2270: with or without a model in the session's callbacks.
        cases = [
            (used, posture, own_first, model)
            for used, posture in [(97, "conserve"), (100, "cooldown")]
            for own_first in (False, True)
            for model in ("claude-opus-5-5", "")
        ]
        for used, posture, own_first, model in cases:
            with self.subTest(used=used, own_first=own_first, model=model):
                self.setUp()
                t, week = self.now, self.now + 9000
                own_at, other_at = (t - 80, t - 50) if own_first else (t - 50, t - 80)
                self.paint(self.other, other_at, five_hour=(used, t + 2000), seven_day=(20, week))
                self.paint(self.session, own_at, model=model, seven_day=(22, week))
                running = QuotaCollector(self.store)
                self.settle(running, t - 40)
                self.assertEqual(self.five_hour()["remaining"], 100 - used)
                self.assertEqual(self.posture(), posture)
                self.paint(self.other, t - 30, seven_day=(20, week))  # no five-hour any more
                before = self.everything()
                self.settle(running, t - 20)
                self.assertEqual(self.everything(), before)
                self.settle(QuotaCollector(self.store), t - 20)  # the monitor restarts
                self.assertEqual(self.everything(), before)
                # A genuinely new callback of the session's own still goes through.
                self.paint(self.session, t - 10, model=model, seven_day=(25, week))
                self.settle(QuotaCollector(self.store), t - 5)
                with closing(self.store.connect()) as db:
                    received = db.execute(
                        "SELECT received_at FROM native_quota_sources WHERE member_id=?", (self.actor,)
                    ).fetchone()[0]
                self.assertEqual(received, t - 10)

    def test_a_first_hand_callback_at_the_shared_readings_time_is_never_skipped(self):
        # codex-system #2270: the session's own new sample carries the same time as the shared
        # reading that raised the row. It must count; only an older own window gives way.
        for offset, weekly in [(-1, 80), (0, 60), (1, 60)]:
            for restarted in (False, True):
                with self.subTest(offset=offset, restarted=restarted):
                    self.setUp()
                    t, week = self.now, self.now + 9000
                    self.paint(self.session, t - 90, model="model-a", seven_day=(10, week))
                    running = QuotaCollector(self.store)
                    self.settle(running, t - 85)
                    self.paint(self.other, t - 50, five_hour=(97, t + 2000), seven_day=(20, week))
                    self.settle(running, t - 45)
                    self.paint(self.session, t - 50 + offset, model="model-b", seven_day=(40, week))
                    collector = QuotaCollector(self.store) if restarted else running
                    self.settle(collector, t - 40)
                    with closing(self.store.connect()) as db:
                        model, snapshot = db.execute(
                            "SELECT model, snapshot FROM native_quota_sources WHERE member_id=?",
                            (self.actor,),
                        ).fetchone()
                        spans = [
                            (r[0], r[1])
                            for r in db.execute(
                                "SELECT model, last_at FROM native_model_spans WHERE member_id=? ORDER BY id",
                                (self.actor,),
                            )
                        ]
                    import json

                    windows = {w["bucket"]: w for w in json.loads(snapshot)["windows"]}
                    self.assertEqual(windows["seven_day"]["remaining"], weekly)
                    self.assertEqual(windows["five_hour"]["remaining"], 3)
                    self.assertEqual(model, "model-b")
                    self.assertEqual(spans, [("model-a", t - 90), ("model-b", t - 50 + offset)])
                    self.assertEqual(self.posture(), "conserve")
                    before = self.everything()
                    self.settle(QuotaCollector(self.store), t - 30)  # and the monitor restarts
                    self.assertEqual(self.everything(), before)

    def spans(self):
        with closing(self.store.connect()) as db:
            return [
                (r[0], r[1])
                for r in db.execute(
                    "SELECT model, last_at FROM native_model_spans WHERE member_id=? ORDER BY id",
                    (self.actor,),
                )
            ]

    def test_a_late_callback_still_advances_the_model_history(self):
        # codex-system #2276: the late callback changes no window and keeps the row's model,
        # yet it is first-hand evidence of the model at its time.
        for first, restarted in [(True, False), (True, True), (False, False), (False, True)]:
            with self.subTest(first=first, restarted=restarted):
                self.setUp()
                t, week = self.now, self.now + 9000
                running = QuotaCollector(self.store)
                if first:
                    self.paint(self.session, t - 90, model="model-a", seven_day=(10, week))
                    self.settle(running, t - 85)
                self.paint(self.other, t - 50, model="model-a", seven_day=(20, week))
                self.settle(running, t - 45)
                self.paint(self.session, t - 60, model="model-a", seven_day=(10, week))
                self.settle(QuotaCollector(self.store) if restarted else running, t - 40)
                self.assertEqual(self.spans(), [("model-a", t - 60)])
                with closing(self.store.connect()) as db:
                    snapshot = db.execute(
                        "SELECT snapshot FROM native_quota_sources WHERE member_id=?", (self.actor,)
                    ).fetchone()[0]
                import json

                weekly = next(w for w in json.loads(snapshot)["windows"] if w["bucket"] == "seven_day")
                self.assertEqual(weekly["remaining"], 80)
                before, written, real = self.everything(), [], QuotaStore.ingest

                def ingest(service, member_id, *args, **kwargs):
                    written.append(member_id)
                    return real(service, member_id, *args, **kwargs)

                with patch.object(QuotaStore, "ingest", ingest):
                    self.settle(QuotaCollector(self.store), t - 30)  # a replay writes nothing
                self.assertEqual(self.everything(), before)
                self.assertNotIn(self.actor, written)

    def test_a_ledger_without_model_history_writes_nothing_for_a_replay(self):
        t, week = self.now, self.now + 9000
        with closing(self.store.connect()) as db:
            db.execute("DROP TABLE native_model_spans")
            db.commit()
        running = QuotaCollector(self.store)
        self.paint(self.session, t - 90, model="model-a", seven_day=(10, week))
        self.settle(running, t - 85)
        self.paint(self.other, t - 50, model="model-a", seven_day=(20, week))
        self.settle(running, t - 45)
        self.paint(self.session, t - 60, model="model-a", seven_day=(10, week))
        written = []
        real = QuotaStore.ingest

        def ingest(service, member_id, *args, **kwargs):
            written.append(member_id)
            return real(service, member_id, *args, **kwargs)

        with patch.object(QuotaStore, "ingest", ingest):
            self.settle(running, t - 40)
            self.settle(QuotaCollector(self.store), t - 30)
        self.assertNotIn(self.actor, written)
        # A late switch of model still reaches the row, the only record such a ledger keeps.
        self.paint(self.session, t - 55, model="model-b", seven_day=(10, week))
        self.settle(running, t - 20)
        with closing(self.store.connect()) as db:
            self.assertEqual(
                db.execute(
                    "SELECT model FROM native_quota_sources WHERE member_id=?", (self.actor,)
                ).fetchone()[0],
                "model-b",
            )

    def test_a_malformed_shared_window_never_blocks_the_sessions_own_reading(self):
        now, week = self.now, self.now + 86400
        self.paint(self.session, now - 60, seven_day=(40, week))
        directory = capture_directory(self.state)
        bad = {"bucket": "five_hour", "remaining": 101, "resets_at": now + 3600, "observed_at": now - 10}
        atomic_json(
            directory / "standalone-claude.json",
            {
                "member_id": "__standalone__",
                "session_key": "0" * 64,
                "model": "claude-opus-5-5",
                "metadata": {
                    "provider": "claude",
                    "source": "Claude Code native statusLine",
                    "account_key": None,
                    "windows": [bad],
                },
                "last_windows": {},
                "observed_at": now - 10,
                "received_at": now - 10,
            },
        )
        os.chmod(directory / "standalone-claude.json", 0o600)
        self.settle(QuotaCollector(self.store), now)
        self.assertIsNone(self.five_hour()["remaining"])
        with closing(self.store.connect()) as db:
            self.assertEqual(
                db.execute(
                    "SELECT received_at FROM native_quota_sources WHERE member_id=?", (self.actor,)
                ).fetchone()[0],
                now - 60,
            )

    def test_windows_are_judged_at_the_collectors_clock(self):
        now, week = self.now, self.now + 86400
        self.paint(self.session, now - 30, seven_day=(40, week))
        self.paint(self.other, now - 20, five_hour=(97, now + 100), seven_day=(40, week))
        self.settle(QuotaCollector(self.store), now + 200)  # its reset has passed by then
        self.assertIsNone(self.five_hour()["remaining"])

    def test_an_undated_shared_window_counts_only_while_fresh(self):
        now, week = self.now, self.now + 86400
        self.paint(self.session, now - 30, seven_day=(40, week))
        self.paint(self.other, now - FRESH_SECONDS - 10, five_hour=(97, None))
        self.settle(QuotaCollector(self.store), now)
        self.assertIsNone(self.five_hour()["remaining"])
        self.paint(self.other, now - 20, five_hour=(96, None))
        self.settle(QuotaCollector(self.store), now)
        self.assertEqual(self.five_hour()["remaining"], 4)

    def test_a_member_with_only_ended_shared_windows_gets_no_reading(self):
        now = self.now
        self.paint(self.other, now - 9000, five_hour=(17, now - 5000), seven_day=(40, now - 10))
        self.settle(QuotaCollector(self.store), now)
        with closing(self.store.connect()) as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM native_quota_sources WHERE member_id=?", (self.actor,)
                ).fetchone()
            )
        self.paint(self.other, now - 30, seven_day=(40, now + 86400))  # a live window arrives
        self.settle(QuotaCollector(self.store), now)
        self.assertIsNone(self.five_hour()["remaining"])
        self.assertEqual(self.posture(), "normal")


class AgyDatingTests(QuotaFixture):
    """An agy reading is dated by its quota, not by the model it was painted with."""

    def test_a_model_switch_alone_moves_the_model_time_and_never_the_quota_time(self):
        start = time.time() - 1000
        set_enabled(self.store.state, True)
        target = {"connection": "verified-native-mcp", "member_id": self.members["agy1"]}
        atomic_json(
            capture_directory(self.store.state) / "runtimes.json",
            {"enabled": True, "updated": start, "runtimes": {"native-process": target}},
        )

        def paint(at, model="Gemini 4 Carbon (High)", left=0.5, email="me@example.test"):
            payload = {
                "conversation_id": "native-test-session",
                "email": email,
                "model": {"id": model},
                "quota": {"gemini-five-hour": {"remaining_fraction": left, "reset_time": "2030-01-01T00:00:00Z"}},
            }
            result = capture_agy(payload, self.store.state, runtime="native-process", now=at)
            with patch("native_team.quota_collector.publish_runtimes", return_value={"native-process": target}):
                QuotaCollector(self.store).collect_agy()
            path = next(capture_directory(self.store.state).glob("agy-*.json"))
            with closing(self.store.connect()) as db:
                row = db.execute(
                    "SELECT model,observed_at FROM native_quota_sources WHERE member_id=?",
                    (self.members["agy1"],),
                ).fetchone()
            return result, read_json(path)["observed_at"], tuple(row)

        self.assertEqual(paint(start), ("captured", start, ("Gemini 4 Carbon (High)", start)))
        # A switch within the 15-second repaint window is still written, dated by its quota.
        self.assertEqual(
            paint(start + 5, model="Claude Opus 5.5 (High)"),
            ("captured", start, ("Claude Opus 5.5 (High)", start)),
        )
        self.assertEqual(paint(start + 8, model="Claude Opus 5.5 (High)")[0], "unchanged")
        # A restarted collector reads the same session file again: the history stays as it was.
        with closing(self.store.connect()) as db:
            spans = [tuple(r) for r in db.execute("SELECT * FROM native_model_spans ORDER BY id")]
        time.sleep(0.01)
        with patch("native_team.quota_collector.publish_runtimes", return_value={"native-process": target}):
            QuotaCollector(self.store).collect_agy()
        with closing(self.store.connect()) as db:
            self.assertEqual([tuple(r) for r in db.execute("SELECT * FROM native_model_spans ORDER BY id")], spans)
        self.assertEqual(
            all_switches(self.store),
            [("Gemini 4 Carbon (High)", "Claude Opus 5.5 (High)", start + 5)],
        )
        # A changed quota, or another account's view of the same values, is a new reading.
        self.assertEqual(paint(start + 30, model="Claude Opus 5.5 (High)", left=0.4)[1], start + 30)
        self.assertEqual(
            paint(start + 60, model="Claude Opus 5.5 (High)", left=0.4, email="else@example.test")[1],
            start + 60,
        )


if __name__ == "__main__":
    unittest.main()
