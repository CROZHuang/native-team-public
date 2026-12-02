"""native-team update: plan, ordering and data safety with a fake remote and fake pip."""

from contextlib import closing
from importlib import metadata
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from native_team import updater
from native_team.schema import migrate
from native_team.store import Store

REPO = "owner/native-team-public"
OLD, NEW, ORPHAN, PIN = ("1" * 40), ("2" * 40), ("3" * 40), ("4" * 40)


def run_of(sha, repo=REPO, conclusion="success", created="2026-12-01T00:00:00Z"):
    return {
        "head_sha": sha,
        "conclusion": conclusion,
        "created_at": created,
        "head_repository": {"full_name": repo},
    }


class FakeRemote:
    def __init__(self, runs, main, compare_status="ahead"):
        self.runs, self.main, self.compare_status = runs, main, compare_status
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        if "/actions/workflows/" in url:
            if "head_sha=" in url:
                sha = url.split("head_sha=")[1].split("&")[0]
                return {"workflow_runs": [r for r in self.runs if r["head_sha"] == sha]}
            return {"workflow_runs": list(self.runs)}
        if "/commits?sha=main" in url:
            return [{"sha": sha} for sha in self.main]
        if "/compare/" in url:
            return {"status": self.compare_status, "commits": [{"commit": {"message": "Add a thing\n\nbody"}}]}
        raise AssertionError(url)


class Done:
    def __init__(self, code=0):
        self.returncode = code


class Recorder:
    """Stands in for subprocess.run; records every command and fails chosen steps."""

    def __init__(self, fail=()):
        self.commands, self.fail = [], fail

    def __call__(self, command, check=False, **_):
        command = [str(part) for part in command]
        self.commands.append(command)
        for marker in self.fail:
            if marker in " ".join(command):
                return Done(1)
        return Done(0)


def installed(commit=OLD, kind="archive"):
    return {"kind": kind, "version": "0.1.0", "source": "", "commit": commit, "source_head": None}


def ledger_rows(state):
    # closing(): a bare `with connect()` leaves the file open until GC, and Windows then
    # refuses to delete the temporary directory.
    with closing(sqlite3.connect(Path(state) / "team.sqlite3")) as db:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {t: db.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in tables}


class InstallKindTest(unittest.TestCase):
    def test_archive_url_names_the_installed_commit(self):
        info = updater.parse_direct_url(
            {"url": f"https://github.com/{REPO}/archive/{NEW}.zip", "archive_info": {}}, "0.1.0"
        )
        self.assertEqual((info["kind"], info["commit"]), ("archive", NEW))

    def test_source_directory_head_is_never_the_installed_commit(self):
        with tempfile.TemporaryDirectory() as temp:
            info = updater.parse_direct_url(
                {"url": Path(temp).as_uri(), "dir_info": {}}, "0.1.0"
            )
        self.assertEqual(info["kind"], "directory")
        self.assertIsNone(info["commit"])

    def test_editable_install_is_refused_with_its_source(self):
        with tempfile.TemporaryDirectory() as temp:
            info = updater.parse_direct_url(
                {"url": Path(temp).as_uri(), "dir_info": {"editable": True}}, "0.1.0"
            )
            with self.assertRaisesRegex(updater.UpdateError, "development install"):
                updater.plan(info=info, fetch=FakeRemote([], []))

    def test_missing_record_is_an_index_install(self):
        self.assertEqual(updater.parse_direct_url({}, "0.1.0")["kind"], "index")


class ChoiceTest(unittest.TestCase):
    def test_ref_and_from_together_are_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(updater.UpdateError, "either --ref or --from"):
                updater.plan(ref=PIN, source=temp, info=installed(), fetch=FakeRemote([], []))
            env = dict(os.environ)
            package_root = str(Path(updater.__file__).resolve().parents[1])
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [package_root, env.get("PYTHONPATH")]))
            done = subprocess.run(
                [sys.executable, "-m", "native_team.cli", "--state", temp, "update", "--ref", PIN, "--from", temp],
                env=env, capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(done.returncode, 2)
        self.assertIn("not allowed with argument", done.stderr)

    def test_older_target_is_refused_unless_pinned(self):
        with self.assertRaisesRegex(updater.UpdateError, "--ref"):
            updater.refuse_unpinned_downgrade({"status": "behind"}, pinned=False)
        updater.refuse_unpinned_downgrade({"status": "behind"}, pinned=True)
        updater.refuse_unpinned_downgrade({"status": "ahead"}, pinned=False)


class CliOutputTest(unittest.TestCase):
    def test_non_ascii_path_on_a_legacy_code_page_is_escaped_not_fatal(self):
        # A redirected Windows console is cp1252 or similar; the state path here is not.
        with tempfile.TemporaryDirectory() as temp:
            env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
            package_root = str(Path(updater.__file__).resolve().parents[1])
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [package_root, env.get("PYTHONPATH")]))
            done = subprocess.run(
                [sys.executable, "-m", "native_team.cli", "--state", str(Path(temp) / "研究"), "migrate"],
                env=env, capture_output=True, timeout=120,
            )
        self.assertEqual(done.returncode, 0, done.stderr.decode("cp1252", "replace"))
        self.assertIn(b"\\u7814\\u7a76", done.stdout)


class LauncherTest(unittest.TestCase):
    name = "native-team.exe" if os.name == "nt" else "native-team"

    def fake_dist(self, root, record):
        info = root / "site" / "fake_dist-0.1.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text("Metadata-Version: 2.1\nName: fake-dist\nVersion: 0.1\n")
        (info / "RECORD").write_text("".join(f"{line},,\n" for line in record))
        return metadata.Distribution.at(info)

    def test_launcher_recorded_outside_the_interpreter_scripts_is_found(self):
        # As with `pip install --user`: the script sits in a different scripts directory.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            launcher = root / "user-bin" / self.name
            launcher.parent.mkdir()
            launcher.write_text("")
            dist = self.fake_dist(root, [f"../user-bin/{self.name}", "native_team/__init__.py"])
            self.assertEqual(updater.executable(dist), launcher)

    @unittest.skipUnless(os.name == "nt", "a backslash is a path separator only on Windows")
    def test_launcher_recorded_with_backslashes_is_found(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            launcher = root / "user-bin" / self.name
            launcher.parent.mkdir()
            launcher.write_text("")
            dist = self.fake_dist(root, [f"..\\user-bin\\{self.name}"])
            self.assertEqual(updater.executable(dist), launcher)

    def test_missing_record_falls_back_to_the_interpreter_scripts(self):
        with tempfile.TemporaryDirectory() as temp:
            dist = self.fake_dist(Path(temp), ["native_team/__init__.py"])
            fallback = Path(updater.sysconfig.get_path("scripts")) / self.name
            self.assertEqual(updater.executable(dist), fallback)


class TargetTest(unittest.TestCase):
    def test_newest_main_commit_with_a_green_run_wins_over_orphaned_runs(self):
        # The orphan's run is newer, but its commit left main in a force-push.
        remote = FakeRemote(
            [run_of(ORPHAN, created="2026-12-02T00:00:00Z"), run_of(NEW), run_of(OLD)],
            main=[NEW, OLD],
        )
        self.assertEqual(updater.verified_commit(REPO, fetch=remote), NEW)

    def test_unfinished_newest_commit_falls_back_to_the_newest_green_one(self):
        remote = FakeRemote([run_of(OLD)], main=[NEW, OLD])
        self.assertEqual(updater.verified_commit(REPO, fetch=remote), OLD)

    def test_runs_from_another_repository_or_failed_runs_do_not_count(self):
        remote = FakeRemote([run_of(NEW, repo="fork/x"), run_of(OLD, conclusion="failure")], main=[NEW, OLD])
        with self.assertRaises(updater.UpdateError):
            updater.verified_commit(REPO, fetch=remote)

    def test_pinned_commit_needs_its_own_green_run_and_full_sha(self):
        remote = FakeRemote([run_of(PIN)], main=[NEW])
        self.assertEqual(updater.verified_commit(REPO, PIN, fetch=remote), PIN)
        with self.assertRaises(updater.UpdateError):
            updater.verified_commit(REPO, NEW, fetch=remote)
        with self.assertRaisesRegex(updater.UpdateError, "40-character"):
            updater.verified_commit(REPO, "abc123", fetch=remote)

    def test_plan_reports_identical_and_lists_commits_between(self):
        remote = FakeRemote([run_of(NEW)], main=[NEW, OLD])
        same = updater.plan(info=installed(NEW), repository=REPO, fetch=remote)
        self.assertEqual(same["status"], "identical")
        ahead = updater.plan(info=installed(OLD), repository=REPO, fetch=remote)
        self.assertEqual((ahead["status"], ahead["titles"]), ("ahead", ["Add a thing"]))
        self.assertEqual(ahead["spec"], f"https://github.com/{REPO}/archive/{NEW}.zip")
        self.assertTrue(ahead["lock_url"].endswith(f"/{NEW}/requirements.lock"))


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        # Resolved like Store does: Windows runners report the temp folder by its short name.
        self.root = Path(self.temp.name).resolve()
        self.state = self.root / "state"
        self.program = self.root / "bin" / "native-team"
        self.program.parent.mkdir()
        self.program.write_text("launcher")

    def tearDown(self):
        self.temp.cleanup()

    def seeded(self):
        migrate(Store(self.state))
        with Store(self.state).transaction() as db:
            db.execute(
                "INSERT INTO members(id, provider, alias, project, native_id, last_seen) "
                "VALUES ('m1','codex','codex-probe','/p',NULL,1)"
            )
        return ledger_rows(self.state)

    def chosen(self, status="ahead", lock_url="https://example.invalid/lock"):
        return {
            "installed": installed(OLD), "target": NEW, "spec": "https://example.invalid/a.zip",
            "lock_url": lock_url, "lock": None, "verified": True, "local": False,
            "status": status, "titles": [],
        }

    def apply(self, chosen, **options):
        lines = []
        options.setdefault("run", Recorder())
        options.setdefault("download", lambda url, path: Path(path).write_text("mcp==1.30.0\n"))
        updater.apply(self.state, chosen, python="py", program=self.program, say=lines.append, **options)
        return options["run"], lines

    def backups(self):
        return sorted((self.state / "backups").glob("before-update-*.sqlite3"))

    def test_update_backs_up_then_installs_then_migrates_with_the_new_program(self):
        rows = self.seeded()
        run, lines = self.apply(self.chosen())
        installs = [c for c in run.commands if c[1:4] == ["-m", "pip", "install"]]
        self.assertEqual(len(installs), 2)
        self.assertIn("-c", installs[0])
        self.assertIn("--force-reinstall", installs[1])
        self.assertIn("--no-deps", installs[1])
        self.assertTrue(any(c[0] == str(self.program) and c[-1] == "migrate" for c in run.commands))
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as db:
            self.assertEqual(db.execute("SELECT alias FROM members").fetchall(), [("codex-probe",)])
        self.assertEqual(ledger_rows(self.state), rows)
        self.assertTrue(any("Ledger backup" in line for line in lines))

    def test_failed_download_writes_no_backup_and_installs_nothing(self):
        self.seeded()
        run = Recorder()

        def offline(url, path):
            raise OSError("network unreachable")

        with self.assertRaises(OSError):
            self.apply(self.chosen(), run=run, download=offline)
        self.assertEqual(self.backups(), [])
        self.assertEqual(run.commands, [])

    def test_pip_failure_keeps_the_ledger_and_skips_migrate(self):
        rows = self.seeded()
        run = Recorder(fail=("--force-reinstall",))
        with self.assertRaisesRegex(updater.UpdateError, "ledger was not changed"):
            self.apply(self.chosen(), run=run)
        self.assertFalse(any(c[-1] == "migrate" for c in run.commands))
        self.assertEqual(ledger_rows(self.state), rows)

    def test_migrate_failure_names_the_backup_and_the_way_back(self):
        self.seeded()
        with self.assertRaises(updater.UpdateError) as caught:
            self.apply(self.chosen(), run=Recorder(fail=("migrate",)))
        message = str(caught.exception)
        self.assertIn(str(self.backups()[0]), message)
        self.assertIn(f"native-team update --ref {OLD}", message)

    def test_no_ledger_means_no_backup_and_no_new_ledger(self):
        run, lines = self.apply(self.chosen())
        self.assertFalse((self.state / "team.sqlite3").exists())
        self.assertFalse(any(c[-1] == "migrate" for c in run.commands))
        self.assertTrue(any("nothing to migrate" in line for line in lines))

    def test_identical_changes_nothing_and_older_target_needs_a_pin(self):
        self.seeded()
        run, _ = self.apply(self.chosen(status="identical"))
        self.assertEqual(run.commands, [])
        with self.assertRaisesRegex(updater.UpdateError, "--ref"):
            self.apply(self.chosen(status="behind"))
        self.assertEqual(self.backups(), [])
        run, _ = self.apply(self.chosen(status="behind"), pinned=True)
        self.assertTrue(any(c[-1] == "migrate" for c in run.commands))

    def test_locked_windows_launcher_stops_before_backup_and_pip(self):
        self.seeded()
        run = Recorder()

        def locked(source, target):
            raise PermissionError(32, "The process cannot access the file")

        with self.assertRaisesRegex(updater.UpdateError, "cannot be replaced right now.*Nothing was changed"):
            self.apply(self.chosen(), run=run, windows=True, rename=locked)
        self.assertEqual(self.backups(), [])
        self.assertEqual(run.commands, [])
        self.assertEqual(self.program.read_text(), "launcher")

    def test_free_windows_launcher_is_probed_and_left_in_place(self):
        self.seeded()
        run, _ = self.apply(self.chosen(), windows=True)
        self.assertEqual(self.program.read_text(), "launcher")
        self.assertEqual(sorted(p.name for p in self.program.parent.iterdir()), [self.program.name])
        self.assertTrue(any(c[-1] == "migrate" for c in run.commands))


class OwnLauncherTest(unittest.TestCase):
    def test_update_from_the_windows_launcher_names_the_python_command(self):
        argv = ["C:\\v\\Scripts\\native-team.exe", "--state", "C:\\my state", "update", "--yes"]
        with self.assertRaises(updater.UpdateError) as caught:
            updater.refuse_own_launcher(argv, windows=True, python="C:\\v\\Scripts\\python.exe")
        self.assertIn(
            'C:\\v\\Scripts\\python.exe -m native_team --state "C:\\my state" update --yes',
            str(caught.exception),
        )

    def test_module_start_and_other_systems_are_not_refused(self):
        updater.refuse_own_launcher(["C:\\v\\Lib\\native_team\\__main__.py", "update"], windows=True)
        updater.refuse_own_launcher(["/v/bin/native-team", "update"], windows=False)


class MonitorUnitTest(unittest.TestCase):
    def test_only_an_active_unit_running_this_program_is_restarted(self):
        with tempfile.TemporaryDirectory() as temp:
            program = Path(temp) / "venv" / "bin" / "native-team"
            program.parent.mkdir(parents=True)
            program.write_text("")
            unit = Path(temp) / "native-team-monitor.service"
            unit.write_text(f'[Service]\nExecStart="{program}" monitor --codex /x/codex\n')
            other = Path(temp) / "other.service"
            other.write_text('[Service]\nExecStart="/elsewhere/native-team" monitor\n')
            self.assertTrue(updater.unit_uses(unit, program))
            self.assertFalse(updater.unit_uses(other, program))
            if not updater.shutil.which("systemctl"):
                self.skipTest("systemctl is not available")
            run = Recorder()
            self.assertEqual(updater.restart_monitor(program, run=run, unit=unit, platform="linux"), "restarted")
            self.assertIn("restart", run.commands[-1])
            self.assertEqual(updater.restart_monitor(program, run=Recorder(), unit=other, platform="linux"), "absent")
            self.assertEqual(
                updater.restart_monitor(program, run=Recorder(fail=("is-active",)), unit=unit, platform="linux"),
                "inactive",
            )
            self.assertEqual(updater.restart_monitor(program, run=run, unit=unit, platform="win32"), "absent")


class LocalBuildTest(unittest.TestCase):
    def test_local_directory_skips_build_isolation_only_when_setuptools_is_present(self):
        with tempfile.TemporaryDirectory() as temp:
            present = Recorder()
            updater.pip_install("py", temp, None, local=True, run=present)
            self.assertIn("--no-build-isolation", present.commands[-1])
            absent = Recorder(fail=("import setuptools",))
            updater.pip_install("py", temp, None, local=True, run=absent)
            self.assertNotIn("--no-build-isolation", absent.commands[-1])
            remote = Recorder()
            updater.pip_install("py", "https://example.invalid/a.zip", None, run=remote)
            self.assertNotIn("--no-build-isolation", remote.commands[-1])


if __name__ == "__main__":
    unittest.main()
