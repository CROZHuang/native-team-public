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


WINDOW_MATCH_SECONDS = 300
FRESH_WINDOW_SECONDS = 300
REMAINING_EPS = 1e-6
STANDALONE_AGY_MAX_BYTES = 262144
MAX_MERGED_WINDOWS = 64


def window_has_reset(window):
    reset = window.get("resets_at") if isinstance(window, dict) else None
    return finite(reset) and reset > 0


def window_ended(window, now):
    return window_has_reset(window) and window["resets_at"] <= now


def window_valid_time(at, now):
    return finite(at) and 0 <= at <= now


def window_fresh_age(at, now):
    return window_valid_time(at, now) and (now - at) < FRESH_WINDOW_SECONDS


def window_disabled(window):
    return isinstance(window, dict) and window.get("disabled") is True


def window_has_percent(window):
    return (
        isinstance(window, dict)
        and not window_disabled(window)
        and finite(window.get("remaining"))
    )


def window_has_amount(window):
    return (
        isinstance(window, dict)
        and not window_disabled(window)
        and finite(window.get("amount"))
    )


def window_usable(window):
    return window_has_percent(window) or window_has_amount(window)


def window_exhausted(window):
    return (
        isinstance(window, dict)
        and not window_disabled(window)
        and (window.get("remaining") == 0 or window.get("blocked") is True)
    )


def window_unexpired_restrictive(window, at, now):
    """Own-row restrictive eligibility: dated unexpired or fresh undated percent/blocked."""
    if (
        not isinstance(window, dict)
        or window_disabled(window)
        or not window_valid_time(at, now)
        or not (window_has_percent(window) or window.get("blocked") is True)
    ):
        return False
    if window_has_reset(window):
        return window["resets_at"] > now
    return window_fresh_age(at, now)


def window_quota_fields(window):
    if not isinstance(window, dict):
        return None
    reset = window.get("resets_at")
    norm_reset = reset if finite(reset) and reset > 0 else None
    return (
        window.get("remaining"),
        window.get("amount"),
        norm_reset,
        bool(window.get("disabled")),
        bool(window.get("blocked")),
    )


def _window_is_empty_placeholder(window):
    if not isinstance(window, dict):
        return True
    return (
        window.get("remaining") is None
        and window.get("amount") is None
        and not window_has_reset(window)
        and not window_disabled(window)
        and window.get("blocked") is not True
        and "disabled" not in window
        and not finite(window.get("observed_at"))
    )


def select_window(
    inc,
    cur,
    *,
    inc_at,
    cur_at,
    inc_session=None,
    cur_session=None,
    allow_same_session_rise=False,
    same_holder_fresh_payload=False,
    tolerance=WINDOW_MATCH_SECONDS,
    now,
):
    """Decide whether incoming ('inc'), held ('cur'), or neither ('drop') wins for one bucket."""
    inc_empty = inc is None or _window_is_empty_placeholder(inc)
    cur_empty = cur is None or _window_is_empty_placeholder(cur)
    if inc_empty:
        return "cur" if not cur_empty else "drop"
    if not window_valid_time(inc_at, now):
        return "cur" if not cur_empty else "drop"
    if window_ended(inc, now):
        return "cur" if not cur_empty else "drop"
    if not window_has_reset(inc) and not window_fresh_age(inc_at, now):
        return "cur" if not cur_empty else "drop"
    if cur_empty:
        return "inc"

    inc_dated = window_has_reset(inc)
    cur_dated = window_has_reset(cur)
    cur_ended = window_ended(cur, now)
    cur_valid = window_valid_time(cur_at, now)
    cur_stale_undated = (not cur_dated) and (not window_fresh_age(cur_at, now))
    same_session_identity = (
        isinstance(inc_session, str)
        and bool(inc_session)
        and cur_session == inc_session
    )
    same_holder = (
        allow_same_session_rise
        and same_session_identity
        and cur_valid
        and inc_at > cur_at
        and window_usable(inc)
        and (
            not window_exhausted(cur)
            or (window_has_percent(inc) and inc["remaining"] > 0)
        )
    )

    if inc_dated and not cur_dated:
        if cur_stale_undated:
            if (
                same_session_identity
                and window_quota_fields(inc) == window_quota_fields(cur)
            ):
                return "cur"
            if (not cur_valid or inc_at > cur_at) and (
                window_usable(inc) or not window_usable(cur)
            ):
                return "inc"
            return "cur"
        if window_exhausted(cur):
            if window_exhausted(inc):
                return "inc" if (not cur_valid or inc_at >= cur_at) else "cur"
            return "inc" if same_holder else "cur"
        if cur_valid and inc_at < cur_at and window_usable(cur):
            if window_exhausted(inc) and not window_has_percent(cur):
                return "inc"
            return "cur"
        if window_usable(inc) or not window_usable(cur):
            return "inc"
        return "cur"

    if not inc_dated and cur_dated:
        if cur_ended:
            if inc_at >= cur["resets_at"] and window_usable(inc):
                return "inc"
            return "cur"
        # Active dated cur vs fresh undated inc: fall through to Rule 3 and Rules 5-11
        # (never Rule 4; never splice cur's resets_at onto inc).

    if not inc_dated and not cur_dated:
        if cur_stale_undated:
            # Redrawing an identical quota from the same holder never refreshes a stale
            # undated reading into new evidence; a confirmed changed payload from the same
            # holder, a genuine value change, or another holder do.
            if (
                not (allow_same_session_rise and same_holder_fresh_payload)
                and same_session_identity
                and window_quota_fields(inc) == window_quota_fields(cur)
            ):
                return "cur"
            if (not cur_valid or inc_at > cur_at) and (
                window_usable(inc) or not window_usable(cur)
            ):
                return "inc"
            return "cur"

    if inc_dated and cur_dated:
        if inc["resets_at"] > cur["resets_at"] + tolerance:
            return "inc"
        if inc["resets_at"] < cur["resets_at"] - tolerance:
            return "cur"
        if cur_ended and window_usable(inc):
            return "inc"

    # Rule 3: strictly older observation cannot undo a newer verified usable reading.
    if (
        cur_valid
        and inc_at < cur_at
        and window_usable(cur)
        and not (
            window_exhausted(inc)
            and not window_exhausted(cur)
            and not window_has_percent(cur)
        )
    ):
        return "cur"

    # Rule 4: verified same-holder update (same generation or both fresh undated).
    # Callers preserve cur_at on unchanged/model-only redraws, so inc_at > cur_at
    # reflects either a value change or a fresh payload fetch confirmed by another
    # changed bucket in the same native snapshot.
    if inc_dated == cur_dated and same_holder:
        return "inc"

    # Rule 5-7: exhaustion invariants before usability and percentage checks.
    if window_exhausted(inc) and not window_exhausted(cur):
        return "inc"
    if window_exhausted(cur) and not window_exhausted(inc):
        return "cur"
    if window_exhausted(inc) and window_exhausted(cur):
        if inc.get("blocked") is True and cur.get("blocked") is not True:
            return "inc"
        if (
            allow_same_session_rise
            and same_session_identity
            and inc_dated == cur_dated
            and cur_valid
            and inc_at > cur_at
            and not (cur.get("blocked") is True and inc.get("blocked") is not True)
        ):
            return "inc"
        return "cur"

    # Rule 8-9: usability / precision upgrades and downgrades.
    if (window_has_percent(inc) and not window_has_percent(cur)) or (
        window_usable(inc) and not window_usable(cur)
    ):
        return "inc"
    if (window_usable(cur) and not window_usable(inc)) or (
        window_has_percent(cur) and not window_has_percent(inc)
    ):
        return "cur"

    # Rule 10-11: monotonic consumption for percent and amount buckets.
    if window_has_percent(inc) and window_has_percent(cur):
        return "inc" if inc["remaining"] < cur["remaining"] - REMAINING_EPS else "cur"
    if window_has_amount(inc) and window_has_amount(cur):
        return "inc" if inc["amount"] < cur["amount"] - REMAINING_EPS else "cur"
    return "cur"


def _clean_window(window, observed_at):
    clean = {k: v for k, v in window.items() if k != "session_key"}
    if finite(observed_at):
        clean["observed_at"] = observed_at
    return clean


def merge_windows(
    incoming,
    held,
    *,
    incoming_at,
    held_at,
    incoming_session=None,
    incoming_holders=None,
    held_holders=None,
    allow_same_session_rise=False,
    same_holder_fresh_payload=False,
    tolerance=WINDOW_MATCH_SECONDS,
    now=None,
    bucket_order=None,
    keep_empty_buckets=False,
):
    """Merge incoming windows against held windows per bucket.

    Returns (merged_windows, merged_holders, quota_changed). Per-bucket session_key
    ownership is tracked in merged_holders and never embedded inside window dicts.
    """
    stamp = time.time() if now is None else now
    inc_map = {
        w["bucket"]: w
        for w in (incoming or [])
        if isinstance(w, dict) and isinstance(w.get("bucket"), str) and w["bucket"]
    }
    cur_map = {
        w["bucket"]: w
        for w in (held or [])
        if isinstance(w, dict) and isinstance(w.get("bucket"), str) and w["bucket"]
    }
    inc_holders_in = incoming_holders if isinstance(incoming_holders, dict) else None
    holders_in = held_holders if isinstance(held_holders, dict) else {}
    if bucket_order is not None:
        ordered = list(bucket_order)
        extras = sorted((set(inc_map) | set(cur_map)) - set(ordered))
        buckets = ordered + extras
    else:
        buckets = sorted(set(inc_map) | set(cur_map))

    merged = []
    merged_holders = {}
    quota_changed = False
    for bucket in buckets:
        inc = inc_map.get(bucket)
        cur = cur_map.get(bucket)
        inc_at = (
            inc.get("observed_at", incoming_at)
            if isinstance(inc, dict)
            else incoming_at
        )
        cur_at = (
            cur.get("observed_at", held_at)
            if isinstance(cur, dict)
            else held_at
        )
        inc_session_b = (
            inc_holders_in.get(bucket)
            if inc_holders_in is not None
            else incoming_session
        )
        if not isinstance(inc_session_b, str) or not inc_session_b:
            inc_session_b = None
        cur_session = holders_in.get(bucket)
        if not isinstance(cur_session, str) or not cur_session:
            cur_session = None
        winner = select_window(
            inc,
            cur,
            inc_at=inc_at,
            cur_at=cur_at,
            inc_session=inc_session_b,
            cur_session=cur_session,
            allow_same_session_rise=allow_same_session_rise,
            same_holder_fresh_payload=same_holder_fresh_payload,
            tolerance=tolerance,
            now=stamp,
        )
        if winner == "inc":
            merged.append(_clean_window(inc, inc_at))
            if inc_session_b is not None:
                merged_holders[bucket] = inc_session_b
            quota_changed = True
        elif winner == "cur":
            merged.append(_clean_window(cur, cur_at))
            if cur_session is not None:
                merged_holders[bucket] = cur_session
        elif keep_empty_buckets and bucket_order is not None and bucket in bucket_order:
            merged.append({"bucket": bucket, "remaining": None, "resets_at": None})
    return merged, merged_holders, quota_changed


def _restrictive_candidate_key(candidate):
    w = candidate["window"]
    has_pct = window_has_percent(w)
    has_amt = window_has_amount(w)
    val = w["remaining"] if has_pct else (w["amount"] if has_amt else float("inf"))
    rst = -(w["resets_at"] if window_has_reset(w) else -1.0)
    return (
        0 if w.get("blocked") is True else 1,
        0 if window_exhausted(w) else 1,
        0 if has_pct else (1 if has_amt else 2),
        val,
        rst,
        str(candidate.get("source_id") or ""),
    )


def pick_best_window(
    candidates,
    *,
    now,
    tolerance=WINDOW_MATCH_SECONDS,
    allow_ended=False,
):
    """Order-independent multi-source selection for one bucket.

    Uses a dated generation anchor [max(resets_at) - tolerance, max(resets_at)],
    preserves equal-or-newer fresh undated exhausted vetoes, then ranks by newest
    per-window timestamp and total restrictive tie-break.
    """
    eligible = []
    for cand in candidates or ():
        w = cand.get("window")
        w_at = cand.get("w_at")
        if (
            not isinstance(w, dict)
            or window_disabled(w)
            or not window_valid_time(w_at, now)
        ):
            continue
        if window_has_reset(w):
            if not allow_ended and window_ended(w, now):
                continue
        else:
            if not window_fresh_age(w_at, now):
                continue
        eligible.append(cand)
    if not eligible:
        return None
    dated = [c for c in eligible if window_has_reset(c["window"])]
    undated = [c for c in eligible if not window_has_reset(c["window"])]
    if dated:
        anchor = max(c["window"]["resets_at"] for c in dated)
        band = [c for c in dated if c["window"]["resets_at"] >= anchor - tolerance]
        dated_max_at = max(c["w_at"] for c in band)
        # Preserve equal-time or newer fresh undated exhausted vetoes, and equal-time
        # fresh undated percent readings (so an equal-time lower/unbounded reading is
        # never silently dropped beside a dated sibling).
        undated_band = [
            c
            for c in undated
            if (window_exhausted(c["window"]) and c["w_at"] >= dated_max_at)
            or (window_has_percent(c["window"]) and c["w_at"] == dated_max_at)
        ]
        band = band + undated_band
    else:
        band = undated
    max_at = max(c["w_at"] for c in band)
    top = [c for c in band if c["w_at"] == max_at]
    return min(top, key=_restrictive_candidate_key)


def bound_windows(windows, holders, now, *, limit=MAX_MERGED_WINDOWS):
    """Keep at most `limit` merged windows so snapshots never exceed store validation."""
    if len(windows) <= limit:
        return windows, holders

    def keep_key(w):
        w_at = w.get("observed_at")
        at_val = w_at if finite(w_at) else -1.0
        ended = window_ended(w, now)
        return (
            1 if (window_exhausted(w) and not ended) else 0,
            1 if (not ended and (window_has_reset(w) or window_fresh_age(w_at, now))) else 0,
            1 if window_has_percent(w) else (0 if window_has_amount(w) else -1),
            at_val,
            str(w.get("bucket") or ""),
        )

    ranked = sorted(windows, key=keep_key, reverse=True)[:limit]
    keep_buckets = {w["bucket"] for w in ranked if isinstance(w, dict) and isinstance(w.get("bucket"), str)}
    kept = [w for w in windows if isinstance(w, dict) and w.get("bucket") in keep_buckets]
    kept_holders = {b: h for b, h in (holders or {}).items() if b in keep_buckets}
    return kept, kept_holders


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
            existing = read_json(path, STANDALONE_AGY_MAX_BYTES)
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
        prior_windows = prior_meta.get("windows") if isinstance(prior_meta.get("windows"), list) else []
        prior_observed = prior.get("observed_at")
        prior_holders = prior.get("holders") if isinstance(prior.get("holders"), dict) else None
        if prior_holders is None:
            prior_session = prior_meta.get("session_key")
            prior_holders = (
                {
                    w["bucket"]: prior_session
                    for w in prior_windows
                    if isinstance(w, dict) and isinstance(w.get("bucket"), str)
                }
                if isinstance(prior_session, str) and prior_session
                else {}
            )
        prior_by_bucket = {
            w["bucket"]: w
            for w in prior_windows
            if isinstance(w, dict) and isinstance(w.get("bucket"), str)
        }
        inc_session = metadata.get("session_key")
        incoming_windows = [
            w
            for w in metadata.get("windows", [])
            if isinstance(w, dict) and isinstance(w.get("bucket"), str)
        ]
        # Identical or model-only redraws from the same holder keep each window's earlier
        # observation time (even past 300s). Only when one of this holder's own prior
        # buckets actually changed was this payload freshly fetched from the backend, in
        # which case all of its buckets take `stamp`.
        any_own_bucket_changed = (
            isinstance(inc_session, str)
            and bool(inc_session)
            and any(
                (prior_w := prior_by_bucket.get(w["bucket"])) is not None
                and prior_holders.get(w["bucket"]) == inc_session
                and window_quota_fields(w) != window_quota_fields(prior_w)
                for w in incoming_windows
            )
        )
        dated_incoming = []
        for window in incoming_windows:
            bucket = window["bucket"]
            prior_w = prior_by_bucket.get(bucket)
            if (
                not any_own_bucket_changed
                and prior_w is not None
                and isinstance(inc_session, str)
                and inc_session
                and prior_holders.get(bucket) == inc_session
                and window_quota_fields(window) == window_quota_fields(prior_w)
            ):
                prior_time = prior_w.get("observed_at", prior_observed)
                w_at = (
                    prior_time
                    if finite(prior_time) and 0 <= prior_time <= stamp
                    else stamp
                )
            else:
                w_at = stamp
            dated_incoming.append({**window, "observed_at": w_at})
        merged_windows, merged_holders, quota_changed = merge_windows(
            dated_incoming,
            prior_windows,
            incoming_at=stamp,
            held_at=prior_observed,
            incoming_session=inc_session,
            held_holders=prior_holders,
            allow_same_session_rise=True,
            same_holder_fresh_payload=any_own_bucket_changed,
            now=stamp,
        )
        merged_windows, merged_holders = bound_windows(
            merged_windows, merged_holders, stamp
        )
        if not merged_windows:
            return
        if (
            not quota_changed
            and prior_meta.get("model") == metadata.get("model")
            and prior_meta.get("session_key") == metadata.get("session_key")
            and stamp - prior.get("received_at", 0) < 15
        ):
            return
        observed = max(
            (w["observed_at"] for w in merged_windows if finite(w.get("observed_at"))),
            default=prior_observed if finite(prior_observed) else stamp,
        )
        changed_at = (
            stamp
            if (any_own_bucket_changed or quota_changed)
            else prior.get("changed_at")
        )
        merged_meta = {**metadata, "windows": merged_windows}
        account_entry = {
            "observed_at": observed,
            "received_at": stamp,
            "holders": merged_holders,
            "metadata": merged_meta,
        }
        if finite(changed_at):
            account_entry["changed_at"] = changed_at
        accounts[account_key] = account_entry
        ordered = sorted(
            accounts.items(),
            key=lambda item: (
                1 if item[0] == account_key else 0,
                item[1].get("received_at", 0) if isinstance(item[1], dict) else 0,
            ),
            reverse=True,
        )[:8]
        # Never write a standalone file larger than its readers' shared bound.
        while ordered:
            candidate = {"version": 1, "accounts": dict(ordered)}
            try:
                encoded = json.dumps(
                    candidate, ensure_ascii=False, allow_nan=False
                ).encode("utf-8")
            except (TypeError, ValueError):
                return
            if len(encoded) <= STANDALONE_AGY_MAX_BYTES:
                atomic_json(path, candidate)
                if os.name == "posix":
                    try:
                        os.chmod(path, 0o600)
                    except OSError:
                        pass
                return
            if len(ordered) == 1:
                return
            ordered.pop()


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
    # Ignore changing countdowns, conversation text and UI state when dating each window.
    # The model is not part of the quota either: a switch alone moves received_at (the time
    # the model was reported), never the time unchanged windows were read. Account identity
    # changes (including known <-> absent) reset per-window dating so buckets never cross.
    held = old.get("metadata")
    same_connection = old.get("connection") == target["connection"]
    same_identity = (
        isinstance(held, dict)
        and held.get("account_key") == metadata["account_key"]
        and held.get("session_key") == metadata["session_key"]
    )
    held_windows = (
        {
            w["bucket"]: w
            for w in held.get("windows", [])
            if isinstance(w, dict) and isinstance(w.get("bucket"), str)
        }
        if same_identity
        else {}
    )
    old_observed = old.get("observed_at")
    incoming_windows = metadata["windows"]
    all_windows_same = (
        same_identity
        and len(held_windows) == len(incoming_windows)
        and all(
            (prior_w := held_windows.get(window["bucket"])) is not None
            and window_quota_fields(window) == window_quota_fields(prior_w)
            for window in incoming_windows
        )
    )
    # Identical, model-only, or reconnect-only redraws keep each window's earlier
    # observation time; if any bucket in this native payload changed, the payload was
    # freshly fetched, so every bucket in it takes `stamp`.
    dated_windows = []
    for window in incoming_windows:
        if all_windows_same:
            prior_w = held_windows[window["bucket"]]
            prior_time = prior_w.get("observed_at", old_observed)
            w_at = prior_time if finite(prior_time) and 0 <= prior_time <= stamp else stamp
        else:
            w_at = stamp
        dated_windows.append({**window, "observed_at": w_at})
    if (
        all_windows_same
        and same_connection
        and held.get("model") == metadata["model"]
        and stamp - old.get("received_at", 0) < 15
    ):
        return "unchanged"
    dated_meta = {**metadata, "windows": dated_windows}
    observed = max(
        (w["observed_at"] for w in dated_windows if finite(w.get("observed_at"))),
        default=old_observed
        if all_windows_same and finite(old_observed) and 0 <= old_observed <= stamp
        else stamp,
    )
    atomic_json(
        path,
        {
            "version": 1,
            "source_id": source_id,
            "runtime": runtime,
            "connection": target["connection"],
            "member_id": target["member_id"],
            "observed_at": observed,
            "received_at": stamp,
            "metadata": dated_meta,
        },
    )
    return "captured"
