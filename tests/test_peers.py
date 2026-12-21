import json
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import uuid

from native_team.peers import PeerStore
from native_team.schema import VERSION, LedgerTooNew, migrate
from native_team.store import Store, TeamError


class PeerFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.store = Store(self.root / "state")
        self.members = {}
        for provider, alias in [
            ("agy", "agy1"),
            ("agy", "agy2"),
            ("codex", "code2"),
            ("codex", "code3"),
            ("codex", "code4"),
        ]:
            self.members[alias] = self.store.join(
                provider,
                alias,
                self.root,
                str(uuid.uuid4()) if provider == "codex" else None,
            )["id"]
        self.backup = migrate(self.store)
        self.peers = PeerStore(self.store)
        self.team = self.peers.create(
            self.members["agy1"],
            "Study",
            "Solve the shared problem",
            list(self.members),
            "test-team",
        )

    def sync(self, alias):
        actor = self.members[alias]
        result = self.peers.sync(actor, self.team["id"])
        self.peers.acknowledge(
            actor, self.team["id"], result["team"]["epoch"], result["cursor"]
        )
        return result


class ActiveRecipientTests(PeerFixture):
    def setUp(self):
        super().setUp()
        self.sender = self.members["agy1"]
        self.tid = self.team["id"]
        self.sync("code2")
        self.peers.update_member(
            self.members["code2"], self.tid, "code2", 1, state="inactive"
        )

    def recipients(self, message):
        rows = self.peers.receipts(self.sender, message["team_id"], message["id"])
        return {r["alias"] for r in rows["recipients"]}

    def test_named_inactive_target_rejects_whole_list_without_spending_key(self):
        for kind in ("direct", "handoff", "milestone", "blocker"):
            args = self.sender, self.tid, kind, "Update", f"mixed-{kind}"
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(TeamError, "inactive.*code2"):
                    self.peers.message(*args, ["code3", "code2"])
                with self.assertRaisesRegex(TeamError, "inactive.*code2"):
                    self.peers.message(*args, ["code2"])
                with self.store.transaction() as db:
                    self.assertIsNone(
                        db.execute(
                            "SELECT 1 FROM peer_messages WHERE request_key=?",
                            (args[-1],),
                        ).fetchone()
                    )
                sent = self.peers.message(*args, ["code3"])
                self.assertEqual(self.recipients(sent), {"code3"})
                self.assertEqual(self.peers.message(*args, ["code3"])["id"], sent["id"])

    def test_broadcasts_skip_only_inactive_members_of_this_team_without_backfill(self):
        # New processes must also protect ledgers awaiting the additive migration.
        with self.store.transaction() as db:
            db.execute("DROP TRIGGER IF EXISTS active_peer_delivery")
        other = self.peers.create(
            self.sender, "Other", "Separate membership", ["agy1", "code2"], "other"
        )
        direct = self.peers.message(
            self.sender, other["id"], "direct", "Here", "here", ["code2"]
        )
        self.assertEqual(self.recipients(direct), {"code2"})
        for kind in ("milestone", "blocker", "user_instruction"):
            args = self.sender, self.tid, kind, "Change", f"broadcast-{kind}"
            sent = self.peers.message(*args)
            self.assertEqual(self.recipients(sent), {"agy2", "code3", "code4"})
            self.assertEqual(self.peers.message(*args)["id"], sent["id"])
        self.peers.update_member(
            self.members["code2"], self.tid, "code2", 2, state="active"
        )
        self.assertEqual(self.sync("code2")["messages"], [])
        with self.assertRaisesRegex(TeamError, "different content or recipients"):
            self.peers.message(*args)
        fresh = self.peers.message(
            self.sender, self.tid, "direct", "New", "new", ["code2"]
        )
        self.assertEqual(self.recipients(fresh), {"code2"})

    def test_exact_retry_after_deactivation_keeps_original_receipt_and_no_new_delivery(
        self,
    ):
        args = self.sender, self.tid, "direct", "Update", "old", ["code3"]
        original = self.peers.message(*args)
        self.sync("code3")
        before = self.peers.receipts(self.sender, self.tid, original["id"])
        self.peers.update_member(
            self.members["code3"], self.tid, "code3", 1, state="inactive"
        )
        self.assertEqual(self.peers.message(*args), original)
        self.assertEqual(
            self.peers.receipts(self.sender, self.tid, original["id"]), before
        )
        self.assertEqual(self.sync("code3")["messages"], [])

    def test_migration_protects_deliveries_from_already_running_clients(self):
        with self.store.transaction() as db:
            db.execute("DROP TRIGGER IF EXISTS active_peer_delivery")
        backup = migrate(self.store)
        self.assertIsNotNone(backup)
        self.assertIsNone(migrate(self.store))

        # Mirror an old client's sequential delivery inserts in a single transaction.
        def legacy_publish(kind):
            with self.store.transaction() as db:
                db.execute(
                    "INSERT INTO peer_messages(id,team_id,sender,kind,body,request_key,created)"
                    " VALUES(?,?,?,?,?,?,0)",
                    (kind, self.tid, self.sender, kind, "Body", kind),
                )
                db.executemany(
                    "INSERT INTO peer_deliveries(id,message_id,recipient) VALUES(?,?,?)",
                    [
                        (kind + name, kind, self.members[name])
                        for name in ("code3", "code2", "code4")
                    ],
                )

        for kind in ("direct", "handoff"):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "inactive"):
                legacy_publish(kind)
            with self.store.transaction() as db:
                self.assertIsNone(
                    db.execute(
                        "SELECT 1 FROM peer_messages WHERE id=?", (kind,)
                    ).fetchone()
                )
        for kind in ("task", "membership", "milestone", "blocker", "user_instruction"):
            legacy_publish(kind)
            self.assertEqual(
                self.recipients({"team_id": self.tid, "id": kind}), {"code3", "code4"}
            )


class NewerLedgerTests(PeerFixture):
    """A ledger upgraded by newer code stops older code before any read or write."""

    def setUp(self):
        super().setUp()
        self.peers.sync(self.members["code2"], self.team["id"])  # leaves unread notices
        with closing(sqlite3.connect(self.store.path)) as db:  # what a newer migrate leaves
            db.execute("ALTER TABLE events RENAME TO events_v2")
            db.execute(f"PRAGMA user_version={VERSION + 1}")

    def ledger(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            return list(db.iterdump()), db.execute("PRAGMA user_version").fetchone()[0]

    def test_an_already_open_connection_changes_nothing_and_asks_for_a_restart(self):
        from native_team.availability import Availability
        from native_team.inspection import list_teams
        from native_team.outbox import Outbox

        before = self.ledger()
        checks = {  # self.store was opened before the upgrade, like a running MCP server
            "receive": lambda: self.store.receive(self.members["code2"]),
            "status": lambda: self.store.status(self.members["agy1"]),
            "overview": lambda: self.peers.overview(self.members["agy1"]),
            "list_teams": lambda: list_teams(self.store.state),
            "recipients": lambda: Outbox(self.store).recipients(),
            "notice": lambda: Outbox(self.store).reserve_notice(self.members["code2"]),
            "availability": lambda: Availability(self.store).get(self.members["agy1"]),
        }
        for name, check in checks.items():
            with self.subTest(name), self.assertRaisesRegex(LedgerTooNew, "Restart it"):
                check()
        self.assertEqual(self.ledger(), before)

    def test_a_raw_snapshot_reader_is_refused_too(self):
        from native_team.inspection import readonly_snapshot

        with self.assertRaisesRegex(LedgerTooNew, "Restart it"):
            with readonly_snapshot(self.store.state):
                pass

    def test_a_migrate_that_wins_the_writer_lock_first_is_still_seen(self):
        path = self.store.path
        with closing(sqlite3.connect(path)) as db:
            db.execute(f"PRAGMA user_version={VERSION}")
            db.execute("ALTER TABLE events_v2 RENAME TO events")

        class Racing(Store):
            armed = False

            def connect(self):
                db = super().connect()  # passes the check at version 1
                if self.armed:
                    self.armed = False
                    with closing(sqlite3.connect(path)) as other:  # then the upgrade commits
                        other.execute(f"PRAGMA user_version={VERSION + 1}")
                return db

        racing = Racing(self.store.state)
        racing.armed = True
        with self.assertRaises(LedgerTooNew):
            with racing.transaction() as db:
                db.execute("UPDATE members SET last_seen=0")
        with closing(sqlite3.connect(path)) as db:
            self.assertNotIn(0, [r[0] for r in db.execute("SELECT last_seen FROM members")])

    def test_a_new_process_on_an_intact_newer_ledger_fails_at_startup(self):
        state = self.root / "intact"
        shutil.copytree(self.store.state, state)
        with closing(sqlite3.connect(state / "team.sqlite3")) as db:
            db.execute("ALTER TABLE events_v2 RENAME TO events")  # every old table, version 2
        with self.assertRaisesRegex(LedgerTooNew, "Restart it"):
            Store(state)  # an MCP server or monitor refuses to start, not to its first call

    def test_both_wait_modes_report_the_newer_ledger(self):
        from native_team.waiting import pending

        for mode in ("actionable", "recovery"):
            with self.subTest(mode), self.assertRaisesRegex(LedgerTooNew, "Restart it"):
                pending(self.store.path, str(self.root), "agy1", mode)

    def test_workbench_asks_for_its_own_restart(self):
        from native_team.workbench_data import SchemaError, directory

        with self.assertRaisesRegex(SchemaError, "重新启动工作台"):
            directory(self.store.state)

    def test_older_migrate_and_store_leave_tables_version_and_backups_unchanged(self):
        before = self.ledger()
        backups = set((self.store.state / "backups").iterdir())
        with self.assertRaisesRegex(LedgerTooNew, "native-team update"):
            migrate(Store(self.store.state))  # what `native-team migrate` runs
        with self.assertRaises(LedgerTooNew):
            migrate(self.store)
        self.assertEqual(self.ledger(), before)  # no `events` table recreated
        self.assertEqual(set((self.store.state / "backups").iterdir()), backups)

    def test_schema_version_changes_only_with_a_restart_plan(self):
        # Code from before 2026-12-02 reads any other version as "not migrated": no teams,
        # no team wake-ups. Additive changes keep VERSION and use has_* checks; change this
        # only together with a plan to restart every running Native Team process.
        self.assertEqual(VERSION, 1)


class Interposed:
    """A connection that runs `before` once, just before the first statement `point` matches."""

    def __init__(self, db, point, before, fired):
        self._db, self._point, self._before, self._fired = db, point, before, fired

    def _maybe(self, sql, script):
        if not self._fired and self._point(sql.lstrip(), script):
            self._fired.append(sql.lstrip()[:30])
            self._before()

    def execute(self, sql, *args):
        self._maybe(sql, False)
        return self._db.execute(sql, *args)

    def executescript(self, sql):
        self._maybe(sql, True)
        return self._db.executescript(sql)

    def __getattr__(self, name):
        return getattr(self._db, name)


def interposing(state, point, before, **options):
    """Open a Store whose connections let another writer commit at one exact point."""
    fired = []

    class Interposing(Store):
        def connect(self):
            return Interposed(super().connect(), point, before, fired)

    try:
        return Interposing(state, **options), fired
    except LedgerTooNew as error:
        error.fired = fired
        raise


def upgrade(path, *, rename=None, create=None):
    """What a newer migrate commits from another process."""
    with closing(sqlite3.connect(path, isolation_level=None)) as other:
        if rename:
            other.execute(f"ALTER TABLE {rename} RENAME TO {rename}_v2")
        if create:
            other.execute(f"CREATE TABLE {create}(x)")
        other.execute(f"PRAGMA user_version={VERSION + 1}")


def tables(path):
    with closing(sqlite3.connect(path)) as db:
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return names, db.execute("PRAGMA user_version").fetchone()[0]


class LedgerUpgradeRaceTests(PeerFixture):
    """A newer migrate that commits at any point: older code never writes after it."""

    def test_store_setup_decides_and_creates_tables_under_one_writer_lock(self):
        points = {  # (ledger, point, upgrade)
            "before WAL": ("current", lambda sql, script: sql.startswith("PRAGMA journal_mode")),
            "before the table check": ("current", lambda sql, script: sql.startswith("SELECT name FROM sqlite_master")),
            "right before the DDL": ("new", lambda sql, script: script or sql.startswith("BEGIN IMMEDIATE")),
        }
        for name, (ledger, point) in points.items():
            for allow_newer in (False, True):
                with self.subTest(name, allow_newer=allow_newer):
                    state = self.root / f"race-{len(name)}-{allow_newer}"
                    path = state / "team.sqlite3"
                    if ledger == "current":
                        shutil.copytree(self.store.state, state)
                        change = {"rename": "events"}
                    else:
                        state.mkdir()
                        change = {"create": "future"}

                    def before(path=path, change=change):
                        upgrade(path, **change)
                    if allow_newer:
                        _, fired = interposing(state, point, before, allow_newer=True)
                    else:
                        with self.assertRaises(LedgerTooNew) as raised:
                            interposing(state, point, before)
                        fired = raised.exception.fired
                    self.assertTrue(fired)
                    names, version = tables(path)
                    self.assertEqual(version, VERSION + 1)
                    self.assertNotIn("events", names)  # nothing created after the upgrade
                    if ledger == "new":
                        self.assertEqual(names, {"future"})

    def test_readers_check_the_version_inside_their_own_snapshot(self):
        from native_team.availability import Availability
        from native_team.outbox import Outbox
        from native_team.recovery import Recovery

        readers = {
            "availability": lambda store: Availability(store).get(self.members["agy1"]),
            "recovery": lambda store: Recovery(store).reconcile(),
            "recipients": lambda store: Outbox(store).recipients(),
            "notice": lambda store: Outbox(store).reserve_notice(self.members["code2"]),
            "watch_work": lambda store: store.watch_work(self.members["code2"]),
        }
        path = self.store.path
        for name, read in readers.items():
            with self.subTest(name):
                with closing(sqlite3.connect(path, isolation_level=None)) as db:
                    db.execute(f"PRAGMA user_version={VERSION}")
                store, fired = interposing(
                    self.store.state, lambda sql, script: sql == "BEGIN", lambda: upgrade(path)
                )
                with self.assertRaisesRegex(LedgerTooNew, "Restart it"):
                    read(store)  # the upgrade lands between connect() and the snapshot
                self.assertTrue(fired)

    def test_a_reader_finishes_on_its_pre_upgrade_snapshot(self):
        with self.store.readonly() as db:
            upgrade(self.store.path, rename="events")
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], VERSION)
            self.assertIsNotNone(
                db.execute("SELECT 1 FROM sqlite_master WHERE name='events'").fetchone()
            )
        self.assertEqual(tables(self.store.path)[1], VERSION + 1)


class FlatTeamTests(PeerFixture):
    def test_linked_checkout_reservations_and_private_project_pin(self):
        import subprocess
        from native_team.checkouts import identify
        from native_team.inspection import list_teams
        from native_team.peer_tasks import PeerTasks
        from native_team.waiting import wait
        from native_team.workbench_data import team_detail

        main, linked = self.root / "repo", self.root / "linked"

        def git(*args):
            subprocess.run(["git", *map(str, args)], check=True, capture_output=True)

        git("init", "-b", "main", main)
        git(
            "-C",
            main,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-m",
            "fixture",
        )
        git("-C", main, "worktree", "add", "-b", "review", linked)
        self.assertEqual(identify(linked), (main, "review"))
        fake = self.root / "fake"
        fake.mkdir()
        (fake / ".git").write_bytes((linked / ".git").read_bytes())
        self.assertEqual(identify(fake)[0], fake)
        a, b, c = [
            self.store.join("agy", name, path)["id"]
            for name, path in [("a", main), ("b", linked), ("c", linked)]
        ]
        team = self.peers.create(a, "Linked", "Evidence", ["a", "b", "c"], "linked")[
            "id"
        ]
        self.assertEqual(list_teams(self.store.state, linked)[0]["name"], "Linked")
        self.assertTrue(wait(self.store.state, linked, "b", timeout=1)["ready"])
        self.peers.update_member(a, team, "a", 1, paths=["src"])
        second = self.peers.update_member(b, team, "b", 1, paths=["src"])
        self.assertEqual(second["merge_warnings"][0]["alias"], "a")
        with self.assertRaisesRegex(TeamError, "overlap"):
            self.peers.update_member(c, team, "c", 1, paths=["src"])

        def sync(actor):
            page = self.peers.sync(actor, team)
            self.peers.acknowledge(actor, team, page["team"]["epoch"], page["cursor"])

        sync(a)
        tasks = PeerTasks(self.peers)
        tasks.create(a, team, "b", "a", "Implement", "Review", "one", ["src"])
        sync(b)
        self.assertEqual(
            tasks.take(b, team)["merge_warnings"][0]["checkout"], str(main)
        )
        with self.assertRaisesRegex(TeamError, "changing checkout"):
            self.store.join("agy", "b", main)
        self.assertTrue(
            next(
                m
                for m in team_detail(self.store.state, team)["members"]
                if m["alias"] == "a"
            )["merge_warnings"]
        )
        # A pre-upgrade client changes owner/state without knowing the checkout tables.
        with self.store.transaction() as db:
            task_id = db.execute(
                "SELECT id FROM peer_tasks WHERE team_id=?", (team,)
            ).fetchone()[0]
            db.execute("UPDATE peer_tasks SET state='blocked' WHERE id=?", (task_id,))
            self.assertIsNotNone(
                db.execute(
                    "SELECT 1 FROM task_checkouts WHERE task_id=?", (task_id,)
                ).fetchone()
            )
            db.execute(
                "UPDATE peer_tasks SET state='ready',owner=? WHERE id=?", (c, task_id)
            )
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM task_checkouts WHERE task_id=?", (task_id,)
                ).fetchone()
            )
            db.execute("DELETE FROM member_checkouts WHERE member_id=?", (c,))
            db.execute("UPDATE peer_tasks SET state='working' WHERE id=?", (task_id,))
            db.execute(
                "UPDATE peer_members SET state='inactive' WHERE member_id=? AND team_id=?",
                (c, team),
            )
        with self.assertRaisesRegex(TeamError, "overlap"):
            self.peers.update_member(a, team, "a", 2, paths=["src", "other"])
        self.peers.update_member(a, team, "a", 2, state="inactive")
        historical = next(
            m
            for m in team_detail(self.store.state, team)["members"]
            if m["alias"] == "a"
        )
        self.assertEqual(historical["merge_warnings"], [])
        pin = self.store.state / "claude-pathology-project"
        try:
            pin.symlink_to(main, target_is_directory=True)
        except OSError:
            return  # Pin-specific platform privilege is covered separately by test_claude.
        for alias in ("claude-pathology", "claude-art"):
            with self.assertRaises(TeamError):
                self.store.join("claude", alias, linked, str(uuid.uuid4()))

    def test_case_and_unicode_aliases_cannot_reserve_the_same_portable_write_scope(
        self,
    ):
        self.peers.update_member(
            self.members["code2"], self.team["id"], "code2", 1, paths=["Art/Café"]
        )
        for system in ("darwin", "win32"):
            with (
                self.subTest(system=system),
                patch("native_team.peers.sys.platform", system),
            ):
                with self.assertRaisesRegex(TeamError, "overlap"):
                    self.peers.update_member(
                        self.members["agy2"],
                        self.team["id"],
                        "agy2",
                        1,
                        paths=["art/CAFE\u0301/sprites"],
                    )

    def test_opt_in_history_includes_older_teams_and_respects_membership(self):
        owner, peer = self.members["agy1"], self.members["code2"]
        closed = []
        for i in range(33):
            team = self.peers.create(
                owner, f"Past {i}", "Finished", ["agy1", "code2"], f"past-{i}"
            )
            self.peers.set_state(
                owner, team["id"], team["revision"], "done", "Completed", "Checked"
            )
            closed.append(team["id"])
        view = self.peers.overview(peer)
        self.assertEqual([t["id"] for t in view["teams"]], [self.team["id"]])
        self.assertEqual(view["closed_team_count"], len(closed))
        self.assertEqual(set(view["pending_closed_team_ids"]), set(closed))
        full = self.peers.overview(peer, include_closed=True)
        self.assertEqual({t["id"] for t in full["teams"]}, {self.team["id"], *closed})
        other = self.peers.overview(self.members["code3"], include_closed=True)
        self.assertEqual([t["id"] for t in other["teams"]], [self.team["id"]])
        self.assertEqual(other["closed_team_count"], 0)

    def test_compact_overview_keeps_closed_lifecycle_discoverable_until_ack(self):
        own, peer = self.members["agy1"], self.members["code2"]
        self.sync("agy1")
        self.sync("code2")
        closed = self.peers.set_state(
            own, self.team["id"], 1, "done", "Test complete", "Verified"
        )
        before = self.peers.overview(peer)
        self.assertEqual(before["teams"], [])
        self.assertEqual(before["closed_team_count"], 1)
        self.assertEqual(before["pending_closed_team_ids"], [closed["id"]])
        pg = self.peers.sync(peer, closed["id"])
        self.assertEqual(pg["action"], "done")
        self.assertEqual(pg["messages"][-1]["kind"], "lifecycle")
        self.assertEqual(
            self.peers.overview(peer)["pending_closed_team_ids"], [closed["id"]]
        )
        self.peers.acknowledge(peer, closed["id"], pg["team"]["epoch"], pg["cursor"])
        self.assertFalse(self.peers.overview(peer).get("pending_closed_team_ids"))
        self.assertEqual(
            [t["id"] for t in self.peers.overview(peer, include_closed=True)["teams"]],
            [closed["id"]],
        )

    def test_completed_history_does_not_exhaust_a_continuing_team(self):
        with self.store.transaction() as db:
            db.executemany(
                "INSERT INTO peer_messages(id,team_id,sender,kind,body,request_key,created) VALUES(?,?,?,?,?,?,?)",
                [
                    (
                        f"old-{i}",
                        self.team["id"],
                        self.members["agy1"],
                        "milestone",
                        "Historical finished milestone",
                        f"old-{i}",
                        i,
                    )
                    for i in range(2000)
                ],
            )
        message = self.peers.message(
            self.members["agy1"],
            self.team["id"],
            "direct",
            "Continue the workstream",
            "new-after-history",
            ["code2"],
        )
        self.assertEqual(message["body"], "Continue the workstream")

    def test_resume_rechecks_write_scopes_claimed_by_another_team(self):
        self.peers.update_member(
            self.members["code2"], self.team["id"], "code2", 1, paths=["src"]
        )
        snapshot = self.peers.sync(self.members["agy1"], self.team["id"])
        paused = self.peers.set_state(
            self.members["agy1"],
            self.team["id"],
            snapshot["team"]["revision"],
            "paused",
            "User pauses this team",
        )
        other = self.peers.create(
            self.members["agy2"],
            "Other",
            "Work while paused",
            ["agy2", "code3"],
            "paused-other",
        )
        self.peers.update_member(
            self.members["code3"], other["id"], "code3", 1, paths=["src"]
        )
        with self.assertRaises(TeamError):
            self.peers.set_state(
                self.members["agy1"],
                self.team["id"],
                paused["revision"],
                "active",
                "User resumes",
            )

    def test_user_steering_reaches_all_peers_affected_by_new_epoch(self):
        with self.assertRaises(TeamError):
            self.peers.message(
                self.members["agy1"],
                self.team["id"],
                "user_instruction",
                "New shared scope",
                "steering",
                ["code2"],
            )
        msg = self.peers.message(
            self.members["agy1"],
            self.team["id"],
            "user_instruction",
            "New shared scope",
            "steering",
        )
        self.assertEqual(
            len(
                self.peers.receipts(self.members["agy1"], self.team["id"], msg["id"])[
                    "recipients"
                ]
            ),
            4,
        )

    def test_one_codex_conversation_cannot_enroll_as_two_peer_reviewers(self):
        with self.store.transaction() as db:
            native_id = db.execute(
                "SELECT native_id FROM members WHERE id=?", (self.members["code2"],)
            ).fetchone()[0]
        with self.assertRaises(TeamError):
            self.store.join("codex", "another-alias", self.root, native_id)

    def test_partial_ack_does_not_complete_a_new_epoch(self):
        for alias in self.members:
            self.sync(alias)
        self.peers.message(
            self.members["agy1"],
            self.team["id"],
            "direct",
            "Earlier detail",
            "early",
            ["code2"],
        )
        self.peers.update_member(
            self.members["agy1"], self.team["id"], "agy1", 1, lane="Research"
        )
        actor = self.members["code2"]
        page = self.peers.sync(actor, self.team["id"], limit=1)
        self.assertTrue(page["more"])
        self.peers.acknowledge(
            actor, self.team["id"], page["team"]["epoch"], page["cursor"]
        )
        with self.store.transaction() as db:
            with self.assertRaises(TeamError):
                self.peers.member(db, actor, self.team["id"], synced=True)
        self.sync("code2")
        with self.store.transaction() as db:
            self.peers.member(db, actor, self.team["id"], synced=True)

    def test_direct_messages_require_explicit_distinct_other_peers(self):
        for recipients in (None, [], "code2", ["agy1"], ["code2", "code2"]):
            with self.subTest(recipients=recipients), self.assertRaises(TeamError):
                self.peers.message(
                    self.members["agy1"],
                    self.team["id"],
                    "direct",
                    "Scoped",
                    "invalid",
                    recipients,
                )

    def test_noop_membership_and_acknowledged_history_do_not_create_work(self):
        for alias in self.members:
            self.sync(alias)
        before = self.peers.sync(self.members["agy1"], self.team["id"])
        member = self.peers.update_member(
            self.members["agy1"], self.team["id"], "agy1", 1
        )
        self.assertEqual(member["revision"], 1)
        after = self.peers.sync(self.members["agy1"], self.team["id"])
        self.assertEqual(before["team"]["epoch"], after["team"]["epoch"])
        self.assertEqual(
            self.peers.sync(self.members["code2"], self.team["id"], after=0)["action"],
            "idle",
        )

    def test_migration_is_additive_backed_up_and_rerunnable(self):
        with (
            closing(sqlite3.connect(self.backup)) as before,
            closing(self.store.connect()) as after,
        ):
            for table in ("members", "work", "assignments", "notices", "events"):
                self.assertEqual(
                    before.execute(f"PRAGMA table_info({table})").fetchall(),
                    [tuple(r) for r in after.execute(f"PRAGMA table_info({table})")],
                )
                self.assertEqual(
                    before.execute(f"SELECT * FROM {table}").fetchall(),
                    [tuple(r) for r in after.execute(f"SELECT * FROM {table}")],
                )
        self.assertIsNone(migrate(self.store))
        if os.name == "nt":
            import win32security

            # Compare the entire access policy to a new file in the same private
            # directory. An effective ACE need not carry the inherited marker.
            def file_dacl(path):
                info = win32security.DACL_SECURITY_INFORMATION
                descriptor = win32security.GetNamedSecurityInfo(
                    str(path), win32security.SE_FILE_OBJECT, info
                )
                acl = descriptor.GetSecurityDescriptorDacl()
                self.assertIsNotNone(acl)
                self.assertGreater(acl.GetAceCount(), 0)
                return (
                    win32security.ConvertSecurityDescriptorToStringSecurityDescriptor(
                        descriptor, win32security.SDDL_REVISION_1, info
                    )
                )

            reference = self.backup.with_suffix(".acl-reference")
            reference.touch(exist_ok=False)
            self.assertEqual(file_dacl(self.backup), file_dacl(reference))
        else:
            self.assertEqual(self.backup.stat().st_mode & 0o777, 0o600)

    def test_any_provider_can_create_a_team_and_write_only_its_own_board(self):
        second = self.peers.create(
            self.members["code2"],
            "Second",
            "Another scoped effort",
            ["agy1", "code2"],
            "second",
        )
        self.assertNotEqual(self.team["id"], second["id"])
        self.peers.board(
            self.members["agy1"], self.team["id"], 0, "Research", "Share findings"
        )
        self.peers.board(
            self.members["code2"],
            self.team["id"],
            0,
            "Implementation",
            "Verify behavior",
        )
        result = self.sync("code2")
        self.assertEqual(
            {b["member_id"]: b["current"] for b in result["board"]},
            {self.members["agy1"]: "Research", self.members["code2"]: "Implementation"},
        )
        with self.assertRaises(TeamError):
            self.peers.board(
                self.members["agy1"], self.team["id"], 0, "Stale", "Overwrite"
            )

    def test_direct_message_and_broadcast_receipts_are_distinct_from_ack(self):
        for alias in self.members:
            self.sync(alias)
        direct = self.peers.message(
            self.members["agy2"],
            self.team["id"],
            "direct",
            "Please check this interface",
            "direct",
            ["code3"],
        )
        self.assertEqual(
            direct["id"],
            self.peers.message(
                self.members["agy2"],
                self.team["id"],
                "direct",
                "Please check this interface",
                "direct",
                ["code3"],
            )["id"],
        )
        self.assertEqual(
            self.peers.sync(self.members["code2"], self.team["id"])["messages"], []
        )
        result = self.peers.sync(self.members["code3"], self.team["id"])
        self.assertEqual([m["id"] for m in result["messages"]], [direct["id"]])
        self.assertIsNotNone(result["messages"][0]["received_at"])
        self.assertIsNone(result["messages"][0]["acked_at"])
        self.peers.acknowledge(
            self.members["code3"],
            self.team["id"],
            result["team"]["epoch"],
            result["cursor"],
        )
        self.assertEqual(
            self.peers.sync(self.members["code3"], self.team["id"])["messages"], []
        )
        self.peers.message(
            self.members["code3"],
            self.team["id"],
            "milestone",
            "Interface verified",
            "milestone",
        )
        self.assertEqual(
            len(self.peers.sync(self.members["agy2"], self.team["id"])["messages"]), 1
        )

    def test_inactive_keeps_context_and_cross_peer_changes_require_user_instruction(
        self,
    ):
        self.sync("code2")
        with self.assertRaises(TeamError):
            self.peers.update_member(
                self.members["agy1"], self.team["id"], "code2", 1, state="inactive"
            )
        self.peers.message(
            self.members["agy2"],
            self.team["id"],
            "direct",
            "Earlier",
            "before",
            ["code2"],
        )
        changed = self.peers.update_member(
            self.members["agy1"],
            self.team["id"],
            "code2",
            1,
            state="inactive",
            user_instruction="User asked to pause code2",
        )
        self.peers.message(
            self.members["agy2"],
            self.team["id"],
            "milestone",
            "While inactive",
            "while-inactive",
        )
        inactive = self.peers.sync(self.members["code2"], self.team["id"])
        self.assertEqual(inactive["action"], "inactive")
        self.assertTrue(inactive["sync_required"])
        self.assertEqual([m["body"] for m in inactive["messages"]], ["Earlier"])
        self.peers.update_member(
            self.members["code2"],
            self.team["id"],
            "code2",
            changed["revision"],
            state="active",
        )
        self.assertEqual(
            [m["body"] for m in self.sync("code2")["messages"]], ["Earlier"]
        )
        self.assertTrue(
            self.peers.sync(self.members["agy2"], self.team["id"])["sync_required"]
        )

    def test_write_scopes_reject_escape_overlap_and_stale_changes(self):
        self.peers.update_member(
            self.members["code2"], self.team["id"], "code2", 1, paths=["src/core"]
        )
        for paths in (["../outside"], ["src"], ["src/core/sub"]):
            with self.assertRaises(TeamError):
                self.peers.update_member(
                    self.members["agy2"], self.team["id"], "agy2", 1, paths=paths
                )
        changed = self.peers.update_member(
            self.members["agy2"], self.team["id"], "agy2", 1, paths=["docs"]
        )
        self.assertEqual(json.loads(changed["paths"]), ["docs"])
        with self.assertRaises(TeamError):
            self.peers.update_member(
                self.members["agy2"], self.team["id"], "agy2", 1, paths=[]
            )

    def test_overlapping_writers_cannot_hide_in_another_team_of_same_project(self):
        self.peers.update_member(
            self.members["code2"], self.team["id"], "code2", 1, paths=["src"]
        )
        other = self.peers.create(
            self.members["agy2"],
            "Other team",
            "Separate workstream",
            ["agy2", "code3"],
            "other-team",
        )
        with self.assertRaises(TeamError):
            self.peers.update_member(
                self.members["code3"], other["id"], "code3", 1, paths=["src/module"]
            )

    def test_bounded_sync_cannot_skip_unread_messages_or_confuse_epoch_with_cursor(
        self,
    ):
        for alias in self.members:
            self.sync(alias)
        for i in range(5):
            self.peers.message(
                self.members["agy1"],
                self.team["id"],
                "direct",
                f"Detail {i}",
                f"message-{i}",
                ["code2"],
            )
        actor = self.members["code2"]
        with self.assertRaises(TeamError):
            self.peers.sync(actor, self.team["id"], after=999)
        page = self.peers.sync(actor, self.team["id"], limit=2)
        self.assertEqual(len(page["messages"]), 2)
        self.assertTrue(page["more"])
        with self.assertRaises(TeamError):
            self.peers.acknowledge(
                actor, self.team["id"], page["cursor"], page["cursor"]
            )
        self.peers.acknowledge(
            actor, self.team["id"], page["team"]["epoch"], page["cursor"]
        )
        next_page = self.peers.sync(actor, self.team["id"], limit=2)
        self.assertTrue(all(m["seq"] > page["cursor"] for m in next_page["messages"]))

    def test_unselected_and_cross_project_conversations_cannot_read_or_receive(self):
        outsider = self.store.join("agy", "outsider", self.root)["id"]
        other_project = self.root / "other"
        other_project.mkdir()
        remote = self.store.join("agy", "remote", other_project)["id"]
        for actor in (outsider, remote):
            with self.assertRaises(TeamError):
                self.peers.sync(actor, self.team["id"])
        with self.assertRaises(TeamError):
            self.peers.message(
                self.members["agy1"],
                self.team["id"],
                "direct",
                "Scope violation",
                "outside",
                ["outsider"],
            )

    def test_since_last_ack_digest_covers_board_task_decision_member_and_bounds_lines(
        self,
    ):
        import time
        from native_team.availability import Availability
        from native_team.peer_decisions import PeerDecisions
        from native_team.peer_tasks import PeerTasks

        tasks = PeerTasks(self.peers)
        decisions = PeerDecisions(self.peers)
        availability = Availability(self.store)
        for alias in self.members:
            self.sync(alias)

        baseline = self.peers.sync(self.members["code2"], self.team["id"])
        self.assertEqual(
            set(baseline.keys()),
            {
                "team",
                "decisions",
                "members",
                "board",
                "tasks",
                "messages",
                "cursor",
                "more",
                "sync_required",
                "action",
            },
        )
        self.assertNotIn("since_last_ack", baseline)

        self.peers.board(
            self.members["agy1"],
            self.team["id"],
            0,
            "Audit digest\nsecond line ignored",
            "Share summary",
        )
        self.peers.update_member(
            self.members["agy2"],
            self.team["id"],
            "agy2",
            1,
            lane="Review lane",
            paths=["docs"],
        )
        self.sync("agy1")
        created = tasks.create(
            self.members["agy1"],
            self.team["id"],
            "code3",
            "agy2",
            "Scoped work",
            "Tests pass",
            "digest-task",
        )
        self.sync("code3")
        tasks.take(self.members["code3"], self.team["id"])
        self.sync("agy1")
        prop = decisions.propose(
            self.members["agy1"],
            self.team["id"],
            "Digest contract",
            "Keep existing sync keys intact",
            ["agy1", "code3"],
            "digest-decision",
        )
        decisions.respond(
            self.members["agy1"], prop["id"], 1, "agree", "Matches boundary"
        )
        self.sync("code3")
        decisions.respond(
            self.members["code3"], prop["id"], 2, "agree", "Verified"
        )
        availability.set(
            self.members["code4"],
            0,
            "cooldown",
            "Short break",
            resume_after=time.time() + 600,
        )

        synced = self.peers.sync(self.members["code2"], self.team["id"])
        digest = synced["since_last_ack"]
        self.assertTrue(any("board agy1 r1: Audit digest" in line for line in digest))
        self.assertTrue(
            any(f"task {created['id'][:8]}" in line and "claimed" in line for line in digest)
        )
        self.assertTrue(
            any(
                f"decision {prop['id'][:8]} agreed" in line and "Digest contract" in line
                for line in digest
            )
        )
        self.assertTrue(
            any(
                "member agy2 r2: paths 0→1 ([docs]), lane='Review lane'" in line
                for line in digest
            )
        )
        self.assertTrue(
            any("availability code4: cooldown/cooldown" in line for line in digest)
        )

        # Acknowledge all pending deliveries for code2; subsequent sync has no new changes.
        while True:
            page = self.peers.sync(self.members["code2"], self.team["id"])
            self.peers.acknowledge(
                self.members["code2"],
                self.team["id"],
                page["team"]["epoch"],
                page["cursor"],
            )
            if not page["more"]:
                break
        quiet = self.peers.sync(self.members["code2"], self.team["id"])
        self.assertNotIn("since_last_ack", quiet)

        # Generate >10 changes after latest acked_at and verify hard 10-line cap.
        rev = 1
        for idx in range(12):
            updated_member = self.peers.update_member(
                self.members["agy1"],
                self.team["id"],
                "agy1",
                rev,
                lane=f"Step {idx}",
            )
            rev = updated_member["revision"]
        bounded = self.peers.sync(self.members["code2"], self.team["id"])[
            "since_last_ack"
        ]
        self.assertEqual(len(bounded), 10)
        self.assertTrue(bounded[0].startswith("... (+"))
        self.assertIn("Step 11", bounded[-1])

    def test_since_last_ack_handles_monitor_refreshes_board_only_acks_races_self_edits_and_fallback(
        self,
    ):
        import time
        from native_team.availability import Availability, _save_availability
        from native_team.peer_decisions import PeerDecisions
        from native_team.peer_tasks import PeerTasks
        from native_team.quota_store import RECORDER

        tasks = PeerTasks(self.peers)
        decisions = PeerDecisions(self.peers)
        availability = Availability(self.store)
        for alias in self.members:
            self.sync(alias)

        # 1. Monitor availability refreshes (recorded_by == RECORDER) give no digest.
        with self.store.transaction() as db:
            _save_availability(
                db,
                self.members["agy2"],
                0,
                "ready",
                "Routine monitor refresh",
                None,
                time.time() + 1,
                RECORDER,
            )
        self.assertNotIn(
            "since_last_ack",
            self.peers.sync(self.members["code2"], self.team["id"]),
        )

        # 2. Board-only change (0 new messages) is listed once and NOT repeated after sync + ack.
        self.peers.board(
            self.members["agy1"], self.team["id"], 0, "Board-only note", "Next"
        )
        seen = self.peers.sync(self.members["code2"], self.team["id"])
        self.assertEqual(seen["messages"], [])
        self.assertEqual(seen["since_last_ack"], ["board agy1 r1: Board-only note"])
        self.peers.acknowledge(
            self.members["code2"],
            self.team["id"],
            seen["team"]["epoch"],
            seen["cursor"],
        )
        self.assertNotIn(
            "since_last_ack",
            self.peers.sync(self.members["code2"], self.team["id"]),
        )

        # 3. A change made BETWEEN a member's sync and its ack IS listed on the next sync.
        first_read = self.peers.sync(self.members["code2"], self.team["id"])
        self.peers.board(
            self.members["agy1"],
            self.team["id"],
            1,
            "Concurrent board edit between sync and ack",
            "Next",
        )
        self.peers.acknowledge(
            self.members["code2"],
            self.team["id"],
            first_read["team"]["epoch"],
            first_read["cursor"],
        )
        next_read = self.peers.sync(self.members["code2"], self.team["id"])
        self.assertEqual(
            next_read["since_last_ack"],
            ["board agy1 r2: Concurrent board edit between sync and ack"],
        )
        self.peers.acknowledge(
            self.members["code2"],
            self.team["id"],
            next_read["team"]["epoch"],
            next_read["cursor"],
        )
        self.assertNotIn(
            "since_last_ack",
            self.peers.sync(self.members["code2"], self.team["id"]),
        )

        # 4. A member's own board update, member edit, availability, proposal/vote, and task report
        # do NOT appear in its own digest (checked immediately BEFORE ack, while peers DO see them).
        self.sync("agy1")
        own_task = tasks.create(
            self.members["agy1"],
            self.team["id"],
            "code2",
            "agy2",
            "Self task",
            "Check",
            "self-filter-task",
        )
        self.sync("code2")

        self.peers.board(
            self.members["code2"], self.team["id"], 0, "My own board", "My next"
        )
        self.assertNotIn(
            "since_last_ack",
            self.peers.sync(self.members["code2"], self.team["id"]),
        )

        self.peers.update_member(
            self.members["code2"],
            self.team["id"],
            "code2",
            1,
            lane="My own lane",
            paths=["src"],
        )
        self.assertNotIn(
            "since_last_ack",
            self.peers.sync(self.members["code2"], self.team["id"]),
        )

        availability.set(self.members["code2"], 0, "ready", "My own note")
        self.assertNotIn(
            "since_last_ack",
            self.peers.sync(self.members["code2"], self.team["id"]),
        )

        self.sync("code2")
        claimed = tasks.take(self.members["code2"], self.team["id"])
        tasks.report(
            self.members["code2"],
            own_task["id"],
            claimed["revision"],
            "My result",
            "My evidence",
        )
        own_prop = decisions.propose(
            self.members["code2"],
            self.team["id"],
            "My own proposal",
            "Details",
            ["code2", "agy1"],
            "self-prop",
        )
        decisions.respond(
            self.members["code2"], own_prop["id"], 1, "agree", "Own vote"
        )
        own_sync = self.peers.sync(self.members["code2"], self.team["id"])
        self.assertNotIn("since_last_ack", own_sync)
        peer_digest = self.peers.sync(self.members["agy2"], self.team["id"])[
            "since_last_ack"
        ]
        self.assertTrue(any("board code2 r1: My own board" in l for l in peer_digest))
        self.assertTrue(any("member code2 r2:" in l for l in peer_digest))
        self.assertTrue(any("by code2" in l and "review" in l for l in peer_digest))

        # 5. Crafted lane strings (or unexpected formatting errors) never break a teammate's sync.
        from unittest.mock import patch

        for alias in self.members:
            self.sync(alias)
        agy1_rev = next(
            m["revision"]
            for m in self.peers.sync(self.members["agy1"], self.team["id"])["members"]
            if m["alias"] == "agy1"
        )
        for idx, crafted_lane in enumerate(
            (
                "x; write scopes={[1]: 2}. Reason: y",
                "x; write scopes=" + "[" * 400,
            )
        ):
            updated_agy1 = self.peers.update_member(
                self.members["agy1"],
                self.team["id"],
                "agy1",
                agy1_rev,
                lane=crafted_lane,
            )
            agy1_rev = updated_agy1["revision"]
            teammate_sync = self.peers.sync(self.members["code2"], self.team["id"])
            self.assertTrue(
                any(
                    line.startswith(f"member agy1 r{agy1_rev}:")
                    for line in teammate_sync["since_last_ack"]
                )
            )
            self.peers.acknowledge(
                self.members["code2"],
                self.team["id"],
                teammate_sync["team"]["epoch"],
                teammate_sync["cursor"],
            )

        updated_agy1 = self.peers.update_member(
            self.members["agy1"],
            self.team["id"],
            "agy1",
            agy1_rev,
            lane="Fallback guard check",
        )
        with patch(
            "native_team.peers._format_member_change",
            side_effect=RuntimeError("unexpected format error"),
        ):
            guarded_sync = self.peers.sync(self.members["code2"], self.team["id"])
        self.assertTrue(
            any("Member agy1:" in line for line in guarded_sync["since_last_ack"])
        )
        self.peers.acknowledge(
            self.members["code2"],
            self.team["id"],
            guarded_sync["team"]["epoch"],
            guarded_sync["cursor"],
        )

        # 6. A ledger without peer_sync_marks still syncs and acks via delivery fallback.
        for alias in self.members:
            self.sync(alias)
        with closing(self.store.connect()) as db:
            db.execute("DROP TABLE peer_sync_marks")
        self.peers.board(
            self.members["agy1"], self.team["id"], 2, "Fallback board update", "Next"
        )
        self.peers.update_member(
            self.members["code3"],
            self.team["id"],
            "code3",
            1,
            lane="Own fallback member update",
        )
        self.peers.message(
            self.members["agy1"],
            self.team["id"],
            "direct",
            "Fallback ping",
            "fallback-ping",
            ["code3"],
        )
        fallback = self.peers.sync(self.members["code3"], self.team["id"])
        self.assertEqual(fallback["since_last_ack"], ["board agy1 r3: Fallback board update"])
        self.peers.acknowledge(
            self.members["code3"],
            self.team["id"],
            fallback["team"]["epoch"],
            fallback["cursor"],
        )
        self.assertNotIn(
            "since_last_ack",
            self.peers.sync(self.members["code3"], self.team["id"]),
        )
        self.assertIsNotNone(migrate(self.store))

    def test_stale_scope_flags_idle_24h_paths_without_weakening_conflict_enforcement(
        self,
    ):
        from native_team.peer_tasks import PeerTasks

        tasks = PeerTasks(self.peers)
        for alias in self.members:
            self.sync(alias)

        updated = self.peers.update_member(
            self.members["code2"], self.team["id"], "code2", 1, paths=["src"]
        )
        fresh = self.peers.sync(self.members["agy1"], self.team["id"])
        by_alias = {m["alias"]: m for m in fresh["members"]}
        self.assertNotIn("stale_scope", by_alias["code2"])
        self.assertNotIn("stale_scope", fresh)

        # Backdate the path-declaration message past 24h; updating lane alone keeps paths age >24h.
        with self.store.transaction() as db:
            db.execute(
                "UPDATE peer_messages SET created = created - 90000 WHERE team_id=? AND request_key=?",
                (self.team["id"], f"member:{self.members['code2']}:{updated['revision']}"),
            )
        self.peers.update_member(
            self.members["code2"],
            self.team["id"],
            "code2",
            updated["revision"],
            lane="Idle lane change without touching paths",
        )

        aged = self.peers.sync(self.members["agy1"], self.team["id"])
        by_alias = {m["alias"]: m for m in aged["members"]}
        self.assertTrue(by_alias["code2"].get("stale_scope"))
        self.assertNotIn("stale_scope", by_alias["agy1"])
        self.assertEqual([item["alias"] for item in aged["stale_scope"]], ["code2"])
        self.assertEqual(aged["stale_scope"][0]["paths"], ["src"])

        # Conflict enforcement in checkouts.conflicts() remains unchanged.
        with self.assertRaises(TeamError):
            self.peers.update_member(
                self.members["agy2"], self.team["id"], "agy2", 1, paths=["src/sub"]
            )

        # While code2 owns ANY open task (ready, working, review, or blocked), stale_scope is NOT flagged.
        self.sync("agy1")
        created_task = tasks.create(
            self.members["agy1"],
            self.team["id"],
            "code2",
            "agy2",
            "Active write",
            "Verified",
            "active-scope-task",
            ["src/app.py"],
        )
        # ready state -> not stale
        ready_sync = self.peers.sync(self.members["agy1"], self.team["id"])
        self.assertNotIn("stale_scope", ready_sync)

        # working state -> not stale
        self.sync("code2")
        claimed = tasks.take(self.members["code2"], self.team["id"])
        working_sync = self.peers.sync(self.members["agy1"], self.team["id"])
        by_alias = {m["alias"]: m for m in working_sync["members"]}
        self.assertNotIn("stale_scope", by_alias["code2"])
        self.assertNotIn("stale_scope", working_sync)

        # review state (owner waiting for reviewer; may need scope on revise!) -> not stale
        submitted = tasks.report(
            self.members["code2"],
            created_task["id"],
            claimed["revision"],
            "Ready for review",
            "Unit tests pass",
        )
        review_sync = self.peers.sync(self.members["agy1"], self.team["id"])
        by_alias = {m["alias"]: m for m in review_sync["members"]}
        self.assertNotIn("stale_scope", by_alias["code2"])
        self.assertNotIn("stale_scope", review_sync)

        # Once accepted (no open tasks remaining) with paths still >24h old -> flagged stale again!
        self.sync("agy2")
        tasks.review(
            self.members["agy2"],
            created_task["id"],
            submitted["revision"],
            "accept",
            "Looks good",
        )
        post_accept = self.peers.sync(self.members["agy1"], self.team["id"])
        by_alias = {m["alias"]: m for m in post_accept["members"]}
        self.assertTrue(by_alias["code2"].get("stale_scope"))
        self.assertEqual(post_accept["stale_scope"][0]["path_count"], 1)

        many_paths = self.peers.update_member(
            self.members["code3"],
            self.team["id"],
            "code3",
            1,
            paths=["docs/a.md", "docs/b.md", "docs/c.md", "docs/d.md", "docs/e.md"],
        )
        with self.store.transaction() as db:
            db.execute(
                "UPDATE peer_messages SET created = created - 90000 WHERE team_id=? AND request_key=?",
                (self.team["id"], f"member:{self.members['code3']}:{many_paths['revision']}"),
            )
        capped = self.peers.sync(self.members["agy1"], self.team["id"])
        code3_hint = next(h for h in capped["stale_scope"] if h["alias"] == "code3")
        self.assertEqual(len(code3_hint["paths"]), 3)
        self.assertEqual(code3_hint["path_count"], 5)
