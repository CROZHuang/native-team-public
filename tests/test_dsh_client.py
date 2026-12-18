"""DeepSeek Harness (dsh) as a canonical client: identity, manual inbox, no quota, no resume."""

from contextlib import AsyncExitStack, redirect_stderr, redirect_stdout
import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from native_team.availability import Availability
from native_team.peers import PeerStore
from native_team.quota_collector import QuotaCollector
from native_team.quota_native import capture_directory
from native_team.quota_store import QuotaStore, applicable
from native_team.resume import build_launch_plans, inspect_resume, run_resume_cli
from native_team.schema import migrate
from native_team.store import (
    CLIENT_PROVIDERS,
    Store,
    TeamError,
    client_capabilities,
)


class DshFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.state = self.root / "state"
        self.store = Store(self.state)
        self.members = {
            "agy1": self.store.join("agy", "agy1", self.project)["id"],
            "code1": self.store.join("codex", "code1", self.project, str(uuid.uuid4()))["id"],
            "claude-system": self.store.join(
                "claude", "claude-system", self.project, str(uuid.uuid4())
            )["id"],
            "whale": self.store.join("dsh", "whale", self.project)["id"],
        }
        migrate(self.store)
        self.peers = PeerStore(self.store)
        self.team = self.peers.create(
            self.members["agy1"], "Ocean", "Mixed clients", list(self.members), "dsh-team"
        )
        for member in self.members.values():
            page = self.peers.sync(member, self.team["id"])
            self.peers.acknowledge(member, self.team["id"], page["team"]["epoch"], page["cursor"])


class CapabilityAndEnrollmentTests(DshFixture):
    def test_capability_table_names_identity_wake_resume_and_subscription(self):
        self.assertIn("dsh", CLIENT_PROVIDERS)
        dsh = client_capabilities("dsh")
        self.assertEqual(
            dsh,
            {
                "provider": "dsh",
                "label": "DeepSeek Harness",
                "identity": "connection",
                "wake": "manual",
                "resume": False,
                "subscription": "none",
            },
        )
        for provider in ("codex", "agy", "claude"):
            row = client_capabilities(provider)
            self.assertTrue(row["resume"], provider)
            self.assertEqual(row["subscription"], "native_quota", provider)
        # A provider this version does not know (a newer ledger) gets the safe default.
        later = client_capabilities("future-client")
        self.assertEqual(
            (later["identity"], later["wake"], later["resume"], later["subscription"]),
            ("unknown", "manual", False, "none"),
        )

    def test_join_stores_provider_dsh_without_a_native_id(self):
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT provider, native_id FROM members WHERE id=?", (self.members["whale"],)
            ).fetchone()
        self.assertEqual((row["provider"], row["native_id"]), ("dsh", None))
        with self.assertRaisesRegex(TeamError, "DeepSeek Harness joins through its live connection"):
            self.store.join("dsh", "whale2", self.project, str(uuid.uuid4()))
        with self.assertRaisesRegex(TeamError, "reserved for its Claude Code workstream"):
            self.store.join("dsh", "claude-art", self.project)
        # The same alias under another client is someone else's lane.
        with self.assertRaisesRegex(TeamError, "another native conversation"):
            self.store.join("agy", "whale", self.project)
        # Rejoining the same dsh alias is the same member.
        self.assertEqual(self.store.join("dsh", "whale", self.project)["id"], self.members["whale"])

    def test_read_only_wait_refuses_dsh_with_the_manual_inbox_rule(self):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "native_team.cli",
                "--state",
                str(self.state),
                "wait",
                "--project",
                str(self.project),
                "--alias",
                "whale",
                "--timeout",
                "1",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reads its inbox manually", result.stdout + result.stderr)


class NoQuotaTests(DshFixture):
    def test_model_family_matching_applies_to_agy_only(self):
        for bucket, model in (
            ("gemini-5h", "Gemini 4 Neon"),
            ("3p-weekly", "Claude Sonnet"),
            ("gpt-weekly", "gpt-6"),
        ):
            window = {"bucket": bucket}
            self.assertTrue(applicable(window, "agy", model), bucket)
            self.assertFalse(applicable(window, "dsh", model), bucket)
            self.assertFalse(applicable(window, "future-client", model), bucket)

    def test_no_native_reading_can_be_recorded_for_a_dsh_member(self):
        quota = QuotaStore(self.store)
        window = {"bucket": "gemini-5h", "remaining": 0, "resets_at": 900, "disabled": False}
        for provider, source in (
            ("dsh", "DeepSeek Harness"),
            ("agy", "agy native statusline"),
        ):
            with self.subTest(provider=provider), self.assertRaises(TeamError):
                quota.ingest(
                    self.members["whale"],
                    "whale",
                    "whale",
                    "whale",
                    "deepseek-v4",
                    {
                        "provider": provider,
                        "source": source,
                        "account_key": "a" * 64,
                        "windows": [window],
                    },
                    100,
                    100,
                    now=100,
                )
        with self.store.transaction() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM native_quota_sources WHERE member_id=?", (self.members["whale"],)
                ).fetchone()
            )

    def test_codex_collection_never_contacts_a_client_for_dsh(self):
        capture_directory(self.state)
        (self.state / "quota/identity.key").write_bytes(os.urandom(32))
        calls = []

        def factory(socket_path):
            calls.append(socket_path)
            raise AssertionError("no native client may be contacted for dsh")

        # Only the dsh member remains active, so nothing is read over any connection.
        for alias in ("agy1", "code1", "claude-system"):
            with self.store.transaction() as db:
                db.execute(
                    "UPDATE peer_members SET state='inactive' WHERE member_id=?",
                    (self.members[alias],),
                )
        QuotaCollector(self.store, client_factory=factory).collect_codex()
        self.assertEqual(calls, [])

    def test_posture_stays_unknown_and_a_manual_pause_works_as_for_agy(self):
        service = Availability(self.store)
        actor = self.members["whale"]
        with patch("native_team.availability.time.time", return_value=100):
            idle = service.get(actor)
        self.assertEqual(idle["posture"], "unknown")
        self.assertFalse(idle["held"])
        self.assertEqual(idle["observations"], [])

        def pause_cycle(member):
            with patch("native_team.availability.time.time", return_value=100):
                paused = service.set(member, 0, "cooldown", "Owner pauses this lane", 200)
            with patch("native_team.availability.time.time", return_value=201):
                due = service.get(member)
            keys = ("status", "held", "resume_due", "posture", "resume_after")
            return {k: paused[k] for k in keys}, {k: due[k] for k in keys}

        # An agy lane with no readings is the reference: the dsh pause behaves the same.
        whale = pause_cycle(actor)
        reference = pause_cycle(self.members["agy1"])
        self.assertEqual(whale, reference)
        self.assertTrue(whale[0]["held"])
        self.assertFalse(whale[1]["held"])
        self.assertTrue(whale[1]["resume_due"])


class WorkbenchDataTests(DshFixture):
    def test_workbench_gives_dsh_no_model_and_no_quota_reading(self):
        from native_team import workbench_data

        detail = workbench_data.team_detail(self.state, self.team["id"])
        whale = next(m for m in detail["members"] if m["alias"] == "whale")
        self.assertEqual(whale["provider"], "dsh")
        # The model pill is drawn only from a verified native reading; dsh has none.
        self.assertIsNone(whale["native_quota"])
        self.assertEqual(whale["availability"]["posture"], "unknown")
        self.assertEqual(whale["availability"]["observations"], [])

    def test_a_dsh_pause_stays_visible_but_is_not_a_quota_cooldown(self):
        from native_team import workbench_data

        service = Availability(self.store)

        def cooldowns():
            teams = workbench_data.directory(self.state)["teams"]
            return next(t for t in teams if t["id"] == self.team["id"])["attention"]["cooldowns"]

        self.assertEqual(cooldowns(), 0)
        service.set(self.members["whale"], 0, "cooldown", "Owner pauses this lane", None)
        # The directory count means quota cooldowns; the whale has no quota source.
        self.assertEqual(cooldowns(), 0)
        # A monitored client's recorded cooldown still counts (mixed team).
        service.set(self.members["agy1"], 0, "cooldown", "Weekly limit reached", None)
        self.assertEqual(cooldowns(), 1)
        # The pause itself is untouched and reaches the team page as a held record.
        detail = workbench_data.team_detail(self.state, self.team["id"])
        whale = next(m for m in detail["members"] if m["alias"] == "whale")
        self.assertTrue(whale["availability"]["held"])
        self.assertEqual(whale["availability"]["status"], "cooldown")
        self.assertEqual(whale["availability"]["reason"], "Owner pauses this lane")
        self.assertIsNone(whale["native_quota"])


class WorkbenchPageTests(unittest.TestCase):
    """The page's dsh contract, read from the same assets the workbench serves."""

    @classmethod
    def setUpClass(cls):
        from native_team import workbench

        read = lambda name: (workbench.ASSETS / name).read_text(encoding="utf-8")
        cls.stage, cls.app, cls.css = read("stage.js"), read("app.js"), read("styles.css")
        cls.i18n, cls.workflow = read("i18n.js"), read("workflow.js")

    def test_stage_draws_a_whale_shell_for_dsh(self):
        shell = self.stage.split("    dsh: `", 1)[1].split("`,", 1)[0]
        for part in ('class="bot-spout"', 'class="bot-tail"', 'class="bot-flipper"',
                     "url(#stage-whale-body)", "url(#stage-whale-belly)", "url(#stage-whale-fin)"):
            self.assertIn(part, shell)
        for name in ("whale-body", "whale-fin", "whale-belly", "whale-spout"):
            self.assertIn(f'"{name}": [', self.stage)
        # Busy dots clear the spout; the whale has no cat paws; its idle face has its own spacing.
        # (12-18: the visitor that replaced the antenna robot needs no raised dots, and the hermit
        # crab walks on its own legs, so it joins the footless kinds.)
        self.assertIn("{ dsh: -3.0 }", self.stage)
        self.assertIn('kind === "agy" || kind === "dsh" || kind === "minimax" ? ""', self.stage)
        self.assertIn("dsh: 6.2", self.stage)

    def test_page_names_the_client_and_never_guesses(self):
        self.assertIn('dsh: "DeepSeek Harness"', self.app)
        self.assertIn('value === "dsh"', self.app)
        # The model pill still comes only from the member's own verified reading.
        self.assertIn('String(member.native_quota?.model || "").trim()', self.stage)
        self.assertNotIn("deepseek-", (self.stage + self.app).lower())
        sentence = "这个客户端通过 API key 工作，没有周额度，也不提供额度读数；这里只显示成员登记的暂停或节省。"
        self.assertIn(sentence, self.app)
        self.assertIn(f'"{sentence}": ', self.i18n)

    def test_a_dsh_pause_is_worded_as_a_pause_and_kept_out_of_quota_counts(self):
        app = self.app
        self.assertIn('function quotaless(member) {\n    return providerKey(member?.provider) === "dsh";', app)
        alert = app.split("function memberQuotaAlert(member, readAt) {", 1)[1].split("\n  }\n", 1)[0]
        # The pause branch comes first, so no quota branch can label a dsh member.
        self.assertLess(alert.index("if (quotaless(member)) {"), alert.index('"native quota monitor"'))
        self.assertLess(alert.index("if (quotaless(member)) {"), alert.index("额度待验证"))
        summary = app.split("function attentionSummary(item) {", 1)[1].split("\n  }\n", 1)[0]
        for line in ("const cooling = ", "const warned = "):
            self.assertIn("!quotaless(member)", summary.split(line, 1)[1].split("\n", 1)[0])
        # Its own two lines count only quota-less members, by the kind of note they recorded.
        self.assertIn("quotaless(member) && memberQuotaAlert(member, item.read_at)?.kind === kind",
                      summary.split("const recorded = ", 1)[1].split("\n", 1)[0])
        self.assertIn('recorded(member, "pause")', summary.split("const paused = ", 1)[1].split("\n", 1)[0])
        self.assertIn('recorded(member, "conserve")', summary.split("const saving = ", 1)[1].split("\n", 1)[0])
        # The new summary lines open the member's record like the others: no action, no wake.
        for group in ("paused", "saving"):
            line = next(l for l in summary.splitlines() if f"{group}.length" in l and "lines.push" in l)
            self.assertIn(f'detailButton("member", {group}[0].id', line)
            self.assertEqual(line.count("<button") + line.count("data-"), 0)
        self.assertIn('quotaless(member) ? t("已暂停") : t("冷却")', self.workflow)
        self.assertIn('quotaless(member) ? t("节省用量") : t("节省额度")', self.workflow)
        for text in (
            "已暂停 · 恢复时间未知",
            "已暂停 · 登记的恢复时间 {0}",
            "已过登记的恢复时间 · 尚未登记恢复",
            "登记为节省用量 · 必要交接照常通知",
            "成员登记的状态",
            "这是成员或用户登记的信息，不是额度读数；过了登记的时间不代表已经恢复。",
            "{0} 位成员登记了暂停（不是额度记录）；团队工作和上下文保留",
            "查看暂停记录",
            "{0} 位成员登记为节省用量（不是额度记录）；任务与上下文保留",
            "查看登记",
        ):
            self.assertIn(f't("{text}"', app)
            self.assertIn(f'"{text}": "', self.i18n)
        self.assertIn('"节省用量": "', self.i18n)

    def test_styles_carry_the_strip_the_avatar_and_both_guards(self):
        css = self.css
        self.assertIn('.seat[data-provider="dsh"] { --provider: #7DD3FC; }', css)
        self.assertIn('.seat[data-provider="dsh"] .seat-card::before { box-shadow: inset -1px 0 0 #0B3B60; }', css)
        dark = ':root[data-theme="dark"] .avatar-dsh { background: #cbeafb; color: #0B3B60; }'
        guard = ".stage .seat .avatar-dsh { background: #e6f6ff; color: #0B3B60; }"
        self.assertIn(dark, css)
        self.assertIn(guard, css)
        # Equal specificity: the seat-card guard must come after the dark rule to win on the stage.
        self.assertLess(css.index(dark), css.index(guard))
        self.assertIn(".avatar-dsh svg { width: 20px; height: 20px;", css)
        self.assertIn(".seat-head .avatar-dsh svg { width: 16px; height: 16px; }", css)
        self.assertIn(".bot-dsh .bot-spout { transform-origin: 52px 24px; display: none; }", css)


class ResumeSkipsDshTests(DshFixture):
    def snapshot(self):
        return inspect_resume(
            self.state,
            agy_home=self.root / "agy-home",
            codex_home=self.root / "codex-home",
            claude_home=self.root / "claude-home",
            codex_desktop={"installed": False, "running": False},
        )

    def test_dsh_is_shown_manual_only_and_never_preselected(self):
        team = self.snapshot()["teams"][0]
        whale = next(m for m in team["members"] if m["alias"] == "whale")
        self.assertEqual(whale["online_state"], "manual_only")
        self.assertFalse(whale["default_selected"])
        self.assertIsNone(whale["session_id"])
        self.assertEqual(whale["model"], "")
        self.assertIsNone(whale["lock_held"])
        # It is neither online nor waiting to be resumed.
        self.assertEqual(team["active_count"], 4)
        self.assertEqual(team["online_count"] + team["offline_count"], 3)

    def test_launch_plans_skip_dsh_on_every_platform_and_keep_the_others(self):
        team = self.snapshot()["teams"][0]
        pairs = [(team, m) for m in team["members"]]
        bins = {"agy": "agy", "codex": "codex", "claude": "claude"}
        for platform in ("linux", "win32", "darwin"):
            with self.subTest(platform=platform):
                plans = build_launch_plans(
                    pairs,
                    platform=platform,
                    posix_terminal={"kind": "none"},
                    bins=bins,
                    codex_mode="cli",
                )
                aliases = sorted(p["alias"] for p in plans)
                self.assertEqual(aliases, ["agy1", "claude-system", "code1"])

    def _explicit_run(self, aliases, state=None):
        from native_team import resume

        state = state or self.state
        capture_directory(state)
        (state / "quota/identity.key").write_bytes(b"x" * 32)
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(resume, "discover_agy_candidates", return_value=[]) as agy,
            patch.object(resume, "_pending_agy_quota_keys", return_value={}) as pending,
            patch.object(resume, "detect_codex_desktop", return_value={}),
            patch.object(resume, "detect_posix_terminal", return_value={"kind": "none"}),
            patch.object(resume, "ensure_monitor_running", return_value={}) as monitor,
            patch.object(resume, "execute_launch_plans", side_effect=lambda plans, **_: plans) as launch,
            patch.object(resume, "monitor_summary", return_value={"running": False}),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = run_resume_cli(
                state,
                aliases=aliases,
                as_json=True,
                agy_home=self.root / "agy-home",
                codex_home=self.root / "codex-home",
                claude_home=self.root / "claude-home",
            )
        self.assertEqual(code, 0)
        calls = {"discover_agy": agy.call_count, "pending_agy": pending.call_count, "monitor_start": monitor.call_count}
        plans = json.loads(out.getvalue())["plans"]
        return calls, [p["alias"] for p in plans], launch, err.getvalue()

    def test_dsh_only_batch_reads_no_agy_files_and_starts_no_service(self):
        # A separate ledger whose roster holds only DeepSeek Harness members.
        store = Store(self.root / "dsh-only")
        ids = [store.join("dsh", alias, self.project)["id"] for alias in ("whale-a", "whale-b")]
        migrate(store)
        peers = PeerStore(store)
        pod = peers.create(ids[0], "Pod", "dsh only", ["whale-a", "whale-b"], "pod")
        for member in ids:
            page = peers.sync(member, pod["id"])
            peers.acknowledge(member, pod["id"], page["team"]["epoch"], page["cursor"])
        calls, plans, launch, err = self._explicit_run(["whale-a", "whale-b"], state=store.state)
        self.assertEqual(calls, {"discover_agy": 0, "pending_agy": 0, "monitor_start": 0})
        self.assertEqual(plans, [])
        if launch.called:
            self.assertEqual(launch.call_args.args[0], [])
        self.assertIn("whale-a", err)

    def test_mixed_batch_still_discovers_agy_and_launches_the_others(self):
        calls, plans, _, err = self._explicit_run(["whale", "agy1"])
        self.assertEqual(calls, {"discover_agy": 1, "pending_agy": 1, "monitor_start": 1})
        self.assertEqual(plans, ["agy1"])
        self.assertIn("whale", err)

    def test_explicit_alias_batch_skips_dsh_and_says_so(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = run_resume_cli(
                self.state,
                aliases=["whale", "agy1"],
                dry_run=True,
                as_json=True,
                no_services=True,
                codex_mode="cli",
                agy_home=self.root / "agy-home",
                codex_home=self.root / "codex-home",
                claude_home=self.root / "claude-home",
            )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual([p["alias"] for p in payload["plans"]], ["agy1"])
        self.assertIn("whale", err.getvalue())


class DshConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_connection_does_not_gain_authority_by_naming_a_session(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            state = root / "state"
            state.mkdir()
            lane = {"alias": "whale", "project": str(root)}
            pin = {**lane, "session_sha256": "a" * 64}
            (state / "dsh-bindings.json").write_text(json.dumps([pin]))
            (state / "dsh-bindings.json").chmod(0o600)
            params = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-m",
                    "native_team.cli",
                    "--state",
                    str(state),
                    "mcp",
                    "--client",
                    "dsh",
                ],
            )
            async with (
                stdio_client(params) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                for args in (
                    lane,
                    {**lane, "native_session_id": pin["session_sha256"]},
                ):
                    result = await session.call_tool("team_join", args)
                    self.assertTrue(result.isError)
                self.assertTrue((await session.call_tool("team_state", {})).isError)
                with Store(state).transaction() as db:
                    self.assertEqual(
                        db.execute("SELECT count(*) FROM members").fetchone()[0], 0
                    )

    async def test_connection_holds_the_alias_and_join_returns_manual_inbox(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            project = root / "project"
            project.mkdir()
            state = root / "state"
            state.mkdir()
            pin = {
                "project": str(project),
                "alias": "whale",
                "session_sha256": "a" * 64,
            }
            bindings = state / "dsh-bindings.json"
            bindings.write_text(json.dumps([pin]))
            bindings.chmod(0o600)
            async with AsyncExitStack() as stack:
                sessions = []
                for _ in range(2):
                    params = StdioServerParameters(
                        command=sys.executable,
                        args=[
                            "-m",
                            "native_team.cli",
                            "--state",
                            str(root / "state"),
                            "mcp",
                            "--client",
                            "dsh",
                        ],
                        env={"NATIVE_TEAM_DSH_SESSION_SHA256": pin["session_sha256"]},
                    )
                    read, write = await stack.enter_async_context(stdio_client(params))
                    session = await stack.enter_async_context(
                        ClientSession(read, write)
                    )
                    await asyncio.wait_for(session.initialize(), timeout=10)
                    sessions.append(session)

                async def call(index, name, args):
                    return await asyncio.wait_for(
                        sessions[index].call_tool(name, args), timeout=10
                    )

                for wrong in (
                    {"alias": "new", "project": str(project)},
                    {"alias": "whale", "project": str(root)},
                ):
                    self.assertTrue((await call(0, "team_join", wrong)).isError)
                first = await call(
                    0, "team_join", {"alias": "whale", "project": str(project)}
                )
                self.assertFalse(first.isError, str(first.content))
                joined = first.structuredContent or json.loads(first.content[0].text)
                self.assertEqual(joined["participant"]["provider"], "dsh")
                self.assertEqual(joined["client"]["label"], "DeepSeek Harness")
                self.assertEqual(joined["client"]["wake"], "manual")
                guidance = joined["notifications"]
                self.assertIn("manual inbox", guidance)
                # A task can be taken only after the ack, so the order is read, sync, ack, act.
                order = [
                    guidance.index(step)
                    for step in ("team_state", "peer_sync", "peer_ack", "then act")
                ]
                self.assertEqual(order, sorted(order))
                # Paging is spelled out: a first page alone must not be acked as the whole inbox.
                self.assertIn(
                    "while more is true, call it again with after set to the returned cursor",
                    guidance,
                )
                self.assertNotIn("recovery_setup", joined)
                self.assertNotIn("wait_command", joined)

                # A second live connection cannot act as the same alias.
                second = await call(
                    1, "team_join", {"alias": "whale", "project": str(project)}
                )
                self.assertTrue(second.isError)
                self.assertIn(
                    "held by another live native MCP connection", str(second.content)
                )
                # One connection cannot become a second identity either.
                other = await call(
                    0, "team_join", {"alias": "whale-2", "project": str(project)}
                )
                self.assertTrue(other.isError)
                self.assertIn("already joined to another identity", str(other.content))
                for invalid in (
                    "not json",
                    "{}",
                    "[]",
                    json.dumps([pin, pin]),
                    json.dumps([{**pin, "session_sha256": "b" * 64}]),
                ):
                    bindings.write_text(invalid)
                    self.assertTrue((await call(0, "team_state", {})).isError)
                    self.assertTrue(
                        (
                            await call(
                                0,
                                "team_availability",
                                {"status": "ready", "revision": 0},
                            )
                        ).isError
                    )
                bindings.unlink()
                self.assertTrue((await call(0, "team_state", {})).isError)
                if os.name == "posix":
                    bindings.write_text(json.dumps([pin]))
                    bindings.chmod(0o644)
                    self.assertTrue((await call(0, "team_state", {})).isError)
                    saved = bindings.rename(state / "other.json")
                    saved.chmod(0o600)
                    bindings.symlink_to(saved)
                    self.assertTrue((await call(0, "team_state", {})).isError)


if __name__ == "__main__":
    unittest.main()
