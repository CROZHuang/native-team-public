"""Interactive and scriptable team/session fast-restart & auto-link (`native-team resume`).

Inspects live MCP locks, background inbox waits, and cryptographic session-key matches
without writing plaintext conversation UUIDs into the shared team ledger.
"""

import base64
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time

from .checkouts import location, project_path
from .inspection import readonly_snapshot
from .monitor import summary as monitor_summary
from .quota_capture import atomic_json, pseudonym, read_json, text
from .quota_native import find_codex_binary
from .recovery import alias_lock_held, inbox_waits
from .schema import available, has_native_quota
from .store import TeamError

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


def detect_codex_desktop():
    """Lightweight stdlib check for Codex Desktop protocol (`codex://`) and running UI process."""
    if os.name == "nt":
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
    if sys.platform == "darwin":
        return {
            "installed": Path("/Applications/Codex.app").is_dir(),
            "running": False,
        }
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


def resolve_member_sessions(db, state, members, *, agy_home=None, codex_home=None):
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

    hmac_to_uuid = {}
    if key is not None:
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
    pending_agy = _pending_agy_quota_keys(state_dir)

    resolved = {}
    for m in members:
        mid = m["member_id"]
        provider = m["provider"]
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
            if provider == "codex" and sid:
                sess_model, sess_effort, sess_ts = read_codex_session_model(
                    sid, codex_home=codex_home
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

        if sid:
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


def inspect_resume(state, *, project=None, agy_home=None, codex_home=None, codex_desktop=None):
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
            db, state_dir, all_members, agy_home=agy_home, codex_home=codex_home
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

                if prov in {"agy", "claude"}:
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
                    else:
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
    if provider == "agy" and windows:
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
):
    """Launch `agy --resume <session_id>` without `-i` and inject `prompt` after experiments load.

    Upstream `agy --resume -i` fires HandleUserInput ~0.2s after launch with a hardcoded 3s
    timeout on Mendel experiments refresh; on connections >3s, lazy MCP (`call_mcp_tool`) and
    sandbox flags (`BypassSandbox`) fail to attach. Watching `--log-file` until experiments
    refresh and then injecting into the real Windows console (`CONIN$`) preserves full native
    TUI behavior while ensuring MCP and sandbox tools are ready.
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

            def _read_log():
                try:
                    return log_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    return ""

            def _inject_when_ready():
                started = monotonic()
                saw_ready = False
                while monotonic() - started < ready_timeout and proc.poll() is None:
                    content = _read_log()
                    if AGY_USER_INPUT_MARKER in content:
                        return
                    if all(marker in content for marker in AGY_READY_MARKERS):
                        saw_ready = True
                        break
                    sleep(0.25)
                if proc.poll() is not None:
                    return
                if AGY_USER_INPUT_MARKER in _read_log():
                    return
                if saw_ready:
                    # Wait briefly for any follow-up Mendel refresh (e.g., AICode routing
                    # switch firing ~50–150ms after the first refresh) to start and complete.
                    quiet_end = monotonic() + 0.35
                    while monotonic() < quiet_end and proc.poll() is None:
                        content = _read_log()
                        if AGY_USER_INPUT_MARKER in content:
                            return
                        if content.count(AGY_REFRESH_START_MARKER) > content.count(
                            AGY_REFRESH_DONE_MARKER
                        ):
                            break
                        sleep(min(0.1, max(0.01, quiet_end - monotonic())))
                    while monotonic() - started < ready_timeout and proc.poll() is None:
                        content = _read_log()
                        if AGY_USER_INPUT_MARKER in content:
                            return
                        if content.count(AGY_REFRESH_START_MARKER) <= content.count(
                            AGY_REFRESH_DONE_MARKER
                        ):
                            break
                        sleep(0.25)
                if proc.poll() is not None or AGY_USER_INPUT_MARKER in _read_log():
                    return
                if saw_ready and settle > 0:
                    settle_end = monotonic() + settle
                    while monotonic() < settle_end and proc.poll() is None:
                        if AGY_USER_INPUT_MARKER in _read_log():
                            return
                        sleep(min(0.2, max(0.01, settle_end - monotonic())))
                if proc.poll() is not None or AGY_USER_INPUT_MARKER in _read_log():
                    return
                ok, _, _ = inject_fn(clean_prompt)
                if ok and proc.poll() is None:
                    sleep(0.3)
                    if proc.poll() is None:
                        inject_fn("\r")

            watcher = threading.Thread(
                target=_inject_when_ready,
                name=f"nt-agy-inject-{sid[:8]}",
                daemon=True,
            )
            watcher.start()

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
    windows = (os.name == "nt") if windows is None else windows
    provider = member["provider"]
    alias = member["alias"]
    project = member["project"]
    checkout = member.get("checkout") or project
    session_id = member.get("session_id")
    binary = (bins or {}).get(provider) or find_provider_binary(provider)
    prompt = reconnect_prompt(provider, project, alias, windows=windows)
    wt_window = (
        wt_window_target(team_name, team_id=team_id, project=project, window_mode=window_mode)
        if windows
        else None
    )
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

    stagger_val = (
        max(0.0, float(stagger_seconds or 0.0))
        if (windows and provider == "agy" and session_id)
        else 0.0
    )
    if windows and provider == "agy" and session_id:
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
    if windows and provider == "agy" and session_id:
        banner.append("等待 agy 登录与 MCP/实验配置就绪后将自动注入重连指令，请勿急于手动输入。")
    if not session_id:
        banner.append(f"重连指令: {prompt}")

    if use_codex_desktop:
        encoded = None
        wt_window = None
        if session_id and STRICT_UUID_RE.fullmatch(session_id):
            deep_link = f"codex://threads/{session_id}"
            launcher = "codex_desktop"
            opener = "open" if sys.platform == "darwin" else "xdg-open"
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
        copyable = f"cd {shlex.quote(checkout)} && {shlex.join(cli_argv)}"
        if os.environ.get("TMUX") and shutil.which("tmux"):
            launcher = "tmux"
            launch_argv = [
                "tmux",
                "new-window",
                "-n",
                alias,
                "-c",
                checkout,
                shlex.join(cli_argv),
            ]
        else:
            launcher = "shell"
            launch_argv = cli_argv

    return {
        "member_id": member["member_id"],
        "alias": alias,
        "provider": provider,
        "team_name": team_name,
        "team_id": team_id,
        "project": project,
        "checkout": checkout,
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


def build_launch_plans(
    team_member_pairs,
    *,
    window_mode="team",
    codex_mode="auto",
    codex_desktop=None,
    windows=None,
    bins=None,
    wt_bin=None,
    stagger_step=AGY_STAGGER_SECONDS,
    python_bin=None,
    inherit_model=True,
    model_override=None,
    effort_override=None,
):
    """Build launch plans for a batch of `(team_dict, member_dict)` pairs with Windows AGY stagger."""
    use_windows = (os.name == "nt") if windows is None else windows
    agy_idx = 0
    plans = []
    for team, member in team_member_pairs:
        stagger = 0.0
        if use_windows and member.get("provider") == "agy" and member.get("session_id"):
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


def execute_launch_plans(
    plans,
    *,
    dry_run=False,
    in_place=False,
    popen=subprocess.Popen,
    run=subprocess.run,
    open_url=None,
):
    """Spawn or print each member's launch plan, batching per-team `wt.exe` tabs atomically."""
    results = []
    if dry_run:
        for plan in plans:
            results.append({**plan, "launched": False, "mode": "dry_run"})
        return results

    if in_place and len(plans) == 1 and plans[0]["launcher"] not in {"codex_desktop", "codex_app"}:
        plan = plans[0]
        cwd = plan["checkout"] if Path(plan["checkout"]).is_dir() else None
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

    # Pre-group Windows Terminal plans by (wt_bin, wt_window) so all tabs of one team open in
    # a single atomic `wt.exe -w <window> new-tab ... ; new-tab ...` call without IPC races.
    wt_groups = {}
    for plan in plans:
        if plan["launcher"] == "wt" and len(plan["launch_argv"]) >= 4:
            gkey = (plan["launch_argv"][0], plan["launch_argv"][2])
            wt_groups.setdefault(gkey, []).append(plan)
    launched_wt_groups = set()

    for plan in plans:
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
        elif launcher == "codex_desktop":
            link = plan.get("deep_link") or plan["launch_argv"][-1]
            try:
                if open_url is not None:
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
            popen(plan["launch_argv"], cwd=cwd)
            results.append({**plan, "launched": True, "mode": "tmux_window"})
        elif len(plans) == 1 and sys.stdin.isatty() and sys.stdout.isatty():
            completed = run(plan["cli_argv"], cwd=cwd, check=False)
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
        ch = os.read(fd, 1).decode("utf-8", errors="replace")
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch == " ":
            return "SPACE"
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


def _pick_agy_conversation_tui(state, member, all_bound_ids, *, agy_home=None, read_key=_read_key, out=None):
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
                if not member.get("model"):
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
    read_key=_read_key,
    out=None,
):
    """Two-level (`/resume`-style) interactive picker: Team List -> Member Sessions."""
    out = sys.stdout if out is None else out
    _enable_windows_ansi()
    snapshot = inspect_resume(
        state, project=project, agy_home=agy_home, codex_home=codex_home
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

    while True:
        if screen == "teams":
            _clear_screen(out)
            mon_running = snapshot["monitor"].get("running")
            mon_str = "\x1b[32m运行中\x1b[0m" if mon_running else "\x1b[33m未运行 (恢复时将自动启动)\x1b[0m"
            quota_str = "\x1b[32m已启用\x1b[0m" if snapshot["quota_enabled"] else "\x1b[33m未启用\x1b[0m"
            win_str = "按团队专属窗口" if window_mode == "team" else "并入当前窗口 (-w 0)"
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
                snapshot = inspect_resume(
                    state, project=project, agy_home=agy_home, codex_home=codex_home
                )
                teams = snapshot["teams"]
                if not teams:
                    return 0
                team_idx = min(team_idx, len(teams) - 1)
                auto_monitor = not no_services and not snapshot["monitor"].get("running")
            elif key == "w":
                window_mode = "current" if window_mode == "team" else "team"
            elif key == "i":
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
                selected_ids = {
                    m["member_id"]
                    for m in teams[team_idx]["members"]
                    if m["default_selected"]
                }
        else:
            team = teams[team_idx]
            members = team["members"]
            if selected_ids is None:
                selected_ids = {m["member_id"] for m in members if m["default_selected"]}
            _clear_screen(out)
            out.write(
                f"\x1b[1;36mNative Team · Resume\x1b[0m › \x1b[1m{team['name']}\x1b[0m [{team['state']}] ({team['project']})\n"
            )
            if snapshot["monitor"].get("running"):
                out.write("后台 monitor: \x1b[32m运行中\x1b[0m\n")
            elif not no_services:
                chk_m = "[x]" if auto_monitor else "[ ]"
                out.write(f"后台 monitor: \x1b[33m{chk_m} 启动时自动补拉后台 monitor (按 m 切换)\x1b[0m\n")
            win_str = f"按团队专属窗口 ({team.get('wt_window')})" if window_mode == "team" else "并入当前窗口 (-w 0)"
            model_policy = (
                f"覆盖: {_format_model_tag(model_override, effort_override or '')}"
                if model_override
                else ("继承退出前模型" if inherit_model else "CLI 全局默认")
            )
            out.write(
                f"窗口策略: {win_str} (w) · 模型策略: {model_policy} (i) · Codex: {codex_mode} (c)\n"
            )
            out.write(
                "  ↑/↓ 移动 · Space 勾选/取消 · b 指定会话UUID · i 切换模型继承 · a 全选掉线 · Enter 恢复已选 · "
                + ("q 退出\n\n" if pinned_team else "Esc 返回团队列表 · q 退出\n\n")
            )
            for idx, m in enumerate(members):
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
                out.write(
                    f" {pointer} {checked} \x1b[1m{m['alias']:<18}\x1b[0m [{m['provider']:<6}]  "
                    f"{st_colored}  ·  {sess_text}{model_part}\n"
                )
            if notice:
                out.write(f"\n  \x1b[33m{notice}\x1b[0m\n")
            out.flush()
            key = read_key()
            notice = ""
            if key in ("UP", "k") and members:
                member_idx = (member_idx - 1) % len(members)
            elif key in ("DOWN", "j") and members:
                member_idx = (member_idx + 1) % len(members)
            elif key == "SPACE" and members:
                cur = members[member_idx]
                mid = cur["member_id"]
                if mid in selected_ids:
                    selected_ids.remove(mid)
                else:
                    selected_ids.add(mid)
                    if cur.get("lock_held") is True:
                        notice = (
                            f"提示：{cur['alias']} 当前已持 MCP 锁在线；除非原窗口正在关闭，否则重复连接会被锁拒绝。"
                        )
            elif key == "a":
                selected_ids = {m["member_id"] for m in members if m["default_selected"]}
                notice = f"已重置为仅勾选掉线活动成员（{len(selected_ids)} 个）。"
            elif key == "m" and not no_services and not snapshot["monitor"].get("running"):
                auto_monitor = not auto_monitor
            elif key == "w":
                window_mode = "current" if window_mode == "team" else "team"
            elif key == "c":
                codex_mode = {"auto": "desktop", "desktop": "cli", "cli": "auto"}[codex_mode]
            elif key == "i":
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
            elif key == "b" and members:
                cur = members[member_idx]
                if cur["provider"] == "agy":
                    bound_map = {
                        m["session_id"]: m["alias"]
                        for t in teams
                        for m in t["members"]
                        if m.get("session_id")
                    }
                    _pick_agy_conversation_tui(
                        state, cur, bound_map, agy_home=agy_home, read_key=read_key, out=out
                    )
                else:
                    notice = f"{cur['provider']} 会话直接使用账本已登记的 native_id ({cur.get('session_id') or '无'})。"
            elif key in ("ESC", "LEFT"):
                if pinned_team:
                    _clear_screen(out)
                    return 0
                screen = "teams"
                selected_ids = None
            elif key == "q":
                _clear_screen(out)
                return 0
            elif key == "ENTER":
                chosen_members = [m for m in members if m["member_id"] in selected_ids]
                if not chosen_members and not (auto_monitor and not snapshot["monitor"].get("running")):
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
                            state, m, bound_map, agy_home=agy_home, read_key=read_key, out=out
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
    for item in results:
        sid = item["session_id"] or "(未指定 UUID，打开交互界面)"
        mode = item.get("mode", "")
        win_tag = f", window={item['wt_window']}" if item.get("wt_window") else ""
        mtag = _format_model_tag(item.get("model") or "", item.get("effort") or "")
        model_tag = f", model={mtag}" if mtag else ""
        out.write(
            f"  · {item['alias']} [{item['provider']}] -> session={sid} ({mode}{win_tag}{model_tag})\n"
        )
        if dry_run or not item.get("launched"):
            out.write(f"    命令: {item['copyable']}\n")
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
):
    teams = snapshot["teams"]
    if team_filter:
        teams = [
            t
            for t in teams
            if t["name"] == team_filter or t["id"] == team_filter or t["id"].startswith(team_filter)
        ]
    mon = snapshot["monitor"]
    print(
        f"Native Team · Resume 概览 · monitor={'运行中' if mon.get('running') else '未运行'} · "
        f"quota={'已启用' if snapshot['quota_enabled'] else '未启用'}"
    )
    if not teams:
        print("  没有匹配的团队。")
        return
    for t in teams:
        print(
            f"\n{t['name']} [{t['state']}] · 在线 {t['online_count']}/{t['active_count']} · "
            f"待办 {t['pending_tasks']} · 未读 {t['unread_messages']} ({t['project']})"
        )
        for m in t["members"]:
            mark = "[待恢复]" if m["default_selected"] else "[已在线]" if m["online_state"].startswith("online") or m["online_state"] == "codex_monitored" else f"[{m['state']}]"
            mtag = _format_model_tag(m.get("model") or "", m.get("effort") or "")
            model_part = f" · {mtag}" if mtag else ""
            print(
                f"  {mark} {m['alias']} [{m['provider']}]: {_status_badge(m)} · {_session_badge(m)}{model_part}"
            )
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
                print(f"    恢复命令: {plan['copyable']}")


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
        )

    snapshot = inspect_resume(
        state_dir, project=project, agy_home=agy_home, codex_home=codex_home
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
    elif all_offline or dry_run:
        for t in teams:
            if not team and t["state"] != "active":
                continue
            for m in t["members"]:
                if m["default_selected"]:
                    selected_pairs.append((t, m))

    monitor_action = None
    if (explicit_action or dry_run) and not no_services:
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
    )
    return 0
