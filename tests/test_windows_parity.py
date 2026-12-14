"""Windows feature-parity tests: Win32 process/lock identity, agy/Claude capture,
Live View session model & switches, inbox_waits, --mode recovery, and win32_notify.
"""

from contextlib import closing
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from native_team.availability import Availability
from native_team.peers import PeerStore
from native_team.quota_capture import atomic_json, capture_agy, pseudonym
from native_team.quota_collector import QuotaCollector
from native_team.quota_native import alias_lock_owner, capture_directory
from native_team.quota_store import QuotaStore
from native_team.recovery import _win_watches, alias_lock_held
from native_team.schema import migrate
from native_team.store import Store
from native_team.waiting import _win_ledger_changed
from native_team.win_proc import (
    find_root_ancestor,
    parse_file_notify_buffer,
    win_agy_runtime,
    win_claude_client,
)
from native_team.workbench_data import team_detail


def _pack_notify(names):
    """Build a raw Windows FILE_NOTIFY_INFORMATION buffer for unit testing."""
    chunks = []
    for idx, name in enumerate(names):
        encoded = name.encode("utf-16-le")
        raw_len = 12 + len(encoded)
        padded = (raw_len + 3) & ~3
        next_offset = 0 if idx == len(names) - 1 else padded
        chunk = struct.pack("<III", next_offset, 3, len(encoded)) + encoded
        chunks.append(chunk.ljust(padded, b"\0"))
    return b"".join(chunks)


class WinProcPortableUnitTests(unittest.TestCase):
    def test_parse_file_notify_buffer_and_ledger_filter(self):
        buf = _pack_notify(["monitor-heartbeat.json", "team.sqlite3-shm"])
        names = parse_file_notify_buffer(buf)
        self.assertEqual(names, ["monitor-heartbeat.json", "team.sqlite3-shm"])
        self.assertFalse(_win_ledger_changed(names))

        wal_buf = _pack_notify(["monitor-heartbeat.json", "TEAM.SQLITE3-WAL"])
        wal_names = parse_file_notify_buffer(wal_buf)
        self.assertEqual(wal_names, ["monitor-heartbeat.json", "TEAM.SQLITE3-WAL"])
        self.assertTrue(_win_ledger_changed(wal_names))

        # Overflow (empty buffer) -> None -> must wake so no commit is ever missed.
        self.assertIsNone(parse_file_notify_buffer(b""))
        self.assertTrue(_win_ledger_changed(None))
        # Truncated record -> None -> safe wake.
        self.assertIsNone(parse_file_notify_buffer(b"\x01\x02\x03"))

    def test_win_agy_runtime_and_claude_client_climb_three_layer_venv_chain(self):
        # agy.exe (100) -> native-team.exe (200) -> venv python.exe (300) -> runtime python.exe (400)
        tree = {
            400: (300, "python.exe"),
            300: (200, "python.exe"),
            200: (100, "native-team.exe"),
            100: (50, "agy.exe"),
            50: (10, "powershell.exe"),
            # Claude chain: claude.exe (500) -> native-team.exe (600) -> python.exe (700)
            700: (600, "python.exe"),
            600: (500, "native-team.exe"),
            500: (50, "claude.exe"),
        }
        times = {100: 134416052242564942, 500: 134416059999999999}
        with (
            patch("native_team.win_proc.process_creation_time", side_effect=times.get),
            patch("native_team.win_proc.process_image_path", return_value=None),
        ):
            self.assertEqual(
                win_agy_runtime(400, tree=tree),
                "win:100:134416052242564942",
            )
            claude = win_claude_client(700, tree=tree)
            self.assertIsNotNone(claude)
            self.assertEqual(claude["pid"], 500)
            self.assertEqual(claude["start"], "134416059999999999")
            self.assertEqual(find_root_ancestor(400, {100: "m1"}, tree=tree), 100)
            self.assertIsNone(find_root_ancestor(700, {100: "m1"}, tree=tree))


@unittest.skipUnless(sys.platform == "win32" and os.name == "nt", "Windows-only live OS tests")
class WindowsLiveParityTests(unittest.TestCase):
    def test_alias_lock_owner_and_release_across_real_windows_process(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            state = root / "state"
            state.mkdir()
            project = root / "proj"
            project.mkdir()

            holder_code = (
                "import sys, time; from pathlib import Path; "
                "from native_team.identity import ConnectionIdentity; "
                "cid = ConnectionIdentity(Path(sys.argv[1])); "
                "cid.acquire('agy', sys.argv[2], 'system'); "
                "print('LOCKED', flush=True); "
                "sys.stdin.readline(); "
                "cid.close()"
            )
            env = dict(os.environ)
            src_dir = str(Path(__file__).resolve().parents[1] / "src")
            env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            proc = subprocess.Popen(
                [sys.executable, "-c", holder_code, str(state), str(project)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                line = proc.stdout.readline().strip()
                self.assertEqual(line, "LOCKED")
                self.assertTrue(alias_lock_held(state, "agy", str(project), "system"))
                owner_pid = alias_lock_owner(state, "agy", str(project), "system", None)
                self.assertIsInstance(owner_pid, int)
                self.assertGreater(owner_pid, 0)
            finally:
                proc.stdin.write("\n")
                proc.stdin.flush()
                proc.wait(timeout=10)
                proc.stdin.close()
                proc.stdout.close()
                proc.stderr.close()

            self.assertFalse(alias_lock_held(state, "agy", str(project), "system"))
            self.assertIsNone(alias_lock_owner(state, "agy", str(project), "system", None))

            # A stale/spoofed .owner.json without an actively held lock must never validate!
            stale = list(state.glob("agy-*.lock"))
            self.assertEqual(len(stale), 1)
            owner_file = stale[0].with_suffix(".owner.json")
            atomic_json(
                owner_file,
                {"version": 1, "provider": "agy", "pid": os.getpid(), "start": "99999"},
            )
            self.assertIsNone(alias_lock_owner(state, "agy", str(project), "system", None))

    def test_agy_capture_drives_session_model_switches_and_live_view_moods(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            project = root / "proj"
            project.mkdir()
            store = Store(root / "state")
            migrate(store)
            peers = PeerStore(store)
            a1 = store.join("agy", "system", project)["id"]
            a2 = store.join("agy", "my-computer", project)["id"]
            team = peers.create(a1, "SysOps", "Windows parity", ["system", "my-computer"], "init")
            for actor in (a1, a2):
                p = peers.sync(actor, team["id"])
                peers.acknowledge(actor, team["id"], p["team"]["epoch"], p["cursor"])

            quota_dir = capture_directory(store.state)
            atomic_json(
                quota_dir / "config.json",
                {
                    "enabled": True,
                    "warning_percent": 7,
                    "reserve_percent": 14,
                    "critical_percent": 1,
                    "manage_claude": True,
                    "primary_teams": [],
                },
            )
            fake_runtime = f"win:{os.getpid()}:1234567890"
            runtimes = {
                fake_runtime: {
                    "member_id": a1,
                    "connection": f"{fake_runtime}:{os.getpid()}:1234567890",
                }
            }
            now = time.time() - 100
            with closing(store.connect()) as db:
                db.execute("UPDATE peer_teams SET created=? WHERE id=?", (now - 10, team["id"]))
                db.commit()
            atomic_json(
                quota_dir / "runtimes.json",
                {"enabled": True, "updated": now, "runtimes": runtimes},
            )
            collector = QuotaCollector(store)
            quota_svc = QuotaStore(store)

            # 1. Initial capture with Carbon model at healthy quota
            res1 = capture_agy(
                {
                    "conversation_id": "conv-win-1",
                    "email": "user@example.test",
                    "model": {"id": "Gemini 4 Carbon (High)"},
                    "quota": {
                        "gemini-5h": {"remaining_fraction": 0.80, "reset_time": now + 18000},
                        "gemini-weekly": {"remaining_fraction": 0.60, "reset_time": now + 86400 * 4},
                    },
                },
                store.state,
                runtime=fake_runtime,
                now=now,
            )
            self.assertEqual(res1, "captured")
            with patch("native_team.quota_collector.publish_runtimes", return_value=runtimes):
                collector.collect_agy()
            quota_svc.reconcile(now=now + 1, threshold=7)

            detail1 = team_detail(store.state, team["id"])
            sys_m1 = next(m for m in detail1["members"] if m["alias"] == "system")
            self.assertEqual(sys_m1["native_quota"]["model"], "Gemini 4 Carbon (High)")

            # 2. Switch model to Neon + drop weekly to 5% (conserve posture -> Live View sweat mood)
            res2 = capture_agy(
                {
                    "conversation_id": "conv-win-1",
                    "email": "user@example.test",
                    "model": {"id": "Gemini 4 Neon (XHigh)"},
                    "quota": {
                        "gemini-5h": {"remaining_fraction": 0.50, "reset_time": now + 18000},
                        "gemini-weekly": {"remaining_fraction": 0.05, "reset_time": now + 86400 * 4},
                    },
                },
                store.state,
                runtime=fake_runtime,
                now=now + 20,
            )
            self.assertEqual(res2, "captured")
            with patch("native_team.quota_collector.publish_runtimes", return_value=runtimes):
                collector.collect_agy()
            quota_svc.reconcile(now=now + 21, threshold=7)

            detail2 = team_detail(store.state, team["id"])
            sys_m2 = next(m for m in detail2["members"] if m["alias"] == "system")
            self.assertEqual(sys_m2["native_quota"]["model"], "Gemini 4 Neon (XHigh)")
            self.assertEqual(sys_m2["availability"]["posture"], "conserve")
            model_events = [
                e for e in detail2["workflow"]["events"] if e["target_type"] == "model"
            ]
            self.assertEqual(len(model_events), 1)
            self.assertEqual(model_events[0]["previous"], "Gemini 4 Carbon (High)")
            self.assertEqual(model_events[0]["model"], "Gemini 4 Neon (XHigh)")
            self.assertEqual(len(detail2["workflow"]["model_spans"]["system"]), 2)

            # 3. Quota exhausted -> sleeping / cooldown hold. The five-hour window keeps the reset
            # it reported above: a reading whose reset is more than five minutes earlier than the
            # held one is an older view of the account and never replaces it (select_window).
            res3 = capture_agy(
                {
                    "conversation_id": "conv-win-1",
                    "email": "user@example.test",
                    "model": {"id": "Gemini 4 Neon (XHigh)"},
                    "quota": {
                        "gemini-5h": {"remaining_fraction": 0.0, "reset_time": now + 18000},
                        "gemini-weekly": {"remaining_fraction": 0.05, "reset_time": now + 86400 * 4},
                    },
                },
                store.state,
                runtime=fake_runtime,
                now=now + 40,
            )
            self.assertEqual(res3, "captured")
            with patch("native_team.quota_collector.publish_runtimes", return_value=runtimes):
                collector.collect_agy()
            quota_svc.reconcile(now=now + 41, threshold=7)
            self.assertTrue(Availability(store).get(a1)["held"])

    def test_windows_wait_registration_watches_and_recovery_mode_wakeup(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            project = root / "proj"
            project.mkdir()
            store = Store(root / "state")
            migrate(store)
            peers = PeerStore(store)
            sender = store.join("agy", "sender", project)["id"]
            reader = store.join("agy", "reader", project)["id"]
            team = peers.create(sender, "Recovery", "Test", ["sender", "reader"], "rec")
            for actor in (sender, reader):
                p = peers.sync(actor, team["id"])
                peers.acknowledge(actor, team["id"], p["team"]["epoch"], p["cursor"])

            # Spawn a real child subprocess running wait --mode recovery
            child_code = (
                "import json, sys; from pathlib import Path; "
                "from native_team.waiting import wait; "
                "res = wait(Path(sys.argv[1]), sys.argv[2], 'reader', timeout=15, mode='recovery'); "
                "print(json.dumps(res), flush=True)"
            )
            env = dict(os.environ)
            src_dir = str(Path(__file__).resolve().parents[1] / "src")
            env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            proc = subprocess.Popen(
                [sys.executable, "-c", child_code, str(store.state), str(project)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            try:
                # Poll briefly until child registers its lock under state/waits/
                found = {}
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    with closing(store.connect()) as db:
                        # Treat our current test process (os.getpid()) as the client root!
                        found = _win_watches(db, store.state, {os.getpid(): reader})
                    if found["recovery"].get(reader):
                        break
                    time.sleep(0.05)
                self.assertEqual(len(found["recovery"].get(reader, [])), 1)
                self.assertEqual(found["inbox"].get(reader, []), [])
                target_instance = found["recovery"][reader][0]
                self.assertTrue(target_instance.startswith("win:"))

                # An unrelated root PID must NOT see this child's wait!
                with closing(store.connect()) as db:
                    unrelated = _win_watches(db, store.state, {99999999: reader})
                self.assertEqual(unrelated["recovery"], {})

                # Offer recovery targeting the child's exact Windows instance -> child wakes via win32_notify!
                now = time.time()
                with store.transaction() as db:
                    db.execute(
                        """INSERT INTO native_quota_recovery(
                            member_id,incident,state,target,due_at,offered_at,
                            confirmed_at,received_at,detail,watch_count,updated
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            reader,
                            "inc-win-1",
                            "offered",
                            target_instance,
                            now - 1,
                            now,
                            now,
                            None,
                            "Windows recovery test",
                            1,
                            now,
                        ),
                    )
                out, err = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0, err)
                payload = json.loads(out.strip())
                self.assertTrue(payload["ready"])
                self.assertEqual(payload["wait_mode"], "win32_notify")
                self.assertEqual(payload["mode"], "recovery")
                self.assertIn("quota_recovery_attempt", payload["reasons"])
                self.assertEqual(payload["recovery"]["incident"], "inc-win-1")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

            # Once child exits, wait lock is immediately released and _win_watches sees 0 waits.
            with closing(store.connect()) as db:
                after = _win_watches(db, store.state, {os.getpid(): reader})
            self.assertEqual(after["recovery"], {})

    def test_statusline_tap_node_writes_valid_agy_snapshot_for_collector(self):
        tap = Path.home() / "agy-status" / "statusline-tap.cjs"
        if not tap.is_file():
            self.skipTest("Local statusline-tap.cjs not present")
        with tempfile.TemporaryDirectory() as temp:
            fake_home = Path(temp).resolve()
            nt_state = fake_home / ".local" / "state" / "native-team"
            project = fake_home / "proj"
            project.mkdir(parents=True)
            store = Store(nt_state)
            migrate(store)
            peers = PeerStore(store)
            a1 = store.join("agy", "system", project)["id"]
            a2 = store.join("agy", "peer2", project)["id"]
            team = peers.create(a1, "TapTest", "Bridge test", ["system", "peer2"], "tap")
            for actor in (a1, a2):
                p = peers.sync(actor, team["id"])
                peers.acknowledge(actor, team["id"], p["team"]["epoch"], p["cursor"])

            qdir = capture_directory(nt_state)
            now = time.time()
            atomic_json(qdir / "config.json", {"enabled": True, "warning_percent": 7})
            # Node's process.ppid will be this Python test process's os.getpid()!
            direct_runtime = f"win:{os.getpid()}:999888777"
            runtimes = {
                direct_runtime: {
                    "member_id": a1,
                    "connection": f"{direct_runtime}:{os.getpid()}:999888777",
                }
            }
            atomic_json(
                qdir / "runtimes.json",
                {"enabled": True, "updated": now, "runtimes": runtimes},
            )
            sample_payload = {
                "conversation_id": "conv-tap-e2e-1",
                "email": "TapUser@Example.Test",
                "model": {"id": "Gemini 4 Neon (XHigh)", "display_name": "Gemini 4 Neon (XHigh)"},
                "quota": {
                    "gemini-5h": {"remaining_fraction": 0.72, "reset_time": "2030-01-01T00:00:00Z"},
                    "gemini-weekly": {"remaining_fraction": 0.45, "reset_time": "2030-01-05T00:00:00Z"},
                },
                "terminal_width": 100,
                "agent_state": "idle",
            }
            env = dict(os.environ, USERPROFILE=str(fake_home), HOME=str(fake_home))
            run = subprocess.run(
                ["node", str(tap)],
                input=json.dumps(sample_payload),
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=10,
            )
            self.assertEqual(run.returncode, 0, run.stderr)

            collector = QuotaCollector(store)
            with patch("native_team.quota_collector.publish_runtimes", return_value=runtimes):
                collector.collect_agy()
            detail = team_detail(nt_state, team["id"])
            member = next(m for m in detail["members"] if m["alias"] == "system")
            self.assertEqual(member["native_quota"]["model"], "Gemini 4 Neon (XHigh)")
            buckets = {w["bucket"]: w["remaining"] for w in member["native_quota"]["windows"]}
            self.assertAlmostEqual(buckets["gemini-5h"], 72.0, places=3)
            self.assertAlmostEqual(buckets["gemini-weekly"], 45.0, places=3)
            # Confirm Node HMAC matches Python pseudonym byte-for-byte
            key = (qdir / "identity.key").read_bytes()
            expected_sess = pseudonym(key, "agy-session", "conv-tap-e2e-1")
            expected_acct = pseudonym(key, "agy-account", "tapuser@example.test")
            with closing(store.connect()) as db:
                row = db.execute(
                    "SELECT session_key, account_key FROM native_quota_sources WHERE member_id=?",
                    (a1,),
                ).fetchone()
            self.assertEqual(row["session_key"], expected_sess)
            self.assertEqual(row["account_key"], expected_acct)


if __name__ == "__main__":
    unittest.main()
