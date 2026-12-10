import json
import re
import time
from contextlib import closing

from native_team.availability import Availability, read_availability
from native_team.outbox import Outbox
from native_team.peer_tasks import PeerTasks
from native_team.quota_store import (
    FRESH_SECONDS,
    HOLD_GRACE_SECONDS,
    QuotaStore,
    native_member_view,
)
from native_team.recovery import RESET_GRACE
from native_team.schema import VERSION, migrate
from native_team.store import TeamError
from native_team.waiting import pending
from test_peers import PeerFixture


class QuotaFixture(PeerFixture):
    def setUp(self):
        super().setUp()
        self.quota = QuotaStore(self.store)
        for alias in self.members:
            self.sync(alias)

    def ingest(
        self,
        alias,
        remaining,
        *,
        now=100,
        reset=200,
        account="a",
        model="Gemini 4 Neon",
        session=None,
        connection=None,
        ordinary=None,
        windows=None,
        received=None,
    ):
        provider = "agy" if alias.startswith("agy") else "codex"
        window = {
            "bucket": "gemini-five-hour" if provider == "agy" else "codex/primary",
            "remaining": remaining,
            "resets_at": reset,
            "disabled": False,
        }
        if provider == "codex":
            window.update(group="codex", model="")
        metadata = {
            "provider": provider,
            "source": "agy native statusline"
            if provider == "agy"
            else "Codex native account/rateLimits/read",
            "account_key": account * 64 if account else None,
            "windows": [window] if windows is None else windows,
        }
        if provider == "codex":
            metadata["ordinary_allowed"] = ordinary
        return self.quota.ingest(
            self.members[alias],
            alias,
            connection or alias,
            session or alias,
            model,
            metadata,
            now,
            now if received is None else received,
            now=now if received is None else received,
        )

    def notices(self):
        with closing(self.store.connect()) as db:
            return db.execute(
                "SELECT * FROM peer_messages WHERE kind='quota'"
            ).fetchall()

    def view(self, alias, now):
        with closing(self.store.connect()) as db:
            return native_member_view(db, self.members[alias], now=now)


class AutomaticQuotaTests(QuotaFixture):
    def test_idle_member_shows_the_freshest_same_account_reading(self):
        self.ingest("agy1", 70, now=100, reset=900)
        self.ingest("agy2", 60, now=390, reset=900)
        idle = self.view("agy1", 400)  # own reading is 300 s old: stale
        window = idle["windows"][0]
        self.assertEqual((window["remaining"], window["stale"], window["shared_from"]), (60, False, "agy2"))
        self.assertEqual(window["observed_at"], 390)
        self.assertFalse(idle["stale"])
        self.assertTrue(idle["shared_account"])
        active = self.view("agy2", 400)
        self.assertNotIn("shared_from", active["windows"][0])  # a fresh own reading wins
        self.assertNotIn("account_key", idle)

    def test_no_sharing_across_accounts_unverified_or_when_everyone_is_stale(self):
        self.ingest("agy1", 70, now=100, reset=900)
        self.ingest("agy2", 60, now=390, reset=900, account="b")
        self.assertTrue(self.view("agy1", 400)["windows"][0]["stale"])  # another account
        self.ingest("agy2", 60, now=110, reset=900)
        both = self.view("agy1", 450)  # same account, but both readings are old
        self.assertTrue(both["windows"][0]["stale"])
        self.assertNotIn("shared_from", both["windows"][0])
        self.ingest("agy1", 70, now=100, reset=900, account=None)
        self.ingest("agy2", 60, now=390, reset=900, account=None)
        self.assertTrue(self.view("agy1", 400)["windows"][0]["stale"])  # no account identity

    def test_borrowed_window_never_keeps_its_own_stale_fields(self):
        own = {"bucket": "gemini-five-hour", "remaining": 70, "amount": 5, "resets_at": 900, "disabled": False}
        peer = {"bucket": "gemini-five-hour", "remaining": 60, "resets_at": 950, "disabled": False}
        self.ingest("agy1", 70, now=100, windows=[own])
        self.ingest("agy2", 60, now=390, windows=[peer])
        window = self.view("agy1", 400)["windows"][0]
        self.assertEqual((window["remaining"], window["resets_at"], window["shared_from"]), (60, 950, "agy2"))
        self.assertNotIn("amount", window)

    def test_a_disabled_peer_window_is_never_borrowed(self):
        self.ingest("agy1", 70, now=100, reset=900)
        disabled = {"bucket": "gemini-five-hour", "remaining": 60, "resets_at": 900, "disabled": True}
        self.ingest("agy2", 60, now=390, windows=[disabled])
        self.assertTrue(self.view("agy1", 400)["windows"][0]["stale"])

    def test_codex_members_share_their_verified_account_reading(self):
        self.ingest("code2", 40, now=100, reset=900, ordinary=True)
        self.ingest("code3", 35, now=395, reset=900, ordinary=True)
        window = self.view("code2", 420)["windows"][0]
        self.assertEqual((window["remaining"], window["shared_from"], window["stale"]), (35, "code3", False))

    def test_zero_without_model_report_holds_owner_and_notifies_other_peers_once(self):
        tasks = PeerTasks(self.peers)
        task = tasks.create(
            self.members["code2"],
            self.team["id"],
            "agy1",
            "code3",
            "Work",
            "Evidence",
            "zero-work",
        )
        self.sync("agy1")
        self.ingest("agy1", 0)
        self.quota.reconcile(now=100)
        self.assertTrue(Availability(self.store).get(self.members["agy1"])["held"])
        self.assertEqual(pending(self.store.path, str(self.root), "agy1"), [])
        self.assertIsNotNone(Outbox(self.store).reserve_notice(self.members["code2"]))
        self.assertEqual(len(self.notices()), 1)
        self.assertIn("不是模型报告", self.notices()[0]["body"])
        self.quota.reconcile(now=101)
        self.assertEqual(len(self.notices()), 1)
        with closing(self.store.connect()) as db:
            current = db.execute(
                "SELECT state,owner FROM peer_tasks WHERE id=?", (task["id"],)
            ).fetchone()
            self.assertEqual(tuple(current), ("ready", self.members["agy1"]))
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM peer_deliveries d JOIN peer_messages m ON m.id=d.message_id WHERE m.kind='quota' AND d.acked_at IS NOT NULL"
                ).fetchone()[0],
                0,
            )
        self.sync("agy1")
        with self.assertRaisesRegex(TeamError, "quota"):
            tasks.take(self.members["agy1"], self.team["id"])

    def test_clock_expiry_and_stale_positive_cannot_unlock_but_native_recovery_can(
        self,
    ):
        self.ingest("agy1", 0)
        self.quota.reconcile(now=100)
        self.quota.reconcile(now=201)
        self.quota.reconcile(now=500)
        held = Availability(self.store).get(self.members["agy1"])
        self.assertTrue(held["held"])
        self.assertIsNone(held["resume_after"])
        self.ingest("agy1", 80, now=501, reset=700)
        self.quota.reconcile(now=501)
        self.assertFalse(Availability(self.store).get(self.members["agy1"])["held"])
        self.assertEqual(len(self.notices()), 2)

    def test_shared_account_model_bucket_propagates_without_mixing_other_accounts(self):
        self.ingest("agy1", 0)
        self.ingest("agy2", 90, now=99)
        self.quota.reconcile(now=100)
        self.assertTrue(Availability(self.store).get(self.members["agy2"])["held"])
        self.assertEqual(len(self.notices()), 1)
        self.assertIn("agy1, agy2", self.notices()[0]["body"])
        self.ingest("agy1", 80, now=101, reset=400)
        self.quota.reconcile(now=101)
        self.assertFalse(Availability(self.store).get(self.members["agy2"])["held"])
        self.ingest("agy2", 80, now=102, account="b")
        self.ingest("agy1", 0, now=103)
        self.quota.reconcile(now=103)
        self.assertFalse(Availability(self.store).get(self.members["agy2"])["held"])

    def test_unknown_model_is_not_blocked_by_an_unrelated_bucket(self):
        self.ingest("agy1", 0, model="Another Model")
        self.quota.reconcile(now=100)
        value = Availability(self.store).get(self.members["agy1"])
        self.assertFalse(value["held"])
        self.assertEqual(value["posture"], "unknown")
        self.assertEqual(len(self.notices()), 0)

    def test_unidentified_account_can_recover_its_own_verified_source_only(self):
        self.ingest("agy1", 0, account=None)
        self.ingest("agy2", 80, account=None)
        self.quota.reconcile(now=100)
        self.assertTrue(Availability(self.store).get(self.members["agy1"])["held"])
        self.assertFalse(Availability(self.store).get(self.members["agy2"])["held"])
        self.ingest("agy1", 80, account=None, now=101)
        self.quota.reconcile(now=101)
        self.assertFalse(Availability(self.store).get(self.members["agy1"])["held"])

    def test_manual_hold_is_not_cleared_and_codex_requires_native_permission(self):
        service = Availability(self.store)
        service.set(self.members["code2"], 0, "cooldown", "User holds work")
        self.ingest("code2", 90, ordinary=True)
        self.quota.reconcile(now=100)
        self.assertTrue(service.get(self.members["code2"])["held"])
        self.assertEqual(
            service.get(self.members["code2"])["reason"], "User holds work"
        )
        self.ingest("code3", 0, ordinary=False)
        self.quota.reconcile(now=100)
        self.ingest("code3", 80, now=101, ordinary=None)
        self.quota.reconcile(now=101)
        self.assertTrue(service.get(self.members["code3"])["held"])
        self.ingest("code3", 80, now=102, ordinary=True)
        self.quota.reconcile(now=102)
        self.assertFalse(service.get(self.members["code3"])["held"])

    def test_connection_switch_and_out_of_order_reports_do_not_rebind_silently(self):
        self.ingest("agy1", 80)
        self.assertFalse(self.ingest("agy1", 0, now=99))
        self.assertFalse(
            self.ingest("agy1", 0, now=101, session="another-conversation")
        )
        self.quota.reconcile(now=101)
        self.assertFalse(Availability(self.store).get(self.members["agy1"])["held"])
        with closing(self.store.connect()) as db:
            view = native_member_view(db, self.members["agy1"], now=101)
        self.assertEqual(view["association"], "conversation_changed")
        self.assertTrue(
            self.ingest(
                "agy1",
                0,
                now=102,
                connection="rejoined-native-mcp",
                session="another-conversation",
            )
        )
        self.quota.reconcile(now=102)
        self.assertTrue(Availability(self.store).get(self.members["agy1"])["held"])

    def test_inactive_and_paused_teams_are_not_woken_or_reactivated(self):
        self.peers.update_member(
            self.members["agy2"], self.team["id"], "agy2", 1, state="inactive"
        )
        self.ingest("agy2", 0)
        self.quota.reconcile(now=100)
        self.assertEqual(len(self.notices()), 0)
        self.assertFalse(Availability(self.store).get(self.members["agy2"])["held"])
        current = self.sync("agy1")["team"]
        self.peers.set_state(
            self.members["agy1"],
            self.team["id"],
            current["revision"],
            "paused",
            "User pauses",
        )
        self.ingest("agy1", 0)
        self.quota.reconcile(now=100)
        self.assertEqual(len(self.notices()), 0)
        with closing(self.store.connect()) as db:
            self.assertEqual(
                db.execute(
                    "SELECT state FROM peer_teams WHERE id=?", (self.team["id"],)
                ).fetchone()[0],
                "paused",
            )

    def test_unknown_and_duplicate_inputs_do_not_generate_quota_chat_turns(self):
        self.ingest("agy1", None)
        self.quota.reconcile(now=100)
        self.assertEqual(len(self.notices()), 0)
        self.ingest("agy1", 8, now=101)
        self.quota.reconcile(now=101)
        self.assertEqual(len(self.notices()), 1)
        self.quota.reconcile(now=102)
        self.quota.reconcile(now=500)
        self.assertEqual(len(self.notices()), 1)

    def test_partial_native_reports_cannot_erase_a_previous_exhausted_window(self):
        def windows(hour, week=None):
            result = [{"bucket": "gemini-5h", "remaining": hour}]
            if week is not None:
                result.append({"bucket": "gemini-weekly", "remaining": week})
            return result

        self.ingest("agy1", None, windows=windows(0, 0))
        self.quota.reconcile(now=100)
        self.ingest("agy1", None, now=101, windows=windows(0))
        self.quota.reconcile(now=101)
        self.ingest("agy1", None, now=102, windows=windows(80))
        self.quota.reconcile(now=102)
        self.assertTrue(Availability(self.store).get(self.members["agy1"])["held"])
        self.ingest("agy1", None, now=103, windows=windows(80, 50))
        self.quota.reconcile(now=103)
        self.assertFalse(Availability(self.store).get(self.members["agy1"])["held"])

    def test_third_party_bucket_is_separate_from_gemini_and_flags_are_strict(self):
        windows = [
            {"bucket": "gemini-5h", "remaining": 50},
            {"bucket": "3p-weekly", "remaining": 0},
        ]
        self.ingest("agy1", None, windows=windows)
        self.ingest("agy2", None, model="gpt-test", windows=windows)
        self.quota.reconcile(now=100)
        self.assertFalse(Availability(self.store).get(self.members["agy1"])["held"])
        self.assertTrue(Availability(self.store).get(self.members["agy2"])["held"])
        with self.assertRaises(TeamError):
            self.ingest(
                "agy1",
                None,
                now=101,
                windows=[{"bucket": "gemini-5h", "remaining": 0, "disabled": "false"}],
            )

    def model_switch(self, third_party):
        """agy2 is exhausted on a third-party model, then on Gemini; then Gemini refills."""
        def windows(gemini, third):
            return [
                {"bucket": "gemini-5h", "remaining": gemini},
                {"bucket": "3p-weekly", "remaining": third},
            ]

        self.ingest("agy2", None, model="gpt-test", windows=windows(50, 0))
        self.quota.reconcile(now=100)
        self.ingest("agy2", None, now=200, windows=windows(0, 0))
        self.quota.reconcile(now=200)
        self.assertTrue(Availability(self.store).get(self.members["agy2"])["held"])
        self.ingest("agy2", None, now=300, windows=windows(90, third_party))
        self.quota.reconcile(now=300)
        return Availability(self.store).get(self.members["agy2"])

    def test_a_cooldown_ends_on_the_current_models_windows_after_a_model_switch(self):
        # Live 12-02: a Gemini member stayed in cooldown for days on a stale 3p bucket.
        for third_party in (0, 100):
            with self.subTest(third_party=third_party):
                self.setUp()
                record = self.model_switch(third_party)
                self.assertFalse(record["held"])
                self.assertEqual(record["posture"], "normal")

    def test_switching_back_to_an_exhausted_third_party_model_blocks_again(self):
        self.model_switch(0)
        self.ingest(
            "agy2",
            None,
            now=400,
            model="gpt-test",
            windows=[
                {"bucket": "gemini-5h", "remaining": 90},
                {"bucket": "3p-weekly", "remaining": 0},
            ],
        )
        self.quota.reconcile(now=400)
        self.assertTrue(Availability(self.store).get(self.members["agy2"])["held"])

    def test_shared_low_quota_is_deduplicated_and_recovery_needs_restricting_source(
        self,
    ):
        self.ingest("agy1", 8)
        self.ingest("agy2", 90, now=99)
        self.quota.reconcile(now=100)
        self.assertEqual(
            Availability(self.store).get(self.members["agy2"])["posture"], "conserve"
        )
        self.assertEqual(len(self.notices()), 1)
        self.ingest("agy1", 0, now=101)
        self.quota.reconcile(now=101)
        self.ingest("agy2", 90, now=400, reset=700)
        self.quota.reconcile(now=402)
        self.assertTrue(Availability(self.store).get(self.members["agy2"])["held"])


class WindowHoldReleaseTests(QuotaFixture):
    """An explicit hold bound to a quota window ends when the provider reports a new window."""

    def setUp(self):
        super().setUp()
        self.service = Availability(self.store)
        self.base = time.time()
        self.reset = self.base + 1200
        self.next_week = self.base + 7 * 86400

    def hold(self, alias, *, reset="window", bucket=None, window_reset=None):
        provider_bucket = bucket or ("gemini-five-hour" if alias.startswith("agy") else "codex/primary")
        reset = self.reset if reset == "window" else reset
        observed = self.base - 60
        current = self.service.get(self.members[alias])
        observations = [
            {
                "source": "test",
                "scope": "window",
                "bucket": provider_bucket,
                "observed_at": observed,
                "expires_at": observed + 300,
                "remaining": 20,
                "unit": "percent",
                "resets_at": self.reset if window_reset is None else window_reset,
            }
        ]
        return self.service.record(
            self.members[alias],
            current["revision"],
            "cooldown",
            "Owner: pause until the weekly reset",
            reset,
            observations=observations,
            recorded_by="local operator",
        )

    def fresh(self, alias, remaining, *, reset=None, **options):
        now = time.time() + 1
        self.ingest(alias, remaining, now=now, reset=self.next_week if reset is None else reset, **options)
        return now

    def reconcile(self):
        return self.quota.reconcile(now=time.time() + 2)

    def held(self, alias):
        return self.service.get(self.members[alias])["held"]

    def guard_hold(self, alias, *, monitor_at=None, between=False):
        """The Pincer guard: the monitor records a reading, then a hold until its reset."""
        observed = self.base - 30 if monitor_at is None else monitor_at
        self.ingest(alias, 18, now=observed, reset=self.reset, ordinary=True)
        self.quota.reconcile(now=observed + 1)
        member = self.members[alias]
        if between:  # another explicit change after the reading
            self.service.set(member, self.service.get(member)["revision"], "ready", "Owner note")
        return self.service.set(
            member,
            self.service.get(member)["revision"],
            "cooldown",
            "Owner 11-25: Codex weekly quota at 18%, pause teamwork until the weekly reset",
            self.reset,
        )

    def test_guard_hold_on_top_of_the_monitor_reading_ends_at_the_new_window(self):
        self.guard_hold("code2")
        self.fresh("code3", 98, ordinary=True)
        self.reconcile()
        record = self.service.get(self.members["code2"])
        self.assertFalse(record["held"])
        # Afterwards the record is the monitor's: when this member's own reading ages
        # out, the automatic posture takes over and nothing holds it again.
        self.quota.reconcile(now=time.time() + 400)
        record = self.service.get(self.members["code2"])
        self.assertFalse(record["held"])
        self.assertEqual(record["recorded_by"], "native quota monitor")

    def test_a_hold_recorded_on_top_of_an_older_reading_is_not_bound(self):
        self.guard_hold("code2", between=True)
        self.fresh("code3", 98, ordinary=True)
        self.reconcile()
        self.assertTrue(self.held("code2"))

    def test_automatic_cooldown_clears_only_through_its_own_source_before_a_release(self):
        exhausted = self.base - 400  # this member's own zero, now aged out
        self.ingest("code2", 0, now=exhausted, reset=self.reset, ordinary=False)
        self.quota.reconcile(now=exhausted + 1)
        member = self.members["code2"]
        self.service.set(
            member, self.service.get(member)["revision"], "cooldown", "Owner pause", self.reset
        )
        self.fresh("code3", 98, ordinary=True)
        self.reconcile()
        self.assertTrue(self.held("code2"))
        self.fresh("code2", 98, ordinary=True)
        self.reconcile()
        self.assertFalse(self.held("code2"))

    def test_released_posture_counts_every_applicable_window(self):
        self.ingest("agy1", 20, now=self.base - 30, reset=self.reset)
        self.hold("agy1", bucket="gemini-weekly")
        weekly = {"bucket": "gemini-weekly", "remaining": 100, "resets_at": self.next_week, "disabled": False}
        five_hour = {"bucket": "gemini-five-hour", "remaining": 5, "resets_at": self.base + 18000, "disabled": False}
        self.fresh("agy2", 100, windows=[weekly, five_hour])
        self.reconcile()
        record = self.service.get(self.members["agy1"])
        self.assertFalse(record["held"])
        self.assertEqual(record["posture"], "conserve")

    def leave_teams(self, alias):
        with self.store.transaction() as db:
            db.execute(
                "UPDATE peer_members SET state='inactive' WHERE member_id=?",
                (self.members[alias],),
            )

    def test_a_same_account_reader_outside_active_teams_is_evidence(self):
        self.ingest("code2", 20, now=self.base - 30, reset=self.reset, ordinary=True)
        self.hold("code2")
        self.leave_teams("code3")
        self.fresh("code3", 98, ordinary=True)
        self.reconcile()
        self.assertFalse(self.held("code2"))

    def test_codex_hold_ends_when_the_account_reports_a_new_window_and_the_member_is_woken(self):
        self.ingest("code2", 20, now=self.base - 30, reset=self.reset, ordinary=True)
        self.hold("code2")
        outbox = Outbox(self.store)
        self.reconcile()
        self.assertTrue(self.held("code2"))
        self.fresh("code3", 98, ordinary=True)  # another session on the same account
        transitions = self.reconcile()
        record = self.service.get(self.members["code2"])
        self.assertFalse(record["held"])
        self.assertEqual(record["status"], "ready")
        self.assertEqual(record["recorded_by"], "native quota monitor")
        self.assertIn("codex/primary", record["reason"])
        self.assertIn("提前结束", record["reason"])
        self.assertIn(self.members["code2"], [t["member_id"] for t in transitions])
        self.assertTrue(any("code2" in n["body"] for n in self.notices()))
        # The existing delivery path wakes the released member for its unread notice.
        self.assertIsNotNone(outbox.reserve_notice(self.members["code2"]))

    def test_window_that_has_not_reset_keeps_the_hold(self):
        self.ingest("code2", 20, now=self.base - 30, reset=self.reset, ordinary=True)
        self.hold("code2")
        self.fresh("code3", 15, reset=self.reset, ordinary=True)
        self.reconcile()
        self.assertTrue(self.held("code2"))

    def test_a_reading_from_before_the_hold_is_not_evidence(self):
        self.ingest("code3", 98, now=self.base - 30, reset=self.next_week, ordinary=True)
        self.ingest("code2", 20, now=self.base - 30, reset=self.reset, ordinary=True)
        self.hold("code2")
        self.reconcile()
        self.assertTrue(self.held("code2"))

    def test_a_hold_not_bound_to_a_window_keeps_its_own_end(self):
        self.ingest("code2", 20, now=self.base - 30, reset=self.reset, ordinary=True)
        self.hold("code2", window_reset=self.reset + 7200)  # an owner pause, not this window
        self.fresh("code3", 98, ordinary=True)
        self.reconcile()
        self.assertTrue(self.held("code2"))
        self.assertEqual(self.service.get(self.members["code2"])["recorded_by"], "local operator")

    def test_a_hold_with_an_unknown_end_needs_explicit_recovery(self):
        self.ingest("code2", 20, now=self.base - 30, reset=self.reset, ordinary=True)
        self.hold("code2", reset=None)
        self.fresh("code3", 98, ordinary=True)
        self.reconcile()
        self.assertTrue(self.held("code2"))

    def test_codex_needs_native_permission_and_the_same_verified_account(self):
        self.ingest("code2", 20, now=self.base - 30, reset=self.reset, ordinary=True)
        self.hold("code2")
        self.fresh("code3", 98, ordinary=None)
        self.reconcile()
        self.assertTrue(self.held("code2"))
        self.fresh("code3", 98, ordinary=True, account="b")
        self.reconcile()
        self.assertTrue(self.held("code2"))
        self.fresh("code3", 98, ordinary=True)
        self.reconcile()
        self.assertFalse(self.held("code2"))

    def test_agy_hold_waits_until_no_applicable_window_is_exhausted(self):
        self.ingest("agy1", 20, now=self.base - 30, reset=self.reset)
        self.hold("agy1")
        # A reader outside active teams: the automatic pass never sees its zero.
        self.leave_teams("agy2")
        five_hour = {"bucket": "gemini-five-hour", "remaining": 90, "resets_at": self.base + 18000, "disabled": False}
        weekly = {"bucket": "gemini-weekly", "remaining": 0, "resets_at": self.next_week, "disabled": False}
        self.fresh("agy2", 90, windows=[five_hour, weekly])
        self.reconcile()
        self.assertTrue(self.held("agy1"))
        self.fresh("agy2", 90, windows=[five_hour, {**weekly, "remaining": 40}])
        self.reconcile()
        self.assertFalse(self.held("agy1"))


class AgingPostureTests(QuotaFixture):
    """A reading keeps its posture while it ages, until its window resets (decision 7581d1dd)."""

    def policy(self, alias):
        with closing(self.store.connect()) as db:
            row = db.execute(
                "SELECT posture FROM native_quota_policy WHERE member_id=?",
                (self.members[alias],),
            ).fetchone()
        return row and row["posture"]

    def conserve_notices(self):
        return [n for n in self.notices() if "→ conserve" in n["body"]]

    def test_an_aging_reading_keeps_its_posture_and_notifies_once(self):
        self.ingest("agy1", 5, now=1000, reset=10000)
        self.quota.reconcile(now=1001)
        self.assertEqual(self.policy("agy1"), "conserve")
        self.assertEqual(len(self.conserve_notices()), 1)
        self.quota.reconcile(now=1301)  # the reading is now stale
        self.assertEqual(self.policy("agy1"), "conserve")
        self.ingest("agy1", 5, now=1303, reset=10000)  # the same reading again
        self.quota.reconcile(now=1304)
        self.assertEqual(self.policy("agy1"), "conserve")
        self.assertEqual(len(self.conserve_notices()), 1)
        self.assertEqual(Availability(self.store).get(self.members["agy1"])["posture"], "conserve")

    def test_the_posture_ends_when_its_window_resets(self):
        self.ingest("agy1", 5, now=1000, reset=2000)
        self.quota.reconcile(now=1001)
        self.quota.reconcile(now=1500)
        self.assertEqual(self.policy("agy1"), "conserve")
        self.quota.reconcile(now=2000)
        self.assertEqual(self.policy("agy1"), "unknown")
        self.ingest("agy1", 5, now=2002, reset=20000)  # a new window: worth one notice
        self.quota.reconcile(now=2003)
        self.assertEqual(len(self.conserve_notices()), 2)

    def test_without_a_reset_horizon_a_reading_is_only_last_known(self):
        self.ingest("agy1", 5, now=1000, reset=None)
        self.quota.reconcile(now=1001)
        self.assertEqual(self.policy("agy1"), "conserve")
        self.quota.reconcile(now=1300)
        self.assertEqual(self.policy("agy1"), "unknown")

    def test_partial_windows_need_every_reported_reset_and_ignore_disabled_ones(self):
        five_hour = {"bucket": "gemini-five-hour", "remaining": 5, "resets_at": 10000, "disabled": False}
        weekly = {"bucket": "gemini-weekly", "remaining": 40, "resets_at": None, "disabled": False}
        self.ingest("agy1", 5, now=1000, windows=[five_hour, weekly])
        self.quota.reconcile(now=1001)
        self.quota.reconcile(now=1300)
        self.assertEqual(self.policy("agy1"), "unknown")  # one window has no horizon
        self.ingest("agy2", 5, now=1000, account="b", windows=[five_hour, {**weekly, "disabled": True}])
        self.quota.reconcile(now=1001)
        self.quota.reconcile(now=1300)
        self.assertEqual(self.policy("agy2"), "conserve")  # a disabled window does not apply

    def test_a_changed_conversation_drops_the_posture(self):
        self.ingest("agy1", 5, now=1000, reset=10000)
        self.quota.reconcile(now=1001)
        self.ingest("agy1", 5, now=1100, reset=10000, session="another-conversation")
        self.quota.reconcile(now=1400)
        self.assertEqual(self.policy("agy1"), "unknown")

    def test_a_newer_reading_on_another_account_or_model_ends_the_posture(self):
        for start, change in ((1000, {"account": "b"}), (20000, {"model": "Gemini 5 Pro"})):
            with self.subTest(**change):
                self.ingest("agy1", 5, now=start, reset=start + 9000)
                self.quota.reconcile(now=start + 1)
                self.assertEqual(self.policy("agy1"), "conserve")
                # Read once while nobody reconciled; by +700 it is stale as well.
                self.ingest("agy1", 90, now=start + 300, reset=start + 9000, **change)
                self.quota.reconcile(now=start + 700)
                self.assertEqual(self.policy("agy1"), "unknown")

    def test_a_rewritten_evidence_row_with_the_same_time_ends_the_posture(self):
        for start, change in ((1000, {"account": "b"}), (20000, {"model": "Gemini 5 Pro"})):
            with self.subTest(**change):
                self.ingest("agy1", 5, now=start, reset=start + 9000)
                self.quota.reconcile(now=start + 1)
                self.assertEqual(self.policy("agy1"), "conserve")
                accepted = self.ingest(
                    "agy1", 90, now=start, reset=start + 9000, received=start + 305, **change
                )
                self.assertTrue(accepted)
                self.quota.reconcile(now=start + 400)
                self.assertEqual(self.policy("agy1"), "unknown")

    def test_a_redelivered_identical_reading_keeps_one_posture(self):
        self.ingest("agy1", 5, now=1000, reset=10000)
        self.quota.reconcile(now=1001)
        self.ingest("agy1", 5, now=1000, reset=10000, received=1100)  # same reading again
        self.quota.reconcile(now=1101)  # while fresh: the policy binds to the new delivery
        self.quota.reconcile(now=1400)
        self.assertEqual(self.policy("agy1"), "conserve")
        self.assertEqual(len(self.conserve_notices()), 1)

    def test_agy_repaints_of_an_unchanged_reading_keep_one_posture(self):
        self.ingest("agy1", 5, now=1000, reset=10000)
        self.quota.reconcile(now=1001)
        for received in (1240, 1400):  # the status line repaints: same reading, new delivery
            self.assertTrue(self.ingest("agy1", 5, now=1000, reset=10000, received=received))
            self.quota.reconcile(now=received + 1)
            self.assertEqual(self.policy("agy1"), "conserve")
        self.ingest("agy1", 4, now=1450, reset=10000)  # same window, a little lower
        self.quota.reconcile(now=1451)
        self.assertEqual(self.policy("agy1"), "conserve")
        self.assertEqual(len(self.conserve_notices()), 1)

    def collector_batch(self, reverse):
        """The real Codex collector: one account reading written to every bound session."""
        from unittest.mock import patch

        from native_team.quota_collector import QuotaCollector, set_enabled

        test = self
        socket = self.root / "codex-control.sock"
        socket.touch()
        set_enabled(self.store.state, True)
        state = {"remaining": 5}

        class Batch:
            def __init__(self, *args):
                pass

            def read(self, members, key):
                bindings = [
                    {"member_id": test.members[a], "session_key": f"s-{a}", "model": "gpt-6"}
                    for a in ("code2", "code3")
                ]
                window = {"bucket": "codex/primary", "group": "codex", "model": "",
                          "remaining": state["remaining"], "resets_at": 10000, "disabled": False}
                metadata = {"provider": "codex", "source": "Codex native account/rateLimits/read",
                            "account_key": "a" * 64, "windows": [window], "ordinary_allowed": True}
                return metadata, bindings[::-1] if reverse else bindings

        def collect(at):
            with patch("native_team.quota_collector.time.time", return_value=at):
                QuotaCollector(self.store, socket_path=socket, client_factory=Batch).collect_codex()

        collect(1000)
        self.quota.reconcile(now=1001)
        postures = [self.policy("code2"), self.policy("code3")]
        notices = len(self.conserve_notices())
        self.quota.reconcile(now=1301)  # no new sample; both readings are stale
        aged = [self.policy("code2"), self.policy("code3")]
        state["remaining"] = 4
        collect(1400)
        self.quota.reconcile(now=1401)
        return postures, aged, notices, len(self.conserve_notices())

    def test_a_collector_batch_keeps_every_sessions_posture(self):
        postures, aged, before, after = self.collector_batch(reverse=False)
        self.assertEqual((postures, aged), (["conserve"] * 2, ["conserve"] * 2))
        self.assertEqual(after, before)

    def test_a_collector_batch_keeps_every_sessions_posture_in_either_order(self):
        postures, aged, before, after = self.collector_batch(reverse=True)
        self.assertEqual((postures, aged), (["conserve"] * 2, ["conserve"] * 2))
        self.assertEqual(after, before)

    def test_an_idle_member_keeps_its_posture_past_other_readings_but_not_a_fresh_zero(self):
        self.ingest("agy1", 5, now=1000, reset=10000)
        self.quota.reconcile(now=1001)
        self.ingest("agy2", 60, now=1250, reset=10000, model="Gemini 5 Pro")
        self.quota.reconcile(now=1350)  # another model's healthy reading is not agy1's
        self.assertEqual(self.policy("agy1"), "conserve")
        self.assertEqual(len(self.conserve_notices()), 1)
        self.ingest("agy2", 0, now=1700, reset=10000)  # a fresh zero still blocks the account
        self.quota.reconcile(now=1701)
        self.assertEqual(self.policy("agy1"), "cooldown")

    def test_the_newest_reading_of_a_shared_window_decides_like_the_view(self):
        window = {"bucket": "codex/primary", "group": "codex", "model": "", "resets_at": 9000, "disabled": False}
        self.ingest("code2", 50, now=100, reset=9000, ordinary=True)  # idle by 520
        self.ingest("code3", 3, now=490, ordinary=True, windows=[{**window, "remaining": 3}])
        self.ingest("code4", 85, now=510, ordinary=True, windows=[{**window, "remaining": 85}])
        self.quota.reconcile(now=520)
        shown = self.view("code2", 520)["windows"][0]
        self.assertEqual((shown["remaining"], shown.get("shared_from")), (85, "code4"))
        self.assertNotEqual(self.policy("code2"), "conserve")


class ExpiredPauseTests(QuotaFixture):
    """A manual pause whose own end has passed clears on fresh native evidence only."""

    def setUp(self):
        super().setUp()
        self.service = Availability(self.store)
        self.base = time.time()
        self.reset = self.base + 1200
        self.next_week = self.base + 7 * 86400

    hold = WindowHoldReleaseTests.hold
    leave_teams = WindowHoldReleaseTests.leave_teams

    def pause(self, alias, end):
        self.ingest(alias, 20, now=self.base - 30, reset=self.next_week, ordinary=True)
        self.quota.reconcile(now=self.base - 29)
        return self.hold(alias, reset=end, window_reset=self.next_week + 3600)  # not window-bound

    def record(self, alias, now=None):
        from native_team.availability import read_availability

        with self.store.readonly() as db:
            return read_availability(db, self.members[alias], now=now)

    def block(self, text, alias):
        """One member's lines in `native-team quota` output."""
        lines = text.split(f"  {alias} ·", 1)[1].splitlines()
        rest = [line for line in lines[1:]]
        end = next((i for i, line in enumerate(rest) if re.match(r"^  \S", line)), len(rest))
        return "\n".join([lines[0], *rest[:end]])

    def test_an_expired_pause_ends_only_on_a_fresh_reading_taken_after_its_end(self):
        end = time.time() + 30
        self.pause("code2", end)
        self.ingest("code3", 98, now=end - 5, reset=self.next_week, ordinary=True)
        self.quota.reconcile(now=end + 5)
        record = self.record("code2", now=end + 5)
        self.assertEqual((record["status"], record["held"], record["resume_due"]), ("cooldown", False, True))
        self.quota.reconcile(now=end + 400)  # an expired timer alone changes nothing
        self.assertEqual(self.record("code2")["status"], "cooldown")
        self.ingest("code3", 98, now=end + 410, reset=self.next_week, ordinary=True)
        before = len(self.notices())
        self.quota.reconcile(now=end + 411)
        record = self.record("code2")
        self.assertEqual((record["status"], record["recorded_by"]), ("ready", "native quota monitor"))
        self.assertIn("到期", record["reason"])
        self.assertIn("剩余 98%", record["reason"])
        self.assertEqual(len(self.notices()), before + 1)
        self.quota.reconcile(now=end + 412)
        self.assertEqual(len(self.notices()), before + 1)

    def test_a_stale_reading_or_codex_without_permission_keeps_the_record(self):
        end = time.time() + 30
        self.pause("code2", end)
        self.ingest("code3", 98, now=end + 10, reset=self.next_week, ordinary=True)
        self.quota.reconcile(now=end + 320)  # taken after the end, but no longer fresh
        self.assertEqual(self.record("code2")["status"], "cooldown")
        self.ingest("code3", 98, now=end + 330, reset=self.next_week, ordinary=None)
        self.quota.reconcile(now=end + 331)
        self.assertEqual(self.record("code2")["status"], "cooldown")

    def test_the_newest_refusal_wins_even_without_windows(self):
        end = time.time() + 30
        self.pause("code2", end)
        self.leave_teams("code4")  # enrolled, outside the active team, same verified account
        self.ingest("code3", 83, now=end + 4, reset=self.next_week, ordinary=True)
        self.ingest("code4", 0, now=end + 8, ordinary=False, windows=[])
        self.quota.reconcile(now=end + 10)
        self.assertEqual(self.record("code2")["status"], "cooldown")
        self.ingest("code4", 0, now=end + 20, ordinary=True, windows=[])  # a later permission
        self.quota.reconcile(now=end + 21)
        record = self.record("code2")
        self.assertEqual((record["status"], record["recorded_by"]), ("ready", "native quota monitor"))

    def release_notices(self):
        return [n for n in self.notices() if "到期" in n["body"]]

    def test_a_newer_reading_of_one_window_does_not_clear_a_block_in_another(self):
        end = time.time() + 60
        self.pause("agy1", end)
        self.leave_teams("agy2")  # still enrolled, verified, eligible to release
        weekly = {"bucket": "gemini-weekly", "remaining": 0, "resets_at": self.next_week, "disabled": False}
        five_hour = {"bucket": "gemini-five-hour", "remaining": 80, "resets_at": self.base + 18000, "disabled": False}
        self.ingest("agy2", 0, now=end + 4, windows=[weekly])
        self.ingest("agy1", 80, now=end + 8, windows=[five_hour])
        self.quota.reconcile(now=end + 10)
        self.assertEqual(self.record("agy1")["status"], "cooldown")
        self.assertEqual(self.release_notices(), [])
        self.ingest("agy2", 40, now=end + 20, windows=[{**weekly, "remaining": 40}])  # read again
        self.quota.reconcile(now=end + 21)
        self.quota.reconcile(now=end + 22)
        self.assertEqual(self.record("agy1")["status"], "ready")
        self.assertEqual(len(self.release_notices()), 1)

    def equal_time_windows(self, zero_first):
        end = time.time() + 60
        self.pause("agy1", end)
        self.leave_teams("agy2")
        weekly = {"bucket": "gemini-weekly", "remaining": 40, "resets_at": self.next_week, "disabled": False}
        five_hour = {"bucket": "gemini-five-hour", "remaining": 80, "resets_at": self.base + 18000, "disabled": False}
        reports = [
            lambda: self.ingest("agy1", 80, now=end + 4, windows=[five_hour, weekly]),
            lambda: self.ingest("agy2", 0, now=end + 4, windows=[{**weekly, "remaining": 0}]),
        ]
        for report in reversed(reports) if zero_first else reports:
            report()
        self.quota.reconcile(now=end + 10)
        return self.record("agy1")["status"]

    def test_an_equally_recent_exhausted_window_wins_in_either_order(self):
        self.assertEqual(self.equal_time_windows(zero_first=False), "cooldown")

    def test_an_equally_recent_exhausted_window_wins_when_it_arrives_first(self):
        self.assertEqual(self.equal_time_windows(zero_first=True), "cooldown")

    def test_a_fresh_block_read_before_the_end_still_vetoes(self):
        end = time.time() + 60
        self.pause("agy1", end)
        self.leave_teams("agy2")
        weekly = {"bucket": "gemini-weekly", "remaining": 0, "resets_at": self.next_week, "disabled": False}
        five_hour = {"bucket": "gemini-five-hour", "remaining": 80, "resets_at": self.base + 18000, "disabled": False}
        self.ingest("agy2", 0, now=end - 10, windows=[weekly])  # before the end, still fresh
        self.ingest("agy1", 80, now=end + 8, windows=[five_hour])
        self.quota.reconcile(now=end + 10)
        self.assertEqual(self.record("agy1")["status"], "cooldown")

    def equal_time_block(self, blocked_first):
        end = time.time() + 60
        self.pause("code2", end)
        self.leave_teams("code4")
        primary = {"bucket": "codex/primary", "group": "codex", "model": "", "resets_at": self.next_week, "disabled": False}
        reports = [
            lambda: self.ingest("code4", 80, now=end + 5, ordinary=True, windows=[{**primary, "remaining": 80, "blocked": True}]),
            lambda: self.ingest("code3", 50, now=end + 5, ordinary=True, windows=[{**primary, "remaining": 50, "blocked": False}]),
        ]
        for report in reports if blocked_first else reversed(reports):
            report()
        self.quota.reconcile(now=end + 10)
        status = self.record("code2")["status"]
        self.ingest("code4", 70, now=end + 20, ordinary=True, windows=[{**primary, "remaining": 70, "blocked": False}])
        self.quota.reconcile(now=end + 21)
        self.quota.reconcile(now=end + 22)
        return status, self.record("code2")["status"], len(self.release_notices())

    def test_an_equally_recent_block_beats_a_lower_unblocked_reading(self):
        self.assertEqual(self.equal_time_block(blocked_first=True), ("cooldown", "ready", 1))

    def test_an_equally_recent_block_wins_in_the_other_order_too(self):
        self.assertEqual(self.equal_time_block(blocked_first=False), ("cooldown", "ready", 1))

    def test_a_release_keeps_each_windows_own_reading_time(self):
        end = time.time() + 300
        self.pause("agy1", end)
        self.leave_teams("agy2")
        weekly = {"bucket": "gemini-weekly", "remaining": 40, "resets_at": self.next_week, "disabled": False}
        five_hour = {"bucket": "gemini-five-hour", "remaining": 80, "resets_at": self.base + 18000, "disabled": False}
        self.ingest("agy2", 40, now=end - 250, windows=[weekly])
        self.ingest("agy1", 80, now=end + 8, windows=[five_hour])
        self.quota.reconcile(now=end + 10)
        record = self.record("agy1", now=end + 70)
        self.assertEqual(record["status"], "ready")
        seen = {o["bucket"]: o for o in record["observations"]}
        self.assertEqual(seen["gemini-weekly"]["observed_at"], end - 250)
        self.assertTrue(seen["gemini-weekly"]["stale"])  # 320 s old by now
        self.assertEqual(seen["gemini-five-hour"]["observed_at"], end + 8)
        self.assertFalse(seen["gemini-five-hour"]["stale"])

    def test_codex_primary_cannot_replenish_an_exhausted_secondary(self):
        end = time.time() + 60
        self.pause("code2", end)
        primary = {"bucket": "codex/primary", "group": "codex", "model": "", "resets_at": self.next_week, "disabled": False}
        secondary = {**primary, "bucket": "codex/secondary"}
        self.ingest("code2", 0, now=end + 4, ordinary=True, windows=[{**secondary, "remaining": 0}])
        self.ingest("code3", 80, now=end + 8, ordinary=True, windows=[{**primary, "remaining": 80}])
        self.quota.reconcile(now=end + 10)
        self.assertEqual(self.record("code2")["status"], "cooldown")

    def equal_time_reports(self, refusal_first, refusing_account="a"):
        end = time.time() + 60
        self.pause("code2", end)
        self.leave_teams("code4")
        reports = [
            lambda: self.ingest("code3", 83, now=end + 4, reset=self.next_week, ordinary=True),
            lambda: self.ingest("code4", 0, now=end + 4, ordinary=False, windows=[], account=refusing_account),
        ]
        for report in reversed(reports) if refusal_first else reports:
            report()
        self.quota.reconcile(now=end + 10)
        return self.record("code2")["status"]

    def test_an_equally_recent_refusal_vetoes_in_either_order(self):
        self.assertEqual(self.equal_time_reports(refusal_first=False), "cooldown")

    def test_an_equally_recent_refusal_vetoes_when_it_arrives_first(self):
        self.assertEqual(self.equal_time_reports(refusal_first=True), "cooldown")

    def test_a_refusal_on_another_account_does_not_veto(self):
        self.assertEqual(self.equal_time_reports(refusal_first=True, refusing_account="b"), "ready")

    def test_agy_needs_every_reported_window_open(self):
        end = time.time() + 30
        self.pause("agy1", end)
        five_hour = {"bucket": "gemini-five-hour", "remaining": 90, "resets_at": self.base + 18000, "disabled": False}
        weekly = {"bucket": "gemini-weekly", "remaining": 0, "resets_at": self.next_week, "disabled": False}
        self.leave_teams("agy2")
        self.ingest("agy2", 90, now=end + 10, windows=[five_hour, weekly])
        self.quota.reconcile(now=end + 11)
        self.assertEqual(self.record("agy1")["status"], "cooldown")
        self.ingest("agy2", 90, now=end + 20, windows=[five_hour, {**weekly, "remaining": 40}])
        self.quota.reconcile(now=end + 21)
        self.assertEqual(self.record("agy1")["status"], "ready")

    def test_indefinite_pauses_and_automatic_cooldowns_are_untouched(self):
        self.pause("code2", None)
        self.ingest("code3", 98, now=time.time() + 5, reset=self.next_week, ordinary=True)
        self.quota.reconcile(now=time.time() + 6)
        self.assertTrue(self.record("code2")["held"])
        end = time.time() + 30
        self.pause("code4", end)
        self.ingest("code4", 0, now=end + 10, reset=self.next_week, ordinary=False)
        self.quota.reconcile(now=end + 11)  # the automatic policy now holds code4
        self.ingest("code3", 98, now=end + 20, reset=self.next_week, ordinary=True)
        self.quota.reconcile(now=end + 21)
        self.assertEqual(self.record("code4")["recorded_by"], "local operator")

    def test_the_cli_says_the_pause_expired_and_shows_reading_ages(self):
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch

        from native_team.cli import main as cli_main

        self.pause("code2", time.time() + 0.2)
        time.sleep(0.3)
        self.ingest("agy1", 70, now=time.time() - 900, reset=self.next_week)
        self.ingest("agy2", 60, now=time.time() - 120, reset=self.next_week)
        out = io.StringIO()
        with patch("sys.argv", ["native-team", "--state", str(self.store.state), "quota"]), redirect_stdout(out):
            cli_main()
        text = out.getvalue()
        code2 = self.block(text, "code2")
        self.assertIn("暂停已于", code2)
        self.assertNotIn("冷却中", code2)
        self.assertNotIn("保留人工或原生会话设置的冷却", code2)
        self.assertIn("读数", code2.splitlines()[0])
        agy1 = self.block(text, "agy1")
        self.assertRegex(agy1, r"gemini-five-hour: 60%（读数 [12] 分钟前，来自 agy2）")


class QuotaHoldTests(QuotaFixture):
    """W1/W1b, decision 03aedfd8: a bounded hold the waits read; notices only on change."""

    H = 3600
    T = 10_000

    def reading(self, now, five, weekly, *, five_reset, weekly_reset, model="Gemini 4 Neon"):
        self.ingest(
            "agy2",
            None,
            now=now,
            model=model,
            windows=[
                {"bucket": "gemini-5h", "remaining": five, "resets_at": five_reset},
                {"bucket": "gemini-weekly", "remaining": weekly, "resets_at": weekly_reset},
            ],
        )

    def reconcile(self, now):
        return self.quota.reconcile(now=now, threshold=7, critical=1)

    def shown(self, now, alias="agy2"):
        with closing(self.store.connect()) as db:
            return read_availability(db, self.members[alias], now=now).get("quota_hold")

    def posture(self, alias="agy2"):
        with closing(self.store.connect()) as db:
            return db.execute(
                "SELECT posture FROM native_quota_policy WHERE member_id=?",
                (self.members[alias],),
            ).fetchone()["posture"]

    def partial(self, now, *, five_reset):
        """agy1's own reading never carries the weekly window's remainder."""
        self.ingest("agy1", None, now=now, windows=[
            {"bucket": "gemini-5h", "remaining": 80, "resets_at": five_reset},
            {"bucket": "gemini-weekly", "remaining": None, "resets_at": None},
        ])

    def test_the_grace_matches_recovery(self):
        self.assertEqual(HOLD_GRACE_SECONDS, RESET_GRACE)

    def test_a_critical_weekly_window_holds_past_aging_and_the_five_hour_rollover(self):
        # agy's 2048 counterexample: weekly 1% (reset in 15 h), 5h 93% (reset in 4 h).
        T, H = self.T, self.H
        self.reading(T, 93, 1, five_reset=T + 4 * H, weekly_reset=T + 15 * H)
        self.reconcile(T)
        until = T + 15 * H + HOLD_GRACE_SECONDS
        self.assertEqual(
            self.shown(T),
            {"until": until, "kind": "critical", "buckets": ["gemini-weekly"]},
        )
        self.reconcile(T + FRESH_SECONDS + 60)  # the reading ages
        self.assertEqual(self.shown(T + FRESH_SECONDS + 60)["until"], until)
        rollover = T + 4 * H + 60  # the 5h window resets while every lane sleeps
        self.reconcile(rollover)
        self.assertEqual(self.posture(), "unknown")
        self.assertEqual(self.shown(rollover)["until"], until)
        self.reconcile(until + 1)
        self.assertIsNone(self.shown(until + 1))
        with closing(self.store.connect()) as db:
            row = db.execute(
                "SELECT hold_until,kind,binding FROM native_quota_holds WHERE member_id=?",
                (self.members["agy2"],),
            ).fetchone()
        self.assertEqual(tuple(row), (None, None, "[]"))

    def test_a_newer_reading_moves_or_ends_the_hold(self):
        T, H = self.T, self.H
        self.reading(T, 93, 1, five_reset=T + 4 * H, weekly_reset=T + 15 * H)
        self.reconcile(T)
        # Still critical, and the provider moved the reset earlier: the hold follows it.
        self.reading(T + 600, 90, 1, five_reset=T + 4 * H, weekly_reset=T + 10 * H)
        self.reconcile(T + 600)
        self.assertEqual(self.shown(T + 600)["until"], T + 10 * H + HOLD_GRACE_SECONDS)
        # A newer reading above the critical line ends it at once.
        self.reading(T + 900, 90, 40, five_reset=T + 4 * H, weekly_reset=T + 10 * H)
        self.reconcile(T + 900)
        self.assertIsNone(self.shown(T + 900))

    def test_a_model_switch_ends_a_critical_hold_on_third_party_buckets(self):
        T, H = self.T, self.H
        windows = [
            {"bucket": "gemini-5h", "remaining": 90, "resets_at": T + 4 * H},
            {"bucket": "3p-weekly", "remaining": 1, "resets_at": T + 15 * H},
        ]
        self.ingest("agy2", None, now=T, model="gpt-test", windows=windows)
        self.reconcile(T)
        self.assertEqual(self.shown(T)["buckets"], ["3p-weekly"])
        self.ingest("agy2", None, now=T + 600, model="Gemini 4 Neon", windows=windows)
        self.reconcile(T + 600)
        self.assertIsNone(self.shown(T + 600))

    def test_a_sleeping_sibling_is_held_and_released_by_the_accounts_freshest_reading(self):
        # agy's review probe: agy1 sleeps on the same account; only agy2 keeps reporting.
        T, H = self.T, self.H
        self.ingest("agy1", None, now=T - 1000, windows=[
            {"bucket": "gemini-5h", "remaining": 90, "resets_at": T + 4 * H},
            {"bucket": "gemini-weekly", "remaining": 30, "resets_at": T + 15 * H},
        ])
        self.reading(T, 93, 1, five_reset=T + 4 * H, weekly_reset=T + 15 * H)
        self.reconcile(T)
        until = T + 15 * H + HOLD_GRACE_SECONDS
        self.assertEqual(self.shown(T, "agy1")["until"], until)
        self.assertEqual(self.shown(T)["until"], until)
        self.reconcile(T + FRESH_SECONDS + 60)  # nobody reports: both stay held
        self.assertEqual(self.shown(T + FRESH_SECONDS + 60, "agy1")["until"], until)
        # An early refill, far above the warning line, reported only by agy2.
        self.reading(T + 900, 93, 80, five_reset=T + 4 * H, weekly_reset=T + 160 * H)
        self.reconcile(T + 900)
        self.assertIsNone(self.shown(T + 900))
        self.assertIsNone(self.shown(T + 900, "agy1"))

    def test_the_newest_fresh_reading_of_a_window_decides(self):
        T, H = self.T, self.H

        def weekly(alias, now, remaining):
            self.ingest(alias, None, now=now, windows=[
                {"bucket": "gemini-weekly", "remaining": remaining, "resets_at": T + 15 * H}
            ])

        weekly("agy1", T, 1)
        weekly("agy2", T + 60, 80)  # both fresh; the later one says the account is fine
        self.reconcile(T + 61)
        self.assertIsNone(self.shown(T + 61, "agy1"))
        self.assertIsNone(self.shown(T + 61))
        weekly("agy1", T + 120, 1)  # and now the later one is critical
        self.reconcile(T + 121)
        self.assertIsNotNone(self.shown(T + 121, "agy1"))
        self.assertIsNotNone(self.shown(T + 121))

    def test_a_siblings_other_model_window_does_not_hold_this_member(self):
        T, H = self.T, self.H
        self.ingest("agy1", None, now=T, windows=[
            {"bucket": "gemini-5h", "remaining": 90, "resets_at": T + 4 * H}
        ])
        self.ingest("agy2", None, now=T, model="gpt-test", windows=[
            {"bucket": "3p-weekly", "remaining": 1, "resets_at": T + 15 * H}
        ])
        self.reconcile(T)
        self.assertEqual(self.shown(T)["buckets"], ["3p-weekly"])  # agy2 is on that model
        self.assertIsNone(self.shown(T, "agy1"))  # agy1 is on Gemini

    def test_another_accounts_reading_neither_holds_nor_releases(self):
        T, H = self.T, self.H
        windows = [{"bucket": "gemini-weekly", "remaining": 1, "resets_at": T + 15 * H}]
        self.ingest("agy1", None, now=T - 1000, account="b", windows=[
            {"bucket": "gemini-weekly", "remaining": 30, "resets_at": T + 15 * H}
        ])
        self.ingest("agy2", None, now=T, windows=windows)
        self.reconcile(T)
        self.assertIsNone(self.shown(T, "agy1"))  # agy2's account is not agy1's
        self.assertIsNotNone(self.shown(T))
        self.ingest("agy1", None, now=T + 600, account="b", windows=[
            {"bucket": "gemini-weekly", "remaining": 80, "resets_at": T + 15 * H}
        ])
        self.reconcile(T + 600)
        self.assertIsNotNone(self.shown(T + 600))  # and agy1's refill is not agy2's

    def test_codex_holds_are_shown_and_survive_aging(self):
        T, H = self.T, self.H
        self.ingest("code2", 1, now=T, reset=T + 15 * H, ordinary=True)
        self.reconcile(T)
        until = T + 15 * H + HOLD_GRACE_SECONDS
        expected = {"until": until, "kind": "critical", "buckets": ["codex/primary"]}
        self.assertEqual(self.shown(T, "code2"), expected)
        self.reconcile(T + FRESH_SECONDS + 60)
        self.assertEqual(self.shown(T + FRESH_SECONDS + 60, "code2"), expected)
        self.ingest("code2", 0, now=T + 900, reset=T + 15 * H, ordinary=False)
        self.reconcile(T + 900)
        self.assertEqual(self.shown(T + 900, "code2"), {**expected, "kind": "cooldown"})

    def test_an_unknown_or_implausible_reset_never_holds(self):
        self.ingest(
            "agy2", None, now=self.T, windows=[{"bucket": "gemini-weekly", "remaining": 1}]
        )
        self.reconcile(self.T)
        self.assertIsNone(self.shown(self.T))
        for five in (1, 0):  # critical, then exhausted, with a reset 30 days away
            with self.subTest(five=five):
                now = self.T + 600 * (2 - five)
                self.reading(now, five, 50, five_reset=now + 30 * 86400, weekly_reset=now + 3600)
                self.reconcile(now)
                self.assertIsNone(self.shown(now))

    def test_an_exhausted_window_holds_until_its_known_reset_plus_grace(self):
        T, H = self.T, self.H
        self.reading(T, 0, 50, five_reset=T + 2 * H, weekly_reset=T + 100 * H)
        self.reconcile(T)
        until = T + 2 * H + HOLD_GRACE_SECONDS
        self.assertEqual(
            self.shown(T), {"until": until, "kind": "cooldown", "buckets": ["gemini-5h"]}
        )
        self.assertTrue(Availability(self.store).get(self.members["agy2"])["held"])
        self.reconcile(until + 1)  # still cooldown (no refresh yet), but the hold is over
        self.assertEqual(self.posture(), "cooldown")
        self.assertIsNone(self.shown(until + 1))

    def test_conserve_after_an_unknown_spell_in_the_same_window_is_announced_once(self):
        # Live 12-08: claude-system got "→ conserve" six times in 16 h on one weekly window.
        T, H = self.T, self.H
        self.reading(T, 80, 5, five_reset=T + 2 * H, weekly_reset=T + 50 * H)
        self.reconcile(T)
        rollover = T + 2 * H + 60
        self.reconcile(rollover)
        self.assertEqual(self.posture(), "unknown")
        self.reading(rollover + 60, 100, 5, five_reset=rollover + 5 * H, weekly_reset=T + 50 * H)
        self.reconcile(rollover + 60)
        self.assertEqual(self.posture(), "conserve")
        self.assertEqual(len(self.notices()), 1)

    def test_a_real_recovery_makes_the_next_drop_news_again(self):
        # agy's review: conserve -> normal -> conserve inside the old window is two notices.
        T, H = self.T, self.H
        self.reading(T, 80, 5, five_reset=T + 2 * H, weekly_reset=T + 50 * H)
        self.reconcile(T)
        self.reading(T + 600, 80, 60, five_reset=T + 2 * H, weekly_reset=T + 50 * H)
        self.reconcile(T + 600)
        self.assertEqual(self.posture(), "normal")
        self.reading(T + 1200, 80, 5, five_reset=T + 2 * H, weekly_reset=T + 50 * H)
        self.reconcile(T + 1200)
        self.assertEqual(self.posture(), "conserve")
        self.assertEqual(len(self.notices()), 2)

    def test_a_normal_that_never_reread_the_low_window_is_not_a_recovery(self):
        # Live 12-09: claude-academia's own status line omits the five-hour window, so it
        # read "normal" whenever the sibling reporting 3% went quiet for five minutes, and
        # was announced "→ conserve" four times in two hours on that one window.
        T, H = self.T, self.H
        five, weekly = T + 4 * H, T + 50 * H
        self.partial(T, five_reset=five)
        self.reading(T, 80, 5, five_reset=five, weekly_reset=weekly)
        self.reconcile(T)
        self.assertEqual(self.posture("agy1"), "conserve")
        self.assertEqual(len(self.notices()), 1)  # one notice names both sessions
        for step in (1, 2, 3):
            quiet = T + step * 1000  # agy2 has been silent for longer than FRESH_SECONDS
            self.partial(quiet, five_reset=five)
            self.reconcile(quiet)
            self.assertEqual(self.posture("agy1"), "normal")
            back = quiet + 400
            self.partial(back, five_reset=five)
            self.reading(back, 80, 5, five_reset=five, weekly_reset=weekly)
            self.reconcile(back)
            self.assertEqual(self.posture("agy1"), "conserve")
        self.assertEqual(len(self.notices()), 1)

    def test_the_kept_episode_still_ends_when_the_low_window_resets(self):
        T, H = self.T, self.H
        five, weekly = T + 40 * H, T + 3 * H
        self.partial(T, five_reset=five)
        self.reading(T, 80, 5, five_reset=five, weekly_reset=weekly)
        self.reconcile(T)
        self.partial(T + 1000, five_reset=five)
        self.reconcile(T + 1000)
        self.assertEqual(self.posture("agy1"), "normal")  # the notice mark survives this
        after = weekly + 60  # the window that was low has reset; it is low again later
        self.partial(after, five_reset=five)
        self.reading(after, 80, 5, five_reset=five, weekly_reset=after + 160 * H)
        self.reconcile(after)
        self.assertEqual(self.posture("agy1"), "conserve")
        self.assertEqual(len(self.notices()), 2)

    def test_a_sibling_rereading_the_low_window_as_recovered_ends_the_episode(self):
        T, H = self.T, self.H
        five, weekly = T + 4 * H, T + 50 * H
        self.partial(T, five_reset=five)
        self.reading(T, 80, 5, five_reset=five, weekly_reset=weekly)
        self.reconcile(T)
        self.partial(T + 400, five_reset=five)
        self.reading(T + 400, 80, 60, five_reset=five, weekly_reset=weekly)  # refilled
        self.reconcile(T + 400)
        self.assertEqual(self.posture("agy1"), "normal")
        self.partial(T + 800, five_reset=five)
        self.reading(T + 800, 80, 5, five_reset=five, weekly_reset=weekly)
        self.reconcile(T + 800)
        self.assertEqual(self.posture("agy1"), "conserve")
        self.assertEqual(len(self.notices()), 2)  # a real recovery, then a new drop

    def test_a_kept_episode_announced_without_an_end_takes_the_outstanding_reset(self):
        # Review 12-10: a low window with no reset gives the announcement no end. Kept
        # open by another window's older low reading, it would suppress for good unless a
        # normal verdict happened to follow that window's reset.
        T, H = self.T, self.H
        five, weekly = T + 40 * H, T + 3 * H

        def mark():
            with closing(self.store.connect()) as db:
                return tuple(db.execute(
                    "SELECT notified_posture,notified_reset FROM native_quota_holds WHERE member_id=?",
                    (self.members["agy1"],),
                ).fetchone())

        # agy1 reads its own five-hour window low with no reset; the sibling reads the
        # weekly window low, with one.
        self.ingest("agy1", None, now=T, windows=[
            {"bucket": "gemini-5h", "remaining": 5, "resets_at": None},
            {"bucket": "gemini-weekly", "remaining": None, "resets_at": None},
        ])
        self.reading(T, 80, 5, five_reset=five, weekly_reset=weekly)
        self.reconcile(T)
        self.assertEqual(mark(), ("conserve", None))
        self.assertEqual(len(self.notices()), 1)
        # Its five-hour window reads fine again and the sibling is quiet: normal, but the
        # weekly window was never read again, so the episode stays open, now with an end.
        self.partial(T + 1000, five_reset=five)
        self.reconcile(T + 1000)
        self.assertEqual(self.posture("agy1"), "normal")
        self.assertEqual(mark(), ("conserve", weekly))
        self.partial(T + 1400, five_reset=five)
        self.reading(T + 1400, 80, 5, five_reset=five, weekly_reset=weekly)
        self.reconcile(T + 1400)
        self.assertEqual(self.posture("agy1"), "conserve")
        self.assertEqual(len(self.notices()), 1)  # before that reset: the same episode
        self.partial(T + 2400, five_reset=five)
        self.reconcile(T + 2400)
        self.assertEqual(self.posture("agy1"), "normal")
        # Nothing is read between the reset and the next low reading.
        after = weekly + 60
        self.partial(after, five_reset=five)
        self.reading(after, 80, 5, five_reset=five, weekly_reset=after + 160 * H)
        self.reconcile(after)
        self.assertEqual(self.posture("agy1"), "conserve")
        self.assertEqual(len(self.notices()), 2)  # a new window: news again

    def test_which_readings_keep_a_low_window_outstanding(self):
        T, H = self.T, self.H
        me = {"provider": "agy", "model": "Gemini 4 Neon"}

        def source(at, remaining, *, reset=T + 9 * H, model="Gemini 4 Neon", bucket="gemini-weekly"):
            window = {"bucket": bucket, "remaining": remaining, "resets_at": reset}
            return {
                "provider": "agy", "model": model, "observed_at": at,
                "snapshot": json.dumps({"windows": [window]}),
            }

        def outstanding(*sources, now=T + 2 * H):
            return self.quota._low_window_until(me, list(sources), now, 7)

        low = source(T, 5)
        self.assertEqual(outstanding(low), T + 9 * H)  # two hours old, its reset still ahead
        # Two low windows: the later reset is when the account stops being low.
        self.assertEqual(
            outstanding(low, source(T, 5, bucket="gemini-5h", reset=T + 12 * H)), T + 12 * H
        )
        self.assertFalse(outstanding(low, now=T + 9 * H))  # the window has reset
        self.assertFalse(outstanding(low, source(T + H, 60)))  # read again: refilled
        self.assertTrue(outstanding(source(T + H, 60), source(T + H + 1, 6)))  # newest wins
        self.assertTrue(outstanding(source(T, 60), source(T, 5)))  # a tie: the lower value
        self.assertFalse(outstanding(source(T, 8)))  # above the line
        self.assertFalse(outstanding(source(T, None)))  # no remainder reported
        self.assertFalse(outstanding(source(T, 5, reset=None)))  # no reset horizon
        self.assertFalse(outstanding(source(T + 3 * H, 5)))  # dated after this verdict
        # A window that does not bind this member, or that its reporter does not use.
        self.assertFalse(outstanding(source(T, 5, bucket="3p-weekly", model="Claude Opus")))
        self.assertFalse(outstanding(source(T, 5, model="Claude Opus")))

    def test_a_new_reset_window_is_announced_again(self):
        T, H = self.T, self.H
        self.reading(T, 80, 5, five_reset=T + 2 * H, weekly_reset=T + 3 * H)
        self.reconcile(T)
        after = T + 3 * H + 60  # the window that made it conserve has reset
        self.reconcile(after)
        self.assertEqual(self.posture(), "unknown")
        self.reading(after + 60, 80, 5, five_reset=after + 5 * H, weekly_reset=after + 170 * H)
        self.reconcile(after + 60)
        self.assertEqual(len(self.notices()), 2)

    def test_a_release_is_still_announced(self):
        T, H = self.T, self.H
        self.reading(T, 0, 50, five_reset=T + 2 * H, weekly_reset=T + 100 * H)
        self.reconcile(T)
        later = T + 2 * H + 120
        self.reading(later, 100, 50, five_reset=later + 5 * H, weekly_reset=T + 100 * H)
        self.reconcile(later)
        bodies = [n["body"] for n in self.notices()]
        self.assertEqual(len(bodies), 2)
        self.assertIn("→ cooldown", bodies[0])
        self.assertIn("→ normal", bodies[1])

    def test_without_the_table_everything_behaves_as_before_and_migrate_adds_it(self):
        with closing(self.store.connect()) as db:
            db.execute("DROP TABLE native_quota_holds")
        T, H = self.T, self.H
        self.reading(T, 80, 1, five_reset=T + 2 * H, weekly_reset=T + 50 * H)
        self.reconcile(T)
        self.assertIsNone(self.shown(T))  # no automatic hold
        rollover = T + 2 * H + 60
        self.reconcile(rollover)
        self.reading(rollover + 60, 100, 1, five_reset=rollover + 5 * H, weekly_reset=T + 50 * H)
        self.reconcile(rollover + 60)
        self.assertEqual(len(self.notices()), 2)  # the old repeat, unchanged
        self.assertIsNotNone(migrate(self.store))  # a verified backup precedes the DDL
        with closing(self.store.connect()) as db:
            self.assertIsNotNone(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_quota_holds'"
                ).fetchone()
            )
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], VERSION)
        self.assertIsNone(migrate(self.store))  # idempotent

    def test_migrate_adds_the_sync_marks_table_to_an_older_ledger(self):
        # The peer_sync digest (task 3d858975) reads it; the DDL lives with the rest here.
        with closing(self.store.connect()) as db:
            db.execute("DROP TABLE peer_sync_marks")
        self.assertIsNotNone(migrate(self.store))
        with closing(self.store.connect()) as db:
            columns = [r["name"] for r in db.execute("PRAGMA table_info(peer_sync_marks)")]
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], VERSION)
        self.assertEqual(columns, ["team_id", "member_id", "synced_at", "acked_at"])
        self.assertIsNone(migrate(self.store))
