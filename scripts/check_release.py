"""Install one wheel in a new environment and exercise its public entry points."""

import argparse
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
PORTABLE_TESTS = (
    "test_store",
    "test_peers",
    "test_peer_tasks",
    "test_inspection",
    "test_file_locks",
    "test_portable_wait",
    "test_mcp",
    "test_peer_mcp",
    "test_claude",
    "test_workbench",
    "test_workbench_quota",
    "test_monitor_portable",
    "test_review_wake",
    "test_wake_v3",
    "test_update",
    "test_quota_store",
    "test_cross_session_quota",
    "test_model_history",
    "test_windows_parity",
    "test_resume",
    "test_restart_replay",
    "test_per_window_quota",
    "test_dsh_client",
)


def ledger_counts(path):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {t: db.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in tables}


def start_workbench(command, directory, env, log):
    """Start the workbench and return (process, port) once it prints its loopback URL."""
    output = log.open("wb")
    process = subprocess.Popen(
        [*command, "ui", "--no-open"],
        cwd=directory,
        env=env,
        stdout=output,
        stderr=subprocess.STDOUT,
    )
    output.close()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        started = log.read_text(encoding="utf-8", errors="replace")
        url = re.search(r"http://127[.]0[.]0[.]1:(\d+)/", started)
        if url:
            return process, int(url.group(1))
        if process.poll() is not None:
            raise RuntimeError(f"Workbench exited during startup: {started}")
        time.sleep(0.05)
    process.kill()
    raise TimeoutError("Workbench did not print a loopback URL")


def stop(process):
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def run_update(command, wheel, directory, env):
    return subprocess.run(
        [*command, "update", "--from", str(wheel), "--yes"],
        cwd=directory, env=env, timeout=600, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )


def update_beside(sibling_command, update_command, wheel, directory, env):
    """Run an update while another Native Team process (a workbench) keeps running."""
    sibling, _ = start_workbench(sibling_command, directory, env, directory / "sibling.log")
    try:
        result = run_update(update_command, wheel, directory, env)
        print(result.stdout, result.stderr[-4000:], sep="\n", flush=True)
        return result
    finally:
        stop(sibling)


def check_update(command, module, state, wheel, directory, env):
    """Update in place from the same wheel while another native-team process runs.

    The sibling is started from the installed launcher, like an MCP connection. POSIX
    updates through the launcher too. On Windows the update's own launcher cannot be
    replaced, so `native-team.exe update` must refuse and name the `python -m` form,
    and that form must succeed beside the launcher-started sibling.
    The ledger must keep every row and gain exactly one verified backup.
    """
    before = ledger_counts(state / "team.sqlite3")
    backups = state / "backups"
    update_command = command
    if os.name == "nt":
        refused = run_update(command, wheel, directory, env)
        if refused.returncode == 0 or "-m native_team" not in refused.stderr:
            raise RuntimeError(f"Update from native-team.exe was not refused: {refused.stderr[-600:]}")
        if list(backups.glob("before-update-*.sqlite3")):
            raise RuntimeError("A refused update still wrote a ledger backup")
        update_command = module
    sibling_command = command
    result = update_beside(sibling_command, update_command, wheel, directory, env)
    if result.returncode != 0:
        tail = (result.stderr.strip() or result.stdout.strip())[-1200:]
        raise RuntimeError(f"native-team update failed while another process was running: {tail}")
    if "Ledger backup:" not in result.stdout:
        raise RuntimeError("Update did not report its ledger backup")
    if ledger_counts(state / "team.sqlite3") != before:
        raise RuntimeError("Update changed the ledger's records")
    made = list(backups.glob("before-update-*.sqlite3"))
    if len(made) != 1 or ledger_counts(made[0]) != before:
        raise RuntimeError("Update did not leave exactly one complete ledger backup")
    version = subprocess.run(
        [*command, "version"], cwd=directory, env=env, timeout=60,
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    )
    if "install: archive" not in version.stdout:
        raise RuntimeError(f"Unexpected install record after update: {version.stdout}")
    through_python = subprocess.run(
        [*module, "version"], cwd=directory, env=env, timeout=60,
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    )
    if through_python.stdout != version.stdout:
        raise RuntimeError("`python -m native_team` does not match the installed command")
    # The relaunched program must still serve the workbench.
    check_workbench(command, directory, env)

def check_workbench(command, directory, env):
    log = directory / "startup.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            [*command, "ui", "--no-open"],
            cwd=directory,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                started = log.read_text(encoding="utf-8", errors="replace")
                url = re.search(r"http://127[.]0[.]0[.]1:(\d+)/", started)
                if url:
                    break
                if process.poll() is not None:
                    raise RuntimeError(f"Workbench exited during startup: {started}")
                time.sleep(0.05)
            else:
                raise TimeoutError("Workbench did not print a loopback URL")
            http = HTTPConnection("127.0.0.1", int(url.group(1)), timeout=5)
            try:
                http.request("GET", "/api/teams")
                response = http.getresponse()
                if response.status != 200 or json.loads(response.read())["teams"] != []:
                    raise RuntimeError(
                        "Expected an empty team directory in the new workbench"
                    )
            finally:
                http.close()
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, help="Directory containing exactly one wheel"
    )
    parser.add_argument("--sha256", help="Expected SHA-256 from the build job")
    parser.add_argument(
        "--arch", choices=["arm64", "x64"], help="Expected runner architecture"
    )
    parser.add_argument(
        "--wheelhouse", type=Path, help="Install dependencies from local wheels offline"
    )
    args = parser.parse_args()
    wheels = sorted(args.directory.resolve().glob("*.whl"))
    if len(wheels) != 1 or not wheels[0].name.endswith("-py3-none-any.whl"):
        parser.error("Expected exactly one platform-independent wheel")
    wheel = wheels[0]
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    if args.sha256 and args.sha256.lower() != digest:
        parser.error("Wheel SHA-256 differs from the build job")
    host = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(host, host)
    if args.arch and arch != args.arch:
        parser.error(f"Expected {args.arch}, found {host}")
    print(
        f"{platform.system()} {host} · Python {platform.python_version()} · {wheel.name} · sha256 {digest}",
        flush=True,
    )
    env = dict(
        os.environ,
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        PYTHONDONTWRITEBYTECODE="1",
        PIP_DISABLE_PIP_VERSION_CHECK="1",
    )
    env.pop("PYTHONPATH", None)
    with tempfile.TemporaryDirectory(prefix="native-team-release-") as temp:
        root = Path(temp).resolve()
        venv = root / "venv"

        def run(command, cwd=root, timeout=450, **options):
            return subprocess.run(
                command, cwd=cwd, env=env, check=True, timeout=timeout, **options
            )

        run([sys.executable, "-m", "venv", str(venv)])
        windows = os.name == "nt"
        bin_dir = venv / ("Scripts" if windows else "bin")
        python = bin_dir / ("python.exe" if windows else "python")
        entry = bin_dir / ("native-team.exe" if windows else "native-team")
        sources = (
            ["--no-index", "--find-links", str(args.wheelhouse.resolve())]
            if args.wheelhouse
            else []
        )
        formats = ["--only-binary=:all:"]
        # Upstream stopped publishing Intel Mac wheels in 49. Keep the same
        # cryptography release on every OS. An offline wheelhouse supplies its own wheel.
        intel_build = sys.platform == "darwin" and arch == "x64" and not args.wheelhouse
        if intel_build:
            formats.append("--no-binary=cryptography")
        run(
            [
                python,
                "-m",
                "pip",
                "install",
                *formats,
                *sources,
                "-c",
                ROOT / "requirements.lock",
                wheel,
            ],
            timeout=1200 if intel_build else 450,
        )
        run([python, "-m", "pip", "check"])
        run(
            [
                python,
                "-I",
                "-c",
                "import sys, native_team; from pathlib import Path; "
                "p=Path(native_team.__file__).resolve(); "
                "assert p.is_relative_to(Path(sys.prefix).resolve()), p; "
                "from importlib.resources import files; "
                "assert files('native_team.web_assets').joinpath('index.html').is_file(); "
                "from cryptography.hazmat.primitives import hashes; import hashlib; "
                "h=hashes.Hash(hashes.SHA256()); h.update(b'native-team'); "
                "assert h.finalize() == hashlib.sha256(b'native-team').digest()",
            ]
        )
        command = [entry, "--state", str(root / "研究 #100%")]
        run([*command, "migrate"], stdout=subprocess.PIPE)
        rows = run([*command, "teams", "--json"], stdout=subprocess.PIPE)
        if json.loads(rows.stdout) != []:
            raise RuntimeError("New install should list zero teams")
        check_workbench(command, root, env)
        module = [str(python), "-m", "native_team", "--state", str(root / "研究 #100%")]
        check_update(command, module, root / "研究 #100%", wheel, root, env)
        run_portable_tests(python, env, windows)
    print("Installed-wheel compatibility checks passed.", flush=True)


def run_portable_tests(python, env, windows):
    # Windows process and filesystem tests can exhaust one 450s budget.
    # Keep the same order and per-process limit. Never retry a failing group.
    groups = (PORTABLE_TESTS,)
    if windows:
        split = PORTABLE_TESTS.index("test_update")
        groups = (PORTABLE_TESTS[:split], PORTABLE_TESTS[split:])
    for modules in groups:
        print(f"Testing {modules[0]} through {modules[-1]}", flush=True)
        # A pipe can hide all progress on timeout. Keep the last test name even
        # if a child hangs. Only the fixtures are importable from the test cwd.
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as log:
            try:
                tests = subprocess.run(
                    [python, "-B", "-m", "unittest", "-v", *modules],
                    cwd=ROOT / "tests", env=env, timeout=450, stderr=log,
                )
            finally:
                log.seek(0)
                output = log.read()
                print(output, file=sys.stderr, flush=True)
        if tests.returncode:
            raise RuntimeError(f"Portable tests failed: {failure_summary(output) or 'see the log'}")


def failure_summary(stderr):
    """Each failed test with the last line of its traceback, for the CI annotation."""
    details = stderr.split("\n" + "-" * 70 + "\nRan ")[0]
    blocks = details.split("=" * 70 + "\n")[1:]
    parts = []
    for block in blocks:
        lines = [line for line in block.splitlines() if line.strip() and not set(line) <= {"-"}]
        if lines and lines[0].startswith(("FAIL: ", "ERROR: ")):
            name = lines[0].split(" (")[0]
            parts.append(f"{name} -> {lines[-1].strip()[:300]}" if len(lines) > 1 else name)
    return "; ".join(parts)


def annotate(error):
    """Name the failure in a GitHub annotation; unlike job logs, annotations need no sign-in."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    import traceback

    here = [f for f in traceback.extract_tb(error.__traceback__) if Path(f.filename).name == Path(__file__).name]
    where = f" (check_release.py:{here[-1].lineno} in {here[-1].name})" if here else ""
    text = f"{type(error).__name__}: {error}"[:1500] + where
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::error title=Installed-wheel check::{text}", flush=True)


if __name__ == "__main__":
    # A Windows runner's console is not UTF-8; paths in this check are not ASCII.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")
    try:
        main()
    except Exception as error:
        annotate(error)
        raise
