"""Tests for `native-team resume` fast-restart & auto-link CLI/TUI and PreInvocation startup reminder."""

import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from native_team.identity import ConnectionIdentity
from native_team.peers import PeerStore
from native_team.quota_capture import atomic_json, capture_agy
from native_team.quota_collector import QuotaCollector
from native_team.quota_native import capture_directory
from native_team.resume import (
    build_launch_plans,
    build_member_launch_plan,
    discover_agy_candidates,
    execute_launch_plans,
    inspect_resume,
    run_agy_delayed_resume,
    run_interactive_tui,
    save_session_binding,
    wt_window_target,
)
from native_team.schema import migrate
from native_team.startup import session_start
from native_team.store import Store


class ResumeFeatureTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.state = self.root / "state"
        self.project = self.root / "project"
        self.project.mkdir(parents=True)
        self.agy_home = self.root / "fake-agy-home"
        (self.agy_home / "conversations").mkdir(parents=True)
        (self.agy_home / "brain").mkdir(parents=True)
        self.codex_home = self.root / "fake-codex-home"
        (self.codex_home / "sessions").mkdir(parents=True)

        self.store = Store(self.state)
        migrate(self.store)
        self.peers = PeerStore(self.store)

        self.conv_online = "11111111-2222-4333-8444-555555555555"
        self.conv_offline = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        self.conv_pending = "99999999-8888-4777-8666-555555555555"
        self.codex_uuid = "01a2429a-e0e7-76c0-88b9-df24a4d67a5a"
        self.claude_uuid = "22222222-3333-4444-8555-666666666666"

        # Populate fake agy local files (including SQLite -wal/-shm sidecars & brain directory)
        (self.agy_home / "conversations" / f"{self.conv_online}.db").write_bytes(b"sqlite")
        (self.agy_home / "conversations" / f"{self.conv_online}.db-wal").write_bytes(b"wal")
        (self.agy_home / "conversations" / f"{self.conv_offline}.pb").write_bytes(b"proto")
        (self.agy_home / "brain" / self.conv_pending).mkdir()

        self.m_online = self.store.join("agy", "peer-online", self.project)["id"]
        self.m_offline = self.store.join("agy", "peer-offline", self.project)["id"]
        self.m_pending = self.store.join("agy", "peer-pending", self.project)["id"]
        self.m_unbound = self.store.join("agy", "peer-unbound", self.project)["id"]
        self.m_codex = self.store.join("codex", "codex-worker", self.project, self.codex_uuid)["id"]
        self.m_claude = self.store.join("claude", "claude-system", self.project, self.claude_uuid)["id"]

        self.team = self.peers.create(
            self.m_online,
            "CoreTeam",
            "Test fast resume",
            [
                "peer-online",
                "peer-offline",
                "peer-pending",
                "peer-unbound",
                "codex-worker",
                "claude-system",
            ],
            "resume-team-1",
        )
        for mid in (
            self.m_online,
            self.m_offline,
            self.m_pending,
            self.m_unbound,
            self.m_codex,
            self.m_claude,
        ):
            p = self.peers.sync(mid, self.team["id"])
            self.peers.acknowledge(mid, self.team["id"], p["team"]["epoch"], p["cursor"])

        # Set up quota config + ingest conv_online & conv_offline into native_quota_sources,
        # while leaving conv_pending only as an un-ingested quota/agy-*.json file!
        self.qdir = capture_directory(self.state)
        now = time.time()
        atomic_json(self.qdir / "config.json", {"enabled": True, "warning_percent": 7})
        runtimes = {
            "rt:1": {"member_id": self.m_online, "connection": "rt:1:conn"},
            "rt:2": {"member_id": self.m_offline, "connection": "rt:2:conn"},
            "rt:3": {"member_id": self.m_pending, "connection": "rt:3:conn"},
        }
        atomic_json(
            self.qdir / "runtimes.json",
            {"enabled": True, "updated": now, "runtimes": runtimes},
        )
        for rt, cid, model in (
            ("rt:1", self.conv_online, "Gemini 4 Carbon (High)"),
            ("rt:2", self.conv_offline, "Gemini 4 Neon"),
        ):
            self.assertEqual(
                capture_agy(
                    {
                        "conversation_id": cid,
                        "email": "dev@example.test",
                        "model": {"id": model},
                        "quota": {"gemini-5h": {"remaining_fraction": 0.9}},
                    },
                    self.state,
                    runtime=rt,
                    now=now,
                ),
                "captured",
            )
        collector = QuotaCollector(self.store)
        with patch("native_team.quota_collector.publish_runtimes", return_value=runtimes):
            collector.collect_agy()

        # Write un-ingested agy-*.json for peer-pending (simulating reboot before monitor tick)
        self.assertEqual(
            capture_agy(
                {
                    "conversation_id": self.conv_pending,
                    "email": "dev@example.test",
                    "model": {"id": "Gemini 4 Flash"},
                    "quota": {"gemini-5h": {"remaining_fraction": 0.85}},
                },
                self.state,
                runtime="rt:3",
                now=now + 5,
            ),
            "captured",
        )

    def test_hmac_reverse_lookup_and_lock_collision_prevention(self):
        cands = discover_agy_candidates(self.agy_home)
        self.assertEqual(
            set(cands),
            {self.conv_online, self.conv_offline, self.conv_pending},
        )

        # Hold live MCP lock ONLY on peer-online (with 0 inbox_waits -> active turn!)
        cid = ConnectionIdentity(self.state)
        cid.acquire("agy", str(self.project), "peer-online")
        try:
            snap = inspect_resume(
                self.state, agy_home=self.agy_home, codex_home=self.codex_home
            )
        finally:
            cid.close()

        self.assertEqual(len(snap["teams"]), 1)
        by_alias = {m["alias"]: m for m in snap["teams"][0]["members"]}

        # 1. peer-online holds MCP lock (even with inbox_waits None/0): MUST NOT be default_selected!
        self.assertTrue(by_alias["peer-online"]["lock_held"])
        self.assertEqual(by_alias["peer-online"]["online_state"], "online_active")
        self.assertFalse(by_alias["peer-online"]["default_selected"])
        self.assertEqual(by_alias["peer-online"]["session_id"], self.conv_online)
        self.assertEqual(by_alias["peer-online"]["session_source"], "hmac")

        # 2. peer-offline is unlocked: MUST be default_selected with exact HMAC UUID!
        self.assertFalse(by_alias["peer-offline"]["lock_held"])
        self.assertEqual(by_alias["peer-offline"]["online_state"], "offline")
        self.assertTrue(by_alias["peer-offline"]["default_selected"])
        self.assertEqual(by_alias["peer-offline"]["session_id"], self.conv_offline)
        self.assertEqual(by_alias["peer-offline"]["session_source"], "hmac")

        # 3. peer-pending resolves from un-ingested quota/agy-*.json!
        self.assertEqual(by_alias["peer-pending"]["session_id"], self.conv_pending)
        self.assertTrue(by_alias["peer-pending"]["default_selected"])

        # 4. codex & claude resolve from ledger native_id; claude offline is default_selected, codex is opt-in
        self.assertEqual(by_alias["codex-worker"]["session_id"], self.codex_uuid)
        self.assertFalse(by_alias["codex-worker"]["default_selected"])
        self.assertEqual(by_alias["claude-system"]["session_id"], self.claude_uuid)
        self.assertTrue(by_alias["claude-system"]["default_selected"])

        # 5. Unreadable lock (alias_lock_held -> None) stays conservative: default_selected is False
        with patch("native_team.resume.alias_lock_held", return_value=None):
            snap_unknown = inspect_resume(
                self.state, agy_home=self.agy_home, codex_home=self.codex_home
            )
        for member in snap_unknown["teams"][0]["members"]:
            self.assertFalse(member["default_selected"])

    def test_windows_wt_encoded_command_and_three_provider_cli_shapes(self):
        snap = inspect_resume(
            self.state, agy_home=self.agy_home, codex_home=self.codex_home
        )
        team = snap["teams"][0]
        by_alias = {m["alias"]: m for m in team["members"]}
        bins = {"agy": "agy.exe", "codex": "codex.exe", "claude": "claude.exe"}

        agy_plan = build_member_launch_plan(
            by_alias["peer-offline"],
            team["name"],
            team_id=team["id"],
            windows=True,
            bins=bins,
            wt_bin="wt.exe",
        )
        self.assertEqual(
            agy_plan["cli_argv"][:6],
            ["agy.exe", "--resume", self.conv_offline, "--model", "Gemini 4 Neon", "-i"],
        )
        self.assertEqual(agy_plan["model"], "Gemini 4 Neon")
        self.assertEqual(agy_plan["model_source"], "quota")
        self.assertIn("--model", agy_plan["exec_argv"])
        self.assertIn("Gemini 4 Neon", agy_plan["exec_argv"])
        self.assertNotIn(";", agy_plan["prompt"])
        self.assertNotIn("\n", agy_plan["prompt"])
        self.assertEqual(agy_plan["launcher"], "wt")
        expected_win = wt_window_target(team["name"], team_id=team["id"], project=team["project"])
        self.assertTrue(expected_win.startswith("nt-coreteam-"))
        self.assertEqual(agy_plan["launch_argv"][:4], ["wt.exe", "-w", expected_win, "new-tab"])

        current_win_plan = build_member_launch_plan(
            by_alias["peer-offline"],
            team["name"],
            team_id=team["id"],
            window_mode="current",
            windows=True,
            bins=bins,
            wt_bin="wt.exe",
        )
        self.assertEqual(current_win_plan["launch_argv"][:4], ["wt.exe", "-w", "0", "new-tab"])
        # Verify Base64 UTF-16LE roundtrip preserves Chinese prompt, model, & checkout path with zero raw semicolons
        self.assertTrue(agy_plan["encoded_command"].isascii())
        self.assertNotIn(";", agy_plan["encoded_command"])
        decoded_ps = base64.b64decode(agy_plan["encoded_command"]).decode("utf-16-le")
        self.assertIn("team_join", decoded_ps)
        self.assertIn("peer-offline", decoded_ps)
        self.assertIn(self.conv_offline, decoded_ps)
        self.assertIn("Gemini 4 Neon", decoded_ps)

        codex_plan = build_member_launch_plan(
            by_alias["codex-worker"],
            team["name"],
            codex_mode="cli",
            windows=False,
            bins=bins,
        )
        self.assertEqual(
            codex_plan["cli_argv"][:3],
            ["codex.exe", "resume", self.codex_uuid],
        )

        claude_plan = build_member_launch_plan(
            by_alias["claude-system"],
            team["name"],
            windows=False,
            bins=bins,
        )
        self.assertEqual(
            claude_plan["cli_argv"][:3],
            ["claude.exe", "--resume", self.claude_uuid],
        )

        # Verify execute_launch_plans across dry_run, wt_tab, and in_place modes
        dry_res = execute_launch_plans([agy_plan], dry_run=True)
        self.assertEqual(dry_res[0]["mode"], "dry_run")
        self.assertFalse(dry_res[0]["launched"])

        popens = []
        wt_res = execute_launch_plans(
            [agy_plan],
            popen=lambda argv, **kw: popens.append((argv, kw)),
        )
        self.assertEqual(wt_res[0]["mode"], "wt_tab")
        self.assertEqual(len(popens), 1)

        runs = []

        class _Done:
            returncode = 0

        in_place_res = execute_launch_plans(
            [codex_plan],
            in_place=True,
            run=lambda argv, **kw: (runs.append(argv), _Done())[1],
        )
        self.assertEqual(in_place_res[0]["mode"], "in_place")
        self.assertEqual(runs[0], codex_plan["cli_argv"])

    def test_per_team_wt_window_batching_and_codex_desktop_deeplink(self):
        snap = inspect_resume(
            self.state,
            agy_home=self.agy_home,
            codex_home=self.codex_home,
            codex_desktop={"installed": True, "running": False},
        )
        team_a = snap["teams"][0]
        by_alias = {m["alias"]: m for m in team_a["members"]}
        bins = {"agy": "agy.exe", "codex": "codex.exe", "claude": "claude.exe"}

        # 1. CJK team names get distinct, pure-ASCII `nt-<digest8>` window IDs
        win_ops = wt_window_target("系统运维", team_id="50d0fed9-5aad-451c-9e05-cbc668decb22")
        win_game = wt_window_target("游戏开发", team_id="99887766-5544-4332-8110-aabbccddeeff")
        self.assertEqual(win_ops, "nt-50d0fed9")
        self.assertEqual(win_game, "nt-99887766")
        self.assertNotEqual(win_ops, win_game)

        # 2. Build 2 tabs for Team A, 1 tab for Team B, plus 1 Codex Desktop deep-link plan
        p_a1 = build_member_launch_plan(
            by_alias["peer-offline"],
            "系统运维",
            team_id="50d0fed9-5aad-451c-9e05-cbc668decb22",
            windows=True,
            bins=bins,
            wt_bin="wt.exe",
        )
        p_a2 = build_member_launch_plan(
            by_alias["peer-pending"],
            "系统运维",
            team_id="50d0fed9-5aad-451c-9e05-cbc668decb22",
            windows=True,
            bins=bins,
            wt_bin="wt.exe",
        )
        p_b1 = build_member_launch_plan(
            by_alias["claude-system"],
            "游戏开发",
            team_id="99887766-5544-4332-8110-aabbccddeeff",
            windows=True,
            bins=bins,
            wt_bin="wt.exe",
        )
        p_codex_desk = build_member_launch_plan(
            by_alias["codex-worker"],
            "游戏开发",
            team_id="99887766-5544-4332-8110-aabbccddeeff",
            codex_mode="auto",
            codex_desktop={"installed": True, "running": False},
            windows=True,
            bins=bins,
            wt_bin="wt.exe",
        )
        self.assertEqual(p_codex_desk["launcher"], "codex_desktop")
        self.assertEqual(p_codex_desk["deep_link"], f"codex://threads/{self.codex_uuid}")
        self.assertIsNone(p_codex_desk["wt_window"])

        # Non-UUID session_id must NEVER build a codex:// URI (prevents query injection) -> falls back to `codex app`
        unsafe_member = {**by_alias["codex-worker"], "session_id": "not-a-uuid"}
        p_codex_fallback = build_member_launch_plan(
            unsafe_member,
            "游戏开发",
            codex_mode="desktop",
            windows=True,
            bins=bins,
            wt_bin="wt.exe",
        )
        self.assertEqual(p_codex_fallback["launcher"], "codex_app")
        self.assertIsNone(p_codex_fallback["deep_link"])
        self.assertEqual(p_codex_fallback["launch_argv"][:2], ["codex.exe", "app"])

        # Explicit codex_mode='cli' puts Codex inside the team's wt.exe window instead of Desktop
        p_codex_cli = build_member_launch_plan(
            by_alias["codex-worker"],
            "游戏开发",
            team_id="99887766-5544-4332-8110-aabbccddeeff",
            codex_mode="cli",
            codex_desktop={"installed": True, "running": True},
            windows=True,
            bins=bins,
            wt_bin="wt.exe",
        )
        self.assertEqual(p_codex_cli["launcher"], "wt")
        self.assertEqual(p_codex_cli["wt_window"], "nt-99887766")

        # 3. Execute all 4 plans together:
        #    - Team A's 2 tabs MUST batch into 1 atomic `wt.exe -w nt-50d0fed9 new-tab ... ; new-tab ...` call
        #    - Team B's 1 tab MUST run in a separate `wt.exe -w nt-99887766 new-tab ...` call
        #    - Codex Desktop MUST dispatch via `open_url` without touching `wt.exe`!
        popens = []
        opened_urls = []
        results = execute_launch_plans(
            [p_a1, p_codex_desk, p_a2, p_b1],
            popen=lambda argv, **kw: popens.append(argv),
            open_url=opened_urls.append,
        )
        self.assertEqual([r["mode"] for r in results], ["wt_tab", "codex_desktop", "wt_tab", "wt_tab"])
        self.assertEqual(opened_urls, [f"codex://threads/{self.codex_uuid}"])
        self.assertEqual(len(popens), 2)
        self.assertEqual(popens[0][:3], ["wt.exe", "-w", "nt-50d0fed9"])
        self.assertIn(";", popens[0])
        self.assertEqual(popens[0].count("new-tab"), 2)
        self.assertEqual(popens[1][:3], ["wt.exe", "-w", "nt-99887766"])
        self.assertNotIn(";", popens[1])
        self.assertEqual(popens[1].count("new-tab"), 1)

    def test_interactive_tui_navigation_conversation_binding_and_launch(self):
        extra_conv = "77777777-6666-4555-8444-333333333333"
        (self.agy_home / "conversations" / f"{extra_conv}.db").write_bytes(b"extra")

        # Keys:
        # 1) Level 1 Team List: ENTER -> enters CoreTeam member list
        # 2) Level 2 Member List: peer-unbound has no UUID and is selected by default -> ENTER triggers Level 3 binder!
        # 3) Level 3 Binder: cursor starts at index 1 (first conversation) -> ENTER binds UUID & launches!
        keys = iter(["ENTER", "ENTER", "ENTER"])
        buf = io.StringIO()
        with (
            patch("native_team.resume.ensure_monitor_running", return_value={"started": True}) as mon_mock,
            patch(
                "native_team.resume.execute_launch_plans",
                side_effect=lambda plans, **kw: [
                    {**p, "launched": True, "mode": "mock_tab"} for p in plans
                ],
            ) as exec_mock,
        ):
            rc = run_interactive_tui(
                self.state,
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                read_key=lambda: next(keys),
                out=buf,
            )
        self.assertEqual(rc, 0)
        mon_mock.assert_called_once()
        exec_mock.assert_called_once()
        launched_plans = exec_mock.call_args[0][0]
        launched_aliases = {p["alias"] for p in launched_plans}
        # All 5 unlocked non-codex members were offline here -> all 5 launched, including newly bound peer-unbound!
        self.assertIn("peer-unbound", launched_aliases)
        unbound_plan = next(p for p in launched_plans if p["alias"] == "peer-unbound")
        self.assertIsNotNone(unbound_plan["session_id"])

        # Confirm binding persisted in state/resume-sessions.json
        snap_after = inspect_resume(
            self.state, agy_home=self.agy_home, codex_home=self.codex_home
        )
        ub_after = next(
            m for m in snap_after["teams"][0]["members"] if m["alias"] == "peer-unbound"
        )
        self.assertEqual(ub_after["session_id"], unbound_plan["session_id"])
        self.assertEqual(ub_after["session_source"], "bound")

    def test_cli_non_tty_json_dry_run_and_bind(self):
        manual_uuid = "fedcba98-7654-4321-8123-456789abcdef"
        save_session_binding(
            self.state,
            project=self.project,
            alias="peer-unbound",
            session_id=manual_uuid,
        )
        env = dict(os.environ)
        src_dir = Path(__file__).resolve().parents[1] / "src"
        if src_dir.is_dir():
            env["PYTHONPATH"] = str(src_dir) + (
                os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
            )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "native_team",
                "--state",
                str(self.state),
                "resume",
                "--team",
                "CoreTeam",
                "--alias",
                "peer-unbound",
                "--dry-run",
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(len(data["plans"]), 1)
        self.assertEqual(data["plans"][0]["alias"], "peer-unbound")
        self.assertEqual(data["plans"][0]["session_id"], manual_uuid)
        self.assertEqual(data["plans"][0]["mode"], "dry_run")

    def test_startup_pre_invocation_injects_only_when_unlocked_at_turn_zero(self):
        # 1. Unlocked at invocationNum == 0 -> injects rejoin reminder with terminationBehavior
        res_unlocked = session_start(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": self.conv_online,
            },
            self.state,
        )
        self.assertIn("injectSteps", res_unlocked)
        self.assertEqual(res_unlocked.get("terminationBehavior"), "")
        msg = res_unlocked["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("peer-online", msg)

        # 2. invocationNum == 1 -> no-op
        self.assertEqual(
            session_start(
                {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 1,
                    "conversationId": self.conv_online,
                },
                self.state,
            ),
            {},
        )

        # 3. Live MCP lock already held -> no-op so active sessions get zero noise!
        cid = ConnectionIdentity(self.state)
        cid.acquire("agy", str(self.project), "peer-online")
        try:
            self.assertEqual(
                session_start(
                    {
                        "hookEventName": "PreInvocation",
                        "invocationNum": 0,
                        "conversationId": self.conv_online,
                    },
                    self.state,
                ),
                {},
            )
        finally:
            cid.close()

        # 4. Classic SessionStart continues returning original shape
        res_classic = session_start(
            {
                "hookEventName": "SessionStart",
                "conversationId": self.conv_online,
            },
            self.state,
        )
        self.assertIn("injectSteps", res_classic)

    def test_windows_agy_delayed_resume_plan_and_batch_stagger(self):
        snap = inspect_resume(
            self.state, agy_home=self.agy_home, codex_home=self.codex_home
        )
        team = snap["teams"][0]
        by_alias = {m["alias"]: m for m in team["members"]}
        bins = {"agy": "agy.exe", "codex": "codex.exe", "claude": "claude.exe"}

        # Windows agy with session_id routes through `python -m native_team resume-launch` (no `-i`)
        win_plan = build_member_launch_plan(
            by_alias["peer-offline"],
            team["name"],
            team_id=team["id"],
            windows=True,
            bins=bins,
            wt_bin="wt.exe",
            python_bin="python.exe",
        )
        self.assertEqual(
            win_plan["exec_argv"][:6],
            ["python.exe", "-m", "native_team", "resume-launch", "--agy", "agy.exe"],
        )
        self.assertNotIn("-i", win_plan["exec_argv"])
        decoded_ps = base64.b64decode(win_plan["encoded_command"]).decode("utf-16-le")
        self.assertIn("resume-launch", decoded_ps)
        self.assertNotIn(" '-i' ", decoded_ps)
        self.assertIn("team_join", decoded_ps)

        # `--in-place` on Windows agy uses `exec_argv` (`resume-launch`) rather than `-i`
        runs = []

        class _Done:
            returncode = 0

        res = execute_launch_plans(
            [win_plan],
            in_place=True,
            run=lambda argv, **kw: (runs.append(argv), _Done())[1],
        )
        self.assertEqual(res[0]["mode"], "in_place")
        self.assertEqual(runs[0], win_plan["exec_argv"])

        # POSIX agy remains direct `cli_argv` (no Windows CONIN wrapper)
        posix_plan = build_member_launch_plan(
            by_alias["peer-offline"],
            team["name"],
            team_id=team["id"],
            windows=False,
            bins=bins,
        )
        self.assertEqual(posix_plan["exec_argv"], posix_plan["cli_argv"])
        self.assertEqual(posix_plan["stagger_seconds"], 0.0)

        # Batch build assigns incremental stagger ONLY to bound Windows `agy` plans
        batch_pairs = [
            (team, by_alias["peer-online"]),
            (team, by_alias["claude-system"]),
            (team, by_alias["peer-offline"]),
            (team, by_alias["peer-unbound"]),
            (team, by_alias["peer-pending"]),
        ]
        plans = build_launch_plans(
            batch_pairs,
            windows=True,
            bins=bins,
            wt_bin="wt.exe",
            stagger_step=1.5,
            python_bin="python.exe",
        )
        self.assertEqual(
            [p["stagger_seconds"] for p in plans],
            [0.0, 0.0, 1.5, 0.0, 3.0],
        )
        self.assertNotIn("--stagger", plans[0]["exec_argv"])
        self.assertEqual(plans[2]["exec_argv"][-2:], ["--stagger", "1.5"])
        self.assertEqual(plans[4]["exec_argv"][-2:], ["--stagger", "3"])
        self.assertEqual(plans[1]["exec_argv"], plans[1]["cli_argv"])
        self.assertEqual(plans[3]["exec_argv"], plans[3]["cli_argv"])

    def test_run_agy_delayed_resume_waits_for_experiments_guards_user_input_and_cleans_log(self):
        # 1. Normal ready flow: waits for both ready markers, injects prompt + CR, cleans temp log, survives Ctrl+C
        captured_cmd = []
        created_logs = []
        written = []
        done_event = threading.Event()

        class _ReadyProc:
            def __init__(self, log_path):
                self._rc = None
                self._wait_calls = 0

                def _drive():
                    time.sleep(0.03)
                    log_path.write_text(
                        "CLI ready for user input\nStarting experiment refresh after login\n",
                        encoding="utf-8",
                    )
                    time.sleep(0.03)
                    # Simulate two-wave refresh (e.g. CCPA -> AICode Mendel switch)
                    log_path.write_text(
                        "CLI ready for user input\n"
                        "Starting experiment refresh after login\n"
                        "Experiments refreshed after login\n"
                        "Starting experiment refresh after login\n",
                        encoding="utf-8",
                    )
                    time.sleep(0.04)
                    # Must NOT inject while wave-2 refresh is still in flight
                    if written:
                        raise AssertionError("Injected before wave-2 experiment refresh completed")
                    log_path.write_text(
                        "CLI ready for user input\n"
                        "Starting experiment refresh after login\n"
                        "Experiments refreshed after login\n"
                        "Starting experiment refresh after login\n"
                        "Experiments refreshed after login\n",
                        encoding="utf-8",
                    )
                    done_event.wait(timeout=3.0)
                    self._rc = 0

                self._t = threading.Thread(target=_drive, daemon=True)
                self._t.start()

            def poll(self):
                return self._rc

            def wait(self):
                self._wait_calls += 1
                if self._wait_calls == 1:
                    raise KeyboardInterrupt
                self._t.join(timeout=3.0)
                return 0 if self._rc is None else self._rc

        def _fake_popen(cmd):
            captured_cmd.append(list(cmd))
            lp = Path(cmd[cmd.index("--log-file") + 1])
            created_logs.append(lp)
            return _ReadyProc(lp)

        def _fake_writer(txt):
            written.append(txt)
            if txt == "\r":
                done_event.set()
            return (True, 0, len(txt) * 2)

        sleeps = []
        buf = io.StringIO()
        real_sleep = time.sleep

        def _track_sleep(sec):
            sleeps.append(sec)
            real_sleep(min(sec, 0.02))

        rc = run_agy_delayed_resume(
            "agy.exe",
            self.conv_offline,
            "请恢复 Native Team 连接",
            stagger=1.5,
            settle=0.05,
            ready_timeout=3.0,
            popen=_fake_popen,
            writer=_fake_writer,
            sleep=_track_sleep,
            temp_dir=self.root,
            out=buf,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps[0], 1.5)
        self.assertIn("1.5s", buf.getvalue())
        self.assertEqual(captured_cmd[0][:4], ["agy.exe", "--resume", self.conv_offline, "--log-file"])
        self.assertNotIn("-i", captured_cmd[0])
        self.assertEqual(written, ["请恢复 Native Team 连接", "\r"])
        self.assertFalse(created_logs[0].exists())

        # 2. User-input guard: if HandleUserInput appears before injection, skip auto-injection completely
        written_guard = []
        guard_logs = []

        class _UserTypedProc:
            def __init__(self, log_path):
                self._rc = None

                def _drive():
                    log_path.write_text(
                        "CLI ready for user input\nHandleUserInput called with text: hi\n",
                        encoding="utf-8",
                    )
                    time.sleep(0.12)
                    self._rc = 0

                self._t = threading.Thread(target=_drive, daemon=True)
                self._t.start()

            def poll(self):
                return self._rc

            def wait(self):
                self._t.join(timeout=3.0)
                return 0

        rc_guard = run_agy_delayed_resume(
            "agy.exe",
            self.conv_offline,
            "should-not-inject",
            settle=0.05,
            ready_timeout=2.0,
            popen=lambda cmd: (
                guard_logs.append(Path(cmd[cmd.index("--log-file") + 1])),
                _UserTypedProc(guard_logs[-1]),
            )[1],
            writer=lambda txt: (written_guard.append(txt), (True, 0, len(txt) * 2))[1],
            sleep=_track_sleep,
            temp_dir=self.root,
        )
        self.assertEqual(rc_guard, 0)
        self.assertEqual(written_guard, [])
        self.assertFalse(guard_logs[0].exists())

        # 3. Fallback timeout: if upstream log wording changes, still injects after ready_timeout
        written_fallback = []
        fb_done = threading.Event()
        fb_logs = []

        class _SilentLogProc:
            def __init__(self):
                self._rc = None

                def _drive():
                    fb_done.wait(timeout=3.0)
                    self._rc = 0

                self._t = threading.Thread(target=_drive, daemon=True)
                self._t.start()

            def poll(self):
                return self._rc

            def wait(self):
                self._t.join(timeout=3.0)
                return 0

        def _fb_writer(txt):
            written_fallback.append(txt)
            if txt == "\r":
                fb_done.set()
            return (True, 0, len(txt) * 2)

        rc_fb = run_agy_delayed_resume(
            "agy.exe",
            self.conv_offline,
            "fallback-prompt",
            settle=0.0,
            ready_timeout=0.5,
            popen=lambda cmd: (
                fb_logs.append(Path(cmd[cmd.index("--log-file") + 1])),
                _SilentLogProc(),
            )[1],
            writer=_fb_writer,
            sleep=_track_sleep,
            temp_dir=self.root,
        )
        self.assertEqual(rc_fb, 0)
        self.assertEqual(written_fallback, ["fallback-prompt", "\r"])
        self.assertFalse(fb_logs[0].exists())

    def test_cli_resume_launch_is_hidden_and_validates_session(self):
        env = dict(os.environ)
        src_dir = Path(__file__).resolve().parents[1] / "src"
        if src_dir.is_dir():
            env["PYTHONPATH"] = str(src_dir) + (
                os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
            )
        help_proc = subprocess.run(
            [sys.executable, "-m", "native_team", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(help_proc.returncode, 0)
        self.assertNotIn("==SUPPRESS==", help_proc.stdout)
        self.assertNotIn("\n    resume-launch", help_proc.stdout)

        bad_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "native_team",
                "resume-launch",
                "--agy",
                "agy.exe",
                "--session",
                "bad session id with spaces!",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertNotEqual(bad_proc.returncode, 0)
        self.assertIn("Invalid agy session ID", bad_proc.stderr)

    def test_pre_exit_model_and_effort_inheritance_across_providers_and_overrides(self):
        # 1. Newer AGY local transcript tail overrides stale quota model (e.g. switched right before exit)
        tx_offline = (
            self.agy_home
            / "brain"
            / self.conv_offline
            / ".system_generated/logs/transcript.jsonl"
        )
        tx_offline.parent.mkdir(parents=True, exist_ok=True)
        tx_offline.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "hi"})
            + "\n"
            + json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-carbon-high",
                    "content": "ok",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        future_ts = time.time() + 120.0
        os.utime(tx_offline, (future_ts, future_ts))

        # 2. Older AGY transcript loses to newer statusline quota model (e.g. switched via /model without new turn)
        tx_online = (
            self.agy_home
            / "brain"
            / self.conv_online
            / ".system_generated/logs/transcript.jsonl"
        )
        tx_online.parent.mkdir(parents=True, exist_ok=True)
        tx_online.write_text(
            json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-flash",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        old_ts = time.time() - 3600.0
        os.utime(tx_online, (old_ts, old_ts))

        # 3. Codex local session JSONL turn_context (>128KB before EOF) supplies both model and effort
        codex_log = (
            self.codex_home
            / "sessions/2026/12/13"
            / f"rollout-2026-12-13T01-00-00-{self.codex_uuid}.jsonl"
        )
        codex_log.parent.mkdir(parents=True, exist_ok=True)
        codex_log.write_text(
            json.dumps(
                {
                    "type": "turn_context",
                    "payload": {
                        "model": "gpt-6.3-astra",
                        "effort": "xhigh",
                    },
                }
            )
            + "\n"
            + (json.dumps({"type": "response_item", "payload": {"text": "x" * 4000}}) + "\n") * 45,
            encoding="utf-8",
        )

        snap = inspect_resume(
            self.state, agy_home=self.agy_home, codex_home=self.codex_home
        )
        team = snap["teams"][0]
        by_alias = {m["alias"]: m for m in team["members"]}
        bins = {"agy": "agy.exe", "codex": "codex.exe", "claude": "claude.exe"}

        self.assertEqual(by_alias["peer-offline"]["model"], "gemini-4-carbon-high")
        self.assertEqual(by_alias["peer-offline"]["model_source"], "transcript")
        self.assertEqual(by_alias["peer-online"]["model"], "Gemini 4 Carbon (High)")
        self.assertEqual(by_alias["peer-online"]["model_source"], "quota")
        self.assertEqual(by_alias["codex-worker"]["model"], "gpt-6.3-astra")
        self.assertEqual(by_alias["codex-worker"]["effort"], "xhigh")
        self.assertEqual(by_alias["codex-worker"]["model_source"], "session")

        # AGY plan inherits transcript model into both cli_argv and Windows resume-launch exec_argv
        agy_plan = build_member_launch_plan(
            by_alias["peer-offline"],
            team["name"],
            team_id=team["id"],
            windows=True,
            bins=bins,
            wt_bin="wt.exe",
            python_bin="python.exe",
        )
        self.assertEqual(agy_plan["model"], "gemini-4-carbon-high")
        self.assertIn("--model", agy_plan["exec_argv"])
        self.assertEqual(
            agy_plan["exec_argv"][agy_plan["exec_argv"].index("--model") + 1],
            "gemini-4-carbon-high",
        )
        decoded_ps = base64.b64decode(agy_plan["encoded_command"]).decode("utf-16-le")
        self.assertIn("gemini-4-carbon-high", decoded_ps)

        # Codex CLI plan passes `-m <model> -c model_reasoning_effort=<effort>` before positional session ID
        codex_cli_plan = build_member_launch_plan(
            by_alias["codex-worker"],
            team["name"],
            team_id=team["id"],
            codex_mode="cli",
            windows=False,
            bins=bins,
        )
        self.assertEqual(
            codex_cli_plan["cli_argv"][:7],
            [
                "codex.exe",
                "resume",
                "-m",
                "gpt-6.3-astra",
                "-c",
                "model_reasoning_effort=xhigh",
                self.codex_uuid,
            ],
        )

        # Claude plan passes recorded `--model` and optional `--effort`
        claude_member = {**by_alias["claude-system"], "model": "claude-opus-5-5-high"}
        claude_plan = build_member_launch_plan(
            claude_member,
            team["name"],
            windows=False,
            bins=bins,
            effort_override="high",
        )
        self.assertEqual(
            claude_plan["cli_argv"][:7],
            [
                "claude.exe",
                "--resume",
                self.claude_uuid,
                "--model",
                "claude-opus-5-5-high",
                "--effort",
                "high",
            ],
        )

        # `--no-inherit-model` (`inherit_model=False`) omits model and effort flags completely
        no_inh_plan = build_member_launch_plan(
            by_alias["peer-offline"],
            team["name"],
            windows=True,
            bins=bins,
            wt_bin="wt.exe",
            inherit_model=False,
        )
        self.assertEqual(no_inh_plan["model"], "")
        self.assertNotIn("--model", no_inh_plan["cli_argv"])
        self.assertNotIn("--model", no_inh_plan["exec_argv"])

        # Explicit model_override replaces inherited model and does NOT leak old inherited effort
        ovr_codex = build_member_launch_plan(
            by_alias["codex-worker"],
            team["name"],
            codex_mode="cli",
            windows=False,
            bins=bins,
            model_override="gpt-5-mini",
        )
        self.assertEqual(ovr_codex["model"], "gpt-5-mini")
        self.assertEqual(ovr_codex["effort"], "")
        self.assertEqual(ovr_codex["model_source"], "override")
        self.assertNotIn("-c", ovr_codex["cli_argv"])

        # `run_agy_delayed_resume` forwards `--model` and `--effort` before `--log-file`
        seen_cmds = []

        class _QuickProc:
            def poll(self):
                return 0

            def wait(self):
                return 0

        rc = run_agy_delayed_resume(
            "agy.exe",
            self.conv_offline,
            "",
            model="Gemini 4 Carbon (Low)",
            effort="low",
            popen=lambda cmd: (seen_cmds.append(list(cmd)), _QuickProc())[1],
            writer=lambda txt: (True, 0, 0),
            temp_dir=self.root,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            seen_cmds[0][:7],
            [
                "agy.exe",
                "--resume",
                self.conv_offline,
                "--model",
                "Gemini 4 Carbon (Low)",
                "--effort",
                "low",
            ],
        )
        self.assertEqual(seen_cmds[0][7], "--log-file")

        # TUI `i` key toggles inherit_model off before launch
        keys = iter(["ENTER", "i", "ENTER", "ENTER"])
        buf = io.StringIO()
        with (
            patch("native_team.resume.ensure_monitor_running", return_value={"started": True}),
            patch(
                "native_team.resume.execute_launch_plans",
                side_effect=lambda plans, **kw: [
                    {**p, "launched": True, "mode": "mock_tab"} for p in plans
                ],
            ) as exec_mock,
        ):
            rc_tui = run_interactive_tui(
                self.state,
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                read_key=lambda: next(keys),
                out=buf,
            )
        self.assertEqual(rc_tui, 0)
        self.assertTrue(all(p["model"] == "" for p in exec_mock.call_args[0][0]))

        # CLI `--no-inherit-model` and `--model` flags work end-to-end
        env = dict(os.environ)
        env["CODEX_HOME"] = str(self.codex_home)
        src_dir = Path(__file__).resolve().parents[1] / "src"
        if src_dir.is_dir():
            env["PYTHONPATH"] = str(src_dir) + (
                os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
            )
        p_no = subprocess.run(
            [
                sys.executable,
                "-m",
                "native_team",
                "--state",
                str(self.state),
                "resume",
                "--team",
                "CoreTeam",
                "--alias",
                "peer-offline",
                "--no-inherit-model",
                "--dry-run",
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(p_no.returncode, 0, p_no.stderr)
        self.assertEqual(json.loads(p_no.stdout)["plans"][0]["model"], "")

        p_ovr = subprocess.run(
            [
                sys.executable,
                "-m",
                "native_team",
                "--state",
                str(self.state),
                "resume",
                "--team",
                "CoreTeam",
                "--alias",
                "peer-offline",
                "--model",
                "Gemini 4 Carbon (High)",
                "--dry-run",
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(p_ovr.returncode, 0, p_ovr.stderr)
        self.assertEqual(
            json.loads(p_ovr.stdout)["plans"][0]["model"],
            "Gemini 4 Carbon (High)",
        )


if __name__ == "__main__":
    unittest.main()
