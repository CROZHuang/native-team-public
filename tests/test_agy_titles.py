from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from native_team import agy_titles
from native_team.agy_titles import read_agy_titles


SCHEMA_SQL = """
CREATE TABLE conversation_summaries (
    conversation_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT "",
    preview TEXT NOT NULL DEFAULT "",
    step_count INTEGER NOT NULL DEFAULT 0,
    last_modified_time DATETIME NOT NULL DEFAULT "",
    parent_conversation_id TEXT NOT NULL DEFAULT "",
    nesting_depth INTEGER NOT NULL DEFAULT 0,
    app_data_dir TEXT NOT NULL DEFAULT "",
    raw_summary BLOB
);
CREATE TABLE conversation_parents (
    conversation_id TEXT PRIMARY KEY,
    parent_id TEXT NOT NULL
) WITHOUT ROWID;
CREATE VIRTUAL TABLE conversations_fts USING fts5(
    conversation_id UNINDEXED, title, user_body, agent_body
);
"""


def _make_db(home: Path, rows=(), *, wal=False, parents=(), fts=()) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    db_path = home / "conversation_summaries.db"
    with closing(sqlite3.connect(db_path)) as conn:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA_SQL)
        for r in rows:
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    r["conversation_id"],
                    r.get("title", ""),
                    r.get("preview", ""),
                    r.get("step_count", 0),
                    r.get("last_modified_time", "2026-12-20 12:00:00+00:00"),
                    r.get("parent_conversation_id", ""),
                    r.get("nesting_depth", 0),
                    r.get("app_data_dir", ""),
                    r.get("raw_summary", b""),
                ),
            )
        for cid, pid in parents:
            conn.execute("INSERT INTO conversation_parents VALUES (?, ?)", (cid, pid))
        for item in fts:
            conn.execute("INSERT INTO conversations_fts VALUES (?, ?, ?, ?)", item)
        conn.commit()
    return db_path


class AgyTitlesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.u1 = "11111111-2222-4333-8444-555555555551"
        self.u2 = "11111111-2222-4333-8444-555555555552"
        self.u3 = "11111111-2222-4333-8444-555555555553"
        self.u4 = "11111111-2222-4333-8444-555555555554"
        self.u5 = "11111111-2222-4333-8444-555555555555"

    def test_explicit_titles_only_never_reads_preview_or_fts(self):
        cli = self.root / "antigravity-cli"
        _make_db(
            cli,
            rows=[
                {"conversation_id": self.u1, "title": "System Ops · 运维", "preview": "ignored"},
                {
                    "conversation_id": self.u2,
                    "title": "",
                    "preview": r"C:\secret\first prompt",
                    "raw_summary": b"private blob",
                },
                {"conversation_id": self.u3, "title": "  \t ", "preview": "ignored"},
                {"conversation_id": self.u4, "title": "Unrequested"},
            ],
            fts=[(self.u2, "FTS Title", "private user", "private agent")],
        )
        self.assertEqual(
            read_agy_titles({self.u1, self.u2, self.u3}, cli_home=cli),
            {self.u1: "System Ops · 运维"},
        )

    def test_filters_subagents_across_columns_table_and_homes(self):
        cli, desk = self.root / "cli", self.root / "desk"
        _make_db(
            cli,
            rows=[
                {"conversation_id": self.u1, "title": "Top Level"},
                {"conversation_id": self.u2, "title": "Sub Parent", "parent_conversation_id": self.u1},
                {"conversation_id": self.u3, "title": "Sub Depth", "nesting_depth": 1},
                {"conversation_id": self.u4, "title": "Sub Table"},
                {
                    "conversation_id": self.u5,
                    "title": "Sub CrossDB",
                    "parent_conversation_id": self.u1,
                    "last_modified_time": "2026-12-19 10:00:00+00:00",
                },
            ],
            parents=[(self.u4, self.u1)],
        )
        _make_db(
            desk,
            rows=[
                {
                    "conversation_id": self.u5,
                    "title": "Stale Incomplete Copy",
                    "last_modified_time": "2026-12-20 10:00:00+00:00",
                },
            ],
        )
        self.assertEqual(
            read_agy_titles([self.u1, self.u2, self.u3, self.u4, self.u5], cli_home=cli, desktop_home=desk),
            {self.u1: "Top Level"},
        )

    def test_cross_client_newest_wins_including_cleared_title(self):
        cli, desk = self.root / "antigravity-cli", self.root / "antigravity"
        _make_db(
            cli,
            rows=[
                # 100ns newer (7-digit Go fractional precision)
                {
                    "conversation_id": self.u1,
                    "title": "CLI 100ns Newer",
                    "last_modified_time": "2026-12-20 11:48:35.8035687+00:00",
                    "app_data_dir": "antigravity-cli",
                },
                # Older UTC vs Desktop +08:00
                {
                    "conversation_id": self.u2,
                    "title": "CLI Older",
                    "last_modified_time": "2026-12-20T12:04:00Z",
                },
                # Newer cleared title must NOT resurrect Desktop's stale title
                {
                    "conversation_id": self.u3,
                    "title": "",
                    "preview": "never fall back to preview",
                    "last_modified_time": "2026-12-20 13:00:00+00:00",
                },
                # Exact timestamp tie: owner (antigravity-cli) cleared title beats stale desktop copy
                {
                    "conversation_id": self.u4,
                    "title": "",
                    "last_modified_time": "2026-12-20 14:00:00+00:00",
                    "app_data_dir": "antigravity-cli",
                },
                # Go zero timestamp loses to real timestamp
                {
                    "conversation_id": self.u5,
                    "title": "Go Zero",
                    "last_modified_time": "0001-01-01 00:00:00+00:00",
                },
            ],
        )
        _make_db(
            desk,
            rows=[
                {
                    "conversation_id": self.u1,
                    "title": "Desktop Older",
                    "last_modified_time": "2026-12-20 11:48:35.8035686+00:00",
                    "app_data_dir": "antigravity-cli",
                },
                {
                    "conversation_id": self.u2,
                    "title": "Desktop Newer TZ",
                    "last_modified_time": "2026-12-20 20:05:00+08:00",
                    "app_data_dir": "antigravity",
                },
                {
                    "conversation_id": self.u3,
                    "title": "Stale Desktop Title",
                    "last_modified_time": "2026-12-19 13:00:00+00:00",
                },
                {
                    "conversation_id": self.u4,
                    "title": "Stale Desktop Copy",
                    "last_modified_time": "2026-12-20 14:00:00+00:00",
                    "app_data_dir": "antigravity-cli",
                },
                {
                    "conversation_id": self.u5,
                    "title": "Real Desktop TS",
                    "last_modified_time": "2026-12-18 09:00:00+00:00",
                },
            ],
        )
        self.assertEqual(
            read_agy_titles([self.u1, self.u2, self.u3, self.u4, self.u5], cli_home=cli, desktop_home=desk),
            {self.u1: "CLI 100ns Newer", self.u2: "Desktop Newer TZ", self.u5: "Real Desktop TS"},
        )

    def test_explicit_single_home_never_reads_default_other_home(self):
        fake_home = self.root / "fake-home"
        _make_db(fake_home / ".gemini" / "antigravity-cli", rows=[{"conversation_id": self.u1, "title": "Real CLI"}])
        _make_db(fake_home / ".gemini" / "antigravity", rows=[{"conversation_id": self.u2, "title": "Real Desk"}])
        empty_cli, empty_desk = self.root / "empty-cli", self.root / "empty-desk"
        empty_cli.mkdir()
        empty_desk.mkdir()

        with mock.patch("native_team.agy_titles.Path.home", return_value=fake_home):
            self.assertEqual(read_agy_titles([self.u1, self.u2], cli_home=empty_cli), {})
            self.assertEqual(read_agy_titles([self.u1, self.u2], desktop_home=empty_desk), {})
            self.assertEqual(read_agy_titles([self.u1, self.u2], cli_home=""), {})
            self.assertEqual(
                read_agy_titles([self.u1, self.u2]),
                {self.u1: "Real CLI", self.u2: "Real Desk"},
            )

    def test_readonly_no_wal_shm_creation_and_live_wal_support(self):
        # Clean WAL and rollback DBs must leave zero -wal/-shm sidecars behind
        for name, use_wal in (("clean-wal", True), ("rollback", False)):
            home = self.root / name
            db_path = _make_db(home, rows=[{"conversation_id": self.u1, "title": f"T-{name}"}], wal=use_wal)
            before = db_path.stat()
            self.assertEqual(read_agy_titles([self.u1], cli_home=home), {self.u1: f"T-{name}"})
            self.assertEqual(sorted(p.name for p in home.iterdir()), ["conversation_summaries.db"])
            self.assertEqual((db_path.stat().st_size, db_path.stat().st_mtime_ns), (before.st_size, before.st_mtime_ns))

        # Active WAL (with existing -wal and -shm) sees live uncheckpointed rename & clear
        live = self.root / "live-wal"
        db_path = _make_db(live, rows=[{"conversation_id": self.u1, "title": "Old"}], wal=True)
        with closing(sqlite3.connect(db_path)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            writer.execute("UPDATE conversation_summaries SET title='Live Renamed' WHERE conversation_id=?", (self.u1,))
            writer.commit()
            self.assertEqual(read_agy_titles([self.u1], cli_home=live), {self.u1: "Live Renamed"})
            writer.execute("UPDATE conversation_summaries SET title='' WHERE conversation_id=?", (self.u1,))
            writer.commit()
            self.assertEqual(read_agy_titles([self.u1], cli_home=live), {})

            # Orphan non-empty -wal without -shm: fast fallback, zero -shm created, zero DB copies
            orphan = self.root / "orphan-wal"
            orphan.mkdir()
            writer.execute("UPDATE conversation_summaries SET title='Orphan' WHERE conversation_id=?", (self.u1,))
            writer.commit()
            shutil.copyfile(db_path, orphan / "conversation_summaries.db")
            shutil.copyfile(Path(f"{db_path}-wal"), orphan / "conversation_summaries.db-wal")

        self.assertFalse(hasattr(agy_titles, "tempfile"))
        self.assertFalse(hasattr(agy_titles, "shutil"))
        self.assertEqual(read_agy_titles([self.u1], cli_home=orphan), {})
        self.assertEqual(
            sorted(p.name for p in orphan.iterdir()),
            ["conversation_summaries.db", "conversation_summaries.db-wal"],
        )

    def test_locks_corrupt_missing_special_paths_and_validation(self):
        # Locked rollback CLI DB degrades cleanly while healthy Desktop DB still succeeds
        locked_cli, ok_desk = self.root / "locked-cli", self.root / "dir #1 %20 中文"
        locked_db = _make_db(locked_cli, rows=[{"conversation_id": self.u1, "title": "Locked"}])
        _make_db(ok_desk, rows=[{"conversation_id": self.u2, "title": "Healthy"}], wal=True)

        with closing(sqlite3.connect(locked_db)) as locker:
            locker.isolation_level = None
            locker.execute("BEGIN EXCLUSIVE")
            try:
                self.assertEqual(
                    read_agy_titles([self.u1, self.u2.upper()], cli_home=locked_cli, desktop_home=ok_desk),
                    {self.u2.upper(): "Healthy"},
                )
            finally:
                locker.execute("ROLLBACK")
        self.assertEqual(sorted(p.name for p in locked_cli.iterdir()), ["conversation_summaries.db"])

        # Corrupt DB & missing dir create nothing
        corrupt = self.root / "corrupt"
        corrupt.mkdir()
        (corrupt / "conversation_summaries.db").write_bytes(b"not sqlite")
        self.assertEqual(read_agy_titles([self.u1], cli_home=corrupt), {})
        self.assertEqual(sorted(p.name for p in corrupt.iterdir()), ["conversation_summaries.db"])

        missing = self.root / "missing-dir"
        self.assertEqual(read_agy_titles([self.u1], cli_home=missing), {})
        self.assertFalse(missing.exists())

        # Invalid inputs return {} without error
        self.assertEqual(read_agy_titles(self.u1, cli_home=ok_desk), {})
        self.assertEqual(read_agy_titles(["not-a-uuid", "../x", None, 42], cli_home=ok_desk), {})
        self.assertEqual(read_agy_titles([], cli_home=ok_desk), {})
        self.assertEqual(read_agy_titles(None, cli_home=ok_desk), {})


if __name__ == "__main__":
    unittest.main()
