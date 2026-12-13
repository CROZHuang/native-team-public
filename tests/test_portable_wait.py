from contextlib import closing
import json
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from native_team.peers import PeerStore
from native_team.schema import migrate
from native_team.store import Store, TeamError
from native_team.waiting import RECHECK_SECONDS, _ledger_changed, pending_state, wait


def record(name, mask=0x00000002, wd=1):
    """One inotify event as the kernel lays it out: header, then a padded name."""
    raw = name.encode()
    size = (len(raw) // 16 + 1) * 16 if raw else 0
    return struct.pack("iIII", wd, mask, 0, size) + raw.ljust(size, b"\0")


class PortableWaitTests(unittest.TestCase):
    def test_readonly_poll_observes_work_until_ack_in_a_unicode_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve() / "研究 #100%"
            project.mkdir()
            store = Store(project / "local state")
            migrate(store)
            peers = PeerStore(store)
            sender = store.join("agy", "sender", project)["id"]
            target = store.join("agy", "reader", project)["id"]
            team = peers.create(
                sender, "Test", "Share a result", ["sender", "reader"], "test"
            )
            # Exercise the portable branch on Linux as well as on the hosted Mac and Windows jobs.
            with (
                patch("native_team.waiting.sys.platform", "darwin"),
                patch(
                    "native_team.waiting.ctypes.CDLL",
                    side_effect=AssertionError("unexpected inotify"),
                ),
            ):

                def inbox():
                    return wait(
                        store.state, project, "reader", timeout=1, mode="actionable"
                    )

                first = inbox()
                self.assertEqual(first["wait_mode"], "poll")
                self.assertIn("team_activation", first["reasons"])
                self.assertTrue(inbox()["ready"])
                page = peers.sync(target, team["id"])
                peers.acknowledge(
                    target, team["id"], page["team"]["epoch"], page["cursor"]
                )
                self.assertEqual(inbox()["reason"], "deadline")
                with self.assertRaisesRegex(TeamError, "requires Linux"):
                    wait(store.state, project, "reader", timeout=1, mode="recovery")

    def test_a_quota_hold_defers_pending_work_until_it_ends(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve() / "研究 #100%"
            project.mkdir()
            store = Store(project / "local state")
            migrate(store)
            peers = PeerStore(store)
            sender = store.join("agy", "sender", project)["id"]
            target = store.join("agy", "reader", project)["id"]
            peers.create(sender, "Test", "Share a result", ["sender", "reader"], "test")
            # What the monitor leaves for a member whose weekly window is at the critical line.
            part = {"bucket": "gemini-weekly", "evidence_at": 990, "kind": "critical", "until": 1050}
            with store.transaction() as db:
                db.execute(
                    """INSERT INTO native_quota_holds(member_id,hold_until,kind,binding,evidence_at,updated)
                    VALUES(?,?,?,?,?,?)""",
                    (target, 1050, "critical", json.dumps([part]), 990, 990),
                )
            clock = [1000.0]

            def sleep(seconds):
                clock[0] += seconds

            with (
                patch("native_team.waiting.sys.platform", "darwin"),
                patch(
                    "native_team.waiting.ctypes.CDLL",
                    side_effect=AssertionError("unexpected inotify"),
                ),
                patch("native_team.waiting.time.time", side_effect=lambda: clock[0]),
                patch("native_team.waiting.time.monotonic", side_effect=lambda: clock[0]),
                patch("native_team.waiting.time.sleep", side_effect=sleep),
            ):
                held = wait(store.state, project, "reader", timeout=1, mode="actionable")
            # The activation was pending all along; the wait reports it only when the hold ends.
            self.assertEqual(held["wait_mode"], "poll")
            self.assertTrue(held["ready"])
            self.assertIn("team_activation", held["reasons"])
            self.assertEqual(clock[0], 1050)

    def test_the_watch_wakes_only_for_the_ledger(self):
        self.assertFalse(_ledger_changed(b""))  # nothing was read
        # A wait's own read rewrites the -shm index; the monitor rewrites its heartbeat.
        self.assertFalse(
            _ledger_changed(record("team.sqlite3-shm") + record("monitor-heartbeat.json", 0x80))
        )
        self.assertFalse(_ledger_changed(record("team.sqlite3.bak") + record("agy-1.lock", 0x100)))
        # A commit, a checkpoint and a replacement can change what the wait reports.
        self.assertTrue(_ledger_changed(record("monitor-heartbeat.json") + record("team.sqlite3-wal")))
        self.assertTrue(_ledger_changed(record("team.sqlite3")))
        self.assertTrue(_ledger_changed(record("team.sqlite3", 0x80)))
        self.assertTrue(_ledger_changed(record("team.sqlite3-journal", 0x100)))
        # The watch lost events or ended: anything may have changed.
        self.assertTrue(_ledger_changed(record("", 0x4000, wd=-1)))
        self.assertTrue(_ledger_changed(record("", 0x400)))
        self.assertTrue(_ledger_changed(record("", 0x8000)))
        # Bytes that are not whole records must not cost a wake.
        self.assertTrue(_ledger_changed(b"event"))
        self.assertTrue(_ledger_changed(record("monitor-heartbeat.json")[:20]))

    def _idle_reader(self, temp):
        """A WAL ledger where "reader" has nothing to do, as an idle session's wait sees it."""
        project = Path(temp).resolve() / "project"
        project.mkdir()
        store = Store(project / "local state")
        migrate(store)
        peers = PeerStore(store)
        sender = store.join("agy", "sender", project)["id"]
        target = store.join("agy", "reader", project)["id"]
        team = peers.create(sender, "Test", "Share a result", ["sender", "reader"], "test")
        page = peers.sync(target, team["id"])
        peers.acknowledge(target, team["id"], page["team"]["epoch"], page["cursor"])
        with closing(sqlite3.connect(store.path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        return store, peers, project, sender, team

    def _counted_wait(self, store, project, timeout, background):
        """Run a real wait beside a background writer or reader; count its ledger reads."""
        stop = threading.Event()
        thread = threading.Thread(target=background, args=(stop,))
        thread.start()
        try:
            with patch("native_team.waiting.pending_state", wraps=pending_state) as reads:
                started = time.monotonic()
                result = wait(store.state, project, "reader", timeout=timeout, mode="actionable")
                elapsed = time.monotonic() - started
        finally:
            stop.set()
            thread.join()
        return result, reads.call_count, elapsed

    @unittest.skipUnless(
        sys.platform in {"linux", "win32"}, "the event watch is Linux/Windows only"
    )
    def test_an_idle_wait_sleeps_through_reads_and_other_files(self):
        # Live 12-10: eleven idle waits each ran at a full CPU core. Every read-only
        # connection's close was an event for every wait, including the wait's own.
        with tempfile.TemporaryDirectory() as temp:
            store, _, project, _, _ = self._idle_reader(temp)

            def chatter(stop):
                heartbeat = store.state / "monitor-heartbeat.json"
                while not stop.is_set():
                    with closing(
                        sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True)
                    ) as db:
                        db.execute("SELECT count(*) FROM members").fetchone()
                    heartbeat.write_text(str(time.time()))
                    time.sleep(0.002)

            result, reads, _ = self._counted_wait(store, project, 2, chatter)
        expected_mode = "inotify" if sys.platform == "linux" else "win32_notify"
        self.assertEqual(result["wait_mode"], expected_mode)
        self.assertEqual(result["reason"], "deadline")
        self.assertLessEqual(reads, 3)

    @unittest.skipUnless(
        sys.platform in {"linux", "win32"}, "the event watch is Linux/Windows only"
    )
    def test_a_message_still_wakes_an_idle_wait_at_once(self):
        with tempfile.TemporaryDirectory() as temp:
            store, peers, project, sender, team = self._idle_reader(temp)

            def post(stop):
                if not stop.wait(0.3):
                    peers.message(sender, team["id"], "direct", "Look", "wake-now", ["reader"])

            result, reads, elapsed = self._counted_wait(store, project, 20, post)
        self.assertTrue(result["ready"])
        self.assertIn("directed_context", result["reasons"])
        self.assertLess(elapsed, 3)
        self.assertLessEqual(reads, 6)

    @unittest.skipUnless(
        sys.platform in {"linux", "win32"}, "the event watch is Linux/Windows only"
    )
    def test_a_burst_of_commits_is_read_at_a_bounded_rate(self):
        with tempfile.TemporaryDirectory() as temp:
            store, _, project, _, _ = self._idle_reader(temp)

            def burst(stop):
                with closing(sqlite3.connect(store.path, timeout=5, isolation_level=None)) as db:
                    db.execute("CREATE TABLE IF NOT EXISTS burst(x)")
                    while not stop.is_set():
                        db.execute("INSERT INTO burst VALUES(1)")
                        time.sleep(0.002)

            result, reads, _ = self._counted_wait(store, project, 2, burst)
        self.assertEqual(result["reason"], "deadline")
        self.assertGreaterEqual(reads, 3)  # commits are still seen
        self.assertLessEqual(reads, 2 / RECHECK_SECONDS + 3)

