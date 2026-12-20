"""Isolated tests for human-UI session title display, dual search, duplicate & narrow fallbacks in `resume.py`."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from native_team.peers import PeerStore
from native_team.resume import (
    _print_non_interactive_overview,
    build_launch_plans,
    inspect_resume,
    run_interactive_tui,
    run_resume_cli,
    save_session_binding,
)
from native_team.schema import migrate
from native_team.store import Store


class ResumeSessionTitlesTests(unittest.TestCase):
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
        self.claude_home = self.root / "fake-claude-home"
        (self.claude_home / "projects").mkdir(parents=True)

        self.store = Store(self.state)
        migrate(self.store)
        self.peers = PeerStore(self.store)

        self.conv_my = "11111111-2222-4333-8444-555555555551"
        self.conv_dup = "11111111-2222-4333-8444-555555555552"
        self.conv_long = "11111111-2222-4333-8444-555555555553"
        self.conv_empty = "11111111-2222-4333-8444-555555555554"
        self.codex_uuid = "01a2429a-e0e7-76c0-88b9-df24a4d67a5a"
        self.claude_uuid = "22222222-3333-4444-8555-666666666666"

        self.m_my = self.store.join("agy", "test-bench", self.project)["id"]
        self.m_dup = self.store.join("agy", "dup-worker", self.project)["id"]
        self.m_long = self.store.join("agy", "docs-dev", self.project)["id"]
        self.m_empty = self.store.join("agy", "worker", self.project)["id"]
        self.m_codex = self.store.join(
            "codex", "codex-ui", self.project, self.codex_uuid
        )["id"]
        self.m_claude = self.store.join(
            "claude", "claude-system", self.project, self.claude_uuid
        )["id"]

        self.team = self.peers.create(
            self.m_my,
            "OpsTeam",
            "Session title UX verification",
            ["test-bench", "dup-worker", "docs-dev", "worker", "codex-ui", "claude-system"],
            "titles-team-1",
        )
        for mid in (
            self.m_my,
            self.m_dup,
            self.m_long,
            self.m_empty,
            self.m_codex,
            self.m_claude,
        ):
            p = self.peers.sync(mid, self.team["id"])
            self.peers.acknowledge(mid, self.team["id"], p["team"]["epoch"], p["cursor"])

        for mid, alias, sid in (
            (self.m_my, "test-bench", self.conv_my),
            (self.m_dup, "dup-worker", self.conv_dup),
            (self.m_long, "docs-dev", self.conv_long),
            (self.m_empty, "worker", self.conv_empty),
        ):
            save_session_binding(
                self.state,
                member_id=mid,
                project=self.project,
                alias=alias,
                session_id=sid,
            )

    def _snapshot(self):
        return inspect_resume(
            self.state,
            agy_home=self.agy_home,
            codex_home=self.codex_home,
            claude_home=self.claude_home,
            codex_desktop={"installed": False, "running": False},
        )

    def test_overview_renders_titles_aliases_duplicates_and_narrow_fallbacks(self):
        seen_calls = []

        def fake_titles(members, *, agy_home=None, codex_home=None, claude_home=None):
            seen_calls.append(
                (
                    [(m["member_id"], m["provider"], m["session_id"]) for m in members],
                    agy_home,
                    codex_home,
                    claude_home,
                )
            )
            return {
                self.m_my: "test bench",
                self.m_dup: "test bench",  # intentional duplicate title
                self.m_long: "游戏规则与主线开发超长会话标题测试名称一二三四",
                self.m_empty: "",  # empty -> fallback to @alias
                self.m_codex: "studio lab",
                self.m_claude: "claude-system",  # exact match with alias
            }

        snap = self._snapshot()
        with patch("native_team.resume.titles_for_members", side_effect=fake_titles):
            wide_buf = io.StringIO()
            _print_non_interactive_overview(
                snap,
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                claude_home=self.claude_home,
                columns=110,
                out=wide_buf,
            )
            mid_buf = io.StringIO()
            _print_non_interactive_overview(
                snap,
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                claude_home=self.claude_home,
                columns=72,
                out=mid_buf,
            )
            narrow_buf = io.StringIO()
            _print_non_interactive_overview(
                snap,
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                claude_home=self.claude_home,
                columns=56,
                out=narrow_buf,
            )

        self.assertEqual(len(seen_calls), 3)
        members_arg, got_agy, got_codex, got_claude = seen_calls[0]
        self.assertEqual(got_agy, self.agy_home)
        self.assertEqual(got_codex, self.codex_home)
        self.assertEqual(got_claude, self.claude_home)
        self.assertIn((self.m_my, "agy", self.conv_my), members_arg)
        self.assertIn((self.m_codex, "codex", self.codex_uuid), members_arg)

        wide_text = wide_buf.getvalue()
        # Explicit session title + visible @alias
        self.assertIn("studio lab (@codex-ui)", wide_text)
        # Duplicate titles flagged while preserving distinct @aliases and session badges
        self.assertIn("test bench (@test-bench · 重名)", wide_text)
        self.assertIn("test bench (@dup-worker · 重名)", wide_text)
        # Long CJK title truncated cleanly with ellipsis and visible @alias
        self.assertIn("… (@docs-dev)", wide_text)
        # Empty title falls back cleanly to @alias; exact match avoids redundant duplicate label
        self.assertIn("@worker [agy]", wide_text)
        self.assertIn("@claude-system [claude]", wide_text)
        self.assertNotIn("claude-system (@claude-system)", wide_text)

        # Medium-narrow (72 cols): preserves @alias and session source badge on duplicates/truncated
        mid_text = mid_buf.getvalue()
        self.assertIn("test bench (@test-bench · 重名)", mid_text)
        self.assertIn("11111111… [本地绑定]", mid_text)
        self.assertIn("… (@docs-dev)", mid_text)

        # Ultra-narrow (<64 cols): falls back directly to stable @alias
        narrow_text = narrow_buf.getvalue()
        self.assertIn("@test-bench [agy]", narrow_text)
        self.assertIn("@codex-ui [codex]", narrow_text)
        self.assertNotIn("studio lab (@codex-ui)", narrow_text)

    def test_tui_dual_search_by_title_and_alias_with_space_backspace_and_esc(self):
        def fake_titles(members, *, agy_home=None, codex_home=None, claude_home=None):
            return {
                self.m_my: "test bench",
                self.m_dup: "test bench",
                self.m_long: "主线规则推进",
                self.m_empty: "",
                self.m_codex: "studio lab",
                self.m_claude: "发版验收台",
            }

        # Flow on pinned team:
        # 1. Press `/` and type "studio lab" (with literal SPACE) -> matches only codex-ui
        # 2. ENTER exits typing mode (filter stays active), SPACE selects codex-ui
        # 3. ESC clears search filter (keeps codex-ui selected)
        # 4. Press `/`, type "@docs-dev", BACKSPACE x4 -> "@docs", ENTER -> matches docs-dev
        # 5. SPACE toggles docs-dev OFF (was default_selected), ESC clears filter
        # 6. ENTER launches selected members (codex-ui included, docs-dev excluded)
        keys = iter(
            [
                "/",
                *"studio", "SPACE", *"lab",
                "ENTER",
                "SPACE",
                "ESC",
                "/",
                *"@docs-dev",
                "BACKSPACE",
                "BACKSPACE",
                "BACKSPACE",
                "BACKSPACE",
                "ENTER",
                "SPACE",
                "ESC",
                "ENTER",
            ]
        )
        buf = io.StringIO()
        with (
            patch("native_team.resume.titles_for_members", side_effect=fake_titles),
            patch("native_team.resume.ensure_monitor_running", return_value={"already_running": True}),
            patch(
                "native_team.resume.execute_launch_plans",
                side_effect=lambda plans, **kw: [{**p, "launched": True, "mode": "mock"} for p in plans],
            ) as exec_mock,
        ):
            rc = run_interactive_tui(
                self.state,
                initial_team="OpsTeam",
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                claude_home=self.claude_home,
                read_key=lambda: next(keys),
                out=buf,
                columns=110,
            )

        self.assertEqual(rc, 0)
        rendered = buf.getvalue()
        self.assertIn("搜索 (标题/@别名): /studio lab▏", rendered)
        self.assertIn("筛选: /@docs", rendered)
        self.assertIn("主线规则推进", rendered)
        self.assertIn("[重名]", rendered)

        launched_plans = exec_mock.call_args[0][0]
        launched_aliases = {p["alias"] for p in launched_plans}
        # Selection & routing still keyed strictly by member_id/alias!
        self.assertIn("codex-ui", launched_aliases)
        self.assertNotIn("docs-dev", launched_aliases)
        self.assertIn("test-bench", launched_aliases)
        # Launch plan tab title / CLI args / prompts MUST remain unchanged (no session title injected)
        for p in launched_plans:
            self.assertNotIn("studio lab", p["copyable"])
            self.assertNotIn("studio lab", p["prompt"])
            self.assertNotIn("test bench", p["prompt"])

    def test_tui_search_zero_matches_and_narrow_fallback_safe(self):
        def fake_titles(members, *, agy_home=None, codex_home=None, claude_home=None):
            return {self.m_codex: "studio lab"}

        keys = iter(["/", "z", "z", "z", "ENTER", "DOWN", "SPACE", "ESC", "q"])
        buf = io.StringIO()
        with patch("native_team.resume.titles_for_members", side_effect=fake_titles):
            rc = run_interactive_tui(
                self.state,
                initial_team="OpsTeam",
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                claude_home=self.claude_home,
                read_key=lambda: next(keys),
                out=buf,
                columns=58,
            )
        self.assertEqual(rc, 0)
        text_out = buf.getvalue()
        self.assertIn("无匹配成员", text_out)
        self.assertIn("@codex-ui", text_out)

    def test_titles_error_fails_closed_to_alias_and_non_ui_paths_never_call_titles(self):
        def exploding_titles(*args, **kwargs):
            raise RuntimeError("corrupted local index")

        snap = self._snapshot()
        with patch("native_team.resume.titles_for_members", side_effect=exploding_titles):
            buf = io.StringIO()
            _print_non_interactive_overview(
                snap,
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                claude_home=self.claude_home,
                columns=100,
                out=buf,
            )
        overview_text = buf.getvalue()
        self.assertIn("@test-bench [agy]", overview_text)
        self.assertIn("@codex-ui [codex]", overview_text)

        # JSON output, inspect_resume, and build_launch_plans MUST NOT invoke titles_for_members
        def forbidden_titles(*args, **kwargs):
            raise AssertionError("titles_for_members must only be called in human UI")

        with patch("native_team.resume.titles_for_members", side_effect=forbidden_titles):
            snap2 = self._snapshot()
            plans = build_launch_plans(
                [(snap2["teams"][0], m) for m in snap2["teams"][0]["members"] if m["default_selected"]],
                windows=True,
                wt_bin="wt.exe",
                bins={"agy": "agy.exe", "codex": "codex.exe", "claude": "claude.exe"},
            )
            self.assertTrue(plans)
            for p in plans:
                self.assertIn(f"OpsTeam · {p['alias']}", p["launch_argv"])

            json_out = io.StringIO()
            with contextlib.redirect_stdout(json_out):
                rc = run_resume_cli(
                    self.state,
                    team="OpsTeam",
                    as_json=True,
                    agy_home=self.agy_home,
                    codex_home=self.codex_home,
                    claude_home=self.claude_home,
                )
            self.assertEqual(rc, 0)
            payload = json.loads(json_out.getvalue())
            self.assertEqual(payload["teams"][0]["name"], "OpsTeam")
            # No display_title key injected into JSON member schema
            for m in payload["teams"][0]["members"]:
                self.assertNotIn("display_title", m)
                self.assertNotIn("session_title", m)

    def test_truncated_long_titles_with_same_prefix_flagged_as_duplicate(self):
        def fake_titles(members, *, agy_home=None, codex_home=None, claude_home=None):
            return {
                self.m_my: "统一前缀长标题测试窗口甲甲甲甲甲甲甲甲A",
                self.m_dup: "统一前缀长标题测试窗口甲甲甲甲甲甲甲甲B",
            }

        snap = self._snapshot()
        with patch("native_team.resume.titles_for_members", side_effect=fake_titles):
            buf = io.StringIO()
            _print_non_interactive_overview(
                snap,
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                claude_home=self.claude_home,
                columns=100,
                out=buf,
            )
        out_text = buf.getvalue()
        self.assertIn("@test-bench · 重名", out_text)
        self.assertIn("@dup-worker · 重名", out_text)

    def test_ansi_control_sanitization_and_cjk_search_in_tui(self):
        def fake_titles(members, *, agy_home=None, codex_home=None, claude_home=None):
            return {
                self.m_my: "\x1b[31m主控\n桌面\t会话\x1b[0m",
                self.m_codex: "系统架构\r\n助手",
            }

        # Search Chinese title "架构" -> matches only codex-ui; SPACE selects it; ENTER launches
        keys = iter(["/", "架", "构", "ENTER", "SPACE", "ENTER"])
        buf = io.StringIO()
        with (
            patch("native_team.resume.titles_for_members", side_effect=fake_titles),
            patch("native_team.resume.ensure_monitor_running", return_value={"already_running": True}),
            patch(
                "native_team.resume.execute_launch_plans",
                side_effect=lambda plans, **kw: [{**p, "launched": True, "mode": "mock"} for p in plans],
            ) as exec_mock,
        ):
            rc = run_interactive_tui(
                self.state,
                initial_team="OpsTeam",
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                claude_home=self.claude_home,
                read_key=lambda: next(keys),
                out=buf,
                columns=110,
            )
        self.assertEqual(rc, 0)
        rendered = buf.getvalue()
        # ANSI escapes & newlines stripped cleanly via session_titles.clean_title
        self.assertIn("主控 桌面 会话", rendered)
        self.assertNotIn("\x1b[31m", rendered)
        self.assertIn("系统架构 助手", rendered)
        # While filter "架构" is active, ENTER launches ONLY visible selected codex-ui — NEVER hidden members!
        launched_aliases = {p["alias"] for p in exec_mock.call_args[0][0]}
        self.assertEqual(launched_aliases, {"codex-ui"})

    def test_tui_filtered_enter_and_select_all_never_touch_hidden_members(self):
        def fake_titles(members, *, agy_home=None, codex_home=None, claude_home=None):
            return {
                self.m_my: "test bench",
                self.m_dup: "New session",  # placeholder -> cleaned to empty by session_titles.clean_title -> @dup-worker
                self.m_long: "主线规则推进",
                self.m_codex: "studio lab",
            }

        # Initially all offline agy/claude members are default_selected (codex-ui is NOT).
        # 1. Filter to "studio lab" (only codex-ui visible):
        #    - Press `a`: must NOT alter hidden members' selection or select codex-ui (not default_selected).
        #    - Press ENTER with 0 visible selected: must NOT launch hidden members (stays in TUI with notice).
        #    - Press SPACE to select codex-ui, then ENTER: launches ONLY codex-ui!
        keys = iter(
            [
                "/",
                *"studio", "SPACE", *"lab",
                "ENTER",
                "a",
                "ENTER",
                "SPACE",
                "ENTER",
            ]
        )
        buf = io.StringIO()
        with (
            patch("native_team.resume.titles_for_members", side_effect=fake_titles),
            patch("native_team.resume.ensure_monitor_running", return_value={"already_running": True}),
            patch(
                "native_team.resume.execute_launch_plans",
                side_effect=lambda plans, **kw: [{**p, "launched": True, "mode": "mock"} for p in plans],
            ) as exec_mock,
        ):
            rc = run_interactive_tui(
                self.state,
                initial_team="OpsTeam",
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                claude_home=self.claude_home,
                read_key=lambda: next(keys),
                out=buf,
                columns=110,
            )
        self.assertEqual(rc, 0)
        rendered = buf.getvalue()
        # Placeholder title "New session" cleaned via session_titles.clean_title -> falls back to @dup-worker
        self.assertIn("@dup-worker", rendered)
        self.assertNotIn("New session", rendered)
        # Guard notice shown when pressing ENTER with only hidden members checked
        self.assertIn("隐藏已选未启动", rendered)
        # Only codex-ui launched; hidden offline members were NOT launched
        launched_aliases = [p["alias"] for p in exec_mock.call_args[0][0]]
        self.assertEqual(launched_aliases, ["codex-ui"])

        # 2. Verify `a` while filtered keeps hidden unchecked members untouched:
        #    Uncheck index-0 member (`first_alias`, which is default_selected) -> filter to "主线" (docs-dev) ->
        #    uncheck docs-dev -> press `a` (re-checks ONLY visible docs-dev) -> ESC clears filter ->
        #    ENTER launches WITHOUT `first_alias`!
        first_member = self._snapshot()["teams"][0]["members"][0]
        self.assertTrue(first_member["default_selected"])
        first_alias = first_member["alias"]
        self.assertNotEqual(first_alias, "docs-dev")
        keys2 = iter(
            [
                "SPACE",  # uncheck index 0 (first_alias)
                "/",
                "主",
                "线",
                "ENTER",
                "SPACE",  # uncheck docs-dev
                "a",      # re-check ONLY visible offline (docs-dev); hidden first_alias MUST remain unchecked!
                "ESC",    # clear filter
                "ENTER",  # launch all checked
            ]
        )
        buf2 = io.StringIO()
        with (
            patch("native_team.resume.titles_for_members", side_effect=fake_titles),
            patch("native_team.resume.ensure_monitor_running", return_value={"already_running": True}),
            patch(
                "native_team.resume.execute_launch_plans",
                side_effect=lambda plans, **kw: [{**p, "launched": True, "mode": "mock"} for p in plans],
            ) as exec_mock2,
        ):
            rc2 = run_interactive_tui(
                self.state,
                initial_team="OpsTeam",
                agy_home=self.agy_home,
                codex_home=self.codex_home,
                claude_home=self.claude_home,
                read_key=lambda: next(keys2),
                out=buf2,
                columns=110,
            )
        self.assertEqual(rc2, 0)
        launched_aliases2 = {p["alias"] for p in exec_mock2.call_args[0][0]}
        self.assertIn("docs-dev", launched_aliases2)
        self.assertNotIn(first_alias, launched_aliases2)

    def test_real_session_titles_integration_codex_and_claude(self):
        # End-to-end against real `native_team.session_titles.titles_for_members` using isolated temp homes
        (self.codex_home / "session_index.jsonl").write_text(
            json.dumps({"id": self.codex_uuid, "thread_name": "studio lab"}) + "\n",
            encoding="utf-8",
        )
        claude_idx = self.claude_home / "projects" / "demo-proj" / "sessions-index.json"
        claude_idx.parent.mkdir(parents=True, exist_ok=True)
        claude_idx.write_text(
            json.dumps(
                {
                    "entries": [
                        {
                            "sessionId": self.claude_uuid,
                            "customTitle": "发布验收台",
                            "firstPrompt": "DO_NOT_LEAK_PROMPT",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        snap = self._snapshot()
        buf = io.StringIO()
        _print_non_interactive_overview(
            snap,
            agy_home=self.agy_home,
            codex_home=self.codex_home,
            claude_home=self.claude_home,
            columns=110,
            out=buf,
        )
        text_out = buf.getvalue()
        self.assertIn("studio lab (@codex-ui)", text_out)
        self.assertIn("发布验收台 (@claude-system)", text_out)
        self.assertNotIn("DO_NOT_LEAK_PROMPT", text_out)
        # Members without local AGY title cleanly fall back to @alias
        self.assertIn("@test-bench [agy]", text_out)

        # Appending a blank thread_name clears the Codex title -> falls back to @codex-ui
        with (self.codex_home / "session_index.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"id": self.codex_uuid, "thread_name": ""}) + "\n")
        buf2 = io.StringIO()
        _print_non_interactive_overview(
            snap,
            agy_home=self.agy_home,
            codex_home=self.codex_home,
            claude_home=self.claude_home,
            columns=110,
            out=buf2,
        )
        text_out2 = buf2.getvalue()
        self.assertIn("@codex-ui [codex]", text_out2)
        self.assertNotIn("studio lab", text_out2)


if __name__ == "__main__":
    unittest.main()
