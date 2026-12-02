import time
from contextlib import closing

from native_team.availability import Availability
from native_team.outbox import Outbox
from native_team.peer_tasks import PeerTasks
from native_team.quota_store import QuotaStore, native_member_view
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
            now,
            now=now,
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
