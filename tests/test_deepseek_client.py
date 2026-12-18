"""DeepSeek in Codex CLI ("deepseek"): thread identity, manual inbox, no quota, no resume, the whale."""

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from native_team.availability import Availability
from native_team.peers import PeerStore
from native_team.quota_collector import QuotaCollector
from native_team.quota_native import capture_directory
from native_team.quota_store import QuotaStore
from native_team.resume import build_launch_plans, inspect_resume
from native_team.schema import migrate
from native_team.store import CLIENT_PROVIDERS, Store, TeamError, client_capabilities


class DeepSeekFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.state = self.root / "state"
        self.store = Store(self.state)
        self.thread = str(uuid.uuid4())
        self.members = {
            "agy1": self.store.join("agy", "agy1", self.project)["id"],
            "code1": self.store.join("codex", "code1", self.project, str(uuid.uuid4()))["id"],
            "claude-system": self.store.join(
                "claude", "claude-system", self.project, str(uuid.uuid4())
            )["id"],
            "deep": self.store.join("deepseek", "deep", self.project, self.thread)["id"],
        }
        migrate(self.store)
        self.peers = PeerStore(self.store)
        self.team = self.peers.create(
            self.members["agy1"], "Harbour", "Mixed clients", list(self.members), "deepseek-team"
        )
        for member in self.members.values():
            page = self.peers.sync(member, self.team["id"])
            self.peers.acknowledge(member, self.team["id"], page["team"]["epoch"], page["cursor"])


class CapabilityAndEnrollmentTests(DeepSeekFixture):
    def test_capability_row_is_a_codex_thread_with_a_manual_inbox_and_no_quota(self):
        self.assertIn("deepseek", CLIENT_PROVIDERS)
        self.assertEqual(
            client_capabilities("deepseek"),
            {
                "provider": "deepseek",
                "label": "Codex CLI (API key)",
                "identity": "native_id",
                "wake": "manual",
                "resume": False,
                "subscription": "none",
            },
        )
        # The Codex row itself is unchanged.
        self.assertEqual(client_capabilities("codex")["wake"], "monitor")
        self.assertEqual(client_capabilities("codex")["subscription"], "native_quota")

    def test_join_keeps_the_thread_uuid_and_refuses_another_thread(self):
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT provider, native_id FROM members WHERE id=?", (self.members["deep"],)
            ).fetchone()
        self.assertEqual((row["provider"], row["native_id"]), ("deepseek", self.thread))
        for missing in (None, "", "not-a-uuid"):
            with self.subTest(native_id=missing), self.assertRaises(TeamError):
                self.store.join("deepseek", "deep2", self.project, missing)
        # Another Codex thread cannot take the alias, and the same thread is the same member.
        with self.assertRaisesRegex(TeamError, "another native conversation"):
            self.store.join("deepseek", "deep", self.project, str(uuid.uuid4()))
        with self.assertRaisesRegex(TeamError, "another native conversation"):
            self.store.join("codex", "deep", self.project, self.thread)
        self.assertEqual(
            self.store.join("deepseek", "deep", self.project, self.thread)["id"],
            self.members["deep"],
        )
        with self.assertRaisesRegex(TeamError, "reserved for its Claude Code workstream"):
            self.store.join("deepseek", "claude-art", self.project, str(uuid.uuid4()))

    def test_read_only_wait_refuses_deepseek_with_the_manual_inbox_rule(self):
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
                "deep",
                "--timeout",
                "1",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Codex CLI (API key) reads its inbox manually", result.stdout + result.stderr)


class NoQuotaTests(DeepSeekFixture):
    def test_no_native_reading_can_be_recorded_for_a_deepseek_member(self):
        quota = QuotaStore(self.store)
        window = {"bucket": "codex/primary", "remaining": 40, "resets_at": 900, "disabled": False}
        # Neither a DeepSeek source nor the ChatGPT account's Codex reading can attach to it.
        for provider, source in (
            ("deepseek", "DeepSeek"),
            ("codex", "Codex native account/rateLimits/read"),
        ):
            with self.subTest(provider=provider), self.assertRaises(TeamError):
                quota.ingest(
                    self.members["deep"],
                    "deep",
                    "deep",
                    "deep",
                    "",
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
                    "SELECT 1 FROM native_quota_sources WHERE member_id=?", (self.members["deep"],)
                ).fetchone()
            )

    def test_codex_collection_reads_only_codex_members(self):
        capture_directory(self.state)
        (self.state / "quota/identity.key").write_bytes(b"k" * 32)
        asked = []

        class Client:
            def read(self, members, key):
                asked.append(list(members))
                return {}, []

        QuotaCollector(self.store, client_factory=lambda socket_path: Client()).collect_codex()
        ids = {m[0] if isinstance(m, (tuple, list)) else m["id"] for batch in asked for m in batch}
        self.assertNotIn(self.members["deep"], ids)
        # With only the DeepSeek member active, no Codex client is contacted at all.
        with self.store.transaction() as db:
            db.execute(
                "UPDATE peer_members SET state='inactive' WHERE member_id!=?",
                (self.members["deep"],),
            )
        asked.clear()

        def refuse(socket_path):
            raise AssertionError("no native client may be contacted for a DeepSeek member")

        QuotaCollector(self.store, client_factory=refuse).collect_codex()
        self.assertEqual(asked, [])

    def test_posture_stays_unknown_and_a_manual_pause_works(self):
        service = Availability(self.store)
        idle = service.get(self.members["deep"])
        self.assertEqual(idle["posture"], "unknown")
        self.assertEqual(idle["observations"], [])
        paused = service.set(self.members["deep"], 0, "cooldown", "Owner pauses this lane", None)
        self.assertTrue(paused["held"])

    def test_a_deepseek_pause_is_not_counted_as_a_quota_cooldown(self):
        from native_team import workbench_data

        def cooldowns():
            teams = workbench_data.directory(self.state)["teams"]
            return next(t for t in teams if t["id"] == self.team["id"])["attention"]["cooldowns"]

        Availability(self.store).set(self.members["deep"], 0, "cooldown", "Owner pauses this lane", None)
        self.assertEqual(cooldowns(), 0)
        Availability(self.store).set(self.members["code1"], 0, "cooldown", "Weekly limit reached", None)
        self.assertEqual(cooldowns(), 1)

    def test_workbench_gives_deepseek_no_model_and_no_quota_reading(self):
        from native_team import workbench_data

        detail = workbench_data.team_detail(self.state, self.team["id"])
        deep = next(m for m in detail["members"] if m["alias"] == "deep")
        self.assertEqual(deep["provider"], "deepseek")
        self.assertIsNone(deep["native_quota"])
        self.assertEqual(deep["availability"]["posture"], "unknown")


class ResumeSkipsDeepSeekTests(DeepSeekFixture):
    def snapshot(self):
        return inspect_resume(
            self.state,
            agy_home=self.root / "agy-home",
            codex_home=self.root / "codex-home",
            claude_home=self.root / "claude-home",
            codex_desktop={"installed": False, "running": False},
        )

    def test_deepseek_is_manual_only_and_never_launched(self):
        team = self.snapshot()["teams"][0]
        deep = next(m for m in team["members"] if m["alias"] == "deep")
        self.assertEqual(deep["online_state"], "manual_only")
        self.assertFalse(deep["default_selected"])
        pairs = [(team, m) for m in team["members"]]
        for platform in ("linux", "win32", "darwin"):
            with self.subTest(platform=platform):
                plans = build_launch_plans(
                    pairs,
                    platform=platform,
                    posix_terminal={"kind": "none"},
                    bins={"agy": "agy", "codex": "codex", "claude": "claude"},
                    codex_mode="cli",
                )
                self.assertEqual(
                    sorted(p["alias"] for p in plans), ["agy1", "claude-system", "code1"]
                )


class WorkbenchPageTests(unittest.TestCase):
    """The page draws DeepSeek in Codex CLI as the DeepSeek whale, under its own label."""

    @classmethod
    def setUpClass(cls):
        from native_team import workbench

        read = lambda name: (workbench.ASSETS / name).read_text(encoding="utf-8")
        cls.stage, cls.app = read("stage.js"), read("app.js")

    def test_the_mascot_follows_the_model_family(self):
        key = self.app.split("const providerKey = (provider) => {", 1)[1].split("\n  };", 1)[0]
        self.assertIn('if (value === "deepseek") return "dsh";', key)
        label = self.app.split("const providerLabel = (provider) =>", 1)[1].split(";\n", 1)[0]
        self.assertIn('=== "deepseek" ? "DeepSeek"', label)
        self.assertIn('dsh: "DeepSeek Harness"', label)
        # Quota-less follows the mascot key, so DeepSeek in Codex CLI gets the same no-quota wording.
        self.assertIn('return providerKey(member?.provider) === "dsh";', self.app)

    def test_the_stage_uses_the_mascot_key_for_the_bot_and_the_seat(self):
        # mascotKey: the declared model family, else providerKey of the client kind (a39903cc).
        self.assertIn("mascotKey, mascotLabel, memberAvatar, availabilityLabel, taskStates })", self.app)
        self.assertIn("({ esc, mascotKey, mascotLabel, memberAvatar, availabilityLabel, taskStates }) =>", self.stage)
        fallback = self.app.split("function mascotKey(member) {", 1)[1].split("\n  }", 1)[0]
        self.assertIn("if (!family) return providerKey(member?.provider);", fallback)
        self.assertIn("function botMarkup(key) {", self.stage)
        self.assertIn('data-provider="${esc(mascotKey(member))}"', self.stage)
        self.assertIn("${botMarkup(mascotKey(member))}", self.stage)
        # The page still never names a model it has not verified.
        self.assertNotIn("deepseek-", (self.stage + self.app).lower())


class DeepSeekConnectionTests(unittest.IsolatedAsyncioTestCase):
    """Codex stamps the calling thread on every tool call as _meta.threadId (decision 5eefb65f)."""

    def server(self, state, env=None):
        return StdioServerParameters(
            command=sys.executable,
            args=["-m", "native_team.cli", "--state", str(state), "mcp", "--client", "deepseek"],
            env=env,
        )

    async def call(self, session, name, args, thread=None, meta=None):
        if meta is None and thread is not None:
            meta = {"threadId": thread}
        return await asyncio.wait_for(session.call_tool(name, args, meta=meta), timeout=10)

    def text(self, result):
        return " ".join(getattr(part, "text", "") for part in result.content)

    async def test_the_calling_thread_holds_the_alias_on_every_call(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            project = root / "project"
            project.mkdir()
            state = root / "state"
            mine, other = str(uuid.uuid4()), str(uuid.uuid4())
            lane = {"alias": "deep", "project": str(project)}
            async with (
                stdio_client(self.server(state)) as (read, write),
                ClientSession(read, write) as session,
            ):
                await asyncio.wait_for(session.initialize(), timeout=10)
                # Naming a thread, even the caller's own, is refused: only the host's stamp counts.
                for named in (mine, other):
                    refused = await self.call(session, "team_join", {**lane, "native_session_id": named}, mine)
                    self.assertTrue(refused.isError)
                    self.assertIn("leave native_session_id out", self.text(refused))
                joined = await self.call(session, "team_join", lane, mine)
                self.assertFalse(joined.isError, self.text(joined))
                body = joined.structuredContent or json.loads(joined.content[0].text)
                self.assertEqual(body["participant"]["provider"], "deepseek")
                self.assertEqual(body["client"]["label"], "Codex CLI (API key)")
                self.assertEqual(body["model_provider"], {"value": "deepseek", "declared": False, "default": "deepseek"})
                self.assertEqual(body["client"]["wake"], "manual")
                self.assertIn("manual inbox", body["notifications"])
                self.assertNotIn("recovery_setup", body)
                self.assertNotIn("wait_command", body)
                self.assertFalse((await self.call(session, "team_state", {}, mine)).isError)
                # Every later call is checked again: another thread, no stamp, or a malformed one.
                for meta in ({"threadId": other}, {}, {"threadId": mine.upper()},
                             {"threadId": "{" + mine + "}"}, {"threadId": mine.replace("-", "")}):
                    with self.subTest(meta=meta):
                        for name, args in (("team_state", {}), ("peer_sync", {"team_id": "t"}),
                                           ("team_join", lane)):
                            result = await self.call(session, name, args, meta=meta)
                            self.assertTrue(result.isError, name)
                            self.assertRegex(self.text(result), "another Codex thread|No Codex thread id")
                self.assertTrue((await self.call(session, "team_state", {})).isError)
                self.assertFalse((await self.call(session, "team_state", {}, mine)).isError)
            with Store(state).transaction() as db:
                rows = db.execute("SELECT provider, native_id FROM members").fetchall()
            self.assertEqual([tuple(r) for r in rows], [("deepseek", mine)])

            # A second thread on its own server cannot take the alias, and can join under its own.
            async with (
                stdio_client(self.server(state)) as (read, write),
                ClientSession(read, write) as session,
            ):
                await asyncio.wait_for(session.initialize(), timeout=10)
                taken = await self.call(session, "team_join", lane, other)
                self.assertTrue(taken.isError)
                self.assertIn("another native conversation", self.text(taken))
                self.assertTrue((await self.call(session, "team_state", {}, other)).isError)
                own = await self.call(session, "team_join", {**lane, "alias": "deep2"}, other)
                self.assertFalse(own.isError, self.text(own))
            with Store(state).transaction() as db:
                rows = db.execute("SELECT alias, native_id FROM members ORDER BY alias").fetchall()
            self.assertEqual([tuple(r) for r in rows], [("deep", mine), ("deep2", other)])

    async def test_no_environment_fallback_and_no_join_without_a_valid_stamp(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            project = root / "project"
            project.mkdir()
            state = root / "state"
            inherited = str(uuid.uuid4())
            lane = {"alias": "deep", "project": str(project)}
            # A thread id in the server's environment is ignored: it is not per thread in Codex.
            async with (
                stdio_client(self.server(state, {"CODEX_THREAD_ID": inherited})) as (read, write),
                ClientSession(read, write) as session,
            ):
                await asyncio.wait_for(session.initialize(), timeout=10)
                for meta in ({}, {"threadId": None}, {"threadId": 7}, {"threadId": "not-a-uuid"},
                             {"threadId": inherited.upper()}, {"thread_id": inherited}):
                    with self.subTest(meta=meta):
                        result = await self.call(session, "team_join", lane, meta=meta)
                        self.assertTrue(result.isError)
                        self.assertIn("No Codex thread id", self.text(result))
                self.assertTrue((await self.call(session, "team_state", {})).isError)
            with Store(state).transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM members").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
