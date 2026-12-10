"""Tests for cross-session quota management:
- Split Weekly (14%/7%/1%) vs 5h (7%/1%) watermarks
- Standalone Claude & AGY session capture into enrolled pools
- Codex stdio:// fallback when control socket is absent
- Dynamic resets_at tracking across holds, recovery, and Outbox wake guards
- Dual-channel proactive session alerts (MCP + PreInvocation / UserPromptSubmit hooks)
- Post-reset AGY usage probe
"""

from contextlib import closing
import json
import os
import time
import unittest
import uuid
from unittest.mock import patch

from native_team.availability import Availability
from native_team.claude_quota import capture as capture_claude
from native_team.outbox import Outbox
from native_team.peer_tasks import PeerTasks
from native_team.quota_alerts import (
    agy_pre_invocation_hook,
    attach_mcp_quota_alert,
    claude_prompt_hook,
    evaluate_window_tier,
    window_horizon,
)
from native_team.quota_capture import atomic_json, capture_agy, pseudonym
from native_team.quota_collector import QuotaCollector
from native_team.quota_native import CodexQuotaClient, capture_directory
from native_team.quota_store import QuotaStore, native_member_view
from native_team.recovery import Recovery, process_instance, read_recovery
from native_team.store import TeamError
from test_peers import PeerFixture


def agy_payload(**changes):
    return {
        "conversation_id": "native-test-session",
        "email": "private@example.test",
        "model": {"id": "Gemini 4 Neon"},
        "quota": {
            "gemini-five-hour": {
                "remaining_fraction": 0.08,
                "reset_time": "2030-01-01T00:00:00Z",
            }
        },
        "transcript_path": "/private/must-not-be-copied",
        "conversation_title": "private title",
        "access_token": "must-not-be-copied",
        **changes,
    }


class CrossSessionQuotaTests(PeerFixture):
    def setUp(self):
        super().setUp()
        self.quota = QuotaStore(self.store)
        self.now = time.time()
        self.directory = capture_directory(self.store.state)
        atomic_json(
            self.directory / "config.json",
            {
                "enabled": True,
                "warning_percent": 7,
                "reserve_percent": 14,
                "critical_percent": 1,
                "manage_claude": True,
                "primary_teams": [],
            },
        )
        for alias in self.members:
            self.sync(alias)

    def _write_machine_claude(self):
        path = self.directory / "claude-shared-account.json"
        atomic_json(path, {"scope": "machine"})
        if os.name == "posix":
            os.chmod(path, 0o600)

    def test_split_horizon_classification_and_watermarks(self):
        self.assertEqual(
            window_horizon("claude", {"bucket": "seven_day"}), "weekly"
        )
        self.assertEqual(
            window_horizon("claude", {"bucket": "five_hour"}), "5h"
        )
        self.assertEqual(
            window_horizon("agy", {"bucket": "gemini-weekly"}), "weekly"
        )
        self.assertEqual(
            window_horizon("agy", {"bucket": "gemini-5h"}), "5h"
        )
        self.assertEqual(
            window_horizon(
                "codex", {"bucket": "codex/primary", "duration_minutes": 10080}
            ),
            "weekly",
        )
        self.assertEqual(
            window_horizon(
                "codex", {"bucket": "codex/primary", "duration_minutes": 300}
            ),
            "5h",
        )
        # Weekly uses 14% / 7% / 1%
        self.assertIsNone(evaluate_window_tier("weekly", 14.1))
        self.assertEqual(evaluate_window_tier("weekly", 14.0), "reserve")
        self.assertEqual(evaluate_window_tier("weekly", 7.1), "reserve")
        self.assertEqual(evaluate_window_tier("weekly", 7.0), "conserve")
        self.assertEqual(evaluate_window_tier("weekly", 1.1), "conserve")
        self.assertEqual(evaluate_window_tier("weekly", 1.0), "critical")
        # 5h uses ONLY 7% / 1% (never triggers 14% reserve)
        self.assertIsNone(evaluate_window_tier("5h", 12.0))
        self.assertIsNone(evaluate_window_tier("5h", 7.1))
        self.assertEqual(evaluate_window_tier("5h", 7.0), "conserve")
        self.assertEqual(evaluate_window_tier("5h", 1.0), "critical")

    def test_weekly_14_percent_pauses_non_primary_task_dispatch_while_5h_does_not(self):
        tasks = PeerTasks(self.peers)
        key = (self.directory / "identity.key").read_bytes()
        acct = pseudonym(key, "agy-account", "owner@example.test")
        # 5h at 10% (<=14% but 5h!) + Weekly at 50%: task creation & claim SUCCEED!
        self.quota.ingest(
            self.members["agy1"],
            "src-agy1",
            "conn-agy1",
            "sess-agy1",
            "Gemini 4 Neon",
            {
                "provider": "agy",
                "source": "agy native statusline",
                "account_key": acct,
                "windows": [
                    {
                        "bucket": "gemini-5h",
                        "remaining": 10,
                        "resets_at": self.now + 1800,
                        "disabled": False,
                    },
                    {
                        "bucket": "gemini-weekly",
                        "remaining": 50,
                        "resets_at": self.now + 86400 * 4,
                        "disabled": False,
                    },
                ],
            },
            self.now,
            self.now,
            now=self.now,
        )
        created = tasks.create(
            self.members["code2"],
            self.team["id"],
            "agy1",
            "code3",
            "Burst allowed",
            "Done",
            "task-5h-ok",
        )
        self.sync("agy1")
        claimed = tasks.take(self.members["agy1"], self.team["id"])
        self.assertEqual(claimed["id"], created["id"])

        # Now Weekly drops to 13.5% (<=14%):
        # 1. Existing in-flight 'working' task can STILL be resumed & reported!
        # 2. Brand-new task dispatch on non-primary team is paused!
        self.quota.ingest(
            self.members["agy1"],
            "src-agy1",
            "conn-agy1",
            "sess-agy1",
            "Gemini 4 Neon",
            {
                "provider": "agy",
                "source": "agy native statusline",
                "account_key": acct,
                "windows": [
                    {
                        "bucket": "gemini-5h",
                        "remaining": 60,
                        "resets_at": self.now + 1800,
                        "disabled": False,
                    },
                    {
                        "bucket": "gemini-weekly",
                        "remaining": 13.5,
                        "resets_at": self.now + 86400 * 3,
                        "disabled": False,
                    },
                ],
            },
            self.now + 5,
            self.now + 5,
            now=self.now + 5,
        )
        resumed = tasks.take(self.members["agy1"], self.team["id"])
        self.assertEqual(resumed["id"], created["id"])
        with self.assertRaisesRegex(TeamError, "Weekly quota pool.*reserve"):
            tasks.create(
                self.members["code2"],
                self.team["id"],
                "agy1",
                "code3",
                "New background work",
                "Done",
                "task-weekly-blocked",
            )
        # Marking this team as primary exempts it from the 14% reserve gate.
        atomic_json(
            self.directory / "config.json",
            {
                "enabled": True,
                "warning_percent": 7,
                "reserve_percent": 14,
                "critical_percent": 1,
                "manage_claude": True,
                "primary_teams": [self.team["id"]],
            },
        )
        allowed = tasks.create(
            self.members["code2"],
            self.team["id"],
            "agy1",
            "code3",
            "Primary team work",
            "Done",
            "task-primary-allowed",
        )
        self.assertEqual(allowed["state"], "ready")

    def test_standalone_claude_and_agy_windows_feed_enrolled_pools_and_claude_auto_policy(self):
        self._write_machine_claude()
        claude_session = str(uuid.uuid4())
        claude_member = self.store.join(
            "claude", "claude-history", self.root, claude_session
        )["id"]
        team2 = self.peers.create(
            self.members["agy1"],
            "Claude team",
            "Shared quota",
            ["agy1", "claude-history"],
            "claude-team",
        )
        t0 = self.now - 40
        collector = QuotaCollector(self.store)
        if os.name == "posix":
            # Standalone unenrolled Claude session reports 6% weekly (<=7% conserve)
            standalone_uuid = str(uuid.uuid4())
            capture_claude(
                {
                    "session_id": standalone_uuid,
                    "model": {"id": "claude-opus-5"},
                    "rate_limits": {
                        "five_hour": {"used_percentage": 20, "resets_at": self.now + 3600},
                        "seven_day": {"used_percentage": 94, "resets_at": self.now + 86400},
                    },
                },
                self.store.state,
                now=t0,
            )
            # Must NOT pollute claude-*.json enrolled session files!
            self.assertEqual(
                [
                    p.name
                    for p in self.directory.glob("claude-*.json")
                    if p.name != "claude-shared-account.json"
                ],
                [],
            )
            self.assertTrue((self.directory / "standalone-claude.json").is_file())

            collector.collect_claude()
            self.quota.reconcile(now=t0 + 1, threshold=7, include_claude=True)
            av = Availability(self.store).get(claude_member)
            self.assertEqual(av["posture"], "conserve")
            self.assertFalse(av["held"])

            # Now standalone Claude hits 100% used (0% remaining) -> enrolled Claude enters cooldown!
            capture_claude(
                {
                    "session_id": standalone_uuid,
                    "model": {"id": "claude-opus-5"},
                    "rate_limits": {
                        "five_hour": {"used_percentage": 25, "resets_at": self.now + 3600},
                        "seven_day": {"used_percentage": 100, "resets_at": self.now + 86400},
                    },
                },
                self.store.state,
                now=t0 + 20,
            )
            collector.collect_claude()
            self.quota.reconcile(now=t0 + 21, threshold=7, include_claude=True)
            self.assertTrue(Availability(self.store).get(claude_member)["held"])
        else:
            # Portable direct-ingest check for non-POSIX platforms (Windows).
            self.quota.ingest(
                claude_member,
                "claude-direct",
                "claude-conn",
                "claude-sess",
                "claude-opus-5",
                {
                    "provider": "claude",
                    "source": "Claude Code native statusLine",
                    "account_key": None,
                    "windows": [
                        {
                            "bucket": "seven_day",
                            "remaining": 0,
                            "resets_at": self.now + 86400,
                            "observed_at": t0 + 20,
                        }
                    ],
                },
                t0 + 20,
                t0 + 20,
                now=t0 + 20,
            )
            self.quota.reconcile(now=t0 + 21, threshold=7, include_claude=True)
            self.assertTrue(Availability(self.store).get(claude_member)["held"])

        # Standalone AGY window on the same email updates enrolled idle AGY member!
        key = (self.directory / "identity.key").read_bytes()
        acct = pseudonym(key, "agy-account", "private@example.test")
        self.quota.ingest(
            self.members["agy1"],
            "src-agy1",
            "conn-agy1",
            "sess-agy1",
            "Gemini 4 Carbon",
            {
                "provider": "agy",
                "source": "agy native statusline",
                "account_key": acct,
                "session_key": "sess-agy1",
                "model": "Gemini 4 Carbon",
                "windows": [
                    {
                        "bucket": "gemini-weekly",
                        "remaining": 40,
                        "resets_at": self.now + 86400,
                        "disabled": False,
                    }
                ],
            },
            t0,
            t0,
            now=t0,
        )
        atomic_json(
            self.directory / "runtimes.json",
            {"enabled": True, "updated": t0 + 25, "runtimes": {}},
        )
        res = capture_agy(
            agy_payload(
                quota={
                    "gemini-weekly": {
                        "remaining_fraction": 0.05,
                        "reset_time": self.now + 86400,
                    }
                }
            ),
            self.store.state,
            runtime="standalone-window",
            now=t0 + 30,
        )
        self.assertEqual(res, "unassociated")
        self.assertEqual(list(self.directory.glob("agy-*.json")), [])
        with patch(
            "native_team.quota_collector.publish_runtimes", return_value={}
        ):
            collector.collect_agy()
        self.quota.reconcile(now=t0 + 31, threshold=7)
        self.assertEqual(
            Availability(self.store).get(self.members["agy1"])["posture"], "conserve"
        )
        self.assertIsNotNone(team2)

    @unittest.skipUnless(os.name == "posix", "the Claude status-line capture is POSIX only")
    def test_a_claude_lane_whose_status_line_omits_the_low_window_is_announced_once(self):
        # Live 12-09: claude-academia's status line carried no five-hour window. With the
        # sibling that reported 3% fresh it was "conserve"; five minutes after that sibling
        # went quiet its own reading said "normal", which ended the announced episode, and
        # the sibling's next repaint announced it again: four notices in two hours.
        self._write_machine_claude()
        sessions = {alias: str(uuid.uuid4()) for alias in ("claude-history", "claude-rules")}
        lanes = {
            alias: self.store.join("claude", alias, self.root, session)["id"]
            for alias, session in sessions.items()
        }
        self.peers.create(
            self.members["agy1"], "Claude team", "Shared quota", ["agy1", *sessions], "claude-pair"
        )
        collector = QuotaCollector(self.store)
        five, week = self.now + 3600, self.now + 3 * 86400

        def paint(alias, now):
            limits = {"seven_day": {"used_percentage": 50, "resets_at": week}}
            if alias == "claude-history":  # only this lane reports the five-hour window
                limits["five_hour"] = {"used_percentage": 97, "resets_at": five}
            capture_claude(
                {"session_id": sessions[alias], "model": {"id": "claude-opus-5"}, "rate_limits": limits},
                self.store.state,
                now=now,
            )

        def settle(now):
            collector.collect_claude()
            self.quota.reconcile(now=now, threshold=7, include_claude=True)
            with closing(self.store.connect()) as db:
                return db.execute(
                    "SELECT posture FROM native_quota_policy WHERE member_id=?",
                    (lanes["claude-rules"],),
                ).fetchone()["posture"]

        def notices():
            with closing(self.store.connect()) as db:
                return db.execute(
                    "SELECT count(*) FROM peer_messages WHERE kind='quota'"
                ).fetchone()[0]

        t0 = self.now - 5000
        paint("claude-history", t0)
        paint("claude-rules", t0)
        self.assertEqual(settle(t0 + 1), "conserve")
        self.assertEqual(notices(), 1)  # one notice names both lanes
        for step in (1, 2, 3):
            quiet = t0 + step * 1000  # claude-history has not repainted for over five minutes
            paint("claude-rules", quiet)
            self.assertEqual(settle(quiet + 1), "normal")
            back = quiet + 400
            paint("claude-history", back)
            paint("claude-rules", back)
            self.assertEqual(settle(back + 1), "conserve")
        self.assertEqual(notices(), 1)

    def test_dynamic_resets_at_tracking_and_outbox_premature_wake_guard(self):
        key = (self.directory / "identity.key").read_bytes()
        acct = pseudonym(key, "codex-account", "codex-acct")
        initial_reset = self.now + 1800
        shifted_later_reset = self.now + 3600

        def ingest_codex(alias, rem, reset_ts, at, ordinary=True):
            self.quota.ingest(
                self.members[alias],
                f"src-{alias}",
                f"conn-{alias}",
                f"sess-{alias}",
                "gpt-6.2",
                {
                    "provider": "codex",
                    "source": "Codex native account/rateLimits/read",
                    "account_key": acct,
                    "ordinary_allowed": ordinary,
                    "windows": [
                        {
                            "bucket": "codex/primary",
                            "group": "codex",
                            "model": "",
                            "remaining": rem,
                            "resets_at": reset_ts,
                            "duration_minutes": 10080,
                            "blocked": not ordinary,
                            "disabled": False,
                        }
                    ],
                },
                at,
                at,
                now=at,
            )

        # 1. Session hits 1% and proactively self-holds until initial_reset
        t_hold = time.time()
        ingest_codex("code2", 1, initial_reset, t_hold - 2, ordinary=True)
        self.quota.reconcile(now=t_hold - 1, threshold=7)
        av_svc = Availability(self.store)
        cur = av_svc.get(self.members["code2"])
        av_svc.set(
            self.members["code2"],
            cur["revision"],
            "cooldown",
            "Proactive 1% checkpoint hold",
            initial_reset,
        )
        # 2. Provider dynamically shifts resets_at LATER while bucket is still at 1%!
        after_hold = time.time() + 1
        ingest_codex("code3", 1, shifted_later_reset, after_hold, ordinary=True)
        self.quota.reconcile(now=after_hold + 1, threshold=7)
        updated = av_svc.get(self.members["code2"])
        self.assertEqual(updated["resume_after"], shifted_later_reset)

        # 3. Also verify Outbox guard when an explicit hold's resume_after expires 20m BEFORE live resets_at!
        av_svc.set(
            self.members["code4"],
            0,
            "cooldown",
            "Early estimated resume",
            time.time() - 60,  # already elapsed!
        )
        t_guard = time.time() + 2
        ingest_codex("code4", 0, t_guard + 1200, t_guard, ordinary=False)
        self.peers.message(
            self.members["agy1"],
            self.team["id"],
            "direct",
            "Wake after true reset",
            "msg-guard",
            ["code4"],
        )
        outbox = Outbox(self.store)
        # Must NOT wake early while live resets_at is still 20m in the future!
        self.assertIsNone(outbox.reserve_notice(self.members["code4"]))

        # 4. Also verify dynamic resets_at tracking in AGY Recovery across same-account sources!
        agy_acct = pseudonym(key, "agy-account", "agy-acct")
        for alias, rst, at in (
            ("agy1", self.now + 600, self.now),
            ("agy2", self.now + 240, self.now + 5),  # reset shifted EARLIER!
        ):
            self.quota.ingest(
                self.members[alias],
                f"src-{alias}",
                f"conn-{alias}",
                f"sess-{alias}",
                "Gemini 4 Neon",
                {
                    "provider": "agy",
                    "source": "agy native statusline",
                    "account_key": agy_acct,
                    "windows": [
                        {
                            "bucket": "gemini-5h",
                            "remaining": 0,
                            "resets_at": rst,
                            "disabled": False,
                        }
                    ],
                },
                at,
                at,
                now=at,
            )
        self.quota.reconcile(now=self.now + 6, threshold=7)
        rec = Recovery(self.store)
        rec.reconcile(
            now=self.now + 6,
            watches={
                self.members["agy1"]: [
                    process_instance() or "portable-watch-instance"
                ]
            },
        )
        with closing(self.store.connect()) as db:
            r_state = read_recovery(db, self.members["agy1"])
        # due_at tracks agy2's fresher shifted reset (now + 240 + 90s grace = now + 330)!
        self.assertEqual(r_state["due_at"], self.now + 330)

    def test_dual_channel_proactive_alerts_deduplicate_and_escalate_14_7_1(self):
        key = (self.directory / "identity.key").read_bytes()
        sess_key = pseudonym(key, "agy-session", "conv-123")
        acct = pseudonym(key, "agy-account", "user@example.test")

        def set_weekly(rem, reset_ts, at):
            self.quota.ingest(
                self.members["agy1"],
                "src-agy1",
                "conn-agy1",
                sess_key,
                "Gemini 4 Carbon",
                {
                    "provider": "agy",
                    "source": "agy native statusline",
                    "account_key": acct,
                    "session_key": sess_key,
                    "model": "Gemini 4 Carbon",
                    "windows": [
                        {
                            "bucket": "gemini-weekly",
                            "remaining": rem,
                            "resets_at": reset_ts,
                            "disabled": False,
                        }
                    ],
                },
                at,
                at,
                now=at,
            )

        rst = self.now + 86400 * 2
        set_weekly(13.8, rst, self.now)
        r1 = attach_mcp_quota_alert(
            self.store.state, self.members["agy1"], {"ok": True}, now=self.now + 1
        )
        self.assertEqual(r1["quota_alert"]["tier"], "reserve")
        # Immediate repeat at same tier is deduplicated (no spam)!
        r1_dup = attach_mcp_quota_alert(
            self.store.state, self.members["agy1"], {"ok": True}, now=self.now + 2
        )
        self.assertNotIn("quota_alert", r1_dup)

        # Escalation to <=7% fires conserve!
        set_weekly(6.5, rst, self.now + 10)
        r2 = attach_mcp_quota_alert(
            self.store.state, self.members["agy1"], {"ok": True}, now=self.now + 11
        )
        self.assertEqual(r2["quota_alert"]["tier"], "conserve")

        # Escalation to <=1% fires critical checkpoint instruction!
        set_weekly(0.9, rst, self.now + 20)
        r3 = attach_mcp_quota_alert(
            self.store.state, self.members["agy1"], {"ok": True}, now=self.now + 21
        )
        self.assertEqual(r3["quota_alert"]["tier"], "critical")
        self.assertIn("team_availability", r3["quota_alert"]["proactive_action"])

        # Channel 2 AGY PreInvocation hook: fires at invocationNum == 0 once, silent at invocationNum > 0
        h_skip = agy_pre_invocation_hook(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 1,
                "conversationId": "conv-123",
            },
            self.store.state,
            now=self.now + 22,
        )
        self.assertEqual(h_skip, {})
        h_fire = agy_pre_invocation_hook(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-123",
            },
            self.store.state,
            now=self.now + 22,
        )
        self.assertIn("injectSteps", h_fire)
        h_dup = agy_pre_invocation_hook(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-123",
            },
            self.store.state,
            now=self.now + 23,
        )
        self.assertEqual(h_dup, {})

        # Channel 2 Claude UserPromptSubmit hook on standalone Claude observation
        if os.name == "posix":
            self._write_machine_claude()
            c_uuid = str(uuid.uuid4())
            capture_claude(
                {
                    "session_id": c_uuid,
                    "rate_limits": {
                        "seven_day": {"used_percentage": 99.2, "resets_at": rst}
                    },
                },
                self.store.state,
                now=self.now + 25,
            )
            ch1 = claude_prompt_hook(
                {"session_id": c_uuid}, self.store.state, now=self.now + 26
            )
            self.assertIn("hookSpecificOutput", ch1)
            self.assertEqual(
                claude_prompt_hook(
                    {"session_id": c_uuid}, self.store.state, now=self.now + 27
                ),
                {},
            )

    def test_codex_stdio_fallback_and_post_reset_agy_probe(self):
        # 1. CodexQuotaClient falls back to stdio:// when app-server-control.sock is missing
        missing_sock = self.root / "app-server-control.sock"
        client = CodexQuotaClient(missing_sock)
        with patch.object(
            client,
            "_read_stdio",
            return_value=(
                {
                    "provider": "codex",
                    "source": "Codex native account/rateLimits/read",
                    "account_key": "c" * 64,
                    "ordinary_allowed": True,
                    "windows": [],
                },
                [{"member_id": self.members["code2"], "model": "gpt-6", "session_key": "s1"}],
            ),
        ) as mocked_stdio:
            meta, bindings = client.read(
                [{"id": self.members["code2"], "native_id": "t1"}], b"k" * 32
            )
        self.assertTrue(mocked_stdio.called)
        self.assertEqual(len(bindings), 1)
        self.assertTrue(meta["ordinary_allowed"])

        # 2. Post-reset AGY probe clears idle AGY cooldown after resets_at passes
        key = (self.directory / "identity.key").read_bytes()
        acct = pseudonym(key, "agy-account", "probe@example.test")
        past_reset = self.now - 30
        self.quota.ingest(
            self.members["agy1"],
            "src-agy1",
            "conn-agy1",
            "sess-agy1",
            "Gemini 4 Neon",
            {
                "provider": "agy",
                "source": "agy native statusline",
                "account_key": acct,
                "session_key": "sess-agy1",
                "model": "Gemini 4 Neon",
                "windows": [
                    {
                        "bucket": "gemini-5h",
                        "remaining": 0,
                        "resets_at": past_reset,
                        "disabled": False,
                    }
                ],
            },
            past_reset - 60,
            past_reset - 60,
            now=past_reset - 60,
        )
        self.quota.reconcile(now=past_reset - 59, threshold=7)
        self.assertTrue(Availability(self.store).get(self.members["agy1"])["held"])

        collector = QuotaCollector(self.store)
        fake_usage = {
            "command": {
                "data": {
                    "email": "probe@example.test",
                    "groups": [
                        {
                            "name": "Gemini",
                            "buckets": [
                                {
                                    "id": "gemini-5h",
                                    "remaining_fraction": 1.0,
                                    "reset_time": self.now + 18000,
                                    "disabled": False,
                                }
                            ],
                        }
                    ],
                }
            }
        }
        with (
            patch("native_team.quota_collector.publish_runtimes", return_value={}),
            patch.object(collector, "_find_agy_binary", return_value="/usr/bin/agy"),
            patch.object(collector, "_run_agy_usage_json", return_value=fake_usage),
        ):
            collector.collect_agy()
        self.quota.reconcile(now=time.time(), threshold=7)
        av_after = Availability(self.store).get(self.members["agy1"])
        self.assertFalse(av_after["held"])
        self.assertEqual(av_after["posture"], "normal")


if __name__ == "__main__":
    unittest.main()
