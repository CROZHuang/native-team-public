"""Tests for `native-team resume` fast-restart & auto-link CLI/TUI and PreInvocation startup reminder."""

import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from native_team.identity import ConnectionIdentity
from native_team.peers import PeerStore
from native_team.quota_capture import atomic_json, capture_agy
from native_team.quota_collector import QuotaCollector
from native_team.quota_native import capture_directory
from native_team.resume import (
    build_member_launch_plan,
    discover_agy_candidates,
    execute_launch_plans,
    inspect_resume,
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
            snap = inspect_resume(self.state, agy_home=self.agy_home)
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
            snap_unknown = inspect_resume(self.state, agy_home=self.agy_home)
        for member in snap_unknown["teams"][0]["members"]:
            self.assertFalse(member["default_selected"])

    def test_windows_wt_encoded_command_and_three_provider_cli_shapes(self):
        snap = inspect_resume(self.state, agy_home=self.agy_home)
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
            agy_plan["cli_argv"][:3],
            ["agy.exe", "--resume", self.conv_offline],
        )
        self.assertEqual(agy_plan["cli_argv"][3], "-i")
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
        # Verify Base64 UTF-16LE roundtrip preserves Chinese prompt & checkout path with zero raw semicolons
        self.assertTrue(agy_plan["encoded_command"].isascii())
        self.assertNotIn(";", agy_plan["encoded_command"])
        decoded_ps = base64.b64decode(agy_plan["encoded_command"]).decode("utf-16-le")
        self.assertIn("team_join", decoded_ps)
        self.assertIn("peer-offline", decoded_ps)
        self.assertIn(self.conv_offline, decoded_ps)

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
        snap_after = inspect_resume(self.state, agy_home=self.agy_home)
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


if __name__ == "__main__":
    unittest.main()
