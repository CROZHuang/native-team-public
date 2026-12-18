"""Declared model family (decision a39903cc): a binding that picks the mascot and nothing else."""

import asyncio
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import uuid

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from native_team import claude_quota, workbench_data
from native_team.availability import Availability
from native_team.outbox import Outbox
from native_team.peers import PeerStore
from native_team.quota_collector import QuotaCollector
from native_team.quota_native import capture_directory
from native_team.resume import build_launch_plans, inspect_resume
from native_team.schema import migrate
from native_team.store import (
    CLIENT_CAPABILITIES,
    CLIENT_PROVIDERS,
    DEFAULT_MODEL_PROVIDER,
    MODEL_PROVIDERS,
    OPEN_MODEL_PROVIDER_CLIENTS,
    Store,
    TeamError,
    check_model_provider,
    has_model_providers,
    model_provider_view,
)


def binding(store, member_id):
    with store.readonly() as db:
        row = db.execute(
            "SELECT provider FROM member_model_providers WHERE member_id=?", (member_id,)
        ).fetchone()
    return row[0] if row else None


class Ledger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.other_project = self.root / "other"
        self.other_project.mkdir()
        self.state = self.root / "state"
        self.store = Store(self.state)
        migrate(self.store)

    def rows(self, table):
        with self.store.readonly() as db:
            return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


class ServerStartTests(unittest.TestCase):
    def test_only_quota_less_api_key_clients_may_declare_another_family(self):
        # Every client that can declare a non-default family already has no monitor wake,
        # no resume and no quota source, so the declaration cannot change any capability.
        for client in OPEN_MODEL_PROVIDER_CLIENTS:
            self.assertEqual(
                {k: CLIENT_CAPABILITIES[client][k] for k in ("wake", "resume", "subscription")},
                {"wake": "manual", "resume": False, "subscription": "none"},
            )
        for client in CLIENT_PROVIDERS:
            self.assertIn(DEFAULT_MODEL_PROVIDER[client], MODEL_PROVIDERS)
            for family in MODEL_PROVIDERS:
                with self.subTest(client=client, family=family):
                    if client in OPEN_MODEL_PROVIDER_CLIENTS or family == DEFAULT_MODEL_PROVIDER[client]:
                        self.assertEqual(check_model_provider(client, family), family)
                    else:
                        with self.assertRaisesRegex(TeamError, "can only declare --model-provider"):
                            check_model_provider(client, family)
        self.assertIsNone(check_model_provider("codex", None))
        for value in ("mistral", "OpenAI", "", " qwen"):
            with self.subTest(value=value), self.assertRaisesRegex(TeamError, "Unknown model provider"):
                check_model_provider("deepseek", value)

    def test_a_refused_flag_stops_the_server_before_it_opens_the_ledger(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "state"
            for args, message in (
                (["--client", "codex", "--model-provider", "qwen"], "Codex can only declare --model-provider openai"),
                (["--client", "claude", "--model-provider", "kimi"], "Claude Code can only declare --model-provider anthropic"),
                (["--client", "codex", "--model-provider", "relay"], "--client deepseek"),
                (["--client", "deepseek", "--model-provider", "mistral"], "Unknown model provider"),
            ):
                with self.subTest(args=args):
                    result = subprocess.run(
                        [sys.executable, "-m", "native_team.cli", "--state", str(state), "mcp", *args],
                        capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
                    )
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(message, result.stderr)
                    self.assertFalse((state / "team.sqlite3").exists())


class BindingTests(Ledger):
    def test_a_declaration_binds_the_member_and_repeats_are_a_no_op(self):
        thread = str(uuid.uuid4())
        member = self.store.join("deepseek", "owl", self.project, thread, "qwen")["id"]
        self.assertEqual(binding(self.store, member), "qwen")
        with self.store.readonly() as db:
            first = tuple(db.execute("SELECT * FROM member_model_providers").fetchone())
            view = model_provider_view(db, member, "deepseek")
        self.assertEqual(view, {"value": "qwen", "declared": True, "default": "deepseek"})
        self.assertEqual(first[2], "config")
        self.assertEqual(self.store.join("deepseek", "owl", self.project, thread, "qwen")["id"], member)
        with self.store.readonly() as db:
            self.assertEqual(tuple(db.execute("SELECT * FROM member_model_providers").fetchone()), first)

    def test_a_missing_or_different_flag_is_refused_and_the_binding_stays(self):
        thread = str(uuid.uuid4())
        member = self.store.join("deepseek", "owl", self.project, thread, "qwen")["id"]
        with self.assertRaisesRegex(TeamError, "Reconnect with --model-provider qwen") as missing:
            self.store.join("deepseek", "owl", self.project, thread)
        with self.assertRaisesRegex(TeamError, "Restore --model-provider qwen") as different:
            self.store.join("deepseek", "owl", self.project, thread, "kimi")
        for error in (missing, different):
            self.assertIn("new conversation", str(error.exception))
            self.assertIn("new alias", str(error.exception))
        self.assertEqual(binding(self.store, member), "qwen")
        self.assertEqual(self.rows("member_model_providers"), 1)

    def test_the_same_thread_cannot_rebind_under_another_alias(self):
        # store.py refuses a second alias for one native thread in a project (condition 1).
        thread = str(uuid.uuid4())
        member = self.store.join("deepseek", "owl", self.project, thread, "qwen")["id"]
        with self.assertRaisesRegex(TeamError, "already has a project alias"):
            self.store.join("deepseek", "rabbit", self.project, thread, "kimi")
        self.assertEqual(binding(self.store, member), "qwen")
        self.assertEqual(self.rows("members"), 1)
        self.assertEqual(self.rows("member_model_providers"), 1)
        # A new conversation under a new alias is the way to change family.
        other = self.store.join("deepseek", "rabbit", self.project, str(uuid.uuid4()), "kimi")["id"]
        self.assertEqual(binding(self.store, other), "kimi")

    def test_each_project_member_has_its_own_binding(self):
        thread = str(uuid.uuid4())
        here = self.store.join("deepseek", "owl", self.project, thread, "qwen")["id"]
        there = self.store.join("deepseek", "owl", self.other_project, thread, "kimi")["id"]
        self.assertNotEqual(here, there)
        self.assertEqual((binding(self.store, here), binding(self.store, there)), ("qwen", "kimi"))
        with self.assertRaisesRegex(TeamError, "Restore --model-provider kimi"):
            self.store.join("deepseek", "owl", self.other_project, thread, "qwen")

    def test_an_undeclared_member_keeps_its_default_family(self):
        thread = str(uuid.uuid4())
        member = self.store.join("deepseek", "whale", self.project, thread)["id"]
        with self.assertRaisesRegex(TeamError, "joined without a model provider"):
            self.store.join("deepseek", "whale", self.project, thread, "qwen")
        self.assertIsNone(binding(self.store, member))
        # Declaring the default it already has is no change of family, so it is recorded.
        self.store.join("deepseek", "whale", self.project, thread, "deepseek")
        self.assertEqual(binding(self.store, member), "deepseek")
        # The plain join of every client still works and records nothing.
        self.store.join("codex", "code1", self.project, str(uuid.uuid4()))
        self.store.join("agy", "agy1", self.project)
        self.assertEqual(self.rows("member_model_providers"), 1)

    def test_other_clients_bind_only_their_own_family(self):
        codex = self.store.join("codex", "code1", self.project, str(uuid.uuid4()), "openai")["id"]
        self.assertEqual(binding(self.store, codex), "openai")
        with self.assertRaisesRegex(TeamError, "can only declare"):
            self.store.join("codex", "code2", self.project, str(uuid.uuid4()), "qwen")
        with self.assertRaisesRegex(TeamError, "can only declare"):
            self.store.join("agy", "agy1", self.project, None, "relay")
        self.assertEqual(self.rows("members"), 1)

    def test_a_failed_join_writes_nothing(self):
        thread = str(uuid.uuid4())
        with mock.patch(
            "native_team.store.checkouts.location", side_effect=TeamError("checkout refused")
        ), self.assertRaisesRegex(TeamError, "checkout refused"):
            self.store.join("deepseek", "owl", self.project, thread, "qwen")
        self.assertEqual(self.rows("members"), 0)
        self.assertEqual(self.rows("member_model_providers"), 0)
        # A refused declaration on an existing member leaves it untouched as well.
        member = self.store.join("deepseek", "owl", self.project, thread, "qwen")["id"]
        with self.store.readonly() as db:
            seen = db.execute("SELECT last_seen FROM members WHERE id=?", (member,)).fetchone()[0]
        with self.assertRaises(TeamError):
            self.store.join("deepseek", "owl", self.project, thread, "glm")
        with self.store.readonly() as db:
            self.assertEqual(
                db.execute("SELECT last_seen FROM members WHERE id=?", (member,)).fetchone()[0], seen
            )

    def test_concurrent_conflicting_joins_leave_one_binding(self):
        for attempt in range(4):
            thread, alias = str(uuid.uuid4()), f"race{attempt}"
            # Both connections exist before the race; a broken barrier or any unexpected error
            # ends the worker and fails the test instead of leaving a thread waiting forever.
            stores = {family: Store(self.state) for family in ("qwen", "kimi")}
            barrier = threading.Barrier(2, timeout=20)
            outcomes, unexpected = {}, []

            def join(family):
                try:
                    barrier.wait()
                    outcomes[family] = stores[family].join(
                        "deepseek", alias, self.project, thread, family
                    )["id"]
                except TeamError as error:
                    outcomes[family] = error
                except BaseException as error:  # reported below, never swallowed
                    barrier.abort()
                    unexpected.append(error)

            workers = [
                threading.Thread(target=join, args=(family,), daemon=True) for family in stores
            ]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(60)
            self.assertFalse(any(worker.is_alive() for worker in workers), "a join never finished")
            if unexpected:
                raise unexpected[0]
            won = [f for f, v in outcomes.items() if isinstance(v, str)]
            lost = [f for f, v in outcomes.items() if isinstance(v, TeamError)]
            self.assertEqual((len(won), len(lost)), (1, 1), outcomes)
            self.assertEqual(binding(self.store, outcomes[won[0]]), won[0])
            self.assertIn(f"Restore --model-provider {won[0]}", str(outcomes[lost[0]]))

    def test_an_explicit_flag_on_an_unmigrated_ledger_fails_loudly(self):
        state = self.root / "old-state"
        store = Store(state)  # bootstrap tables only, as before `native-team migrate`
        with store.readonly() as db:
            self.assertFalse(has_model_providers(db))
        with self.assertRaisesRegex(TeamError, "native-team migrate"):
            store.join("deepseek", "owl", self.project, str(uuid.uuid4()), "qwen")
        with store.readonly() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM members").fetchone()[0], 0)
            # Without the table every member reads as its client's default, undeclared.
            self.assertEqual(
                model_provider_view(db, "anyone", "deepseek"),
                {"value": "deepseek", "declared": False, "default": "deepseek"},
            )
        # Without the flag nothing changes for that ledger.
        store.join("deepseek", "whale", self.project, str(uuid.uuid4()))
        migrate(store)
        with store.readonly() as db:
            self.assertTrue(has_model_providers(db))
        self.assertIsNone(migrate(store))


class NothingButTheMascotTests(Ledger):
    """Current selection code on a ledger with bindings picks exactly what it picks without them.

    These paths read only members.provider, so older code that ignores the table behaves the same.
    """

    def setUp(self):
        super().setUp()
        join = self.store.join
        self.members = {
            "agy1": join("agy", "agy1", self.project)["id"],
            "code1": join("codex", "code1", self.project, str(uuid.uuid4()), "openai")["id"],
            "claude-system": join("claude", "claude-system", self.project, str(uuid.uuid4()))["id"],
            "owl": join("deepseek", "owl", self.project, str(uuid.uuid4()), "qwen")["id"],
            "relay": join("deepseek", "relay", self.project, str(uuid.uuid4()), "relay")["id"],
            "gpt": join("deepseek", "gpt", self.project, str(uuid.uuid4()), "openai")["id"],
        }
        self.peers = PeerStore(self.store)
        self.team = self.peers.create(
            self.members["agy1"], "Harbour", "Mixed families", list(self.members), "families"
        )
        for member in self.members.values():
            page = self.peers.sync(member, self.team["id"])
            self.peers.acknowledge(member, self.team["id"], page["team"]["epoch"], page["cursor"])
        self.peers.message(self.members["agy1"], self.team["id"], "milestone", "Please review", "note-1")

    def selections(self):
        asked = []

        class Client:
            def read(self, members, key):
                asked.append(sorted(m["id"] if isinstance(m, dict) else m[0] for m in members))
                return {}, []

        capture_directory(self.state)
        (self.state / "quota/identity.key").write_bytes(b"k" * 32)
        QuotaCollector(self.store, client_factory=lambda socket_path: Client()).collect_codex()
        with self.store.readonly() as db:
            claude = sorted(r[0] for r in db.execute(claude_quota.TARGETS))
        snapshot = inspect_resume(
            self.state,
            agy_home=self.root / "agy-home",
            codex_home=self.root / "codex-home",
            claude_home=self.root / "claude-home",
            codex_desktop={"installed": False, "running": False},
        )
        team = snapshot["teams"][0]
        plans = {
            platform: sorted(
                p["alias"]
                for p in build_launch_plans(
                    [(team, m) for m in team["members"]],
                    platform=platform,
                    posix_terminal={"kind": "none"},
                    bins={"agy": "agy", "codex": "codex", "claude": "claude"},
                    codex_mode="cli",
                )
            )
            for platform in ("linux", "win32", "darwin")
        }
        online = {m["alias"]: m["online_state"] for m in team["members"]}
        detail = workbench_data.team_detail(self.state, self.team["id"])
        quota = {m["alias"]: (m["native_quota"], m["availability"]["posture"]) for m in detail["members"]}
        return {
            "recipients": sorted(Outbox(self.store).recipients()),
            "codex_collector": asked,
            "claude_targets": claude,
            "plans": plans,
            "online": online,
            "quota": quota,
        }

    def test_bindings_change_no_selection(self):
        declared = self.selections()
        self.assertEqual(declared["recipients"], [self.members["code1"]])
        self.assertEqual(declared["codex_collector"], [[self.members["code1"]]])
        self.assertEqual(declared["claude_targets"], [self.members["claude-system"]])
        for platform, aliases in declared["plans"].items():
            self.assertEqual(aliases, ["agy1", "claude-system", "code1"], platform)
        for alias in ("owl", "relay", "gpt"):
            self.assertEqual(declared["online"][alias], "manual_only")
            self.assertEqual(declared["quota"][alias], (None, "unknown"))
        with self.store.transaction() as db:
            db.execute("DELETE FROM member_model_providers")
        self.assertEqual(self.selections(), declared)
        with self.store.transaction() as db:
            db.execute("DROP TABLE member_model_providers")
        self.assertEqual(self.selections(), declared)

    def test_a_declared_family_keeps_the_manual_inbox_and_no_quota(self):
        for alias in ("owl", "relay", "gpt"):
            with self.subTest(alias=alias):
                idle = Availability(self.store).get(self.members[alias])
                self.assertEqual((idle["posture"], idle["observations"]), ("unknown", []))
        result = subprocess.run(
            [sys.executable, "-m", "native_team.cli", "--state", str(self.state), "wait",
             "--project", str(self.project), "--alias", "owl", "--timeout", "1"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Codex CLI (API key) reads its inbox manually", result.stdout + result.stderr)

    def test_an_old_style_insert_still_works_on_the_new_ledger(self):
        # Older code enrols with a positional six-value INSERT; the side table leaves members alone.
        with self.store.transaction() as db:
            db.execute(
                "INSERT INTO members VALUES(?,?,?,?,?,?)",
                (str(uuid.uuid4()), "codex", "old-code", str(self.project), str(uuid.uuid4()), 1.0),
            )
        self.assertEqual(self.rows("members"), 7)

    def test_the_workbench_reports_each_members_family(self):
        detail = workbench_data.team_detail(self.state, self.team["id"])
        families = {m["alias"]: m["model_provider"] for m in detail["members"]}
        self.assertEqual(families["owl"], {"value": "qwen", "declared": True, "default": "deepseek"})
        self.assertEqual(families["relay"], {"value": "relay", "declared": True, "default": "deepseek"})
        self.assertEqual(families["code1"], {"value": "openai", "declared": True, "default": "openai"})
        self.assertEqual(families["agy1"], {"value": "google", "declared": False, "default": "google"})
        self.assertEqual({m["alias"]: m["provider"] for m in detail["members"]}["owl"], "deepseek")
        # A client kind this code does not know (a newer ledger) has no family and no default.
        with self.store.transaction() as db:
            db.execute("UPDATE members SET provider='mistral' WHERE alias='agy1'")
        detail = workbench_data.team_detail(self.state, self.team["id"])
        stranger = next(m for m in detail["members"] if m["alias"] == "agy1")
        self.assertEqual(stranger["model_provider"], {"value": None, "declared": False, "default": None})
        json.dumps(detail)


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    """The flag in the MCP config reaches the join; a reconnect without it is refused."""

    def server(self, state, *flag):
        return StdioServerParameters(
            command=sys.executable,
            args=["-m", "native_team.cli", "--state", str(state), "mcp", "--client", "deepseek", *flag],
            env={**os.environ},
        )

    async def join(self, state, lane, thread, *flag):
        async with (
            stdio_client(self.server(state, *flag)) as (read, write),
            ClientSession(read, write) as session,
        ):
            await asyncio.wait_for(session.initialize(), timeout=10)
            result = await asyncio.wait_for(
                session.call_tool("team_join", lane, meta={"threadId": thread}), timeout=10
            )
            text = " ".join(getattr(part, "text", "") for part in result.content)
            return result.isError, (None if result.isError else json.loads(result.content[0].text)), text

    async def test_the_config_flag_binds_the_member(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            project = root / "project"
            project.mkdir()
            state = root / "state"
            migrate(Store(state))
            thread = str(uuid.uuid4())
            lane = {"alias": "owl", "project": str(project)}
            failed, body, text = await self.join(state, lane, thread, "--model-provider", "qwen")
            self.assertFalse(failed, text)
            self.assertEqual(body["model_provider"], {"value": "qwen", "declared": True, "default": "deepseek"})
            self.assertEqual(body["client"]["wake"], "manual")
            self.assertEqual(body["client"]["subscription"], "none")
            self.assertIn("manual inbox", body["notifications"])
            failed, _, text = await self.join(state, lane, thread)
            self.assertTrue(failed)
            self.assertIn("Reconnect with --model-provider qwen", text)
            failed, _, text = await self.join(state, lane, thread, "--model-provider", "qwen")
            self.assertFalse(failed, text)
            with Store(state).readonly() as db:
                rows = [tuple(r) for r in db.execute("SELECT provider, source FROM member_model_providers")]
            self.assertEqual(rows, [("qwen", "config")])


class PageTests(unittest.TestCase):
    """The page draws the declared family; quota and wake stay with the client kind."""

    @classmethod
    def setUpClass(cls):
        from native_team import workbench

        read = lambda name: (workbench.ASSETS / name).read_text(encoding="utf-8")
        cls.app, cls.stage, cls.workflow, cls.i18n = (
            read("app.js"), read("stage.js"), read("workflow.js"), read("i18n.js")
        )

    def object_keys(self, name):
        body = self.app.split(f"const {name} = {{", 1)[1].split("};", 1)[0]
        return dict(re.findall(r'(\w+): "([^"]+)"', body))

    def test_every_family_has_a_mascot_and_a_label(self):
        mascots, labels = self.object_keys("familyMascots"), self.object_keys("familyLabels")
        families = set(MODEL_PROVIDERS) - {"relay"}
        self.assertEqual(set(mascots), families)
        self.assertEqual(set(labels), families)
        shells = self.stage.split("const shells = {", 1)[1]
        for kind in set(mascots.values()):
            self.assertRegex(shells, rf"\n    {kind}: `", kind)
        # Each client's default family draws the mascot that client always had.
        defaults = {"codex": "codex", "claude": "claude", "agy": "agy", "dsh": "dsh", "deepseek": "dsh"}
        for client, kind in defaults.items():
            self.assertEqual(mascots[DEFAULT_MODEL_PROVIDER[client]], kind, client)
        relay = self.app.split("function mascotLabel(member) {", 1)[1].split("\n  }", 1)[0]
        self.assertIn('family === "relay" ? t("中转站")', relay)

    def test_quota_and_wake_never_read_the_family(self):
        quotaless = self.app.split("function quotaless(member) {", 1)[1].split("\n  }", 1)[0]
        horizon = self.app.split("function windowHorizon(", 1)[1].split("\n  }", 1)[0]
        for body in (quotaless, horizon):
            self.assertNotIn("mascot", body)
            self.assertNotIn("model_provider", body)
            self.assertNotIn("declared", body)
        self.assertIn("windowHorizon(member.provider,", self.app)
        # Undeclared members and old snapshots keep the client's mascot.
        declared = self.app.split("function declaredFamily(member) {", 1)[1].split("\n  }", 1)[0]
        self.assertIn("declared.declared !== true", declared)
        self.assertIn('String(declared.default || "").toLowerCase() ? "" : value', declared)

    def test_mascot_call_sites_use_the_member(self):
        self.assertNotRegex(self.stage, r"providerKey|providerLabel|providerAvatar")
        for text in ("${memberAvatar(member)}", "${esc(mascotLabel(member))}", "${declarationNote(member)}"):
            self.assertIn(text, self.app)
        self.assertIn("const family = declaredLabel(member) || member.provider;", self.workflow)
        for sentence in ("中转站", "Native Team 不读取这个 API 接入的额度；这里只显示成员登记的暂停或节省。", "{0} 由接入配置声明，不是模型读数；经 {1} 接入。"):
            self.assertIn(f'"{sentence}": "', self.i18n)


if __name__ == "__main__":
    unittest.main()
