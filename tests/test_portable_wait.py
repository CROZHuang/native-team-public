import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from native_team.peers import PeerStore
from native_team.schema import migrate
from native_team.store import Store, TeamError
from native_team.waiting import wait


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
