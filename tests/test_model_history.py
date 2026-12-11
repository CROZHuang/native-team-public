from contextlib import closing
import os
from unittest.mock import patch
import tempfile
import time
from pathlib import Path
import unittest
import uuid

from native_team.claude_quota import capture as capture_claude
from native_team.peers import PeerStore
from native_team.quota_capture import atomic_json, capture_agy
from native_team.quota_native import capture_directory
from native_team.quota_collector import QuotaCollector, set_enabled
from native_team.quota_store import MODEL_SPANS_KEPT, model_switches
from native_team.schema import has_model_history, migrate
from native_team.store import Store
from native_team.workbench_data import team_detail
from test_quota_store import QuotaFixture


def all_switches(store):
    """Every member's switches as (previous, model, first reading of the new model)."""
    with closing(store.connect()) as db:
        rows = db.execute("SELECT * FROM native_model_spans ORDER BY member_id,id").fetchall()
    by_member = {}
    for row in rows:
        by_member.setdefault(row["member_id"], []).append(row)
    return sorted(
        ((s["previous"], s["model"], s["at"]) for spans in by_member.values() for s in model_switches(spans)),
        key=lambda item: item[2],
    )


class ModelHistoryTests(QuotaFixture):
    """Model switches come only from a session's own client, dated by its own callback."""

    def reading(self, alias, model, at, *, session=None, first_hand=True, received=None, source=None):
        """One reading whose quota part never changes: only the model and its time move."""
        provider = "agy" if alias.startswith("agy") else "codex"
        window = {
            "bucket": "gemini-five-hour" if provider == "agy" else "codex/primary",
            "remaining": 70,
            "resets_at": 99999,
            "disabled": False,
        }
        if provider == "codex":
            window.update(group="codex", model="")
        metadata = {
            "provider": provider,
            "source": "agy native statusline"
            if provider == "agy"
            else "Codex native account/rateLimits/read",
            "account_key": "a" * 64,
            "windows": [window],
        }
        received = at if received is None else received
        return self.quota.ingest(
            self.members[alias],
            source or alias + ":" + (session or "s1"),
            alias + ":" + (session or "s1"),
            session or "s1",
            model,
            metadata,
            100,  # the quota windows' own time stays put
            received,
            now=received,
            model_at=at if first_hand else None,
        )

    def stretches(self, alias):
        with closing(self.store.connect()) as db:
            return db.execute(
                "SELECT * FROM native_model_spans WHERE member_id=? ORDER BY id",
                (self.members[alias],),
            ).fetchall()

    def changes(self, alias):
        """Each switch: the old model with its first and last reading, the new one and its first."""
        rows = self.stretches(alias)
        first = {row["id"]: row["first_at"] for row in rows}
        before = {after["id"]: before["id"] for before, after in zip(rows, rows[1:])}
        return [
            (s["previous"], first[before[s["id"]]], s["since"], s["model"], s["at"])
            for s in model_switches(rows)
        ]

    def seen(self, alias):
        """The newest stretch: conversation, model, first and last reading."""
        rows = self.stretches(alias)
        row = rows[-1] if rows else None
        return (row["session_key"], row["model"], row["first_at"], row["last_at"]) if row else None

    def current(self, alias):
        with closing(self.store.connect()) as db:
            return db.execute(
                "SELECT model FROM native_quota_sources WHERE member_id=?", (self.members[alias],)
            ).fetchone()[0]

    def test_a_switch_in_one_conversation_keeps_the_evidence_for_the_model_before(self):
        self.reading("agy1", "Gemini 4 Carbon (High)", 200)
        self.reading("agy1", "Gemini 4 Carbon (High)", 260)
        self.reading("agy1", "Claude Opus 5.5 (High)", 300)
        self.assertEqual(
            self.changes("agy1"),
            [("Gemini 4 Carbon (High)", 200, 260, "Claude Opus 5.5 (High)", 300)],
        )
        self.assertEqual(self.seen("agy1"), ("s1", "Claude Opus 5.5 (High)", 300, 300))

    def test_back_and_forth_is_two_switches_and_a_repeated_reading_adds_none(self):
        for at, model in [(200, "A"), (300, "B"), (400, "A"), (400, "A"), (450, "A")]:
            self.reading("code2", model, at)
        self.assertEqual(
            self.changes("code2"), [("A", 200, 200, "B", 300), ("B", 300, 300, "A", 400)]
        )
        self.assertEqual(self.seen("code2"), ("s1", "A", 400, 450))

    def test_a_late_reading_neither_switches_nor_rewrites_the_current_model(self):
        self.reading("agy1", "A", 100)
        self.reading("agy1", "B", 300)
        # Reported at 200, delivered after the 300 one: it passes the quota checks.
        self.reading("agy1", "A", 200, received=350)
        self.assertEqual(self.current("agy1"), "B")
        self.reading("agy1", "B", 400)  # the same view painted again
        self.assertEqual(self.changes("agy1"), [("A", 100, 100, "B", 300)])
        self.assertEqual(self.seen("agy1"), ("s1", "B", 300, 400))

    def test_a_new_conversation_starts_over_without_a_switch(self):
        self.reading("agy1", "A", 200, session="s1")
        self.reading("agy1", "B", 300, session="s2")
        self.assertEqual(self.changes("agy1"), [])
        self.assertEqual(self.seen("agy1"), ("s2", "B", 300, 300))
        # A late reading of the old conversation does not take the baseline back.
        self.reading("agy1", "A", 250, session="s1", received=400)
        self.assertEqual(self.seen("agy1"), ("s2", "B", 300, 300))

    def test_a_late_reading_of_an_earlier_conversation_adds_nothing(self):
        self.reading("agy1", "A", 200, session="s1", source="runtime")
        self.reading("agy1", "", 300, session="s2", source="runtime")  # rebound, not named yet
        self.reading("agy1", "C", 250, session="s1", source="runtime")  # delivered after s2's
        self.assertEqual([(r["session_key"], r["model"]) for r in self.stretches("agy1")], [("s1", "A")])

    def test_a_new_conversation_on_the_same_model_then_a_switch_in_it(self):
        self.reading("code2", "A", 200, session="s1")
        self.reading("code2", "A", 300, session="s2")  # starts on the default model again
        self.reading("code2", "B", 400, session="s2")
        self.assertEqual(self.changes("code2"), [("A", 300, 300, "B", 400)])

    def test_readings_that_are_not_first_hand_never_touch_the_history(self):
        # A shared or standalone reading arrives before the session's own.
        self.reading("agy1", "X", 150, first_hand=False)
        self.assertIsNone(self.seen("agy1"))
        self.reading("agy1", "A", 200)  # the first genuine reading: no switch
        self.assertEqual(self.changes("agy1"), [])
        self.reading("agy1", "X", 250, first_hand=False)
        self.assertEqual((self.current("agy1"), self.seen("agy1")), ("A", ("s1", "A", 200, 200)))
        self.reading("agy1", "B", 300)
        self.assertEqual(self.changes("agy1"), [("A", 200, 200, "B", 300)])

    def test_unnamed_models_and_unusable_times_are_not_readings(self):
        self.reading("agy1", "A", 200)
        for model, at in [("", 300), ("   ", 310), ("B", float("nan")), ("B", float("inf"))]:
            self.reading("agy1", model, at, received=320)
        self.reading("agy1", "B", 400, received=330)  # reported in the future of its delivery
        self.assertEqual(self.changes("agy1"), [])
        self.assertEqual(self.seen("agy1"), ("s1", "A", 200, 200))

    def test_only_the_newest_switches_stay(self):
        for step in range(MODEL_SPANS_KEPT + 6):
            self.reading("code2", "AB"[step % 2], 1000 + step)
        self.assertEqual(len(self.stretches("code2")), MODEL_SPANS_KEPT)
        kept = self.changes("code2")
        self.assertEqual(len(kept), MODEL_SPANS_KEPT - 1)
        self.assertEqual(kept[0][4], 1007)  # the six oldest stretches are gone
        self.assertEqual(kept[-1][4], 1000 + MODEL_SPANS_KEPT + 5)

    def test_an_older_ledger_records_nothing_until_migrate_adds_the_tables(self):
        with closing(self.store.connect()) as db:
            db.execute("DROP TABLE native_model_spans")
            db.commit()
            self.assertFalse(has_model_history(db))
        self.reading("agy1", "A", 200)
        self.reading("agy1", "B", 300)
        self.assertEqual(self.current("agy1"), "B")  # quota readings carry on as before
        detail = team_detail(self.store.state, self.team["id"])
        self.assertEqual([e for e in detail["workflow"]["events"] if e["target_type"] == "model"], [])
        self.assertEqual(detail["workflow"]["model_spans"], {})
        self.assertIsNotNone(migrate(self.store))  # verified backup, then the tables
        self.assertIsNone(migrate(self.store))  # already current
        self.reading("agy1", "C", 400)
        self.reading("agy1", "D", 500)
        self.assertEqual(self.changes("agy1"), [("C", 400, 400, "D", 500)])

    def set_times(self, team, created, **messages):
        with closing(self.store.connect()) as db:
            db.execute("UPDATE peer_teams SET created=? WHERE id=?", (created, team))
            for pattern, at in messages.items():
                db.execute(
                    "UPDATE peer_messages SET created=? WHERE team_id=? AND request_key LIKE ?",
                    (at, team, pattern.replace("_", ":")),
                )
            db.commit()

    def test_a_new_conversation_keeps_the_last_stretch_of_the_old_one(self):
        self.set_times(self.team["id"], 100)
        self.reading("agy1", "A", 110, session="s1")
        self.reading("agy1", "B", 120, session="s1")
        self.reading("agy1", "B", 125, session="s1")
        self.reading("agy1", "C", 140, session="s2")  # a new connection and conversation
        workflow = team_detail(self.store.state, self.team["id"])["workflow"]
        switches = [(e["previous"], e["model"], e["at"]) for e in workflow["events"] if e["target_type"] == "model"]
        self.assertEqual(switches, [("A", "B", 120)])  # nothing from B to C
        self.assertEqual(
            workflow["model_spans"]["agy1"],
            [
                {"model": "A", "from": 110, "to": 110},
                {"model": "B", "from": 120, "to": 125},  # closed at its last reading
                {"model": "C", "from": 140, "to": None},
            ],
        )

    def test_an_unnamed_reading_keeps_the_trusted_model_and_the_card_shows_it(self):
        self.reading("agy1", "A", 200)
        self.reading("agy1", "", 300)
        self.reading("agy1", "X", 310, first_hand=False)
        self.assertEqual(self.current("agy1"), "A")
        member = next(
            m for m in team_detail(self.store.state, self.team["id"])["members"] if m["alias"] == "agy1"
        )
        self.assertEqual((member["native_quota"]["model"], member["native_quota"]["model_at"]), ("A", 200))

    def test_a_shared_reading_alone_never_names_a_model_on_the_card(self):
        self.reading("agy2", "Other session's model", 200, first_hand=False)
        member = next(
            m for m in team_detail(self.store.state, self.team["id"])["members"] if m["alias"] == "agy2"
        )
        self.assertEqual(member["native_quota"]["model"], "")

    def test_switches_after_a_team_closed_or_while_inactive_stay_out_of_it(self):
        team = self.team["id"]
        # code2 also works in a second team that stays active.
        other = self.peers.create(self.members["agy1"], "Other", "Continue", ["agy1", "code2"], "other-team")
        self.peers.update_member(
            self.members["agy1"], team, "code3", 1, state="inactive", user_instruction="User pauses code3"
        )
        with closing(self.store.connect()) as db:
            revision = db.execute("SELECT revision FROM peer_teams WHERE id=?", (team,)).fetchone()[0]
        self.peers.set_state(self.members["agy1"], team, revision, "done", "User closes the team", "Done")
        self.set_times(team, 1000, **{f"member_{self.members['code3']}_%": 2000, "lifecycle_%": 3000})
        self.set_times(other["id"], 1000)
        for alias in ("code2", "code3"):
            self.reading(alias, "A", 1500)
            self.reading(alias, "B", 2500)  # code3 is inactive in the first team by then
            self.reading(alias, "C", 3500)  # the first team is closed by then
        closed = team_detail(self.store.state, team)["workflow"]
        self.assertEqual(
            [(e["member"], e["model"], e["at"]) for e in closed["events"] if e["target_type"] == "model"],
            [("code2", "B", 2500)],
        )
        self.assertEqual(
            closed["model_spans"]["code2"],
            [{"model": "A", "from": 1500, "to": 1500}, {"model": "B", "from": 2500, "to": 2500}],
        )
        self.assertEqual(closed["model_spans"]["code3"], [{"model": "A", "from": 1500, "to": 1500}])
        active = team_detail(self.store.state, other["id"])["workflow"]
        self.assertEqual(
            [(e["member"], e["model"], e["at"]) for e in active["events"] if e["target_type"] == "model"],
            [("code2", "B", 2500), ("code2", "C", 3500)],
        )

    def test_a_member_back_from_inactive_shows_no_switch_from_its_time_away(self):
        team = self.team["id"]
        other = self.peers.create(self.members["agy1"], "Other", "Continue", ["agy1", "code2"], "other-team")
        self.peers.update_member(
            self.members["agy1"], team, "code2", 1, state="inactive", user_instruction="User pauses code2"
        )
        self.peers.update_member(
            self.members["agy1"], team, "code2", 2, state="active", user_instruction="User resumes code2"
        )
        self.set_times(
            team, 100, **{f"member_{self.members['code2']}_2": 200, f"member_{self.members['code2']}_3": 300}
        )
        self.set_times(other["id"], 100)
        self.reading("code2", "A", 150)
        self.reading("code2", "Outside", 250)  # reported only while inactive in the first team
        self.reading("code2", "C", 310)
        self.reading("code2", "D", 400)  # a genuine switch after coming back
        back = team_detail(self.store.state, team)["workflow"]
        self.assertEqual(
            [(e["previous"], e["model"], e["since"], e["at"]) for e in back["events"] if e["target_type"] == "model"],
            [("C", "D", 310, 400)],
        )
        self.assertEqual(
            back["model_spans"]["code2"],
            [
                {"model": "A", "from": 150, "to": 150},
                {"model": "C", "from": 310, "to": 310},
                {"model": "D", "from": 400, "to": None},
            ],
        )
        stayed = team_detail(self.store.state, other["id"])["workflow"]  # active there throughout
        self.assertEqual(
            [(e["previous"], e["model"]) for e in stayed["events"] if e["target_type"] == "model"],
            [("A", "Outside"), ("Outside", "C"), ("C", "D")],
        )

    def test_the_workbench_shows_switches_only_within_each_members_time_in_the_team(self):
        team = self.team["id"]
        self.members["agy-late"] = self.store.join("agy", "agy-late", self.root, None)["id"]
        self.peers.update_member(
            self.members["agy1"], team, "agy-late", 0, lane="Late lane", state="active",
            user_instruction="User adds late",
        )
        outsider = self.store.join("codex", "outsider", self.root, str(uuid.uuid4()))["id"]
        self.members["outsider"] = outsider
        with closing(self.store.connect()) as db:
            db.execute("UPDATE peer_teams SET created=1000 WHERE id=?", (team,))
            db.execute(
                "UPDATE peer_messages SET created=2000 WHERE team_id=? AND kind='membership'"
                " AND request_key LIKE ?",
                (team, f"member:{self.members['agy-late']}:%"),
            )
            db.commit()
        for alias in ("code2", "agy-late", "outsider"):
            self.reading(alias, "A", 500)  # before the team was created
            self.reading(alias, "B", 1500)  # before late's join, after the team's creation
            self.reading(alias, "C", 2500)
            self.reading(alias, "D", 2600)  # a switch everyone in the team made while in it
        workflow = team_detail(self.store.state, team)["workflow"]
        switches = [
            (e["member"], e["previous"], e["model"], e["since"], e["at"])
            for e in workflow["events"]
            if e["target_type"] == "model"
        ]
        # A switch needs both readings inside the member's time in the team: neither A→B
        # nor late's B→C is this team's, though late's arrival on C is.
        self.assertEqual(
            switches,
            [("code2", "B", "C", 1500, 2500), ("code2", "C", "D", 2500, 2600), ("agy-late", "C", "D", 2500, 2600)],
        )
        spans = workflow["model_spans"]
        self.assertNotIn("outsider", spans)
        # Evidence is cut to each member's time in the team; the current model is open-ended.
        self.assertEqual(
            spans["code2"],
            [
                {"model": "B", "from": 1500, "to": 1500},
                {"model": "C", "from": 2500, "to": 2500},
                {"model": "D", "from": 2600, "to": None},
            ],
        )
        self.assertEqual(
            spans["agy-late"],
            [{"model": "C", "from": 2500, "to": 2500}, {"model": "D", "from": 2600, "to": None}],
        )
        self.assertTrue(all("session" not in str(key) for e in workflow["events"] for key in e))


@unittest.skipUnless(os.name == "posix", "the agy capture files are checked against the POSIX owner")
class AgyModelHistoryTests(QuotaFixture):
    """Through the agy status-line capture and the collector, as the monitor runs them."""

    def test_switches_carry_the_callback_time_and_a_collector_restart_adds_none(self):
        start = time.time() - 1000
        set_enabled(self.store.state, True)
        target = {"connection": "verified-native-mcp", "member_id": self.members["agy1"]}
        atomic_json(
            capture_directory(self.store.state) / "runtimes.json",
            {"enabled": True, "updated": start, "runtimes": {"native-process": target}},
        )

        def collect():
            with patch(
                "native_team.quota_collector.publish_runtimes",
                return_value={"native-process": target},
            ):
                QuotaCollector(self.store).collect_agy()  # a new collector: as after a restart

        for offset, model in [(0, "Gemini 4 Carbon (High)"), (30, "Claude Opus 5.5 (High)"), (60, "Gemini 4 Carbon (High)")]:
            # The same quota every time: only the model changes.
            payload = {
                "conversation_id": "native-test-session",
                "model": {"id": model},
                "quota": {"gemini-five-hour": {"remaining_fraction": 0.5, "reset_time": "2030-01-01T00:00:00Z"}},
            }
            capture_agy(payload, self.store.state, runtime="native-process", now=start + offset)
            collect()
        collect()
        self.assertEqual(
            all_switches(self.store),
            [
                ("Gemini 4 Carbon (High)", "Claude Opus 5.5 (High)", start + 30),
                ("Claude Opus 5.5 (High)", "Gemini 4 Carbon (High)", start + 60),
            ],
        )


    def formed_at(self, at):
        with closing(self.store.connect()) as db:
            db.execute("UPDATE peer_teams SET created=? WHERE id=?", (at, self.team["id"]))
            db.commit()

    def test_a_rebound_conversation_shows_no_model_until_it_names_one(self):
        start = time.time() - 1000
        self.formed_at(start)
        set_enabled(self.store.state, True)

        def capture(runtime, session, model, offset):
            # The runtime list holds only running processes: the old one is gone after a rebind.
            runtimes = {runtime: {"connection": "verified-" + runtime, "member_id": self.members["agy1"]}}
            atomic_json(
                capture_directory(self.store.state) / "runtimes.json",
                {"enabled": True, "updated": start, "runtimes": runtimes},
            )
            payload = {
                "conversation_id": session,
                "quota": {"gemini-five-hour": {"remaining_fraction": 0.5, "reset_time": "2030-01-01T00:00:00Z"}},
            }
            if model:
                payload["model"] = {"id": model}
            capture_agy(payload, self.store.state, runtime=runtime, now=start + offset)
            with patch("native_team.quota_collector.publish_runtimes", return_value=runtimes):
                QuotaCollector(self.store).collect_agy()  # a new collector each time: as after a restart

        def seat():
            detail = team_detail(self.store.state, self.team["id"])
            member = next(m for m in detail["members"] if m["alias"] == "agy1")
            return member["native_quota"]["model"], detail["workflow"]["model_spans"].get("agy1")

        capture("runtime-1", "session-1", "Gem A", 10)
        capture("runtime-1", "session-1", "", 15)  # unnamed, same conversation: keeps its name
        self.assertEqual(seat(), ("Gem A", [{"model": "Gem A", "from": start + 10, "to": None}]))
        capture("runtime-2", "session-2", "", 20)  # a new conversation that names no model yet
        closed = [{"model": "Gem A", "from": start + 10, "to": start + 10}]
        self.assertEqual(seat(), ("", closed))
        capture("runtime-2", "session-2", "", 25)
        self.assertEqual(seat(), ("", closed))
        capture("runtime-2", "session-2", "Gem B", 30)
        self.assertEqual(
            seat(), ("Gem B", closed + [{"model": "Gem B", "from": start + 30, "to": None}])
        )
        self.assertEqual(all_switches(self.store), [])  # two conversations: no switch

    def test_a_conversation_that_is_no_longer_verified_shows_no_model(self):
        start = time.time() - 1000
        self.formed_at(start)
        set_enabled(self.store.state, True)
        target = {"connection": "verified-native-mcp", "member_id": self.members["agy1"]}
        atomic_json(
            capture_directory(self.store.state) / "runtimes.json",
            {"enabled": True, "updated": start, "runtimes": {"native-process": target}},
        )
        for session, offset in (("session-1", 10), ("session-2", 20)):
            payload = {
                "conversation_id": session,
                "model": {"id": "Gem A"},
                "quota": {"gemini-five-hour": {"remaining_fraction": 0.5, "reset_time": "2030-01-01T00:00:00Z"}},
            }
            capture_agy(payload, self.store.state, runtime="native-process", now=start + offset)
            with patch("native_team.quota_collector.publish_runtimes", return_value={"native-process": target}):
                QuotaCollector(self.store).collect_agy()
        with closing(self.store.connect()) as db:
            association = db.execute(
                "SELECT association FROM native_quota_sources WHERE member_id=?", (self.members["agy1"],)
            ).fetchone()[0]
        self.assertEqual(association, "conversation_changed")
        detail = team_detail(self.store.state, self.team["id"])
        member = next(m for m in detail["members"] if m["alias"] == "agy1")
        self.assertEqual(member["native_quota"]["model"], "")
        self.assertEqual(
            detail["workflow"]["model_spans"]["agy1"], [{"model": "Gem A", "from": start + 10, "to": start + 10}]
        )


class CodexModelHistoryTests(QuotaFixture):
    """Through the Codex collection, which reads each enrolled thread's own record."""

    def test_a_switch_is_dated_by_the_read_that_first_saw_it(self):
        set_enabled(self.store.state, True)
        member = self.members["code2"]

        class Client:
            def __init__(self, model):
                self.model = model

            def read(self, members, key):
                window = {"bucket": "codex/primary", "group": "codex", "model": "", "remaining": 70,
                          "resets_at": time.time() + 86400, "disabled": False}
                metadata = {"provider": "codex", "source": "Codex native account/rateLimits/read",
                            "account_key": "c" * 64, "ordinary_allowed": True, "windows": [window]}
                return metadata, [{"member_id": member, "model": self.model, "session_key": "s1"}]

        times = []
        for model in ("gpt-6.2", "gpt-6.2", "gpt-6.2-astra", "gpt-6.2-astra"):
            before = time.time()
            QuotaCollector(
                self.store, socket_path=self.root / "absent.sock", client_factory=lambda _, m=model: Client(m)
            ).collect_codex()
            times.append((before, time.time()))
        rows = all_switches(self.store)
        self.assertEqual([(r[0], r[1]) for r in rows], [("gpt-6.2", "gpt-6.2-astra")])
        self.assertTrue(times[2][0] <= rows[0][2] <= times[2][1])


@unittest.skipUnless(os.name == "posix", "the Claude status-line capture runs on POSIX")
class ClaudeModelHistoryTests(unittest.TestCase):
    """Through the real status-line capture and collector, as the monitor runs them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / "state"
        self.store = Store(self.state)
        migrate(self.store)
        set_enabled(self.state, True)
        self.session = str(uuid.uuid4())
        self.actor = self.store.join("claude", "claude-rules", self.home, self.session)["id"]

    def callback(self, model, at, collector, *, session=None, used=20):
        payload = {
            "session_id": session or self.session,
            "model": {"id": model},
            # The same quota on every callback: only the model changes.
            "rate_limits": {
                "five_hour": {"used_percentage": used, "resets_at": int(time.time()) + 86400},
                "seven_day": {"used_percentage": 50, "resets_at": int(time.time()) + 86400},
            },
        }
        capture_claude(payload, self.state, now=at)
        collector.collect_claude()

    def rows(self):
        changes = all_switches(self.store)
        with closing(self.store.connect()) as db:
            quota_time = db.execute(
                "SELECT observed_at FROM native_quota_sources WHERE member_id=?", (self.actor,)
            ).fetchone()[0]
        return changes, quota_time

    def test_switches_carry_the_callback_time_and_a_collector_restart_adds_none(self):
        start = int(time.time()) - 1000
        collector = QuotaCollector(self.store)
        self.callback("claude-fable-5-2", start, collector)
        self.callback("claude-opus-5-5", start + 30, collector)
        self.callback("claude-fable-5-2", start + 60, collector)
        changes, quota_time = self.rows()
        self.assertEqual(
            changes,
            [
                ("claude-fable-5-2", "claude-opus-5-5", start + 30),
                ("claude-opus-5-5", "claude-fable-5-2", start + 60),
            ],
        )
        self.assertEqual(quota_time, start)  # the quota reading itself never moved
        QuotaCollector(self.store).collect_claude()  # the monitor restarts and reads again
        self.assertEqual(self.rows()[0], changes)


    def share_machine_account(self):
        directory = capture_directory(self.state)
        atomic_json(directory / "claude-shared-account.json", {"scope": "machine"})
        os.chmod(directory / "claude-shared-account.json", 0o600)
        partner = self.store.join("agy", "friend", self.home)["id"]
        return PeerStore(self.store).create(partner, "Team", "Share", ["friend", "claude-rules"], "team")

    def test_an_own_reading_delivered_after_a_newer_shared_one_still_counts(self):
        self.share_machine_account()
        standalone, start = str(uuid.uuid4()), int(time.time()) - 1000
        collector = QuotaCollector(self.store)
        self.callback("claude-opus-5-5", start + 10, collector)
        self.callback("claude-standalone-x", start + 30, collector, session=standalone, used=30)
        self.callback("claude-fable-5-2", start + 20, collector)  # delivered late
        with closing(self.store.connect()) as db:
            held = db.execute(
                "SELECT received_at FROM native_quota_sources WHERE member_id=?", (self.actor,)
            ).fetchone()[0]
        self.assertEqual(held, start + 30)  # its quota part was older, so the shared one stays
        self.callback("claude-opus-5-5", start + 40, collector)
        self.assertEqual(
            self.rows()[0],
            [
                ("claude-opus-5-5", "claude-fable-5-2", start + 20),
                ("claude-fable-5-2", "claude-opus-5-5", start + 40),
            ],
        )

    def test_a_fresh_member_with_only_another_sessions_readings_names_no_model(self):
        team = self.share_machine_account()
        start = int(time.time()) - 1000
        collector = QuotaCollector(self.store)
        self.callback("other-x", start, collector, session=str(uuid.uuid4()))

        def card():
            detail = team_detail(self.state, team["id"])
            member = next(m for m in detail["members"] if m["alias"] == "claude-rules")
            return member["native_quota"]["model"], detail["workflow"]["model_spans"]

        self.assertEqual(card(), ("", {}))
        self.callback("claude-opus-5-5", start + 20, collector)
        self.assertEqual(card()[0], "claude-opus-5-5")

    def test_a_standalone_sessions_model_never_starts_or_changes_the_history(self):
        # Another, unenrolled Claude session on this machine shares the account readings.
        directory = capture_directory(self.state)
        atomic_json(directory / "claude-shared-account.json", {"scope": "machine"})
        os.chmod(directory / "claude-shared-account.json", 0o600)
        partner = self.store.join("agy", "friend", self.home)["id"]
        PeerStore(self.store).create(partner, "Team", "Share", ["friend", "claude-rules"], "team")
        standalone, start = str(uuid.uuid4()), int(time.time()) - 1000
        collector = QuotaCollector(self.store)
        self.callback("claude-standalone-x", start, collector, session=standalone, used=30)
        with closing(self.store.connect()) as db:
            row = db.execute(
                "SELECT model FROM native_quota_sources WHERE member_id=?", (self.actor,)
            ).fetchone()
            self.assertIsNotNone(row)  # the shared reading reached the enrolled member
            self.assertEqual(db.execute("SELECT count(*) FROM native_model_spans").fetchone()[0], 0)
        self.callback("claude-opus-5-5", start + 20, collector)  # the first genuine reading
        self.callback("claude-standalone-x", start + 40, collector, session=standalone, used=40)
        with closing(self.store.connect()) as db:
            self.assertEqual(
                db.execute(
                    "SELECT model FROM native_quota_sources WHERE member_id=?", (self.actor,)
                ).fetchone()[0],
                "claude-opus-5-5",
            )
        self.callback("claude-fable-5-2", start + 60, collector)
        self.assertEqual(
            self.rows()[0], [("claude-opus-5-5", "claude-fable-5-2", start + 60)]
        )


if __name__ == "__main__":
    unittest.main()
