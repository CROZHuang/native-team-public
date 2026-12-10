from native_team.peer_tasks import PeerTasks
from native_team.peer_decisions import PeerDecisions
from native_team.store import TeamError
from test_peers import PeerFixture


class PeerTaskTests(PeerFixture):
    def test_manifest_baseline_distinguishes_selected_files(self):
        import subprocess
        from native_team.change_manifest import build

        root = self.root / "source"
        root.mkdir()

        def git(*args):
            subprocess.run(
                ["git", "-C", str(root), *args], capture_output=True, check=True
            )

        git("init")
        for name in ("stable", "remove", "change"):
            (root / name).write_bytes(b"old")
        git("add", "--", ".")
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "base",
        )
        (root / "remove").unlink()
        (root / "change").write_text("new")
        (root / "new").write_text("added")
        from unittest.mock import patch

        for error in (
            FileNotFoundError("git unavailable"),
            subprocess.TimeoutExpired("git", 10),
        ):
            with (
                patch("native_team.change_manifest.subprocess.run", side_effect=error),
                self.assertRaisesRegex(TeamError, "Git base"),
            ):
                build(root, ["stable"], "HEAD")
        result = build(root, ["stable", "change", "remove", "new"], "HEAD")
        self.assertEqual(
            [(f["path"], f["status"]) for f in result["files"]],
            [("change", "modified"), ("remove", "deleted"), ("new", "added")],
        )

    def test_manifest_tracks_latest_report_and_rejects_unscoped_changes(self):
        from native_team.change_manifest import build, validate
        from native_team.workbench_data import team_detail

        team = self.team["id"]
        owner, reviewer = self.members["code2"], self.members["agy2"]
        self.peers.update_member(owner, team, "code2", 1, paths=["src"])
        self.sync("agy1")
        self.tasks.create(
            self.members["agy1"],
            team,
            "code2",
            "agy2",
            "Review",
            "Verify",
            "manifest",
            ["src"],
        )
        self.sync("code2")
        first = self.tasks.take(owner, team)
        source = self.root / "src" / "image.bin"
        source.parent.mkdir()
        source.write_bytes(bytes([0, 1, 2]))
        link = self.root / "linked-src"
        try:
            link.symlink_to(source.parent, target_is_directory=True)
        except OSError:
            pass
        else:
            with self.assertRaises(TeamError):
                build(self.root, ["linked-src/image.bin"])
        manifest = build(self.root, ["src/image.bin"])
        self.assertEqual(manifest["files"][0]["status"], "binary")
        for bad in [
            {"files": [manifest["files"][0]] * 65},
            {"files": [{**manifest["files"][0], "path": "../outside"}]},
            {"files": [{**manifest["files"][0], "path": "sibling/x"}]},
            {"files": [{**manifest["files"][0], "fingerprint": "contents"}]},
        ]:
            with self.assertRaises(TeamError):
                self.tasks.report(
                    owner, first["id"], first["revision"], "Done", "Check", changes=bad
                )
        with self.assertRaises(TeamError):
            validate(manifest, [])
        submitted = self.tasks.report(
            owner, first["id"], first["revision"], "Done", "Check", changes=manifest
        )
        detail = team_detail(self.store.state, team)["tasks"]["items"][0]
        self.assertEqual(
            detail["changes"], {**manifest, "revision": submitted["revision"]}
        )
        self.sync("agy2")
        self.tasks.review(
            reviewer, first["id"], submitted["revision"], "revise", "Update"
        )
        self.sync("code2")
        again = self.tasks.take(owner, team)
        self.tasks.report(
            owner, first["id"], again["revision"], "Revised", "Second round"
        )
        self.assertIsNone(self.tasks.get(owner, first["id"])["task"]["changes"])

    def test_stranded_writer_requires_explicit_recovery_and_old_result_is_fenced(self):
        task = self.tasks.create(
            self.members["agy1"],
            self.team["id"],
            "code2",
            "agy2",
            "Read",
            "Evidence",
            "recovery",
        )
        self.sync("code2")
        claim = self.tasks.take(self.members["code2"], self.team["id"])
        self.peers.update_member(
            self.members["code2"], self.team["id"], "code2", 1, state="inactive"
        )
        self.sync("agy1")
        for instruction, evidence in [("", "Stopped"), ("Recover", "")]:
            with self.assertRaises(TeamError):
                self.tasks.recover(
                    self.members["agy1"],
                    task["id"],
                    claim["revision"],
                    instruction,
                    evidence,
                )
        recovered = self.tasks.recover(
            self.members["agy1"],
            task["id"],
            claim["revision"],
            "User authorizes recovery after closing the writer",
            "Native process exit confirmed by user",
        )
        with self.assertRaises(TeamError):
            self.tasks.report(
                self.members["code2"], task["id"], claim["revision"], "Stale", "Stale"
            )
        changed = self.tasks.handoff(
            self.members["agy1"],
            task["id"],
            recovered["revision"],
            owner_alias="code3",
            reason="Continue from preserved evidence",
        )
        self.sync("code3")
        claimed = self.tasks.take(self.members["code3"], self.team["id"])
        self.assertEqual(claimed["id"], changed["id"])

    def test_inactive_decision_participant_cannot_be_silently_excluded(self):
        decision = self.decisions.propose(
            self.members["agy1"],
            self.team["id"],
            "Contract",
            "A",
            ["code2"],
            "omission",
        )
        self.peers.update_member(
            self.members["code2"], self.team["id"], "code2", 1, state="inactive"
        )
        self.sync("agy1")
        with self.assertRaises(TeamError):
            self.decisions.propose(
                self.members["agy1"],
                self.team["id"],
                "Contract",
                "B",
                ["code3"],
                "replacement",
                supersedes=decision["id"],
            )
        replacement = self.decisions.propose(
            self.members["agy1"],
            self.team["id"],
            "Contract",
            "B",
            ["code3"],
            "replacement",
            supersedes=decision["id"],
            user_instruction="User moves the inactive workstream to code3",
        )
        self.sync("code3")
        self.assertEqual(
            self.decisions.respond(
                self.members["code3"],
                replacement["id"],
                1,
                "agree",
                "Reviewed the original objection and the revised contract",
            )["state"],
            "agreed",
        )

    def test_team_closure_preserves_history_and_requires_no_outstanding_claims(self):
        task = self.tasks.create(
            self.members["agy1"],
            self.team["id"],
            "code2",
            "agy2",
            "Read",
            "Evidence",
            "closure",
        )
        with self.assertRaises(TeamError):
            self.peers.set_state(
                self.members["agy1"],
                self.team["id"],
                1,
                "done",
                "Finish the team",
                "Checks pass",
            )
        self.tasks.cancel(
            self.members["agy1"], task["id"], task["revision"], "User drops this task"
        )
        done = self.peers.set_state(
            self.members["agy1"],
            self.team["id"],
            1,
            "done",
            "Finish this team",
            "All scoped work reconciled",
        )
        self.assertEqual(done["state"], "done")
        self.assertEqual(
            self.peers.sync(self.members["code2"], self.team["id"])["action"], "done"
        )
        self.assertEqual(
            self.tasks.get(self.members["code2"], task["id"])["task"]["state"],
            "cancelled",
        )

    def test_inactive_executor_does_not_prevent_reviewer_only_handoff(self):
        task = self.tasks.create(
            self.members["agy1"],
            self.team["id"],
            "code2",
            "agy2",
            "Read",
            "Evidence",
            "late-review",
        )
        self.sync("code2")
        claimed = self.tasks.take(self.members["code2"], self.team["id"])
        self.peers.update_member(
            self.members["code2"], self.team["id"], "code2", 1, state="inactive"
        )
        report = self.tasks.report(
            self.members["code2"],
            task["id"],
            claimed["revision"],
            "Late result",
            "Evidence",
        )
        self.peers.update_member(
            self.members["agy2"], self.team["id"], "agy2", 1, state="inactive"
        )
        self.sync("agy1")
        changed = self.tasks.handoff(
            self.members["agy1"],
            task["id"],
            report["revision"],
            reviewer_alias="code3",
            reason="Review remains useful",
        )
        self.assertEqual(changed["state"], "review")
        self.assertEqual(changed["owner"], self.members["code2"])
        self.sync("code3")
        self.assertEqual(
            self.tasks.review(
                self.members["code3"],
                task["id"],
                changed["revision"],
                "accept",
                "Verified",
            )["state"],
            "accepted",
        )

    def test_competing_replacements_cannot_both_become_current(self):
        first = self.decisions.propose(
            self.members["agy1"], self.team["id"], "Contract", "A", ["code2"], "first"
        )
        replacements = [
            self.decisions.propose(
                self.members["agy1"],
                self.team["id"],
                "Contract",
                text,
                ["code2"],
                text,
                supersedes=first["id"],
            )
            for text in ("B", "C")
        ]
        self.sync("code2")
        self.decisions.respond(
            self.members["code2"], replacements[0]["id"], 1, "agree", "B works"
        )
        self.assertEqual(
            self.decisions.get(self.members["agy1"], replacements[1]["id"])["state"],
            "superseded",
        )
        self.sync("code2")
        with self.assertRaises(TeamError):
            self.decisions.respond(
                self.members["code2"],
                replacements[1]["id"],
                1,
                "agree",
                "Cannot also replace A with C",
            )

    def setUp(self):
        super().setUp()
        self.tasks = PeerTasks(self.peers)
        self.decisions = PeerDecisions(self.peers)
        self.sync_all()

    def sync_all(self):
        for alias in self.members:
            self.sync(alias)

    def create(self, key="task", owner="code2", reviewer="agy2", paths=None):
        return self.tasks.create(
            self.members["agy1"],
            self.team["id"],
            owner,
            reviewer,
            "Read fixture",
            "Verifiable answer",
            key,
            paths,
        )

    def report(self, owner="code2"):
        task = self.tasks.take(self.members[owner], self.team["id"])
        return self.tasks.report(
            self.members[owner],
            task["id"],
            task["revision"],
            "Answer",
            "Fixture evidence",
        )

    def test_any_provider_executes_and_only_designated_independent_peer_accepts(self):
        task = self.create()
        report = self.report()
        for wrong in ("agy1", "code2", "code4"):
            with self.assertRaises(TeamError):
                self.tasks.review(
                    self.members[wrong],
                    task["id"],
                    report["revision"],
                    "accept",
                    "Guess",
                )
        accepted = self.tasks.review(
            self.members["agy2"],
            task["id"],
            report["revision"],
            "accept",
            "Independently verified",
        )
        self.assertEqual(accepted["state"], "accepted")
        later = self.tasks.create(
            self.members["code3"],
            self.team["id"],
            "agy2",
            "code4",
            "Follow-on",
            "Evidence",
            "follow-on",
        )
        report = self.report("agy2")
        self.assertEqual(report["id"], later["id"])
        self.tasks.review(
            self.members["code4"], later["id"], report["revision"], "accept", "Checked"
        )
        with self.assertRaises(TeamError):
            self.create("self-review", owner="agy1", reviewer="agy1")

    def test_claims_require_current_context_and_repeated_take_resumes_same_claim(self):
        task = self.create()
        self.peers.update_member(
            self.members["agy2"], self.team["id"], "agy2", 1, lane="Independent review"
        )
        with self.assertRaises(TeamError):
            self.tasks.take(self.members["code2"], self.team["id"])
        self.sync("code2")
        first = self.tasks.take(self.members["code2"], self.team["id"])
        second = self.tasks.take(self.members["code2"], self.team["id"])
        self.assertEqual(first, second)
        self.assertEqual(first["id"], task["id"])

    def test_inactive_executor_keeps_write_reservation_and_can_preserve_late_evidence(
        self,
    ):
        self.peers.update_member(
            self.members["code2"], self.team["id"], "code2", 1, paths=["src"]
        )
        self.sync_all()
        task = self.create(paths=["src/module.py"])
        claimed = self.tasks.take(self.members["code2"], self.team["id"])
        self.peers.update_member(
            self.members["agy1"],
            self.team["id"],
            "code2",
            2,
            state="inactive",
            user_instruction="User paused this executor",
        )
        with self.assertRaises(TeamError):
            self.peers.update_member(
                self.members["code3"], self.team["id"], "code3", 1, paths=["src"]
            )
        self.sync("agy1")
        with self.assertRaises(TeamError):
            self.tasks.handoff(
                self.members["agy1"],
                task["id"],
                claimed["revision"],
                owner_alias="code3",
                reason="Try taking an active claim",
            )
        late = self.tasks.report(
            self.members["code2"],
            task["id"],
            claimed["revision"],
            "Finished before pause",
            "Preserved evidence",
        )
        self.assertEqual(late["state"], "review")
        with self.assertRaises(TeamError):
            self.tasks.take(self.members["code2"], self.team["id"])
        self.peers.update_member(
            self.members["code3"], self.team["id"], "code3", 1, paths=["src"]
        )

    def test_inactive_reviewer_is_visible_and_replacement_does_not_strand_review(self):
        self.create()
        self.peers.update_member(
            self.members["agy2"], self.team["id"], "agy2", 1, state="inactive"
        )
        self.sync_all()
        report = self.report()
        self.assertEqual(report["reviewer_handoff_needed"], 1)
        handed = self.tasks.handoff(
            self.members["code2"],
            report["id"],
            report["revision"],
            reviewer_alias="code3",
            reason="Review peer paused; request independent code3 review",
        )
        self.assertEqual(handed["state"], "review")
        with self.assertRaises(TeamError):
            self.tasks.review(
                self.members["code3"],
                handed["id"],
                handed["revision"],
                "accept",
                "Before context sync",
            )
        self.sync("code3")
        self.assertEqual(
            self.tasks.review(
                self.members["code3"],
                handed["id"],
                handed["revision"],
                "accept",
                "Verified preserved evidence",
            )["state"],
            "accepted",
        )

    def test_explicit_release_then_handoff_preserves_history_and_rejects_stale_result(
        self,
    ):
        task = self.create()
        claimed = self.tasks.take(self.members["code2"], self.team["id"])
        released = self.tasks.release(
            self.members["code2"],
            task["id"],
            claimed["revision"],
            "Stopping writes",
            "Partial source reference",
        )
        handed = self.tasks.handoff(
            self.members["agy1"],
            task["id"],
            released["revision"],
            owner_alias="code3",
            reason="Continue from checkpoint",
        )
        with self.assertRaises(TeamError):
            self.tasks.report(
                self.members["code2"],
                task["id"],
                claimed["revision"],
                "Late",
                "Old result",
            )
        self.sync("code3")
        self.assertEqual(
            self.tasks.take(self.members["code3"], self.team["id"])["owner"],
            self.members["code3"],
        )
        record = self.tasks.get(self.members["agy2"], task["id"])
        self.assertEqual(
            [h["kind"] for h in record["history"]],
            ["assigned", "claimed", "released", "handoff", "claimed"],
        )
        self.assertEqual(handed["evidence"], "Partial source reference")

    def test_revision_rounds_are_bounded(self):
        self.create()
        for _ in range(2):
            report = self.report()
            self.tasks.review(
                self.members["agy2"],
                report["id"],
                report["revision"],
                "revise",
                "Concrete missing evidence",
            )
        report = self.report()
        with self.assertRaises(TeamError):
            self.tasks.review(
                self.members["agy2"],
                report["id"],
                report["revision"],
                "revise",
                "Endless debate",
            )
        self.assertEqual(
            self.tasks.review(
                self.members["agy2"],
                report["id"],
                report["revision"],
                "block",
                "Needs a substantive decision",
            )["state"],
            "blocked",
        )

    def test_message_ack_is_not_agreement_and_one_peer_cannot_override_an_objection(
        self,
    ):
        decision = self.decisions.propose(
            self.members["agy1"],
            self.team["id"],
            "Interface",
            "Use the proposed contract",
            ["agy2", "code2"],
            "contract",
        )
        self.sync_all()
        self.assertEqual(
            self.decisions.get(self.members["code3"], decision["id"])["state"],
            "proposed",
        )
        with self.assertRaises(TeamError):
            self.decisions.respond(
                self.members["agy1"], decision["id"], 1, "agree", "I initiated it"
            )
        dispute = self.decisions.respond(
            self.members["agy2"],
            decision["id"],
            1,
            "object",
            "Missing failure contract",
        )
        self.assertEqual(dispute["state"], "disputed")
        still_disputed = self.decisions.respond(
            self.members["code2"],
            decision["id"],
            dispute["revision"],
            "agree",
            "My portion is sound",
        )
        self.assertEqual(still_disputed["state"], "disputed")
        agreed = self.decisions.respond(
            self.members["agy2"],
            decision["id"],
            still_disputed["revision"],
            "agree",
            "Failure contract clarified",
        )
        self.assertEqual(agreed["state"], "agreed")
        self.assertTrue(
            self.peers.sync(self.members["code3"], self.team["id"])["sync_required"]
        )

    def test_replacement_cannot_exclude_a_previously_affected_peer(self):
        first = self.decisions.propose(
            self.members["agy1"],
            self.team["id"],
            "Contract",
            "Initial proposal",
            ["agy2", "code2"],
            "initial",
        )
        with self.assertRaises(TeamError):
            self.decisions.propose(
                self.members["code3"],
                self.team["id"],
                "Contract",
                "Ignore one peer",
                ["code2"],
                "bad-replacement",
                first["id"],
            )

    def test_the_reporting_rule_in_the_tool_description_matches_the_code(self):
        from native_team import peer_tools

        registered = {}

        class DummyMCP:
            def tool(self):
                def wrap(fn):
                    registered[fn.__name__] = fn
                    return fn

                return wrap

        peer_tools.register(DummyMCP(), self.peers, lambda: self.members["code2"])
        report = registered["peer_task_report"]
        for phrase in (
            "reports once per claim",
            "blocked=True means only that you could not do the work",
            "is a normal report",
            "anything you did not check in unverified",
        ):
            self.assertIn(phrase, report.__doc__)

        # Finished work whose result is bad news: a normal report, with the findings.
        self.create("bad-news")
        claim = self.tasks.take(self.members["code2"], self.team["id"])
        done = report(
            claim["id"],
            claim["revision"],
            "Ran the suite: 3 of 40 tests fail",
            "Log excerpt of the three failures",
            unverified=["Windows"],
        )
        self.assertEqual((done["state"], done["unverified"]), ("review", ["Windows"]))
        # Once per claim: the same executor cannot report that claim again.
        with self.assertRaisesRegex(TeamError, "Only the current claimed executor"):
            report(claim["id"], done["revision"], "Again", "Again")
        # Work that could not be done: the only case for blocked=True.
        self.create("no-access")
        second = self.tasks.take(self.members["code2"], self.team["id"])
        self.assertNotEqual(second["id"], claim["id"])
        stuck = report(
            second["id"],
            second["revision"],
            "Could not start",
            "No access to the fixture",
            blocked=True,
        )
        self.assertEqual(stuck["state"], "blocked")

    def test_unverified_items_validate_round_trip_show_in_review_sync_and_stay_optional(
        self,
    ):
        from native_team import peer_tools

        # 1. Omitting unverified changes nothing on report, get, or sync.
        plain_task = self.create("plain-report")
        plain_report = self.report()
        self.assertNotIn("unverified", plain_report)
        self.assertNotIn(
            "unverified", self.tasks.get(self.members["agy2"], plain_task["id"])["task"]
        )
        plain_sync_tasks = {
            t["id"]: t
            for t in self.peers.sync(self.members["agy2"], self.team["id"])["tasks"]
        }
        self.assertNotIn("unverified", plain_sync_tasks[plain_task["id"]])

        # 2. Invalid types and sizes are rejected without advancing revision/state.
        checked_task = self.create("checked-report", owner="code3", reviewer="agy2")
        self.sync("code3")
        claimed = self.tasks.take(self.members["code3"], self.team["id"])
        for invalid in (
            "not-a-list",
            123,
            {"item": "bad"},
            [f"edge-{i}" for i in range(17)],
            [""],
            ["   "],
            [42],
            ["x" * 241],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(TeamError):
                self.tasks.report(
                    self.members["code3"],
                    checked_task["id"],
                    claimed["revision"],
                    "Done",
                    "Unit suite",
                    unverified=invalid,
                )

        # 3. Round-trips through MCP peer_tools wrapper (both with unverified and omitted).
        registered = {}

        class DummyMCP:
            def tool(self):
                def wrap(fn):
                    registered[fn.__name__] = fn
                    return fn

                return wrap

        current_actor = [self.members["code3"]]
        peer_tools.register(DummyMCP(), self.peers, lambda: current_actor[0])

        items = ["Windows real tray popup", "macOS Intel wheel cold install"]
        submitted = registered["peer_task_report"](
            checked_task["id"],
            claimed["revision"],
            "Implemented digest",
            "Ran unit suite",
            unverified=items,
        )
        self.assertEqual(submitted["unverified"], items)
        fetched = self.tasks.get(self.members["agy2"], checked_task["id"])["task"]
        self.assertEqual(fetched["unverified"], items)
        review_sync = {
            t["id"]: t
            for t in self.peers.sync(self.members["agy2"], self.team["id"])["tasks"]
        }
        self.assertEqual(review_sync[checked_task["id"]]["unverified"], items)

        # 4. Older MCP caller omitting unverified on a subsequent revision clears stale items.
        self.sync("agy2")
        self.tasks.review(
            self.members["agy2"],
            checked_task["id"],
            submitted["revision"],
            "revise",
            "Verify remaining edges",
        )
        self.sync("code3")
        reclaimed = self.tasks.take(self.members["code3"], self.team["id"])
        resubmitted = registered["peer_task_report"](
            checked_task["id"],
            reclaimed["revision"],
            "Verified edges",
            "All checks green",
        )
        self.assertNotIn("unverified", resubmitted)
        self.assertNotIn(
            "unverified",
            self.tasks.get(self.members["agy2"], checked_task["id"])["task"],
        )
        resynced = {
            t["id"]: t
            for t in self.peers.sync(self.members["agy2"], self.team["id"])["tasks"]
        }
        self.assertNotIn("unverified", resynced[checked_task["id"]])
