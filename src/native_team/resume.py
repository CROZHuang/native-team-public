"""Interactive and scriptable team/session fast-restart & auto-link (`native-team resume`).

Inspects live MCP locks, background inbox waits, and cryptographic session-key matches
without writing plaintext conversation UUIDs into the shared team ledger.
"""

import base64
from collections import deque
import ctypes
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

from .checkouts import location, project_path
from .inspection import readonly_snapshot
from .monitor import summary as monitor_summary
from .quota_capture import atomic_json, pseudonym, read_json, text
from .quota_native import find_codex_binary
from .recovery import alias_lock_held, inbox_waits
from .schema import available, has_native_quota
from .session_titles import clean_title, titles_for_members
from .store import TeamError, client_capabilities

RESUME_BINDINGS_FILE = "resume-sessions.json"
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,160}$")
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9 ._():/+@-]{1,120}$")
EFFORT_LEVEL_RE = re.compile(r"^[a-z]{2,16}$")
STRICT_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$"
)
WINDOW_MODES = ("team", "current")
CODEX_MODES = ("auto", "desktop", "cli")
AGY_STAGGER_SECONDS = 1.5
AGY_READY_SETTLE_SECONDS = 1.5
AGY_READY_TIMEOUT_SECONDS = 25.0
AGY_READY_MARKERS = (
    "CLI ready for user input",
    "Experiments refreshed after login",
)
AGY_REFRESH_START_MARKER = "Starting experiment refresh after login"
AGY_REFRESH_DONE_MARKER = "Experiments refreshed after login"
AGY_USER_INPUT_MARKER = "HandleUserInput"
AGY_LIST_ROW_RE = re.compile(
    r"^([0-9a-fA-F]{8}-[0-9a-fA-F-]{27,})\s+"
    r"(\S+(?:\s+[KMGT]?B)?)\s+"
    r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+"
    r"(\S+)\s+(.*)$"
)


def default_agy_home():
    return Path.home() / ".gemini/antigravity-cli"


def default_codex_home():
    override = os.environ.get("CODEX_HOME")
    return Path(override).expanduser() if override else Path.home() / ".codex"


def default_claude_home():
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override).expanduser() if override else Path.home() / ".claude"


def valid_session_id(value):
    cleaned = text(value, 160)
    return cleaned if cleaned and SESSION_ID_RE.fullmatch(cleaned) else ""


def valid_model_name(value):
    cleaned = text(value, 120)
    if not cleaned or cleaned.startswith("-"):
        return ""
    return cleaned if MODEL_NAME_RE.fullmatch(cleaned) else ""


def valid_effort_level(value):
    cleaned = text(value, 16).lower()
    return cleaned if cleaned and EFFORT_LEVEL_RE.fullmatch(cleaned) else ""


def _read_tail_lines(path, max_bytes=65536):
    """Read the last `max_bytes` of a local JSONL file without loading full transcripts."""
    try:
        st = path.stat()
    except OSError:
        return [], 0.0
    try:
        with path.open("rb") as handle:
            if st.st_size > max_bytes:
                handle.seek(st.st_size - max_bytes)
                raw = handle.read(max_bytes)
                lines = raw.decode("utf-8", errors="replace").splitlines()
                lines = lines[1:] if len(lines) > 1 else lines
            else:
                lines = handle.read().decode("utf-8", errors="replace").splitlines()
        return lines, float(st.st_mtime)
    except OSError:
        return [], 0.0


def read_agy_session_model(session_id, *, agy_home=None):
    """Return `(model, mtime)` from an AGY conversation's local transcript tail (read-only)."""
    sid = valid_session_id(session_id)
    if not sid:
        return "", 0.0
    root = Path(agy_home) if agy_home is not None else default_agy_home()
    transcript = root / "brain" / sid / ".system_generated/logs/transcript.jsonl"
    try:
        file_size = transcript.stat().st_size
    except OSError:
        return "", 0.0
    for window in (65536, 524288, 2097152):
        lines, mtime = _read_tail_lines(transcript, max_bytes=window)
        for line in reversed(lines):
            if not line.strip() or "PLANNER_RESPONSE" not in line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "PLANNER_RESPONSE":
                model = valid_model_name(obj.get("model") or "")
                if model:
                    return model, mtime
        if file_size <= window:
            break
    return "", 0.0


def read_codex_session_model(session_id, *, codex_home=None):
    """Return `(model, effort, mtime)` from a local Codex session's newest `turn_context`."""
    sid = valid_session_id(session_id)
    if not sid:
        return "", "", 0.0
    root = Path(codex_home) if codex_home is not None else default_codex_home()
    sessions_dir = root / "sessions"
    if not sessions_dir.is_dir():
        return "", "", 0.0
    try:
        matches = sorted(
            sessions_dir.rglob(f"*{sid}.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return "", "", 0.0
    for match in matches[:3]:
        try:
            file_size = match.stat().st_size
        except OSError:
            continue
        for window in (131072, 1048576, 4194304):
            lines, mtime = _read_tail_lines(match, max_bytes=window)
            for line in reversed(lines):
                if not line.strip() or "turn_context" not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "turn_context":
                    continue
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                model = valid_model_name(payload.get("model") or "")
                effort = valid_effort_level(
                    payload.get("effort")
                    or payload.get("reasoning_effort")
                    or (
                        (payload.get("collaboration_mode") or {}).get("settings") or {}
                    ).get("reasoning_effort")
                    or ""
                )
                if model or effort:
                    return model, effort, mtime
            if file_size <= window:
                break
    return "", "", 0.0


def read_claude_session_model(session_id, *, claude_home=None):
    """Return `(model, effort, mtime)` from a local Claude Code session JSONL tail (read-only)."""
    sid = valid_session_id(session_id)
    if not sid:
        return "", "", 0.0
    root = Path(claude_home) if claude_home is not None else default_claude_home()
    projects_dir = root / "projects"
    if not projects_dir.is_dir():
        return "", "", 0.0
    try:
        matches = sorted(
            projects_dir.glob(f"*/{sid}.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return "", "", 0.0
    for match in matches[:3]:
        try:
            file_size = match.stat().st_size
        except OSError:
            continue
        for window in (65536, 524288, 2097152):
            lines, mtime = _read_tail_lines(match, max_bytes=window)
            model = ""
            effort = ""
            for line in reversed(lines):
                if not line.strip():
                    continue
                if '"model"' not in line and '"effort' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict) or obj.get("isSidechain"):
                    continue
                msg = obj.get("message")
                raw_msg_model = msg.get("model") if isinstance(msg, dict) else None
                if raw_msg_model is not None:
                    if not isinstance(raw_msg_model, str) or not valid_model_name(raw_msg_model):
                        continue
                if not effort:
                    eff = valid_effort_level(
                        obj.get("effort") or obj.get("effortLevel") or ""
                    )
                    if eff:
                        effort = eff
                if not model and isinstance(raw_msg_model, str):
                    cand = valid_model_name(raw_msg_model)
                    if cand:
                        model = cand
                if model and effort:
                    return model, effort, mtime
            if model or effort:
                return model, effort, mtime
            if file_size <= window:
                break
    return "", "", 0.0


def load_session_bindings(state):
    """Read optional local operator session bindings (`state/resume-sessions.json`)."""
    path = Path(state).expanduser().resolve() / RESUME_BINDINGS_FILE
    try:
        raw = read_json(path, 65536)
    except (FileNotFoundError, OSError, ValueError):
        return {}
    entries = raw.get("bindings") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        return {}
    result = {}
    for key, item in entries.items():
        if not isinstance(key, str) or not key:
            continue
        if isinstance(item, str):
            sid = valid_session_id(item)
            if sid:
                result[key] = {"session_id": sid, "updated_at": 0.0}
        elif isinstance(item, dict):
            sid = valid_session_id(item.get("session_id"))
            updated = item.get("updated_at")
            if sid:
                result[key] = {
                    "session_id": sid,
                    "updated_at": float(updated) if type(updated) in (int, float) else 0.0,
                }
    return result


def save_session_binding(state, *, member_id=None, project=None, alias=None, session_id=""):
    """Persist an operator-chosen local session UUID mapping outside the shared SQLite ledger."""
    sid = valid_session_id(session_id)
    if not sid:
        raise TeamError("Session ID must be 1–160 safe identifier characters without spaces")
    state_dir = Path(state).expanduser().resolve()
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    existing = load_session_bindings(state_dir)
    stamp = time.time()
    entry = {"session_id": sid, "updated_at": stamp}
    if member_id:
        existing[f"member:{member_id}"] = entry
    if project and alias:
        norm_proj = str(project_path(state_dir, project))
        existing[f"alias:{norm_proj}\0{alias}"] = entry
    elif alias:
        existing[f"alias:*\0{alias}"] = entry
    path = state_dir / RESUME_BINDINGS_FILE
    atomic_json(path, {"version": 1, "bindings": existing})
    if os.name == "posix":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return sid


def find_provider_binary(provider):
    """Locate the native CLI executable for `agy`, `codex`, or `claude`."""
    if provider == "codex":
        return find_codex_binary() or ("codex.exe" if os.name == "nt" else "codex")
    if provider == "agy":
        if os.name == "nt":
            found = shutil.which("agy.exe") or shutil.which("agy.cmd") or shutil.which("agy")
            if found:
                return found
            local_app = os.environ.get("LOCALAPPDATA")
            if local_app:
                for candidate in (
                    Path(local_app) / "agy/bin/agy.exe",
                    Path(local_app) / "Programs/Antigravity/agy.exe",
                    Path(local_app) / "Microsoft/WindowsApps/agy.exe",
                ):
                    if candidate.is_file():
                        return str(candidate)
            return "agy"
        found = shutil.which("agy")
        if found:
            return found
        for candidate in (
            Path.home() / ".local/bin/agy",
            Path("/opt/homebrew/bin/agy"),
            Path("/usr/local/bin/agy"),
        ):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        return "agy"
    if provider == "claude":
        if os.name == "nt":
            found = (
                shutil.which("claude.exe")
                or shutil.which("claude.cmd")
                or shutil.which("claude")
            )
            if found:
                return found
            appdata = os.environ.get("APPDATA")
            if appdata and (Path(appdata) / "npm/claude.cmd").is_file():
                return str(Path(appdata) / "npm/claude.cmd")
            return "claude"
        found = shutil.which("claude")
        if found:
            return found
        for candidate in (
            Path.home() / ".local/bin/claude",
            Path.home() / ".claude/local/claude",
            Path("/opt/homebrew/bin/claude"),
            Path("/usr/local/bin/claude"),
        ):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        return "claude"
    raise ValueError(f"Unsupported provider: {provider}")


def find_wt_binary():
    """Locate Windows Terminal (`wt.exe`) if available."""
    if os.name != "nt":
        return None
    found = shutil.which("wt.exe") or shutil.which("wt")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidate = Path(local_app) / "Microsoft/WindowsApps/wt.exe"
        if candidate.exists():
            return str(candidate)
    return None


def wt_window_target(team_name, *, team_id=None, project="", window_mode="team"):
    """Return Windows Terminal `-w` target: per-team dedicated window (`nt-...`) or `0`."""
    if window_mode == "current":
        return "0"
    slug = re.sub(r"[^a-z0-9]+", "-", (team_name or "").lower()).strip("-")[:20]
    id_hex = re.sub(r"[^0-9a-f]", "", (team_id or "").lower())[:8]
    digest8 = (
        id_hex
        if len(id_hex) == 8
        else hashlib.sha256(f"{project}\0{team_id or team_name}".encode()).hexdigest()[:8]
    )
    return f"nt-{slug}-{digest8}" if slug else f"nt-{digest8}"


def detect_codex_desktop(*, platform=None, app_paths=None, ps_runner=subprocess.run):
    """Lightweight stdlib check for Codex Desktop protocol (`codex://`) and running UI process."""
    plat = sys.platform if platform is None else platform
    if plat == "win32":
        import winreg

        installed = False
        for root, subkey in (
            (winreg.HKEY_CLASSES_ROOT, "codex"),
            (winreg.HKEY_CURRENT_USER, r"Software\Classes\codex"),
        ):
            try:
                with winreg.OpenKey(root, subkey) as key:
                    winreg.QueryValueEx(key, "URL Protocol")
                    installed = True
                    break
            except OSError:
                continue
        running_ui = False
        if installed:
            try:
                from .win_proc import process_image_path, snapshot_tree

                for pid, (_, exe) in snapshot_tree().items():
                    if exe.lower() == "chatgpt.exe":
                        img = (process_image_path(pid) or "").lower()
                        if "openai.codex_" in img:
                            running_ui = True
                            break
            except Exception:
                running_ui = False
        return {"installed": installed, "running": running_ui}
    if plat == "darwin":
        candidates = (
            [Path(p) for p in app_paths]
            if app_paths is not None
            else [
                Path("/Applications/Codex.app"),
                Path.home() / "Applications/Codex.app",
            ]
        )
        installed = any(p.is_dir() for p in candidates)
        running_ui = False
        if installed:
            try:
                proc = ps_runner(
                    ["ps", "-axo", "args="],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=3,
                )
                if proc.returncode == 0:
                    for line in proc.stdout.splitlines():
                        if "/Codex.app/Contents/MacOS/" in line:
                            running_ui = True
                            break
            except (OSError, subprocess.SubprocessError):
                running_ui = False
        return {"installed": installed, "running": running_ui}
    return {"installed": False, "running": False}


def discover_agy_candidates(agy_home=None):
    """Collect deduplicated candidate conversation IDs from local `conversations/` and `brain/`."""
    root = Path(agy_home) if agy_home is not None else default_agy_home()
    candidates = set()
    conv_dir = root / "conversations"
    if conv_dir.is_dir():
        try:
            for entry in conv_dir.iterdir():
                if entry.name.startswith("."):
                    continue
                stem = entry.name.split(".", 1)[0]
                sid = valid_session_id(stem)
                if sid:
                    candidates.add(sid)
        except OSError:
            pass
    brain_dir = root / "brain"
    if brain_dir.is_dir():
        try:
            for entry in brain_dir.iterdir():
                if entry.name.startswith(".") or not entry.is_dir():
                    continue
                sid = valid_session_id(entry.name)
                if sid:
                    candidates.add(sid)
        except OSError:
            pass
    return sorted(candidates)


def list_agy_conversations(*, agy_bin=None, agy_home=None, limit=40):
    """Return local saved AGY conversations (`[{id, size, modified, status, title}]`) for interactive binding."""
    rows = []
    seen = set()
    binary = agy_bin or find_provider_binary("agy")
    if binary and agy_home is None:
        try:
            proc = subprocess.run(
                [str(binary), "conversations", "list", "--sort", "age", "--limit", str(limit)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    match = AGY_LIST_ROW_RE.match(line.strip())
                    if not match:
                        continue
                    cid, size_s, mod_s, status_s, title_s = match.groups()
                    cid = valid_session_id(cid)
                    if cid and cid not in seen:
                        seen.add(cid)
                        rows.append(
                            {
                                "id": cid,
                                "size": size_s.strip(),
                                "modified": mod_s.strip(),
                                "status": status_s.strip(),
                                "title": title_s.strip(),
                            }
                        )
        except (OSError, subprocess.SubprocessError):
            pass
    root = Path(agy_home) if agy_home is not None else default_agy_home()
    conv_dir = root / "conversations"
    if conv_dir.is_dir():
        try:
            files = []
            for entry in conv_dir.iterdir():
                if entry.name.startswith(".") or any(
                    entry.name.endswith(sfx) for sfx in ("-wal", "-shm", "-journal")
                ):
                    continue
                cid = valid_session_id(entry.name.split(".", 1)[0])
                if not cid or cid in seen:
                    continue
                try:
                    st = entry.stat()
                    files.append((st.st_mtime, st.st_size, cid))
                except OSError:
                    continue
            for mtime, size_b, cid in sorted(files, reverse=True)[:limit]:
                if cid in seen:
                    continue
                seen.add(cid)
                rows.append(
                    {
                        "id": cid,
                        "size": f"{size_b // 1024} KB" if size_b >= 1024 else f"{size_b} B",
                        "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)),
                        "status": "saved",
                        "title": "(local conversation)",
                    }
                )
        except OSError:
            pass
    for cid in discover_agy_candidates(root):
        if cid not in seen and len(rows) < limit:
            seen.add(cid)
            rows.append(
                {
                    "id": cid,
                    "size": "-",
                    "modified": "-",
                    "status": "saved",
                    "title": "(local conversation)",
                }
            )
    return rows


def _pending_agy_quota_keys(state):
    """Read un-ingested `state/quota/agy-*.json` session keys in case monitor stopped before reboot."""
    qdir = Path(state) / "quota"
    if not qdir.is_dir():
        return {}
    found = {}
    for path in sorted(qdir.glob("agy-*.json"))[:64]:
        try:
            raw = read_json(path, 65536)
        except (FileNotFoundError, OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        member_id = raw.get("member_id")
        meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
        skey = meta.get("session_key")
        received = raw.get("received_at")
        model = meta.get("model") or ""
        if (
            isinstance(member_id, str)
            and isinstance(skey, str)
            and skey
            and type(received) in (int, float)
        ):
            prior = found.get(member_id)
            if not prior or received >= prior["received_at"]:
                found[member_id] = {
                    "session_key": skey,
                    "received_at": float(received),
                    "model": model if isinstance(model, str) else "",
                }
    return found


def _lookup_binding(bindings, member_id, project, alias):
    for key in (
        f"member:{member_id}",
        f"alias:{project}\0{alias}",
        f"alias:*\0{alias}",
    ):
        if key in bindings:
            return bindings[key]
    return None


def resolve_member_sessions(
    db, state, members, *, agy_home=None, codex_home=None, claude_home=None, inherit_model=True
):
    """Resolve `{member_id: {session_id, source, model, effort, model_source}}` across providers."""
    state_dir = Path(state).expanduser().resolve()
    bindings = load_session_bindings(state_dir)
    key_path = state_dir / "quota/identity.key"
    key = None
    if key_path.is_file():
        try:
            raw_key = key_path.read_bytes()
            if len(raw_key) == 32:
                key = raw_key
        except OSError:
            key = None

    # Local agy discovery serves agy members only; a roster without one (for example only
    # manual-inbox DeepSeek Harness members) reads no agy conversations or capture files.
    has_agy = any(m.get("provider") == "agy" for m in members)
    hmac_to_uuid = {}
    if key is not None and has_agy:
        candidate_ids = set(discover_agy_candidates(agy_home))
        for item in bindings.values():
            candidate_ids.add(item["session_id"])
        for cid in candidate_ids:
            hmac_to_uuid[pseudonym(key, "agy-session", cid)] = cid

    ledger_sources = {}
    if db is not None and has_native_quota(db):
        for row in db.execute(
            """SELECT member_id, session_key, model, observed_at, received_at
               FROM native_quota_sources WHERE association='verified'"""
        ):
            ledger_sources[row["member_id"]] = dict(row)
    pending_agy = _pending_agy_quota_keys(state_dir) if has_agy else {}

    resolved = {}
    for m in members:
        mid = m["member_id"]
        provider = m["provider"]
        if not client_capabilities(provider)["resume"]:
            # DeepSeek Harness (or a client this version does not know): nothing to discover,
            # no session or model to inherit.
            resolved[mid] = {
                "session_id": None,
                "source": None,
                "model": "",
                "effort": "",
                "model_source": None,
            }
            continue
        bound = _lookup_binding(bindings, mid, m["project"], m["alias"])
        src_row = ledger_sources.get(mid)
        quota_model = valid_model_name(
            (src_row["model"] if src_row and src_row.get("model") else "") or ""
        )
        quota_ts = (
            float(src_row.get("observed_at") or src_row.get("received_at") or 0.0)
            if src_row and quota_model
            else 0.0
        )

        if provider in {"codex", "claude"}:
            native_id = valid_session_id(m.get("native_id") or "")
            if bound and (not native_id or bound["updated_at"] > 0):
                sid = bound["session_id"]
                src = "bound" if bound["session_id"] != native_id else "native_id"
            elif native_id:
                sid = native_id
                src = "native_id"
            else:
                sid = None
                src = None

            model = quota_model
            effort = ""
            model_source = "quota" if model else None
            if inherit_model and provider == "codex" and sid:
                sess_model, sess_effort, sess_ts = read_codex_session_model(
                    sid, codex_home=codex_home
                )
                if sess_effort:
                    effort = sess_effort
                if sess_model and (not model or sess_ts >= quota_ts):
                    model = sess_model
                    model_source = "session"
            elif inherit_model and provider == "claude" and sid:
                sess_model, sess_effort, sess_ts = read_claude_session_model(
                    sid, claude_home=claude_home
                )
                if sess_effort:
                    effort = sess_effort
                if sess_model and (not model or sess_ts >= quota_ts):
                    model = sess_model
                    model_source = "session"
            resolved[mid] = {
                "session_id": sid,
                "source": src,
                "model": model,
                "effort": effort,
                "model_source": model_source,
            }
            continue

        # Provider == 'agy': combine verified native_quota_sources, pending agy-*.json, and local binding.
        hmac_sid = None
        hmac_ts = 0.0
        model = quota_model
        model_ts = quota_ts
        model_source = "quota" if model else None
        pend = pending_agy.get(mid)
        if pend:
            pend_model = valid_model_name(pend.get("model") or "")
            if pend_model and (not model or pend["received_at"] >= model_ts):
                model = pend_model
                model_ts = pend["received_at"]
                model_source = "quota"
        if src_row and src_row.get("session_key") in hmac_to_uuid:
            hmac_sid = hmac_to_uuid[src_row["session_key"]]
            hmac_ts = float(src_row.get("received_at") or src_row.get("observed_at") or 0.0)
        if pend and pend["session_key"] in hmac_to_uuid and pend["received_at"] >= hmac_ts:
            hmac_sid = hmac_to_uuid[pend["session_key"]]
            hmac_ts = pend["received_at"]

        if bound and (not hmac_sid or bound["updated_at"] >= hmac_ts):
            sid = bound["session_id"]
            src = "bound"
        elif hmac_sid:
            sid = hmac_sid
            src = "hmac"
        else:
            sid = None
            src = None

        if inherit_model and sid:
            tx_model, tx_ts = read_agy_session_model(sid, agy_home=agy_home)
            if tx_model and (not model or tx_ts > model_ts):
                model = tx_model
                model_source = "transcript"

        resolved[mid] = {
            "session_id": sid,
            "source": src,
            "model": model,
            "effort": "",
            "model_source": model_source,
        }
    return resolved


def inspect_resume(
    state,
    *,
    project=None,
    agy_home=None,
    codex_home=None,
    claude_home=None,
    codex_desktop=None,
    inherit_model=True,
):
    """Build a complete read-only snapshot of teams, live lock/wait states, and resolved session IDs."""
    state_dir = Path(state).expanduser().resolve()
    proj_filter = str(project_path(state_dir, project)) if project is not None else None
    mon = monitor_summary(state_dir)
    monitor_ok = bool(mon.get("running"))
    desktop = detect_codex_desktop() if codex_desktop is None else dict(codex_desktop)
    try:
        quota_enabled = bool(read_json(state_dir / "quota/config.json", 4096).get("enabled"))
    except (FileNotFoundError, OSError, ValueError):
        quota_enabled = False

    with readonly_snapshot(state_dir) as db:
        if db is None or not available(db):
            return {
                "state": str(state_dir),
                "monitor": mon,
                "quota_enabled": quota_enabled,
                "codex_desktop": desktop,
                "teams": [],
            }
        try:
            waits_map = inbox_waits(db, state_dir)
        except OSError:
            waits_map = {}

        query = "SELECT id,name,purpose,project,state,updated FROM peer_teams"
        params = ()
        if proj_filter is not None:
            query += " WHERE project=?"
            params = (proj_filter,)
        query += " ORDER BY CASE state WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, updated DESC, name, id"
        team_rows = [dict(r) for r in db.execute(query, params).fetchall()]

        all_members = []
        members_by_team = {}
        for trow in team_rows:
            tid = trow["id"]
            mrows = [
                dict(r)
                for r in db.execute(
                    """SELECT p.member_id, p.lane, p.state AS member_state,
                              n.alias, n.provider, n.project, n.native_id, n.last_seen
                       FROM peer_members p
                       JOIN members n ON n.id = p.member_id
                       WHERE p.team_id = ?
                       ORDER BY CASE p.state WHEN 'active' THEN 0 ELSE 1 END, n.alias""",
                    (tid,),
                ).fetchall()
            ]
            for mr in mrows:
                loc = location(db, mr["member_id"])
                mr["checkout"] = loc.get("checkout") or mr["project"]
                mr["branch"] = loc.get("branch") or ""
            members_by_team[tid] = mrows
            all_members.extend(mrows)

        resolved_map = resolve_member_sessions(
            db,
            state_dir,
            all_members,
            agy_home=agy_home,
            codex_home=codex_home,
            claude_home=claude_home,
            inherit_model=inherit_model,
        )

        teams_out = []
        for trow in team_rows:
            tid = trow["id"]
            pending_tasks = db.execute(
                """SELECT count(*) FROM peer_tasks
                   WHERE team_id=? AND state NOT IN ('accepted','cancelled')""",
                (tid,),
            ).fetchone()[0]
            unread_messages = db.execute(
                """SELECT count(*) FROM peer_deliveries d
                   JOIN peer_messages m ON m.id = d.message_id
                   JOIN peer_members pm ON pm.team_id = m.team_id AND pm.member_id = d.recipient
                   WHERE m.team_id=? AND pm.state='active' AND d.acked_at IS NULL""",
                (tid,),
            ).fetchone()[0]

            team_members = []
            active_count = online_count = offline_count = 0
            for mr in members_by_team[tid]:
                mid = mr["member_id"]
                prov = mr["provider"]
                mstate = mr["member_state"]
                res_info = resolved_map.get(mid, {})
                lock_held = None
                wait_count = None

                if not client_capabilities(prov)["resume"]:
                    # A manual-inbox client: resume never launches or selects it.
                    online_state = "inactive" if mstate != "active" else "manual_only"
                    default_selected = False
                elif prov in {"agy", "claude"}:
                    lock_held = alias_lock_held(
                        state_dir, prov, mr["project"], mr["alias"]
                    )
                    wait_count = waits_map.get(mid)
                    if mstate != "active":
                        online_state = "inactive"
                        default_selected = False
                    elif lock_held is True:
                        online_state = (
                            "online_waiting"
                            if (wait_count is not None and wait_count > 0)
                            else "online_active"
                        )
                        # Never auto-select an already MCP-locked session: avoids lock collision on active turns!
                        default_selected = False
                    elif lock_held is False:
                        online_state = "offline"
                        default_selected = True
                    else:
                        # Unknown/unreadable lock state: stay conservative and do not auto-select.
                        online_state = "unknown"
                        default_selected = False
                else:
                    # Codex uses background monitor dispatch; interactive window is opt-in.
                    if mstate != "active":
                        online_state = "inactive"
                    elif monitor_ok:
                        online_state = "codex_monitored"
                    else:
                        online_state = "codex_unmonitored"
                    default_selected = False

                if mstate == "active":
                    active_count += 1
                    if online_state in {"online_waiting", "online_active", "codex_monitored"}:
                        online_count += 1
                    elif online_state != "manual_only":
                        offline_count += 1

                team_members.append(
                    {
                        "member_id": mid,
                        "alias": mr["alias"],
                        "provider": prov,
                        "state": mstate,
                        "lane": mr["lane"] or "",
                        "project": mr["project"],
                        "checkout": mr["checkout"],
                        "branch": mr["branch"],
                        "last_seen": mr["last_seen"],
                        "model": res_info.get("model") or "",
                        "effort": res_info.get("effort") or "",
                        "model_source": res_info.get("model_source"),
                        "online_state": online_state,
                        "lock_held": lock_held,
                        "inbox_waits": wait_count,
                        "default_selected": default_selected,
                        "session_id": res_info.get("session_id"),
                        "session_source": res_info.get("session_source")
                        if "session_source" in res_info
                        else res_info.get("source"),
                        **(
                            {"codex_desktop": desktop}
                            if prov == "codex"
                            else {}
                        ),
                    }
                )

            teams_out.append(
                {
                    "id": tid,
                    "name": trow["name"],
                    "purpose": trow["purpose"],
                    "project": trow["project"],
                    "state": trow["state"],
                    "wt_window": wt_window_target(
                        trow["name"], team_id=tid, project=trow["project"]
                    ),
                    "active_count": active_count,
                    "online_count": online_count,
                    "offline_count": offline_count,
                    "pending_tasks": pending_tasks,
                    "unread_messages": unread_messages,
                    "members": team_members,
                }
            )

    return {
        "state": str(state_dir),
        "monitor": mon,
        "quota_enabled": quota_enabled,
        "codex_desktop": desktop,
        "teams": teams_out,
    }


def reconnect_prompt(provider, project, alias, *, windows=None):
    """Build a single-line, semicolon-free auto-reconnect initial prompt."""
    windows = (os.name == "nt") if windows is None else windows
    proj_clean = str(project).replace("'", "''")
    alias_clean = str(alias).replace("'", "''")
    if provider == "codex":
        return (
            f"请恢复 Native Team 连接：先调用 team_join(project='{proj_clean}', alias='{alias_clean}') 确认当前会话身份，"
            "再对所在团队执行 peer_sync 与 peer_ack 同步最新上下文，最后简短汇报归位状态。"
        )
    if provider == "agy":
        return (
            f"请恢复 Native Team 连接：先调用 team_join(project='{proj_clean}', alias='{alias_clean}') 重新绑定当前会话，"
            "再对所在团队执行 peer_sync 与 peer_ack 同步最新上下文，若有待办请继续处理，空闲时请用 IsDaemon=true 挂起单个后台 native-team wait (--mode actionable) 监听并简短汇报归位状态。"
        )
    return (
        f"请恢复 Native Team 连接：先调用 team_join(project='{proj_clean}', alias='{alias_clean}') 重新绑定当前会话，"
        "再对所在团队执行 peer_sync 与 peer_ack 同步最新上下文，若有待办请继续处理，空闲时挂起单个后台 native-team wait (--mode actionable) 监听并简短汇报归位状态。"
    )


def _ps_single_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def powershell_encoded_command(checkout, title, banner_lines, argv):
    """Encode a PowerShell launch script as UTF-16LE Base64 for `wt.exe` / `powershell -EncodedCommand`.

    Eliminates `wt.exe` semicolon splitting, quote escaping hazards, and CJK codepage mojibake.
    """
    lines = [
        f"$Host.UI.RawUI.WindowTitle = {_ps_single_quote(title)}",
        f"if (Test-Path -LiteralPath {_ps_single_quote(checkout)}) {{ Set-Location -LiteralPath {_ps_single_quote(checkout)} }}",
    ]
    for bline in banner_lines:
        lines.append(f"Write-Host {_ps_single_quote(bline)} -ForegroundColor Cyan")
    invocation = "& " + " ".join(_ps_single_quote(part) for part in argv)
    lines.append(invocation)
    script = "\r\n".join(lines)
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def posix_shell_script(checkout, title, banner_lines, argv, *, stay_open=True):
    """Build a fail-closed POSIX `/bin/sh` launch script with title, cyan banner, and optional stay-open shell."""
    q_checkout = shlex.quote(str(checkout))
    parts = [f"printf '\\033]0;%s\\007' {shlex.quote(str(title))}"]
    for bline in banner_lines:
        parts.append(f"printf '\\033[36m%s\\033[0m\\n' {shlex.quote(str(bline))}")
    fail_action = (
        'if [ -t 0 ] && [ -t 1 ]; then exec "${SHELL:-/bin/sh}"; fi; exit 1'
        if stay_open
        else "exit 1"
    )
    parts.append(
        f"cd {q_checkout} || {{ "
        f"printf '\\033[31m[Native Team Resume] 无法进入工作目录: %s，已中止启动。\\033[0m\\n' {q_checkout} >&2; "
        f"{fail_action}; }}"
    )
    parts.append(shlex.join([str(part) for part in argv]))
    if stay_open:
        parts.append(
            'rc=$?; if [ "$rc" -ne 0 ]; then '
            "printf '\\033[33m[Native Team Resume] 进程已退出 (code=%s)，保留当前终端以便排查。\\033[0m\\n' \"$rc\"; "
            'fi; exec "${SHELL:-/bin/sh}"'
        )
    return "; ".join(parts)


def iterm2_applescript():
    """AppleScript that batches team tabs into one iTerm2 window (`team`) or active window (`current`).

    Expects arguments via `osascript - <window_mode> <title1> <cmd1> [<title2> <cmd2> ...]`.
    Uses iTerm2's native AppleScript dictionary (no macOS Accessibility permission required).
    """
    return "\n".join(
        [
            "on run argv",
            "  set winMode to item 1 of argv",
            "  set total to count of argv",
            '  tell application id "com.googlecode.iterm2"',
            "    activate",
            '    if winMode is "current" and (count of windows) > 0 then',
            "      set targetWin to current window",
            "      set useExisting to true",
            "    else",
            "      set targetWin to (create window with default profile)",
            "      set useExisting to false",
            "    end if",
            "    set idx to 2",
            "    set isFirst to true",
            "    repeat while idx < total",
            "      set tabTitle to item idx of argv",
            "      set cmdText to item (idx + 1) of argv",
            "      if isFirst and (not useExisting) then",
            "        tell current session of targetWin",
            "          try",
            "            set name to tabTitle",
            "          end try",
            "          write text cmdText",
            "        end tell",
            "      else",
            "        tell targetWin",
            "          set newTab to (create tab with default profile)",
            "          tell current session of newTab",
            "            try",
            "              set name to tabTitle",
            "            end try",
            "            write text cmdText",
            "          end tell",
            "        end tell",
            "      end if",
            "      set isFirst to false",
            "      set idx to idx + 2",
            "    end repeat",
            "  end tell",
            "end run",
        ]
    )


def macos_terminal_applescript():
    """AppleScript that opens Terminal.app windows with custom titles via `do script`.

    Expects arguments via `osascript - <title1> <cmd1> [<title2> <cmd2> ...]`.
    Avoids `System Events` keystrokes so no macOS Accessibility permission is required.
    """
    return "\n".join(
        [
            "on run argv",
            "  set total to count of argv",
            '  tell application id "com.apple.Terminal"',
            "    activate",
            "    set idx to 1",
            "    repeat while idx < total",
            "      set tabTitle to item idx of argv",
            "      set cmdText to item (idx + 1) of argv",
            "      set newTab to do script cmdText",
            "      try",
            "        set custom title of newTab to tabTitle",
            "      end try",
            "      set idx to idx + 2",
            "    end repeat",
            "  end tell",
            "end run",
        ]
    )


def detect_posix_terminal(*, platform=None, env=None, which=shutil.which, app_exists=None):
    """Select the native POSIX terminal launcher for Linux or macOS."""
    plat = sys.platform if platform is None else platform
    environ = os.environ if env is None else env
    has_app = (lambda p: Path(p).is_dir()) if app_exists is None else app_exists
    is_ssh = bool(environ.get("SSH_CONNECTION") or environ.get("SSH_TTY"))

    tmux_bin = which("tmux")
    if environ.get("TMUX") and tmux_bin:
        return {"launcher": "tmux", "binary": tmux_bin}

    if plat == "darwin" and not is_ssh:
        osa_bin = which("osascript")
        if not osa_bin and which is shutil.which and Path("/usr/bin/osascript").is_file():
            osa_bin = "/usr/bin/osascript"
        if osa_bin:
            term_prog = environ.get("TERM_PROGRAM") or ""
            if term_prog == "iTerm.app" or environ.get("ITERM_SESSION_ID"):
                return {"launcher": "iterm2", "binary": osa_bin}
            if term_prog == "Apple_Terminal":
                return {"launcher": "macos_terminal", "binary": osa_bin}
            if has_app("/Applications/iTerm.app") or has_app(
                Path.home() / "Applications/iTerm.app"
            ):
                return {"launcher": "iterm2", "binary": osa_bin}
            return {"launcher": "macos_terminal", "binary": osa_bin}

    if plat.startswith("linux") and (
        environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY")
    ):
        gt_bin = which("gnome-terminal")
        if gt_bin:
            return {"launcher": "gnome_terminal", "binary": gt_bin}

    if tmux_bin:
        return {"launcher": "tmux_session", "binary": tmux_bin}

    return {"launcher": "shell", "binary": None}


def win_write_console_input(text):
    """Inject Unicode key events directly into the attached Windows console (`CONIN$`).

    Works even for unfocused background Windows Terminal tabs without nested ConPTY.
    Returns `(ok: bool, win32_error: int, events_written: int)`.
    """
    if os.name != "nt":
        return (False, 0, 0)
    if not text:
        return (True, 0, 0)
    from ctypes import wintypes

    class _KEY_EVENT_RECORD(ctypes.Structure):
        _fields_ = [
            ("bKeyDown", wintypes.BOOL),
            ("wRepeatCount", wintypes.WORD),
            ("wVirtualKeyCode", wintypes.WORD),
            ("wVirtualScanCode", wintypes.WORD),
            ("UnicodeChar", wintypes.WORD),
            ("dwControlKeyState", wintypes.DWORD),
        ]

    class _EVENT_UNION(ctypes.Union):
        _fields_ = [
            ("KeyEvent", _KEY_EVENT_RECORD),
            ("_pad", ctypes.c_byte * 16),
        ]

    class _INPUT_RECORD(ctypes.Structure):
        _fields_ = [
            ("EventType", wintypes.WORD),
            ("Event", _EVENT_UNION),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetConsoleMode.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.GetConsoleMode.restype = wintypes.BOOL
    kernel32.WriteConsoleInputW.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_INPUT_RECORD),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.WriteConsoleInputW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    generic_rw = 0x80000000 | 0x40000000
    file_share_rw = 0x00000001 | 0x00000002
    open_existing = 3
    invalid_handle = ctypes.c_void_p(-1).value
    handle = kernel32.CreateFileW(
        "CONIN$", generic_rw, file_share_rw, None, open_existing, 0, None
    )
    if not handle or handle == invalid_handle:
        return (False, ctypes.get_last_error(), 0)
    try:
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return (False, ctypes.get_last_error(), 0)
        raw_utf16 = text.encode("utf-16-le")
        code_units = struct.unpack(f"<{len(raw_utf16) // 2}H", raw_utf16)
        records = []
        for unit in code_units:
            vk = 0x0D if unit == 0x000D else 0x1B if unit == 0x001B else 0
            sc = 0x1C if unit == 0x000D else 0x01 if unit == 0x001B else 0
            for down in (1, 0):
                rec = _INPUT_RECORD()
                rec.EventType = 0x0001  # KEY_EVENT
                rec.Event.KeyEvent.bKeyDown = down
                rec.Event.KeyEvent.wRepeatCount = 1
                rec.Event.KeyEvent.wVirtualKeyCode = vk
                rec.Event.KeyEvent.wVirtualScanCode = sc
                rec.Event.KeyEvent.UnicodeChar = unit
                rec.Event.KeyEvent.dwControlKeyState = 0
                records.append(rec)
        total = 0
        for start in range(0, len(records), 32):
            chunk = records[start : start + 32]
            arr = (_INPUT_RECORD * len(chunk))(*chunk)
            written = wintypes.DWORD()
            if not kernel32.WriteConsoleInputW(
                handle, arr, len(chunk), ctypes.byref(written)
            ):
                return (False, ctypes.get_last_error(), total)
            total += written.value
            if start + 32 < len(records):
                time.sleep(0.01)
        return (True, 0, total)
    finally:
        kernel32.CloseHandle(handle)


class _PtyChildHandle:
    """Thread-safe exit-status wrapper for a POSIX `pty.fork()` child PID."""

    def __init__(self, pid):
        self.pid = pid
        self._lock = threading.Lock()
        self._returncode = None

    def poll(self):
        with self._lock:
            if self._returncode is not None:
                return self._returncode
            try:
                wpid, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                self._returncode = 0
                return self._returncode
            if wpid == self.pid:
                self._returncode = os.waitstatus_to_exitcode(status)
            return self._returncode

    def wait(self):
        with self._lock:
            if self._returncode is not None:
                return self._returncode
        while True:
            try:
                wpid, status = os.waitpid(self.pid, 0)
            except InterruptedError:
                continue
            except ChildProcessError:
                with self._lock:
                    if self._returncode is None:
                        self._returncode = 0
                    return self._returncode
            if wpid == self.pid:
                code = os.waitstatus_to_exitcode(status)
                with self._lock:
                    self._returncode = code
                return code


def _sync_pty_winsize(stdout_fd, stdin_fd, master_fd):
    """Copy current TTY window size onto `master_fd` using stdlib `termios` constants."""
    import fcntl
    import termios

    packed = None
    for fd in (stdout_fd, stdin_fd):
        if fd is None:
            continue
        try:
            packed = fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\x00" * 8)
            break
        except OSError:
            continue
    if packed is None:
        packed = struct.pack("HHHH", 24, 80, 0, 0)
    try:
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, packed)
    except OSError:
        pass


def _write_all_fd(fd, data):
    """Write all bytes in `data` to `fd`, tolerating `EINTR` and temporary `EAGAIN`."""
    import select

    view = memoryview(data)
    written = 0
    while written < len(view):
        try:
            n = os.write(fd, view[written:])
            if n <= 0:
                break
            written += n
        except InterruptedError:
            continue
        except BlockingIOError:
            try:
                select.select([], [fd], [], 0.2)
            except (InterruptedError, OSError, ValueError):
                break
        except OSError:
            break


_TERM_REPORT_TOKEN_RE = re.compile(
    rb"(?:"
    rb"\x1b\[[?>=][0-9;]*[cuRn]"
    rb"|\x1b\[[0-9;]*[Rnt]"
    rb"|\x1b\[\??[0-9;]*\$y"
    rb"|\x1b\[[IO]"
    rb"|\x1b\][0-9]+;[^\x07\x1b]*(?:\x07|\x1b\\)"
    rb"|\x1bP[0-9>!][^\x1b]*\x1b\\"
    rb"|\x1b_G[^\x1b]*\x1b\\"
    rb")"
)
_TERM_REPORT_INCOMPLETE_RE = re.compile(
    rb"^(?:"
    rb"\x1b\[[?>=]?[0-9;]*\$?"
    rb"|\x1b\](?:[0-9]*(?:;[^\x07\x1b]*)?)?\x1b?"
    rb"|\x1bP(?:[0-9>!][^\x1b]*)?\x1b?"
    rb"|\x1b_(?:G[^\x1b]*)?\x1b?"
    rb")$"
)


class _TerminalInputClassifier:
    """Classify stdin chunks into `'clean'` (complete replies), `'pending'` (partial reply), or `'user'`."""

    def __init__(self):
        self._buf = bytearray()

    def classify(self, chunk):
        if not chunk:
            return "pending" if self._buf else "clean"
        self._buf.extend(chunk)
        while self._buf:
            data = bytes(self._buf)
            match = _TERM_REPORT_TOKEN_RE.match(data)
            if match:
                del self._buf[: match.end()]
                continue
            if len(data) <= 512 and _TERM_REPORT_INCOMPLETE_RE.match(data):
                return "pending"
            self._buf.clear()
            return "user"
        return "clean"


def _is_agy_log_ready(content):
    return (
        all(marker in content for marker in AGY_READY_MARKERS)
        and content.count(AGY_REFRESH_START_MARKER)
        <= content.count(AGY_REFRESH_DONE_MARKER)
    )


def _start_agy_ready_watcher(
    proc,
    sid,
    log_path,
    clean_prompt,
    inject_fn,
    *,
    settle,
    ready_timeout,
    sleep,
    monotonic,
    should_abort=None,
    require_ready=False,
):
    """Start daemon thread watching `agy --log-file` and injecting `clean_prompt` once ready."""

    def _read_log():
        try:
            return log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _aborted():
        return proc.poll() is not None or (should_abort is not None and should_abort())

    def _inject_when_ready():
        started = monotonic()
        saw_ready = False
        while monotonic() - started < ready_timeout and not _aborted():
            content = _read_log()
            if AGY_USER_INPUT_MARKER in content:
                return
            if all(marker in content for marker in AGY_READY_MARKERS):
                saw_ready = True
                break
            sleep(min(0.25 if should_abort is None else 0.05, max(0.01, ready_timeout - (monotonic() - started))))
        if _aborted():
            return
        if AGY_USER_INPUT_MARKER in _read_log():
            return
        if require_ready and not saw_ready:
            return
        if saw_ready:
            # Wait briefly for any follow-up Mendel refresh (e.g., AICode routing
            # switch firing ~50–150ms after the first refresh) to start and complete.
            quiet_end = monotonic() + 0.35
            while monotonic() < quiet_end and not _aborted():
                content = _read_log()
                if AGY_USER_INPUT_MARKER in content:
                    return
                if content.count(AGY_REFRESH_START_MARKER) > content.count(
                    AGY_REFRESH_DONE_MARKER
                ):
                    break
                sleep(min(0.05, max(0.01, quiet_end - monotonic())))
            while monotonic() - started < ready_timeout and not _aborted():
                content = _read_log()
                if AGY_USER_INPUT_MARKER in content:
                    return
                if content.count(AGY_REFRESH_START_MARKER) <= content.count(
                    AGY_REFRESH_DONE_MARKER
                ):
                    break
                sleep(min(0.25 if should_abort is None else 0.05, max(0.01, ready_timeout - (monotonic() - started))))
        content = _read_log()
        if _aborted() or AGY_USER_INPUT_MARKER in content:
            return
        if require_ready and not _is_agy_log_ready(content):
            return
        if saw_ready and settle > 0:
            settle_end = monotonic() + settle
            while monotonic() < settle_end and not _aborted():
                if AGY_USER_INPUT_MARKER in _read_log():
                    return
                sleep(min(0.05, max(0.01, settle_end - monotonic())))
        content = _read_log()
        if _aborted() or AGY_USER_INPUT_MARKER in content:
            return
        if require_ready and not _is_agy_log_ready(content):
            return
        ok, _, _ = inject_fn(clean_prompt)
        if ok and not _aborted():
            if should_abort is None and not require_ready:
                sleep(0.3)
                if proc.poll() is None and AGY_USER_INPUT_MARKER not in _read_log():
                    inject_fn("\r")
            else:
                cr_end = monotonic() + 0.3
                while monotonic() < cr_end and not _aborted():
                    if AGY_USER_INPUT_MARKER in _read_log():
                        return
                    sleep(min(0.05, max(0.01, cr_end - monotonic())))
                final_content = _read_log()
                if (
                    not _aborted()
                    and AGY_USER_INPUT_MARKER not in final_content
                    and (not require_ready or _is_agy_log_ready(final_content))
                ):
                    inject_fn("\r")

    watcher = threading.Thread(
        target=_inject_when_ready,
        name=f"nt-agy-inject-{sid[:8]}",
        daemon=True,
    )
    watcher.start()
    return watcher


def _run_posix_pty_delayed_resume(
    cmd,
    sid,
    log_path,
    clean_prompt,
    *,
    settle,
    ready_timeout,
    sleep,
    monotonic,
    stdin_fd,
    stdout_fd,
):
    """Run `agy` inside a POSIX PTY (`pty.fork()`) and inject `clean_prompt` once ready."""
    import pty
    import select
    import termios
    import tty

    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    old_tty = None
    raw_enabled = False
    old_winch = None
    installed_winch = False
    master_fd = None
    watcher = None
    child = None
    closed = [False]
    user_took_over = [False]
    partial_reply = [False]
    winch_pending = [False]
    inject_queue = deque()
    inject_lock = threading.Lock()

    try:
        try:
            old_tty = termios.tcgetattr(stdin_fd)
        except (termios.error, OSError):
            old_tty = None

        pid, master_fd = pty.fork()
        if pid == 0:
            try:
                os.close(wake_r)
                os.close(wake_w)
            except OSError:
                pass
            try:
                os.execvp(cmd[0], cmd)
            except OSError as exc:
                try:
                    os.write(2, f"native-team resume-launch: {exc}\n".encode("utf-8", errors="replace"))
                except OSError:
                    pass
                os._exit(127)

        child = _PtyChildHandle(pid)
        _sync_pty_winsize(stdout_fd, stdin_fd, master_fd)
        os.set_blocking(master_fd, False)

        if old_tty is not None:
            tty.setraw(stdin_fd, termios.TCSANOW)
            raw_enabled = True

        if (
            hasattr(signal, "SIGWINCH")
            and threading.current_thread() is threading.main_thread()
        ):

            def _on_winch(_signum, _frame):
                winch_pending[0] = True
                try:
                    os.write(wake_w, b"W")
                except OSError:
                    pass

            old_winch = signal.getsignal(signal.SIGWINCH)
            signal.signal(signal.SIGWINCH, _on_winch)
            installed_winch = True

        def _should_abort():
            with inject_lock:
                return closed[0] or user_took_over[0]

        def _pty_inject(text_str):
            if not text_str:
                return (True, 0, 0)
            data = text_str.encode("utf-8")
            with inject_lock:
                if closed[0] or user_took_over[0] or partial_reply[0]:
                    # Ambiguous/unresolved partial escape sequence at send time -> cancel safely.
                    if partial_reply[0]:
                        user_took_over[0] = True
                        inject_queue.clear()
                    return (False, 0, 0)
                inject_queue.append(data)
            try:
                os.write(wake_w, b"I")
            except OSError:
                return (False, 0, 0)
            return (True, 0, len(data))

        if clean_prompt:
            watcher = _start_agy_ready_watcher(
                child,
                sid,
                log_path,
                clean_prompt,
                _pty_inject,
                settle=settle,
                ready_timeout=ready_timeout,
                sleep=sleep,
                monotonic=monotonic,
                should_abort=_should_abort,
                require_ready=True,
            )

        user_pending = bytearray()
        auto_pending = bytearray()
        classifier = _TerminalInputClassifier()
        watch_stdin = True
        while True:
            rlist = [master_fd, wake_r]
            if watch_stdin:
                rlist.append(stdin_fd)
            wlist = [master_fd] if (user_pending or auto_pending) else []
            try:
                readable, writable, _ = select.select(rlist, wlist, [], 0.2)
            except (InterruptedError, KeyboardInterrupt):
                continue
            except (OSError, ValueError):
                break

            # Process real stdin FIRST so user keystrokes or unresolved escape prefixes
            # preempt and cancel any queued auto input without delaying forwarded stdin.
            if watch_stdin and stdin_fd in readable:
                try:
                    data = os.read(stdin_fd, 4096)
                except BlockingIOError:
                    data = None
                except OSError:
                    watch_stdin = False
                    data = b""
                if data == b"":
                    watch_stdin = False
                elif data:
                    user_pending.extend(data)
                    kind = classifier.classify(data)
                    if kind == "user":
                        with inject_lock:
                            user_took_over[0] = True
                            partial_reply[0] = False
                            inject_queue.clear()
                        auto_pending.clear()
                    elif kind == "pending":
                        with inject_lock:
                            partial_reply[0] = True
                            if auto_pending or inject_queue:
                                # Block/cancel any already-queued auto input (including CR)
                                # so it can never splice into or submit a partial sequence.
                                user_took_over[0] = True
                                inject_queue.clear()
                        if auto_pending:
                            auto_pending.clear()
                    else:
                        with inject_lock:
                            partial_reply[0] = False

            if wake_r in readable:
                while True:
                    try:
                        if not os.read(wake_r, 256):
                            break
                    except BlockingIOError:
                        break
                    except OSError:
                        break
                if winch_pending[0]:
                    winch_pending[0] = False
                    _sync_pty_winsize(stdout_fd, stdin_fd, master_fd)
                with inject_lock:
                    if user_took_over[0] or partial_reply[0]:
                        if partial_reply[0] and inject_queue:
                            user_took_over[0] = True
                        inject_queue.clear()
                        auto_pending.clear()
                    else:
                        while inject_queue:
                            auto_pending.extend(inject_queue.popleft())

            if master_fd in writable:
                if user_pending:
                    try:
                        wrote = os.write(master_fd, bytes(user_pending[:256]))
                        if wrote > 0:
                            del user_pending[:wrote]
                    except BlockingIOError:
                        pass
                    except OSError:
                        user_pending.clear()
                elif auto_pending:
                    with inject_lock:
                        aborted = user_took_over[0] or partial_reply[0]
                        if partial_reply[0]:
                            user_took_over[0] = True
                            inject_queue.clear()
                    if aborted:
                        auto_pending.clear()
                    else:
                        try:
                            wrote = os.write(master_fd, bytes(auto_pending[:256]))
                            if wrote > 0:
                                del auto_pending[:wrote]
                        except BlockingIOError:
                            pass
                        except OSError:
                            auto_pending.clear()

            if master_fd in readable:
                try:
                    data = os.read(master_fd, 4096)
                except BlockingIOError:
                    data = None
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break
                    break
                if data == b"":
                    break
                if data:
                    _write_all_fd(stdout_fd, data)

            if child.poll() is not None:
                # Drain any trailing buffered bytes from the child, then exit even if
                # a detached grandchild (such as a daemon wait) inherited the slave fd.
                while True:
                    try:
                        rem_r, _, _ = select.select([master_fd], [], [], 0.05)
                    except (InterruptedError, OSError, ValueError):
                        break
                    if master_fd not in rem_r:
                        break
                    try:
                        tail = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not tail:
                        break
                    _write_all_fd(stdout_fd, tail)
                break
    finally:
        with inject_lock:
            closed[0] = True
            inject_queue.clear()
        if installed_winch:
            try:
                signal.signal(signal.SIGWINCH, old_winch)
            except (OSError, ValueError):
                pass
        if raw_enabled and old_tty is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSANOW, old_tty)
            except (termios.error, OSError):
                pass
        if watcher is not None:
            watcher.join(timeout=1.0)
        for fd in (master_fd, wake_r, wake_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    return child.wait() if child is not None else 1


def _resolve_posix_pty_fds(pty_fds):
    if pty_fds is not None:
        return pty_fds
    try:
        in_fd = sys.stdin.fileno()
        out_fd = sys.stdout.fileno()
    except (AttributeError, io.UnsupportedOperation, ValueError, OSError):
        return None
    if os.isatty(in_fd) and os.isatty(out_fd):
        return (in_fd, out_fd)
    return None


def run_agy_delayed_resume(
    agy_bin,
    session_id,
    prompt="",
    *,
    model=None,
    effort=None,
    stagger=0.0,
    settle=AGY_READY_SETTLE_SECONDS,
    ready_timeout=AGY_READY_TIMEOUT_SECONDS,
    extra_args=None,
    popen=subprocess.Popen,
    writer=None,
    sleep=time.sleep,
    monotonic=time.monotonic,
    temp_dir=None,
    out=None,
    pty_fds=None,
):
    """Launch `agy --resume <session_id>` without `-i` and inject `prompt` after experiments load.

    Upstream `agy --resume -i` fires HandleUserInput ~0.2s after launch with a hardcoded 3s
    timeout on Mendel experiments refresh; on connections >3s, lazy MCP (`call_mcp_tool`) and
    sandbox flags (`BypassSandbox`) fail to attach. Watching `--log-file` until experiments
    refresh and then injecting into the real console (`CONIN$` on Windows, `pty.fork()` PTY on
    Linux/macOS) preserves native TUI behavior while ensuring MCP and sandbox tools are ready.
    """
    sid = valid_session_id(session_id)
    if not sid:
        raise TeamError("Invalid agy session ID for resume-launch")
    clean_model = valid_model_name(model or "")
    if model and str(model).strip() and not clean_model:
        raise TeamError("Invalid model name for resume-launch")
    clean_effort = valid_effort_level(effort or "")
    if effort and str(effort).strip() and not clean_effort:
        raise TeamError("Invalid reasoning effort for resume-launch")
    stagger = max(0.0, float(stagger or 0.0))
    settle = max(
        0.0, float(settle if settle is not None else AGY_READY_SETTLE_SECONDS)
    )
    ready_timeout = max(
        0.5,
        float(
            ready_timeout
            if ready_timeout is not None
            else AGY_READY_TIMEOUT_SECONDS
        ),
    )
    out = sys.stdout if out is None else out
    clean_prompt = " ".join((prompt or "").splitlines()).strip()

    if stagger > 0:
        out.write(
            f"[Native Team] 错峰等待 {stagger:g}s 后拉起 agy 会话 {sid[:8]}…\n"
        )
        out.flush()
        sleep(stagger)

    model_flags = []
    if clean_model:
        model_flags.extend(["--model", clean_model])
    if clean_effort:
        model_flags.extend(["--effort", clean_effort])

    if writer is None and os.name != "nt":
        resolved_pty = (
            _resolve_posix_pty_fds(pty_fds) if popen is subprocess.Popen else None
        )
        if resolved_pty is None:
            fallback_cmd = [str(agy_bin), "--resume", sid, *model_flags]
            if extra_args:
                fallback_cmd.extend(extra_args)
            if clean_prompt:
                fallback_cmd.extend(["-i", clean_prompt])
            proc = popen(fallback_cmd)
            while True:
                try:
                    return proc.wait()
                except KeyboardInterrupt:
                    continue

        tmp = tempfile.NamedTemporaryFile(
            prefix="nt-agy-resume-",
            suffix=".log",
            dir=temp_dir,
            delete=False,
        )
        log_path = Path(tmp.name)
        tmp.close()
        cmd = [str(agy_bin), "--resume", sid, *model_flags, "--log-file", str(log_path)]
        if extra_args:
            cmd.extend(extra_args)
        try:
            return _run_posix_pty_delayed_resume(
                cmd,
                sid,
                log_path,
                clean_prompt,
                settle=settle,
                ready_timeout=ready_timeout,
                sleep=sleep,
                monotonic=monotonic,
                stdin_fd=resolved_pty[0],
                stdout_fd=resolved_pty[1],
            )
        finally:
            try:
                log_path.unlink(missing_ok=True)
            except OSError:
                pass

    inject_fn = win_write_console_input if writer is None else writer
    tmp = tempfile.NamedTemporaryFile(
        prefix="nt-agy-resume-",
        suffix=".log",
        dir=temp_dir,
        delete=False,
    )
    log_path = Path(tmp.name)
    tmp.close()

    cmd = [str(agy_bin), "--resume", sid, *model_flags, "--log-file", str(log_path)]
    if extra_args:
        cmd.extend(extra_args)

    watcher = None
    try:
        proc = popen(cmd)
        if clean_prompt:
            watcher = _start_agy_ready_watcher(
                proc,
                sid,
                log_path,
                clean_prompt,
                inject_fn,
                settle=settle,
                ready_timeout=ready_timeout,
                sleep=sleep,
                monotonic=monotonic,
            )

        while True:
            try:
                return proc.wait()
            except KeyboardInterrupt:
                continue
    finally:
        if watcher is not None:
            watcher.join(timeout=1.0)
        try:
            log_path.unlink(missing_ok=True)
        except OSError:
            pass


def _format_model_tag(model, effort=""):
    if not model:
        return f"effort={effort}" if effort else ""
    if effort and effort.lower() not in model.lower():
        return f"{model} ({effort})"
    return model


def build_member_launch_plan(
    member,
    team_name,
    *,
    team_id=None,
    window_mode="team",
    codex_mode="auto",
    codex_desktop=None,
    windows=None,
    platform=None,
    posix_terminal=None,
    bins=None,
    wt_bin=None,
    stagger_seconds=0.0,
    python_bin=None,
    inherit_model=True,
    model_override=None,
    effort_override=None,
):
    """Construct CLI argv, terminal launcher argv, and copyable command for one member."""
    if window_mode not in WINDOW_MODES:
        raise TeamError(f"Unsupported window mode: {window_mode}")
    if codex_mode not in CODEX_MODES:
        raise TeamError(f"Unsupported codex mode: {codex_mode}")
    if platform is None:
        if windows is True:
            plat = "win32"
        elif windows is False:
            plat = "linux" if sys.platform == "win32" else sys.platform
        else:
            plat = sys.platform
    else:
        plat = platform
    windows = (plat == "win32") if windows is None else bool(windows)
    provider = member["provider"]
    alias = member["alias"]
    project = member["project"]
    checkout = member.get("checkout") or project
    session_id = member.get("session_id")
    binary = (bins or {}).get(provider) or find_provider_binary(provider)
    prompt = reconnect_prompt(provider, project, alias, windows=windows)
    target_window = wt_window_target(
        team_name, team_id=team_id, project=project, window_mode=window_mode
    )
    wt_window = target_window if windows else None
    deep_link = None

    has_model_override = bool(model_override and str(model_override).strip())
    if has_model_override:
        effective_model = valid_model_name(model_override)
        if not effective_model:
            raise TeamError(f"Invalid --model value: {model_override}")
        model_source = "override"
    elif inherit_model:
        effective_model = valid_model_name(member.get("model") or "")
        model_source = (
            (member.get("model_source") or "inherited") if effective_model else None
        )
    else:
        effective_model = ""
        model_source = None

    has_effort_override = bool(effort_override and str(effort_override).strip())
    if has_effort_override:
        effective_effort = valid_effort_level(effort_override)
        if not effective_effort:
            raise TeamError(f"Invalid --effort value: {effort_override}")
    elif inherit_model and not has_model_override:
        effective_effort = valid_effort_level(member.get("effort") or "")
    else:
        effective_effort = ""

    desktop_info = (
        member.get("codex_desktop") if codex_desktop is None else codex_desktop
    )
    desktop_installed = bool((desktop_info or {}).get("installed"))
    use_codex_desktop = provider == "codex" and (
        codex_mode == "desktop" or (codex_mode == "auto" and desktop_installed)
    )

    if provider == "agy":
        cli_argv = [binary, "--resume", session_id] if session_id else [binary]
        if effective_model:
            cli_argv.extend(["--model", effective_model])
        if effective_effort:
            cli_argv.extend(["--effort", effective_effort])
        if session_id:
            cli_argv.extend(["-i", prompt])
    elif provider == "codex":
        cli_argv = [binary, "resume"]
        if effective_model:
            cli_argv.extend(["-m", effective_model])
        if effective_effort:
            cli_argv.extend(["-c", f"model_reasoning_effort={effective_effort}"])
        if session_id:
            cli_argv.extend([session_id, prompt])
    elif provider == "claude":
        cli_argv = [binary, "--resume"]
        if session_id:
            cli_argv.append(session_id)
        if effective_model:
            cli_argv.extend(["--model", effective_model])
        if effective_effort:
            cli_argv.extend(["--effort", effective_effort])
        if session_id:
            cli_argv.append(prompt)
    else:
        raise TeamError(f"Unsupported provider: {provider}")

    use_delayed_agy = provider == "agy" and bool(session_id)
    stagger_val = (
        max(0.0, float(stagger_seconds or 0.0)) if use_delayed_agy else 0.0
    )
    if use_delayed_agy:
        exec_argv = [
            str(python_bin or sys.executable),
            "-m",
            "native_team",
            "resume-launch",
            "--agy",
            str(binary),
            "--session",
            str(session_id),
            "--prompt",
            prompt,
        ]
        if effective_model:
            exec_argv.extend(["--model", effective_model])
        if effective_effort:
            exec_argv.extend(["--effort", effective_effort])
        if stagger_val > 0:
            exec_argv.extend(["--stagger", f"{stagger_val:g}"])
    else:
        exec_argv = cli_argv

    tab_title = f"{team_name} · {alias}"
    model_tag = _format_model_tag(effective_model, effective_effort)
    banner = [
        f"[Native Team Resume] {team_name} / {alias} [{provider}]"
        + (f" · session {session_id}" if session_id else " · UUID 未关联（请在 CLI 内选择原会话后粘贴下方重连指令）")
        + (f" · model {model_tag}" if model_tag else ""),
    ]
    if use_delayed_agy:
        banner.append("等待 agy 登录与 MCP/实验配置就绪后将自动注入重连指令，请勿急于手动输入。")
    if not session_id:
        banner.append(f"重连指令: {prompt}")

    if use_codex_desktop:
        encoded = None
        wt_window = None
        if session_id and STRICT_UUID_RE.fullmatch(session_id):
            deep_link = f"codex://threads/{session_id}"
            launcher = "codex_desktop"
            opener = "open" if plat == "darwin" else "xdg-open"
            launch_argv = [deep_link] if windows else [opener, deep_link]
            copyable = (
                f"Start-Process {_ps_single_quote(deep_link)}"
                if windows
                else f"{opener} {shlex.quote(deep_link)}"
            )
        else:
            launcher = "codex_app"
            launch_argv = [binary, "app", checkout]
            copyable = (
                f"& {_ps_single_quote(binary)} app {_ps_single_quote(checkout)}"
                if windows
                else shlex.join([binary, "app", checkout])
            )
    elif windows:
        encoded = powershell_encoded_command(checkout, tab_title, banner, exec_argv)
        ps_argv = [
            "powershell.exe",
            "-NoLogo",
            "-NoExit",
            "-EncodedCommand",
            encoded,
        ]
        resolved_wt = find_wt_binary() if wt_bin is None else wt_bin
        if resolved_wt:
            launcher = "wt"
            launch_argv = [
                resolved_wt,
                "-w",
                wt_window,
                "new-tab",
                "--title",
                tab_title.replace(";", r"\;"),
                "-d",
                str(checkout).replace(";", r"\;"),
                *ps_argv,
            ]
        else:
            launcher = "powershell"
            launch_argv = ps_argv
            wt_window = None
        copyable = (
            f"Set-Location -LiteralPath {_ps_single_quote(checkout)}; & "
            + " ".join(_ps_single_quote(part) for part in exec_argv)
        )
    else:
        encoded = None
        copyable = f"cd {shlex.quote(checkout)} && {shlex.join(exec_argv)}"
        term = (
            detect_posix_terminal(platform=plat)
            if posix_terminal is None
            else dict(posix_terminal)
        )
        t_launcher = term.get("launcher") or "shell"
        t_bin = term.get("binary")
        if t_launcher == "iterm2" and t_bin:
            launcher = "iterm2"
            wt_window = target_window
            inner = posix_shell_script(checkout, tab_title, banner, exec_argv, stay_open=False)
            cmd_text = f"/bin/sh -c {shlex.quote(inner)}"
            win_arg = "current" if window_mode == "current" else "team"
            launch_argv = [t_bin, "-", win_arg, tab_title, cmd_text]
        elif t_launcher == "macos_terminal" and t_bin:
            launcher = "macos_terminal"
            wt_window = None
            inner = posix_shell_script(checkout, tab_title, banner, exec_argv, stay_open=False)
            cmd_text = f"/bin/sh -c {shlex.quote(inner)}"
            launch_argv = [t_bin, "-", tab_title, cmd_text]
        elif t_launcher == "gnome_terminal" and t_bin:
            launcher = "gnome_terminal"
            wt_window = target_window
            script = posix_shell_script(checkout, tab_title, banner, exec_argv, stay_open=True)
            if window_mode == "current":
                launch_argv = [
                    t_bin,
                    "--tab",
                    "--title",
                    tab_title,
                    "--working-directory",
                    checkout,
                    "--",
                    "/bin/sh",
                    "-c",
                    script,
                ]
            else:
                launch_argv = [
                    t_bin,
                    "--window",
                    f"--role={wt_window}",
                    "--title",
                    tab_title,
                    "--working-directory",
                    checkout,
                    "--",
                    "/bin/sh",
                    "-c",
                    script,
                ]
        elif t_launcher == "tmux" and t_bin:
            launcher = "tmux"
            wt_window = None
            script = posix_shell_script(checkout, tab_title, banner, exec_argv, stay_open=True)
            launch_argv = [
                t_bin,
                "new-window",
                "-n",
                alias,
                "-c",
                checkout,
                "--",
                "/bin/sh",
                "-c",
                script,
            ]
        elif t_launcher == "tmux_session" and t_bin:
            launcher = "tmux_session"
            wt_window = (
                wt_window_target(
                    team_name, team_id=team_id, project=project, window_mode="team"
                )
                if window_mode == "team"
                else "nt-resume"
            )
            script = posix_shell_script(checkout, tab_title, banner, exec_argv, stay_open=True)
            launch_argv = [
                t_bin,
                "new-session",
                "-d",
                "-s",
                wt_window,
                "-n",
                alias,
                "-c",
                checkout,
                "--",
                "/bin/sh",
                "-c",
                script,
            ]
        else:
            launcher = "shell"
            wt_window = None
            launch_argv = exec_argv

    checkout_missing = (
        launcher != "codex_desktop"
        and (not checkout or not Path(checkout).is_dir())
    )
    plan = {
        "member_id": member["member_id"],
        "alias": alias,
        "provider": provider,
        "team_name": team_name,
        "team_id": team_id,
        "project": project,
        "checkout": checkout,
        "checkout_missing": checkout_missing,
        "session_id": session_id,
        "session_source": member.get("session_source"),
        "model": effective_model,
        "effort": effective_effort,
        "model_source": model_source,
        "prompt": prompt,
        "cli_argv": cli_argv,
        "exec_argv": exec_argv,
        "stagger_seconds": stagger_val,
        "launcher": launcher,
        "launch_argv": launch_argv,
        "wt_window": wt_window,
        "deep_link": deep_link,
        "encoded_command": encoded,
        "copyable": copyable,
    }
    if checkout_missing:
        plan["error"] = f"Missing checkout directory: {checkout or '(empty)'}"
    return plan


def build_launch_plans(
    team_member_pairs,
    *,
    window_mode="team",
    codex_mode="auto",
    codex_desktop=None,
    windows=None,
    platform=None,
    posix_terminal=None,
    bins=None,
    wt_bin=None,
    stagger_step=AGY_STAGGER_SECONDS,
    python_bin=None,
    inherit_model=True,
    model_override=None,
    effort_override=None,
):
    """Build launch plans for a batch of `(team_dict, member_dict)` pairs with AGY stagger."""
    if platform is None:
        if windows is True:
            plat = "win32"
        elif windows is False:
            plat = "linux" if sys.platform == "win32" else sys.platform
        else:
            plat = sys.platform
    else:
        plat = platform
    use_windows = (plat == "win32") if windows is None else bool(windows)
    resolved_posix = (
        None
        if use_windows
        else (detect_posix_terminal(platform=plat) if posix_terminal is None else dict(posix_terminal))
    )
    agy_idx = 0
    plans = []
    for team, member in team_member_pairs:
        if not client_capabilities(member.get("provider"))["resume"]:
            # Mixed batches stay usable: the others still launch.
            continue
        stagger = 0.0
        if member.get("provider") == "agy" and member.get("session_id"):
            stagger = round(agy_idx * float(stagger_step), 3)
            agy_idx += 1
        plans.append(
            build_member_launch_plan(
                member,
                team["name"],
                team_id=team["id"],
                window_mode=window_mode,
                codex_mode=codex_mode,
                codex_desktop=codex_desktop,
                windows=use_windows,
                platform=plat,
                posix_terminal=resolved_posix,
                bins=bins,
                wt_bin=wt_bin,
                stagger_seconds=stagger,
                python_bin=python_bin,
                inherit_model=inherit_model,
                model_override=model_override,
                effort_override=effort_override,
            )
        )
    return plans


def ensure_monitor_running(state, *, codex_bin=None, dry_run=False, popen=subprocess.Popen):
    """Ensure background `native-team monitor` is running without locking `native-team.exe`."""
    state_dir = Path(state).expanduser().resolve()
    current = monitor_summary(state_dir)
    if current.get("running"):
        return {"already_running": True, "started": False, "command": None}
    resolved_codex = codex_bin or find_codex_binary()
    cmd = [sys.executable, "-m", "native_team", "--state", str(state_dir), "monitor"]
    if resolved_codex:
        cmd.extend(["--codex", str(resolved_codex)])
    if dry_run:
        return {"already_running": False, "started": False, "dry_run": True, "command": cmd}
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": str(state_dir),
    }
    if os.name == "nt":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    popen(cmd, **kwargs)
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        if monitor_summary(state_dir).get("running"):
            return {"already_running": False, "started": True, "running": True, "command": cmd}
        time.sleep(0.1)
    return {"already_running": False, "started": True, "running": False, "command": cmd}


def _missing_checkout_error(plan):
    if plan.get("launcher") == "codex_desktop":
        return None
    checkout = plan.get("checkout") or ""
    if not checkout or not Path(checkout).is_dir():
        return f"Missing checkout directory: {checkout or '(empty)'}"
    return None


def execute_launch_plans(
    plans,
    *,
    dry_run=False,
    in_place=False,
    popen=subprocess.Popen,
    run=subprocess.run,
    open_url=None,
):
    """Spawn or print each member's launch plan, batching per-team windows/tabs atomically."""
    results = []
    if dry_run:
        for plan in plans:
            err = _missing_checkout_error(plan)
            if err:
                results.append(
                    {**plan, "launched": False, "mode": "missing_checkout", "error": err}
                )
            else:
                results.append({**plan, "launched": False, "mode": "dry_run"})
        return results

    if in_place and len(plans) == 1 and plans[0]["launcher"] not in {"codex_desktop", "codex_app"}:
        plan = plans[0]
        err = _missing_checkout_error(plan)
        if err:
            return [{**plan, "launched": False, "mode": "missing_checkout", "error": err}]
        cwd = plan["checkout"]
        completed = run(plan.get("exec_argv") or plan["cli_argv"], cwd=cwd, check=False)
        results.append(
            {
                **plan,
                "launched": True,
                "mode": "in_place",
                "returncode": completed.returncode,
            }
        )
        return results

    if open_url is None and hasattr(os, "startfile"):
        open_url = os.startfile

    # Pre-group batchable terminal plans by team window so all tabs of one team open together.
    # Plans with missing checkout directories fail closed and never enter any launcher batch.
    wt_groups = {}
    iterm2_groups = {}
    mac_term_groups = {}
    gt_groups = {}
    for plan in plans:
        if _missing_checkout_error(plan):
            continue
        if plan["launcher"] == "wt" and len(plan["launch_argv"]) >= 4:
            gkey = (plan["launch_argv"][0], plan["launch_argv"][2])
            wt_groups.setdefault(gkey, []).append(plan)
        elif plan["launcher"] == "iterm2" and len(plan["launch_argv"]) >= 5:
            gkey = (plan["launch_argv"][0], plan.get("wt_window") or plan["launch_argv"][2])
            iterm2_groups.setdefault(gkey, []).append(plan)
        elif plan["launcher"] == "macos_terminal" and len(plan["launch_argv"]) >= 4:
            gkey = plan["launch_argv"][0]
            mac_term_groups.setdefault(gkey, []).append(plan)
        elif (
            plan["launcher"] == "gnome_terminal"
            and plan.get("wt_window")
            and plan["wt_window"] != "0"
        ):
            gkey = (plan["launch_argv"][0], plan["wt_window"])
            gt_groups.setdefault(gkey, []).append(plan)
    launched_wt_groups = set()
    iterm2_status = {}
    mac_term_status = {}
    gt_group_results = {}
    tmux_session_exists = {}
    tmux_session_error = {}

    for plan in plans:
        err = _missing_checkout_error(plan)
        if err:
            results.append(
                {**plan, "launched": False, "mode": "missing_checkout", "error": err}
            )
            continue
        launcher = plan["launcher"]
        cwd = plan["checkout"] if Path(plan["checkout"]).is_dir() else None
        if launcher == "wt":
            gkey = (plan["launch_argv"][0], plan["launch_argv"][2])
            if gkey not in launched_wt_groups:
                launched_wt_groups.add(gkey)
                group = wt_groups[gkey]
                combined = [gkey[0], "-w", gkey[1]]
                for g_idx, g_plan in enumerate(group):
                    if g_idx > 0:
                        combined.append(";")
                    combined.extend(g_plan["launch_argv"][3:])
                first_cwd = (
                    group[0]["checkout"] if Path(group[0]["checkout"]).is_dir() else None
                )
                popen(combined, cwd=first_cwd)
            results.append({**plan, "launched": True, "mode": "wt_tab"})
        elif launcher == "iterm2":
            gkey = (plan["launch_argv"][0], plan.get("wt_window") or plan["launch_argv"][2])
            if gkey not in iterm2_status:
                group = iterm2_groups[gkey]
                win_arg = group[0]["launch_argv"][2]
                combined = [gkey[0], "-", win_arg]
                for g_plan in group:
                    combined.extend(g_plan["launch_argv"][3:])
                try:
                    completed = run(
                        combined,
                        input=iterm2_applescript(),
                        text=True,
                        encoding="utf-8",
                        capture_output=True,
                        check=False,
                    )
                    rc = getattr(completed, "returncode", 0)
                    if rc == 0:
                        iterm2_status[gkey] = (True, "")
                    else:
                        err = (
                            getattr(completed, "stderr", "")
                            or getattr(completed, "stdout", "")
                            or f"osascript exited with code {rc}"
                        ).strip()
                        iterm2_status[gkey] = (False, err)
                except OSError as exc:
                    iterm2_status[gkey] = (False, str(exc))
            ok, err = iterm2_status[gkey]
            if ok:
                results.append({**plan, "launched": True, "mode": "iterm2_tab"})
            else:
                results.append(
                    {**plan, "launched": False, "mode": "manual_command", "error": err}
                )
        elif launcher == "macos_terminal":
            gkey = plan["launch_argv"][0]
            if gkey not in mac_term_status:
                group = mac_term_groups[gkey]
                combined = [gkey, "-"]
                for g_plan in group:
                    combined.extend(g_plan["launch_argv"][2:])
                try:
                    completed = run(
                        combined,
                        input=macos_terminal_applescript(),
                        text=True,
                        encoding="utf-8",
                        capture_output=True,
                        check=False,
                    )
                    rc = getattr(completed, "returncode", 0)
                    if rc == 0:
                        mac_term_status[gkey] = (True, "")
                    else:
                        err = (
                            getattr(completed, "stderr", "")
                            or getattr(completed, "stdout", "")
                            or f"osascript exited with code {rc}"
                        ).strip()
                        mac_term_status[gkey] = (False, err)
                except OSError as exc:
                    mac_term_status[gkey] = (False, str(exc))
            ok, err = mac_term_status[gkey]
            if ok:
                results.append({**plan, "launched": True, "mode": "macos_terminal_window"})
            else:
                results.append(
                    {**plan, "launched": False, "mode": "manual_command", "error": err}
                )
        elif launcher == "gnome_terminal":
            wt_win = plan.get("wt_window")
            if wt_win and wt_win != "0":
                gkey = (plan["launch_argv"][0], wt_win)
                if id(plan) not in gt_group_results:
                    opened_win = False
                    for g_plan in gt_groups[gkey]:
                        g_cwd = (
                            g_plan["checkout"]
                            if Path(g_plan["checkout"]).is_dir()
                            else None
                        )
                        cmd = list(g_plan["launch_argv"])
                        if opened_win and len(cmd) >= 4 and cmd[1] == "--window":
                            cmd = [cmd[0], "--tab", *cmd[3:]]
                        try:
                            proc = popen(cmd, cwd=g_cwd)
                            rc = 0
                            if proc is not None and hasattr(proc, "wait"):
                                try:
                                    rc = proc.wait(timeout=3.0)
                                except subprocess.TimeoutExpired:
                                    rc = 0
                            if rc not in (None, 0):
                                gt_group_results[id(g_plan)] = {
                                    **g_plan,
                                    "launched": False,
                                    "mode": "manual_command",
                                    "error": f"gnome-terminal exited with code {rc}",
                                }
                            else:
                                opened_win = True
                                gt_group_results[id(g_plan)] = {
                                    **g_plan,
                                    "launched": True,
                                    "mode": "gnome_terminal_tab",
                                }
                        except OSError as exc:
                            gt_group_results[id(g_plan)] = {
                                **g_plan,
                                "launched": False,
                                "mode": "manual_command",
                                "error": str(exc),
                            }
                results.append(gt_group_results[id(plan)])
            else:
                try:
                    proc = popen(list(plan["launch_argv"]), cwd=cwd)
                    rc = 0
                    if proc is not None and hasattr(proc, "wait"):
                        try:
                            rc = proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            rc = 0
                    if rc not in (None, 0):
                        results.append(
                            {
                                **plan,
                                "launched": False,
                                "mode": "manual_command",
                                "error": f"gnome-terminal exited with code {rc}",
                            }
                        )
                    else:
                        results.append({**plan, "launched": True, "mode": "gnome_terminal_tab"})
                except OSError as exc:
                    results.append(
                        {**plan, "launched": False, "mode": "manual_command", "error": str(exc)}
                    )
        elif launcher == "tmux_session":
            tmux_bin = plan["launch_argv"][0]
            sess = plan.get("wt_window") or "nt-resume"
            gkey = (tmux_bin, sess)
            if gkey not in tmux_session_exists and gkey not in tmux_session_error:
                try:
                    has_res = run(
                        [tmux_bin, "has-session", "-t", sess],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        check=False,
                    )
                    tmux_session_exists[gkey] = getattr(has_res, "returncode", 1) == 0
                except OSError as exc:
                    tmux_session_error[gkey] = str(exc)
            if gkey in tmux_session_error:
                results.append(
                    {
                        **plan,
                        "launched": False,
                        "mode": "manual_command",
                        "error": tmux_session_error[gkey],
                    }
                )
                continue
            if not tmux_session_exists[gkey]:
                cmd = list(plan["launch_argv"])
            else:
                cmd = [
                    tmux_bin,
                    "new-window",
                    "-t",
                    sess,
                    "-n",
                    plan["alias"],
                    "-c",
                    plan["checkout"],
                    "--",
                    "/bin/sh",
                    "-c",
                    plan["launch_argv"][-1],
                ]
            try:
                completed = run(
                    cmd,
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                rc = getattr(completed, "returncode", 0)
                if rc == 0:
                    tmux_session_exists[gkey] = True
                    results.append(
                        {
                            **plan,
                            "launched": True,
                            "mode": "tmux_session",
                            "attach_command": f"tmux attach -t {shlex.quote(sess)}",
                        }
                    )
                else:
                    err = (
                        getattr(completed, "stderr", "")
                        or getattr(completed, "stdout", "")
                        or f"tmux exited with code {rc}"
                    ).strip()
                    results.append(
                        {**plan, "launched": False, "mode": "manual_command", "error": err}
                    )
            except OSError as exc:
                results.append(
                    {**plan, "launched": False, "mode": "manual_command", "error": str(exc)}
                )
        elif launcher == "codex_desktop":
            link = plan.get("deep_link") or plan["launch_argv"][-1]
            # Plans carrying an explicit OS opener (e.g. `['open', url]` on macOS or
            # `['xdg-open', url]` on Linux) dispatch via `popen`; bare-URL Windows plans
            # (`[url]`) dispatch via `open_url` (defaulting to `os.startfile` on Windows).
            use_opener_argv = len(plan["launch_argv"]) > 1
            try:
                if not use_opener_argv and open_url is not None:
                    open_url(link)
                else:
                    popen(plan["launch_argv"], cwd=cwd)
                results.append({**plan, "launched": True, "mode": "codex_desktop"})
            except OSError:
                fallback_cmd = [plan["cli_argv"][0], "app", plan["checkout"]]
                popen(fallback_cmd, cwd=cwd)
                results.append({**plan, "launched": True, "mode": "codex_app"})
        elif launcher == "codex_app":
            popen(plan["launch_argv"], cwd=cwd)
            results.append({**plan, "launched": True, "mode": "codex_app"})
        elif launcher == "powershell":
            flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            popen(plan["launch_argv"], cwd=cwd, creationflags=flags)
            results.append({**plan, "launched": True, "mode": "powershell_window"})
        elif launcher == "tmux":
            try:
                proc = popen(plan["launch_argv"], cwd=cwd)
                rc = 0
                if proc is not None and hasattr(proc, "wait"):
                    try:
                        rc = proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        rc = 0
                if rc not in (None, 0):
                    results.append(
                        {
                            **plan,
                            "launched": False,
                            "mode": "manual_command",
                            "error": f"tmux exited with code {rc}",
                        }
                    )
                else:
                    results.append({**plan, "launched": True, "mode": "tmux_window"})
            except OSError as exc:
                results.append(
                    {**plan, "launched": False, "mode": "manual_command", "error": str(exc)}
                )
        elif len(plans) == 1 and sys.stdin.isatty() and sys.stdout.isatty():
            completed = run(plan.get("exec_argv") or plan["cli_argv"], cwd=cwd, check=False)
            results.append(
                {
                    **plan,
                    "launched": True,
                    "mode": "in_place",
                    "returncode": completed.returncode,
                }
            )
        else:
            results.append({**plan, "launched": False, "mode": "manual_command"})
    return results


def _char_display_width(ch):
    if not ch or unicodedata.combining(ch):
        return 0
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_width(value):
    return sum(_char_display_width(ch) for ch in value)


def _truncate_display(value, max_width):
    if max_width <= 0:
        return ""
    if _display_width(value) <= max_width:
        return value
    if max_width == 1:
        return "…"
    out_chars = []
    used = 0
    for ch in value:
        w = _char_display_width(ch)
        if used + w > max_width - 1:
            break
        out_chars.append(ch)
        used += w
    return "".join(out_chars) + "…"


def _terminal_columns(columns=None):
    if isinstance(columns, int) and columns > 0:
        return columns
    try:
        cols = shutil.get_terminal_size((100, 24)).columns
        return cols if cols > 0 else 100
    except OSError:
        return 100


def _lookup_member_titles(members, *, agy_home=None, codex_home=None, claude_home=None):
    """Best-effort human-UI-only lookup via `session_titles.titles_for_members`; fails closed to `{}`."""
    if not members:
        return {}
    try:
        raw = titles_for_members(
            members,
            agy_home=agy_home,
            codex_home=codex_home,
            claude_home=claude_home,
        )
    except (OSError, ValueError, RuntimeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    cleaned = {}
    for mid, title in raw.items():
        if isinstance(mid, str) and isinstance(title, str):
            val = clean_title(title)
            if val:
                cleaned[mid] = val
    return cleaned


def _duplicate_title_member_ids(members, titles, *, title_budget=None):
    """Return member IDs whose full or truncated visible title collides with another member in the team."""
    full_counts = {}
    shown_counts = {}
    entries = []
    for m in members:
        mid = m["member_id"]
        alias = m["alias"]
        title = titles.get(mid, "")
        primary = title or alias
        shown = _truncate_display(primary, title_budget) if (title_budget and title) else primary
        full_key = title.casefold() if title else ""
        shown_key = shown.casefold()
        if full_key:
            full_counts[full_key] = full_counts.get(full_key, 0) + 1
        shown_counts[shown_key] = shown_counts.get(shown_key, 0) + 1
        entries.append((mid, title, full_key, shown_key))
    dups = set()
    for mid, title, full_key, shown_key in entries:
        if (full_key and full_counts.get(full_key, 0) > 1) or (
            title and shown_counts.get(shown_key, 0) > 1
        ):
            dups.add(mid)
    return dups


def _filter_members(members, titles, query):
    if not query:
        return list(members)
    # Placeholder titles are excluded when reading metadata, not when filtering.
    # A search that doesn't match anything must not select every member.
    needle = " ".join(query.split()).casefold()
    if not needle:
        return []
    matched = []
    for m in members:
        alias = m["alias"]
        title = titles.get(m["member_id"], "")
        if (
            needle in alias.casefold()
            or needle in f"@{alias}".casefold()
            or (title and needle in title.casefold())
        ):
            matched.append(m)
    return matched


def _format_member_display_line(
    member,
    title,
    *,
    duplicate=False,
    columns=100,
    ansi=False,
    prefix="",
    status_plain="",
    status_rendered="",
    session_text="",
    model_part="",
):
    """Render one human-readable member row with title + `@alias`, duplicate disambiguation, and narrow fallback."""
    alias = member["alias"]
    provider = member["provider"]
    alias_tag = f"@{alias}"
    cols = _terminal_columns(columns)

    # Ultra-narrow terminals (<64 cols): fall back to `@alias` so stable addressing never wraps or disappears.
    if cols < 64:
        ident = f"\x1b[1m{alias_tag}\x1b[0m" if ansi else alias_tag
        st = status_rendered or status_plain
        compact = f"{prefix}{ident} [{provider}] {st}".rstrip()
        if not ansi:
            return _truncate_display(compact, max(20, cols - 1))
        return compact

    title_budget = 22 if cols >= 100 else (16 if cols >= 80 else 12)
    shown_title = _truncate_display(title, title_budget) if title else ""
    truncated = bool(title and shown_title != title)
    same_as_alias = bool(title and not truncated and not duplicate and title in (alias, alias_tag))

    if shown_title and not same_as_alias:
        if ansi:
            alias_color = "\x1b[33m" if (duplicate or truncated) else "\x1b[90m"
            dup_note = " \x1b[33m[重名]\x1b[0m" if duplicate else ""
            ident_plain = f"{shown_title} ({alias_tag})" + (" [重名]" if duplicate else "")
            ident_styled = f"\x1b[1m{shown_title}\x1b[0m {alias_color}({alias_tag})\x1b[0m{dup_note}"
        else:
            dup_note = " · 重名" if duplicate else ""
            ident_plain = f"{shown_title} ({alias_tag}{dup_note})"
            ident_styled = ident_plain
    else:
        ident_plain = alias_tag
        ident_styled = f"\x1b[1m{alias_tag}\x1b[0m" if ansi else alias_tag

    st_out = status_rendered if ansi and status_rendered else status_plain
    if cols < 80:
        # Narrow screen (64–79 cols): keep title + @alias + provider + status; append source/session if duplicate or truncated.
        src_hint = f" · {session_text}" if (session_text and (duplicate or truncated)) else ""
        if ansi:
            return f"{prefix}{ident_styled} [{provider}] {st_out}{src_hint}"
        return f"{prefix}{ident_plain} [{provider}]: {st_out}{src_hint}"

    if ansi:
        pad = " " * max(1, 28 - _display_width(ident_plain))
        return (
            f"{prefix}{ident_styled}{pad}[{provider:<6}]  "
            f"{st_out}  ·  {session_text}{model_part}"
        )
    return (
        f"{prefix}{ident_plain} [{provider}]: "
        f"{st_out} · {session_text}{model_part}"
    )


def _status_badge(member):
    st = member["online_state"]
    waits = member.get("inbox_waits")
    if st == "online_waiting":
        return f"在线 · 监听中(wait={waits})"
    if st == "online_active":
        return "在线 · 执行中/未挂wait"
    if st == "offline":
        return "未连接 (待恢复)"
    if st == "unknown":
        return "锁状态未知 (默认不自动拉起)"
    if st == "codex_monitored":
        cdesk = member.get("codex_desktop") or {}
        if cdesk.get("running"):
            return "Codex Desktop 已打开 · monitor 托管"
        if cdesk.get("installed"):
            return "Codex Desktop 可唤起 · monitor 托管"
        return "后台 monitor 托管"
    if st == "codex_unmonitored":
        return "monitor 未运行"
    if st == "manual_only":
        return "手动收件 · 不支持自动恢复"
    return "非活动 (inactive)"


def _session_badge(member):
    sid = member.get("session_id")
    src = member.get("session_source")
    if not sid:
        return "UUID 未关联"
    short = sid[:8] + "…" if len(sid) > 12 else sid
    src_label = {"hmac": "HMAC", "native_id": "已登记", "bound": "本地绑定"}.get(src, src or "")
    return f"{short} [{src_label}]" if src_label else short


def _enable_windows_ansi():
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def _read_key():
    """Read a single normalized key token using stdlib `msvcrt` (Windows) or `termios` (POSIX)."""
    if os.name == "nt":
        import msvcrt

        ch = msvcrt.getwch()
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch == " ":
            return "SPACE"
        if ch == "\x1b":
            return "ESC"
        if ch in ("\x08", "\x7f"):
            return "BACKSPACE"
        if ch in ("\x00", "\xe0"):
            code = msvcrt.getwch()
            return {"H": "UP", "P": "DOWN", "K": "LEFT", "M": "RIGHT"}.get(code, "")
        return ch.lower()

    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        first = os.read(fd, 1)
        if not first:
            return ""
        b0 = first[0]
        if b0 >= 0xC0:
            need = 3 if b0 >= 0xF0 else (2 if b0 >= 0xE0 else 1)
            extra = os.read(fd, need)
            ch = (first + extra).decode("utf-8", errors="replace")
        else:
            ch = first.decode("utf-8", errors="replace")
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch == " ":
            return "SPACE"
        if ch in ("\x7f", "\x08"):
            return "BACKSPACE"
        if ch == "\x1b":
            if select.select([fd], [], [], 0.04)[0]:
                seq = os.read(fd, 2).decode("utf-8", errors="replace")
                if seq == "[A":
                    return "UP"
                if seq == "[B":
                    return "DOWN"
                if seq == "[D":
                    return "LEFT"
                if seq == "[C":
                    return "RIGHT"
                return ""
            return "ESC"
        return ch.lower()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _clear_screen(out):
    out.write("\x1b[2J\x1b[H")
    out.flush()


def _pick_agy_conversation_tui(
    state,
    member,
    all_bound_ids,
    *,
    agy_home=None,
    inherit_model=True,
    read_key=_read_key,
    out=None,
):
    """Level-3 interactive conversation picker for an `agy` member without a resolved UUID."""
    out = sys.stdout if out is None else out
    convs = list_agy_conversations(agy_home=agy_home, limit=30)
    options = [
        {
            "kind": "open_only",
            "label": "[不指定 UUID] 直接在该项目目录打开 agy 交互窗口（可进窗口后 /resume）",
            "id": None,
        }
    ]
    for item in convs:
        cid = item["id"]
        used_by = all_bound_ids.get(cid)
        if used_by and used_by != member["alias"]:
            tag = f" (已关联给 {used_by})"
        else:
            tag = ""
        title = item["title"] or "(untitled)"
        if len(title) > 46:
            title = title[:45] + "…"
        options.append(
            {
                "kind": "bind",
                "id": cid,
                "label": f"{cid[:8]}…  {item['modified']}  {item['size']:>8}  {title}{tag}",
            }
        )

    cursor = 1 if len(options) > 1 else 0
    while True:
        _clear_screen(out)
        out.write(
            f"\x1b[1;36mNative Team · 选择历史会话\x1b[0m › \x1b[1m{member['alias']}\x1b[0m ({member['checkout']})\n"
        )
        out.write("  ↑/↓ 选择 · Enter 绑定并使用该会话 · Esc 取消返回\n\n")
        start = max(0, cursor - 12)
        end = min(len(options), start + 18)
        for idx in range(start, end):
            opt = options[idx]
            prefix = "\x1b[1;32m❯\x1b[0m " if idx == cursor else "  "
            out.write(f"{prefix}{opt['label']}\n")
        out.flush()
        key = read_key()
        if key in ("UP", "k"):
            cursor = (cursor - 1) % len(options)
        elif key in ("DOWN", "j"):
            cursor = (cursor + 1) % len(options)
        elif key in ("ESC", "LEFT", "q"):
            return "cancel"
        elif key == "ENTER":
            chosen = options[cursor]
            if chosen["kind"] == "bind" and chosen["id"]:
                save_session_binding(
                    state,
                    member_id=member["member_id"],
                    project=member["project"],
                    alias=member["alias"],
                    session_id=chosen["id"],
                )
                member["session_id"] = chosen["id"]
                member["session_source"] = "bound"
                if inherit_model and not member.get("model"):
                    tx_model, _ = read_agy_session_model(
                        chosen["id"], agy_home=agy_home
                    )
                    if tx_model:
                        member["model"] = tx_model
                        member["model_source"] = "transcript"
            return "ok"


def run_interactive_tui(
    state,
    *,
    project=None,
    initial_team=None,
    no_services=False,
    dry_run=False,
    in_place=False,
    window_mode="team",
    codex_mode="auto",
    inherit_model=True,
    model_override=None,
    effort_override=None,
    agy_home=None,
    codex_home=None,
    claude_home=None,
    read_key=_read_key,
    out=None,
    columns=None,
):
    """Two-level (`/resume`-style) interactive picker: Team List -> Member Sessions."""
    out = sys.stdout if out is None else out
    _enable_windows_ansi()
    snapshot = inspect_resume(
        state,
        project=project,
        agy_home=agy_home,
        codex_home=codex_home,
        claude_home=claude_home,
        inherit_model=inherit_model,
    )
    teams = snapshot["teams"]
    if not teams:
        out.write("Native Team: 当前范围内尚无已创建的团队。\n")
        out.flush()
        return 0

    team_idx = 0
    pinned_team = False
    if initial_team:
        matched = next(
            (
                i
                for i, t in enumerate(teams)
                if t["name"] == initial_team or t["id"] == initial_team or t["id"].startswith(initial_team)
            ),
            None,
        )
        if matched is None:
            raise TeamError(f"未找到匹配的团队: {initial_team}")
        team_idx = matched
        pinned_team = True

    screen = "members" if pinned_team else "teams"
    member_idx = 0
    selected_ids = None
    auto_monitor = not no_services and not snapshot["monitor"].get("running")
    notice = ""
    search_mode = False
    search_query = ""
    team_titles_cache = {}

    def _get_team_titles(team_obj, *, force=False):
        tid = team_obj["id"]
        if force or tid not in team_titles_cache:
            team_titles_cache[tid] = _lookup_member_titles(
                team_obj["members"],
                agy_home=agy_home,
                codex_home=codex_home,
                claude_home=claude_home,
            )
        return team_titles_cache[tid]

    def _reload_snapshot(*, preserve_team_id=None):
        nonlocal snapshot, teams, team_idx, auto_monitor
        team_titles_cache.clear()
        snapshot = inspect_resume(
            state,
            project=project,
            agy_home=agy_home,
            codex_home=codex_home,
            claude_home=claude_home,
            inherit_model=inherit_model,
        )
        teams = snapshot["teams"]
        if not teams:
            return False
        if preserve_team_id is not None:
            found = next((i for i, t in enumerate(teams) if t["id"] == preserve_team_id), None)
            team_idx = found if found is not None else min(team_idx, len(teams) - 1)
        else:
            team_idx = min(team_idx, len(teams) - 1)
        auto_monitor = not no_services and not snapshot["monitor"].get("running")
        return True

    while True:
        if screen == "teams":
            _clear_screen(out)
            mon_running = snapshot["monitor"].get("running")
            mon_str = "\x1b[32m运行中\x1b[0m" if mon_running else "\x1b[33m未运行 (恢复时将自动启动)\x1b[0m"
            quota_str = "\x1b[32m已启用\x1b[0m" if snapshot["quota_enabled"] else "\x1b[33m未启用\x1b[0m"
            win_str = (
                "按团队专属窗口"
                if window_mode == "team"
                else ("并入当前窗口 (-w 0)" if os.name == "nt" else "并入当前窗口")
            )
            model_policy = (
                f"强制覆盖: {_format_model_tag(model_override, effort_override or '')}"
                if model_override
                else ("继承退出前模型" if inherit_model else "使用 CLI 默认模型")
            )
            out.write("\x1b[1;36mNative Team · Resume (团队与会话快速恢复)\x1b[0m\n")
            out.write(
                f"后台服务: monitor [{mon_str}] · quota [{quota_str}] · "
                f"窗口策略: [{win_str} (w)] · 模型: [{model_policy} (i)]\n"
            )
            out.write("  ↑/↓ 选择团队 · Enter 查看/选择成员 · a 一键恢复全部掉线会话 · r 刷新 · q 退出\n\n")
            for idx, t in enumerate(teams):
                pointer = "\x1b[1;32m❯\x1b[0m" if idx == team_idx else " "
                off_note = (
                    f"\x1b[33m{t['offline_count']} 待恢复\x1b[0m"
                    if t["offline_count"] > 0
                    else "\x1b[32m全员在线\x1b[0m"
                )
                out.write(
                    f" {pointer} \x1b[1m{t['name']}\x1b[0m [{t['state']}]  "
                    f"在线 {t['online_count']}/{t['active_count']} ({off_note}) · "
                    f"待办 {t['pending_tasks']} · 未读 {t['unread_messages']}   "
                    f"\x1b[90m{t['project']}\x1b[0m\n"
                )
            if notice:
                out.write(f"\n  \x1b[33m{notice}\x1b[0m\n")
            out.flush()
            key = read_key()
            notice = ""
            if key in ("UP", "k"):
                team_idx = (team_idx - 1) % len(teams)
            elif key in ("DOWN", "j"):
                team_idx = (team_idx + 1) % len(teams)
            elif key == "r":
                if not _reload_snapshot():
                    return 0
            elif key == "w":
                window_mode = "current" if window_mode == "team" else "team"
            elif key == "i":
                was_inherit = inherit_model
                if model_override:
                    model_override = None
                    effort_override = None
                    inherit_model = True
                    notice = "已清除手动覆盖，恢复为自动继承各会话退出前模型。"
                else:
                    inherit_model = not inherit_model
                    notice = (
                        "已开启自动继承各会话退出前模型与 effort。"
                        if inherit_model
                        else "已关闭模型继承（将沿用各 CLI 全局默认模型）。"
                    )
                if inherit_model and not was_inherit:
                    if not _reload_snapshot():
                        return 0
            elif key == "a":
                pairs = [
                    (t, m)
                    for t in teams
                    if t["state"] == "active"
                    for m in t["members"]
                    if m["default_selected"]
                ]
                plans = build_launch_plans(
                    pairs,
                    window_mode=window_mode,
                    codex_mode=codex_mode,
                    inherit_model=inherit_model,
                    model_override=model_override,
                    effort_override=effort_override,
                )
                _clear_screen(out)
                if not no_services and not snapshot["monitor"].get("running"):
                    mres = ensure_monitor_running(state, dry_run=dry_run)
                    if mres.get("started"):
                        out.write("已启动后台 Native Team monitor 服务。\n")
                if not plans:
                    out.write("所有活动团队的会话均已在线，无需重复拉起。\n")
                    out.flush()
                    return 0
                launched = execute_launch_plans(plans, dry_run=dry_run, in_place=in_place)
                _print_launch_summary(launched, dry_run=dry_run, out=out)
                return 0
            elif key in ("q", "ESC"):
                _clear_screen(out)
                return 0
            elif key in ("ENTER", "RIGHT"):
                screen = "members"
                member_idx = 0
                search_mode = False
                search_query = ""
                selected_ids = {
                    m["member_id"]
                    for m in teams[team_idx]["members"]
                    if m["default_selected"]
                }
        else:
            team = teams[team_idx]
            members = team["members"]
            member_titles = _get_team_titles(team)
            visible_members = _filter_members(members, member_titles, search_query)
            if visible_members:
                member_idx = min(member_idx, len(visible_members) - 1)
            else:
                member_idx = 0
            if selected_ids is None:
                selected_ids = {m["member_id"] for m in members if m["default_selected"]}
            cols = _terminal_columns(columns)
            title_budget = 22 if cols >= 100 else (16 if cols >= 80 else 12)
            dup_ids = _duplicate_title_member_ids(
                members, member_titles, title_budget=title_budget
            )
            _clear_screen(out)
            out.write(
                f"\x1b[1;36mNative Team · Resume\x1b[0m › \x1b[1m{team['name']}\x1b[0m [{team['state']}] ({team['project']})\n"
            )
            if snapshot["monitor"].get("running"):
                out.write("后台 monitor: \x1b[32m运行中\x1b[0m\n")
            elif not no_services:
                chk_m = "[x]" if auto_monitor else "[ ]"
                out.write(f"后台 monitor: \x1b[33m{chk_m} 启动时自动补拉后台 monitor (按 m 切换)\x1b[0m\n")
            win_str = (
                f"按团队专属窗口 ({team.get('wt_window')})"
                if window_mode == "team"
                else ("并入当前窗口 (-w 0)" if os.name == "nt" else "并入当前窗口")
            )
            model_policy = (
                f"覆盖: {_format_model_tag(model_override, effort_override or '')}"
                if model_override
                else ("继承退出前模型" if inherit_model else "CLI 全局默认")
            )
            out.write(
                f"窗口策略: {win_str} (w) · 模型策略: {model_policy} (i) · Codex: {codex_mode} (c)\n"
            )
            if search_mode:
                out.write(
                    f"  \x1b[1;36m搜索 (标题/@别名): /{search_query}▏\x1b[0m  "
                    f"(匹配 {len(visible_members)}/{len(members)} · Enter 确认筛选 · Backspace 删字 · Esc 清空)\n\n"
                )
            elif search_query:
                visible_ids = {m["member_id"] for m in visible_members}
                hidden_selected = sum(
                    1 for m in members if m["member_id"] in selected_ids and m["member_id"] not in visible_ids
                )
                hidden_note = f" · 另有 {hidden_selected} 项隐藏已选不参与本次启动" if hidden_selected else ""
                out.write(
                    f"  \x1b[36m筛选: /{search_query}\x1b[0m (匹配 {len(visible_members)}/{len(members)} · 仅操作可见成员{hidden_note}) · "
                    "↑/↓ 移动 · Space 勾选 · / 修改 · Esc 清空 · Enter 仅恢复可见已选\n\n"
                )
            else:
                out.write(
                    "  ↑/↓ 移动 · Space 勾选/取消 · / 搜索标题或@别名 · b 指定会话UUID · i 切换模型继承 · a 全选掉线 · Enter 恢复已选 · "
                    + ("q 退出\n\n" if pinned_team else "Esc 返回团队列表 · q 退出\n\n")
                )
            if not visible_members:
                out.write("  \x1b[90m(无匹配成员，按 / 修改搜索词或 Esc 清空筛选)\x1b[0m\n")
            for idx, m in enumerate(visible_members):
                pointer = "\x1b[1;32m❯\x1b[0m" if idx == member_idx else " "
                checked = "[x]" if m["member_id"] in selected_ids else "[ ]"
                st_text = _status_badge(m)
                if m["online_state"] == "offline" or m["online_state"] == "codex_unmonitored":
                    st_colored = f"\x1b[33m{st_text}\x1b[0m"
                elif m["online_state"].startswith("online") or m["online_state"] == "codex_monitored":
                    st_colored = f"\x1b[32m{st_text}\x1b[0m"
                else:
                    st_colored = f"\x1b[90m{st_text}\x1b[0m"
                sess_text = _session_badge(m)
                mtag = _format_model_tag(m.get("model") or "", m.get("effort") or "")
                model_part = f" · {mtag}" if mtag else ""
                row = _format_member_display_line(
                    m,
                    member_titles.get(m["member_id"], ""),
                    duplicate=m["member_id"] in dup_ids,
                    columns=cols,
                    ansi=True,
                    prefix=f" {pointer} {checked} ",
                    status_plain=st_text,
                    status_rendered=st_colored,
                    session_text=sess_text,
                    model_part=model_part,
                )
                out.write(row + "\n")
            if notice:
                out.write(f"\n  \x1b[33m{notice}\x1b[0m\n")
            out.flush()
            key = read_key()
            notice = ""
            if search_mode:
                if key == "ENTER":
                    search_mode = False
                elif key == "ESC":
                    search_query = ""
                    search_mode = False
                    member_idx = 0
                elif key == "BACKSPACE":
                    if search_query:
                        search_query = search_query[:-1]
                        member_idx = 0
                    else:
                        search_mode = False
                elif key == "SPACE":
                    search_query += " "
                    member_idx = 0
                elif key == "UP" and visible_members:
                    member_idx = (member_idx - 1) % len(visible_members)
                elif key == "DOWN" and visible_members:
                    member_idx = (member_idx + 1) % len(visible_members)
                elif key in ("UP", "DOWN", "LEFT", "RIGHT", ""):
                    pass
                elif isinstance(key, str) and key.isprintable():
                    search_query += key
                    member_idx = 0
                continue
            if key == "/":
                search_mode = True
            elif key in ("UP", "k") and visible_members:
                member_idx = (member_idx - 1) % len(visible_members)
            elif key in ("DOWN", "j") and visible_members:
                member_idx = (member_idx + 1) % len(visible_members)
            elif key == "SPACE" and visible_members:
                cur = visible_members[member_idx]
                mid = cur["member_id"]
                if mid in selected_ids:
                    selected_ids.remove(mid)
                elif not client_capabilities(cur["provider"])["resume"]:
                    notice = f"{cur['alias']} 使用手动收件，resume 不会启动它。"
                else:
                    selected_ids.add(mid)
                    if cur.get("lock_held") is True:
                        notice = (
                            f"提示：{cur['alias']} 当前已持 MCP 锁在线；除非原窗口正在关闭，否则重复连接会被锁拒绝。"
                        )
            elif key == "a":
                if search_query:
                    vis_offline = {m["member_id"] for m in visible_members if m["default_selected"]}
                    selected_ids.update(vis_offline)
                    notice = f"已勾选当前筛选结果中的掉线成员（{len(vis_offline)} 个，未改动隐藏成员）。"
                else:
                    selected_ids = {m["member_id"] for m in members if m["default_selected"]}
                    notice = f"已重置为仅勾选掉线活动成员（{len(selected_ids)} 个）。"
            elif key == "m" and not no_services and not snapshot["monitor"].get("running"):
                auto_monitor = not auto_monitor
            elif key == "w":
                window_mode = "current" if window_mode == "team" else "team"
            elif key == "c":
                codex_mode = {"auto": "desktop", "desktop": "cli", "cli": "auto"}[codex_mode]
            elif key == "i":
                was_inherit = inherit_model
                if model_override:
                    model_override = None
                    effort_override = None
                    inherit_model = True
                    notice = "已清除手动覆盖，恢复为自动继承各会话退出前模型。"
                else:
                    inherit_model = not inherit_model
                    notice = (
                        "已开启自动继承各会话退出前模型与 effort。"
                        if inherit_model
                        else "已关闭模型继承（将沿用各 CLI 全局默认模型）。"
                    )
                if inherit_model and not was_inherit:
                    if not _reload_snapshot(preserve_team_id=team["id"]):
                        return 0
            elif key == "b" and visible_members:
                cur = visible_members[member_idx]
                if cur["provider"] == "agy":
                    bound_map = {
                        m["session_id"]: m["alias"]
                        for t in teams
                        for m in t["members"]
                        if m.get("session_id")
                    }
                    _pick_agy_conversation_tui(
                        state,
                        cur,
                        bound_map,
                        agy_home=agy_home,
                        inherit_model=inherit_model,
                        read_key=read_key,
                        out=out,
                    )
                    _get_team_titles(team, force=True)
                else:
                    notice = f"{cur['provider']} 会话直接使用账本已登记的 native_id ({cur.get('session_id') or '无'})。"
            elif key in ("ESC", "LEFT"):
                if key == "ESC" and search_query:
                    search_query = ""
                    member_idx = 0
                    continue
                if pinned_team:
                    _clear_screen(out)
                    return 0
                screen = "teams"
                selected_ids = None
                search_query = ""
                search_mode = False
            elif key == "q":
                _clear_screen(out)
                return 0
            elif key == "ENTER":
                action_pool = visible_members if search_query else members
                chosen_members = [m for m in action_pool if m["member_id"] in selected_ids]
                if not chosen_members and not (
                    not search_query and auto_monitor and not snapshot["monitor"].get("running")
                ):
                    if search_query:
                        visible_ids = {m["member_id"] for m in visible_members}
                        hidden_selected = sum(
                            1 for m in members if m["member_id"] in selected_ids and m["member_id"] not in visible_ids
                        )
                        if hidden_selected:
                            notice = (
                                f"当前筛选结果中无已勾选成员（另有 {hidden_selected} 个隐藏已选未启动；按 Space 勾选可见项或 Esc 清空筛选）。"
                            )
                        else:
                            notice = "当前筛选结果中无已勾选成员（按 Space 勾选可见项或 Esc 清空筛选）。"
                    else:
                        notice = "当前未勾选需要恢复的成员（按 Space 勾选，或按 Esc 返回）。"
                    continue
                bound_map = {
                    m["session_id"]: m["alias"]
                    for t in teams
                    for m in t["members"]
                    if m.get("session_id")
                }
                cancelled = False
                for m in chosen_members:
                    if m["provider"] == "agy" and not m.get("session_id"):
                        res = _pick_agy_conversation_tui(
                            state,
                            m,
                            bound_map,
                            agy_home=agy_home,
                            inherit_model=inherit_model,
                            read_key=read_key,
                            out=out,
                        )
                        if res == "cancel":
                            cancelled = True
                            break
                        if m.get("session_id"):
                            bound_map[m["session_id"]] = m["alias"]
                if cancelled:
                    continue
                _clear_screen(out)
                if auto_monitor and not no_services and not snapshot["monitor"].get("running"):
                    mres = ensure_monitor_running(state, dry_run=dry_run)
                    if mres.get("started"):
                        out.write("已启动后台 Native Team monitor 服务。\n")
                    elif mres.get("dry_run"):
                        out.write("Dry-run monitor: " + " ".join(mres["command"]) + "\n")
                plans = build_launch_plans(
                    [(team, m) for m in chosen_members],
                    window_mode=window_mode,
                    codex_mode=codex_mode,
                    inherit_model=inherit_model,
                    model_override=model_override,
                    effort_override=effort_override,
                )
                launched = execute_launch_plans(plans, dry_run=dry_run, in_place=in_place)
                _print_launch_summary(launched, dry_run=dry_run, out=out)
                return 0


def _print_launch_summary(results, *, dry_run=False, out=None):
    out = sys.stdout if out is None else out
    if not results:
        out.write("没有需要启动的成员会话。\n")
        out.flush()
        return
    header = "Native Team · 预览恢复计划 (--dry-run)" if dry_run else "Native Team · 会话恢复执行结果"
    out.write(header + "\n")
    attach_cmds = []
    for item in results:
        sid = item["session_id"] or "(未指定 UUID，打开交互界面)"
        mode = item.get("mode", "")
        win_tag = f", window={item['wt_window']}" if item.get("wt_window") else ""
        mtag = _format_model_tag(item.get("model") or "", item.get("effort") or "")
        model_tag = f", model={mtag}" if mtag else ""
        out.write(
            f"  · {item['alias']} [{item['provider']}] -> session={sid} ({mode}{win_tag}{model_tag})\n"
        )
        if mode == "missing_checkout":
            out.write(
                f"    工作目录不存在，已中止启动: {item.get('error') or item.get('checkout')}\n"
            )
            continue
        if item.get("error") and not item.get("launched"):
            out.write(f"    终端拉起失败，已回退为手动命令: {item['error']}\n")
        if dry_run or not item.get("launched"):
            out.write(f"    命令: {item['copyable']}\n")
        attach = item.get("attach_command")
        if attach and attach not in attach_cmds:
            attach_cmds.append(attach)
    for attach in attach_cmds:
        out.write(f"  接入后台 tmux 会话: {attach}\n")
    out.flush()


def _print_non_interactive_overview(
    snapshot,
    *,
    team_filter=None,
    window_mode="team",
    codex_mode="auto",
    inherit_model=True,
    model_override=None,
    effort_override=None,
    agy_home=None,
    codex_home=None,
    claude_home=None,
    columns=None,
    out=None,
):
    out = sys.stdout if out is None else out
    teams = snapshot["teams"]
    if team_filter:
        teams = [
            t
            for t in teams
            if t["name"] == team_filter or t["id"] == team_filter or t["id"].startswith(team_filter)
        ]
    mon = snapshot["monitor"]
    out.write(
        f"Native Team · Resume 概览 · monitor={'运行中' if mon.get('running') else '未运行'} · "
        f"quota={'已启用' if snapshot['quota_enabled'] else '未启用'}\n"
    )
    if not teams:
        out.write("  没有匹配的团队。\n")
        out.flush()
        return
    cols = _terminal_columns(columns)
    title_budget = 22 if cols >= 100 else (16 if cols >= 80 else 12)
    all_members = [m for t in teams for m in t["members"]]
    titles = _lookup_member_titles(
        all_members,
        agy_home=agy_home,
        codex_home=codex_home,
        claude_home=claude_home,
    )
    for t in teams:
        out.write(
            f"\n{t['name']} [{t['state']}] · 在线 {t['online_count']}/{t['active_count']} · "
            f"待办 {t['pending_tasks']} · 未读 {t['unread_messages']} ({t['project']})\n"
        )
        dup_ids = _duplicate_title_member_ids(
            t["members"], titles, title_budget=title_budget
        )
        for m in t["members"]:
            mark = "[待恢复]" if m["default_selected"] else "[已在线]" if m["online_state"].startswith("online") or m["online_state"] == "codex_monitored" else f"[{m['state']}]"
            mtag = _format_model_tag(m.get("model") or "", m.get("effort") or "")
            model_part = f" · {mtag}" if mtag else ""
            row = _format_member_display_line(
                m,
                titles.get(m["member_id"], ""),
                duplicate=m["member_id"] in dup_ids,
                columns=cols,
                ansi=False,
                prefix=f"  {mark} ",
                status_plain=_status_badge(m),
                session_text=_session_badge(m),
                model_part=model_part,
            )
            out.write(row + "\n")
            if m["default_selected"]:
                plan = build_member_launch_plan(
                    m,
                    t["name"],
                    team_id=t["id"],
                    window_mode=window_mode,
                    codex_mode=codex_mode,
                    inherit_model=inherit_model,
                    model_override=model_override,
                    effort_override=effort_override,
                )
                out.write(f"    恢复命令: {plan['copyable']}\n")
    out.flush()


def run_resume_cli(
    state,
    *,
    project=None,
    team=None,
    aliases=None,
    all_offline=False,
    binds=None,
    dry_run=False,
    as_json=False,
    no_services=False,
    in_place=False,
    window_mode="team",
    codex_mode="auto",
    inherit_model=True,
    model_override=None,
    effort_override=None,
    agy_home=None,
    codex_home=None,
    claude_home=None,
):
    """Entry point for `native-team resume` across interactive TUI and scriptable CLI modes."""
    state_dir = Path(state).expanduser().resolve()
    if binds:
        for spec in binds:
            if "=" not in spec:
                raise TeamError("--bind 格式应为 <alias>=<session_uuid>")
            b_alias, b_sid = spec.split("=", 1)
            b_alias = b_alias.strip()
            if not b_alias:
                raise TeamError("--bind 缺少成员别名")
            save_session_binding(
                state_dir,
                project=project,
                alias=b_alias,
                session_id=b_sid.strip(),
            )

    explicit_action = bool(aliases or all_offline)
    interactive_tty = sys.stdin.isatty() and sys.stdout.isatty() and not as_json

    if not explicit_action and not dry_run and not as_json and interactive_tty:
        return run_interactive_tui(
            state_dir,
            project=project,
            initial_team=team,
            no_services=no_services,
            dry_run=dry_run,
            in_place=in_place,
            window_mode=window_mode,
            codex_mode=codex_mode,
            inherit_model=inherit_model,
            model_override=model_override,
            effort_override=effort_override,
            agy_home=agy_home,
            codex_home=codex_home,
            claude_home=claude_home,
        )

    snapshot = inspect_resume(
        state_dir,
        project=project,
        agy_home=agy_home,
        codex_home=codex_home,
        claude_home=claude_home,
        inherit_model=inherit_model,
    )
    teams = snapshot["teams"]
    if team:
        teams = [
            t
            for t in teams
            if t["name"] == team or t["id"] == team or t["id"].startswith(team)
        ]
        if not teams:
            raise TeamError(f"未找到匹配的团队: {team}")

    selected_pairs = []
    alias_set = set(aliases or [])
    if alias_set:
        found_aliases = set()
        for t in teams:
            for m in t["members"]:
                if m["alias"] in alias_set:
                    selected_pairs.append((t, m))
                    found_aliases.add(m["alias"])
        missing = sorted(alias_set - found_aliases)
        if missing:
            raise TeamError(f"未在目标团队中找到成员别名: {', '.join(missing)}")
        manual = sorted(
            {m["alias"] for _, m in selected_pairs if not client_capabilities(m["provider"])["resume"]}
        )
        if manual:
            # stderr keeps --json output intact; the other aliases still launch.
            print(f"已跳过（手动收件，resume 不启动）: {', '.join(manual)}", file=sys.stderr)
    elif all_offline or dry_run:
        for t in teams:
            if not team and t["state"] != "active":
                continue
            for m in t["members"]:
                if m["default_selected"]:
                    selected_pairs.append((t, m))

    monitor_action = None
    skipped_only = bool(alias_set) and not any(
        client_capabilities(m["provider"])["resume"] for _, m in selected_pairs
    )
    if (explicit_action or dry_run) and not no_services and not skipped_only:
        if not snapshot["monitor"].get("running"):
            monitor_action = ensure_monitor_running(state_dir, dry_run=dry_run or not explicit_action)

    plans = build_launch_plans(
        selected_pairs,
        window_mode=window_mode,
        codex_mode=codex_mode,
        inherit_model=inherit_model,
        model_override=model_override,
        effort_override=effort_override,
    )
    results = (
        execute_launch_plans(plans, dry_run=dry_run, in_place=in_place)
        if explicit_action or dry_run
        else []
    )

    if as_json:
        payload = {
            **snapshot,
            "teams": teams,
            "monitor_action": monitor_action,
            "plans": results if (explicit_action or dry_run) else build_launch_plans(
                [
                    (t, m)
                    for t in teams
                    for m in t["members"]
                    if m["default_selected"]
                ],
                window_mode=window_mode,
                codex_mode=codex_mode,
                inherit_model=inherit_model,
                model_override=model_override,
                effort_override=effort_override,
            ),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if explicit_action or dry_run:
        if monitor_action and monitor_action.get("started"):
            print("已启动后台 Native Team monitor 服务。")
        elif monitor_action and monitor_action.get("dry_run") and monitor_action.get("command"):
            print("预览启动后台 monitor:", " ".join(monitor_action["command"]))
        _print_launch_summary(results, dry_run=dry_run)
        return 0

    _print_non_interactive_overview(
        snapshot,
        team_filter=team,
        window_mode=window_mode,
        codex_mode=codex_mode,
        inherit_model=inherit_model,
        model_override=model_override,
        effort_override=effort_override,
        agy_home=agy_home,
        codex_home=codex_home,
        claude_home=claude_home,
    )
    return 0
