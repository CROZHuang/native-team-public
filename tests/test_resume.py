"""Tests for `native-team resume` fast-restart & auto-link CLI/TUI and PreInvocation startup reminder."""

import base64
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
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
    _TerminalInputClassifier,
    _print_launch_summary,
    build_launch_plans,
    build_member_launch_plan,
    detect_codex_desktop,
    detect_posix_terminal,
    discover_agy_candidates,
    execute_launch_plans,
    inspect_resume,
    iterm2_applescript,
    macos_terminal_applescript,
    posix_shell_script,
    reconnect_prompt,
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
        if os.name == "posix" and hasattr(signal, "SIGALRM"):
            test_name = self.id()

            def _watchdog(_signum, _frame):
                raise AssertionError(f"Test timed out after 90s: {test_name}")

            prev_alarm = signal.signal(signal.SIGALRM, _watchdog)
            signal.alarm(90)

            def _cancel_watchdog():
                signal.alarm(0)
                signal.signal(signal.SIGALRM, prev_alarm)

            self.addCleanup(_cancel_watchdog)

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
        self.claude_home = self.root / "fake-claude-home"
        (self.claude_home / "projects").mkdir(parents=True)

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

        # POSIX bound agy also routes through `python -m native_team resume-launch` (PTY delayed resume)
        posix_plan = build_member_launch_plan(
            by_alias["peer-offline"],
            team["name"],
            team_id=team["id"],
            windows=False,
            platform="linux",
            posix_terminal={"launcher": "shell", "binary": None},
            bins=bins,
            python_bin="python3",
        )
        self.assertEqual(
            posix_plan["exec_argv"][:6],
            ["python3", "-m", "native_team", "resume-launch", "--agy", "agy.exe"],
        )
        self.assertNotIn("-i", posix_plan["exec_argv"])
        self.assertEqual(posix_plan["stagger_seconds"], 0.0)
        self.assertIn("IsDaemon=true", posix_plan["prompt"])
        self.assertIn("IsDaemon=true", reconnect_prompt("agy", str(self.project), "peer-offline", windows=False))

        # Batch build assigns incremental stagger to bound `agy` plans on both Windows and POSIX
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

        posix_plans = build_launch_plans(
            batch_pairs,
            windows=False,
            platform="darwin",
            posix_terminal={"launcher": "iterm2", "binary": "/usr/bin/osascript"},
            bins=bins,
            stagger_step=1.5,
            python_bin="python3",
        )
        self.assertEqual(
            [p["stagger_seconds"] for p in posix_plans],
            [0.0, 0.0, 1.5, 0.0, 3.0],
        )
        self.assertEqual(posix_plans[2]["exec_argv"][-2:], ["--stagger", "1.5"])
        self.assertEqual(posix_plans[4]["exec_argv"][-2:], ["--stagger", "3"])
        self.assertEqual(posix_plans[1]["exec_argv"], posix_plans[1]["cli_argv"])
        self.assertEqual(posix_plans[3]["exec_argv"], posix_plans[3]["cli_argv"])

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

    def test_claude_session_model_effort_inheritance_and_no_inherit_skips_transcripts(self):
        claude_log = (
            self.claude_home / "projects" / "-sample-proj" / f"{self.claude_uuid}.jsonl"
        )
        claude_log.parent.mkdir(parents=True, exist_ok=True)
        claude_log.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "assistant",
                            "effort": "high",
                            "message": {"model": "claude-opus-5", "content": "SECRET_TEXT_1"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "effort": "xhigh",
                            "message": {"model": "claude-opus-5-5", "content": "SECRET_TEXT_2"},
                        }
                    ),
                    # Subagent sidechain and synthetic entries must NOT override main session metadata
                    json.dumps(
                        {
                            "type": "assistant",
                            "isSidechain": True,
                            "effort": "low",
                            "message": {"model": "claude-haiku-4"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "effort": "low",
                            "message": {"model": "<synthetic>"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "effort": "low",
                            "message": {"model": "--invalid-model"},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        snap = inspect_resume(
            self.state,
            agy_home=self.agy_home,
            codex_home=self.codex_home,
            claude_home=self.claude_home,
        )
        team = snap["teams"][0]
        claude_member = next(m for m in team["members"] if m["alias"] == "claude-system")
        self.assertEqual(claude_member["model"], "claude-opus-5-5")
        self.assertEqual(claude_member["effort"], "xhigh")
        self.assertEqual(claude_member["model_source"], "session")
        # Never leak raw transcript content into snapshot JSON
        self.assertNotIn("SECRET_TEXT", json.dumps(snap))

        plan = build_member_launch_plan(
            claude_member,
            team["name"],
            team_id=team["id"],
            windows=False,
            platform="linux",
            posix_terminal={"launcher": "shell", "binary": None},
            bins={"claude": "claude"},
        )
        self.assertEqual(
            plan["cli_argv"][:7],
            [
                "claude",
                "--resume",
                self.claude_uuid,
                "--model",
                "claude-opus-5-5",
                "--effort",
                "xhigh",
            ],
        )

        # `inherit_model=False` must skip ALL local transcript tail reads completely
        with (
            patch(
                "native_team.resume.read_agy_session_model",
                side_effect=AssertionError("must not read agy transcript"),
            ),
            patch(
                "native_team.resume.read_codex_session_model",
                side_effect=AssertionError("must not read codex transcript"),
            ),
            patch(
                "native_team.resume.read_claude_session_model",
                side_effect=AssertionError("must not read claude transcript"),
            ),
        ):
            snap_no_inh = inspect_resume(
                self.state,
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                claude_home=self.claude_home,
                inherit_model=False,
            )
        cm_no = next(m for m in snap_no_inh["teams"][0]["members"] if m["alias"] == "claude-system")
        self.assertEqual(cm_no["effort"], "")

        # Interactive TUI with `inherit_model=False` (`--no-inherit-model`) must ALSO skip all
        # three transcript readers across initial snapshot, `r` refresh, and Level-3 agy picker!
        extra_conv = "88888888-7777-4666-8555-444444444444"
        (self.agy_home / "conversations" / f"{extra_conv}.db").write_bytes(b"extra")
        tui_keys = iter(["r", "ENTER", "ENTER", "ENTER"])
        tui_buf = io.StringIO()
        with (
            patch(
                "native_team.resume.read_agy_session_model",
                side_effect=AssertionError("TUI must not read agy transcript when inherit_model=False"),
            ),
            patch(
                "native_team.resume.read_codex_session_model",
                side_effect=AssertionError("TUI must not read codex transcript when inherit_model=False"),
            ),
            patch(
                "native_team.resume.read_claude_session_model",
                side_effect=AssertionError("TUI must not read claude transcript when inherit_model=False"),
            ),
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
                inherit_model=False,
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                claude_home=self.claude_home,
                read_key=lambda: next(tui_keys),
                out=tui_buf,
            )
        self.assertEqual(rc_tui, 0)
        launched_plans = exec_mock.call_args[0][0]
        self.assertTrue(launched_plans)
        self.assertTrue(all(p["model"] == "" and p["effort"] == "" for p in launched_plans))

    def test_macos_iterm2_terminal_app_codex_desktop_and_fallback(self):
        # 1. macOS Codex.app detection in ~/Applications & ps running check (no CLI false positive)
        fake_user_app = self.root / "Applications" / "Codex.app"
        fake_user_app.mkdir(parents=True)

        class _PsOut:
            def __init__(self, stdout, returncode=0):
                self.stdout = stdout
                self.returncode = returncode

        d_cli_only = detect_codex_desktop(
            platform="darwin",
            app_paths=[self.root / "missing/Codex.app", fake_user_app],
            ps_runner=lambda *a, **kw: _PsOut("/usr/local/bin/codex resume 123\n"),
        )
        self.assertEqual(d_cli_only, {"installed": True, "running": False})

        d_running = detect_codex_desktop(
            platform="darwin",
            app_paths=[fake_user_app],
            ps_runner=lambda *a, **kw: _PsOut(
                "/Users/dev/Applications/Codex.app/Contents/MacOS/Codex --foo\n"
            ),
        )
        self.assertEqual(d_running, {"installed": True, "running": True})

        d_absent = detect_codex_desktop(
            platform="darwin",
            app_paths=[self.root / "missing/Codex.app"],
            ps_runner=lambda *a, **kw: self.fail("ps should not run when Codex.app is absent"),
        )
        self.assertEqual(d_absent, {"installed": False, "running": False})

        # 2. macOS terminal auto-detection priority (TMUX > active app > installed iTerm2 > Terminal.app > SSH tmux)
        self.assertEqual(
            detect_posix_terminal(
                platform="darwin",
                env={"TMUX": "/tmp/tmux-1000/default,1,0"},
                which=lambda n: f"/opt/homebrew/bin/{n}" if n == "tmux" else "/usr/bin/osascript",
            )["launcher"],
            "tmux",
        )
        self.assertEqual(
            detect_posix_terminal(
                platform="darwin",
                env={"TERM_PROGRAM": "iTerm.app"},
                which=lambda n: "/usr/bin/osascript" if n == "osascript" else None,
            )["launcher"],
            "iterm2",
        )
        self.assertEqual(
            detect_posix_terminal(
                platform="darwin",
                env={"TERM_PROGRAM": "Apple_Terminal"},
                which=lambda n: "/usr/bin/osascript" if n == "osascript" else None,
                app_exists=lambda p: True,
            )["launcher"],
            "macos_terminal",
        )
        self.assertEqual(
            detect_posix_terminal(
                platform="darwin",
                env={},
                which=lambda n: "/usr/bin/osascript" if n == "osascript" else None,
                app_exists=lambda p: str(p).endswith("iTerm.app"),
            )["launcher"],
            "iterm2",
        )
        self.assertEqual(
            detect_posix_terminal(
                platform="darwin",
                env={},
                which=lambda n: "/usr/bin/osascript" if n == "osascript" else None,
                app_exists=lambda p: False,
            )["launcher"],
            "macos_terminal",
        )
        self.assertEqual(
            detect_posix_terminal(
                platform="darwin",
                env={"SSH_CONNECTION": "10.0.0.1 1234 10.0.0.2 22"},
                which=lambda n: f"/usr/bin/{n}" if n in ("osascript", "tmux") else None,
                app_exists=lambda p: True,
            )["launcher"],
            "tmux_session",
        )

        # 3. iTerm2 per-team atomic AppleScript batching + macOS Codex Desktop `open codex://`
        snap = inspect_resume(
            self.state,
            agy_home=self.agy_home,
            codex_home=self.codex_home,
            claude_home=self.claude_home,
            codex_desktop={"installed": True, "running": False},
        )
        team_a = snap["teams"][0]
        by_alias = {m["alias"]: m for m in team_a["members"]}
        bins = {"agy": "/opt/homebrew/bin/agy", "codex": "/opt/homebrew/bin/codex", "claude": "/opt/homebrew/bin/claude"}
        iterm = {"launcher": "iterm2", "binary": "/usr/bin/osascript"}

        team_a_dict = {"id": "50d0fed9-5aad-451c-9e05-cbc668decb22", "name": "OpsTeam"}
        team_b_dict = {"id": "99887766-5544-4332-8110-aabbccddeeff", "name": "GameTeam"}
        plans_iterm = build_launch_plans(
            [
                (team_a_dict, by_alias["peer-offline"]),
                (team_b_dict, by_alias["codex-worker"]),
                (team_a_dict, by_alias["peer-pending"]),
                (team_b_dict, by_alias["claude-system"]),
            ],
            window_mode="team",
            codex_mode="auto",
            codex_desktop={"installed": True, "running": False},
            windows=False,
            platform="darwin",
            posix_terminal=iterm,
            bins=bins,
            python_bin="/usr/bin/python3",
        )
        self.assertEqual(plans_iterm[0]["launcher"], "iterm2")
        self.assertEqual(plans_iterm[1]["launcher"], "codex_desktop")
        self.assertEqual(plans_iterm[1]["launch_argv"], ["open", f"codex://threads/{self.codex_uuid}"])
        self.assertEqual(plans_iterm[2]["launcher"], "iterm2")
        self.assertEqual(plans_iterm[3]["launcher"], "iterm2")
        # User values MUST NOT be interpolated into the AppleScript source itself
        self.assertNotIn("OpsTeam", iterm2_applescript())
        self.assertNotIn(self.conv_offline, iterm2_applescript())

        run_calls = []
        popen_calls = []

        class _OkRun:
            returncode = 0
            stdout = ""
            stderr = ""

        res_iterm = execute_launch_plans(
            plans_iterm,
            popen=lambda argv, **kw: popen_calls.append(argv),
            run=lambda argv, **kw: (run_calls.append((argv, kw)), _OkRun())[1],
            open_url=None,
        )
        self.assertEqual(
            [r["mode"] for r in res_iterm],
            ["iterm2_tab", "codex_desktop", "iterm2_tab", "iterm2_tab"],
        )
        self.assertEqual(popen_calls, [["open", f"codex://threads/{self.codex_uuid}"]])
        # Explicit opener plans (`['open', url]`) MUST use `popen` even if host has `os.startfile`/open_url
        popen_explicit = []
        res_explicit = execute_launch_plans(
            [plans_iterm[1]],
            popen=lambda argv, **kw: popen_explicit.append(argv),
            open_url=lambda url: self.fail(f"explicit opener plan must not call open_url({url!r})"),
        )
        self.assertEqual(res_explicit[0]["mode"], "codex_desktop")
        self.assertEqual(popen_explicit, [["open", f"codex://threads/{self.codex_uuid}"]])
        # Two teams -> exactly 2 atomic `osascript -` calls: Team A has 2 tabs (len=7), Team B has 1 tab (len=5)
        self.assertEqual(len(run_calls), 2)
        self.assertEqual(run_calls[0][0][:3], ["/usr/bin/osascript", "-", "team"])
        self.assertEqual(len(run_calls[0][0]), 7)
        self.assertEqual(run_calls[0][1]["input"], iterm2_applescript())
        self.assertIn("resume-launch", run_calls[0][0][4])
        self.assertEqual(run_calls[1][0][:3], ["/usr/bin/osascript", "-", "team"])
        self.assertEqual(len(run_calls[1][0]), 5)

        # iTerm2 current-window mode + Automation TCC failure fallback to copyable manual command
        cur_plan = build_member_launch_plan(
            by_alias["claude-system"],
            "OpsTeam",
            team_id=team_a_dict["id"],
            window_mode="current",
            windows=False,
            platform="darwin",
            posix_terminal=iterm,
            bins=bins,
        )
        self.assertEqual(cur_plan["wt_window"], "0")
        self.assertEqual(cur_plan["launch_argv"][:3], ["/usr/bin/osascript", "-", "current"])

        class _DeniedRun:
            returncode = 1
            stdout = ""
            stderr = "Not authorized to send Apple events to iTerm2."

        res_denied = execute_launch_plans(
            [cur_plan],
            run=lambda argv, **kw: _DeniedRun(),
        )
        self.assertFalse(res_denied[0]["launched"])
        self.assertEqual(res_denied[0]["mode"], "manual_command")
        self.assertIn("Not authorized", res_denied[0]["error"])
        buf = io.StringIO()
        _print_launch_summary(res_denied, out=buf)
        self.assertIn("Not authorized", buf.getvalue())
        self.assertIn(cur_plan["copyable"], buf.getvalue())

        # 4. Terminal.app batching
        mac_term = {"launcher": "macos_terminal", "binary": "/usr/bin/osascript"}
        plans_term = build_launch_plans(
            [
                (team_a_dict, by_alias["peer-offline"]),
                (team_a_dict, by_alias["claude-system"]),
            ],
            windows=False,
            platform="darwin",
            posix_terminal=mac_term,
            bins=bins,
            python_bin="/usr/bin/python3",
        )
        term_runs = []
        res_term = execute_launch_plans(
            plans_term,
            run=lambda argv, **kw: (term_runs.append((argv, kw)), _OkRun())[1],
        )
        self.assertEqual([r["mode"] for r in res_term], ["macos_terminal_window", "macos_terminal_window"])
        self.assertEqual(len(term_runs), 1)
        self.assertEqual(term_runs[0][0][:2], ["/usr/bin/osascript", "-"])
        self.assertEqual(len(term_runs[0][0]), 6)
        self.assertEqual(term_runs[0][1]["input"], macos_terminal_applescript())

        # 5. Native macOS CI check: compile Terminal.app AppleScript with real `osacompile`
        if sys.platform == "darwin" and shutil.which("osacompile"):
            src_scpt = self.root / "terminal.applescript"
            out_scpt = self.root / "terminal.scpt"
            src_scpt.write_text(macos_terminal_applescript(), encoding="utf-8")
            comp = subprocess.run(
                ["osacompile", "-o", str(out_scpt), str(src_scpt)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(comp.returncode, 0, comp.stderr)
            self.assertTrue(out_scpt.is_file())

    def test_linux_gnome_terminal_tmux_and_headless_tmux_session(self):
        # 1. Linux terminal auto-detection priority
        self.assertEqual(
            detect_posix_terminal(
                platform="linux",
                env={"TMUX": "/tmp/tmux-1000/default,1,0", "DISPLAY": ":0"},
                which=lambda n: f"/usr/bin/{n}" if n in ("tmux", "gnome-terminal") else None,
            )["launcher"],
            "tmux",
        )
        self.assertEqual(
            detect_posix_terminal(
                platform="linux",
                env={"DISPLAY": ":0"},
                which=lambda n: f"/usr/bin/{n}" if n in ("tmux", "gnome-terminal") else None,
            )["launcher"],
            "gnome_terminal",
        )
        self.assertEqual(
            detect_posix_terminal(
                platform="linux",
                env={"WAYLAND_DISPLAY": "wayland-0"},
                which=lambda n: f"/usr/bin/{n}" if n == "gnome-terminal" else None,
            )["launcher"],
            "gnome_terminal",
        )
        self.assertEqual(
            detect_posix_terminal(
                platform="linux",
                env={},
                which=lambda n: f"/usr/bin/{n}" if n in ("tmux", "gnome-terminal") else None,
            )["launcher"],
            "tmux_session",
        )
        self.assertEqual(
            detect_posix_terminal(
                platform="linux",
                env={},
                which=lambda n: None,
            )["launcher"],
            "shell",
        )

        snap = inspect_resume(
            self.state,
            agy_home=self.agy_home,
            codex_home=self.codex_home,
            claude_home=self.claude_home,
        )
        team_a = snap["teams"][0]
        by_alias = {m["alias"]: m for m in team_a["members"]}
        bins = {"agy": "/usr/local/bin/agy", "codex": "/usr/local/bin/codex", "claude": "/usr/local/bin/claude"}
        team_a_dict = {"id": "50d0fed9-5aad-451c-9e05-cbc668decb22", "name": "OpsTeam"}
        team_b_dict = {"id": "99887766-5544-4332-8110-aabbccddeeff", "name": "GameTeam"}

        # 2. GNOME Terminal per-team grouping (--window for first tab of each team, --tab for subsequent tabs)
        #    Even with interleaved input [TeamA_1, TeamB_1, TeamA_2], TeamA's tabs MUST open consecutively
        #    before TeamB opens a new window so `--tab` never lands in the wrong team's window!
        gt = {"launcher": "gnome_terminal", "binary": "/usr/bin/gnome-terminal"}
        gt_plans = build_launch_plans(
            [
                (team_a_dict, by_alias["peer-offline"]),
                (team_b_dict, by_alias["peer-pending"]),
                (team_a_dict, by_alias["claude-system"]),
            ],
            window_mode="team",
            windows=False,
            platform="linux",
            posix_terminal=gt,
            bins=bins,
            python_bin="/usr/bin/python3",
        )
        gt_popens = []
        gt_res = execute_launch_plans(
            gt_plans,
            popen=lambda argv, **kw: gt_popens.append(argv),
        )
        self.assertEqual(
            [(r["alias"], r["mode"]) for r in gt_res],
            [
                ("peer-offline", "gnome_terminal_tab"),
                ("peer-pending", "gnome_terminal_tab"),
                ("claude-system", "gnome_terminal_tab"),
            ],
        )
        self.assertEqual(len(gt_popens), 3)
        self.assertEqual(gt_popens[0][:3], ["/usr/bin/gnome-terminal", "--window", "--role=nt-opsteam-50d0fed9"])
        self.assertEqual(gt_popens[1][:2], ["/usr/bin/gnome-terminal", "--tab"])
        self.assertEqual(gt_popens[2][:3], ["/usr/bin/gnome-terminal", "--window", "--role=nt-gameteam-99887766"])
        for cmd in gt_popens:
            self.assertIn("--", cmd)
            sep = cmd.index("--")
            self.assertEqual(cmd[sep + 1 : sep + 3], ["/bin/sh", "-c"])

        # GNOME Terminal failure falls back to manual_command
        class _FailProc:
            def wait(self, timeout=None):
                return 1

        gt_fail = execute_launch_plans([gt_plans[0]], popen=lambda argv, **kw: _FailProc())
        self.assertFalse(gt_fail[0]["launched"])
        self.assertEqual(gt_fail[0]["mode"], "manual_command")

        # 3. Inside $TMUX: argv list with `/bin/sh -c <quoted script>`
        tmux_in = {"launcher": "tmux", "binary": "/usr/bin/tmux"}
        tmux_plan = build_member_launch_plan(
            by_alias["claude-system"],
            "OpsTeam",
            team_id=team_a_dict["id"],
            windows=False,
            platform="linux",
            posix_terminal=tmux_in,
            bins=bins,
        )
        self.assertEqual(
            tmux_plan["launch_argv"][:9],
            ["/usr/bin/tmux", "new-window", "-n", "claude-system", "-c", str(self.project), "--", "/bin/sh", "-c"],
        )

        # 4. Headless tmux_session: creates session on first member, adds window on second, prints attach hint
        tmux_sess = {"launcher": "tmux_session", "binary": "/usr/bin/tmux"}
        ts_plans = build_launch_plans(
            [
                (team_a_dict, by_alias["peer-offline"]),
                (team_a_dict, by_alias["claude-system"]),
            ],
            window_mode="team",
            windows=False,
            platform="linux",
            posix_terminal=tmux_sess,
            bins=bins,
            python_bin="/usr/bin/python3",
        )
        self.assertEqual(ts_plans[0]["wt_window"], "nt-opsteam-50d0fed9")
        ts_calls = []

        class _TmuxRes:
            def __init__(self, rc):
                self.returncode = rc
                self.stdout = ""
                self.stderr = ""

        def _mock_tmux_run(argv, **kw):
            ts_calls.append(argv)
            if argv[1] == "has-session":
                return _TmuxRes(1)
            return _TmuxRes(0)

        ts_res = execute_launch_plans(ts_plans, run=_mock_tmux_run)
        self.assertEqual([r["mode"] for r in ts_res], ["tmux_session", "tmux_session"])
        self.assertEqual(ts_res[0]["attach_command"], "tmux attach -t nt-opsteam-50d0fed9")
        self.assertEqual([c[1] for c in ts_calls], ["has-session", "new-session", "new-window"])
        buf = io.StringIO()
        _print_launch_summary(ts_res, out=buf)
        self.assertIn("tmux attach -t nt-opsteam-50d0fed9", buf.getvalue())

        # `window_mode="current"` in headless tmux_session targets shared `nt-resume`
        ts_cur = build_member_launch_plan(
            by_alias["claude-system"],
            "OpsTeam",
            team_id=team_a_dict["id"],
            window_mode="current",
            windows=False,
            platform="linux",
            posix_terminal=tmux_sess,
            bins=bins,
        )
        self.assertEqual(ts_cur["wt_window"], "nt-resume")

        # 5. POSIX shell wrapper quotes spaces/special chars safely
        quoted_script = posix_shell_script(
            "/tmp/dir with 'quotes'",
            "Team · peer's",
            ["[Native Team] $HOME `uname`"],
            ["/bin/echo", "hello world"],
            stay_open=False,
        )
        self.assertIn("'/tmp/dir with '\"'\"'quotes'\"'\"''", quoted_script)
        self.assertIn("'[Native Team] $HOME `uname`'", quoted_script)

        # 6. Live isolated tmux integration smoke test on POSIX hosts where tmux is installed
        real_tmux = shutil.which("tmux")
        if os.name == "posix" and real_tmux:
            sock_name = f"nt-test-{os.getpid()}-{int(time.time() * 1000) % 100000}"
            wrapper = self.root / "tmux-isolated"
            wrapper.write_text(
                f"#!/bin/sh\nexec {real_tmux} -L {sock_name} \"$@\"\n",
                encoding="utf-8",
            )
            os.chmod(wrapper, 0o755)
            self.addCleanup(
                lambda: subprocess.run(
                    [real_tmux, "-L", sock_name, "kill-server"],
                    capture_output=True,
                    timeout=5,
                )
            )
            sess_name = "nt-live-smoke"
            live_plans = [
                {
                    **ts_plans[0],
                    "alias": "win-one",
                    "wt_window": sess_name,
                    "launch_argv": [
                        str(wrapper),
                        "new-session",
                        "-d",
                        "-s",
                        sess_name,
                        "-n",
                        "win-one",
                        "-c",
                        str(self.project),
                        "--",
                        "/bin/sh",
                        "-c",
                        "sleep 30",
                    ],
                },
                {
                    **ts_plans[1],
                    "alias": "win-two",
                    "wt_window": sess_name,
                    "launch_argv": [
                        str(wrapper),
                        "new-session",
                        "-d",
                        "-s",
                        sess_name,
                        "-n",
                        "win-two",
                        "-c",
                        str(self.project),
                        "--",
                        "/bin/sh",
                        "-c",
                        "sleep 30",
                    ],
                },
            ]
            live_res = execute_launch_plans(live_plans)
            self.assertEqual([r["launched"] for r in live_res], [True, True])
            self.assertEqual([r["mode"] for r in live_res], ["tmux_session", "tmux_session"])
            listed = subprocess.run(
                [real_tmux, "-L", sock_name, "list-windows", "-t", sess_name, "-F", "#W"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertEqual(listed.stdout.splitlines(), ["win-one", "win-two"])

    def _run_posix_pty_case(
        self,
        tag,
        agy_bin,
        prompt_text,
        *,
        model=None,
        effort=None,
        settle=0.05,
        ready_timeout=3.0,
        trigger_file=None,
        chunks=None,
    ):
        """Run `run_agy_delayed_resume` behind an outer PTY whose master is continuously drained.

        Uses a single-purpose child subprocess (instead of a thread) to drain `outer_master`
        and feed optional `chunks`, keeping the test process single-threaded before `pty.fork()`
        while preventing macOS/BSD PTY output-queue stalls.
        """
        import pty
        import termios

        cap_file = self.root / f"pty-cap-{tag}.bin"
        stop_file = self.root / f"pty-stop-{tag}"
        harness_code = "\n".join(
            [
                "import os, pathlib, select, sys, time",
                "fd = int(sys.argv[1])",
                "os.set_blocking(fd, False)",
                f"cap_path = pathlib.Path({str(cap_file)!r})",
                f"stop_path = pathlib.Path({str(stop_file)!r})",
                f"trig_path = pathlib.Path({str(trigger_file)!r}) if {trigger_file is not None!r} else None",
                f"chunks = {list(chunks or [])!r}",
                "captured = bytearray()",
                "sent = not bool(chunks)",
                "send_idx = 0",
                "next_send_at = None",
                "deadline = time.monotonic() + 20.0",
                "while time.monotonic() < deadline:",
                "    if trig_path and not sent and trig_path.exists():",
                "        if next_send_at is None:",
                "            next_send_at = time.monotonic() + chunks[0][0]",
                "        while send_idx < len(chunks) and time.monotonic() >= next_send_at:",
                "            try:",
                "                os.write(fd, chunks[send_idx][1])",
                "            except OSError:",
                "                sent = True",
                "                break",
                "            send_idx += 1",
                "            if send_idx < len(chunks):",
                "                next_send_at = time.monotonic() + chunks[send_idx][0]",
                "            else:",
                "                sent = True",
                "    try:",
                "        r, _, _ = select.select([fd], [], [], 0.01)",
                "    except OSError:",
                "        break",
                "    if fd in r:",
                "        try:",
                "            data = os.read(fd, 4096)",
                "        except BlockingIOError:",
                "            data = None",
                "        except OSError:",
                "            break",
                "        if data == b'':",
                "            break",
                "        if data:",
                "            captured.extend(data)",
                "    if stop_path.exists():",
                "        while True:",
                "            try:",
                "                mr, _, _ = select.select([fd], [], [], 0.03)",
                "            except OSError:",
                "                break",
                "            if fd not in mr:",
                "                break",
                "            try:",
                "                more = os.read(fd, 4096)",
                "            except OSError:",
                "                break",
                "            if not more:",
                "                break",
                "            captured.extend(more)",
                "        break",
                "cap_path.write_bytes(bytes(captured))",
            ]
        )

        outer_master, outer_slave = pty.openpty()
        orig_attrs = termios.tcgetattr(outer_slave)
        harness = subprocess.Popen(
            [sys.executable, "-c", harness_code, str(outer_master)],
            pass_fds=(outer_master,),
        )
        restored_attrs = None
        try:
            rc = run_agy_delayed_resume(
                str(agy_bin),
                self.conv_offline,
                prompt_text,
                model=model,
                effort=effort,
                settle=settle,
                ready_timeout=ready_timeout,
                temp_dir=self.root,
                pty_fds=(outer_slave, outer_slave),
            )
            restored_attrs = termios.tcgetattr(outer_slave)
        finally:
            try:
                stop_file.write_text("1", encoding="utf-8")
            except OSError:
                pass
            try:
                harness.wait(timeout=5)
            except subprocess.TimeoutExpired:
                harness.kill()
                harness.wait(timeout=5)
            for fd in (outer_master, outer_slave):
                try:
                    os.close(fd)
                except OSError:
                    pass
        captured = cap_file.read_bytes() if cap_file.is_file() else b""
        return rc, orig_attrs, restored_attrs, captured

    def _assert_termios_restored(self, orig_attrs, restored_attrs):
        import termios

        names = ("iflag", "oflag", "cflag", "lflag", "ispeed", "ospeed", "cc")
        # On Darwin/XNU, restoring ICANON with TCSANOW can leave transient kernel
        # PENDIN (0x20000000) set in lflag; preserve exact comparison on Linux
        # and across all other flags and cc entries.
        darwin_pendin = (
            getattr(termios, "PENDIN", 0x20000000) if sys.platform == "darwin" else 0
        )
        diffs = []
        for idx, (orig_v, rest_v) in enumerate(zip(orig_attrs, restored_attrs)):
            name = names[idx] if idx < len(names) else f"field[{idx}]"
            if idx == 3 and darwin_pendin:
                if (orig_v & ~darwin_pendin) != (rest_v & ~darwin_pendin):
                    diffs.append(
                        f"{idx}:{name} orig=0x{orig_v:x} restored=0x{rest_v:x} xor=0x{orig_v ^ rest_v:x}"
                    )
            elif orig_v != rest_v:
                if isinstance(orig_v, int) and isinstance(rest_v, int):
                    diffs.append(
                        f"{idx}:{name} orig=0x{orig_v:x} restored=0x{rest_v:x} xor=0x{orig_v ^ rest_v:x}"
                    )
                else:
                    diffs.append(f"{idx}:{name} orig={orig_v!r} restored={rest_v!r}")
        if diffs or len(orig_attrs) != len(restored_attrs):
            self.fail(
                "termios attributes not restored"
                + (f" (len {len(orig_attrs)} vs {len(restored_attrs)})" if len(orig_attrs) != len(restored_attrs) else "")
                + (": " + "; ".join(diffs) if diffs else "")
            )

    @unittest.skipIf(os.name == "nt", "POSIX PTY delayed resume runs on Linux/macOS")
    def test_posix_pty_delayed_resume_end_to_end_and_non_tty_fallback(self):
        result_file = self.root / "pty-result.json"
        fake_agy = self.root / "fake-agy.py"
        fake_agy.write_text(
            "\n".join(
                [
                    f"#!{sys.executable}",
                    "import json, os, pathlib, select, sys, time",
                    "args = sys.argv[1:]",
                    "log_path = pathlib.Path(args[args.index('--log-file') + 1])",
                    "has_ctty = False",
                    "try:",
                    "    with open('/dev/tty', 'rb+', buffering=0) as tty_f:",
                    "        has_ctty = tty_f.isatty()",
                    "except OSError:",
                    "    has_ctty = False",
                    "log_path.write_text('CLI ready for user input\\nStarting experiment refresh after login\\n', encoding='utf-8')",
                    "time.sleep(0.05)",
                    "log_path.write_text('CLI ready for user input\\nStarting experiment refresh after login\\nExperiments refreshed after login\\n', encoding='utf-8')",
                    "fd = sys.stdin.fileno()",
                    "raw_line = bytearray()",
                    "deadline = time.monotonic() + 8.0",
                    "while time.monotonic() < deadline:",
                    "    if select.select([fd], [], [], 0.05)[0]:",
                    "        chunk = os.read(fd, 4096)",
                    "        if not chunk:",
                    "            break",
                    "        raw_line.extend(chunk)",
                    "        if b'\\n' in raw_line or b'\\r' in raw_line:",
                    "            break",
                    "line = raw_line.decode('utf-8', 'replace').splitlines()[0] if raw_line else ''",
                    f"pathlib.Path({str(result_file)!r}).write_text(json.dumps({{'argv': args, 'has_ctty': has_ctty, 'prompt': line}}), encoding='utf-8')",
                    "sys.stdout.write('FAKE_AGY_DONE\\n')",
                    "sys.stdout.flush()",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        os.chmod(fake_agy, 0o755)

        prompt_text = "请恢复 Native Team 连接 (POSIX PTY)"
        rc, orig_attrs, restored_attrs, captured_out = self._run_posix_pty_case(
            "ready-e2e",
            fake_agy,
            prompt_text,
            model="gemini-4-carbon-high",
            effort="high",
            settle=0.05,
            ready_timeout=8.0,
        )

        self.assertEqual(rc, 0)
        self._assert_termios_restored(orig_attrs, restored_attrs)
        self.assertTrue(result_file.is_file(), f"PTY child output: {captured_out!r}")
        payload = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertTrue(payload["has_ctty"], "pty.fork() must establish a controlling /dev/tty")
        self.assertEqual(payload["prompt"], prompt_text)
        self.assertIn("--model", payload["argv"])
        self.assertIn("gemini-4-carbon-high", payload["argv"])
        self.assertIn("--effort", payload["argv"])
        self.assertIn("high", payload["argv"])
        self.assertNotIn("-i", payload["argv"])
        self.assertIn(b"FAKE_AGY_DONE", captured_out)
        self.assertEqual(list(self.root.glob("nt-agy-resume-*.log")), [])

        # POSIX PTY user-input guard: if HandleUserInput appears before injection, do NOT inject
        guard_file = self.root / "pty-guard.json"
        guard_agy = self.root / "guard-agy.py"
        guard_agy.write_text(
            "\n".join(
                [
                    f"#!{sys.executable}",
                    "import json, pathlib, select, sys, time",
                    "args = sys.argv[1:]",
                    "log_path = pathlib.Path(args[args.index('--log-file') + 1])",
                    "log_path.write_text('CLI ready for user input\\nHandleUserInput called\\n', encoding='utf-8')",
                    "got = b''",
                    "deadline = time.monotonic() + 0.35",
                    "while time.monotonic() < deadline:",
                    "    if select.select([sys.stdin], [], [], 0.05)[0]:",
                    "        got += sys.stdin.buffer.read1(1024)",
                    f"pathlib.Path({str(guard_file)!r}).write_text(json.dumps({{'got': got.decode('utf-8', 'replace')}}), encoding='utf-8')",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        os.chmod(guard_agy, 0o755)
        rc_guard, _, _, _ = self._run_posix_pty_case(
            "guard",
            guard_agy,
            "must-not-inject-on-posix-pty",
            settle=0.05,
            ready_timeout=3.0,
        )
        self.assertEqual(rc_guard, 0)
        self.assertEqual(json.loads(guard_file.read_text(encoding="utf-8"))["got"], "")
        self.assertEqual(list(self.root.glob("nt-agy-resume-*.log")), [])

        # Non-TTY fallback on POSIX routes back to `-i <prompt>` without crashing on termios
        fb_cmds = []

        class _DoneProc:
            def wait(self):
                return 0

        rc_fb = run_agy_delayed_resume(
            "/usr/local/bin/agy",
            self.conv_offline,
            "fallback-posix",
            model="gemini-4-carbon-high",
            popen=lambda cmd: (fb_cmds.append(list(cmd)), _DoneProc())[1],
            temp_dir=self.root,
        )
        self.assertEqual(rc_fb, 0)
        self.assertEqual(
            fb_cmds[0],
            [
                "/usr/local/bin/agy",
                "--resume",
                self.conv_offline,
                "--model",
                "gemini-4-carbon-high",
                "-i",
                "fallback-posix",
            ],
        )

    def test_missing_checkout_fails_closed_in_shell_script_and_executor(self):
        snap = inspect_resume(
            self.state,
            agy_home=self.agy_home,
            codex_home=self.codex_home,
            claude_home=self.claude_home,
        )
        team = snap["teams"][0]
        by_alias = {m["alias"]: m for m in team["members"]}

        missing_dir = self.root / "deleted-checkout"
        sentinel = self.root / "provider-ran.txt"
        fake_provider = self.root / "fake-provider.py"
        fake_provider.write_text(
            "\n".join(
                [
                    f"#!{sys.executable}",
                    "import os, pathlib",
                    f"pathlib.Path({str(sentinel)!r}).write_text(os.getcwd(), encoding='utf-8')",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        os.chmod(fake_provider, 0o755)

        bad_member = {**by_alias["claude-system"], "checkout": str(missing_dir)}
        good_member = by_alias["peer-offline"]
        bins = {"agy": str(fake_provider), "claude": str(fake_provider), "codex": str(fake_provider)}

        # 1. Plan time surfaces checkout_missing and per-plan error
        mac_plan = build_member_launch_plan(
            bad_member,
            team["name"],
            team_id=team["id"],
            windows=False,
            platform="darwin",
            posix_terminal={"launcher": "macos_terminal", "binary": "/usr/bin/osascript"},
            bins=bins,
        )
        self.assertTrue(mac_plan["checkout_missing"])
        self.assertIn("Missing checkout directory", mac_plan["error"])

        gt_plan = build_member_launch_plan(
            bad_member,
            team["name"],
            team_id=team["id"],
            windows=False,
            platform="linux",
            posix_terminal={"launcher": "gnome_terminal", "binary": "/usr/bin/gnome-terminal"},
            bins=bins,
        )
        self.assertTrue(gt_plan["checkout_missing"])

        # 2. Executing the generated POSIX /bin/sh command directly with deleted checkout MUST fail closed
        #    and NEVER execute the provider in the caller's unrelated working directory!
        if os.name == "posix":
            mac_sh_argv = shlex.split(mac_plan["launch_argv"][3])
            proc_mac = subprocess.run(
                mac_sh_argv,
                cwd=str(self.root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(proc_mac.returncode, 0)
            self.assertFalse(sentinel.exists(), "provider ran despite missing checkout (stay_open=False)")

            sep = gt_plan["launch_argv"].index("--")
            gt_sh_argv = gt_plan["launch_argv"][sep + 1 :]
            proc_gt = subprocess.run(
                gt_sh_argv,
                cwd=str(self.root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(proc_gt.returncode, 0)
            self.assertFalse(sentinel.exists(), "provider ran despite missing checkout (stay_open=True)")

        # 3. execute_launch_plans fails closed per-plan in mixed batches, in_place, and dry_run
        good_plan = build_member_launch_plan(
            good_member,
            team["name"],
            team_id=team["id"],
            windows=False,
            platform="darwin",
            posix_terminal={"launcher": "iterm2", "binary": "/usr/bin/osascript"},
            bins=bins,
            python_bin="/usr/bin/python3",
        )
        bad_iterm = build_member_launch_plan(
            bad_member,
            team["name"],
            team_id=team["id"],
            windows=False,
            platform="darwin",
            posix_terminal={"launcher": "iterm2", "binary": "/usr/bin/osascript"},
            bins=bins,
        )

        class _OkRun:
            returncode = 0
            stdout = ""
            stderr = ""

        runs = []
        mixed = execute_launch_plans(
            [good_plan, bad_iterm],
            run=lambda argv, **kw: (runs.append(argv), _OkRun())[1],
        )
        self.assertEqual(
            [(r["alias"], r["launched"], r["mode"]) for r in mixed],
            [
                ("peer-offline", True, "iterm2_tab"),
                ("claude-system", False, "missing_checkout"),
            ],
        )
        # Only the valid member entered the osascript batch (len=5 for 1 tab, NOT 7)
        self.assertEqual(len(runs), 1)
        self.assertEqual(len(runs[0]), 5)

        # Single in-place & dry-run also fail closed without invoking run()
        in_place_runs = []
        res_ip = execute_launch_plans(
            [bad_iterm],
            in_place=True,
            run=lambda argv, **kw: (in_place_runs.append(argv), _OkRun())[1],
        )
        self.assertEqual(in_place_runs, [])
        self.assertEqual(res_ip[0]["mode"], "missing_checkout")
        self.assertFalse(res_ip[0]["launched"])

        res_dry = execute_launch_plans([bad_iterm], dry_run=True)
        self.assertEqual(res_dry[0]["mode"], "missing_checkout")
        buf = io.StringIO()
        _print_launch_summary(res_dry, dry_run=True, out=buf)
        self.assertIn("Missing checkout directory", buf.getvalue())
        self.assertFalse(sentinel.exists())

    @unittest.skipIf(os.name == "nt", "POSIX PTY delayed resume runs on Linux/macOS")
    def test_posix_pty_user_takeover_and_readiness_gates(self):
        def _make_raw_fake_cli(script_name, result_file, log_lines, *, wait_seconds=0.85, trigger_file=None, trigger_after_bytes=None, until_enter=False):
            path = self.root / script_name
            path.write_text(
                "\n".join(
                    [
                        f"#!{sys.executable}",
                        "import json, os, pathlib, select, sys, termios, time, tty",
                        "args = sys.argv[1:]",
                        "log_path = pathlib.Path(args[args.index('--log-file') + 1])",
                        "fd = sys.stdin.fileno()",
                        "old = termios.tcgetattr(fd)",
                        "tty.setraw(fd, termios.TCSANOW)",
                        "buf = bytearray()",
                        "triggered = False",
                        f"log_text = {log_lines!r}",
                        f"trigger_path = {str(trigger_file)!r} if {trigger_file is not None!r} else None",
                        f"trigger_needle = {trigger_after_bytes!r}",
                        "try:",
                        "    if log_text:",
                        "        log_path.write_text(log_text, encoding='utf-8')",
                        "    if trigger_path and trigger_needle is None:",
                        "        pathlib.Path(trigger_path).write_text('go', encoding='utf-8')",
                        "        triggered = True",
                        f"    deadline = time.monotonic() + {wait_seconds!r}",
                        "    while time.monotonic() < deadline:",
                        "        r, _, _ = select.select([fd], [], [], 0.02)",
                        "        if fd in r:",
                        "            chunk = os.read(fd, 4096)",
                        "            if not chunk:",
                        "                break",
                        "            buf.extend(chunk)",
                        f"            if {until_enter!r} and b'\\r' in chunk:",
                        "                break",
                        "            if trigger_path and (not triggered) and trigger_needle and trigger_needle in buf:",
                        "                pathlib.Path(trigger_path).write_text('go', encoding='utf-8')",
                        "                triggered = True",
                        "finally:",
                        "    termios.tcsetattr(fd, termios.TCSANOW, old)",
                        f"pathlib.Path({str(result_file)!r}).write_text(json.dumps({{'raw': buf.decode('utf-8', 'replace')}}), encoding='utf-8')",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            os.chmod(path, 0o755)
            return path

        # Unit check on 3-state _TerminalInputClassifier
        clf = _TerminalInputClassifier()
        self.assertEqual(clf.classify(b"\x1b]"), "pending")
        self.assertEqual(clf.classify(b"DRAFT"), "user")
        self.assertEqual(clf.classify(b"\x1bP"), "pending")
        self.assertEqual(clf.classify(b"hello world"), "user")
        self.assertEqual(clf.classify(b"\x1b_"), "pending")
        self.assertEqual(clf.classify(b"hello"), "user")
        self.assertEqual(clf.classify(b"\x1b]11;rgb:0000/"), "pending")
        self.assertEqual(clf.classify(b"0000/0000\x07"), "clean")
        self.assertEqual(clf.classify(b"\x1b[?62;"), "pending")
        self.assertEqual(clf.classify(b"22c"), "clean")
        self.assertEqual(clf.classify(b"\x1b"), "user")
        self.assertEqual(clf.classify(b"\x1b[A"), "user")
        self.assertEqual(clf.classify(b"\x1b[200~paste\x1b[201~"), "user")

        ready_log = (
            "CLI ready for user input\n"
            "Starting experiment refresh after login\n"
            "Experiments refreshed after login\n"
        )

        # Case 1: Complete terminal replies (including split OSC) BEFORE send time still allow normal resume
        r1 = self.root / "pty-term-report.json"
        t1 = self.root / "trig-term-report"
        # Text and Enter arrive in separate writes. Wait for the actual submit
        # event on a slow runner. Takeover cases still observe the full interval.
        c1 = _make_raw_fake_cli(
            "fake-term-report.py", r1, ready_log, wait_seconds=3.0, trigger_file=t1, until_enter=True
        )
        rc1, _, _, _ = self._run_posix_pty_case(
            "term-report",
            c1,
            "AUTO_REJOIN",
            settle=0.15,
            ready_timeout=3.0,
            trigger_file=t1,
            chunks=[
                (0.02, b"\x1b[?62;22c\x1b]11;rgb:0000/"),
                (0.03, b"0000/0000\x07\x1b[1;1R\x1b[I"),
            ],
        )
        self.assertEqual(rc1, 0)
        got1 = json.loads(r1.read_text(encoding="utf-8"))["raw"]
        self.assertIn("AUTO_REJOIN\r", got1)

        # Case 2: Early unsent user draft BEFORE prompt (NO Enter) cancels BOTH prompt and CR, preserving draft unchanged
        r2 = self.root / "pty-early-draft.json"
        t2 = self.root / "trig-early-draft"
        c2 = _make_raw_fake_cli("fake-early-draft.py", r2, ready_log, wait_seconds=1.2, trigger_file=t2)
        rc2, _, _, _ = self._run_posix_pty_case(
            "early-draft",
            c2,
            "AUTO_REJOIN",
            settle=0.45,
            ready_timeout=3.0,
            trigger_file=t2,
            chunks=[(0.08, b"UNSENT_DRAFT_")],
        )
        self.assertEqual(rc2, 0)
        got2 = json.loads(r2.read_text(encoding="utf-8"))["raw"]
        self.assertEqual(got2, "UNSENT_DRAFT_")

        # Case 3: User input BETWEEN prompt and CR cancels the pending CR!
        r3 = self.root / "pty-mid-edit.json"
        t3 = self.root / "trig-mid-edit"
        c3 = _make_raw_fake_cli(
            "fake-mid-edit.py",
            r3,
            ready_log,
            wait_seconds=1.3,
            trigger_file=t3,
            trigger_after_bytes=b"AUTO_REJOIN",
        )
        rc3, _, _, _ = self._run_posix_pty_case(
            "mid-edit",
            c3,
            "AUTO_REJOIN",
            settle=0.05,
            ready_timeout=3.0,
            trigger_file=t3,
            chunks=[(0.02, b"_USER_EDIT")],
        )
        self.assertEqual(rc3, 0)
        got3 = json.loads(r3.read_text(encoding="utf-8"))["raw"]
        self.assertEqual(got3, "AUTO_REJOIN_USER_EDIT")
        self.assertNotIn("\r", got3)
        self.assertNotIn("\n", got3)

        # Case 4: Missing readiness (e.g. native permission/trust dialog) MUST NOT inject prompt or CR on timeout
        r4 = self.root / "pty-missing-ready.json"
        c4 = _make_raw_fake_cli("fake-missing-ready.py", r4, "", wait_seconds=0.95)
        rc4, _, _, _ = self._run_posix_pty_case(
            "missing-ready", c4, "AUTO_REJOIN", settle=0.05, ready_timeout=0.5
        )
        self.assertEqual(rc4, 0)
        self.assertEqual(json.loads(r4.read_text(encoding="utf-8"))["raw"], "")

        # Case 5: Pending wave-2 experiment refresh timeout (unbalanced start > done) MUST NOT inject prompt or CR
        r5 = self.root / "pty-wave2-timeout.json"
        wave2_stuck = (
            "CLI ready for user input\n"
            "Starting experiment refresh after login\n"
            "Experiments refreshed after login\n"
            "Starting experiment refresh after login\n"
        )
        c5 = _make_raw_fake_cli("fake-wave2-timeout.py", r5, wave2_stuck, wait_seconds=0.95)
        rc5, _, _, _ = self._run_posix_pty_case(
            "wave2-timeout", c5, "AUTO_REJOIN", settle=0.05, ready_timeout=0.5
        )
        self.assertEqual(rc5, 0)
        self.assertEqual(json.loads(r5.read_text(encoding="utf-8"))["raw"], "")

        # Case 6: ESC-prefixed Alt+] (`\x1b]`), Alt+P (`\x1bP`), and unresolved numeric OSC (`\x1b]11;UNTERM`)
        #         MUST preserve stdin unchanged and cancel auto prompt+CR (early) and CR (mid-window)!
        for label, seq_chunks, expected_suffix in (
            ("alt-rbracket", [(0.02, b"\x1b]"), (0.04, b"DRAFT")], "\x1b]DRAFT"),
            ("alt-p", [(0.02, b"\x1bP"), (0.04, b"DRAFT")], "\x1bPDRAFT"),
            ("unterm-osc", [(0.02, b"\x1b]"), (0.04, b"11;UNTERM")], "\x1b]11;UNTERM"),
        ):
            # 6a. Early (before prompt)
            r_early = self.root / f"pty-early-{label}.json"
            t_early = self.root / f"trig-early-{label}"
            c_early = _make_raw_fake_cli(
                f"fake-early-{label}.py", r_early, ready_log, wait_seconds=1.1, trigger_file=t_early
            )
            rce, _, _, _ = self._run_posix_pty_case(
                f"early-{label}",
                c_early,
                "AUTO_REJOIN",
                settle=0.25,
                ready_timeout=3.0,
                trigger_file=t_early,
                chunks=seq_chunks,
            )
            self.assertEqual(rce, 0)
            self.assertEqual(json.loads(r_early.read_text(encoding="utf-8"))["raw"], expected_suffix)

            # 6b. Mid-window (between prompt and CR)
            r_mid = self.root / f"pty-mid-{label}.json"
            t_mid = self.root / f"trig-mid-{label}"
            c_mid = _make_raw_fake_cli(
                f"fake-mid-{label}.py",
                r_mid,
                ready_log,
                wait_seconds=1.25,
                trigger_file=t_mid,
                trigger_after_bytes=b"AUTO_REJOIN",
            )
            rcm, _, _, _ = self._run_posix_pty_case(
                f"mid-{label}",
                c_mid,
                "AUTO_REJOIN",
                settle=0.05,
                ready_timeout=3.0,
                trigger_file=t_mid,
                chunks=seq_chunks,
            )
            self.assertEqual(rcm, 0)
            got_mid = json.loads(r_mid.read_text(encoding="utf-8"))["raw"]
            self.assertEqual(got_mid, "AUTO_REJOIN" + expected_suffix)
            self.assertNotIn("\r", got_mid)


if __name__ == "__main__":
    unittest.main()
