"""Replace the installed application from a CI-verified public commit; local work data stays.

The state directory (ledger, quota readings, backups) lives outside the installation, so
reinstalling the package never touches it. This module adds the steps around pip that make
an update safe to run in place: everything that can fail without side effects first, a
verified ledger backup, the reinstall, the new code's own migration, and a plain account of
which running processes still hold old code.
"""

from contextlib import closing
from importlib import metadata
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
import urllib.error
import urllib.request
from urllib.parse import unquote, urlparse
import uuid

from .schema import verified_backup
from .store import Store

DISTRIBUTION = "local-native-team"
REPOSITORY = "CROZHuang/native-team-public"
WORKFLOW = "compatibility.yml"
API = "https://api.github.com"
MONITOR_UNIT = "native-team-monitor.service"
SHA = re.compile(r"[0-9a-f]{40}")
ARCHIVE = re.compile(r"/archive/([0-9a-f]{40})\.(?:zip|tar\.gz)$")
RESPONSE_LIMIT = 4 * 1024 * 1024


class UpdateError(Exception):
    pass


def _file_path(url):
    parsed = urlparse(url)
    if parsed.scheme != "file":
        return None
    return Path(urllib.request.url2pathname(unquote(parsed.path)))


def _git_head(directory):
    if not directory or not (Path(directory) / ".git").exists() or not shutil.which("git"):
        return None
    try:
        head = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return head if SHA.fullmatch(head) else None


def parse_direct_url(info, version):
    """Turn pip's direct_url.json record into an install description.

    Only an archive URL that names a commit, or a VCS record, says which commit is
    installed. A plain source directory can change after installation, so its current
    git HEAD is reported for information only and never treated as the installed commit.
    """
    url = info.get("url", "") if isinstance(info, dict) else ""
    result = {"kind": "index", "version": version, "source": url, "commit": None, "source_head": None}
    if not url:
        return result
    if isinstance(info.get("dir_info"), dict):
        path = _file_path(url)
        result["source"] = str(path) if path else url
        result["kind"] = "editable" if info["dir_info"].get("editable") else "directory"
        result["source_head"] = _git_head(path)
    elif isinstance(info.get("vcs_info"), dict):
        result["kind"] = "vcs"
        commit = info["vcs_info"].get("commit_id") or ""
        result["commit"] = commit if SHA.fullmatch(commit) else None
    elif isinstance(info.get("archive_info"), dict):
        path = _file_path(url)
        result["kind"] = "archive"
        result["source"] = str(path) if path else url
        match = ARCHIVE.search(urlparse(url).path)
        result["commit"] = match.group(1) if match else None
    return result


def installation(distribution=DISTRIBUTION):
    """Describe how this package was installed, from pip's own record."""
    try:
        dist = metadata.distribution(distribution)
    except metadata.PackageNotFoundError:
        return {"kind": "missing", "version": None, "source": "", "commit": None, "source_head": None}
    try:
        info = json.loads(dist.read_text("direct_url.json") or "{}")
    except ValueError:
        info = {}
    return parse_direct_url(info, dist.version)


def _read(url, headers, timeout):
    request = urllib.request.Request(url, headers={"User-Agent": "native-team-update", **headers})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(RESPONSE_LIMIT + 1)
    if len(data) > RESPONSE_LIMIT:
        raise UpdateError(f"Response from {urlparse(url).netloc} exceeds its size limit")
    return data


def _get_json(url, timeout=20):
    return json.loads(
        _read(url, {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}, timeout)
    )


def _download(url, destination, timeout=30):
    Path(destination).write_bytes(_read(url, {}, timeout))


def _green_runs(runs, repository):
    return [
        run
        for run in (runs.get("workflow_runs") or [] if isinstance(runs, dict) else [])
        if isinstance(run, dict)
        and run.get("conclusion") == "success"
        and run.get("event") == "push"
        and SHA.fullmatch(run.get("head_sha") or "")
        and (run.get("head_repository") or {}).get("full_name") == repository
    ]


def verified_commit(repository=REPOSITORY, ref=None, fetch=_get_json):
    """The newest commit now on main whose compatibility workflow succeeded, or check a pin.

    Successful runs are matched against main's current history: after a force-push, runs
    of commits that left main still report success and must never be chosen.
    """
    runs_url = f"{API}/repos/{repository}/actions/workflows/{WORKFLOW}/runs"
    if ref is not None:
        ref = ref.strip().lower()
        if not SHA.fullmatch(ref):
            raise UpdateError("--ref needs a full 40-character commit SHA")
        green = _green_runs(fetch(f"{runs_url}?head_sha={ref}&event=push&status=success&per_page=20"), repository)
        if not any(run["head_sha"] == ref for run in green):
            raise UpdateError(f"{ref} has no successful compatibility run")
        return ref
    green = {
        run["head_sha"]
        for run in _green_runs(
            fetch(f"{runs_url}?branch=main&event=push&status=success&per_page=50"), repository
        )
    }
    commits = fetch(f"{API}/repos/{repository}/commits?sha=main&per_page=30")
    for commit in commits if isinstance(commits, list) else []:
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if sha in green:
            return sha
    raise UpdateError("No commit on main has a successful compatibility run yet")


def compare(repository, base, head, fetch=_get_json):
    """GitHub's view of base...head: status plus the first line of each commit message."""
    value = fetch(f"{API}/repos/{repository}/compare/{base}...{head}")
    titles = []
    for commit in value.get("commits", []) if isinstance(value, dict) else []:
        message = (commit.get("commit") or {}).get("message") if isinstance(commit, dict) else ""
        if message:
            titles.append(message.splitlines()[0][:120])
    return (value.get("status") if isinstance(value, dict) else None) or "unknown", titles


def executable(dist=None):
    """The console script pip recorded for this distribution, wherever it was installed.

    A `pip install --user` puts it in the user scripts directory, not the interpreter's,
    so the install record is asked first.
    """
    name = "native-team.exe" if os.name == "nt" else "native-team"
    if dist is None:
        try:
            dist = metadata.distribution(DISTRIBUTION)
        except metadata.PackageNotFoundError:
            dist = None
    for entry in (dist.files or []) if dist is not None else []:
        # RECORD uses "/", but accept "\\" too so a Windows record is never missed.
        if str(entry).replace("\\", "/").rsplit("/", 1)[-1] == name:
            path = Path(os.path.normpath(dist.locate_file(entry)))
            if path.is_file():
                return path
    return Path(sysconfig.get_path("scripts")) / name


def unit_uses(unit, program):
    """True when the unit's ExecStart starts exactly this executable."""
    try:
        text = Path(unit).read_text(encoding="utf-8")
    except OSError:
        return False
    for line in text.splitlines():
        if line.startswith("ExecStart="):
            try:
                command = shlex.split(line.removeprefix("ExecStart="))
                return bool(command) and Path(command[0]).resolve() == Path(program).resolve()
            except (ValueError, OSError):
                return False
    return False


def restart_monitor(program, run=subprocess.run, unit=None, platform=sys.platform):
    """Restart only an active systemd user unit that runs this installation."""
    unit = Path.home() / ".config/systemd/user" / MONITOR_UNIT if unit is None else Path(unit)
    if platform != "linux" or not shutil.which("systemctl") or not unit_uses(unit, program):
        return "absent"
    if run(["systemctl", "--user", "is-active", "--quiet", MONITOR_UNIT], check=False).returncode:
        return "inactive"
    done = run(["systemctl", "--user", "restart", MONITOR_UNIT], check=False)
    return "restarted" if done.returncode == 0 else "failed"


def module_command(python=None):
    """How to start Native Team without its console-script launcher."""
    return [str(python or sys.executable), "-m", "native_team"]


POWERSHELL_NOTE = "(PowerShell; leave out the leading & in cmd.exe)"


def copyable(parts, windows):
    """A command line to paste into the platform's shell.

    On Windows a quoted program path (one with spaces) only runs in PowerShell behind
    its call operator `&`; cmd.exe takes the same line without it.
    """
    if not windows:
        return shlex.join(parts)
    command = subprocess.list2cmdline(parts)
    return f"& {command}" if command.startswith('"') else command


def refuse_own_launcher(argv=None, windows=None, python=None):
    """On Windows, the update cannot replace the launcher that is running it.

    pip's native-team.exe runs Python on the launcher file itself, and that open handle
    blocks deleting or renaming it until the process ends. pip refuses to modify itself
    from pip.exe for the same reason; this does the same and names the command to use.
    """
    windows = os.name == "nt" if windows is None else windows
    argv = sys.argv if argv is None else argv
    if windows and PureWindowsPath(argv[0]).name.lower() in ("native-team", "native-team.exe"):
        command = copyable([*module_command(python), *argv[1:]], True)
        if command.startswith("& "):
            command = f"{command}   {POWERSHELL_NOTE}"
        raise UpdateError(
            f"On Windows, run the update through Python so native-team.exe can be replaced: {command}"
        )


def ensure_launcher_free(program, windows=None, rename=os.replace):
    """Fail before any change if something holds the Windows launcher locked.

    pip moves the old launcher aside and writes a new one. Processes started from
    native-team.exe allow that (CI shows the move succeeds beside a running workbench);
    the update's own launcher and programs that open the file exclusively do not.
    A rename there and back is the same test, done before the backup.
    """
    windows = os.name == "nt" if windows is None else windows
    program = Path(program)
    if not windows or not program.exists():
        return
    probe = program.with_name(f"{program.name}.{uuid.uuid4().hex[:8]}.probe")
    try:
        rename(program, probe)
    except OSError as error:
        raise UpdateError(
            f"{program.name} cannot be replaced right now ({error.strerror or error}); another "
            "program has it locked. Nothing was changed. Close that program and run the "
            "update again."
        ) from None
    try:
        rename(probe, program)
    except OSError as error:
        raise UpdateError(
            f"Could not rename {probe} back to {program.name} ({error}). Nothing else was "
            "changed; rename it back by hand before using Native Team."
        ) from None


# The build requirement in pyproject.toml; an older setuptools must not build in place.
SETUPTOOLS_PROBE = (
    "import re, setuptools, sys; "
    "sys.exit(tuple(int(x) for x in re.findall(r'\\d+', setuptools.__version__)[:3]) < (77, 0, 3))"
)


def has_setuptools(python, run=subprocess.run):
    probe = run([str(python), "-c", SETUPTOOLS_PROBE], check=False, capture_output=True)
    return probe.returncode == 0


def pip_install(python, spec, constraints, *, local=False, run=subprocess.run, windows=False):
    """Dependencies first under the lock, then replace the package itself.

    pip may keep an unchanged version number in place, so the second step forces the
    package (and only the package) to be rebuilt from the target source. A local source
    directory builds without fetching a build backend when one is already installed.
    """
    base = [str(python), "-m", "pip", "install", "--disable-pip-version-check"]
    if local and Path(spec).is_dir() and has_setuptools(python, run):
        base.append("--no-build-isolation")
    lock = ["-c", str(constraints)] if constraints else []
    for command in (
        [*base, *lock, str(spec)],
        [*base, "--force-reinstall", "--no-deps", str(spec)],
    ):
        if run(command, check=False).returncode != 0:
            raise UpdateError(
                "pip did not finish (see its output above). The ledger was not changed. "
                "Dependencies may already be at their new versions while the package is not, "
                "so run the update again once the cause is fixed."
                + (
                    " If pip reported a file in use, close the native-team conversations, "
                    "workbench and monitor, then run it again." if windows else ""
                )
            )


def plan(*, ref=None, source=None, repository=REPOSITORY, fetch=_get_json, info=None):
    """Work out what an update would install, without changing anything."""
    info = installation() if info is None else info
    if info["kind"] == "editable":
        raise UpdateError(
            f"This is a development install from {info['source']}. "
            "Update that source tree instead; `native-team update` only replaces regular installs."
        )
    if info["kind"] == "missing":
        raise UpdateError("The native-team distribution is not installed in this environment")
    if ref is not None and source is not None:
        raise UpdateError("Choose either --ref or --from, not both")
    if source is not None:
        path = Path(source).expanduser().resolve()
        if not path.exists():
            raise UpdateError(f"{path} does not exist")
        lock = path / "requirements.lock" if path.is_dir() else None
        return {
            "installed": info,
            "target": None,
            "spec": str(path),
            "lock_url": None,
            "lock": lock if lock and lock.is_file() else None,
            "verified": False,
            "local": True,
            "status": "local",
            "titles": [],
        }
    target = verified_commit(repository, ref, fetch)
    current = info.get("commit")
    status, titles = "unknown", []
    if current == target:
        status = "identical"
    elif current:
        try:
            status, titles = compare(repository, current, target, fetch)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise UpdateError(
                    f"GitHub did not compare the installed commit with the target ({error.code}); "
                    "nothing was changed. Try again later."
                ) from None
            # 404: the installed commit is unknown to the repository, so the order is unknown.
        except (OSError, ValueError) as error:
            raise UpdateError(
                f"Could not compare the installed commit with the target ({error}); nothing was changed."
            ) from None
    return {
        "installed": info,
        "target": target,
        "spec": f"https://github.com/{repository}/archive/{target}.zip",
        "lock_url": f"https://raw.githubusercontent.com/{repository}/{target}/requirements.lock",
        "lock": None,
        "verified": True,
        "local": False,
        "status": status,
        "titles": titles,
    }


def refuse_unpinned_downgrade(chosen, *, pinned):
    """An older verified commit is installed only when it was pinned on purpose."""
    if chosen["status"] == "behind" and not pinned:
        raise UpdateError(
            "The newest verified commit is older than this installation; "
            "pin one with --ref if you mean to go back."
        )


def ledger_schema(state):
    """The ledger's schema generation, or None when it cannot be read right now.

    Only a notice depends on it, so a busy or unreadable ledger never fails an update.
    """
    uri = f"{(Path(state) / 'team.sqlite3').as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            return db.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error:
        return None


def _say(message):
    print(message, flush=True)


def apply(state, chosen, *, pinned=False, run=subprocess.run, download=_download,
          python=None, program=None, say=_say, windows=None, rename=os.replace):
    """Download, back up, reinstall, migrate with the new code, then restart what can be."""
    from .monitor import running  # before pip: modules loaded afterwards would be the new code

    python = sys.executable if python is None else python
    program = executable() if program is None else Path(program)
    windows = os.name == "nt" if windows is None else windows
    if chosen["status"] == "identical":
        say("Native Team is already at the verified commit; nothing changed.")
        return 0
    refuse_unpinned_downgrade(chosen, pinned=pinned)
    state = Path(state).expanduser().resolve()  # as Store does, so `--state=~/x` finds the ledger
    ledger = (state / "team.sqlite3").exists()
    sys.stdout.flush()  # Keep our lines in order with pip's directly written output.
    with tempfile.TemporaryDirectory(prefix="native-team-update-") as temp:
        lock = chosen["lock"]
        if chosen["lock_url"]:
            # Fetch before writing anything, so a network failure leaves no new backup.
            lock = Path(temp) / "requirements.lock"
            download(chosen["lock_url"], lock)
        ensure_launcher_free(program, windows, rename)
        if run([str(python), "-m", "pip", "--version"], check=False, capture_output=True).returncode != 0:
            raise UpdateError(
                f"pip is not available for {python}; nothing was changed. "
                "Install pip into this environment and run the update again."
            )
        backup = None
        schema_before = ledger_schema(state) if ledger else None
        if ledger:
            store = Store(state, allow_newer=True)  # back up even a ledger from newer code
            try:
                with store.transaction():
                    backup = verified_backup(store, "before-update")
            except sqlite3.Error as error:
                raise UpdateError(
                    f"Could not back up the ledger ({error}); nothing was changed. "
                    "If another native-team process was busy writing, run the update again."
                ) from None
            say(f"Ledger backup: {backup}")
        pip_install(python, chosen["spec"], lock, local=chosen["local"], run=run, windows=windows)
    previous = chosen["installed"].get("commit")
    if ledger:
        # A fresh interpreter imports the newly installed code; cwd=state keeps a stray
        # native_team folder in the caller's directory out of the import path.
        command = [*module_command(python), "--state", str(state), "migrate"]
        try:
            failed = run(command, check=False, cwd=state).returncode != 0
        except OSError:
            failed = True
        if failed:
            if windows:
                back = [*module_command(python), "--state", str(state), "update", "--ref", previous or ""]
            else:
                back = [str(program), "--state", str(state), "update", "--ref", previous or ""]
            retry, back = copyable(command, windows), copyable(back, windows)
            note = f" {POWERSHELL_NOTE}" if retry.startswith("& ") else ""
            raise UpdateError(
                "The new version could not migrate the ledger. "
                f"The copy taken before the update is {backup}. Run the migration again first, "
                f"since a busy ledger can make it fail: {retry}. If it keeps failing, go back: "
                + (back if previous else "reinstall the previous version")
                + note
            )
        schema_after = ledger_schema(state)
        if None not in (schema_before, schema_after) and schema_after != schema_before:
            say(
                f"The ledger schema changed from {schema_before} to {schema_after}. Restart every "
                "Native Team process now: MCP connections, waits, workbenches and monitors on the "
                "old code stop with a restart message until they do."
            )
    else:
        say(f"No ledger in {state} yet; nothing to migrate.")
    say(f"Native Team updated to {chosen['target'] or 'the local source'}.")
    monitor = restart_monitor(program, run=run)
    if monitor == "restarted":
        say("The notification monitor service was restarted on the new version.")
    elif monitor == "failed":
        say(f"Restart the notification monitor service yourself: systemctl --user restart {MONITOR_UNIT}")
    elif running(state):
        say("A notification monitor is running for this state directory; restart it to load the new version.")
    say("Open MCP connections keep the old code until each client reconnects (Claude Code: /mcp).")
    say("A running workbench keeps the old page until you restart `native-team ui`.")
    return 0


def describe(info):
    commit = info.get("commit")
    parts = [
        f"{DISTRIBUTION} {info.get('version') or '?'}",
        f"install: {info['kind']}",
        f"commit: {commit[:12] if commit else 'unknown'}",
    ]
    if info.get("source"):
        parts.append(f"source: {info['source']}")
    if info.get("source_head"):
        parts.append(f"source HEAD now: {info['source_head'][:12]}")
    return " · ".join(parts)
