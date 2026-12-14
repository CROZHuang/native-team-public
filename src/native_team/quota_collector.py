"""Non-model native quota collection owned by the existing notification monitor."""

import hashlib
import json
import os
import logging
from pathlib import Path
import shutil
import stat
import subprocess
import threading
import time

from .availability import read_availability
from .inspection import readonly_snapshot
from .claude_quota import (
    SOURCE as CLAUDE_SOURCE,
    TARGETS as CLAUDE_TARGETS,
    WINDOWS as CLAUDE_WINDOWS,
    read_observation,
    read_private_metadata,
    read_standalone_observation,
)
from .quota_capture import (
    STANDALONE_AGY_MAX_BYTES,
    atomic_json,
    bound_windows,
    finite,
    merge_windows,
    pseudonym,
    read_json,
    text,
    timestamp,
    window_quota_fields,
)
from .quota_native import CodexQuotaClient, capture_directory, publish_runtimes
from .quota_store import (
    FRESH_SECONDS,
    QuotaStore,
    _validate_snapshot,
    applicable,
    claude_display_sources,
    current_blocking,
    latest_model_span,
    parse_shared_claude,
    shared_claude_account,
)
from .recovery import Recovery
from .schema import has_model_history, has_native_quota
from .store import TeamError


def configuration(state):
    try:
        value = read_json(Path(state) / "quota/config.json", 4096)
    except FileNotFoundError:
        return {
            "enabled": False,
            "warning_percent": 10,
            "reserve_percent": 0,
            "critical_percent": 0,
            "manage_claude": False,
            "primary_teams": [],
        }
    if not isinstance(value, dict) or type(value.get("enabled")) is not bool:
        raise ValueError("Invalid quota collector configuration")
    threshold = value.get("warning_percent", 10)
    if type(threshold) not in (int, float) or not finite(threshold) or not 0 <= threshold <= 30:
        raise ValueError("Invalid quota warning threshold")
    reserve = value.get("reserve_percent", 0)
    if type(reserve) not in (int, float) or not finite(reserve) or not 0 <= reserve <= 50:
        raise ValueError("Invalid quota reserve threshold")
    critical = value.get("critical_percent", 0)
    if type(critical) not in (int, float) or not finite(critical) or not 0 <= critical <= 15:
        raise ValueError("Invalid quota critical threshold")
    manage_claude = value.get("manage_claude", False)
    if type(manage_claude) is not bool:
        raise ValueError("Invalid manage_claude setting")
    primary_teams = value.get("primary_teams", [])
    if not isinstance(primary_teams, list) or any(
        not isinstance(t, str) or not t.strip() for t in primary_teams
    ):
        raise ValueError("Invalid primary_teams list")
    return {
        "enabled": value["enabled"],
        "warning_percent": threshold,
        "reserve_percent": reserve,
        "critical_percent": critical,
        "manage_claude": manage_claude,
        "primary_teams": list(primary_teams),
    }


def set_enabled(state, enabled):
    directory = capture_directory(state)
    existing = {}
    try:
        raw = read_json(directory / "config.json", 4096)
        if isinstance(raw, dict):
            existing = raw
    except (FileNotFoundError, ValueError, OSError):
        pass
    payload = {
        **existing,
        "enabled": bool(enabled),
        "warning_percent": existing.get("warning_percent", 10),
    }
    atomic_json(directory / "config.json", payload)
    if not enabled:
        atomic_json(
            directory / "runtimes.json",
            {"enabled": False, "updated": time.time(), "runtimes": {}},
        )


def collector_status(state):
    try:
        config = configuration(state)
        status = read_json(Path(state) / "quota/status.json", 8192)
        if not isinstance(status, dict) or any(
            not isinstance(status.get(p, {}), dict) for p in ("codex", "agy", "claude")
        ):
            raise ValueError("Invalid quota collector status")
    except FileNotFoundError:
        status = {}
    except (OSError, ValueError):
        return {"enabled": False, "error": "额度采集配置或状态无法读取。"}
    now = time.time()
    for provider in ("codex", "agy", "claude"):
        value = status.get(provider)
        if value and now - value.get("checked_at", 0) > 600:
            status[provider] = {
                **value,
                "state": "stale",
                "detail": "采集状态长时间未更新；当前连接情况未知。",
            }
    return {"enabled": config.get("enabled", False), **status}


def standalone_claude_windows(standalone, now):
    """The windows of a standalone Claude reading that can still describe the account at
    `now` (the collector's clock): a value, and a reset still ahead or, without a reset, a
    reading under FRESH_SECONDS old. A window whose reset has passed describes an ended period
    and is never copied into a session's reading, however its time compares."""
    eligible = {}
    for window in standalone["metadata"].get("windows", []):
        if not isinstance(window, dict) or window.get("bucket") not in CLAUDE_WINDOWS:
            continue
        at, reset = window.get("observed_at"), window.get("resets_at")
        if not finite(window.get("remaining")) or not finite(at) or at > now + 2:
            continue
        try:  # the store's own check, so one bad shared window never blocks a session's reading
            _validate_snapshot(
                {
                    "provider": "claude",
                    "source": CLAUDE_SOURCE,
                    "account_key": None,
                    "windows": [window],
                },
                now,
            )
        except TeamError:
            continue
        if finite(reset) and reset > 0:
            if reset <= now:
                continue
        elif now - at >= FRESH_SECONDS:
            continue
        eligible[window["bucket"]] = window
    return eligible


AGY_HOLDER_MAX_BYTES = 131072


def merge_late_claude(stored, own):
    """A session's own callback that is no newer than its stored reading, merged into it.
    Each own window with a value replaces the stored window of its bucket unless the stored
    one was observed later (the session's own wins a tie); every other stored window stays as
    it is, so a callback the row already holds gives back exactly the stored windows."""

    def dated(window):
        return (
            isinstance(window, dict)
            and window.get("remaining") is not None
            and finite(window.get("observed_at"))
        )

    merged, placed = [], set()
    for window in stored:
        bucket = window.get("bucket") if isinstance(window, dict) else None
        mine = own.get(bucket)
        if dated(mine) and (
            not dated(window) or mine["observed_at"] >= window["observed_at"]
        ):
            merged.append(dict(mine))
        else:
            merged.append(window)
        placed.add(bucket)
    merged += [
        dict(own[bucket])
        for bucket in CLAUDE_WINDOWS
        if bucket not in placed and dated(own.get(bucket))
    ]
    return merged


def merge_standalone_claude(own, eligible):
    """Per window, an eligible standalone reading newer than the session's own one replaces it.
    Returns the windows in CLAUDE_WINDOWS order and whether a standalone one was taken."""
    merged, took = [], False
    for bucket in CLAUDE_WINDOWS:
        mine, other = own.get(bucket), eligible.get(bucket)
        at = mine.get("observed_at") if isinstance(mine, dict) else None
        if other is not None and (not finite(at) or other["observed_at"] > at):
            merged.append(dict(other))
            took = True
        elif isinstance(mine, dict):
            merged.append(dict(mine))
        else:
            merged.append({"bucket": bucket, "remaining": None, "resets_at": None})
    return merged, took


class QuotaCollector:
    """Two bounded I/O workers: slow account reads cannot delay local zero events."""

    def __init__(self, store, *, socket_path=None, client_factory=CodexQuotaClient):
        self.store = store
        self.service = QuotaStore(store)
        self.socket_path = Path(
            socket_path
            or Path.home() / ".codex/app-server-control/app-server-control.sock"
        )
        self.client_factory = client_factory
        self.stopping = threading.Event()
        self.threads = []
        self.status_lock = threading.Lock()
        self.status = {}
        self.seen = {}
        self.last_agy_probe_at = None

    def start(self):
        for name, target in (("local", self._local_loop), ("codex", self._codex_loop)):
            thread = threading.Thread(
                name=f"native-quota-{name}", target=target, daemon=True
            )
            self.threads.append(thread)
            thread.start()

    def close(self, timeout=28):
        self.stopping.set()
        deadline = time.monotonic() + timeout
        for thread in self.threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))
        directory = self.store.state / "quota"
        if directory.is_dir():
            atomic_json(
                directory / "runtimes.json",
                {"enabled": False, "updated": time.time(), "runtimes": {}},
            )

    def _status(self, provider, result, detail, **fields):
        with self.status_lock:
            prior = self.status.get(provider, {})
            self.status[provider] = {
                **prior,
                "state": result,
                "detail": detail,
                "checked_at": time.time(),
                **fields,
            }
            try:
                atomic_json(
                    capture_directory(self.store.state) / "status.json", self.status
                )
            except OSError as error:
                logging.error(
                    "Native quota status could not be saved (%s)", type(error).__name__
                )

    def collect_agy(self, *, now=None):
        with readonly_snapshot(self.store.state) as db:
            if db is None or not has_native_quota(db):
                raise ValueError("Native quota schema not installed")
            runtimes = publish_runtimes(db, self.store.state)
        directory = self.store.state / "quota"
        key = (directory / "identity.key").read_bytes()
        captured = rejected = 0
        for path in sorted(directory.glob("agy-*.json"))[:64]:
            try:
                captured += self._ingest_agy_file(path, runtimes, key, now=now)
            except (OSError, ValueError, TypeError, KeyError, TeamError):
                # One damaged/obsolete callback file must not hide another peer's zero.
                rejected += 1
        captured += self._ingest_standalone_agy(directory, now=now)
        captured += self._probe_agy_post_reset(directory, key, now=now)
        detail = (
            "接收原生状态栏数据；重复渲染不等于后端刷新。"
            if captured
            else "已安装采集，等待原生窗口的下一次状态更新。"
        )
        if rejected:
            detail += f" 已跳过 {rejected} 份无效快照，其余继续处理。"
        self._status(
            "agy",
            "warning" if rejected else "ok" if captured else "waiting",
            detail,
            associated=len(runtimes),
            captured=captured,
            rejected=rejected,
        )

    def _agy_holders_dir(self):
        return self.store.state / "quota/holders"

    def _agy_holder_path(self, member_id):
        digest = hashlib.sha256(str(member_id).encode("utf-8")).hexdigest()[:32]
        return self._agy_holders_dir() / f"{digest}.json"

    def _read_agy_holder_entry(self, member_id):
        holders_dir = self._agy_holders_dir()
        if holders_dir.is_symlink() or not holders_dir.is_dir():
            return None
        path = self._agy_holder_path(member_id)
        try:
            raw = read_private_metadata(path, AGY_HOLDER_MAX_BYTES)
        except (FileNotFoundError, OSError, ValueError):
            return None
        if (
            not isinstance(raw, dict)
            or raw.get("version") != 1
            or raw.get("member_id") != member_id
        ):
            return None
        return raw

    def _verified_agy_holders(self, member_id, row, held_windows):
        """Return verified per-bucket holders matching the persisted DB row; unknown -> None."""
        entry = self._read_agy_holder_entry(member_id)
        if not isinstance(entry, dict) or entry.get("account_key") != row["account_key"]:
            return {}
        saved = entry.get("buckets")
        if not isinstance(saved, dict):
            return {}
        verified = {}
        for w in held_windows:
            if not isinstance(w, dict) or not isinstance(w.get("bucket"), str):
                continue
            bucket = w["bucket"]
            rec = saved.get(bucket)
            if not isinstance(rec, dict):
                continue
            holder = rec.get("holder")
            w_at = w.get("observed_at", row["observed_at"])
            fields = rec.get("fields")
            if (
                isinstance(holder, str)
                and holder
                and rec.get("observed_at") == w_at
                and isinstance(fields, list)
                and tuple(fields) == window_quota_fields(w)
            ):
                verified[bucket] = holder
        return verified

    @staticmethod
    def _backfill_agy_holders(held_windows, held_holders, row, value, meta):
        """Establish missing provenance on upgrade only from matching first-hand native data."""
        session_key = meta.get("session_key")
        if not isinstance(session_key, str) or not session_key:
            return held_holders, False
        own_by_bucket = {
            w["bucket"]: w
            for w in meta.get("windows", [])
            if isinstance(w, dict) and isinstance(w.get("bucket"), str)
        }
        verified = dict(held_holders)
        backfilled = False
        for held_w in held_windows:
            if not isinstance(held_w, dict) or not isinstance(held_w.get("bucket"), str):
                continue
            bucket = held_w["bucket"]
            if bucket in verified:
                continue
            inc_w = own_by_bucket.get(bucket)
            if inc_w is None:
                continue
            held_at = held_w.get("observed_at", row["observed_at"])
            inc_at = inc_w.get("observed_at", value["observed_at"])
            if (
                finite(held_at)
                and finite(inc_at)
                and held_at == inc_at
                and window_quota_fields(inc_w) == window_quota_fields(held_w)
            ):
                verified[bucket] = session_key
                backfilled = True
        return verified, backfilled

    def _save_agy_holders(self, member_id, account_key, windows, holders, fallback_at):
        """Persist one member's verified per-bucket holder provenance in an isolated file."""
        quota_dir = self.store.state / "quota"
        if not quota_dir.is_dir():
            return
        holders_dir = self._agy_holders_dir()
        if holders_dir.is_symlink():
            return
        buckets = {}
        for w in windows:
            if not isinstance(w, dict) or not isinstance(w.get("bucket"), str):
                continue
            bucket = w["bucket"]
            holder = holders.get(bucket) if isinstance(holders, dict) else None
            w_at = w.get("observed_at", fallback_at)
            fields = window_quota_fields(w)
            buckets[bucket] = {
                "holder": holder if isinstance(holder, str) and holder else None,
                "observed_at": w_at if finite(w_at) else None,
                "fields": list(fields) if fields is not None else None,
            }
        payload = {
            "version": 1,
            "member_id": member_id,
            "account_key": account_key,
            "buckets": buckets,
        }
        try:
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            return
        if len(encoded) > AGY_HOLDER_MAX_BYTES:
            return
        try:
            holders_dir.mkdir(mode=0o700, exist_ok=True)
            if os.name == "posix":
                os.chmod(holders_dir, 0o700)
            path = self._agy_holder_path(member_id)
            atomic_json(path, payload)
            if os.name == "posix":
                os.chmod(path, 0o600)
        except OSError:
            pass

    def _ingest_agy_file(self, path, runtimes, key, *, now=None):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or (
            os.name == "posix"
            and (info.st_uid != os.getuid() or info.st_mode & 0o022)
        ):
            raise ValueError("Unsafe quota snapshot file")
        value = read_json(path)
        if not isinstance(value, dict):
            raise ValueError("Invalid quota snapshot")
        target = runtimes.get(value.get("runtime"))
        if not target or (value.get("member_id"), value.get("connection")) != (
            target["member_id"],
            target["connection"],
        ):
            return 0
        expected = pseudonym(key, "agy-runtime", value["runtime"])
        if (
            value.get("version") != 1
            or value.get("source_id") != expected
            or path.name != f"agy-{expected}.json"
        ):
            raise ValueError("Quota snapshot association mismatch")
        signature = (
            value.get("observed_at"),
            value.get("received_at"),
            value.get("connection"),
        )
        if self.seen.get(path.name) != signature:
            meta = value["metadata"]
            if not isinstance(meta, dict) or meta.get("provider") != "agy":
                raise ValueError("Unexpected quota source")
            eval_now = time.time() if now is None else now
            with readonly_snapshot(self.store.state) as db:
                row = (
                    db.execute(
                        "SELECT * FROM native_quota_sources WHERE member_id=?",
                        (target["member_id"],),
                    ).fetchone()
                    if db and has_native_quota(db)
                    else None
                )
                model_history = bool(db and has_model_history(db))
                latest_span = (
                    latest_model_span(db, target["member_id"])
                    if model_history
                    else None
                )
            same_identity = (
                row is not None
                and row["association"] == "verified"
                and row["account_key"] == meta.get("account_key")
                and row["session_key"] == meta["session_key"]
            )
            backfilled_holders = False
            if same_identity:
                try:
                    held_windows = json.loads(row["snapshot"]).get("windows", [])
                except (ValueError, TypeError):
                    held_windows = []
                # Only buckets with verified first-hand holder provenance keep Rule 4
                # ownership; standalone/probe/unknown buckets stay conservative (None).
                held_holders = self._verified_agy_holders(
                    target["member_id"], row, held_windows
                )
                if row["source_id"] == expected:
                    held_holders, backfilled_holders = self._backfill_agy_holders(
                        held_windows, held_holders, row, value, meta
                    )
                held_by_bucket = {
                    w["bucket"]: w
                    for w in held_windows
                    if isinstance(w, dict) and isinstance(w.get("bucket"), str)
                }
                inc_windows = meta.get("windows", [])
                fresh_payload = any(
                    isinstance(w, dict)
                    and isinstance(w.get("bucket"), str)
                    and (
                        (hw := held_by_bucket.get(w["bucket"])) is None
                        or window_quota_fields(w) != window_quota_fields(hw)
                    )
                    for w in inc_windows
                ) or (
                    finite(value.get("observed_at"))
                    and finite(row["observed_at"])
                    and value["observed_at"] > row["observed_at"]
                )
                merged_windows, merged_holders, quota_changed = merge_windows(
                    inc_windows,
                    held_windows,
                    incoming_at=value["observed_at"],
                    held_at=row["observed_at"],
                    incoming_session=meta["session_key"],
                    held_holders=held_holders,
                    allow_same_session_rise=True,
                    same_holder_fresh_payload=fresh_payload,
                    now=eval_now,
                )
                merged_windows, merged_holders = bound_windows(
                    merged_windows, merged_holders, eval_now
                )
            else:
                # Account or conversation change never inherits omitted buckets from prior row.
                merged_windows, merged_holders, quota_changed = merge_windows(
                    meta.get("windows", []),
                    [],
                    incoming_at=value["observed_at"],
                    held_at=None,
                    incoming_session=meta["session_key"],
                    held_holders=None,
                    allow_same_session_rise=True,
                    now=eval_now,
                )
            meta_changed = (
                row is None
                or row["association"] != "verified"
                or row["source_id"] != expected
                or row["connection"] != value["connection"]
                or row["session_key"] != meta["session_key"]
                or row["account_key"] != meta.get("account_key")
                or row["model"] != meta["model"]
            )
            has_model = bool(str(meta.get("model") or "").strip())
            if model_history:
                model_time_advances = has_model and (
                    latest_span is None
                    or (latest_span["provider"], latest_span["session_key"])
                    != ("agy", meta["session_key"])
                    or latest_span["model"] != meta["model"]
                    or value["received_at"] > latest_span["last_at"]
                )
            else:
                model_time_advances = (
                    row is not None
                    and has_model
                    and value["received_at"] > row["received_at"]
                )
            if not quota_changed and not meta_changed and not model_time_advances:
                if backfilled_holders:
                    self._save_agy_holders(
                        target["member_id"],
                        meta.get("account_key"),
                        held_windows,
                        held_holders,
                        row["observed_at"],
                    )
                self.seen[path.name] = signature
                return 1
            merged_meta = {**meta, "windows": merged_windows}
            observed = max(
                (w["observed_at"] for w in merged_windows if finite(w.get("observed_at"))),
                default=(
                    row["observed_at"]
                    if same_identity and not quota_changed
                    else value["observed_at"]
                ),
            )
            recv_candidates = [observed]
            if finite(value["received_at"]) and 0 <= value["received_at"] <= eval_now + 2:
                recv_candidates.append(value["received_at"])
            if same_identity and finite(row["received_at"]) and row["received_at"] <= eval_now + 2:
                recv_candidates.append(row["received_at"])
            received = max(recv_candidates)
            accepted = self.service.ingest(
                target["member_id"],
                expected,
                value["connection"],
                meta["session_key"],
                meta["model"],
                merged_meta,
                observed,
                received,
                now=eval_now,
                model_at=value["received_at"],  # this session's own statusline callback
            )
            if accepted:
                self._save_agy_holders(
                    target["member_id"],
                    meta.get("account_key"),
                    merged_windows,
                    merged_holders,
                    observed,
                )
            self.seen[path.name] = signature
        return 1

    def _ingest_standalone_agy(self, directory, *, now=None):
        path = directory / "standalone-agy.json"
        if not path.exists():
            return 0
        try:
            raw = read_private_metadata(path, STANDALONE_AGY_MAX_BYTES)
        except (FileNotFoundError, OSError, ValueError):
            return 0
        accounts = raw.get("accounts") if isinstance(raw, dict) else None
        if not isinstance(accounts, dict) or not accounts:
            return 0
        eval_now = time.time() if now is None else now
        with readonly_snapshot(self.store.state) as db:
            if db is None or not has_native_quota(db):
                return 0
            enrolled = db.execute(
                """SELECT s.* FROM native_quota_sources s WHERE s.provider='agy'
                   AND s.association='verified' AND s.account_key IS NOT NULL
                   AND EXISTS(SELECT 1 FROM peer_members pm JOIN peer_teams t ON t.id=pm.team_id
                       WHERE pm.member_id=s.member_id AND pm.state='active' AND t.state IN ('active','paused'))"""
            ).fetchall()
        updated = 0
        for row in enrolled:
            entry = accounts.get(row["account_key"])
            if not isinstance(entry, dict):
                continue
            observed = entry.get("observed_at")
            received = entry.get("received_at")
            meta = entry.get("metadata")
            if (
                not finite(observed)
                or not finite(received)
                or not isinstance(meta, dict)
            ):
                continue
            try:
                held_windows = json.loads(row["snapshot"]).get("windows", [])
            except (ValueError, TypeError):
                held_windows = []
            valid_incoming = []
            for w in meta.get("windows", []):
                if not isinstance(w, dict):
                    continue
                clean_w = {k: v for k, v in w.items() if k != "session_key"}
                try:
                    _validate_snapshot(
                        {
                            "provider": "agy",
                            "source": meta.get("source", "agy native statusline"),
                            "account_key": row["account_key"],
                            "windows": [clean_w],
                        },
                        eval_now,
                    )
                except TeamError:
                    continue
                valid_incoming.append(clean_w)
            held_holders = self._verified_agy_holders(
                row["member_id"], row, held_windows
            )
            # Standalone imports can never claim the enrolled session's own holder identity.
            raw_inc_holders = entry.get("holders") if isinstance(entry.get("holders"), dict) else {}
            inc_holders = {
                b: h
                for b, h in raw_inc_holders.items()
                if isinstance(h, str) and h and h != row["session_key"]
            }
            changed_at = entry.get("changed_at")
            fresh_payload = finite(changed_at) and changed_at == observed
            merged_windows, merged_holders, quota_changed = merge_windows(
                valid_incoming,
                held_windows,
                incoming_at=observed,
                held_at=row["observed_at"],
                incoming_session=None,
                incoming_holders=inc_holders,
                held_holders=held_holders,
                # Allow a standalone holder's own genuine top-up (Rule 4) while keeping
                # row["session_key"] stripped from inc_holders so #2266(2) stays closed.
                allow_same_session_rise=True,
                same_holder_fresh_payload=fresh_payload,
                now=eval_now,
            )
            merged_windows, merged_holders = bound_windows(
                merged_windows, merged_holders, eval_now
            )
            if not quota_changed:
                continue
            new_observed = max(
                (w["observed_at"] for w in merged_windows if finite(w.get("observed_at"))),
                default=row["observed_at"],
            )
            recv_candidates = [row["received_at"], new_observed]
            if finite(received) and 0 <= received <= eval_now + 2:
                recv_candidates.append(received)
            new_received = max(recv_candidates)
            merged_meta = {
                "provider": "agy",
                "source": meta.get("source", "agy native statusline"),
                "account_key": row["account_key"],
                "session_key": row["session_key"],
                "model": row["model"],
                "windows": merged_windows,
            }
            try:
                accepted = self.service.ingest(
                    row["member_id"],
                    row["source_id"],
                    row["connection"],
                    row["session_key"],
                    row["model"],
                    merged_meta,
                    new_observed,
                    new_received,
                    now=eval_now,
                )
                if accepted:
                    self._save_agy_holders(
                        row["member_id"],
                        row["account_key"],
                        merged_windows,
                        merged_holders,
                        new_observed,
                    )
                updated += 1
            except (OSError, ValueError, TypeError, KeyError, TeamError):
                continue
        return updated

    @staticmethod
    def _find_agy_binary():
        if os.name == "nt":
            return shutil.which("agy.exe") or shutil.which("agy.cmd")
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
        return None

    @staticmethod
    def _run_agy_usage_json(agy_bin, timeout=10):
        proc = subprocess.Popen(
            [agy_bin, "usage", "--json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env=os.environ.copy(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            stdout, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return None
        if proc.returncode != 0 or not stdout.strip():
            return None
        raw = stdout.strip()
        for candidate in (
            raw,
            *(
                line.strip()
                for line in reversed(raw.splitlines())
                if line.strip().startswith("{")
            ),
        ):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
        return None

    def _probe_agy_post_reset(self, directory, key, *, now=None):
        """Throttled non-model `agy usage --json` probe only when an active AGY member passed reset."""
        eval_now = time.time() if now is None else now
        if self.last_agy_probe_at is not None and eval_now - self.last_agy_probe_at < 120:
            return 0
        with readonly_snapshot(self.store.state) as db:
            if db is None or not has_native_quota(db):
                return 0
            rows = db.execute(
                """SELECT s.*, p.posture AS policy_posture, p.resets_at AS policy_reset,
                          p.evidence_at AS policy_evidence_at, p.blocking_windows AS policy_blocking_windows
                   FROM native_quota_sources s
                   LEFT JOIN native_quota_policy p ON p.member_id=s.member_id
                   WHERE s.provider='agy' AND s.association='verified'
                   AND EXISTS(SELECT 1 FROM peer_members pm JOIN peer_teams t ON t.id=pm.team_id
                       WHERE pm.member_id=s.member_id AND pm.state='active' AND t.state IN ('active','paused'))"""
            ).fetchall()
            if not rows:
                return 0
            waiting = []
            distinct_accounts = {r["account_key"] for r in rows if r["account_key"]}
            for row in rows:
                av = read_availability(db, row["member_id"], now=eval_now)
                try:
                    row_windows = json.loads(row["snapshot"]).get("windows", [])
                except (ValueError, TypeError):
                    row_windows = []
                needs_probe = False
                if av["status"] == "cooldown" and av["resume_due"]:
                    needs_probe = True
                elif (
                    row["policy_posture"] == "cooldown"
                    and finite(row["policy_reset"])
                    and 0 < row["policy_reset"] <= eval_now
                ):
                    try:
                        blocking = set(
                            current_blocking(
                                json.loads(row["policy_blocking_windows"] or "[]"),
                                "agy",
                                row["model"],
                            )
                        )
                    except (ValueError, TypeError):
                        blocking = set()
                    if blocking:
                        by_bucket = {
                            w["bucket"]: w
                            for w in row_windows
                            if isinstance(w, dict) and isinstance(w.get("bucket"), str)
                        }
                        for bucket in blocking:
                            bw = by_bucket.get(bucket)
                            bw_at = (
                                bw.get("observed_at", row["observed_at"])
                                if bw is not None
                                else row["policy_evidence_at"]
                            )
                            if finite(bw_at) and bw_at < row["policy_reset"]:
                                needs_probe = True
                                break
                    elif (
                        finite(row["policy_evidence_at"])
                        and row["policy_evidence_at"] < row["policy_reset"]
                    ) or row["observed_at"] < row["policy_reset"]:
                        needs_probe = True
                if not needs_probe:
                    for w in row_windows:
                        if not isinstance(w, dict):
                            continue
                        rst = w.get("resets_at")
                        rem = w.get("remaining")
                        w_at = w.get("observed_at", row["observed_at"])
                        if (
                            applicable(w, "agy", row["model"])
                            and finite(rst)
                            and 0 < rst <= eval_now
                            and finite(w_at)
                            and w_at < rst
                            and (rem is None or rem <= 14)
                        ):
                            needs_probe = True
                            break
                if needs_probe:
                    waiting.append(row)
        if not waiting:
            return 0
        self.last_agy_probe_at = eval_now
        agy_bin = self._find_agy_binary()
        if not agy_bin:
            return 0
        data = self._run_agy_usage_json(agy_bin)
        if not isinstance(data, dict):
            return 0
        cmd_data = (data.get("command") or {}).get("data")
        cmd_data = cmd_data if isinstance(cmd_data, dict) else data
        groups = cmd_data.get("groups")
        if not isinstance(groups, list) or not groups:
            return 0
        email = text(cmd_data.get("email") or data.get("email"), 254).casefold()
        probed_account = (
            pseudonym(key, "agy-account", email)
            if email
            else (next(iter(distinct_accounts)) if len(distinct_accounts) == 1 else None)
        )
        if not probed_account:
            return 0
        windows_by_bucket = {}
        for group in groups:
            if not isinstance(group, dict):
                continue
            for item in group.get("buckets") or []:
                if not isinstance(item, dict):
                    continue
                bucket = text(item.get("id") or item.get("bucket"))
                if not bucket:
                    continue
                frac, amount = item.get("remaining_fraction"), item.get("remaining_amount")
                windows_by_bucket[bucket] = {
                    "bucket": bucket,
                    "remaining": frac * 100
                    if finite(frac) and 0 <= frac <= 1
                    else None,
                    "amount": amount if finite(amount) and amount >= 0 else None,
                    "resets_at": timestamp(item.get("reset_time")),
                    "disabled": item.get("disabled") is True,
                }
        if not windows_by_bucket:
            return 0
        probe_stamp = time.time() if now is None else now
        probed_windows = [
            {**windows_by_bucket[k], "observed_at": probe_stamp}
            for k in sorted(windows_by_bucket)
        ]
        updated = 0
        for row in waiting:
            if row["account_key"] != probed_account:
                continue
            try:
                held_windows = json.loads(row["snapshot"]).get("windows", [])
            except (ValueError, TypeError):
                held_windows = []
            held_holders = self._verified_agy_holders(
                row["member_id"], row, held_windows
            )
            merged_windows, merged_holders, quota_changed = merge_windows(
                probed_windows,
                held_windows,
                incoming_at=probe_stamp,
                held_at=row["observed_at"],
                incoming_session=None,
                held_holders=held_holders,
                allow_same_session_rise=False,
                now=probe_stamp,
            )
            merged_windows, merged_holders = bound_windows(
                merged_windows, merged_holders, probe_stamp
            )
            if not quota_changed:
                continue
            new_observed = max(
                (w["observed_at"] for w in merged_windows if finite(w.get("observed_at"))),
                default=probe_stamp,
            )
            meta = {
                "provider": "agy",
                "source": "agy native statusline",
                "account_key": probed_account,
                "session_key": row["session_key"],
                "model": row["model"],
                "windows": merged_windows,
            }
            try:
                accepted = self.service.ingest(
                    row["member_id"],
                    row["source_id"],
                    row["connection"],
                    row["session_key"],
                    row["model"],
                    meta,
                    new_observed,
                    max(probe_stamp, row["received_at"], new_observed),
                    now=probe_stamp,
                )
                if accepted:
                    self._save_agy_holders(
                        row["member_id"],
                        probed_account,
                        merged_windows,
                        merged_holders,
                        new_observed,
                    )
                updated += 1
            except (OSError, ValueError, TypeError, KeyError, TeamError):
                continue
        return updated

    def collect_codex(self):
        with readonly_snapshot(self.store.state) as db:
            if db is None or not has_native_quota(db):
                raise ValueError("Native quota schema not installed")
            members = [
                dict(r)
                for r in db.execute("""SELECT m.id,m.native_id FROM members m WHERE m.provider='codex'
                AND EXISTS(SELECT 1 FROM peer_members pm JOIN peer_teams t ON t.id=pm.team_id
                    WHERE pm.member_id=m.id AND pm.state='active' AND t.state IN ('active','paused')) ORDER BY m.id LIMIT 32""")
            ]
        if not members:
            self._status(
                "codex", "waiting", "没有需要采集的活动 Codex 成员。", associated=0
            )
            return
        directory = capture_directory(self.store.state)
        key = (directory / "identity.key").read_bytes()
        metadata, bindings = self.client_factory(self.socket_path).read(members, key)
        now = time.time()
        # The local socket instance prevents an unrelated daemon replacement from
        # silently inheriting a previous connection association. When stdio fallback
        # runs without a control socket file, bind to a dedicated stdio runtime tag.
        try:
            info = self.socket_path.stat()
            runtime_tag = f"{self.socket_path}:{info.st_ino}:{info.st_mtime_ns}"
        except FileNotFoundError:
            runtime_tag = f"{self.socket_path}:stdio"
        connection = pseudonym(key, "codex-runtime", runtime_tag)
        for item in bindings:
            self.service.ingest(
                item["member_id"],
                "codex-" + item["session_key"],
                connection,
                item["session_key"],
                item["model"],
                metadata,
                now,
                now,
                model_at=now,  # read from this session's own native client just now
            )
        self._status(
            "codex",
            "ok",
            "已通过原生客户端读取额度；未调用模型。",
            associated=len(bindings),
            last_success=now,
        )

    def collect_claude(self, *, now=None):
        eval_now = time.time() if now is None else now
        with readonly_snapshot(self.store.state) as db:
            if db is None or not has_native_quota(db):
                raise ValueError("Native quota schema not installed")
            members = db.execute(CLAUDE_TARGETS).fetchall()
            existing_rows = {
                r["member_id"]: r
                for r in db.execute(
                    "SELECT * FROM native_quota_sources WHERE provider='claude'"
                ).fetchall()
            }
            model_history = has_model_history(db)
            existing_spans = (
                {
                    m["id"]: latest_model_span(db, m["id"])
                    for m in members
                }
                if model_history
                else {}
            )
        directory = self.store.state / "quota"
        key = (directory / "identity.key").read_bytes()
        standalone, eligible = self._standalone_claude(directory, members, eval_now)
        eligible_windows = list(eligible.values())
        captured = rejected = 0
        for member in members:
            digest = pseudonym(key, "claude-session", member["native_id"])
            path = directory / f"claude-{digest}.json"
            try:
                value = read_observation(path, member["id"], digest)
                signature = (member["id"], value["received_at"])
                row = existing_rows.get(member["id"])
                latest_span = existing_spans.get(member["id"])
                own_windows = [
                    w
                    for w in value["metadata"].get("windows", [])
                    if isinstance(w, dict) and w.get("bucket") in CLAUDE_WINDOWS
                ]
                has_model = bool(str(value.get("model") or "").strip())
                if model_history:
                    model_advances = has_model and (
                        latest_span is None
                        or (latest_span["provider"], latest_span["session_key"])
                        != ("claude", digest)
                        or latest_span["model"] != value["model"]
                        or value["received_at"] > latest_span["last_at"]
                    )
                else:
                    model_advances = (
                        row is not None
                        and has_model
                        and (
                            value["model"] != row["model"]
                            or value["received_at"] > row["received_at"]
                        )
                    )
                if (
                    self.seen.get(path.name) != signature
                    and row is not None
                    and row["association"] == "verified"
                    and row["source_id"] == "claude-" + digest
                    and value["received_at"] <= row["received_at"]
                ):
                    # Not newer than the stored reading: either a replay after restart or
                    # a first-hand sample arriving at/before a shared reading's timestamp.
                    # Merge window-by-window into stored windows so replays write nothing
                    # while genuinely newer/stricter own windows or model updates apply.
                    try:
                        stored = [
                            w
                            for w in json.loads(row["snapshot"]).get("windows", [])
                            if isinstance(w, dict) and w.get("bucket") in CLAUDE_WINDOWS
                        ]
                    except (ValueError, TypeError, KeyError):
                        stored = []
                    merged, _, quota_changed = merge_windows(
                        own_windows,
                        stored,
                        incoming_at=value["observed_at"],
                        held_at=row["observed_at"],
                        allow_same_session_rise=False,
                        now=eval_now,
                        bucket_order=CLAUDE_WINDOWS,
                        keep_empty_buckets=True,
                    )
                    if quota_changed or model_advances:
                        observed = max(
                            [row["observed_at"]]
                            + [
                                w["observed_at"]
                                for w in merged
                                if finite(w.get("observed_at"))
                            ]
                        )
                        self.service.ingest(
                            member["id"],
                            "claude-" + digest,
                            digest,
                            digest,
                            value["model"],
                            {**value["metadata"], "windows": merged},
                            observed,
                            row["received_at"],
                            now=eval_now,
                            model_at=value["received_at"],
                        )
                    self.seen[path.name] = signature
                if self.seen.get(path.name) != signature:
                    meta = value["metadata"]
                    observed, received = value["observed_at"], value["received_at"]
                    # A valid shared-account window joins the session's own reading in the
                    # same write, so a repaint never drops it and a restart changes nothing.
                    if eligible_windows:
                        merged, _, took = merge_windows(
                            eligible_windows,
                            own_windows,
                            incoming_at=standalone["observed_at"],
                            held_at=observed,
                            allow_same_session_rise=False,
                            now=eval_now,
                            bucket_order=CLAUDE_WINDOWS,
                            keep_empty_buckets=True,
                        )
                        if took:
                            meta = {**meta, "windows": merged}
                            observed = max(
                                [observed]
                                + [
                                    w["observed_at"]
                                    for w in merged
                                    if finite(w.get("observed_at"))
                                ]
                            )
                            received = max(received, observed)
                    same_as_db = (
                        row is not None
                        and row["association"] == "verified"
                        and row["source_id"] == "claude-" + digest
                        and row["connection"] == digest
                        and row["session_key"] == digest
                        and row["model"] == value["model"]
                        and row["observed_at"] == observed
                        and received <= row["received_at"]
                        and json.loads(row["snapshot"]) == meta
                        and not model_advances
                    )
                    if not same_as_db:
                        self.service.ingest(
                            member["id"],
                            "claude-" + digest,
                            digest,
                            digest,
                            value["model"],
                            meta,
                            observed,
                            received,
                            now=eval_now,
                            # The callback time: observed_at keeps the quota windows' time,
                            # which does not move when only the model changes.
                            model_at=value["received_at"],
                        )
                    self.seen[path.name] = signature
                captured += 1
            except FileNotFoundError:
                continue
            except (OSError, ValueError, TypeError, KeyError):
                rejected += 1
        captured += self._ingest_standalone_claude(
            standalone, eligible, members, key, now=eval_now
        )
        detail = (
            f"{len(members)} 个已登记会话，{captured} 个已收到原生状态栏快照。"
            if members
            else "等待 Claude Code 会话登记。"
        )
        if rejected:
            detail += f"有 {rejected} 份快照未通过校验。"
        with readonly_snapshot(self.store.state) as db:
            account = shared_claude_account(self.store.state, db, now=eval_now)
        account_error = (account or {}).get("error")
        if account_error:
            detail += " " + account_error
        self._status(
            "claude",
            "warning" if rejected or account_error else "ok" if captured else "waiting",
            detail,
            associated=len(members),
            captured=captured,
            rejected=rejected,
            shared_account=claude_display_sources(account),
        )

    def _standalone_claude(self, directory, members, now):
        """The machine-shared standalone Claude reading and its windows still eligible at `now`."""
        if not members or parse_shared_claude(self.store.state) != ("machine",):
            return None, {}
        path = directory / "standalone-claude.json"
        if not path.exists():
            return None, {}
        try:
            standalone = read_standalone_observation(path)
            return standalone, standalone_claude_windows(standalone, now)
        except (FileNotFoundError, OSError, ValueError, TypeError, KeyError):
            return None, {}

    def _ingest_standalone_claude(self, standalone, eligible, members, key, *, now=None):
        """Bring each enrolled Claude row up to date with the eligible standalone windows.
        Decided from the stored row alone, so a fresh collector after a restart and a second
        pass write nothing when the rows already hold them."""
        if standalone is None or not eligible:
            return 0
        eval_now = time.time() if now is None else now
        eligible_windows = list(eligible.values())
        with readonly_snapshot(self.store.state) as db:
            existing_rows = {
                r["member_id"]: r
                for r in db.execute(
                    "SELECT * FROM native_quota_sources WHERE provider='claude'"
                ).fetchall()
            } if db else {}
        updated = 0
        for member in members:
            member_id = member["id"]
            digest = pseudonym(key, "claude-session", member["native_id"])
            own = existing_rows.get(member_id)
            own_windows = []
            if own and own["association"] == "verified":
                try:
                    own_windows = [
                        w
                        for w in json.loads(own["snapshot"]).get("windows", [])
                        if isinstance(w, dict) and w.get("bucket") in CLAUDE_WINDOWS
                    ]
                except (ValueError, TypeError, KeyError):
                    own_windows = []
            elif own and own["association"] != "verified":
                continue
            merged, _, took = merge_windows(
                eligible_windows,
                own_windows,
                incoming_at=standalone["observed_at"],
                held_at=own["observed_at"] if own else None,
                allow_same_session_rise=False,
                now=eval_now,
                bucket_order=CLAUDE_WINDOWS,
                keep_empty_buckets=True,
            )
            if not took:
                continue
            observed = max(
                (w["observed_at"] for w in merged if finite(w.get("observed_at"))),
                default=standalone["observed_at"],
            )
            recv_candidates = [own["received_at"] if own else 0, observed]
            if finite(standalone["received_at"]) and 0 <= standalone["received_at"] <= eval_now + 2:
                recv_candidates.append(standalone["received_at"])
            received = max(recv_candidates)
            model = own["model"] if own and own["model"] else standalone.get("model", "")
            meta = {
                "provider": "claude",
                "source": standalone["metadata"]["source"],
                "account_key": None,
                "windows": merged,
            }
            try:
                self.service.ingest(
                    member_id,
                    own["source_id"] if own else "claude-" + digest,
                    own["connection"] if own else digest,
                    own["session_key"] if own else digest,
                    model,
                    meta,
                    observed,
                    received,
                    now=eval_now,
                )
                updated += 1
            except (OSError, ValueError, TypeError, KeyError, TeamError):
                continue
        return updated

    def _local_loop(self):
        while not self.stopping.is_set():
            try:
                config = configuration(self.store.state)
                if config["enabled"]:
                    try:
                        self.collect_claude()
                    except Exception as error:
                        self._status(
                            "claude",
                            "error",
                            f"状态栏采集失败（{type(error).__name__}）。",
                        )
                    try:
                        self.collect_agy()
                    except Exception as error:
                        self._status(
                            "agy",
                            "error",
                            f"本地采集失败（{type(error).__name__}）；保留旧记录并标明过期。",
                        )
                    # Freshness and latched restrictions advance even when input fails.
                    self.service.reconcile(
                        threshold=config["warning_percent"],
                        include_claude=config["manage_claude"],
                    )
                    Recovery(self.store).reconcile()
            except Exception as error:
                # Raw native payloads and exception messages never enter service logs.
                self._status(
                    "agy",
                    "error",
                    f"本地采集失败（{type(error).__name__}）；保留旧记录并标明过期。",
                )
            self.stopping.wait(5)

    def _codex_loop(self):
        failures = 0
        while not self.stopping.is_set():
            delay = 5
            try:
                config = configuration(self.store.state)
                if config["enabled"]:
                    self.collect_codex()
                    self.service.reconcile(
                        threshold=config["warning_percent"],
                        include_claude=config["manage_claude"],
                    )
                    failures = 0
                    delay = 60
            except Exception as error:
                failures += 1
                delay = min(60 * 2 ** min(failures - 1, 3), 480)
                self._status(
                    "codex",
                    "error",
                    f"原生额度读取失败（{type(error).__name__}）；不会把网络或登录错误判为额度耗尽。",
                )
            self.stopping.wait(delay)
