"""Split-horizon quota evaluation (Weekly 14%/7%/1%, 5h 7%/1%) and dual-channel proactive session alerts.

Tracks dynamically shifting provider reset timestamps per bucket without spamming duplicate alerts.
"""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from .availability import read_availability
from .file_locks import acquire_exclusive_nowait
from .claude_quota import (
    WINDOWS as CLAUDE_WINDOWS,
    read_observation,
    read_private_metadata,
    read_standalone_observation,
)
from .quota_capture import (
    STANDALONE_AGY_MAX_BYTES,
    atomic_json,
    finite,
    pseudonym,
    read_json,
    text,
    window_ended,
)
from .quota_store import applicable, native_member_view, parse_shared_claude
from .schema import available, has_native_quota
from .store import conversation_uuid

TIER_RANKS = {"reserve": 1, "conserve": 2, "critical": 3}


def window_horizon(provider, window, *, observed_at=None):
    """Classify a quota bucket into 'weekly' (strategic multi-day budget) or '5h' (short burst window)."""
    bucket = (window.get("bucket") or "").casefold()
    duration = window.get("duration_minutes")
    if type(duration) in (int, float) and finite(duration) and duration > 0:
        return "weekly" if duration >= 1440 else "5h"
    if any(token in bucket for token in ("weekly", "seven_day", "7d", "week")):
        return "weekly"
    if any(token in bucket for token in ("5h", "five_hour", "five-hour", "hour")):
        return "5h"
    reset = window.get("resets_at")
    ref = window.get("observed_at") if finite(window.get("observed_at")) else observed_at
    if finite(reset) and finite(ref) and reset - ref > 6 * 3600:
        return "weekly"
    if provider == "codex" and bucket.endswith("/primary"):
        return "weekly"
    return "5h"


def evaluate_window_tier(
    horizon,
    remaining,
    *,
    reserve_percent=14,
    warning_percent=7,
    critical_percent=1,
):
    """Apply Weekly (14%/7%/1%) vs 5h (7%/1%) watermark policy."""
    if not finite(remaining) or remaining < 0:
        return None
    if critical_percent > 0 and remaining <= critical_percent:
        return "critical"
    if warning_percent > 0 and remaining <= warning_percent:
        return "conserve"
    if horizon == "weekly" and reserve_percent > 0 and remaining <= reserve_percent:
        return "reserve"
    return None


def _format_reset(resets_at):
    if not finite(resets_at) or resets_at <= 0:
        return "待原生客户端动态刷新确认"
    return time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(resets_at))


def _read_config(state):
    try:
        raw = read_json(Path(state) / "quota/config.json", 4096)
    except (FileNotFoundError, OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return None
    warning = raw.get("warning_percent", 10)
    reserve = raw.get("reserve_percent", 0)
    critical = raw.get("critical_percent", 0)
    return {
        "warning_percent": warning if finite(warning) and 0 <= warning <= 30 else 10,
        "reserve_percent": reserve if finite(reserve) and 0 <= reserve <= 50 else 0,
        "critical_percent": critical if finite(critical) and 0 <= critical <= 15 else 0,
    }


def _should_emit_and_record(
    state,
    consumer_key,
    bucket,
    tier,
    remaining,
    resets_at,
    stamp,
    *,
    repeat_critical=False,
):
    """Deduplicate alerts per (consumer, bucket) while adapting to dynamic resets_at shifts."""
    directory = Path(state) / "quota"
    if not directory.is_dir():
        return False, False
    path = directory / "alert-dedup.json"
    lock_path = path.with_suffix(".lock")
    if lock_path.is_symlink():
        return False, False

    def _process(entries):
        key = f"{consumer_key}:{bucket}"
        prior = entries.get(key) if isinstance(entries.get(key), dict) else None
        if tier is None:
            if key in entries:
                entries.pop(key, None)
                return False, False, True
            return False, False, False
        rank = TIER_RANKS[tier]
        prior_rank = prior.get("rank", 0) if prior else 0
        prior_reset = prior.get("resets_at") if prior else None
        prior_at = prior.get("alerted_at", 0) if prior else 0
        # Detect a rolled-over reset cycle when the previous reset passed and a new horizon appeared.
        if (
            finite(prior_reset)
            and prior_reset > 0
            and stamp >= prior_reset
            and finite(resets_at)
            and resets_at > prior_reset + 300
        ):
            prior_rank = 0
        reset_shifted = (
            prior is not None
            and prior_rank > 0
            and finite(prior_reset)
            and finite(resets_at)
            and abs(resets_at - prior_reset) >= 900
        )
        emit = False
        if rank > prior_rank:
            emit = True
        elif reset_shifted and stamp - prior_at >= 60:
            emit = True
        elif (
            tier == "critical"
            and repeat_critical
            and stamp - prior_at >= 90
        ):
            emit = True
        changed = False
        if emit:
            entries[key] = {
                "rank": rank,
                "tier": tier,
                "remaining": round(float(remaining), 2),
                "resets_at": resets_at if finite(resets_at) else None,
                "alerted_at": stamp,
            }
            changed = True
        elif prior and finite(resets_at) and prior_reset != resets_at:
            # Keep tracking live sliding/updated reset times silently between tiers.
            prior["resets_at"] = resets_at
            changed = True
        return emit, reset_shifted, changed

    try:
        fd = os.open(
            lock_path,
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(fd, "r+b") as lock:
            try:
                acquire_exclusive_nowait(lock)
            except BlockingIOError:
                return False, False
            try:
                data = read_json(path, 131072)
                entries = (
                    data.get("entries")
                    if isinstance(data, dict)
                    and isinstance(data.get("entries"), dict)
                    else {}
                )
            except (FileNotFoundError, OSError, ValueError):
                entries = {}
            emit, shifted, changed = _process(entries)
            if changed:
                if len(entries) > 256:
                    entries = dict(
                        sorted(
                            entries.items(),
                            key=lambda item: item[1].get("alerted_at", 0),
                            reverse=True,
                        )[:192]
                    )
                atomic_json(path, {"version": 1, "entries": entries})
            return emit, shifted
    except OSError:
        return False, False


def select_alert_candidate(provider, windows, config, stamp, *, observed_at=None):
    """Choose the most urgent active tier across applicable windows (critical > conserve > reserve)."""
    best = None
    clear_buckets = []
    for window in windows:
        if not isinstance(window, dict) or window.get("disabled") or not window.get("applies", True):
            continue
        remaining = window.get("remaining")
        if not finite(remaining):
            continue
        reset = window.get("resets_at")
        # Ignore windows whose reset has already elapsed while waiting for post-reset refresh.
        if finite(reset) and reset > 0 and stamp >= reset:
            continue
        w_obs = window.get("observed_at") if finite(window.get("observed_at")) else observed_at
        if window.get("stale") and not (finite(reset) and reset > stamp):
            continue
        horizon = window_horizon(provider, window, observed_at=w_obs)
        tier = evaluate_window_tier(
            horizon,
            remaining,
            reserve_percent=config["reserve_percent"],
            warning_percent=config["warning_percent"],
            critical_percent=config["critical_percent"],
        )
        if tier is None:
            clear_buckets.append(window["bucket"])
            continue
        rank = TIER_RANKS[tier]
        candidate = (
            rank,
            1 if horizon == "weekly" else 0,
            -float(remaining),
            {
                "tier": tier,
                "horizon": horizon,
                "bucket": window["bucket"],
                "remaining_percent": round(float(remaining), 2),
                "resets_at": reset if finite(reset) and reset > 0 else None,
            },
        )
        if best is None or candidate[:3] > best[:3]:
            best = candidate
    return (best[3] if best else None), clear_buckets


def _build_mcp_instruction(alert, reset_shifted=False):
    tier = alert["tier"]
    horizon_label = "Weekly (7d)" if alert["horizon"] == "weekly" else "5h burst"
    rem = f"{alert['remaining_percent']:g}%"
    reset_str = _format_reset(alert["resets_at"])
    shift_note = "（注意：重置时间已随最新原生读数动态更新）" if reset_shifted else ""
    if tier == "critical":
        resume_arg = (
            f"resume_after={alert['resets_at']}"
            if alert["resets_at"] is not None
            else "resume_after=None"
        )
        return (
            f"CRITICAL QUOTA ALERT: {horizon_label} bucket '{alert['bucket']}' is at {rem} (<=1%), "
            f"dynamically resetting at {reset_str}{shift_note}. Before hitting 0% API cutoff, "
            f"immediately save your checkpoint (update peer_board, and peer_task_release or peer_task_report "
            f"if holding an in-flight task), post a concise proactive quota notice to your team/user, "
            f"and call team_availability(status='cooldown', {resume_arg}, reason=...) so post-reset recovery can wake you automatically."
        )
    if tier == "conserve":
        return (
            f"CONSERVE QUOTA ALERT: {horizon_label} bucket '{alert['bucket']}' is at {rem} (<=7%), "
            f"dynamically resetting at {reset_str}{shift_note}. Proactively mention this low-quota status once "
            f"to the user/board, minimize non-essential steps, and checkpoint progress early."
        )
    return (
        f"RESERVE QUOTA NOTICE: Weekly bucket '{alert['bucket']}' is at {rem} (<=14% 1-day reserve), "
        f"dynamically resetting at {reset_str}{shift_note}. Proactively note this reserve status once; "
        f"background/non-primary team task dispatch is paused to preserve interactive quota."
    )


def attach_mcp_quota_alert(state, member_id, result, *, now=None):
    """Attach a deduplicated proactive quota_alert to MCP tool responses when crossing 14%/7%/1%."""
    if not isinstance(result, dict):
        return result
    stamp = time.time() if now is None else now
    config = _read_config(state)
    if not config or (
        config["reserve_percent"] <= 0
        and config["warning_percent"] <= 0
        and config["critical_percent"] <= 0
    ):
        return result
    ledger = Path(state) / "team.sqlite3"
    if not ledger.is_file():
        return result
    try:
        with closing(
            sqlite3.connect(
                ledger.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1
            )
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if not available(db) or not has_native_quota(db):
                return result
            view = native_member_view(db, member_id, now=stamp, state=state)
            if not view or view.get("association") != "verified":
                return result
            availability = read_availability(db, member_id, now=stamp)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return result
    alert, clear_buckets = select_alert_candidate(
        view["provider"],
        view["windows"],
        config,
        stamp,
        observed_at=view.get("observed_at"),
    )
    consumer = f"mcp:{member_id}"
    for bucket in clear_buckets:
        _should_emit_and_record(state, consumer, bucket, None, None, None, stamp)
    if alert is None:
        return result
    emit, shifted = _should_emit_and_record(
        state,
        consumer,
        alert["bucket"],
        alert["tier"],
        alert["remaining_percent"],
        alert["resets_at"],
        stamp,
        repeat_critical=not availability.get("held", False),
    )
    if not emit:
        return result
    return {
        **result,
        "quota_alert": {
            **alert,
            "resets_at_local": _format_reset(alert["resets_at"]),
            "reset_time_shifted": shifted,
            "proactive_action": _build_mcp_instruction(alert, reset_shifted=shifted),
        },
    }


def _standalone_hook_message(provider_label, alert, shifted):
    tier = alert["tier"]
    horizon_label = "周额度 (Weekly)" if alert["horizon"] == "weekly" else "5h 窗口"
    rem = f"{alert['remaining_percent']:g}%"
    reset_str = _format_reset(alert["resets_at"])
    shift_note = "（重置时间已动态更新）" if shifted else ""
    if tier == "critical":
        return (
            f"[Native Quota Critical Alert] 当前 {provider_label} {horizon_label}（{alert['bucket']}）仅剩 {rem}（<=1%），"
            f"动态重置时间：{reset_str}{shift_note}。请在回复开头简短主动提醒用户额度即将触底，优先保存当前修改/检查点，避免长耗时操作中途被切断。"
        )
    if tier == "conserve":
        return (
            f"[Native Quota Conserve Alert] 当前 {provider_label} {horizon_label}（{alert['bucket']}）剩余 {rem}（<=7% 节约水位），"
            f"动态重置时间：{reset_str}{shift_note}。请在本次回复开头顺带简短提醒用户一次当前额度水位，并保持执行精简高效。"
        )
    return (
        f"[Native Quota Reserve Notice] 当前 {provider_label} {horizon_label}（{alert['bucket']}）剩余 {rem}（<=14% 预留水位），"
        f"动态重置时间：{reset_str}{shift_note}。后台非主力团队派单已自动暂缓以预留手动对话余量；请在回复开头顺带简短提示用户一次。"
    )


def agy_pre_invocation_hook(payload, state, *, now=None):
    """Fail-open AGY PreInvocation hook: inject one deduplicated reminder at invocationNum == 0."""
    try:
        if (
            not isinstance(payload, dict)
            or payload.get("hookEventName") != "PreInvocation"
            or payload.get("invocationNum", 0) != 0
        ):
            return {}
        session = text(payload.get("conversationId"), 160)
        if not session:
            return {}
        state = Path(state)
        config = _read_config(state)
        if not config:
            return {}
        key_path = state / "quota/identity.key"
        if not key_path.is_file():
            return {}
        key = key_path.read_bytes()
        if len(key) != 32:
            return {}
        stamp = time.time() if now is None else now
        session_key = pseudonym(key, "agy-session", session)
        model_hint = text(payload.get("modelName"), 120)
        windows = None
        observed_at = None
        # 1. Enrolled AGY session in ledger (benefits from cross-session account sharing).
        ledger = state / "team.sqlite3"
        if ledger.is_file():
            with closing(
                sqlite3.connect(
                    ledger.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1
                )
            ) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
                if available(db) and has_native_quota(db):
                    row = db.execute(
                        "SELECT member_id FROM native_quota_sources WHERE provider='agy' AND session_key=? AND association='verified' LIMIT 1",
                        (session_key,),
                    ).fetchone()
                    if row:
                        view = native_member_view(
                            db, row["member_id"], now=stamp, state=state
                        )
                        if view:
                            windows = view["windows"]
                            observed_at = view.get("observed_at")
        # 2. Standalone AGY window from standalone-agy.json.
        if windows is None:
            standalone_path = state / "quota/standalone-agy.json"
            if standalone_path.is_file():
                raw = read_private_metadata(standalone_path, STANDALONE_AGY_MAX_BYTES)
                accounts = raw.get("accounts") if isinstance(raw, dict) else {}
                chosen = None
                if isinstance(accounts, dict):
                    for entry in accounts.values():
                        if not isinstance(entry, dict):
                            continue
                        meta = entry.get("metadata") or {}
                        if meta.get("session_key") == session_key:
                            chosen = entry
                            break
                    if chosen is None and len(accounts) == 1:
                        chosen = next(iter(accounts.values()))
                if isinstance(chosen, dict):
                    meta = chosen.get("metadata") or {}
                    model = model_hint if model_hint and model_hint != "auto" else (meta.get("model") or "gemini")
                    observed_at = chosen.get("observed_at")
                    windows = []
                    for w in meta.get("windows", []):
                        if not isinstance(w, dict):
                            continue
                        w_obs = (
                            w.get("observed_at")
                            if finite(w.get("observed_at"))
                            else observed_at
                        )
                        windows.append(
                            {
                                **w,
                                "applies": applicable(w, "agy", model),
                                "stale": (
                                    not finite(w_obs)
                                    or stamp < w_obs
                                    or stamp - w_obs >= 900
                                    or window_ended(w, stamp)
                                ),
                            }
                        )
        if not windows:
            return {}
        alert, clear_buckets = select_alert_candidate(
            "agy", windows, config, stamp, observed_at=observed_at
        )
        consumer = f"agy-hook:{session_key[:24]}"
        for bucket in clear_buckets:
            _should_emit_and_record(state, consumer, bucket, None, None, None, stamp)
        if alert is None:
            return {}
        emit, shifted = _should_emit_and_record(
            state,
            consumer,
            alert["bucket"],
            alert["tier"],
            alert["remaining_percent"],
            alert["resets_at"],
            stamp,
        )
        if not emit:
            return {}
        message = _standalone_hook_message("AGY", alert, shifted)
        return {
            "injectSteps": [{"systemMessage": {"systemMessage": message}}],
            "terminationBehavior": "",
        }
    except Exception:
        return {}


def read_agy_pre_invocation(stream, state):
    try:
        raw = stream.read(262145)
        if len(raw) > 262144:
            return {}
        return agy_pre_invocation_hook(json.loads(raw), state)
    except Exception:
        return {}


def claude_prompt_hook(payload, state, *, now=None):
    """Fail-open Claude UserPromptSubmit hook: emit one deduplicated additionalContext reminder."""
    try:
        if not isinstance(payload, dict):
            return {}
        raw_session = payload.get("session_id")
        if not raw_session:
            return {}
        session = conversation_uuid("claude", raw_session)
        state = Path(state)
        config = _read_config(state)
        if not config:
            return {}
        key_path = state / "quota/identity.key"
        if not key_path.is_file():
            return {}
        key = key_path.read_bytes()
        if len(key) != 32:
            return {}
        stamp = time.time() if now is None else now
        digest = pseudonym(key, "claude-session", session)
        directory = state / "quota"
        candidates = {}
        own_path = directory / f"claude-{digest}.json"
        if own_path.is_file():
            try:
                own = read_private_metadata(own_path, 16384)
                for w in (own.get("metadata") or {}).get("windows", []):
                    if isinstance(w, dict) and w.get("bucket") in CLAUDE_WINDOWS:
                        candidates[w["bucket"]] = w
            except (OSError, ValueError):
                pass
        if parse_shared_claude(state) == ("machine",):
            standalone_path = directory / "standalone-claude.json"
            if standalone_path.is_file():
                try:
                    standalone = read_standalone_observation(standalone_path)
                    for w in standalone["metadata"].get("windows", []):
                        if isinstance(w, dict) and w.get("bucket") in CLAUDE_WINDOWS:
                            cur = candidates.get(w["bucket"])
                            if not cur or (w.get("observed_at") or 0) > (cur.get("observed_at") or 0):
                                candidates[w["bucket"]] = w
                except (OSError, ValueError):
                    pass
            ledger = state / "team.sqlite3"
            if ledger.is_file():
                with closing(
                    sqlite3.connect(
                        ledger.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1
                    )
                ) as db:
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA query_only=ON")
                    db.execute("BEGIN")
                    if available(db) and has_native_quota(db):
                        for row in db.execute(
                            "SELECT snapshot FROM native_quota_sources WHERE provider='claude' AND association='verified'"
                        ):
                            for w in json.loads(row["snapshot"]).get("windows", []):
                                if isinstance(w, dict) and w.get("bucket") in CLAUDE_WINDOWS:
                                    cur = candidates.get(w["bucket"])
                                    if not cur or (w.get("observed_at") or 0) > (cur.get("observed_at") or 0):
                                        candidates[w["bucket"]] = w
        if not candidates:
            return {}
        windows = [
            {
                **w,
                "applies": True,
                "stale": not finite(w.get("observed_at"))
                or stamp - w["observed_at"] >= 900,
            }
            for w in candidates.values()
        ]
        alert, clear_buckets = select_alert_candidate("claude", windows, config, stamp)
        consumer = f"claude-hook:{digest[:24]}"
        for bucket in clear_buckets:
            _should_emit_and_record(state, consumer, bucket, None, None, None, stamp)
        if alert is None:
            return {}
        emit, shifted = _should_emit_and_record(
            state,
            consumer,
            alert["bucket"],
            alert["tier"],
            alert["remaining_percent"],
            alert["resets_at"],
            stamp,
        )
        if not emit:
            return {}
        message = _standalone_hook_message("Claude Code", alert, shifted)
        return {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": message,
            }
        }
    except Exception:
        return {}


def read_claude_prompt_hook(stream, state):
    try:
        raw = stream.read(262145)
        if len(raw) > 262144:
            return {}
        return claude_prompt_hook(json.loads(raw), state)
    except Exception:
        return {}
