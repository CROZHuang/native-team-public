"""Stage B tests: per-window quota evidence across capture, collector, reconcile,
holds, recovery, probes, and restart replay.

Covers:
- A1-A10: NEWLY_EXHAUSTED_ROWS through both capture and collector gates
- B1-B15: mixed-window readings, own-vs-sibling scope, mixed generations, post-reset
  undated 100%, per-bucket holder isolation, Rule 4 guards, deterministic 6-permutation
  generation anchor, first-hand metadata / same-model span extension + replay, account
  boundaries (A -> absent -> B + restart), Q2 undated staleness/alternation, legacy fallback
- Revision 2 #1: mixed reset metadata (dated 80% vs fresh undated 0% in both arrival
  orders + positive control; stale undated 0%@100 replaced by fresh 50%@401)
- C5: standalone Claude per-bucket merge
- D1-D4: human hold preservation, expired hold veto (helper + public reconcile + positive
  control at 250 and 800), critical hold preservation, mixed-row post-reset probe,
  mixed-row cooldown reset & recovery tracking, and per-window standalone alert staleness.
"""

from contextlib import closing
import hashlib
import itertools
import json
import os
from pathlib import Path
import shutil
import time
import unittest
from unittest.mock import patch
import uuid

from native_team.availability import Availability, read_availability
from native_team.claude_quota import capture as capture_claude
from native_team.peers import PeerStore
from native_team.quota_alerts import agy_pre_invocation_hook
from native_team import quota_capture as _qc
from native_team.quota_capture import (
    atomic_json,
    capture_agy,
    pseudonym,
    read_json,
)
from native_team import quota_collector as _qcol
from native_team.quota_collector import QuotaCollector, set_enabled
from native_team.quota_native import capture_directory
from native_team.quota_store import (
    HOLD_GRACE_SECONDS,
    QuotaStore,
    expired_release_evidence,
    latest_model_span,
    source_view,
)
from native_team.recovery import Recovery, process_instance, read_recovery
from native_team.schema import migrate
from native_team.store import Store, TeamError
from native_team.workbench_quota import project_windows
from test_model_history import all_switches
from test_quota_store import QuotaFixture


def _agy_payload(
    *,
    conv="standalone-conv",
    email="owner@example.test",
    model="Gemini 4 Neon",
    quota=None,
):
    payload = {
        "conversation_id": conv,
        "model": {"id": model},
        "quota": quota if quota is not None else {},
    }
    if email is not None:
        payload["email"] = email
    return payload


class PerWindowPrimitiveTests(unittest.TestCase):
    """Pure boundary, generation-anchor, and mixed-reset primitive tests (portable)."""

    def _require(self, name):
        fn = getattr(_qc, name, None)
        if fn is None:
            self.fail(f"Stage B helper quota_capture.{name} not present")
        return fn

    def test_predicates_enforce_exact_boundaries(self):
        FRESH_WINDOW_SECONDS = self._require("FRESH_WINDOW_SECONDS")
        window_has_reset = self._require("window_has_reset")
        window_ended = self._require("window_ended")
        window_valid_time = self._require("window_valid_time")
        window_fresh_age = self._require("window_fresh_age")
        window_exhausted = self._require("window_exhausted")
        window_unexpired_restrictive = self._require("window_unexpired_restrictive")
        now = 10_000.0
        self.assertFalse(window_has_reset({"resets_at": None}))
        self.assertFalse(window_has_reset({"resets_at": 0}))
        self.assertFalse(window_has_reset({"resets_at": -5}))
        self.assertTrue(window_has_reset({"resets_at": 1}))

        # resets_at == now IS ended; now + 1 is still active.
        self.assertTrue(window_ended({"resets_at": now}, now))
        self.assertFalse(window_ended({"resets_at": now + 1}, now))
        self.assertFalse(window_ended({"resets_at": None}, now))

        # age == 300 IS stale; age == 299 is fresh; future > now is invalid.
        self.assertTrue(window_valid_time(now, now))
        self.assertFalse(window_valid_time(now + 0.1, now))
        self.assertFalse(window_valid_time(-1, now))
        self.assertTrue(window_fresh_age(now - FRESH_WINDOW_SECONDS + 1, now))
        self.assertFalse(window_fresh_age(now - FRESH_WINDOW_SECONDS, now))
        self.assertFalse(window_fresh_age(now + 1, now))

        # Exhausted: enabled 0% or blocked=True only.
        self.assertTrue(window_exhausted({"remaining": 0, "disabled": False}))
        self.assertTrue(window_exhausted({"remaining": 80, "blocked": True, "disabled": False}))
        self.assertFalse(window_exhausted({"remaining": 0, "disabled": True}))
        self.assertFalse(window_exhausted({"remaining": None, "amount": 0, "disabled": False}))
        self.assertFalse(window_exhausted({"remaining": 5e-7, "disabled": False}))

        # Own-row unexpired restrictive: dated > now or fresh undated.
        self.assertTrue(
            window_unexpired_restrictive(
                {"remaining": 5, "resets_at": now + 1, "disabled": False},
                now - 5000,
                now,
            )
        )
        self.assertFalse(
            window_unexpired_restrictive(
                {"remaining": 5, "resets_at": now, "disabled": False},
                now - 10,
                now,
            )
        )
        self.assertTrue(
            window_unexpired_restrictive(
                {"remaining": 0, "resets_at": None, "disabled": False},
                now - FRESH_WINDOW_SECONDS + 1,
                now,
            )
        )
        self.assertFalse(
            window_unexpired_restrictive(
                {"remaining": 0, "resets_at": None, "disabled": False},
                now - FRESH_WINDOW_SECONDS,
                now,
            )
        )

    def test_b11_generation_anchor_is_deterministic_across_all_six_permutations(self):
        WINDOW_MATCH_SECONDS = self._require("WINDOW_MATCH_SECONDS")
        pick_best_window = self._require("pick_best_window")
        now = 210.0
        items = [
            {
                "window": {"bucket": "gemini-weekly", "remaining": 1, "resets_at": 2000, "disabled": False},
                "w_at": 200.0,
                "source_id": "src-1",
            },
            {
                "window": {"bucket": "gemini-weekly", "remaining": 5, "resets_at": 2200, "disabled": False},
                "w_at": 200.0,
                "source_id": "src-2",
            },
            {
                "window": {"bucket": "gemini-weekly", "remaining": 9, "resets_at": 2400, "disabled": False},
                "w_at": 200.0,
                "source_id": "src-3",
            },
        ]
        # anchor=2400, band=[2100,2400] -> (2200, 5%) beats (2400, 9%) in all 6 orders.
        for order in itertools.permutations(items):
            winner = pick_best_window(order, now=now, tolerance=WINDOW_MATCH_SECONDS)
            self.assertEqual(
                (winner["window"]["resets_at"], winner["window"]["remaining"], winner["source_id"]),
                (2200, 5, "src-2"),
            )
        # Equal-reset restrictive tie (5% vs 9%) in both orders -> 5%.
        tie = [
            {"window": {"bucket": "b", "remaining": 5, "resets_at": 2400, "disabled": False}, "w_at": 200.0, "source_id": "s-low"},
            {"window": {"bucket": "b", "remaining": 9, "resets_at": 2400, "disabled": False}, "w_at": 200.0, "source_id": "s-high"},
        ]
        for order in (tie, list(reversed(tie))):
            winner = pick_best_window(order, now=now)
            self.assertEqual((winner["window"]["remaining"], winner["source_id"]), (5, "s-low"))

    def test_revision2_1_mixed_reset_metadata_preserves_fresh_undated_zero_both_orders(self):
        merge_windows = self._require("merge_windows")
        pick_best_window = self._require("pick_best_window")
        now = 210.0
        dated = {"bucket": "gemini-weekly", "remaining": 80, "resets_at": 1000, "disabled": False, "observed_at": 200.0}
        for zero_at in (200.0, 205.0):
            undated_zero = {
                "bucket": "gemini-weekly",
                "remaining": 0,
                "resets_at": None,
                "disabled": False,
                "observed_at": zero_at,
            }
            with self.subTest(zero_at=zero_at):
                # Write gate (merge_windows) in both arrival orders.
                m1, _, ch1 = merge_windows(
                    [undated_zero], [dated], incoming_at=zero_at, held_at=200.0, now=now
                )
                self.assertTrue(ch1)
                self.assertEqual((m1[0]["remaining"], m1[0]["resets_at"], m1[0]["observed_at"]), (0, None, zero_at))

                m2, _, ch2 = merge_windows(
                    [dated], [undated_zero], incoming_at=200.0, held_at=zero_at, now=now
                )
                self.assertFalse(ch2)
                self.assertEqual((m2[0]["remaining"], m2[0]["resets_at"], m2[0]["observed_at"]), (0, None, zero_at))

                # Multi-source read gate (pick_best_window) in both input orders.
                c_pos = {"window": dated, "w_at": 200.0, "source_id": "s-pos"}
                c_zero = {"window": undated_zero, "w_at": zero_at, "source_id": "s-zero"}
                for order in ([c_pos, c_zero], [c_zero, c_pos]):
                    best = pick_best_window(order, now=now)
                    self.assertEqual(
                        (best["window"]["remaining"], best["window"]["resets_at"], best["w_at"], best["source_id"]),
                        (0, None, zero_at, "s-zero"),
                    )

        # Positive-only control yields dated 80%@200.
        best_pos = pick_best_window(
            [{"window": dated, "w_at": 200.0, "source_id": "s-pos"}], now=now
        )
        self.assertEqual((best_pos["window"]["remaining"], best_pos["window"]["resets_at"]), (80, 1000))

    def test_revision2_1_stale_undated_zero_replaced_by_fresh_other_holder_at_401(self):
        merge_windows = self._require("merge_windows")
        held_zero = {"bucket": "gemini-weekly", "remaining": 0, "resets_at": None, "disabled": False, "observed_at": 100.0}
        # Still fresh at 399: other holder's 50% is refused.
        inc_399 = {"bucket": "gemini-weekly", "remaining": 50, "resets_at": None, "disabled": False, "observed_at": 399.0}
        m_399, h_399, ch_399 = merge_windows(
            [inc_399],
            [held_zero],
            incoming_at=399.0,
            held_at=100.0,
            incoming_session="S2",
            held_holders={"gemini-weekly": "S1"},
            allow_same_session_rise=True,
            now=399.0,
        )
        self.assertFalse(ch_399)
        self.assertEqual((m_399[0]["remaining"], m_399[0]["observed_at"], h_399["gemini-weekly"]), (0, 100.0, "S1"))

        # Stale at 401 (and exact boundary 400): fresh other-holder 50% replaces stale zero.
        for stamp in (400.0, 401.0):
            inc = {"bucket": "gemini-weekly", "remaining": 50, "resets_at": None, "disabled": False, "observed_at": stamp}
            m, h, ch = merge_windows(
                [inc],
                [held_zero],
                incoming_at=stamp,
                held_at=100.0,
                incoming_session="S2",
                held_holders={"gemini-weekly": "S1"},
                allow_same_session_rise=True,
                now=stamp,
            )
            self.assertTrue(ch, stamp)
            self.assertEqual((m[0]["remaining"], m[0]["observed_at"], h["gemini-weekly"]), (50, stamp, "S2"))

        # Stale undated 0%@100 also accepts a genuinely newer dated reading at 401,
        # but rejects an older dated reading at 50.
        dated_new = {"bucket": "gemini-weekly", "remaining": 80, "resets_at": 1000, "disabled": False, "observed_at": 401.0}
        m_new, _, ch_new = merge_windows([dated_new], [held_zero], incoming_at=401.0, held_at=100.0, now=401.0)
        self.assertTrue(ch_new)
        self.assertEqual((m_new[0]["remaining"], m_new[0]["resets_at"], m_new[0]["observed_at"]), (80, 1000, 401.0))

        dated_old = {"bucket": "gemini-weekly", "remaining": 80, "resets_at": 1000, "disabled": False, "observed_at": 50.0}
        m_old, _, ch_old = merge_windows([dated_old], [held_zero], incoming_at=50.0, held_at=100.0, now=401.0)
        self.assertFalse(ch_old)
        self.assertEqual((m_old[0]["remaining"], m_old[0]["observed_at"]), (0, 100.0))

    def test_rule4_guards_and_b8_b9_b10_select_window(self):
        select_window = self._require("select_window")
        now = 500.0
        w_reset = 5000.0
        cur_5 = {"bucket": "gemini-weekly", "remaining": 5, "resets_at": w_reset, "disabled": False}
        inc_60 = {"bucket": "gemini-weekly", "remaining": 60, "resets_at": w_reset, "disabled": False}

        # B8a: same non-empty holder with inc_at > cur_at revises upward.
        self.assertEqual(
            select_window(
                inc_60, cur_5, inc_at=200, cur_at=100, inc_session="S1", cur_session="S1",
                allow_same_session_rise=True, now=now
            ),
            "inc",
        )
        # B8b: older replay 5%@100 cannot undo 60%@200.
        self.assertEqual(
            select_window(
                cur_5, inc_60, inc_at=100, cur_at=200, inc_session="S1", cur_session="S1",
                allow_same_session_rise=True, now=now
            ),
            "cur",
        )
        # B8c: same holder sending unknown/disabled/amount cannot clear enabled 0%.
        cur_0 = {"bucket": "gemini-weekly", "remaining": 0, "resets_at": w_reset, "disabled": False}
        for bad in (
            {"bucket": "gemini-weekly", "remaining": None, "amount": None, "resets_at": w_reset, "disabled": False},
            {"bucket": "gemini-weekly", "remaining": 0, "amount": None, "resets_at": w_reset, "disabled": True},
            {"bucket": "gemini-weekly", "remaining": None, "amount": 50, "resets_at": w_reset, "disabled": False},
        ):
            self.assertEqual(
                select_window(
                    bad, cur_0, inc_at=200, cur_at=100, inc_session="S1", cur_session="S1",
                    allow_same_session_rise=True, now=now
                ),
                "cur",
                bad,
            )
        # B8d: two missing/empty session_keys NEVER match for Rule 4.
        for missing in (None, ""):
            self.assertEqual(
                select_window(
                    inc_60, cur_5, inc_at=200, cur_at=100, inc_session=missing, cur_session=missing,
                    allow_same_session_rise=True, now=now
                ),
                "cur",
            )
        # B9: disabled 0% over tiny 5e-7% keeps 5e-7%.
        cur_tiny = {"bucket": "gemini-5h", "remaining": 5e-7, "resets_at": w_reset, "disabled": False}
        inc_dis = {"bucket": "gemini-5h", "remaining": 0, "resets_at": w_reset, "disabled": True}
        self.assertEqual(
            select_window(inc_dis, cur_tiny, inc_at=200, cur_at=100, now=now), "cur"
        )
        # B10: exact boundary resets_at == now is rejected.
        inc_ended = {"bucket": "gemini-5h", "remaining": 0, "resets_at": now, "disabled": False}
        self.assertEqual(
            select_window(inc_ended, cur_5, inc_at=now, cur_at=100, now=now), "cur"
        )


class StageBEndToEndTests(QuotaFixture):
    """End-to-end tests through capture, collector, reconcile, holds, recovery, and alerts."""

    def setUp(self):
        super().setUp()
        self.directory = capture_directory(self.store.state)
        self.key = (self.directory / "identity.key").read_bytes()
        set_enabled(self.store.state, True)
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

    def _acct(self, email="owner@example.test"):
        return pseudonym(self.key, "agy-account", email.casefold())

    def _row(self, alias):
        with closing(self.store.connect()) as db:
            return db.execute(
                "SELECT * FROM native_quota_sources WHERE member_id=?",
                (self.members[alias],),
            ).fetchone()

    def _windows_by_bucket(self, alias):
        row = self._row(alias)
        return {w["bucket"]: w for w in json.loads(row["snapshot"])["windows"]}

    def _policy_row(self, alias):
        with closing(self.store.connect()) as db:
            return db.execute(
                "SELECT * FROM native_quota_policy WHERE member_id=?",
                (self.members[alias],),
            ).fetchone()

    def _set_runtimes(self, updated, runtimes=None):
        atomic_json(
            self.directory / "runtimes.json",
            {"enabled": True, "updated": updated, "runtimes": runtimes or {}},
        )

    def _collect_agy(self, collector, now, runtimes=None):
        with patch(
            "native_team.quota_collector.publish_runtimes",
            return_value=runtimes or {},
        ):
            collector.collect_agy(now=now)

    def _write_standalone_agy(self, account_key, observed_at, received_at, windows, *, session_key="sess-other", model="Gemini 4 Neon", holders=None):
        entry = {
            "observed_at": observed_at,
            "received_at": received_at,
            "metadata": {
                "provider": "agy",
                "source": "agy native statusline",
                "account_key": account_key,
                "session_key": session_key,
                "model": model,
                "windows": windows,
            },
        }
        if holders is not None:
            entry["holders"] = holders
        path = self.directory / "standalone-agy.json"
        atomic_json(path, {"version": 1, "accounts": {account_key: entry}})
        if os.name == "posix":
            os.chmod(path, 0o600)

    def _seed_enrolled_agy(self, alias, at, windows, *, email="owner@example.test", model="Gemini 4 Neon", session="sess-agy1", conn="conn-agy1"):
        acct = self._acct(email) if email is not None else None
        self.quota.ingest(
            self.members[alias],
            f"src-{alias}",
            conn,
            session,
            model,
            {
                "provider": "agy",
                "source": "agy native statusline",
                "account_key": acct,
                "session_key": session,
                "model": model,
                "windows": windows,
            },
            at,
            at,
            now=at,
        )

    def test_a1_to_a10_newly_exhausted_rows_preserve_weekly_across_both_gates(self):
        t0 = 10_000.0
        t1 = t0 + 100.0
        w_reset = t0 + 3 * 86400
        f_reset = t0 + 3600
        priors = [
            ("absent", None),
            ("unknown", {"bucket": "gemini-five-hour", "remaining": None, "amount": None, "resets_at": f_reset, "disabled": False}),
            ("disabled", {"bucket": "gemini-five-hour", "remaining": 0, "amount": None, "resets_at": f_reset, "disabled": True}),
            ("amount", {"bucket": "gemini-five-hour", "remaining": None, "amount": 12, "resets_at": f_reset, "disabled": False}),
            ("tiny", {"bucket": "gemini-five-hour", "remaining": 5e-7, "amount": None, "resets_at": f_reset, "disabled": False}),
        ]
        for label, prior_5h in priors:
            for gate in ("capture", "collector"):
                with self.subTest(prior=label, gate=gate):
                    # Fresh isolated DB per subcase so prior state never bleeds.
                    sub_dir = Path(self.root) / f"sub-{label}-{gate}"
                    sub_dir.mkdir(parents=True, exist_ok=True)
                    store = Store(sub_dir / "state")
                    migrate(store)
                    set_enabled(store.state, True)
                    d = capture_directory(store.state)
                    key = (d / "identity.key").read_bytes()
                    acct = pseudonym(key, "agy-account", "owner@example.test")
                    m1 = store.join("agy", "agy1", sub_dir)["id"]
                    m2 = store.join("codex", "code2", sub_dir, str(uuid.uuid4()))["id"]
                    PeerStore(store).create(m1, "T", "G", ["agy1", "code2"], "t")
                    qs = QuotaStore(store)
                    weekly_0 = {"bucket": "gemini-weekly", "remaining": 5, "amount": None, "resets_at": w_reset, "disabled": False, "observed_at": t0}
                    init_windows = [weekly_0] + ([{**prior_5h, "observed_at": t0}] if prior_5h else [])
                    qs.ingest(
                        m1, "src-agy1", "conn-1", "sess-1", "Gemini 4 Neon",
                        {"provider": "agy", "source": "agy native statusline", "account_key": acct, "session_key": "sess-1", "model": "Gemini 4 Neon", "windows": init_windows},
                        t0, t0, now=t0,
                    )
                    qs.reconcile(now=t0 + 1, threshold=7)
                    atomic_json(d / "runtimes.json", {"enabled": True, "updated": t1, "runtimes": {}})
                    if gate == "capture":
                        # First standalone seeds S1 matching enrolled; then S2 paints 6% weekly + 0% 5h.
                        q1 = {"gemini-weekly": {"remaining_fraction": 0.05, "reset_time": w_reset}}
                        if prior_5h is not None:
                            item = {"reset_time": f_reset, "disabled": prior_5h["disabled"]}
                            if prior_5h["remaining"] is not None:
                                item["remaining_fraction"] = prior_5h["remaining"] / 100.0
                            if prior_5h["amount"] is not None:
                                item["remaining_amount"] = prior_5h["amount"]
                            q1["gemini-five-hour"] = item
                        capture_agy(_agy_payload(conv="S1", quota=q1), store.state, runtime="unassoc-1", now=t0)
                        q2 = {
                            "gemini-weekly": {"remaining_fraction": 0.06, "reset_time": w_reset},
                            "gemini-five-hour": {"remaining_fraction": 0.0, "reset_time": f_reset, "disabled": False},
                        }
                        capture_agy(_agy_payload(conv="S2", quota=q2), store.state, runtime="unassoc-2", now=t1)
                    else:
                        sa_path = d / "standalone-agy.json"
                        atomic_json(
                            sa_path,
                            {
                                "version": 1,
                                "accounts": {
                                    acct: {
                                        "observed_at": t1,
                                        "received_at": t1,
                                        "metadata": {
                                            "provider": "agy",
                                            "source": "agy native statusline",
                                            "account_key": acct,
                                            "session_key": "sess-other",
                                            "model": "Gemini 4 Neon",
                                            "windows": [
                                                {"bucket": "gemini-weekly", "remaining": 6, "amount": None, "resets_at": w_reset, "disabled": False, "observed_at": t1},
                                                {"bucket": "gemini-five-hour", "remaining": 0, "amount": None, "resets_at": f_reset, "disabled": False, "observed_at": t1},
                                            ],
                                        },
                                    }
                                },
                            },
                        )
                        if os.name == "posix":
                            os.chmod(sa_path, 0o600)
                    collector = QuotaCollector(store)
                    with patch("native_team.quota_collector.publish_runtimes", return_value={}):
                        collector.collect_agy(now=t1)
                    qs.reconcile(now=t1 + 1, threshold=7)
                    with closing(store.connect()) as db:
                        row = db.execute("SELECT * FROM native_quota_sources WHERE member_id=?", (m1,)).fetchone()
                        pol = db.execute("SELECT * FROM native_quota_policy WHERE member_id=?", (m1,)).fetchone()
                    wins = {w["bucket"]: w for w in json.loads(row["snapshot"])["windows"]}
                    self.assertEqual((wins["gemini-weekly"]["remaining"], wins["gemini-weekly"]["observed_at"]), (5, t0))
                    self.assertEqual((wins["gemini-five-hour"]["remaining"], wins["gemini-five-hour"]["disabled"], wins["gemini-five-hour"]["observed_at"]), (0, False, t1))
                    self.assertEqual(pol["posture"], "cooldown")
                    self.assertEqual(json.loads(pol["blocking_windows"]), ["gemini-five-hour"])

    def test_b1_b2_b3_mixed_windows_own_vs_sibling_scope(self):
        t0 = 100.0
        w_reset = 10_000.0
        f_reset = 4_000.0
        acct = self._acct()
        # B1 + B2: weekly 0%@100, 5h 80%@100 -> cooldown.
        self._seed_enrolled_agy(
            "agy1",
            t0,
            [
                {"bucket": "gemini-weekly", "remaining": 0, "resets_at": w_reset, "disabled": False, "observed_at": t0},
                {"bucket": "gemini-five-hour", "remaining": 80, "resets_at": f_reset, "disabled": False, "observed_at": t0},
            ],
        )
        self.quota.reconcile(now=t0 + 1, threshold=7)
        self.assertEqual(self._policy_row("agy1")["posture"], "cooldown")
        notices_before = len(self.notices())

        # B1 at t1 = t0 + 100 (weekly still fresh): mixed standalone 8% weekly + 79% 5h.
        t1 = t0 + 100.0
        self._write_standalone_agy(
            acct,
            t1,
            t1,
            [
                {"bucket": "gemini-weekly", "remaining": 8, "resets_at": w_reset, "disabled": False, "observed_at": t1},
                {"bucket": "gemini-five-hour", "remaining": 79, "resets_at": f_reset, "disabled": False, "observed_at": t1},
            ],
        )
        collector = QuotaCollector(self.store)
        self._collect_agy(collector, now=t1)
        self.quota.reconcile(now=t1 + 1, threshold=7)
        wins = self._windows_by_bucket("agy1")
        self.assertEqual((wins["gemini-weekly"]["remaining"], wins["gemini-weekly"]["observed_at"]), (0, t0))
        self.assertEqual((wins["gemini-five-hour"]["remaining"], wins["gemini-five-hour"]["observed_at"]), (79, t1))
        self.assertEqual(self._row("agy1")["observed_at"], t1)
        self.assertEqual(self._policy_row("agy1")["posture"], "cooldown")
        self.assertEqual(len(self.notices()), notices_before)

        # B2 at t2 = t0 + 600 (weekly aged > 300s): own row stays cooldown; sibling agy2 does NOT borrow aged weekly!
        t2 = t0 + 600.0
        self._write_standalone_agy(
            acct,
            t2,
            t2,
            [
                {"bucket": "gemini-weekly", "remaining": 8, "resets_at": w_reset, "disabled": False, "observed_at": t2},
                {"bucket": "gemini-five-hour", "remaining": 78, "resets_at": f_reset, "disabled": False, "observed_at": t2},
            ],
        )
        # B2 dual role: same mixed row (agy1: aged weekly 0%@100 + fresh 5h 78%@700)
        # while sibling agy2 has ONLY fresh 5h 80%@700 (omitting weekly!).
        # Own row agy1 stays cooldown; sibling agy2 does NOT borrow aged weekly (Stage C deferred).
        self._seed_enrolled_agy(
            "agy2",
            t2,
            [{"bucket": "gemini-five-hour", "remaining": 80, "resets_at": f_reset, "disabled": False, "observed_at": t2}],
            session="sess-agy2",
            conn="conn-agy2",
        )
        self._collect_agy(collector, now=t2)
        self.quota.reconcile(now=t2 + 1, threshold=7)
        self.assertEqual(self._policy_row("agy1")["posture"], "cooldown")
        self.assertEqual(self._policy_row("agy2")["posture"], "normal")

    def test_b3_own_aged_unexpired_low_keeps_conserve_without_borrowing_into_sibling(self):
        t0, t1 = 100.0, 700.0
        acct = self._acct()
        self._seed_enrolled_agy(
            "agy1",
            t0,
            [
                {"bucket": "gemini-weekly", "remaining": 5, "resets_at": 10_000.0, "disabled": False, "observed_at": t0},
                {"bucket": "gemini-five-hour", "remaining": 80, "resets_at": 4_000.0, "disabled": False, "observed_at": t0},
            ],
        )
        self.quota.reconcile(now=t0 + 1, threshold=7)
        self.assertEqual(self._policy_row("agy1")["posture"], "conserve")

        self._write_standalone_agy(
            acct,
            t1,
            t1,
            [
                {"bucket": "gemini-weekly", "remaining": 8, "resets_at": 10_000.0, "disabled": False, "observed_at": t1},
                {"bucket": "gemini-five-hour", "remaining": 79, "resets_at": 4_000.0, "disabled": False, "observed_at": t1},
            ],
        )
        self._collect_agy(QuotaCollector(self.store), now=t1)
        # Dual role on the EXACT SAME mixed row: sibling agy2 omits weekly (only fresh 5h=80%@700)
        # so there is nothing on agy2 to supersede weekly — yet agy2 MUST stay normal while agy1 stays conserve!
        self._seed_enrolled_agy(
            "agy2",
            t1,
            [{"bucket": "gemini-five-hour", "remaining": 80, "resets_at": 4_000.0, "disabled": False, "observed_at": t1}],
            session="sess-agy2",
            conn="conn-agy2",
        )
        self.quota.reconcile(now=t1 + 1, threshold=7)
        wins = self._windows_by_bucket("agy1")
        self.assertEqual((wins["gemini-weekly"]["remaining"], wins["gemini-weekly"]["observed_at"]), (5, t0))
        self.assertEqual((wins["gemini-five-hour"]["remaining"], wins["gemini-five-hour"]["observed_at"]), (79, t1))
        self.assertEqual(self._policy_row("agy1")["posture"], "conserve")
        self.assertEqual(self._policy_row("agy2")["posture"], "normal")

        # Also verify B13 baseline vs mixed-row behavior on agy1 alone:
        # When 5h resets (now=4060) with NO new reading, retained_posture -> unknown (W1 contract);
        # once a fresh 5h reading arrives (now=4070) while weekly=5% is still unexpired, own row -> conserve!
        with closing(self.store.connect()) as db:
            db.execute("DELETE FROM native_quota_sources WHERE member_id=?", (self.members["agy2"],))
            db.commit()
        self.quota.reconcile(now=4060.0, threshold=7)
        self.assertEqual(self._policy_row("agy1")["posture"], "unknown")
        self._write_standalone_agy(
            acct,
            4070.0,
            4070.0,
            [
                {"bucket": "gemini-weekly", "remaining": 8, "resets_at": 10_000.0, "disabled": False, "observed_at": 4070.0},
                {"bucket": "gemini-five-hour", "remaining": 100, "resets_at": 22_000.0, "disabled": False, "observed_at": 4070.0},
            ],
        )
        self._collect_agy(QuotaCollector(self.store), now=4070.0)
        self.quota.reconcile(now=4071.0, threshold=7)
        self.assertEqual(self._policy_row("agy1")["posture"], "conserve")

    def test_b4_b5_b6_generations_and_post_reset_undated_100(self):
        t0 = 10_000.0
        w_reset = t0 + 3 * 86400
        f_reset = t0 + 3600
        f2_reset = f_reset + 5 * 3600
        acct = self._acct()

        # B4: 5h 0%@t0 (F) + weekly 5%@t0 (W) -> cooldown; after F, 5h 100%@t1 (F2) + stale weekly 6% -> conserve!
        self._seed_enrolled_agy(
            "agy1",
            t0,
            [
                {"bucket": "gemini-weekly", "remaining": 5, "resets_at": w_reset, "disabled": False, "observed_at": t0},
                {"bucket": "gemini-five-hour", "remaining": 0, "resets_at": f_reset, "disabled": False, "observed_at": t0},
            ],
        )
        self.quota.reconcile(now=t0 + 1, threshold=7)
        self.assertEqual(self._policy_row("agy1")["posture"], "cooldown")

        t1 = f_reset + 60.0
        self._write_standalone_agy(
            acct,
            t1,
            t1,
            [
                {"bucket": "gemini-weekly", "remaining": 6, "resets_at": w_reset, "disabled": False, "observed_at": t1},
                {"bucket": "gemini-five-hour", "remaining": 100, "resets_at": f2_reset, "disabled": False, "observed_at": t1},
            ],
        )
        self._collect_agy(QuotaCollector(self.store), now=t1)
        self.quota.reconcile(now=t1 + 1, threshold=7)
        wins = self._windows_by_bucket("agy1")
        self.assertEqual((wins["gemini-weekly"]["remaining"], wins["gemini-weekly"]["observed_at"]), (5, t0))
        self.assertEqual((wins["gemini-five-hour"]["remaining"], wins["gemini-five-hour"]["resets_at"], wins["gemini-five-hour"]["observed_at"]), (100, f2_reset, t1))
        self.assertEqual(self._policy_row("agy1")["posture"], "conserve")

        # B6: undated 100% while W > t1 does NOT overwrite dated weekly 5%.
        t2 = t1 + 30.0
        self._write_standalone_agy(
            acct,
            t2,
            t2,
            [{"bucket": "gemini-weekly", "remaining": 100, "resets_at": None, "disabled": False, "observed_at": t2}],
        )
        self._collect_agy(QuotaCollector(self.store), now=t2)
        self.quota.reconcile(now=t2 + 1, threshold=7)
        self.assertEqual(self._windows_by_bucket("agy1")["gemini-weekly"]["remaining"], 5)
        self.assertEqual(self._policy_row("agy1")["posture"], "conserve")

        # B5: 3p-5h 0%@t0 (F_old) + 3p-weekly 40%@t0 (W) -> cooldown; after F_old, undated 3p-5h 100% clears to normal!
        self._seed_enrolled_agy(
            "agy2",
            t0,
            [
                {"bucket": "3p-5h", "remaining": 0, "resets_at": f_reset, "disabled": False, "observed_at": t0},
                {"bucket": "3p-weekly", "remaining": 40, "resets_at": w_reset, "disabled": False, "observed_at": t0},
            ],
            email="third@example.test",
            model="Claude Opus 5.5",
            session="sess-3p",
            conn="conn-3p",
        )
        self.quota.reconcile(now=t0 + 1, threshold=7)
        self.assertEqual(self._policy_row("agy2")["posture"], "cooldown")
        self._write_standalone_agy(
            self._acct("third@example.test"),
            t1,
            t1,
            [
                {"bucket": "3p-5h", "remaining": 100, "resets_at": None, "disabled": False, "observed_at": t1},
                {"bucket": "3p-weekly", "remaining": 40, "resets_at": w_reset, "disabled": False, "observed_at": t1},
            ],
            model="Claude Opus 5.5",
        )
        self._collect_agy(QuotaCollector(self.store), now=t1)
        self.quota.reconcile(now=t1 + 1, threshold=7)
        wins2 = self._windows_by_bucket("agy2")
        self.assertEqual((wins2["3p-5h"]["remaining"], wins2["3p-5h"]["resets_at"], wins2["3p-5h"]["observed_at"]), (100, None, t1))
        self.assertEqual((wins2["3p-weekly"]["remaining"], wins2["3p-weekly"]["observed_at"]), (40, t0))
        self.assertEqual(self._policy_row("agy2")["posture"], "normal")

    def test_b7_b14_b15_standalone_agy_holders_undated_alternation_and_legacy_fallback(self):
        t0 = 10_000.0
        w_reset = t0 + 3 * 86400
        f_reset = t0 + 3600
        acct = self._acct()
        self._set_runtimes(t0 + 500)

        # B7: per-bucket holder isolation without leaking session_key into metadata.windows.
        capture_agy(
            _agy_payload(conv="S1", quota={"gemini-weekly": {"remaining_fraction": 0.05, "reset_time": w_reset}}),
            self.store.state,
            runtime="unassoc-s1",
            now=t0,
        )
        capture_agy(
            _agy_payload(conv="S2", quota={"gemini-five-hour": {"remaining_fraction": 0.0, "reset_time": f_reset}}),
            self.store.state,
            runtime="unassoc-s2",
            now=t0 + 20,
        )
        capture_agy(
            _agy_payload(
                conv="S1",
                quota={
                    "gemini-weekly": {"remaining_fraction": 0.05, "reset_time": w_reset},
                    "gemini-five-hour": {"remaining_fraction": 0.80, "reset_time": f_reset},
                },
            ),
            self.store.state,
            runtime="unassoc-s1",
            now=t0 + 40,
        )
        sa = read_json(self.directory / "standalone-agy.json")["accounts"][acct]
        by_b = {w["bucket"]: w for w in sa["metadata"]["windows"]}
        self.assertEqual((by_b["gemini-five-hour"]["remaining"], by_b["gemini-five-hour"]["observed_at"]), (0.0, t0 + 20))
        self.assertEqual((by_b["gemini-weekly"]["remaining"], by_b["gemini-weekly"]["observed_at"]), (5.0, t0))
        self.assertEqual(sa["holders"]["gemini-weekly"], pseudonym(self.key, "agy-session", "S1"))
        self.assertEqual(sa["holders"]["gemini-five-hour"], pseudonym(self.key, "agy-session", "S2"))
        for w in sa["metadata"]["windows"]:
            self.assertNotIn("session_key", w)

        # B14: Q2 undated cross-session alternation (50% vs 60%) stays 50%@t0 across restart.
        acct2 = self._acct("undated@example.test")
        capture_agy(
            _agy_payload(conv="U1", email="undated@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.50}}),
            self.store.state,
            runtime="u1",
            now=t0,
        )
        capture_agy(
            _agy_payload(conv="U2", email="undated@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.60}}),
            self.store.state,
            runtime="u2",
            now=t0 + 30,
        )
        capture_agy(
            _agy_payload(conv="U1", email="undated@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.50}}),
            self.store.state,
            runtime="u1",
            now=t0 + 60,
        )
        sa2 = read_json(self.directory / "standalone-agy.json")["accounts"][acct2]
        w_u = sa2["metadata"]["windows"][0]
        self.assertEqual((w_u["remaining"], w_u["observed_at"]), (50.0, t0))

        # B15: legacy standalone-agy.json & DB row lacking per-window observed_at inherit parent t0, never now!
        self._seed_enrolled_agy(
            "agy1",
            t0,
            [{"bucket": "gemini-weekly", "remaining": 5, "resets_at": w_reset, "disabled": False}],  # NO per-window observed_at
        )
        self._write_standalone_agy(
            acct,
            t0,
            t0,
            [{"bucket": "gemini-weekly", "remaining": 5, "resets_at": w_reset, "disabled": False}],  # legacy file
        )
        before_row = tuple(self._row("agy1"))
        with patch.object(QuotaStore, "ingest", wraps=self.quota.ingest) as spy:
            self._collect_agy(QuotaCollector(self.store), now=t0 + 500)
            self._collect_agy(QuotaCollector(self.store), now=t0 + 505)
        self.assertEqual(spy.call_count, 0)
        self.assertEqual(tuple(self._row("agy1")), before_row)

    def test_revision2_1_end_to_end_undated_zero_veto_and_stale_recovery(self):
        # Compare 80%@200 (reset=1000) vs undated 0%@200 or 205 at now=210 in BOTH orders
        # through capture, collector, expired_release_evidence, and public reconcile!
        for zero_at in (200.0, 205.0):
            for order in ("dated_first", "zero_first"):
                with self.subTest(zero_at=zero_at, order=order):
                    sub = Path(self.root) / f"rev2-1-{int(zero_at)}-{order}"
                    sub.mkdir(parents=True, exist_ok=True)
                    store = Store(sub / "state")
                    migrate(store)
                    set_enabled(store.state, True)
                    d = capture_directory(store.state)
                    key = (d / "identity.key").read_bytes()
                    acct = pseudonym(key, "agy-account", "mix@example.test")
                    m1 = store.join("agy", "agy1", sub)["id"]
                    m2 = store.join("agy", "agy2", sub)["id"]
                    PeerStore(store).create(m1, "T", "G", ["agy1", "agy2"], "t")
                    qs = QuotaStore(store)
                    # Expired manual hold ending at 150 (updated=50).
                    av = Availability(store)
                    av.set(m1, 0, "cooldown", "Manual hold", 150.0)
                    with closing(store.connect()) as db:
                        db.execute("UPDATE member_availability SET updated=50.0 WHERE member_id=?", (m1,))
                        db.commit()
                    # Ingest two sources on the same account in either order.
                    def ingest_dated():
                        qs.ingest(
                            m1, "src-dated", "c1", "s1", "Gemini 4 Neon",
                            {
                                "provider": "agy", "source": "agy native statusline", "account_key": acct,
                                "session_key": "s1", "model": "Gemini 4 Neon",
                                "windows": [{"bucket": "gemini-weekly", "remaining": 80, "resets_at": 1000.0, "disabled": False, "observed_at": 200.0}],
                            },
                            200.0, 200.0, now=210.0,
                        )

                    def ingest_zero():
                        qs.ingest(
                            m2, "src-zero", "c2", "s2", "Gemini 4 Neon",
                            {
                                "provider": "agy", "source": "agy native statusline", "account_key": acct,
                                "session_key": "s2", "model": "Gemini 4 Neon",
                                "windows": [{"bucket": "gemini-weekly", "remaining": 0, "resets_at": None, "disabled": False, "observed_at": zero_at}],
                            },
                            zero_at, zero_at, now=210.0,
                        )

                    if order == "dated_first":
                        ingest_dated()
                        ingest_zero()
                    else:
                        ingest_zero()
                        ingest_dated()

                    with closing(store.connect()) as db:
                        r1 = db.execute("SELECT * FROM native_quota_sources WHERE member_id=?", (m1,)).fetchone()
                        r2 = db.execute("SELECT * FROM native_quota_sources WHERE member_id=?", (m2,)).fetchone()
                    sources = [r1, r2] if order == "dated_first" else [r2, r1]
                    self.assertIsNone(expired_release_evidence(r1, sources, sources, 210.0, since=150.0))
                    qs.reconcile(now=210.0, threshold=7)
                    with closing(store.connect()) as db:
                        av_after = read_availability(db, m1, now=210.0)
                        pol = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (m1,)).fetchone()
                    self.assertEqual(av_after["status"], "cooldown")
                    self.assertEqual(pol["posture"], "cooldown")

                    # Positive-only control (remove the zero source) permits release!
                    self.assertIsNotNone(expired_release_evidence(r1, [r1], [r1], 210.0, since=150.0))

                    # Expiry alone at now=510 (undated zero stale!) does NOT clear automatic cooldown!
                    qs.reconcile(now=510.0, threshold=7)
                    with closing(store.connect()) as db:
                        pol_expired = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (m1,)).fetchone()
                    self.assertEqual(pol_expired["posture"], "cooldown")

        # Also exercise standalone capture_agy -> collect_agy in both arrival orders + stale replacement at 401!
        for zero_at in (200.0, 205.0):
            for order in ("dated_first", "zero_first"):
                with self.subTest(path="standalone_capture", zero_at=zero_at, order=order):
                    sub = Path(self.root) / f"cap-rev2-1-{int(zero_at)}-{order}"
                    sub.mkdir(parents=True, exist_ok=True)
                    store = Store(sub / "state")
                    migrate(store)
                    set_enabled(store.state, True)
                    d = capture_directory(store.state)
                    key = (d / "identity.key").read_bytes()
                    acct = pseudonym(key, "agy-account", "capmix@example.test")
                    atomic_json(d / "runtimes.json", {"enabled": True, "updated": 210.0, "runtimes": {}})

                    def cap_dated():
                        capture_agy(
                            _agy_payload(
                                conv="S-dated",
                                email="capmix@example.test",
                                quota={"gemini-weekly": {"remaining_fraction": 0.80, "reset_time": 1000.0}},
                            ),
                            store.state,
                            runtime="unassoc-d",
                            now=200.0,
                        )

                    def cap_zero():
                        capture_agy(
                            _agy_payload(
                                conv="S-zero",
                                email="capmix@example.test",
                                quota={"gemini-weekly": {"remaining_fraction": 0.0}},
                            ),
                            store.state,
                            runtime="unassoc-z",
                            now=zero_at,
                        )

                    if order == "dated_first":
                        cap_dated()
                        cap_zero()
                    else:
                        cap_zero()
                        # For zero_at=205, capture at 200 would hit stamp < received_at guard in standalone file,
                        # so also verify at equal time (200) and when dated arrives later at 208!
                        capture_agy(
                            _agy_payload(
                                conv="S-dated",
                                email="capmix@example.test",
                                quota={"gemini-weekly": {"remaining_fraction": 0.80, "reset_time": 1000.0}},
                            ),
                            store.state,
                            runtime="unassoc-d",
                            now=200.0 if zero_at == 200.0 else 208.0,
                        )
                    sa_w = read_json(d / "standalone-agy.json")["accounts"][acct]["metadata"]["windows"][0]
                    self.assertEqual((sa_w["remaining"], sa_w["resets_at"], sa_w["observed_at"]), (0.0, None, zero_at))

        # Stale undated zero at 100 in standalone-agy.json is replaced by fresh other-holder 50% at 401!
        sub_stale = Path(self.root) / "cap-rev2-1-stale"
        sub_stale.mkdir(parents=True, exist_ok=True)
        store_s = Store(sub_stale / "state")
        migrate(store_s)
        set_enabled(store_s.state, True)
        d_s = capture_directory(store_s.state)
        key_s = (d_s / "identity.key").read_bytes()
        acct_s = pseudonym(key_s, "agy-account", "stale0@example.test")
        atomic_json(d_s / "runtimes.json", {"enabled": True, "updated": 401.0, "runtimes": {}})
        capture_agy(
            _agy_payload(conv="S1", email="stale0@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.0}}),
            store_s.state,
            runtime="u1",
            now=100.0,
        )
        capture_agy(
            _agy_payload(conv="S2", email="stale0@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.50}}),
            store_s.state,
            runtime="u2",
            now=401.0,
        )
        sa_s = read_json(d_s / "standalone-agy.json")["accounts"][acct_s]["metadata"]["windows"][0]
        self.assertEqual((sa_s["remaining"], sa_s["resets_at"], sa_s["observed_at"]), (50.0, None, 401.0))

    def test_d1_d2_d3_d4_holds_release_veto_and_mixed_row_probe(self):
        # --- D2 (Revision 2 #3): hold ends at 200 (updated=50); weekly 0%@100 (reset=1000);
        # 5h 79%@240 (eval 250) and 5h 79%@790 (eval 800), WITH veto vs POSITIVE CONTROL. ---
        for five_at, eval_at in ((240.0, 250.0), (790.0, 800.0)):
            for with_veto in (True, False):
                with self.subTest(case="D2", five_at=five_at, eval_at=eval_at, with_veto=with_veto):
                    sub = Path(self.root) / f"d2-{int(eval_at)}-{with_veto}"
                    sub.mkdir(parents=True, exist_ok=True)
                    store = Store(sub / "state")
                    migrate(store)
                    set_enabled(store.state, True)
                    d = capture_directory(store.state)
                    key = (d / "identity.key").read_bytes()
                    acct = pseudonym(key, "agy-account", "d2@example.test")
                    m1 = store.join("agy", "agy1", sub)["id"]
                    m2 = store.join("codex", "code2", sub, str(uuid.uuid4()))["id"]
                    PeerStore(store).create(m1, "T", "G", ["agy1", "code2"], "t")
                    qs = QuotaStore(store)
                    Availability(store).set(m1, 0, "cooldown", "User pause", 200.0)
                    with closing(store.connect()) as db:
                        db.execute("UPDATE member_availability SET updated=50.0 WHERE member_id=?", (m1,))
                        db.commit()
                    windows = [
                        {"bucket": "gemini-five-hour", "remaining": 79, "resets_at": 4000.0, "disabled": False, "observed_at": five_at}
                    ]
                    if with_veto:
                        windows.insert(
                            0,
                            {"bucket": "gemini-weekly", "remaining": 0, "resets_at": 1000.0, "disabled": False, "observed_at": 100.0},
                        )
                    qs.ingest(
                        m1, "src-agy1", "c1", "s1", "Gemini 4 Neon",
                        {"provider": "agy", "source": "agy native statusline", "account_key": acct, "session_key": "s1", "model": "Gemini 4 Neon", "windows": windows},
                        five_at, five_at, now=eval_at,
                    )
                    with closing(store.connect()) as db:
                        row = db.execute("SELECT * FROM native_quota_sources WHERE member_id=?", (m1,)).fetchone()
                    ev = expired_release_evidence(row, [row], [row], eval_at, since=200.0)
                    if with_veto:
                        self.assertIsNone(ev)
                    else:
                        self.assertIsNotNone(ev)
                    qs.reconcile(now=eval_at, threshold=7)
                    with closing(store.connect()) as db:
                        av = read_availability(db, m1, now=eval_at)
                    self.assertEqual(av["status"], "cooldown" if with_veto else "ready")

        # --- D1: human hold until W stays untouched on mixed standalone (5h 79%, weekly 8% same W). ---
        t0 = 10_000.0
        w_reset = t0 + 86400.0
        f_reset = t0 + 3600.0
        acct = self._acct("d1@example.test")
        self._seed_enrolled_agy(
            "agy1",
            t0,
            [
                {"bucket": "gemini-weekly", "remaining": 1, "resets_at": w_reset, "disabled": False, "observed_at": t0},
                {"bucket": "gemini-five-hour", "remaining": 80, "resets_at": f_reset, "disabled": False, "observed_at": t0},
            ],
            email="d1@example.test",
        )
        self.quota.reconcile(now=t0 + 1, threshold=7, critical=1)
        av_svc = Availability(self.store)
        cur = av_svc.get(self.members["agy1"])
        av_svc.set(self.members["agy1"], cur["revision"], "cooldown", "Checkpoint 1%", w_reset)
        with closing(self.store.connect()) as db:
            db.execute("UPDATE member_availability SET updated=? WHERE member_id=?", (t0 + 5, self.members["agy1"]))
            db.commit()
        t1 = t0 + 100.0
        self._write_standalone_agy(
            acct, t1, t1,
            [
                {"bucket": "gemini-weekly", "remaining": 8, "resets_at": w_reset, "disabled": False, "observed_at": t1},
                {"bucket": "gemini-five-hour", "remaining": 79, "resets_at": f_reset, "disabled": False, "observed_at": t1},
            ],
        )
        self._collect_agy(QuotaCollector(self.store), now=t1)
        self.quota.reconcile(now=t1 + 1, threshold=7, critical=1)
        with closing(self.store.connect()) as db:
            av_d1 = read_availability(db, self.members["agy1"], now=t1 + 1)
        self.assertEqual(av_d1["status"], "cooldown")
        self.assertEqual(av_d1["resume_after"], w_reset)

        # --- D3: automatic critical hold (1%) on weekly stays armed when 5h updates in mixed standalone. ---
        t3_0 = 20_000.0
        w3 = t3_0 + 86400.0
        f3 = t3_0 + 3600.0
        acct3 = self._acct("d3@example.test")
        self._seed_enrolled_agy(
            "agy2",
            t3_0,
            [
                {"bucket": "gemini-weekly", "remaining": 1, "resets_at": w3, "disabled": False, "observed_at": t3_0},
                {"bucket": "gemini-five-hour", "remaining": 80, "resets_at": f3, "disabled": False, "observed_at": t3_0},
            ],
            email="d3@example.test",
            session="sess-d3",
            conn="conn-d3",
        )
        self.quota.reconcile(now=t3_0 + 1, threshold=7, critical=1)
        t3_1 = t3_0 + 500.0  # > 300s after t3_0 so weekly aged while 5h is fresh
        self._write_standalone_agy(
            acct3, t3_1, t3_1,
            [
                {"bucket": "gemini-weekly", "remaining": 8, "resets_at": w3, "disabled": False, "observed_at": t3_1},
                {"bucket": "gemini-five-hour", "remaining": 79, "resets_at": f3, "disabled": False, "observed_at": t3_1},
            ],
        )
        self._collect_agy(QuotaCollector(self.store), now=t3_1)
        self.quota.reconcile(now=t3_1 + 1, threshold=7, critical=1)
        with closing(self.store.connect()) as db:
            hold = db.execute(
                "SELECT hold_until,kind,evidence_at FROM native_quota_holds WHERE member_id=?",
                (self.members["agy2"],),
            ).fetchone()
        self.assertEqual((hold["hold_until"], hold["kind"], hold["evidence_at"]), (w3 + HOLD_GRACE_SECONDS, "critical", t3_0))

        # --- D4: mixed-row post-reset probe fires even when row.observed_at > W due to 5h! ---
        sub = Path(self.root) / "d4-probe"
        sub.mkdir(parents=True, exist_ok=True)
        store4 = Store(sub / "state")
        migrate(store4)
        set_enabled(store4.state, True)
        d4 = capture_directory(store4.state)
        key4 = (d4 / "identity.key").read_bytes()
        acct4 = pseudonym(key4, "agy-account", "probe-d4@example.test")
        m_d4 = store4.join("agy", "agy1", sub)["id"]
        m_p = store4.join("codex", "code2", sub, str(uuid.uuid4()))["id"]
        PeerStore(store4).create(m_d4, "T", "G", ["agy1", "code2"], "t")
        qs4 = QuotaStore(store4)
        t_start = 30_000.0
        w_rst = t_start + 1000.0
        w_next = w_rst + 7 * 86400.0
        f_rst = w_rst + 3600.0
        qs4.ingest(
            m_d4, "src-d4", "c-d4", "s-d4", "Gemini 4 Neon",
            {
                "provider": "agy", "source": "agy native statusline", "account_key": acct4,
                "session_key": "s-d4", "model": "Gemini 4 Neon",
                "windows": [
                    {"bucket": "gemini-weekly", "remaining": 0, "resets_at": w_rst, "disabled": False, "observed_at": t_start},
                    {"bucket": "gemini-five-hour", "remaining": 80, "resets_at": f_rst, "disabled": False, "observed_at": t_start},
                ],
            },
            t_start, t_start, now=t_start,
        )
        qs4.reconcile(now=t_start + 1, threshold=7)
        # Mixed standalone updates 5h at W + 60 so row.observed_at == W + 60 > W while weekly stays at t_start < W!
        after_w = w_rst + 60.0
        sa4 = d4 / "standalone-agy.json"
        atomic_json(
            sa4,
            {
                "version": 1,
                "accounts": {
                    acct4: {
                        "observed_at": after_w,
                        "received_at": after_w,
                        "metadata": {
                            "provider": "agy", "source": "agy native statusline", "account_key": acct4,
                            "session_key": "sess-other", "model": "Gemini 4 Neon",
                            "windows": [
                                {"bucket": "gemini-weekly", "remaining": 8, "resets_at": w_rst, "disabled": False, "observed_at": after_w},
                                {"bucket": "gemini-five-hour", "remaining": 79, "resets_at": f_rst, "disabled": False, "observed_at": after_w},
                            ],
                        },
                    }
                },
            },
        )
        if os.name == "posix":
            os.chmod(sa4, 0o600)
        collector4 = QuotaCollector(store4)
        fake_usage = {
            "command": {
                "data": {
                    "email": "probe-d4@example.test",
                    "groups": [
                        {
                            "name": "Gemini",
                            "buckets": [
                                {"id": "gemini-weekly", "remaining_fraction": 1.0, "reset_time": w_next, "disabled": False},
                                {"id": "gemini-five-hour", "remaining_fraction": 0.80, "reset_time": f_rst, "disabled": False},
                            ],
                        }
                    ],
                }
            }
        }
        with (
            patch("native_team.quota_collector.publish_runtimes", return_value={}),
            patch.object(collector4, "_find_agy_binary", return_value="/usr/bin/agy"),
            patch.object(collector4, "_run_agy_usage_json", return_value=fake_usage) as mock_probe,
        ):
            collector4.collect_agy(now=after_w)
        self.assertTrue(mock_probe.called)
        qs4.reconcile(now=after_w + 1, threshold=7)
        with closing(store4.connect()) as db:
            row4 = db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (m_d4,)).fetchone()
            pol4 = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (m_d4,)).fetchone()
        w4 = {w["bucket"]: w for w in json.loads(row4["snapshot"])["windows"]}
        self.assertEqual((w4["gemini-weekly"]["remaining"], w4["gemini-weekly"]["resets_at"]), (100.0, w_next))
        self.assertEqual(w4["gemini-five-hour"]["remaining"], 79)  # lower 79% preserved over probed 80%
        self.assertEqual(pol4["posture"], "normal")

    def test_mixed_row_does_not_clobber_newer_weekly_reset_in_cooldown_or_recovery_and_alert_staleness(self):
        # Mixed agy1 (weekly 0%@100 reset=2000, 5h 79%@500 -> row.observed_at=500) must NOT
        # overwrite agy2's newer weekly 0%@300 reset=2500 in _latest_cooldown_reset or Recovery!
        acct = self._acct("reset-mix@example.test")
        self._seed_enrolled_agy(
            "agy1",
            100.0,
            [
                {"bucket": "gemini-weekly", "remaining": 0, "resets_at": 2000.0, "disabled": False, "observed_at": 100.0},
                {"bucket": "gemini-five-hour", "remaining": 80, "resets_at": 4000.0, "disabled": False, "observed_at": 100.0},
            ],
            email="reset-mix@example.test",
            session="sess-r1",
            conn="conn-r1",
        )
        self.quota.reconcile(now=101.0, threshold=7)
        # Update agy1 with mixed 5h@500 while weekly stays 0%@100 reset=2000.
        self._write_standalone_agy(
            acct, 500.0, 500.0,
            [{"bucket": "gemini-five-hour", "remaining": 79, "resets_at": 4000.0, "disabled": False, "observed_at": 500.0}],
        )
        self._collect_agy(QuotaCollector(self.store), now=500.0)
        # Sibling agy2 reports newer weekly 0%@300 with shifted reset=2500.
        self._seed_enrolled_agy(
            "agy2",
            300.0,
            [{"bucket": "gemini-weekly", "remaining": 0, "resets_at": 2500.0, "disabled": False, "observed_at": 300.0}],
            email="reset-mix@example.test",
            session="sess-r2",
            conn="conn-r2",
        )
        self.quota.reconcile(now=501.0, threshold=7)
        self.assertEqual(self._policy_row("agy1")["resets_at"], 2500.0)
        rec = Recovery(self.store)
        rec.reconcile(
            now=501.0,
            watches={self.members["agy1"]: [process_instance() or "portable-watch"]},
        )
        with closing(self.store.connect()) as db:
            r_state = read_recovery(db, self.members["agy1"])
        self.assertEqual(r_state["due_at"], 2500.0 + HOLD_GRACE_SECONDS)

        # Standalone AGY hook computes per-window staleness (aged undated weekly >=900s stale, fresh 5h fires).
        sess_raw = "hook-conv-per-window"
        sess_hash = pseudonym(self.key, "agy-session", sess_raw)
        self._write_standalone_agy(
            acct,
            1000.0,
            1000.0,
            [
                {"bucket": "gemini-weekly", "remaining": 1, "resets_at": None, "disabled": False, "observed_at": 50.0},
                {"bucket": "gemini-five-hour", "remaining": 5, "resets_at": 5000.0, "disabled": False, "observed_at": 1000.0},
            ],
            session_key=sess_hash,
        )
        res = agy_pre_invocation_hook(
            {"hookEventName": "PreInvocation", "invocationNum": 0, "conversationId": sess_raw},
            self.store.state,
            now=1001.0,
        )
        self.assertIn("injectSteps", res)
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("gemini-five-hour", msg)
        self.assertNotIn("gemini-weekly", msg)

    def test_validate_snapshot_allows_agy_window_observed_at_and_rejects_leaked_session_key(self):
        t0 = 1000.0
        acct = self._acct("val@example.test")
        # Valid per-window observed_at <= observed_at accepted.
        self.assertTrue(
            self.quota.ingest(
                self.members["agy1"], "src-v", "c-v", "s-v", "Gemini 4 Neon",
                {
                    "provider": "agy", "source": "agy native statusline", "account_key": acct,
                    "session_key": "s-v", "model": "Gemini 4 Neon",
                    "windows": [{"bucket": "gemini-weekly", "remaining": 50, "resets_at": 5000.0, "disabled": False, "observed_at": 900.0}],
                },
                t0, t0, now=t0,
            )
        )
        # Leaked session_key inside a window is rejected.
        with self.assertRaises(TeamError):
            self.quota.ingest(
                self.members["agy1"], "src-v", "c-v", "s-v", "Gemini 4 Neon",
                {
                    "provider": "agy", "source": "agy native statusline", "account_key": acct,
                    "session_key": "s-v", "model": "Gemini 4 Neon",
                    "windows": [{"bucket": "gemini-weekly", "remaining": 50, "resets_at": 5000.0, "disabled": False, "observed_at": 900.0, "session_key": "leak"}],
                },
                t0, t0, now=t0,
            )
        # Malformed standalone AGY window (remaining=101) on one bucket never blocks a valid 0% sibling bucket!
        self._write_standalone_agy(
            acct,
            t0 + 10.0,
            t0 + 10.0,
            [
                {"bucket": "gemini-weekly", "remaining": 101, "resets_at": 5000.0, "disabled": False, "observed_at": t0 + 10.0},
                {"bucket": "gemini-five-hour", "remaining": 0, "resets_at": 5000.0, "disabled": False, "observed_at": t0 + 10.0},
            ],
        )
        self._collect_agy(QuotaCollector(self.store), now=t0 + 10.0)
        wins = self._windows_by_bucket("agy1")
        self.assertEqual(wins["gemini-weekly"]["remaining"], 50)
        self.assertEqual(wins["gemini-five-hour"]["remaining"], 0)

    def test_blocker1_unknown_or_amount_only_sibling_cannot_lift_own_expired_hold_veto(self):
        # codex-system #2266 (1): expired human hold ending at 200 (updated=50); own weekly
        # 0%@100 resets 1000; at 800 sibling has 5h 79%@790 and weekly unknown / amount-only / 42%.
        cases = [
            ("no_weekly", None, False),
            (
                "unknown_weekly",
                {"bucket": "gemini-weekly", "remaining": None, "resets_at": 1000.0, "disabled": False, "observed_at": 795.0},
                False,
            ),
            (
                "amount_only_weekly",
                {"bucket": "gemini-weekly", "remaining": None, "amount": 50, "resets_at": 1000.0, "disabled": False, "observed_at": 795.0},
                False,
            ),
            (
                "explicit_42_weekly",
                {"bucket": "gemini-weekly", "remaining": 42, "resets_at": 1000.0, "disabled": False, "observed_at": 795.0},
                True,
            ),
        ]
        for label, sib_weekly, should_release in cases:
            with self.subTest(case=label):
                sub = Path(self.root) / f"b1-{label}"
                sub.mkdir(parents=True, exist_ok=True)
                store = Store(sub / "state")
                migrate(store)
                set_enabled(store.state, True)
                d = capture_directory(store.state)
                key = (d / "identity.key").read_bytes()
                acct = pseudonym(key, "agy-account", "b1@example.test")
                m1 = store.join("agy", "agy1", sub)["id"]
                m2 = store.join("agy", "agy2", sub)["id"]
                PeerStore(store).create(m1, "T", "G", ["agy1", "agy2"], "t")
                qs = QuotaStore(store)
                Availability(store).set(m1, 0, "cooldown", "User pause", 200.0)
                with closing(store.connect()) as db:
                    db.execute("UPDATE member_availability SET updated=50.0 WHERE member_id=?", (m1,))
                    db.commit()
                # Own row: weekly 0%@100 (resets 1000).
                qs.ingest(
                    m1, "src-agy1", "c1", "s1", "Gemini 4 Neon",
                    {
                        "provider": "agy", "source": "agy native statusline", "account_key": acct,
                        "session_key": "s1", "model": "Gemini 4 Neon",
                        "windows": [{"bucket": "gemini-weekly", "remaining": 0, "resets_at": 1000.0, "disabled": False, "observed_at": 100.0}],
                    },
                    100.0, 100.0, now=100.0,
                )
                # Verified sibling at 800: 5h 79%@790 + optional weekly variant @795.
                sib_windows = [
                    {"bucket": "gemini-five-hour", "remaining": 79, "resets_at": 4000.0, "disabled": False, "observed_at": 790.0}
                ]
                if sib_weekly is not None:
                    sib_windows.append(sib_weekly)
                sib_obs = max(w["observed_at"] for w in sib_windows)
                qs.ingest(
                    m2, "src-agy2", "c2", "s2", "Gemini 4 Neon",
                    {
                        "provider": "agy", "source": "agy native statusline", "account_key": acct,
                        "session_key": "s2", "model": "Gemini 4 Neon",
                        "windows": sib_windows,
                    },
                    sib_obs, sib_obs, now=800.0,
                )
                with closing(store.connect()) as db:
                    r1 = db.execute("SELECT * FROM native_quota_sources WHERE member_id=?", (m1,)).fetchone()
                    r2 = db.execute("SELECT * FROM native_quota_sources WHERE member_id=?", (m2,)).fetchone()
                ev = expired_release_evidence(r1, [r2], [r2], 800.0, since=200.0)
                if should_release:
                    self.assertIsNotNone(ev)
                else:
                    self.assertIsNone(ev)
                qs.reconcile(now=800.0, threshold=7)
                with closing(store.connect()) as db:
                    av = read_availability(db, m1, now=800.0)
                self.assertEqual(av["status"], "ready" if should_release else "cooldown")
                pub_av = Availability(store).get(m1)
                self.assertEqual(pub_av["status"], "ready" if should_release else "cooldown")

    def test_blocker3_standalone_unchanged_or_model_only_redraw_never_refreshes_after_300s(self):
        # codex-system #2267 (3): enrolled 5h 60%@90; standalone undated weekly 50%@100;
        # explicit pause recorded 120, ends 200; probe excluded. Exercise at BOTH 399 (299s)
        # and 400 (300s) boundaries: no callback / identical callback / model-only change
        # MUST keep observed_at=100 & cooldown; genuine 50%->49% change updates & releases.
        events = [
            ("no_callback", None, False),
            ("identical_callback", ("Gemini 4 Neon", 0.50), False),
            ("model_only_change", ("Gemini 4 Carbon", 0.50), False),
            ("balance_changed_49", ("Gemini 4 Neon", 0.49), True),
        ]
        for event_at in (399.0, 400.0):
            eval_at = event_at + 1.0
            for label, payload_spec, should_release in events:
                with self.subTest(event_at=event_at, event=label):
                    sub = Path(self.root) / f"b3-{int(event_at)}-{label}"
                    sub.mkdir(parents=True, exist_ok=True)
                    store = Store(sub / "state")
                    migrate(store)
                    set_enabled(store.state, True)
                    d = capture_directory(store.state)
                    key = (d / "identity.key").read_bytes()
                    acct = pseudonym(key, "agy-account", "redraw@example.test")
                    m1 = store.join("agy", "agy1", sub)["id"]
                    m2 = store.join("codex", "code2", sub, str(uuid.uuid4()))["id"]
                    PeerStore(store).create(m1, "T", "G", ["agy1", "code2"], "t")
                    qs = QuotaStore(store)
                    # Seed enrolled 5h 60%@90.
                    qs.ingest(
                        m1, "src-agy1", "c1", "s1", "Gemini 4 Neon",
                        {
                            "provider": "agy", "source": "agy native statusline", "account_key": acct,
                            "session_key": "s1", "model": "Gemini 4 Neon",
                            "windows": [{"bucket": "gemini-five-hour", "remaining": 60, "resets_at": 4000.0, "disabled": False, "observed_at": 90.0}],
                        },
                        90.0, 90.0, now=90.0,
                    )
                    # Capture standalone undated weekly 50%@100 and ingest via standalone collector.
                    atomic_json(d / "runtimes.json", {"enabled": True, "updated": 100.0, "runtimes": {}})
                    capture_agy(
                        _agy_payload(conv="standalone-s1", email="redraw@example.test", model="Gemini 4 Neon", quota={"gemini-weekly": {"remaining_fraction": 0.50}}),
                        store.state, runtime="unassoc-s1", now=100.0,
                    )
                    collector = QuotaCollector(store)
                    collector._ingest_standalone_agy(d, now=100.0)
                    # Set explicit pause recorded at 120, ending at 200.
                    Availability(store).set(m1, 0, "cooldown", "User pause", 200.0)
                    with closing(store.connect()) as db:
                        db.execute("UPDATE member_availability SET updated=120.0 WHERE member_id=?", (m1,))
                        db.commit()
                    # At event_at (399 or 400), feed the indicated event into standalone capture.
                    atomic_json(d / "runtimes.json", {"enabled": True, "updated": event_at, "runtimes": {}})
                    if payload_spec is not None:
                        model_name, frac = payload_spec
                        capture_agy(
                            _agy_payload(conv="standalone-s1", email="redraw@example.test", model=model_name, quota={"gemini-weekly": {"remaining_fraction": frac}}),
                            store.state, runtime="unassoc-s1", now=event_at,
                        )
                    # Run standalone collector (excluding probe) and public reconciliation at eval_at.
                    collector._ingest_standalone_agy(d, now=eval_at)
                    qs.reconcile(now=eval_at, threshold=7)
                    with closing(store.connect()) as db:
                        row = db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (m1,)).fetchone()
                        av = read_availability(db, m1, now=eval_at)
                    wins = {w["bucket"]: w for w in json.loads(row["snapshot"])["windows"]}
                    pub_av = Availability(store).get(m1)
                    if should_release:
                        self.assertEqual((wins["gemini-weekly"]["remaining"], wins["gemini-weekly"]["observed_at"]), (49.0, event_at))
                        self.assertEqual((av["status"], pub_av["status"]), ("ready", "ready"))
                    else:
                        self.assertEqual((wins["gemini-weekly"]["remaining"], wins["gemini-weekly"]["observed_at"]), (50.0, 100.0))
                        self.assertEqual((av["status"], pub_av["status"]), ("cooldown", "cooldown"))
                        # Restarted collector replay writes nothing and keeps cooldown.
                        with patch.object(QuotaStore, "ingest", wraps=qs.ingest) as spy:
                            QuotaCollector(store)._ingest_standalone_agy(d, now=eval_at + 1.0)
                        self.assertEqual(spy.call_count, 0)

    def test_blocker4_zero_and_missing_reset_align_on_read_and_write_paths(self):
        # codex-system #2267 (4): weekly 75%@240 against expired pause ending at 200.
        # resets_at=None and resets_at=0 MUST behave identically as undated across source_view,
        # project_windows, expired_release_evidence, and public reconcile/availability, including
        # at the shared 299s/300s freshness boundary (539 vs 540); resets_at=1000 releases normally.
        for reset_val, eval_at, should_be_fresh, should_release in [
            (None, 250.0, True, True),
            (0, 250.0, True, True),
            (0.0, 250.0, True, True),
            (1000.0, 250.0, True, True),
            # Shared 299s / 300s freshness boundary for undated None and 0:
            (None, 539.0, True, True),
            (0, 539.0, True, True),
            (None, 540.0, False, False),
            (0, 540.0, False, False),
        ]:
            with self.subTest(reset_val=reset_val, eval_at=eval_at):
                sub = Path(self.root) / f"b4-{reset_val}-{int(eval_at)}"
                sub.mkdir(parents=True, exist_ok=True)
                store = Store(sub / "state")
                migrate(store)
                set_enabled(store.state, True)
                d = capture_directory(store.state)
                key = (d / "identity.key").read_bytes()
                acct = pseudonym(key, "agy-account", "zero-rst@example.test")
                m1 = store.join("agy", "agy1", sub)["id"]
                m2 = store.join("codex", "code2", sub, str(uuid.uuid4()))["id"]
                PeerStore(store).create(m1, "T", "G", ["agy1", "code2"], "t")
                qs = QuotaStore(store)
                Availability(store).set(m1, 0, "cooldown", "User pause", 200.0)
                with closing(store.connect()) as db:
                    db.execute("UPDATE member_availability SET updated=50.0 WHERE member_id=?", (m1,))
                    db.commit()
                # Store directly to simulate already-stored records carrying resets_at=0 or None.
                qs.ingest(
                    m1, "src-agy1", "c1", "s1", "Gemini 4 Neon",
                    {
                        "provider": "agy", "source": "agy native statusline", "account_key": acct,
                        "session_key": "s1", "model": "Gemini 4 Neon",
                        "windows": [{"bucket": "gemini-weekly", "remaining": 75, "resets_at": reset_val, "disabled": False, "observed_at": 240.0}],
                    },
                    240.0, 240.0, now=240.0,
                )
                with closing(store.connect()) as db:
                    row = db.execute("SELECT * FROM native_quota_sources WHERE member_id=?", (m1,)).fetchone()
                sv = source_view(row, now=eval_at)
                self.assertEqual(sv["windows"][0]["stale"], not should_be_fresh)
                proj = project_windows("agy", "Gemini 4 Neon", json.loads(row["snapshot"])["windows"], eval_at)
                self.assertEqual(proj[0]["stale"], not should_be_fresh)
                if reset_val in (None, 0, 0.0):
                    self.assertIsNone(proj[0]["resets_at"])
                ev = expired_release_evidence(row, [row], [row], eval_at, since=200.0)
                if should_release:
                    self.assertIsNotNone(ev)
                else:
                    self.assertIsNone(ev)
                qs.reconcile(now=eval_at, threshold=7)
                with closing(store.connect()) as db:
                    av = read_availability(db, m1, now=eval_at)
                pub_av = Availability(store).get(m1)
                expected = "ready" if should_release else "cooldown"
                self.assertEqual((av["status"], pub_av["status"]), (expected, expected))

        # Exhausted window with resets_at=0 records policy resets_at=None (same as None, never 0).
        self._seed_enrolled_agy(
            "agy1",
            300.0,
            [{"bucket": "gemini-weekly", "remaining": 0, "resets_at": 0, "disabled": False, "observed_at": 300.0}],
            email="zero-exh@example.test",
        )
        self.quota.reconcile(now=301.0, threshold=7)
        pol = self._policy_row("agy1")
        self.assertEqual((pol["posture"], pol["resets_at"]), ("cooldown", None))


class EnrolledAndClaudeStageBTests(QuotaFixture):
    """End-to-end tests for enrolled AGY account boundaries, model spans, and standalone Claude."""

    def setUp(self):
        super().setUp()
        self.directory = capture_directory(self.store.state)
        set_enabled(self.store.state, True)

    def _spans(self, alias):
        with closing(self.store.connect()) as db:
            return [
                (r["model"], r["first_at"], r["last_at"])
                for r in db.execute(
                    "SELECT model,first_at,last_at FROM native_model_spans WHERE member_id=? ORDER BY id",
                    (self.members[alias],),
                ).fetchall()
            ]

    def test_revision2_2_account_boundary_a_to_absent_to_b_plus_restart_and_session_local_none(self):
        target = {"connection": "conn-bound", "member_id": self.members["agy1"]}
        atomic_json(
            self.directory / "runtimes.json",
            {"enabled": True, "updated": 500.0, "runtimes": {"rt-1": target}},
        )

        def paint_and_collect(at, email, quota, collector=None):
            res = capture_agy(
                _agy_payload(conv="conv-1", email=email, model="Gemini 4 Neon", quota=quota),
                self.store.state,
                runtime="rt-1",
                now=at,
            )
            c = collector or QuotaCollector(self.store)
            with patch("native_team.quota_collector.publish_runtimes", return_value={"rt-1": target}):
                c.collect_agy(now=at)
            with closing(self.store.connect()) as db:
                row = db.execute(
                    "SELECT account_key,observed_at,snapshot FROM native_quota_sources WHERE member_id=?",
                    (self.members["agy1"],),
                ).fetchone()
            return res, row["account_key"], row["observed_at"], {w["bucket"]: w for w in json.loads(row["snapshot"])["windows"]}

        w_rst, f_rst = 10_000.0, 4_000.0
        # 1. Known account A with weekly + 5h.
        _, acct_a, _, wins1 = paint_and_collect(
            100.0,
            "a@example.test",
            {
                "gemini-weekly": {"remaining_fraction": 0.05, "reset_time": w_rst},
                "gemini-five-hour": {"remaining_fraction": 0.80, "reset_time": f_rst},
            },
        )
        self.assertIsNotNone(acct_a)
        self.assertIn("gemini-weekly", wins1)

        # 2. Absent email (account_key=None) omitting weekly: A's weekly MUST NOT survive!
        _, acct_none, obs2, wins2 = paint_and_collect(
            200.0,
            None,
            {"gemini-five-hour": {"remaining_fraction": 0.80, "reset_time": f_rst}},
        )
        self.assertIsNone(acct_none)
        self.assertNotIn("gemini-weekly", wins2)
        self.assertEqual(obs2, 200.0)

        # 3. Distinct account B omitting weekly: A's weekly MUST NOT appear under B!
        _, acct_b, obs3, wins3 = paint_and_collect(
            300.0,
            "b@example.test",
            {"gemini-five-hour": {"remaining_fraction": 0.80, "reset_time": f_rst}},
        )
        self.assertIsNotNone(acct_b)
        self.assertNotEqual(acct_a, acct_b)
        self.assertNotIn("gemini-weekly", wins3)
        self.assertEqual(obs3, 300.0)

        # 4. Restart collector: still no leak of A's weekly under B, and 0 DB writes!
        with patch.object(QuotaStore, "ingest", wraps=self.quota.ingest) as spy:
            with patch("native_team.quota_collector.publish_runtimes", return_value={"rt-1": target}):
                QuotaCollector(self.store).collect_agy(now=310.0)
        self.assertEqual(spy.call_count, 0)
        with closing(self.store.connect()) as db:
            snap = json.loads(
                db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (self.members["agy1"],)).fetchone()[0]
            )
        self.assertEqual([w["bucket"] for w in snap["windows"]], ["gemini-five-hour"])

        # 5. Session that legitimately supplies account_key=None every time preserves session-local dating!
        target2 = {"connection": "conn-none", "member_id": self.members["agy2"]}
        atomic_json(
            self.directory / "runtimes.json",
            {"enabled": True, "updated": 500.0, "runtimes": {"rt-2": target2}},
        )
        capture_agy(
            _agy_payload(conv="conv-none", email=None, model="Gemini 4 Neon", quota={"gemini-five-hour": {"remaining_fraction": 0.50, "reset_time": f_rst}}),
            self.store.state,
            runtime="rt-2",
            now=400.0,
        )
        with patch("native_team.quota_collector.publish_runtimes", return_value={"rt-2": target2}):
            QuotaCollector(self.store).collect_agy(now=400.0)
        # Same None account, model switch at 410 preserves quota observed_at=400.
        capture_agy(
            _agy_payload(conv="conv-none", email=None, model="Claude Opus 5.5", quota={"gemini-five-hour": {"remaining_fraction": 0.50, "reset_time": f_rst}}),
            self.store.state,
            runtime="rt-2",
            now=410.0,
        )
        with patch("native_team.quota_collector.publish_runtimes", return_value={"rt-2": target2}):
            QuotaCollector(self.store).collect_agy(now=410.0)
        with closing(self.store.connect()) as db:
            r2 = db.execute("SELECT account_key,model,observed_at FROM native_quota_sources WHERE member_id=?", (self.members["agy2"],)).fetchone()
        self.assertEqual(tuple(r2), (None, "Claude Opus 5.5", 400.0))

    def test_revision2_4_and_b12_same_model_span_extends_with_identical_quota_and_replay_is_noop(self):
        target = {"connection": "conn-span", "member_id": self.members["agy1"]}
        atomic_json(
            self.directory / "runtimes.json",
            {"enabled": True, "updated": 100.0, "runtimes": {"rt-span": target}},
        )
        q = {"gemini-five-hour": {"remaining_fraction": 0.50, "reset_time": 5000.0}}
        collector = QuotaCollector(self.store)

        def step(at, model):
            capture_agy(
                _agy_payload(conv="conv-span", email="span@example.test", model=model, quota=q),
                self.store.state,
                runtime="rt-span",
                now=at,
            )
            with patch("native_team.quota_collector.publish_runtimes", return_value={"rt-span": target}):
                collector.collect_agy(now=at)

        # Model A at 10 and 20 (same quota! Note >=15s gap so repaint writes received_at=30,
        # also test exact 10 -> 20 via direct callback time >=15s or fresh file).
        # Use 10, 26 (>=15s throttle), then B at 36, AND verify exact 10 -> 20 -> 30 when file updates.
        step(10.0, "Model A")
        # Force a second statusline sample of Model A at 20.0 (same quota, newer received_at).
        p = next(self.directory.glob("agy-*.json"))
        doc = read_json(p)
        doc["received_at"] = 20.0
        atomic_json(p, doc)
        with patch("native_team.quota_collector.publish_runtimes", return_value={"rt-span": target}):
            collector.collect_agy(now=20.0)
        step(30.0, "Model B")

        self.assertEqual(self._spans("agy1"), [("Model A", 10.0, 20.0), ("Model B", 30.0, 30.0)])
        self.assertEqual(all_switches(self.store), [("Model A", "Model B", 30.0)])
        with closing(self.store.connect()) as db:
            row = db.execute("SELECT observed_at,received_at,model FROM native_quota_sources WHERE member_id=?", (self.members["agy1"],)).fetchone()
        self.assertEqual(tuple(row), (10.0, 30.0, "Model B"))

        # Replay on fresh collector AND pass 2 writes nothing and leaves spans & quota timestamps intact!
        with patch.object(QuotaStore, "ingest", wraps=self.quota.ingest) as spy:
            with patch("native_team.quota_collector.publish_runtimes", return_value={"rt-span": target}):
                QuotaCollector(self.store).collect_agy(now=35.0)
                collector.collect_agy(now=36.0)
        self.assertEqual(spy.call_count, 0)
        self.assertEqual(self._spans("agy1"), [("Model A", 10.0, 20.0), ("Model B", 30.0, 30.0)])

        # Also verify natural capture_agy >=15s same-model extension + connection change with identical quota!
        target_conn2 = {"connection": "conn-span-2", "member_id": self.members["agy1"]}
        atomic_json(
            self.directory / "runtimes.json",
            {"enabled": True, "updated": 100.0, "runtimes": {"rt-span": target_conn2}},
        )
        capture_agy(
            _agy_payload(conv="conv-span", email="span@example.test", model="Model B", quota=q),
            self.store.state,
            runtime="rt-span",
            now=50.0,
        )
        with patch("native_team.quota_collector.publish_runtimes", return_value={"rt-span": target_conn2}):
            collector.collect_agy(now=50.0)
        with closing(self.store.connect()) as db:
            row2 = db.execute("SELECT connection,observed_at,received_at FROM native_quota_sources WHERE member_id=?", (self.members["agy1"],)).fetchone()
        self.assertEqual(tuple(row2), ("conn-span-2", 10.0, 50.0))
        self.assertEqual(self._spans("agy1"), [("Model A", 10.0, 20.0), ("Model B", 30.0, 50.0)])

    def test_c5_standalone_claude_merges_per_bucket_without_stale_overwrite(self):
        atomic_json(self.directory / "claude-shared-account.json", {"scope": "machine"})
        os.chmod(self.directory / "claude-shared-account.json", 0o600)
        enrolled_uuid = str(uuid.uuid4())
        s1_uuid = str(uuid.uuid4())
        s2_uuid = str(uuid.uuid4())
        member_id = self.store.join("claude", "claude-rules", self.root, enrolled_uuid)["id"]
        PeerStore(self.store).create(
            self.members["agy1"], "Claude Team", "C5", ["agy1", "claude-rules"], "c5"
        )
        t0 = 10_000.0
        f_rst, w_rst = t0 + 3600.0, t0 + 5 * 86400.0

        # S1 paints 10% five_hour; S2 paints stale 25% five_hour + fresh 40% seven_day.
        capture_claude(
            {
                "session_id": s1_uuid,
                "model": {"id": "claude-opus-5-5"},
                "rate_limits": {"five_hour": {"used_percentage": 90, "resets_at": f_rst}},
            },
            self.store.state,
            now=t0,
        )
        capture_claude(
            {
                "session_id": s2_uuid,
                "model": {"id": "claude-opus-5-5"},
                "rate_limits": {
                    "five_hour": {"used_percentage": 75, "resets_at": f_rst},
                    "seven_day": {"used_percentage": 60, "resets_at": w_rst},
                },
            },
            self.store.state,
            now=t0 + 30.0,
        )
        sa = read_json(self.directory / "standalone-claude.json")
        by_b = {w["bucket"]: w for w in sa["metadata"]["windows"]}
        self.assertEqual((by_b["five_hour"]["remaining"], by_b["five_hour"]["observed_at"]), (10, t0))
        self.assertEqual((by_b["seven_day"]["remaining"], by_b["seven_day"]["observed_at"]), (40, t0 + 30.0))
        key = (self.directory / "identity.key").read_bytes()
        self.assertEqual(sa["holders"]["five_hour"], pseudonym(key, "claude-session", s1_uuid))
        self.assertEqual(sa["holders"]["seven_day"], pseudonym(key, "claude-session", s2_uuid))
        for w in sa["metadata"]["windows"]:
            self.assertNotIn("session_key", w)

        # Enrolled Claude collects and gets 10% five_hour (not S2's stale 25%) + 40% seven_day.
        QuotaCollector(self.store).collect_claude(now=t0 + 40.0)
        with closing(self.store.connect()) as db:
            snap = json.loads(
                db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (member_id,)).fetchone()[0]
            )
        ew = {w["bucket"]: w for w in snap["windows"]}
        self.assertEqual((ew["five_hour"]["remaining"], ew["five_hour"]["observed_at"]), (10, t0))
        self.assertEqual((ew["seven_day"]["remaining"], ew["seven_day"]["observed_at"]), (40, t0 + 30.0))

    def test_blocker2_imported_standalone_zero_cannot_be_lifted_by_enrolled_session_while_own_topup_can(self):
        # codex-system #2266 (2):
        # Case A (imported zero): enrolled S1 paints 5h 75%@100; standalone S2 paints weekly 0%@200
        # (reset 10000) -> cooldown; S1 paints weekly 50%@220 -> MUST stay weekly 0%@200, cooldown
        # across both running and restarted collectors (and even if holders file is missing/spoofed).
        # Case B (control): S1 itself paints weekly 0%@200, then S1 paints weekly 50%@220 ->
        # genuine S1->S1 top-up updates to 50%@220, normal / ready even after collector restart.
        for mode in ("imported_zero", "imported_zero_no_sidecar", "own_zero_topup"):
            with self.subTest(mode=mode):
                sub = Path(self.root) / f"b2-{mode}"
                sub.mkdir(parents=True, exist_ok=True)
                store = Store(sub / "state")
                migrate(store)
                set_enabled(store.state, True)
                d = capture_directory(store.state)
                m1 = store.join("agy", "agy1", sub)["id"]
                m2 = store.join("codex", "code2", sub, str(uuid.uuid4()))["id"]
                PeerStore(store).create(m1, "T", "G", ["agy1", "code2"], "t")
                qs = QuotaStore(store)
                target = {"connection": "conn-s1", "member_id": m1}
                atomic_json(
                    d / "runtimes.json",
                    {"enabled": True, "updated": 250.0, "runtimes": {"rt-s1": target}},
                )
                collector = QuotaCollector(store)

                def collect(c, now_ts):
                    with patch("native_team.quota_collector.publish_runtimes", return_value={"rt-s1": target}):
                        c.collect_agy(now=now_ts)

                def state_summary(now_ts):
                    with closing(store.connect()) as db:
                        row = db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (m1,)).fetchone()
                        pol = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (m1,)).fetchone()
                        av = read_availability(db, m1, now=now_ts)
                    wins = {w["bucket"]: w for w in json.loads(row["snapshot"])["windows"]}
                    pub_av = Availability(store).get(m1)
                    return wins, pol["posture"], av["status"], av["held"], pub_av["status"]

                # Step 1: S1 paints 5h 75%@100.
                capture_agy(
                    _agy_payload(conv="S1", email="shared@example.test", quota={"gemini-five-hour": {"remaining_fraction": 0.75, "reset_time": 4000.0}}),
                    store.state, runtime="rt-s1", now=100.0,
                )
                collect(collector, 100.0)
                qs.reconcile(now=101.0, threshold=7)
                _, posture1, av1, held1, _ = state_summary(101.0)
                self.assertEqual((posture1, av1, held1), ("normal", "ready", False))

                # Step 2: weekly 0%@200 (reset 10000) from standalone S2 OR from S1 itself.
                if mode.startswith("imported_zero"):
                    capture_agy(
                        _agy_payload(conv="S2", email="shared@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.0, "reset_time": 10000.0}}),
                        store.state, runtime="unassoc-s2", now=200.0,
                    )
                    collect(collector, 200.0)
                else:
                    capture_agy(
                        _agy_payload(
                            conv="S1",
                            email="shared@example.test",
                            quota={
                                "gemini-five-hour": {"remaining_fraction": 0.75, "reset_time": 4000.0},
                                "gemini-weekly": {"remaining_fraction": 0.0, "reset_time": 10000.0},
                            },
                        ),
                        store.state, runtime="rt-s1", now=200.0,
                    )
                    collect(collector, 200.0)
                    # Even if standalone S2 updates 5h at 210, S1 retains verified ownership of weekly!
                    capture_agy(
                        _agy_payload(conv="S2", email="shared@example.test", quota={"gemini-five-hour": {"remaining_fraction": 0.74, "reset_time": 4000.0}}),
                        store.state, runtime="unassoc-s2", now=210.0,
                    )
                    collect(collector, 210.0)

                qs.reconcile(now=211.0, threshold=7)
                wins2, posture2, av2, held2, pub2 = state_summary(211.0)
                self.assertEqual((wins2["gemini-weekly"]["remaining"], wins2["gemini-weekly"]["observed_at"]), (0.0, 200.0))
                self.assertEqual((posture2, av2, held2, pub2), ("cooldown", "cooldown", True, "cooldown"))

                if mode == "imported_zero_no_sidecar":
                    # Missing per-member holder files must fall back conservatively (unknown holder != S1).
                    shutil.rmtree(d / "holders", ignore_errors=True)

                # Step 3: S1 paints weekly 50%@220 (same active reset 10000).
                capture_agy(
                    _agy_payload(
                        conv="S1",
                        email="shared@example.test",
                        quota={
                            "gemini-five-hour": {"remaining_fraction": 0.75, "reset_time": 4000.0},
                            "gemini-weekly": {"remaining_fraction": 0.50, "reset_time": 10000.0},
                        },
                    ),
                    store.state, runtime="rt-s1", now=220.0,
                )
                # Exercise restarted collector first for own_zero_topup and both running + restarted for imported_zero.
                if mode == "own_zero_topup":
                    collect(QuotaCollector(store), 220.0)
                else:
                    collect(collector, 220.0)
                qs.reconcile(now=221.0, threshold=7)
                wins3, posture3, av3, held3, pub3 = state_summary(221.0)
                if mode == "own_zero_topup":
                    self.assertEqual((wins3["gemini-weekly"]["remaining"], wins3["gemini-weekly"]["observed_at"]), (50.0, 220.0))
                    self.assertEqual((posture3, av3, held3, pub3), ("normal", "ready", False, "ready"))
                else:
                    self.assertEqual((wins3["gemini-weekly"]["remaining"], wins3["gemini-weekly"]["observed_at"]), (0.0, 200.0))
                    self.assertEqual((posture3, av3, held3, pub3), ("cooldown", "cooldown", True, "cooldown"))
                    # Restarted collector replay writes nothing and keeps cooldown!
                    with patch.object(QuotaStore, "ingest", wraps=qs.ingest) as spy:
                        collect(QuotaCollector(store), 225.0)
                    self.assertEqual(spy.call_count, 0)
                    qs.reconcile(now=226.0, threshold=7)
                    wins4, posture4, av4, held4, pub4 = state_summary(226.0)
                    self.assertEqual((wins4["gemini-weekly"]["remaining"], wins4["gemini-weekly"]["observed_at"]), (0.0, 200.0))
                    self.assertEqual((posture4, av4, held4, pub4), ("cooldown", "cooldown", True, "cooldown"))

    def test_claude_receipt_collision_and_unnamed_own_first_cold_replay(self):
        # codex-system #2270:
        # (a) Named collision: S(model A)@t-90 weekly used10; U@t-50 5h used97 + weekly used20;
        # S(model B)@t-50 weekly used40 (exact same timestamp as U!) -> MUST record model B and
        # weekly remaining 60% in BOTH warm and cold collectors!
        # (b) Unnamed own-first cold replay: S(model="")@t-80 weekly used22; U@t-50 5h used97/100
        # + weekly used20; U@t-30 drops 5h -> cold restart at t-20 MUST keep 3%/conserve and 0%/cooldown!
        t, week = 50_000.0, 59_000.0
        for warm_mode in (True, False):
            with self.subTest(case="named_collision", warm=warm_mode):
                sub = Path(self.root) / f"c-coll-{warm_mode}"
                sub.mkdir(parents=True, exist_ok=True)
                store = Store(sub / "state")
                migrate(store)
                set_enabled(store.state, True)
                d = capture_directory(store.state)
                atomic_json(d / "claude-shared-account.json", {"scope": "machine"})
                os.chmod(d / "claude-shared-account.json", 0o600)
                s_uuid, u_uuid = str(uuid.uuid4()), str(uuid.uuid4())
                mid = store.join("claude", "claude-rules", sub, s_uuid)["id"]
                p = store.join("agy", "friend", sub)["id"]
                PeerStore(store).create(p, "T", "G", ["friend", "claude-rules"], "t")
                c = QuotaCollector(store)
                capture_claude(
                    {"session_id": s_uuid, "model": {"id": "Model A"}, "rate_limits": {"seven_day": {"used_percentage": 10, "resets_at": week}}},
                    store.state, now=t - 90,
                )
                c.collect_claude(now=t - 80)
                capture_claude(
                    {
                        "session_id": u_uuid,
                        "model": {"id": "Model A"},
                        "rate_limits": {
                            "five_hour": {"used_percentage": 97, "resets_at": t + 2000},
                            "seven_day": {"used_percentage": 20, "resets_at": week},
                        },
                    },
                    store.state, now=t - 50,
                )
                c.collect_claude(now=t - 45)
                # First delivery from S(Model B) at the exact shared timestamp t-50!
                capture_claude(
                    {"session_id": s_uuid, "model": {"id": "Model B"}, "rate_limits": {"seven_day": {"used_percentage": 40, "resets_at": week}}},
                    store.state, now=t - 50,
                )
                (c if warm_mode else QuotaCollector(store)).collect_claude(now=t - 40)
                with closing(store.connect()) as db:
                    row = db.execute("SELECT model,snapshot FROM native_quota_sources WHERE member_id=?", (mid,)).fetchone()
                wins = {w["bucket"]: w for w in json.loads(row["snapshot"])["windows"]}
                self.assertEqual(row["model"], "Model B")
                self.assertEqual(wins["seven_day"]["remaining"], 60)
                self.assertEqual(wins["five_hour"]["remaining"], 3)
                self.assertEqual(all_switches(store), [("Model A", "Model B", t - 50)])

        for used, posture in ((97, "conserve"), (100, "cooldown")):
            with self.subTest(case="unnamed_own_first_cold", used=used):
                sub = Path(self.root) / f"c-unnamed-{used}"
                sub.mkdir(parents=True, exist_ok=True)
                store = Store(sub / "state")
                migrate(store)
                set_enabled(store.state, True)
                d = capture_directory(store.state)
                atomic_json(d / "claude-shared-account.json", {"scope": "machine"})
                os.chmod(d / "claude-shared-account.json", 0o600)
                s_uuid, u_uuid = str(uuid.uuid4()), str(uuid.uuid4())
                mid = store.join("claude", "claude-rules", sub, s_uuid)["id"]
                p = store.join("agy", "friend", sub)["id"]
                PeerStore(store).create(p, "T", "G", ["friend", "claude-rules"], "t")
                qs = QuotaStore(store)
                running = QuotaCollector(store)
                # S(no model) @ t-80 FIRST, then U @ t-50.
                capture_claude(
                    {"session_id": s_uuid, "rate_limits": {"seven_day": {"used_percentage": 22, "resets_at": week}}},
                    store.state, now=t - 80,
                )
                capture_claude(
                    {
                        "session_id": u_uuid,
                        "rate_limits": {
                            "five_hour": {"used_percentage": used, "resets_at": t + 2000},
                            "seven_day": {"used_percentage": 20, "resets_at": week},
                        },
                    },
                    store.state, now=t - 50,
                )
                running.collect_claude(now=t - 40)
                qs.reconcile(now=t - 40, threshold=7, include_claude=True)
                # Even if standalone-claude.json drops five_hour completely at t-30:
                sa = read_json(d / "standalone-claude.json")
                sa["metadata"]["windows"] = [
                    {"bucket": "five_hour", "remaining": None, "resets_at": None},
                    {"bucket": "seven_day", "remaining": 80, "resets_at": week, "observed_at": t - 30},
                ]
                sa["received_at"] = t - 30
                atomic_json(d / "standalone-claude.json", sa)
                os.chmod(d / "standalone-claude.json", 0o600)
                # Cold restart at t-20 MUST write nothing and keep five_hour & posture!
                with patch.object(QuotaStore, "ingest", wraps=qs.ingest) as spy:
                    QuotaCollector(store).collect_claude(now=t - 20)
                self.assertEqual(spy.call_count, 0)
                qs.reconcile(now=t - 20, threshold=7, include_claude=True)
                with closing(store.connect()) as db:
                    snap = json.loads(db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (mid,)).fetchone()[0])
                    pol = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (mid,)).fetchone()[0]
                fh = next(w for w in snap["windows"] if w["bucket"] == "five_hour")
                self.assertEqual((fh["remaining"], pol), (100 - used, posture))
                self.assertFalse((d / "receipts-claude.json").exists())

        # Equal-time exhaustion-first guard in Claude late merge: U reports seven_day=0% at t-50,
        # S(Model B) reports seven_day=60% at t-50 -> Stage B preserves 0% (cooldown) while
        # still recording S's genuine Model B switch.
        sub = Path(self.root) / "c-coll-exhausted"
        sub.mkdir(parents=True, exist_ok=True)
        store = Store(sub / "state")
        migrate(store)
        set_enabled(store.state, True)
        d = capture_directory(store.state)
        atomic_json(d / "claude-shared-account.json", {"scope": "machine"})
        os.chmod(d / "claude-shared-account.json", 0o600)
        s_uuid, u_uuid = str(uuid.uuid4()), str(uuid.uuid4())
        mid = store.join("claude", "claude-rules", sub, s_uuid)["id"]
        p = store.join("agy", "friend", sub)["id"]
        PeerStore(store).create(p, "T", "G", ["friend", "claude-rules"], "t")
        qs = QuotaStore(store)
        c = QuotaCollector(store)
        capture_claude(
            {"session_id": s_uuid, "model": {"id": "Model A"}, "rate_limits": {"seven_day": {"used_percentage": 10, "resets_at": week}}},
            store.state, now=t - 90,
        )
        c.collect_claude(now=t - 80)
        capture_claude(
            {"session_id": u_uuid, "model": {"id": "Model A"}, "rate_limits": {"seven_day": {"used_percentage": 100, "resets_at": week}}},
            store.state, now=t - 50,
        )
        c.collect_claude(now=t - 45)
        capture_claude(
            {"session_id": s_uuid, "model": {"id": "Model B"}, "rate_limits": {"seven_day": {"used_percentage": 40, "resets_at": week}}},
            store.state, now=t - 50,
        )
        QuotaCollector(store).collect_claude(now=t - 40)
        qs.reconcile(now=t - 40, threshold=7, include_claude=True)
        with closing(store.connect()) as db:
            row = db.execute("SELECT model,snapshot FROM native_quota_sources WHERE member_id=?", (mid,)).fetchone()
            pol = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (mid,)).fetchone()[0]
        wins = {w["bucket"]: w for w in json.loads(row["snapshot"])["windows"]}
        self.assertEqual((row["model"], wins["seven_day"]["remaining"], pol), ("Model B", 0, "cooldown"))
        self.assertEqual(all_switches(store), [("Model A", "Model B", t - 50)])

    def test_upgrade_from_legacy_row_backfills_own_zero_while_keeping_imported_zero_veto(self):
        # codex-system #2274 (1): simulate upgrading from a legacy A3/A4 ledger with no holder
        # files and no per-window observed_at on stored AGY windows.
        # - own_zero_upgrade: legacy native file proves S1 reported weekly 0%@100 -> unchanged
        #   first pass establishes per-member provenance (0 DB writes), then S1's 50%@220 lifts
        #   to 50%/normal/ready.
        # - imported_zero_upgrade: legacy native file only reported 5h 75%@100 while DB row
        #   holds imported weekly 0%@200 -> unchanged first pass never grants S1 weekly ownership,
        #   so S1's 50%@220 stays 0%/cooldown.
        # - own_zero_overwritten_before_upgrade: native file already moved to 50%@220 before
        #   B saw 0%@100 -> no first-hand proof, stays conservative 0%/cooldown.
        # - b_to_b_restart_control: standard B->B restart lifts own 0%->50%/normal/ready.
        for mode in (
            "own_zero_upgrade",
            "imported_zero_upgrade",
            "own_zero_overwritten_before_upgrade",
            "b_to_b_restart_control",
        ):
            with self.subTest(mode=mode):
                sub = Path(self.root) / f"upg-{mode}"
                sub.mkdir(parents=True, exist_ok=True)
                store = Store(sub / "state")
                migrate(store)
                set_enabled(store.state, True)
                d = capture_directory(store.state)
                key = (d / "identity.key").read_bytes()
                m1 = store.join("agy", "agy1", sub)["id"]
                m2 = store.join("codex", "code2", sub, str(uuid.uuid4()))["id"]
                PeerStore(store).create(m1, "T", "G", ["agy1", "code2"], "t")
                qs = QuotaStore(store)
                runtime = "rt-s1"
                source_id = pseudonym(key, "agy-runtime", runtime)
                acct = pseudonym(key, "agy-account", "upgrade@example.test")
                sess = pseudonym(key, "agy-session", "S1")
                target = {"connection": "conn-s1", "member_id": m1}
                atomic_json(
                    d / "runtimes.json",
                    {"enabled": True, "updated": 250.0, "runtimes": {runtime: target}},
                )

                def collect(c, now_ts):
                    with patch("native_team.quota_collector.publish_runtimes", return_value={runtime: target}):
                        c.collect_agy(now=now_ts)

                def state_summary(now_ts):
                    with closing(store.connect()) as db:
                        row = db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (m1,)).fetchone()
                        pol = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (m1,)).fetchone()
                        av = read_availability(db, m1, now=now_ts)
                    wins = {w["bucket"]: w for w in json.loads(row["snapshot"])["windows"]}
                    pub_av = Availability(store).get(m1)
                    return wins, pol["posture"], av["status"], pub_av["status"]

                if mode == "b_to_b_restart_control":
                    capture_agy(
                        _agy_payload(conv="S1", email="upgrade@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.0, "reset_time": 10000.0}}),
                        store.state, runtime=runtime, now=100.0,
                    )
                    collect(QuotaCollector(store), 100.0)
                    qs.reconcile(now=101.0, threshold=7)
                elif mode in ("own_zero_upgrade", "own_zero_overwritten_before_upgrade"):
                    # Legacy A3/A4 capture & DB row (no per-window observed_at, no holders dir).
                    legacy_meta = {
                        "provider": "agy",
                        "source": "agy native statusline",
                        "account_key": acct,
                        "session_key": sess,
                        "model": "Gemini 4 Neon",
                        "windows": [{"bucket": "gemini-weekly", "remaining": 0.0, "amount": None, "resets_at": 10000.0, "disabled": False}],
                    }
                    qs.ingest(m1, source_id, "conn-s1", sess, "Gemini 4 Neon", legacy_meta, 100.0, 100.0, now=100.0, model_at=100.0)
                    qs.reconcile(now=101.0, threshold=7)
                    atomic_json(
                        d / f"agy-{source_id}.json",
                        {
                            "version": 1, "source_id": source_id, "runtime": runtime,
                            "connection": "conn-s1", "member_id": m1,
                            "observed_at": 100.0, "received_at": 100.0,
                            "metadata": legacy_meta,
                        },
                    )
                    self.assertFalse((d / "holders").exists())
                else:
                    # imported_zero_upgrade: S1 native file only had 5h 75%@100, while legacy DB row
                    # holds standalone-imported weekly 0%@200.
                    own_meta = {
                        "provider": "agy",
                        "source": "agy native statusline",
                        "account_key": acct,
                        "session_key": sess,
                        "model": "Gemini 4 Neon",
                        "windows": [{"bucket": "gemini-five-hour", "remaining": 75.0, "amount": None, "resets_at": 4000.0, "disabled": False}],
                    }
                    imported_meta = {
                        **own_meta,
                        "windows": [
                            {"bucket": "gemini-five-hour", "remaining": 75.0, "amount": None, "resets_at": 4000.0, "disabled": False},
                            {"bucket": "gemini-weekly", "remaining": 0.0, "amount": None, "resets_at": 10000.0, "disabled": False},
                        ],
                    }
                    qs.ingest(m1, source_id, "conn-s1", sess, "Gemini 4 Neon", imported_meta, 200.0, 200.0, now=200.0, model_at=100.0)
                    qs.reconcile(now=201.0, threshold=7)
                    atomic_json(
                        d / f"agy-{source_id}.json",
                        {
                            "version": 1, "source_id": source_id, "runtime": runtime,
                            "connection": "conn-s1", "member_id": m1,
                            "observed_at": 100.0, "received_at": 100.0,
                            "metadata": own_meta,
                        },
                    )
                    self.assertFalse((d / "holders").exists())

                # Step 2: Process 2 (Stage B) starts up.
                if mode != "own_zero_overwritten_before_upgrade":
                    # First pass collects the unchanged legacy callback (0 DB writes).
                    with patch.object(QuotaStore, "ingest", wraps=qs.ingest) as spy:
                        collect(QuotaCollector(store), 205.0)
                    self.assertEqual(spy.call_count, 0)
                    if mode == "own_zero_upgrade":
                        holder_file = d / "holders" / f"{hashlib.sha256(m1.encode()).hexdigest()[:32]}.json"
                        self.assertTrue(holder_file.is_file())
                        # Second restart pass on unchanged file also does 0 DB writes.
                        with patch.object(QuotaStore, "ingest", wraps=qs.ingest) as spy2:
                            collect(QuotaCollector(store), 206.0)
                        self.assertEqual(spy2.call_count, 0)

                # Step 3: S1 reports weekly 50%@220 (same active reset 10000, same account).
                capture_agy(
                    _agy_payload(
                        conv="S1",
                        email="upgrade@example.test",
                        quota={
                            "gemini-five-hour": {"remaining_fraction": 0.75, "reset_time": 4000.0},
                            "gemini-weekly": {"remaining_fraction": 0.50, "reset_time": 10000.0},
                        },
                    ),
                    store.state, runtime=runtime, now=220.0,
                )
                collect(QuotaCollector(store), 220.0)
                qs.reconcile(now=221.0, threshold=7)
                wins, posture, av, pub = state_summary(221.0)
                if mode in ("own_zero_upgrade", "b_to_b_restart_control"):
                    self.assertEqual((wins["gemini-weekly"]["remaining"], wins["gemini-weekly"]["observed_at"]), (50.0, 220.0))
                    self.assertEqual((posture, av, pub), ("normal", "ready", "ready"))
                else:
                    self.assertEqual(wins["gemini-weekly"]["remaining"], 0.0)
                    self.assertEqual((posture, av, pub), ("cooldown", "cooldown", "cooldown"))

    def test_twelve_sessions_32_buckets_holder_isolation_and_corrupt_member_safety(self):
        # codex-system #2274 (2): 12 registered AGY sessions in one state directory, distinct
        # accounts, 32 accepted buckets each. Per-member holder files remain readable after
        # restart, and corrupting one member's holder file never wipes unrelated members.
        sub = Path(self.root) / "scale-12x32"
        sub.mkdir(parents=True, exist_ok=True)
        store = Store(sub / "state")
        migrate(store)
        set_enabled(store.state, True)
        d = capture_directory(store.state)
        peers = []
        runtimes = {}
        for i in range(12):
            alias = f"agy{i:02d}"
            mid = store.join("agy", alias, sub)["id"]
            rt = f"rt-{i:02d}"
            runtimes[rt] = {"connection": f"conn-{i:02d}", "member_id": mid}
            peers.append((i, alias, mid, rt, f"acct{i:02d}@example.test", f"S-{i:02d}"))
        PeerStore(store).create(peers[0][2], "T12", "Scale test", [p[1] for p in peers], "t12")
        qs = QuotaStore(store)
        atomic_json(d / "runtimes.json", {"enabled": True, "updated": 300.0, "runtimes": runtimes})

        def make_32_quota(b00_frac):
            q = {"gemini-b00": {"remaining_fraction": b00_frac, "reset_time": 10000.0}}
            for j in range(1, 32):
                q[f"gemini-b{j:02d}"] = {"remaining_fraction": 0.75, "reset_time": 10000.0}
            return q

        def collect(c, now_ts):
            with patch("native_team.quota_collector.publish_runtimes", return_value=runtimes):
                c.collect_agy(now=now_ts)

        # All 12 sessions report 32 buckets with gemini-b00 at 0%@100.
        for _, _, _, rt, email, conv in peers:
            capture_agy(_agy_payload(conv=conv, email=email, quota=make_32_quota(0.0)), store.state, runtime=rt, now=100.0)
        collect(QuotaCollector(store), 100.0)
        qs.reconcile(now=101.0, threshold=7)

        holder_max = getattr(_qcol, "AGY_HOLDER_MAX_BYTES", None)
        self.assertIsNotNone(holder_max)
        self.assertFalse((d / "holders-agy.json").exists())
        holder_files = sorted((d / "holders").glob("*.json"))
        self.assertEqual(len(holder_files), 12)
        for hf in holder_files:
            self.assertLess(hf.stat().st_size, holder_max)
            if os.name == "posix":
                self.assertEqual(hf.stat().st_mode & 0o077, 0)

        # Corrupt member 1's holder file with oversized garbage (> holder_max).
        m1_id = peers[1][2]
        m1_holder = d / "holders" / f"{hashlib.sha256(m1_id.encode()).hexdigest()[:32]}.json"
        m1_holder.write_text("X" * (holder_max + 1024), encoding="utf-8")
        if os.name == "posix":
            os.chmod(m1_holder, 0o600)
        # Snapshot bytes of member 11's holder file before member 0 and member 1 update.
        m11_id = peers[11][2]
        m11_holder = d / "holders" / f"{hashlib.sha256(m11_id.encode()).hexdigest()[:32]}.json"
        m11_before = m11_holder.read_bytes()

        # After restart: member 0 tops up 0%->50%@220 (succeeds); member 1 (corrupt holder file)
        # attempts 0%->50%@220 (stays conservative 0%/cooldown without harming others).
        capture_agy(_agy_payload(conv=peers[0][5], email=peers[0][4], quota=make_32_quota(0.50)), store.state, runtime=peers[0][3], now=220.0)
        capture_agy(_agy_payload(conv=peers[1][5], email=peers[1][4], quota=make_32_quota(0.50)), store.state, runtime=peers[1][3], now=220.0)
        collect(QuotaCollector(store), 220.0)
        qs.reconcile(now=221.0, threshold=7)

        with closing(store.connect()) as db:
            r0 = json.loads(db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (peers[0][2],)).fetchone()[0])
            p0 = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (peers[0][2],)).fetchone()[0]
            r1 = json.loads(db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (m1_id,)).fetchone()[0])
            p1 = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (m1_id,)).fetchone()[0]
        w0 = {w["bucket"]: w for w in r0["windows"]}
        w1 = {w["bucket"]: w for w in r1["windows"]}
        self.assertEqual((w0["gemini-b00"]["remaining"], p0), (50.0, "normal"))
        self.assertEqual((w1["gemini-b00"]["remaining"], p1), (0.0, "cooldown"))
        # Member 11's holder file was completely untouched by member 0 / member 1 updates.
        self.assertEqual(m11_holder.read_bytes(), m11_before)

        # Another restart: member 11 now tops up 0%->50%@240 and succeeds.
        capture_agy(_agy_payload(conv=peers[11][5], email=peers[11][4], quota=make_32_quota(0.50)), store.state, runtime=peers[11][3], now=240.0)
        collect(QuotaCollector(store), 240.0)
        qs.reconcile(now=241.0, threshold=7)
        with closing(store.connect()) as db:
            r11 = json.loads(db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (m11_id,)).fetchone()[0])
            p11 = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (m11_id,)).fetchone()[0]
        w11 = {w["bucket"]: w for w in r11["windows"]}
        self.assertEqual((w11["gemini-b00"]["remaining"], p11), (50.0, "normal"))
        self.assertEqual(len(list((d / "holders").glob("*.json"))), 12)

    def test_agy_same_time_collision_first_delivery_not_skipped(self):
        # claude-system #2273 / codex-system #2270 parity check for AGY: enrolled S1 delivers
        # a new callback (Model B, weekly 60%) at t-51, t-50 (exact shared timestamp), and t-49
        # after standalone U raised the row at t-50 (5h 3%, weekly 80%). Warm & cold agree.
        t, five, week = 50_000.0, 52_000.0, 59_000.0
        for offset, expected_weekly in ((-1.0, 80.0), (0.0, 60.0), (1.0, 60.0)):
            for restarted in (False, True):
                with self.subTest(offset=offset, restarted=restarted):
                    sub = Path(self.root) / f"agy-coll-{int(offset)}-{restarted}"
                    sub.mkdir(parents=True, exist_ok=True)
                    store = Store(sub / "state")
                    migrate(store)
                    set_enabled(store.state, True)
                    d = capture_directory(store.state)
                    m1 = store.join("agy", "agy1", sub)["id"]
                    m2 = store.join("codex", "code2", sub, str(uuid.uuid4()))["id"]
                    PeerStore(store).create(m1, "T", "G", ["agy1", "code2"], "t")
                    qs = QuotaStore(store)
                    rt = "rt-s1"
                    target = {"connection": "conn-s1", "member_id": m1}
                    atomic_json(d / "runtimes.json", {"enabled": True, "updated": t, "runtimes": {rt: target}})
                    running = QuotaCollector(store)

                    def collect(c, now_ts):
                        with patch("native_team.quota_collector.publish_runtimes", return_value={rt: target}):
                            c.collect_agy(now=now_ts)

                    capture_agy(
                        _agy_payload(conv="S1", email="coll@example.test", model="Gemini 4 Neon", quota={"gemini-weekly": {"remaining_fraction": 0.90, "reset_time": week}}),
                        store.state, runtime=rt, now=t - 90,
                    )
                    collect(running, t - 85)
                    capture_agy(
                        _agy_payload(
                            conv="U1", email="coll@example.test", model="Gemini 4 Neon",
                            quota={
                                "gemini-five-hour": {"remaining_fraction": 0.03, "reset_time": five},
                                "gemini-weekly": {"remaining_fraction": 0.80, "reset_time": week},
                            },
                        ),
                        store.state, runtime="unassoc-u1", now=t - 50,
                    )
                    collect(running, t - 45)
                    capture_agy(
                        _agy_payload(conv="S1", email="coll@example.test", model="Gemini 4 Carbon", quota={"gemini-weekly": {"remaining_fraction": 0.60, "reset_time": week}}),
                        store.state, runtime=rt, now=t - 50 + offset,
                    )
                    collect(QuotaCollector(store) if restarted else running, t - 40)
                    qs.reconcile(now=t - 40, threshold=7)
                    with closing(store.connect()) as db:
                        row = db.execute("SELECT model,snapshot FROM native_quota_sources WHERE member_id=?", (m1,)).fetchone()
                        pol = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (m1,)).fetchone()[0]
                    wins = {w["bucket"]: w for w in json.loads(row["snapshot"])["windows"]}
                    self.assertEqual(row["model"], "Gemini 4 Carbon")
                    self.assertAlmostEqual(wins["gemini-weekly"]["remaining"], expected_weekly, places=4)
                    self.assertAlmostEqual(wins["gemini-five-hour"]["remaining"], 3.0, places=4)
                    self.assertEqual(pol, "conserve")
                    self.assertEqual(all_switches(store), [("Gemini 4 Neon", "Gemini 4 Carbon", t - 50 + offset)])
                    # Subsequent cold restart writes nothing.
                    with patch.object(QuotaStore, "ingest", wraps=qs.ingest) as spy:
                        collect(QuotaCollector(store), t - 30)
                    self.assertEqual(spy.call_count, 0)

    def test_claude_review1_standalone_holder_topup_reaches_enrolled_while_others_blocked(self):
        # claude-system #2287 (1): an unenrolled holder S2 that reported weekly 0%@200 must
        # be able to propagate its own genuine top-up 50%@220 to enrolled S1, while a
        # different standalone S3, enrolled S1 alone (#2266(2)), or a spoofed holder==S1
        # must still be blocked.
        rw, r5 = 10_000.0, 4_000.0
        for case in (
            "holder_s2_topup_alone",
            "holder_s2_topup_and_s1_agrees",
            "other_standalone_s3_blocked",
            "enrolled_s1_alone_still_blocked",
            "spoofed_standalone_holder_s1_blocked",
        ):
            with self.subTest(case=case):
                sub = Path(self.root) / f"cr1-{case}"
                sub.mkdir(parents=True, exist_ok=True)
                store = Store(sub / "state")
                migrate(store)
                set_enabled(store.state, True)
                d = capture_directory(store.state)
                m1 = store.join("agy", "agy1", sub)["id"]
                m2 = store.join("codex", "code1", sub, str(uuid.uuid4()))["id"]
                PeerStore(store).create(m1, "T", "G", ["agy1", "code1"], "t")
                qs = QuotaStore(store)
                target = {"connection": "c1", "member_id": m1}
                atomic_json(d / "runtimes.json", {"enabled": True, "updated": 300.0, "runtimes": {"rt1": target}})

                def collect(c, now_ts):
                    with patch("native_team.quota_collector.publish_runtimes", return_value={"rt1": target}):
                        c.collect_agy(now=now_ts)

                def summary(now_ts):
                    with closing(store.connect()) as db:
                        snap = json.loads(db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (m1,)).fetchone()[0])
                        pol = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (m1,)).fetchone()[0]
                        av = read_availability(db, m1, now=now_ts)["status"]
                    wins = {w["bucket"]: w for w in snap["windows"]}
                    return wins["gemini-weekly"]["remaining"], pol, av, Availability(store).get(m1)["status"]

                if case == "spoofed_standalone_holder_s1_blocked":
                    # S1 itself reports weekly 0%@200; tampered standalone claiming holder=S1
                    # with 50%@220 must NEVER lift S1's own zero.
                    capture_agy(
                        _agy_payload(conv="S1", email="shared@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.0, "reset_time": rw}}),
                        store.state, runtime="rt1", now=200.0,
                    )
                    collect(QuotaCollector(store), 200.0)
                    qs.reconcile(now=201.0, threshold=7)
                    self.assertEqual(summary(201.0), (0.0, "cooldown", "cooldown", "cooldown"))
                    key = (d / "identity.key").read_bytes()
                    acct = pseudonym(key, "agy-account", "shared@example.test")
                    s1_key = pseudonym(key, "agy-session", "S1")
                    atomic_json(
                        d / "standalone-agy.json",
                        {
                            "version": 1,
                            "accounts": {
                                acct: {
                                    "observed_at": 220.0,
                                    "received_at": 220.0,
                                    "holders": {"gemini-weekly": s1_key},
                                    "metadata": {
                                        "provider": "agy",
                                        "source": "agy native statusline",
                                        "account_key": acct,
                                        "session_key": s1_key,
                                        "model": "Gemini 4 Neon",
                                        "windows": [{"bucket": "gemini-weekly", "remaining": 50.0, "amount": None, "resets_at": rw, "disabled": False, "observed_at": 220.0}],
                                    },
                                }
                            },
                        },
                    )
                    os.chmod(d / "standalone-agy.json", 0o600)
                    collect(QuotaCollector(store), 220.0)
                    qs.reconcile(now=221.0, threshold=7)
                    self.assertEqual(summary(221.0), (0.0, "cooldown", "cooldown", "cooldown"))
                    continue

                # Enrolled S1 paints 5h 75%, weekly 60%@100 -> normal.
                capture_agy(
                    _agy_payload(
                        conv="S1", email="shared@example.test",
                        quota={
                            "gemini-five-hour": {"remaining_fraction": 0.75, "reset_time": r5},
                            "gemini-weekly": {"remaining_fraction": 0.60, "reset_time": rw},
                        },
                    ),
                    store.state, runtime="rt1", now=100.0,
                )
                collect(QuotaCollector(store), 100.0)
                qs.reconcile(now=101.0, threshold=7)
                self.assertEqual(summary(101.0), (60.0, "normal", "ready", "ready"))

                # Unenrolled S2 paints weekly 0%@200 -> S1 enters cooldown.
                capture_agy(
                    _agy_payload(conv="S2", email="shared@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.0, "reset_time": rw}}),
                    store.state, runtime="unassoc", now=200.0,
                )
                collect(QuotaCollector(store), 200.0)
                qs.reconcile(now=201.0, threshold=7)
                self.assertEqual(summary(201.0), (0.0, "cooldown", "cooldown", "cooldown"))

                if case == "holder_s2_topup_alone":
                    capture_agy(
                        _agy_payload(conv="S2", email="shared@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.50, "reset_time": rw}}),
                        store.state, runtime="unassoc", now=220.0,
                    )
                    collect(QuotaCollector(store), 220.0)
                    qs.reconcile(now=221.0, threshold=7)
                    self.assertEqual(summary(221.0), (50.0, "normal", "ready", "ready"))
                elif case == "holder_s2_topup_and_s1_agrees":
                    capture_agy(
                        _agy_payload(conv="S2", email="shared@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.50, "reset_time": rw}}),
                        store.state, runtime="unassoc", now=220.0,
                    )
                    capture_agy(
                        _agy_payload(
                            conv="S1", email="shared@example.test",
                            quota={
                                "gemini-five-hour": {"remaining_fraction": 0.74, "reset_time": r5},
                                "gemini-weekly": {"remaining_fraction": 0.50, "reset_time": rw},
                            },
                        ),
                        store.state, runtime="rt1", now=230.0,
                    )
                    collect(QuotaCollector(store), 230.0)
                    qs.reconcile(now=231.0, threshold=7)
                    self.assertEqual(summary(231.0), (50.0, "normal", "ready", "ready"))
                elif case == "other_standalone_s3_blocked":
                    capture_agy(
                        _agy_payload(conv="S3", email="shared@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.50, "reset_time": rw}}),
                        store.state, runtime="unassoc", now=220.0,
                    )
                    collect(QuotaCollector(store), 220.0)
                    qs.reconcile(now=221.0, threshold=7)
                    self.assertEqual(summary(221.0), (0.0, "cooldown", "cooldown", "cooldown"))
                else:
                    # enrolled_s1_alone_still_blocked (#2266(2) control)
                    capture_agy(
                        _agy_payload(
                            conv="S1", email="shared@example.test",
                            quota={
                                "gemini-five-hour": {"remaining_fraction": 0.74, "reset_time": r5},
                                "gemini-weekly": {"remaining_fraction": 0.50, "reset_time": rw},
                            },
                        ),
                        store.state, runtime="rt1", now=230.0,
                    )
                    collect(QuotaCollector(store), 230.0)
                    qs.reconcile(now=231.0, threshold=7)
                    self.assertEqual(summary(231.0), (0.0, "cooldown", "cooldown", "cooldown"))

    def test_claude_review2_standalone_agy_shared_bound_8x32x120_and_64_window_cap(self):
        # claude-system #2287 (2): standalone-agy.json writer and both readers (quota_collector
        # and quota_alerts) share STANDALONE_AGY_MAX_BYTES, check the bound before writing,
        # handle 8 accounts x 32 buckets x 120-char names (>65536 bytes), and cap merged windows
        # at 64 so snapshots never trip _validate_snapshot.
        sa_max = getattr(_qc, "STANDALONE_AGY_MAX_BYTES", None)
        self.assertIsNotNone(sa_max)
        sub = Path(self.root) / "cr2-sa-bound"
        sub.mkdir(parents=True, exist_ok=True)
        store = Store(sub / "state")
        migrate(store)
        set_enabled(store.state, True)
        d = capture_directory(store.state)
        m1 = store.join("agy", "agy1", sub)["id"]
        m2 = store.join("codex", "code1", sub, str(uuid.uuid4()))["id"]
        PeerStore(store).create(m1, "T", "G", ["agy1", "code1"], "t")
        qs = QuotaStore(store)
        target = {"connection": "c1", "member_id": m1}
        atomic_json(d / "runtimes.json", {"enabled": True, "updated": 300.0, "runtimes": {"rt1": target}})
        # Seed enrolled S1 on acct0@example.test with normal quota.
        capture_agy(
            _agy_payload(conv="S1", email="acct0@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.80, "reset_time": 600_000.0}}),
            store.state, runtime="rt1", now=100.0,
        )
        with patch("native_team.quota_collector.publish_runtimes", return_value={"rt1": target}):
            QuotaCollector(store).collect_agy(now=100.0)
        qs.reconcile(now=101.0, threshold=7)

        # Write 8 distinct standalone accounts, each with 32 buckets x 120-char names (>65536 bytes).
        # Account 0 carries gemini-weekly=0%; account 7 carries gemini-weekly=5% for pre-invocation alerts.
        for i in range(8):
            q = {("gemini-b%02d-" % j).ljust(120, "x"): {"remaining_fraction": 0.50, "reset_time": 600_000.0} for j in range(31)}
            q["gemini-weekly"] = {"remaining_fraction": (0.0 if i == 0 else (0.05 if i == 7 else 0.50)), "reset_time": 600_000.0}
            capture_agy(
                _agy_payload(conv=f"standalone-{i}", email=f"acct{i}@example.test", quota=q),
                store.state, runtime="unassoc", now=110.0 + i,
            )
        sa_path = d / "standalone-agy.json"
        size = sa_path.stat().st_size
        self.assertGreater(size, 65536)
        self.assertLessEqual(size, sa_max)
        if os.name == "posix":
            self.assertEqual(sa_path.stat().st_mode & 0o077, 0)

        # Collector reads the >65536-byte file and imports acct0's weekly 0% -> S1 cooldown!
        with patch("native_team.quota_collector.publish_runtimes", return_value={"rt1": target}):
            QuotaCollector(store).collect_agy(now=150.0)
        qs.reconcile(now=151.0, threshold=7)
        with closing(store.connect()) as db:
            pol = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (m1,)).fetchone()[0]
        self.assertEqual(pol, "cooldown")

        # Pre-invocation hook reads the same >65536-byte file and emits a warning alert for acct7 (5%).
        hook_res = agy_pre_invocation_hook(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "standalone-7",
                "modelName": "Gemini 4 Neon",
            },
            state=store.state,
            now=151.0,
        )
        self.assertTrue(hook_res.get("injectSteps"))

        # 64-window cap: feeding 32 + 32 + 10 = 74 distinct buckets to acct0 stays <= 64 windows,
        # preserves the active 0% gemini-weekly bucket, and never fails _validate_snapshot.
        for batch in (1, 2):
            q_extra = {f"gemini-extra-{batch}-{j:02d}": {"remaining_fraction": 0.50, "reset_time": 600_000.0} for j in range(32)}
            capture_agy(
                _agy_payload(conv="standalone-0", email="acct0@example.test", quota=q_extra),
                store.state, runtime="unassoc", now=160.0 + batch,
            )
        sa_data = read_json(sa_path, sa_max)
        key = (d / "identity.key").read_bytes()
        acct0 = pseudonym(key, "agy-account", "acct0@example.test")
        acct0_wins = sa_data["accounts"][acct0]["metadata"]["windows"]
        self.assertLessEqual(len(acct0_wins), 64)
        self.assertIn("gemini-weekly", {w["bucket"] for w in acct0_wins})
        with patch("native_team.quota_collector.publish_runtimes", return_value={"rt1": target}):
            QuotaCollector(store).collect_agy(now=170.0)
        with closing(store.connect()) as db:
            stored_wins = json.loads(db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (m1,)).fetchone()[0])["windows"]
        self.assertLessEqual(len(stored_wins), 64)

        # Write-time bound enforcement: when STANDALONE_AGY_MAX_BYTES is tight, oldest other
        # accounts are evicted so the file never outgrows its readers.
        tight = 24_000
        with patch.object(_qc, "STANDALONE_AGY_MAX_BYTES", tight):
            capture_agy(
                _agy_payload(conv="standalone-new", email="newest@example.test", quota={"gemini-weekly": {"remaining_fraction": 0.0, "reset_time": 600_000.0}}),
                store.state, runtime="unassoc", now=180.0,
            )
        self.assertLessEqual(sa_path.stat().st_size, tight)
        newest_acct = pseudonym(key, "agy-account", "newest@example.test")
        self.assertIn(newest_acct, read_json(sa_path, tight)["accounts"])

    def test_claude_review3_payload_change_refreshes_sibling_zero_while_redraw_does_not(self):
        # claude-system #2287 (3): when sibling S2 reports weekly 0% alongside a 5h rollover
        # in the same freshly fetched payload, weekly takes the new payload timestamp so idle
        # S1 (and a new sibling S3 on a running monitor) both see cooldown; an identical or
        # model-only redraw keeps the old timestamp (#2267(3)).
        for mode in ("cold_monitor_at_20100", "running_monitor_through_150", "identical_redraw_control", "model_only_redraw_control"):
            with self.subTest(mode=mode):
                sub = Path(self.root) / f"cr3-{mode}"
                sub.mkdir(parents=True, exist_ok=True)
                store = Store(sub / "state")
                migrate(store)
                set_enabled(store.state, True)
                d = capture_directory(store.state)
                m1 = store.join("agy", "agy1", sub)["id"]
                m2 = store.join("agy", "agy2", sub)["id"]
                m3 = store.join("codex", "code1", sub, str(uuid.uuid4()))["id"]
                PeerStore(store).create(m1, "T", "G", ["agy1", "agy2", "code1"], "t")
                qs = QuotaStore(store)
                rts = {
                    "rt1": {"connection": "c1", "member_id": m1},
                    "rt2": {"connection": "c2", "member_id": m2},
                }
                atomic_json(d / "runtimes.json", {"enabled": True, "updated": 25_000.0, "runtimes": rts})

                def collect(c, now_ts):
                    with patch("native_team.quota_collector.publish_runtimes", return_value=rts):
                        c.collect_agy(now=now_ts)

                def q(gw, g5, r5):
                    return {
                        "gemini-weekly": {"remaining_fraction": gw, "reset_time": 600_000.0},
                        "gemini-five-hour": {"remaining_fraction": g5, "reset_time": r5},
                    }

                # Idle S1 reads weekly 40%, 5h 80%@100.
                capture_agy(_agy_payload(conv="S1", email="sib@example.test", quota=q(0.40, 0.80, 20_000.0)), store.state, runtime="rt1", now=100.0)
                collect(QuotaCollector(store), 100.0)
                # Enrolled sibling S2 hits weekly 0%, 5h 50%@150.
                capture_agy(_agy_payload(conv="S2", email="sib@example.test", quota=q(0.0, 0.50, 20_000.0)), store.state, runtime="rt2", now=150.0)
                if mode in ("running_monitor_through_150", "identical_redraw_control", "model_only_redraw_control"):
                    collect(QuotaCollector(store), 150.0)

                if mode in ("cold_monitor_at_20100", "running_monitor_through_150"):
                    # At 20100, S2's 5h rolls over to 100% (new reset 38000); weekly still 0%.
                    capture_agy(_agy_payload(conv="S2", email="sib@example.test", quota=q(0.0, 1.0, 38_000.0)), store.state, runtime="rt2", now=20_100.0)
                elif mode == "identical_redraw_control":
                    capture_agy(_agy_payload(conv="S2", email="sib@example.test", quota=q(0.0, 0.50, 20_000.0)), store.state, runtime="rt2", now=20_100.0)
                else:
                    capture_agy(_agy_payload(conv="S2", email="sib@example.test", model="Gemini 4 Carbon", quota=q(0.0, 0.50, 20_000.0)), store.state, runtime="rt2", now=20_100.0)

                collect(QuotaCollector(store), 20_100.0)
                qs.reconcile(now=20_101.0, threshold=7)
                with closing(store.connect()) as db:
                    s2_wins = {
                        w["bucket"]: w
                        for w in json.loads(db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (m2,)).fetchone()[0])["windows"]
                    }
                    s1_pol = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (m1,)).fetchone()[0]
                if mode in ("cold_monitor_at_20100", "running_monitor_through_150"):
                    self.assertEqual(s2_wins["gemini-weekly"]["observed_at"], 20_100.0)
                    self.assertEqual(s1_pol, "cooldown")
                else:
                    self.assertEqual(s2_wins["gemini-weekly"]["observed_at"], 150.0)
                    self.assertEqual(s1_pol, "unknown")

    def test_codex_b5_undated_weekly_zero_rollover_enrolled_standalone_and_controls(self):
        # codex-system #2292: when weekly has NO reset_time (undated) and S2 includes weekly 0%
        # alongside a 5h rollover at 20100 (>300s after 150), both standalone and enrolled S2
        # must refresh weekly's timestamp to 20100 across cold and running monitors, while
        # omitting weekly, identical/model-only redraws, and default select_window calls keep 150.
        select_window = getattr(_qc, "select_window", None)
        self.assertIsNotNone(select_window)
        w0 = {"bucket": "gemini-weekly", "remaining": 0.0, "amount": None, "resets_at": None, "disabled": False}
        self.assertEqual(
            select_window(w0, w0, inc_at=20_100.0, cur_at=150.0, inc_session="S2", cur_session="S2", allow_same_session_rise=True, now=20_100.0),
            "cur",
        )
        self.assertEqual(
            select_window(w0, w0, inc_at=20_100.0, cur_at=150.0, inc_session="S2", cur_session="S2", allow_same_session_rise=True, same_holder_fresh_payload=True, now=20_100.0),
            "inc",
        )

        def q_undated(gw, g5, r5):
            out = {"gemini-five-hour": {"remaining_fraction": g5, "reset_time": r5}}
            if gw is not None:
                out["gemini-weekly"] = {"remaining_fraction": gw}
            return out

        for kind in ("standalone", "enrolled"):
            for mode in ("cold_monitor", "running_monitor", "omitted_weekly", "identical_redraw", "model_only_redraw"):
                with self.subTest(kind=kind, mode=mode):
                    sub = Path(self.root) / f"b6-{kind}-{mode}"
                    sub.mkdir(parents=True, exist_ok=True)
                    store = Store(sub / "state")
                    migrate(store)
                    set_enabled(store.state, True)
                    d = capture_directory(store.state)
                    m1 = store.join("agy", "agy1", sub)["id"]
                    members_list = ["agy1"]
                    rts = {"rt1": {"connection": "c1", "member_id": m1}}
                    m2 = None
                    if kind == "enrolled":
                        m2 = store.join("agy", "agy2", sub)["id"]
                        members_list.append("agy2")
                        rts["rt2"] = {"connection": "c2", "member_id": m2}
                    store.join("codex", "code1", sub, str(uuid.uuid4()))
                    members_list.append("code1")
                    PeerStore(store).create(m1, "T", "G", members_list, "t")
                    qs = QuotaStore(store)
                    atomic_json(d / "runtimes.json", {"enabled": True, "updated": 25_000.0, "runtimes": rts})
                    s2_rt = "rt2" if kind == "enrolled" else "unassoc-s2"

                    def collect(c, now_ts):
                        with patch("native_team.quota_collector.publish_runtimes", return_value=rts):
                            c.collect_agy(now=now_ts)

                    # S1 reads dated 5h 80% + undated weekly 40%@100.
                    capture_agy(_agy_payload(conv="S1", email="und0@example.test", quota=q_undated(0.40, 0.80, 20_000.0)), store.state, runtime="rt1", now=100.0)
                    collect(QuotaCollector(store), 100.0)
                    qs.reconcile(now=101.0, threshold=7)

                    # S2 hits undated weekly 0% + 5h 50%@150.
                    capture_agy(_agy_payload(conv="S2", email="und0@example.test", quota=q_undated(0.0, 0.50, 20_000.0)), store.state, runtime=s2_rt, now=150.0)
                    if mode != "cold_monitor":
                        collect(QuotaCollector(store), 150.0)
                        if mode == "running_monitor":
                            qs.reconcile(now=151.0, threshold=7)

                    # At 20100: rollover (with or without weekly) or unchanged/model-only redraw.
                    if mode in ("cold_monitor", "running_monitor"):
                        capture_agy(_agy_payload(conv="S2", email="und0@example.test", quota=q_undated(0.0, 1.0, 38_000.0)), store.state, runtime=s2_rt, now=20_100.0)
                    elif mode == "omitted_weekly":
                        capture_agy(_agy_payload(conv="S2", email="und0@example.test", quota=q_undated(None, 1.0, 38_000.0)), store.state, runtime=s2_rt, now=20_100.0)
                    elif mode == "identical_redraw":
                        capture_agy(_agy_payload(conv="S2", email="und0@example.test", quota=q_undated(0.0, 0.50, 20_000.0)), store.state, runtime=s2_rt, now=20_100.0)
                    else:
                        capture_agy(_agy_payload(conv="S2", email="und0@example.test", model="Gemini 4 Carbon", quota=q_undated(0.0, 0.50, 20_000.0)), store.state, runtime=s2_rt, now=20_100.0)

                    collect(QuotaCollector(store), 20_100.0)
                    qs.reconcile(now=20_101.0, threshold=7)
                    target_mid = m2 if kind == "enrolled" else m1
                    with closing(store.connect()) as db:
                        wins = {
                            w["bucket"]: w
                            for w in json.loads(db.execute("SELECT snapshot FROM native_quota_sources WHERE member_id=?", (target_mid,)).fetchone()[0])["windows"]
                        }
                        s1_pol = db.execute("SELECT posture FROM native_quota_policy WHERE member_id=?", (m1,)).fetchone()[0]
                        s1_av = read_availability(db, m1, now=20_101.0)["status"]
                    if mode in ("cold_monitor", "running_monitor"):
                        self.assertEqual((wins["gemini-weekly"]["remaining"], wins["gemini-weekly"]["observed_at"]), (0.0, 20_100.0))
                        self.assertEqual((s1_pol, s1_av), ("cooldown", "cooldown"))
                    else:
                        self.assertEqual(wins["gemini-weekly"]["observed_at"], 150.0)
                        self.assertNotEqual(s1_pol, "cooldown")


if __name__ == "__main__":
    unittest.main()
