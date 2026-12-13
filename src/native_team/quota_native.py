"""Native quota input adapters; no credentials, inference or terminal driving."""

import hashlib
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time

from .quota_capture import (
    agy_runtime,
    atomic_json,
    claude_client,
    finite,
    process_info,
    pseudonym,
    read_json,
    text,
    timestamp,
)


def capture_directory(state):
    directory = Path(state) / "quota"
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    key = directory / "identity.key"
    try:
        fd = os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as output:
            output.write(os.urandom(32))
    if len(key.read_bytes()) != 32:
        raise ValueError("Invalid local quota identity key; preserve it for inspection")
    return directory


ENROLLED = """SELECT m.id,m.alias,m.project FROM members m WHERE m.provider=?
    AND EXISTS(SELECT 1 FROM peer_members pm JOIN peer_teams t ON t.id=pm.team_id
        WHERE pm.member_id=m.id AND pm.state='active' AND t.state IN ('active','paused'))"""


def flock_owners(proc=Path("/proc")):
    """The process holding each exclusive advisory flock, by (major, minor, inode)."""
    locks = {}
    for line in (proc / "locks").read_text().splitlines():
        parts = line.split()
        if len(parts) < 6 or parts[1:4] != ["FLOCK", "ADVISORY", "WRITE"]:
            continue
        try:
            major, minor, inode = parts[5].split(":")
            locks[(int(major, 16), int(minor, 16), int(inode))] = int(parts[4])
        except ValueError:
            continue
    return locks


def _win_alias_lock_owner(state, provider, project, alias):
    """Return verified live MCP server PID holding this Windows alias lock, or None."""
    from .identity import ALIAS_PROBE_LOCK
    from .win_proc import probe_lock_held, process_creation_time

    digest = hashlib.sha256(f"{project}\0{alias}".encode()).hexdigest()
    state_dir = Path(state)
    lock_path = state_dir / f"{provider}-{digest}.lock"
    if probe_lock_held(lock_path, state_dir / ALIAS_PROBE_LOCK) is not True:
        return None
    owner_path = state_dir / f"{provider}-{digest}.owner.json"
    try:
        owner = read_json(owner_path, 4096)
    except (FileNotFoundError, OSError, ValueError):
        return None
    if (
        not isinstance(owner, dict)
        or owner.get("version") != 1
        or owner.get("provider") != provider
        or type(owner.get("pid")) is not int
        or owner["pid"] <= 0
    ):
        return None
    ct = process_creation_time(owner["pid"])
    if ct is None or str(ct) != str(owner.get("start")):
        return None
    return owner["pid"]


def alias_lock_owner(state, provider, project, alias, locks):
    """The live MCP connection holding this alias (see identity.py), as a pid, or None."""
    if locks is None and os.name == "nt":
        return _win_alias_lock_owner(state, provider, project, alias)
    digest = hashlib.sha256(f"{project}\0{alias}".encode()).hexdigest()
    try:
        stat = (Path(state) / f"{provider}-{digest}.lock").stat()
    except FileNotFoundError:
        return None
    return locks.get((os.major(stat.st_dev), os.minor(stat.st_dev), stat.st_ino))


def enrolled_claude_clients(db, state, proc=Path("/proc")):
    """The Claude Code process above each enrolled lane's live MCP connection: {pid: member}.

    A lane's alias lock is held by its own MCP server, and the client is that server's
    nearest Claude Code ancestor. Inspect only OS process metadata. Never read cmdline,
    environ or conversations. Two lanes under one client are ambiguous and remain unbound.
    """
    use_win = os.name == "nt" and proc == Path("/proc")
    locks = None if use_win else flock_owners(proc)
    tree = None
    if use_win:
        from .win_proc import snapshot_tree, win_claude_client

        tree = snapshot_tree()
    found = {}
    for row in db.execute(ENROLLED, ("claude",)).fetchall():
        pid = alias_lock_owner(state, "claude", row["project"], row["alias"], locks)
        if not pid:
            continue
        client = win_claude_client(pid, tree) if use_win else claude_client(pid, proc)
        if client:
            found.setdefault(client["pid"], []).append(row["id"])
    return {pid: members[0] for pid, members in found.items() if len(members) == 1}


def enrolled_agy_runtimes(db, state, proc=Path("/proc")):
    """Correlate an enrolled MCP connection's actual flock owner and CLI ancestor.

    Inspect only OS process metadata. Never read cmdline, environ or conversations.
    Multiple aliases under one native runtime are ambiguous and remain unbound.
    """
    rows = db.execute(ENROLLED, ("agy",)).fetchall()
    use_win = os.name == "nt" and proc == Path("/proc")
    locks = None if use_win else flock_owners(proc)
    tree = None
    if use_win:
        from .win_proc import snapshot_tree, win_agy_runtime, win_process_info

        tree = snapshot_tree()
    candidates = {}
    for row in rows:
        pid = alias_lock_owner(state, "agy", row["project"], row["alias"], locks)
        if not pid:
            continue
        if use_win:
            info = win_process_info(pid, tree)
            runtime = win_agy_runtime(pid, tree) if info else None
        else:
            info = process_info(pid, proc)
            runtime = agy_runtime(pid, proc) if info else None
        if runtime:
            candidates.setdefault(runtime, []).append(
                {
                    "member_id": row["id"],
                    "connection": f"{runtime}:{pid}:{info['start']}",
                }
            )
    return {key: items[0] for key, items in candidates.items() if len(items) == 1}


def publish_runtimes(db, state, *, enabled=True, now=None):
    directory = capture_directory(state)
    runtimes = enrolled_agy_runtimes(db, state) if enabled else {}
    atomic_json(
        directory / "runtimes.json",
        {
            "enabled": enabled,
            "updated": time.time() if now is None else now,
            "runtimes": runtimes,
        },
    )
    return runtimes


def codex_metadata(result, key):
    account = text(result.get("accountId"), 256)
    groups = result.get("rateLimitsByLimitId")
    if not isinstance(groups, dict):
        item = result.get("rateLimits")
        groups = (
            {item.get("limitId") or "codex": item} if isinstance(item, dict) else {}
        )
    if len(groups) > 32:
        raise ValueError("Too many native quota groups")
    windows = []
    for group, item in sorted(groups.items()):
        if not text(group) or not isinstance(item, dict):
            continue
        for name in ("primary", "secondary"):
            window = item.get(name)
            if not isinstance(window, dict):
                continue
            used = window.get("usedPercent")
            windows.append(
                {
                    "bucket": f"{group}/{name}",
                    "group": group,
                    "model": text(item.get("normalModelSlug")),
                    "remaining": max(0, 100 - used)
                    if finite(used) and used >= 0
                    else None,
                    "resets_at": timestamp(window.get("resetsAt")),
                    "duration_minutes": window.get("windowDurationMins")
                    if type(window.get("windowDurationMins")) is int
                    and window["windowDurationMins"] > 0
                    else None,
                    "blocked": bool(text(item.get("rateLimitReachedType")))
                    or item.get("spendControlReached") is True,
                    "disabled": False,
                }
            )
    allowed = result.get("ordinaryUsageAllowed")
    return {
        "provider": "codex",
        "source": "Codex native account/rateLimits/read",
        "account_key": pseudonym(key, "codex-account", account) if account else None,
        "ordinary_allowed": allowed if type(allowed) is bool else None,
        "windows": windows,
    }


def find_codex_binary():
    if os.name == "nt":
        found = shutil.which("codex.exe") or shutil.which("codex.cmd")
        if found:
            return found
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidate = Path(appdata) / "npm/codex.cmd"
            if candidate.is_file():
                return str(candidate)
        return None
    found = shutil.which("codex")
    if found:
        return found
    for candidate in (
        Path.home() / ".local/bin/codex",
        Path.home() / ".npm-global/bin/codex",
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


class NativeQuotaError(ValueError):
    """A safe diagnostic code, never an upstream response containing account data."""


class CodexQuotaClient:
    def __init__(self, socket_path, *, timeout=20, codex_binary=None):
        self.socket_path, self.timeout = str(socket_path), timeout
        self.codex_binary = codex_binary

    def _query_rpc(self, call, notify_initialized, members, key):
        call(
            "initialize",
            {"clientInfo": {"name": "native_team_quota", "version": "0.1.0"}},
        )
        notify_initialized()
        result = codex_metadata(
            call("account/rateLimits/read", {"excludeResetCreditDetails": True}),
            key,
        )
        bindings = []
        # A metadata-only read proves this known ID belongs to this native server.
        # Preview, paths, turns and all other thread data are discarded immediately.
        for member in members[:32]:
            try:
                thread = call(
                    "thread/read",
                    {"threadId": member["native_id"], "includeTurns": False},
                )["thread"]
            except NativeQuotaError:
                continue
            if (
                thread.get("id") != member["native_id"]
                or thread.get("modelProvider") != "openai"
            ):
                continue
            bindings.append(
                {
                    "member_id": member["id"],
                    "model": text(thread.get("model")),
                    "session_key": pseudonym(
                        key, "codex-session", member["native_id"]
                    ),
                }
            )
        return result, bindings

    def _read_stdio(self, members, key, deadline):
        binary = self.codex_binary or find_codex_binary()
        if not binary:
            raise FileNotFoundError("Codex CLI unavailable for stdio quota fallback")
        child = subprocess.Popen(
            [str(binary), "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=Path.home(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        replies = queue.Queue()

        def receive():
            try:
                for _ in range(256):
                    line = child.stdout.readline(1048577)
                    if not line or len(line) > 1048576:
                        break
                    try:
                        reply = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(reply, dict) and "id" in reply:
                        replies.put(reply)
            except (OSError, RecursionError):
                pass
            finally:
                replies.put(None)

        reader = threading.Thread(target=receive, daemon=True)
        reader.start()
        sequence = 0

        def send(message):
            child.stdin.write(json.dumps(message).encode() + b"\n")
            child.stdin.flush()

        def call(method, params):
            nonlocal sequence
            sequence += 1
            send({"id": sequence, "method": method, "params": params})
            for _ in range(100):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Native quota request timed out")
                try:
                    message = replies.get(timeout=remaining)
                except queue.Empty:
                    raise TimeoutError("Native quota request timed out") from None
                if message is None:
                    raise NativeQuotaError("Native stdio server closed early")
                if message.get("id") == sequence:
                    if "error" in message:
                        err = message["error"] if isinstance(message["error"], dict) else {}
                        raise NativeQuotaError(
                            f"Native request failed ({err.get('code')})"
                        )
                    if not isinstance(message.get("result"), dict):
                        raise NativeQuotaError("Native response missing result")
                    return message["result"]
            raise NativeQuotaError("Too many unrelated native notifications")

        try:
            return self._query_rpc(
                call, lambda: send({"method": "initialized"}), members, key
            )
        finally:
            try:
                child.stdin.close()
            except BrokenPipeError:
                pass
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            reader.join(timeout=1)
            child.stdout.close()

    def read(self, members, key):
        """Query quota and metadata for enrolled IDs only. Never enumerate threads."""
        from websockets.sync.client import unix_connect

        deadline = time.monotonic() + self.timeout
        try:
            with unix_connect(
                self.socket_path,
                open_timeout=5,
                close_timeout=1,
                max_size=1048576,
                max_queue=8,
            ) as connection:
                sequence = 0

                def call(method, params):
                    nonlocal sequence
                    sequence += 1
                    connection.send(
                        json.dumps({"id": sequence, "method": method, "params": params})
                    )
                    for _ in range(100):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("Native quota request timed out")
                        message = json.loads(connection.recv(timeout=remaining))
                        if message.get("id") == sequence:
                            if "error" in message:
                                raise NativeQuotaError(
                                    f"Native request failed ({message['error'].get('code')})"
                                )
                            return message["result"]
                    raise NativeQuotaError("Too many unrelated native notifications")

                return self._query_rpc(
                    call,
                    lambda: connection.send(json.dumps({"method": "initialized"})),
                    members,
                    key,
                )
        except (
            FileNotFoundError,
            ConnectionRefusedError,
            OSError,
            NotImplementedError,
            AttributeError,
        ):
            if Path(self.socket_path).name != "app-server-control.sock":
                raise
            return self._read_stdio(members, key, deadline)
