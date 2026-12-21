"""Display-only names: no guesses, ledger writes, private previews or binding changes."""

from contextlib import closing
import json
import os
import sqlite3
from unittest.mock import patch
import uuid

from native_team.session_titles import clean_title, titles_for_members
from native_team.workbench_data import directory, team_detail
from test_peers import PeerFixture


class LocalTitles(PeerFixture):
    def setUp(self):
        super().setUp()
        self.index = self.root / "session_index.jsonl"
        home = patch.dict(os.environ, CODEX_HOME=str(self.root))
        home.start()
        self.addCleanup(home.stop)
        with closing(self.store.connect()) as db:
            self.ids = dict(db.execute("SELECT alias, native_id FROM members"))

    def rename(self, alias, name):
        with self.index.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"id": self.ids[alias], "thread_name": name}) + "\n")

    def roster(self):
        rows = team_detail(self.store.state, self.team["id"])["members"]
        return {m["alias"]: m for m in rows}

    def test_renames_and_collisions_do_not_change_routes_or_shared_state(self):
        self.rename("code2", "计划 Alpha")
        self.rename("code3", "计划 Alpha")
        self.rename("code4", "Other")
        with closing(self.store.connect()) as db:
            before = list(db.iterdump())
        members = self.roster()
        for alias in ("code2", "code3"):
            self.assertEqual(members[alias]["session_title"], "计划 Alpha")
            self.assertNotIn(self.ids[alias], json.dumps(members))
        self.assertNotIn("session_title", json.dumps(directory(self.store.state)))
        self.rename("code2", "Changed")
        self.rename("code3", "")
        updated = self.roster()
        self.assertEqual(updated["code2"]["session_title"], "Changed")
        self.assertNotIn("session_title", updated["code3"])
        self.assertNotIn("native_id", json.dumps(updated))
        self.assertNotIn("member_id", updated["code2"])
        with closing(self.store.connect()) as db:
            self.assertEqual(before, list(db.iterdump()))
        self.assertNotIn("Changed", json.dumps(self.sync("agy1")))
        self.assertNotIn("session_title", json.dumps(self.sync("code2")))
        self.index.unlink()
        self.assertNotIn("session_title", self.roster()["code2"])

    def test_lookup_falls_back_on_invalid_data_or_unavailable_bindings(self):
        self.index.write_bytes(b'bad\n{"id":[]}\n\xff\n')
        self.rename("code2", "Private label")
        self.rename("code3", "New session")
        self.rename("code4", None)
        rows = self.roster()
        self.assertEqual(rows["code2"]["session_title"], "Private label")
        self.assertNotIn("session_title", rows["code3"])
        self.assertNotIn("session_title", rows["code4"])
        with patch("native_team.workbench_data.resolve_member_sessions",
                   side_effect=sqlite3.OperationalError("busy")):
            members = self.roster()
            self.assertNotIn("Private label", json.dumps(members))
            self.assertNotIn("native_id", json.dumps(members))

    def test_unbound_and_other_providers_cannot_borrow_an_index_record(self):
        self.rename("code2", "Hidden")
        others = [{"provider": provider, "member_id": provider, "session_id": self.ids["code2"]}
                  for provider in ("agy", "dsh", "claude")]
        others += [{"provider": "codex", "member_id": "c", "session_id": None}]
        self.assertEqual(titles_for_members(others, agy_home=self.root, claude_home=self.root), {})

    def test_claude_custom_title_only(self):
        sid = str(uuid.uuid4())
        project = self.root / "projects" / "example"
        project.mkdir(parents=True)
        index = project / "sessions-index.json"
        row = {"sessionId": sid, "summary": "Private", "firstPrompt": "Private"}
        member = {"member_id": "a", "session_id": sid, "provider": "claude"}
        for fields, expected in [({}, {}), ({"customTitle": "Example"}, {"a": "Example"}),
                                 ({"customTitle": "Secret", "isSidechain": True}, {})]:
            index.write_text(json.dumps({"entries": [{**row, **fields}]}), encoding="utf-8")
            self.assertEqual(titles_for_members([member], claude_home=self.root), expected)

    def test_display_sanitization(self):
        self.assertEqual(clean_title(" \x1b[31m蓝\x1b[0m\n\t队\u202e\x00 "), "蓝 队")
        self.assertEqual(clean_title("title\x1b]0;not a window command\x07!"), "title!")
        self.assertEqual(clean_title("a\ud800b"), "ab")
        for invalid in (" New session ", "未命名", "UNTITLED", None, [], 3):
            self.assertEqual(clean_title(invalid), "")
        self.assertEqual(len(clean_title("长" * 400)), 160)
