"""Small, stdlib-only agy statusline side effect: persist allowlisted metadata.

The native CLI supplies stdin to its existing renderer. This module never reads a
transcript, credential, terminal, or provider endpoint, and never invokes a model.
"""

from datetime import datetime
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time


def atomic_json(path, value):
    """Publish a whole private snapshot; readers never observe a partial write."""
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix=".quota-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False, allow_nan=False)
        for attempt in range(6 if os.name == "nt" else 1):
            try:
                os.replace(name, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(0.01 * (attempt + 1))
    finally:
        Path(name).unlink(missing_ok=True)


def read_json(path, limit=131072):
    with Path(path).open("rb") as source:
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Quota snapshot exceeds its size limit")
    return json.loads(raw)


def process_info(pid, proc=Path("/proc")):
    if os.name == "nt" and proc == Path("/proc"):
        from .win_proc import win_process_info

        return win_process_info(pid)
    # Plain string paths: a scan of every process runs this once per process.
    try:
        base = f"{proc}/{pid}"
        with open(base + "/stat") as stream:
            stat = stream.read()
        fields = stat[stat.rindex(")") + 2 :].split()
        return {
            "pid": int(pid),
            "parent": int(fields[1]),
            "start": fields[19],
            "exe": os.path.basename(os.readlink(base + "/exe")),
        }
    except (OSError, ValueError, IndexError):
        return None


def agy_runtime(pid=None, proc=Path("/proc")):
    """An OS process instance, not a reusable PID or a guessed window title."""
    if os.name == "nt" and proc == Path("/proc"):
        from .win_proc import win_agy_runtime

        return win_agy_runtime(pid)
    pid = os.getpid() if pid is None else pid
    found = None
    for _ in range(24):
        info = process_info(pid, proc)
        if info is None:
            break
        # Native updates rename the still-running inode, then may unlink it.
        # /proc/.../exe retains that name; comm is truncated and is not identity.
        executable = info["exe"].removesuffix(" (deleted)")
        if re.fullmatch(r"agy(?:\.\d+\.old)?", executable):
            found = info
        if info["parent"] <= 1 or info["parent"] == pid:
            break
        pid = info["parent"]
    if found is None:
        return None
    boot = (proc / "sys/kernel/random/boot_id").read_text().strip()
    return f"{boot}:{found['pid']}:{found['start']}"


def claude_client(pid, proc=Path("/proc")):
    """The Claude Code process a lane's MCP server runs under, as process_info, or None.

    Only each ancestor's executable link is read, never its command line, which can hold
    a prompt. The native installer runs .../claude/versions/<version>, other packages a
    binary named claude; a still-running version that an update removed keeps its name.
    An npm install runs under node, which counts only as the MCP server's direct parent.
    """
    if os.name == "nt" and proc == Path("/proc"):
        from .win_proc import win_claude_client

        return win_claude_client(pid)
    info, direct = process_info(pid, proc), True
    for _ in range(24):
        if info is None or info["parent"] <= 1 or info["parent"] == info["pid"]:
            return None
        info = process_info(info["parent"], proc)
        if info is None:
            return None
        try:
            target = Path(
                os.readlink(proc / str(info["pid"]) / "exe").removesuffix(" (deleted)")
            )
        except OSError:
            return None
        if (
            target.name == "claude"
            or (target.parent.name, target.parent.parent.name) == ("versions", "claude")
            or (direct and target.name == "node")
        ):
            return info
        direct = False
    return None


def pseudonym(key, kind, value):
    return hmac.new(key, f"{kind}\0{value}".encode(), hashlib.sha256).hexdigest()


def finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def text(value, limit=120):
    return (
        value.strip()
        if isinstance(value, str) and 0 < len(value.strip()) <= limit
        else ""
    )


def timestamp(value):
    try:
        if finite(value) and value >= 0:
            datetime.fromtimestamp(value)
            return float(value)
        if isinstance(value, str):
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if date.utcoffset() is not None and date.timestamp() >= 0:
                return date.timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    return None


def agy_metadata(payload, key):
    """Copy only documented quota fields; account/session labels become local hashes."""
    if not isinstance(payload, dict):
        raise ValueError("Expected native statusline object")
    session = text(payload.get("conversation_id") or payload.get("session_id"), 160)
    if not session:
        raise ValueError("Native conversation not yet selected")
    email = text(payload.get("email"), 254).casefold()
    model = payload.get("model")
    model = (
        text(model.get("id") or model.get("display_name"))
        if isinstance(model, dict)
        else ""
    )
    quotas = payload.get("quota")
    if not isinstance(quotas, dict) or len(quotas) > 32:
        raise ValueError("Quota field missing or too large")
    windows = []
    for bucket, item in sorted(quotas.items()):
        if not text(bucket) or not isinstance(item, dict):
            continue
        fraction, amount = item.get("remaining_fraction"), item.get("remaining_amount")
        windows.append(
            {
                "bucket": bucket,
                "remaining": fraction * 100
                if finite(fraction) and 0 <= fraction <= 1
                else None,
                "amount": amount if finite(amount) and amount >= 0 else None,
                "resets_at": timestamp(item.get("reset_time")),
                "disabled": item.get("disabled") is True,
            }
        )
    return {
        "provider": "agy",
        "source": "agy native statusline",
        "account_key": pseudonym(key, "agy-account", email) if email else None,
        "session_key": pseudonym(key, "agy-session", session),
        "model": model,
        "windows": windows,
    }


def _capture_standalone_agy(payload, state, stamp):
    """Record standalone AGY account windows without creating an enrolled agy-*.json source."""
    from .file_locks import acquire_exclusive_nowait

    key_path = state / "identity.key"
    if not key_path.is_file():
        return
    key = key_path.read_bytes()
    if len(key) != 32:
        return
    metadata = agy_metadata(payload, key)
    account_key = metadata.get("account_key")
    if not account_key:
        return
    path = state / "standalone-agy.json"
    lock_path = path.with_suffix(".lock")
    if lock_path.is_symlink():
        return
    fd = os.open(
        lock_path,
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0),
        0o600,
    )
    with os.fdopen(fd, "r+b") as lock:
        try:
            acquire_exclusive_nowait(lock)
        except BlockingIOError:
            return
        try:
            existing = read_json(path)
            accounts = (
                existing.get("accounts")
                if isinstance(existing, dict) and isinstance(existing.get("accounts"), dict)
                else {}
            )
        except (FileNotFoundError, ValueError, OSError):
            accounts = {}
        prior = accounts.get(account_key) if isinstance(accounts.get(account_key), dict) else {}
        if stamp < prior.get("received_at", 0):
            return
        prior_meta = prior.get("metadata") if isinstance(prior.get("metadata"), dict) else {}
        same_windows = prior_meta.get("windows") == metadata.get("windows")
        if (
            same_windows
            and prior_meta.get("model") == metadata.get("model")
            and stamp - prior.get("received_at", 0) < 15
        ):
            return
        observed = prior["observed_at"] if same_windows and finite(prior.get("observed_at")) else stamp
        accounts[account_key] = {
            "observed_at": observed,
            "received_at": stamp,
            "metadata": metadata,
        }
        recent = dict(
            sorted(
                accounts.items(),
                key=lambda item: item[1].get("received_at", 0),
                reverse=True,
            )[:8]
        )
        atomic_json(path, {"version": 1, "accounts": recent})


def capture_agy(payload, state=None, *, runtime=None, now=None):
    """Called by the existing renderer. No capture until the operator enables it.

    The collector publishes verified live MCP process associations. A callback
    cannot enroll another conversation or infer an alias from its title/path.
    Unchanged renders retain their original observation time: UI redraw is not a
    fresh backend query. Received time is a separate, throttled transport signal.
    """
    state = Path(state or Path.home() / ".local/state/native-team") / "quota"
    try:
        manifest = read_json(state / "runtimes.json")
        config = read_json(state / "config.json", 4096)
    except FileNotFoundError:
        return "disabled"
    stamp = time.time() if now is None else now
    if (
        config.get("enabled") is not True
        or not manifest.get("enabled")
        or stamp - manifest.get("updated", 0) > 90
    ):
        return "disabled"
    runtime = agy_runtime() if runtime is None else runtime
    target = manifest.get("runtimes", {}).get(runtime)
    if not target:
        try:
            _capture_standalone_agy(payload, state, stamp)
        except Exception:
            pass
        return "unassociated"
    key = (state / "identity.key").read_bytes()
    if len(key) != 32:
        raise ValueError("Invalid local quota identity key")
    metadata = agy_metadata(payload, key)
    source_id = pseudonym(key, "agy-runtime", runtime)
    path = state / f"agy-{source_id}.json"
    try:
        old = read_json(path)
    except (FileNotFoundError, ValueError):
        old = {}
    # Ignore changing countdowns, conversation text and UI state when dating a value.
    same = (
        old.get("metadata") == metadata
        and old.get("connection") == target["connection"]
    )
    if same and stamp - old.get("received_at", 0) < 15:
        return "unchanged"
    atomic_json(
        path,
        {
            "version": 1,
            "source_id": source_id,
            "runtime": runtime,
            "connection": target["connection"],
            "member_id": target["member_id"],
            "observed_at": old["observed_at"] if same else stamp,
            "received_at": stamp,
            "metadata": metadata,
        },
    )
    return "captured"
