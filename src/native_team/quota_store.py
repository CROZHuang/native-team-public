"""Native metadata ingestion and bounded, operator-authorized quota transitions.

Automatic messages are labelled as monitor observations, never as peer reports.
No task ownership, vote, receipt, login or native conversation is changed here.
"""

import hashlib
import json
from pathlib import Path
import re
import time

from .availability import _save_availability, read_availability, validate_observations
from .claude_quota import (
    SOURCE as CLAUDE_SOURCE,
    TARGETS as CLAUDE_TARGETS,
    WINDOWS as CLAUDE_WINDOWS,
    read_private_metadata,
)
from .peers import PeerStore
from .quota_capture import (
    finite,
    pick_best_window,
    read_json,
    window_ended,
    window_exhausted,
    window_fresh_age,
    window_has_percent,
    window_has_reset,
    window_unexpired_restrictive,
    window_valid_time,
)
from .schema import has_model_history, has_native_quota, has_quota_holds
from .store import CLAUDE_ALIASES, TeamError, new_id

RECORDER = "native quota monitor"
# A hold's resume time and a window's reset count as the same moment within this margin.
WINDOW_MATCH_SECONDS = 300
FRESH_SECONDS = 300
# A quota hold lasts until its reset plus this margin (the value of recovery.RESET_GRACE;
# recovery imports this module, so the constant cannot come from there).
HOLD_GRACE_SECONDS = 90
# Weekly windows are the longest; a reset further away than this is not trusted to hold.
HOLD_LIMIT_SECONDS = 8 * 86400


def applicable(window, provider, model):
    if window.get("disabled"):
        return False
    if provider == "claude":
        return window["bucket"] in CLAUDE_WINDOWS
    if provider == "codex":
        return window.get("group") == "codex" or bool(
            model and window.get("model") == model
        )
    if provider != "agy":
        # Model-family matching is agy's rule (one account, several model families).
        # Any other client, such as DeepSeek Harness, has no native window to apply.
        return False
    family = next(
        (x for x in ("gemini", "claude", "gpt") if model.casefold().startswith(x)), None
    )
    if family in {"claude", "gpt"} and re.match(
        r"^3p(?:[-_/ .]|$)", window["bucket"], re.I
    ):
        return True
    return bool(family and re.match(rf"^{family}(?:[-_/ .]|$)", window["bucket"], re.I))


def current_blocking(buckets, provider, model):
    """Exhausted buckets that still bind the member: a bucket recorded under another
    model family (a 3p window after a switch to Gemini, or the reverse) cannot hold it."""
    return [b for b in buckets if applicable({"bucket": b}, provider, model)]


def source_view(row, *, now):
    item = dict(row)
    payload = json.loads(item["snapshot"])
    stale = now < item["observed_at"] or now - item["observed_at"] >= FRESH_SECONDS
    return {
        "provider": item["provider"],
        "source": payload["source"],
        "account": ("账户 " + item["account_key"][:8])
        if item["account_key"]
        else "账户未识别",
        "account_key": item["account_key"],
        "model": item["model"],
        "association": item["association"],
        "observed_at": item["observed_at"],
        "received_at": item["received_at"],
        "stale": stale,
        "windows": [
            {
                **window,
                "applies": applicable(window, item["provider"], item["model"]),
                "stale": stale
                or (
                    "observed_at" in window
                    and not 0 <= now - window["observed_at"] < FRESH_SECONDS
                )
                or window_ended(window, now),
            }
            for window in payload["windows"]
        ],
    }


def _state_dir(db):
    """The state directory of this ledger connection, if it is file-backed."""
    for row in db.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return Path(row[2]).parent
    return None


def parse_shared_claude(state):
    """Parse claude-shared-account.json once for every caller.

    Returns None (absent), "invalid", ("machine",) or ("team", team_id, aliases).
    """
    if state is None:
        return None
    try:
        spec = read_private_metadata(Path(state) / "quota/claude-shared-account.json", 4096)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return "invalid"
    if isinstance(spec, dict) and spec.get("scope") == "machine":
        return ("machine",)
    aliases = spec.get("aliases") if isinstance(spec, dict) else None
    if (
        isinstance(spec, dict)
        and isinstance(spec.get("team_id"), str)
        and isinstance(aliases, list)
        and 1 <= len(aliases) <= len(CLAUDE_ALIASES)
        and all(alias in CLAUDE_ALIASES for alias in aliases)
        and len(set(aliases)) == len(aliases)
    ):
        return ("team", spec["team_id"], tuple(aliases))
    return "invalid"


def _account_peers(db, row, state):
    """Other enrolled sources reporting the same account as this member's source.

    Codex and agy prove their account with a verified account key. Claude's
    statusline carries no account identity, so only the owner-confirmed group
    counts (a whole-machine scope covers lanes enrolled later, too).
    """
    if row["association"] != "verified":
        return []
    if row["provider"] in {"agy", "codex"}:
        if not row["account_key"]:
            return []
        return db.execute(
            """SELECT s.*,n.alias FROM native_quota_sources s JOIN members n ON n.id=s.member_id
               WHERE s.provider=? AND s.account_key=? AND s.association='verified' AND s.member_id<>?""",
            (row["provider"], row["account_key"], row["member_id"]),
        ).fetchall()
    if row["provider"] != "claude":
        return []
    spec = parse_shared_claude(state)
    if not isinstance(spec, tuple):
        return []
    if spec[0] == "machine":
        candidates = db.execute(
            """SELECT s.*,n.alias FROM native_quota_sources s JOIN members n ON n.id=s.member_id
               WHERE s.provider='claude' AND s.association='verified' AND s.member_id<>?""",
            (row["member_id"],),
        ).fetchall()
    else:
        # A team-scoped confirmation shares only among that live team's active listed lanes.
        _, team_id, aliases = spec
        marks = ",".join("?" for _ in aliases)
        members = f"""SELECT p.member_id FROM peer_members p JOIN peer_teams t ON t.id=p.team_id
            JOIN members n ON n.id=p.member_id
            WHERE t.id=? AND t.state IN ('active','paused') AND p.state='active'
            AND n.provider='claude' AND n.alias IN ({marks})"""
        if not db.execute(members + " AND p.member_id=?", (team_id, *aliases, row["member_id"])).fetchone():
            return []
        candidates = db.execute(
            f"""SELECT s.*,n.alias FROM native_quota_sources s JOIN members n ON n.id=s.member_id
               WHERE s.provider='claude' AND s.association='verified' AND s.member_id<>?
               AND s.member_id IN ({members})""",
            (row["member_id"], team_id, *aliases),
        ).fetchall()
    return [
        peer
        for peer in candidates
        if db.execute(CLAUDE_TARGETS + " AND m.id=?", (peer["member_id"],)).fetchone()
    ]


def _fill_from_account(view, peers, now):
    """Replace this member's stale windows with the freshest same-account reading.

    Quota is per account, not per session: an idle session's own statusline stops
    refreshing while another session on the same account keeps reporting.
    """
    candidates_by_bucket = {}
    for peer in peers:
        try:
            other = source_view(peer, now=now)
        except (ValueError, KeyError, TypeError):
            continue
        for window in other["windows"]:
            if (
                window["stale"]
                or window.get("disabled")
                or (window.get("remaining") is None and window.get("amount") is None)
            ):
                continue
            observed = window.get("observed_at", other["observed_at"])
            candidates_by_bucket.setdefault(window["bucket"], []).append(
                {
                    "window": window,
                    "w_at": observed,
                    "source_id": peer["source_id"],
                    "alias": peer["alias"],
                }
            )
    best = {}
    for bucket, cands in candidates_by_bucket.items():
        winner = pick_best_window(cands, now=now, tolerance=WINDOW_MATCH_SECONDS)
        if winner is not None:
            best[bucket] = (winner["w_at"], winner["window"], winner["alias"])
    filled = False
    for index, window in enumerate(view["windows"]):
        found = best.get(window["bucket"]) if window["stale"] else None
        if found is None:
            continue
        observed, other, alias = found
        borrowed = {**window, "observed_at": observed, "stale": False, "shared_from": alias}
        for key in ("remaining", "amount", "resets_at", "disabled"):
            # Never keep this member's own stale value beside the borrowed reading.
            if key in other:
                borrowed[key] = other[key]
            else:
                borrowed.pop(key, None)
        view["windows"][index] = borrowed
        filled = True
    if filled:
        applicable_windows = [w for w in view["windows"] if w.get("applies", True)]
        view["stale"] = bool(applicable_windows) and all(w["stale"] for w in applicable_windows)
        view["shared_account"] = True


def evidence_fingerprint(source):
    """What a reading says, without delivery bookkeeping (received time, repaints).

    Stored in native_quota_policy.blocking_source for normal and conserve postures, where
    that column is otherwise unused (it names the blocking source only for cooldown).
    """
    meta = json.loads(source["snapshot"])
    windows = sorted(
        (
            json.dumps(
                [
                    w.get("bucket"),
                    w.get("remaining"),
                    w.get("resets_at"),
                    bool(w.get("blocked")),
                    bool(w.get("disabled")),
                    w.get("group"),
                    w.get("model"),
                ]
            )
            for w in meta.get("windows") or []
        )
    )
    payload = json.dumps(
        [
            source["source_id"],
            source["account_key"],
            source["model"],
            source["observed_at"],
            meta.get("ordinary_allowed"),
            windows,
        ]
    )
    return "evidence:" + hashlib.sha256(payload.encode()).hexdigest()[:32]


def retained_posture(row, prior, related, stamp):
    """Whether a member keeps its last normal or conserve posture while no reading is fresh.

    Age alone must not turn a known posture into "unknown" (and back, with another notice).
    The posture stays only while the reading that set it is still the newest relevant one
    and still says the same thing (evidence_fingerprint: source, account, model, time,
    permission, windows), on the member's verified association and current model. A newer
    reading, or one with the same time but another identity or content, breaks that
    continuity: "unknown" until fresh evidence. Delivery bookkeeping does not: agy repaints
    an unchanged status line with a new received time, and that stays one posture. It
    also holds only while every window that reading reported has a known reset still
    ahead. Without a reset horizon it is only a last-known value.
    """
    if (
        not prior
        or prior["posture"] not in {"normal", "conserve"}
        or row["association"] != "verified"
    ):
        return False
    readings = [
        r for r in related if r["observed_at"] <= stamp and r["model"] == row["model"]
    ]
    if not readings:
        return False
    newest = max(r["observed_at"] for r in readings)
    if newest != prior["evidence_at"]:
        return False  # a newer relevant reading supersedes the posture's evidence
    # One collector batch gives every session of an account the same time: among all
    # readings tied there, the posture's own evidence must still be present unchanged.
    latest = next(
        (
            r
            for r in readings
            if r["observed_at"] == newest
            and evidence_fingerprint(r) == prior["blocking_source"]
        ),
        None,
    )
    if latest is None:
        return False  # the same time with another identity or content
    known = [
        w
        for w in source_view(latest, now=stamp)["windows"]
        if applicable(w, row["provider"], row["model"]) and w.get("remaining") is not None
    ]
    return bool(known) and all(
        window_has_reset(w) and w["resets_at"] > stamp for w in known
    )


def expired_release_evidence(row, sources, related, stamp, *, since=None):
    """Whether fresh native evidence ends a pause whose own end has passed, per window.

    Every applicable window follows its deterministic generation-anchored winner across
    fresh account sources (preserving equal-or-newer fresh undated zero vetoes). The
    member's own unexpired 0%/blocked window also vetoes release unless superseded by a
    strictly newer fresh positive reading in the same or later active generation. Codex
    needs every newest report to allow ordinary use; other providers need a reported
    positive remainder observed at or after the hold boundary (`since`).
    Returns (newest source, its metadata, the current windows) or None.
    """
    if not related:
        return None
    by_bucket = {}
    for source in sources:
        name = json.loads(source["snapshot"]).get("source")
        for w in source_view(source, now=stamp)["windows"]:
            if (
                not applicable(w, row["provider"], row["model"])
                or w["stale"]
                or not (window_has_percent(w) or w.get("blocked") is True)
            ):
                continue
            w_at = w.get("observed_at", source["observed_at"])
            if not window_valid_time(w_at, stamp):
                continue
            entry = {**w, "observed_at": w_at, "source": name}
            by_bucket.setdefault(w["bucket"], []).append(
                {
                    "window": entry,
                    "w_at": w_at,
                    "source_id": source["source_id"],
                    "source": source,
                }
            )
    winners = {}
    for bucket, cands in by_bucket.items():
        best = pick_best_window(cands, now=stamp, tolerance=WINDOW_MATCH_SECONDS)
        if best is not None:
            winners[bucket] = best
    # Explicit own-row unexpired veto check: an aged-but-unexpired 0%/blocked window on
    # this member's own row still vetoes release unless the same bucket has a strictly
    # newer fresh positive percentage in the same or later active generation.
    if row["association"] == "verified":
        own_view = source_view(row, now=stamp)
        for w in QuotaStore._own_restrictive_windows(row, own_view, stamp):
            if not window_exhausted(w):
                continue
            w_at = w.get("observed_at", row["observed_at"])
            winner = winners.get(w["bucket"])
            if winner is None:
                return None
            win_w = winner["window"]
            if (
                window_exhausted(win_w)
                or not (window_has_percent(win_w) and win_w["remaining"] > 0)
                or winner["w_at"] <= w_at
                or not window_fresh_age(winner["w_at"], stamp)
            ):
                return None
            if window_has_reset(w):
                if (
                    not window_has_reset(win_w)
                    or win_w["resets_at"] < w["resets_at"] - WINDOW_MATCH_SECONDS
                ):
                    return None
    windows = [best["window"] for best in winners.values()]
    if any(window_exhausted(w) for w in windows):
        return None
    newest_at = max(r["observed_at"] for r in sources)
    newest = sorted(
        (r for r in sources if r["observed_at"] == newest_at),
        key=lambda r: str(r["source_id"]),
    )
    metas = [json.loads(r["snapshot"]) for r in newest]
    if row["provider"] == "codex":
        if any(meta.get("ordinary_allowed") is not True for meta in metas):
            return None
    else:
        after = since if finite(since) else min(r["observed_at"] for r in related)
        if not any(
            window_has_percent(best["window"])
            and best["window"]["remaining"] > 0
            and best["w_at"] >= after
            for best in winners.values()
        ):
            return None
    return newest[0], metas[0], windows


def hold_window(db, member_id, availability):
    """The quota window an explicit hold waits for, or None.

    A cooldown waits for a window when it ends at that window's reset and the window's
    reading was recorded with the hold, or is the one the hold was recorded on top of
    (the previous revision: the Pincer guard reads the monitor's observation and pauses
    until its reset). A pause for any other reason, with another end time, an unknown
    end, or on top of an older reading, keeps its own end.
    """
    reset = availability.get("resume_after")
    if availability.get("status") != "cooldown" or reset is None:
        return None
    quota = db.execute(
        "SELECT availability_revision,observations FROM member_quota WHERE member_id=?",
        (member_id,),
    ).fetchone()
    if not quota or quota["availability_revision"] not in {
        availability["revision"],
        availability["revision"] - 1,
    }:
        return None
    for observation in json.loads(quota["observations"]):
        resets = observation.get("resets_at")
        if (
            observation.get("bucket")
            and finite(resets)
            and resets > 0
            and abs(resets - reset) <= WINDOW_MATCH_SECONDS
        ):
            return observation["bucket"]
    return None


def native_member_view(db, member_id, *, now, state=None):
    if not has_native_quota(db):
        return None
    row = db.execute(
        "SELECT * FROM native_quota_sources WHERE member_id=?", (member_id,)
    ).fetchone()
    if row is None:
        return None
    if (
        row["provider"] == "claude"
        and not db.execute(CLAUDE_TARGETS + " AND m.id=?", (member_id,)).fetchone()
    ):
        return None
    view = source_view(row, now=now)
    peers = _account_peers(db, row, _state_dir(db) if state is None else state)
    if peers:
        _fill_from_account(view, peers, now)
    view.pop("account_key")
    policy = db.execute(
        "SELECT posture,reason,resets_at,updated FROM native_quota_policy WHERE member_id=?",
        (member_id,),
    ).fetchone()
    view["policy"] = dict(policy) if policy else None
    return view


def shared_claude_account(state, db, *, now, team_id=None):
    """An owner-confirmed display group. Native account identity and policy remain per source.

    {"scope": "machine"} covers every enrolled Claude lane on this machine, so new
    lanes need no configuration; {"team_id", "aliases"} keeps the older team list.
    """
    spec = parse_shared_claude(state)
    if spec is None:
        return None
    if spec == "invalid":
        return {"error": "本机 Claude 共享账号配置无效；请核对团队 ID 和成员别名。"}
    aliases = None if spec[0] == "machine" else list(spec[2])
    if aliases is None:
        if team_id is None:
            team = {"id": None, "name": "本机全部 Claude 通道", "project": None}
            rows = db.execute(
                """SELECT DISTINCT n.id,n.alias FROM peer_members p JOIN peer_teams t ON t.id=p.team_id
                   JOIN members n ON n.id=p.member_id
                   WHERE t.state IN ('active','paused') AND p.state='active' AND n.provider='claude' ORDER BY n.alias"""
            ).fetchall()
        else:
            team = db.execute(
                "SELECT id,name,project FROM peer_teams WHERE id=? AND state IN ('active','paused')",
                (team_id,),
            ).fetchone()
            if team is None:
                return None
            rows = db.execute(
                """SELECT n.id,n.alias FROM peer_members p JOIN members n ON n.id=p.member_id
                   WHERE p.team_id=? AND p.state='active' AND n.provider='claude' ORDER BY n.alias""",
                (team_id,),
            ).fetchall()
        return _claude_group_windows(db, team, rows, None, now, state)
    if team_id is not None and team_id != spec[1]:
        return None
    team = db.execute(
        "SELECT id,name,project FROM peer_teams WHERE id=? AND state IN ('active','paused')",
        (spec[1],),
    ).fetchone()
    if team is None:
        return None
    rows = db.execute(
        """SELECT n.id,n.alias FROM peer_members p JOIN members n ON n.id=p.member_id
           WHERE p.team_id=? AND p.state='active' AND n.provider='claude' ORDER BY n.alias""",
        (team["id"],),
    ).fetchall()
    return _claude_group_windows(db, team, rows, set(aliases), now, state)


def _claude_group_windows(db, team, rows, aliases, now, state):
    members = []
    samples = {bucket: [] for bucket in CLAUDE_WINDOWS}
    for member in rows:
        alias = member["alias"]
        if aliases is not None and alias not in aliases:
            continue
        members.append(alias)
        data = native_member_view(db, member["id"], now=now, state=state)
        if data and data["association"] == "verified":
            for window in data["windows"]:
                if window.get("observed_at") is not None:
                    samples[window["bucket"]].append({**window, "source_alias": alias})
    if not members:
        return None
    windows = []
    for bucket, candidates in samples.items():
        # Select each subscription period independently. Equal timestamps retain stable alias order.
        windows.append(
            max(
                candidates,
                # A borrowed copy carries its source's timestamp; on a tie the
                # member that actually observed the reading is the source.
                key=lambda w: (
                    not w["stale"],
                    w["remaining"] is not None,
                    w["observed_at"],
                    "shared_from" not in w,
                ),
                default={
                    "bucket": bucket,
                    "remaining": None,
                    "resets_at": None,
                    "observed_at": None,
                    "source_alias": None,
                    "stale": False,
                },
            )
        )
    return {
        "team_id": team["id"],
        "team": team["name"],
        "project": team["project"],
        "members": members,
        "windows": windows,
    }


def claude_display_sources(account):
    """The local monitor publishes only selectors. Balances come from the viewed team's own rows."""
    if not account or "error" in account:
        return None
    return {
        "team_id": account["team_id"],
        "members": account["members"],
        "sources": {w["bucket"]: w["source_alias"] for w in account["windows"]},
        "fresh_seconds": FRESH_SECONDS,
    }


def _validate_snapshot(snapshot, now):
    required = {"provider", "source", "account_key", "windows"}
    if not finite(now) or now < 0:
        raise TeamError("Invalid native snapshot time")
    if not isinstance(snapshot, dict) or not required <= set(snapshot):
        raise TeamError("Incomplete native quota snapshot")
    if set(snapshot) - (required | {"model", "session_key", "ordinary_allowed"}):
        raise TeamError("Native quota snapshot contains unsupported fields")
    if snapshot["provider"] not in {"codex", "agy", "claude"}:
        raise TeamError("Unsupported native quota provider")
    if (
        snapshot["source"]
        != {
            "agy": "agy native statusline",
            "codex": "Codex native account/rateLimits/read",
            "claude": CLAUDE_SOURCE,
        }[snapshot["provider"]]
    ):
        raise TeamError("Unknown native quota source")
    if snapshot["account_key"] is not None and (
        not isinstance(snapshot["account_key"], str)
        or not re.fullmatch(r"[a-f0-9]{64}", snapshot["account_key"])
    ):
        raise TeamError("Quota accounts must use a local pseudonym")
    if (
        snapshot.get("ordinary_allowed") is not None
        and type(snapshot["ordinary_allowed"]) is not bool
    ):
        raise TeamError("Native usage permission must be boolean or unknown")
    windows = snapshot["windows"]
    if not isinstance(windows, list) or len(windows) > 64:
        raise TeamError("Invalid native quota windows")
    if snapshot["provider"] == "claude":
        if set(snapshot) != required or snapshot["account_key"] is not None:
            raise TeamError("Claude status lines provide session observations only")
        for w in windows:
            if (
                not isinstance(w, dict)
                or not isinstance(w.get("bucket"), str)
                or w.get("bucket") not in CLAUDE_WINDOWS
                or set(w) - {"bucket", "remaining", "resets_at", "observed_at"}
                or (
                    "observed_at" in w
                    and not (
                        finite(w["observed_at"]) and 0 <= w["observed_at"] <= now + 2
                    )
                )
                or (w.get("remaining") is not None and "observed_at" not in w)
            ):
                raise TeamError("Invalid Claude subscription window")
    for window in windows:
        if (
            not isinstance(window, dict)
            or not isinstance(window.get("bucket"), str)
            or not 0 < len(window["bucket"]) <= 160
        ):
            raise TeamError("Invalid native quota bucket")
        allowed_fields = {
            "bucket",
            "remaining",
            "amount",
            "resets_at",
            "disabled",
            "group",
            "model",
            "duration_minutes",
            "blocked",
            "observed_at",
        }
        if set(window) - allowed_fields:
            raise TeamError("Native quota window contains unsupported fields")
        if "observed_at" in window and not (
            finite(window["observed_at"]) and 0 <= window["observed_at"] <= now + 2
        ):
            raise TeamError("Invalid native window observation time")
        remaining = window.get("remaining")
        if remaining is not None and not (finite(remaining) and 0 <= remaining <= 100):
            raise TeamError("Invalid native remaining percentage")
        reset = window.get("resets_at")
        if reset is not None and not (finite(reset) and reset >= 0):
            raise TeamError("Invalid native reset timestamp")
        for flag in ("disabled", "blocked"):
            if flag in window and type(window[flag]) is not bool:
                raise TeamError("Native quota flags must be boolean")
        for label in ("model", "group"):
            if label in window and (
                not isinstance(window[label], str) or len(window[label]) > 160
            ):
                raise TeamError("Invalid native quota label")
        amount = window.get("amount")
        if amount is not None and not (finite(amount) and amount >= 0):
            raise TeamError("Invalid native quota amount")
    if len({w["bucket"] for w in windows}) != len(windows):
        raise TeamError("Duplicate native quota buckets")


def weekly_reserve_block(db, member_id, team_id=None, *, state=None, now=None):
    """Return a block message if Weekly quota is <= reserve_percent (14%) for a non-primary team.

    5h burst windows never trigger cross-team dispatch freezes.
    """
    if not has_native_quota(db):
        return None
    resolved_state = _state_dir(db) if state is None else Path(state)
    if resolved_state is None:
        return None
    try:
        config = read_json(resolved_state / "quota/config.json", 4096)
    except (FileNotFoundError, OSError, ValueError):
        return None
    if not isinstance(config, dict) or config.get("enabled") is not True:
        return None
    reserve = config.get("reserve_percent", 0)
    if not finite(reserve) or reserve <= 0:
        return None
    primary = config.get("primary_teams")
    if isinstance(primary, list) and team_id in primary:
        return None
    stamp = time.time() if now is None else now
    view = native_member_view(db, member_id, now=stamp, state=resolved_state)
    if not view or view.get("association") != "verified":
        return None
    from .quota_alerts import window_horizon

    for window in view.get("windows", []):
        if not window.get("applies") or window.get("disabled"):
            continue
        remaining = window.get("remaining")
        if not finite(remaining):
            continue
        reset = window.get("resets_at")
        if finite(reset) and reset > 0 and stamp >= reset:
            continue
        if window.get("stale") and not (finite(reset) and reset > stamp):
            continue
        if (
            window_horizon(
                view["provider"], window, observed_at=view.get("observed_at")
            )
            != "weekly"
        ):
            continue
        if remaining <= reserve:
            reset_note = (
                time.strftime(" (resets %Y-%m-%d %H:%M %Z)", time.localtime(reset))
                if finite(reset) and reset > 0
                else ""
            )
            return (
                f"Weekly quota pool ({window['bucket']}) is in reserve at {remaining:g}% "
                f"(<={reserve:g}% threshold){reset_note}; pausing new background team task "
                f"dispatch to preserve interactive session quota"
            )
    return None


MODEL_SPANS_KEPT = 60


def latest_model_span(db, member_id):
    """The newest stretch a member's own client evidenced, or None (also without the table)."""
    if not has_model_history(db):
        return None
    return db.execute(
        "SELECT * FROM native_model_spans WHERE member_id=? ORDER BY id DESC LIMIT 1",
        (member_id,),
    ).fetchone()


def record_model_reading(db, member_id, provider, session_key, model, at, stamp):
    """Keep a session's model history from a first-hand reading of its own client.

    `at` is when the client reported this model (its own callback or read time), not the
    quota windows' time, which stays put when only the model changes. A reading older than
    the newest stretch's last reading is ignored. The same conversation on the same model
    extends that stretch; anything else starts a new one. A new stretch in the same
    conversation is a switch (returns True); in another conversation it is not. Only the
    newest MODEL_SPANS_KEPT stretches per member stay.
    """
    model = str(model or "").strip()
    if not model or not finite(at) or not has_model_history(db):
        return False
    latest = latest_model_span(db, member_id)
    if latest is not None and at < latest["last_at"]:
        return False  # late: it neither moves nor rewrites what is known
    same_conversation = latest is not None and (
        latest["provider"],
        latest["session_key"],
    ) == (provider, session_key)
    if same_conversation and latest["model"] == model:
        if at > latest["last_at"]:  # a reading already known (a replay) writes nothing
            db.execute(
                "UPDATE native_model_spans SET last_at=?,updated=? WHERE id=?",
                (at, stamp, latest["id"]),
            )
        return False
    db.execute(
        """INSERT INTO native_model_spans
        (member_id,provider,session_key,model,first_at,last_at,updated) VALUES(?,?,?,?,?,?,?)""",
        (member_id, provider, session_key, model, at, at, stamp),
    )
    db.execute(
        """DELETE FROM native_model_spans WHERE member_id=? AND id NOT IN (
            SELECT id FROM native_model_spans WHERE member_id=? ORDER BY id DESC LIMIT ?)""",
        (member_id, member_id, MODEL_SPANS_KEPT),
    )
    return same_conversation


def model_switches(spans):
    """The switches in one member's stretches, given oldest first.

    Two consecutive stretches of one conversation on different models are a switch: `since`
    is the last reading of the old model and `at` the first of the new one, so it happened
    between the two. A stretch that follows another conversation's is not a switch.
    """
    return [
        {
            "id": after["id"],
            "previous": before["model"],
            "model": after["model"],
            "since": before["last_at"],
            "at": after["first_at"],
        }
        for before, after in zip(spans, spans[1:])
        if (before["provider"], before["session_key"]) == (after["provider"], after["session_key"])
        and before["model"] != after["model"]
    ]


class QuotaStore:
    def __init__(self, store):
        self.store = store

    def ingest(
        self,
        member_id,
        source_id,
        connection,
        session_key,
        model,
        snapshot,
        observed_at,
        received_at,
        *,
        now=None,
        model_at=None,
    ):
        """Store a native quota reading. Pass `model_at` only for a first-hand reading
        from the session's own client (the time it reported the model); shared, standalone
        and probe readings leave it out and never touch the model history."""
        stamp = time.time() if now is None else now
        _validate_snapshot(snapshot, stamp)
        if not all(
            isinstance(x, str) and 0 < len(x) <= 256
            for x in (source_id, connection, session_key)
        ):
            raise TeamError("Missing verified native quota association")
        if not isinstance(model, str) or len(model) > 120:
            raise TeamError("Invalid quota model metadata")
        if (
            not all(
                finite(x) and 0 <= x <= stamp + 2 for x in (observed_at, received_at)
            )
            or received_at < observed_at
            or any(w.get("observed_at", 0) > observed_at for w in snapshot["windows"])
        ):
            raise TeamError("Invalid native observation times")
        with self.store.transaction() as db:
            if not has_native_quota(db):
                raise TeamError(
                    "Native quota collection requires an explicit ledger migration"
                )
            member = self.store.member(db, member_id)
            if member["provider"] != snapshot["provider"]:
                raise TeamError("Quota source does not match the enrolled provider")
            if (
                member["provider"] == "claude"
                and not db.execute(
                    CLAUDE_TARGETS + " AND m.id=?", (member_id,)
                ).fetchone()
            ):
                return False
            old = db.execute(
                "SELECT * FROM native_quota_sources WHERE member_id=?", (member_id,)
            ).fetchone()
            if (
                old
                and old["connection"] == connection
                and old["session_key"] != session_key
            ):
                db.execute(
                    "UPDATE native_quota_sources SET association='conversation_changed' WHERE member_id=?",
                    (member_id,),
                )
                return False
            stale = bool(
                old
                and old["source_id"] == source_id
                and received_at < old["received_at"]
            )
            # A first-hand model reading counts even when its quota part is older than the
            # reading held (another session's shared reading may have arrived in between),
            # but only for the conversation the member is on: a late reading of an earlier
            # conversation adds nothing.
            if (
                finite(model_at)
                and 0 <= model_at <= stamp + 2
                and (not stale or old["session_key"] == session_key)
            ):
                record_model_reading(
                    db, member_id, snapshot["provider"], session_key, model, model_at, stamp
                )
            # Within one conversation the current model is the one first-hand readings
            # established: a late, shared, probe or unnamed reading cannot replace it.
            latest = latest_model_span(db, member_id)
            trusted = (
                latest["model"]
                if latest is not None
                and (latest["provider"], latest["session_key"]) == (snapshot["provider"], session_key)
                else None
            )
            if stale:
                if trusted is not None and old["session_key"] == session_key and old["model"] != trusted:
                    db.execute(
                        "UPDATE native_quota_sources SET model=? WHERE member_id=?",
                        (trusted, member_id),
                    )
                return False
            stored_model = model if trusted is None else trusted
            db.execute(
                """INSERT INTO native_quota_sources
                (member_id,source_id,provider,connection,session_key,account_key,model,observed_at,received_at,snapshot,association)
                VALUES(?,?,?,?,?,?,?,?,?,?,'verified') ON CONFLICT(member_id) DO UPDATE SET
                source_id=excluded.source_id,provider=excluded.provider,connection=excluded.connection,
                session_key=excluded.session_key,account_key=excluded.account_key,model=excluded.model,
                observed_at=excluded.observed_at,received_at=excluded.received_at,snapshot=excluded.snapshot,
                association=excluded.association""",
                (
                    member_id,
                    source_id,
                    snapshot["provider"],
                    connection,
                    session_key,
                    snapshot["account_key"],
                    stored_model,
                    observed_at,
                    received_at,
                    json.dumps(snapshot, ensure_ascii=False, allow_nan=False),
                ),
            )
            return True

    def _related_sources(self, db, row, pool_rows):
        if row["association"] != "verified":
            return []
        if row["provider"] in {"agy", "codex"}:
            return [
                r
                for r in pool_rows
                if r["provider"] == row["provider"]
                and r["association"] == "verified"
                and (
                    r["member_id"] == row["member_id"]
                    or (row["account_key"] and r["account_key"] == row["account_key"])
                )
            ]
        if row["provider"] == "claude":
            peer_ids = {
                p["member_id"]
                for p in _account_peers(db, row, self.store.state)
            } | {row["member_id"]}
            return [
                r
                for r in pool_rows
                if r["provider"] == "claude"
                and r["association"] == "verified"
                and r["member_id"] in peer_ids
            ]
        return []

    @staticmethod
    def _effective_windows(row, view, stamp):
        if row["provider"] == "claude" and 0 <= stamp - row["received_at"] < FRESH_SECONDS:
            return [
                w
                for w in view["windows"]
                if w["applies"]
                and (
                    not w["stale"]
                    or (
                        w.get("remaining") is not None
                        and window_has_reset(w)
                        and w["resets_at"] > stamp
                    )
                )
            ]
        return [w for w in view["windows"] if w["applies"] and not w["stale"]]

    @staticmethod
    def _own_restrictive_windows(row, view, stamp):
        """Own verified row's applicable unexpired restrictive windows (never for siblings)."""
        if row["association"] != "verified":
            return []
        result = []
        for w in view["windows"]:
            if not w["applies"]:
                continue
            w_at = w.get("observed_at", row["observed_at"])
            if window_unexpired_restrictive(w, w_at, stamp):
                result.append(w)
        return result

    def reconcile(self, *, now=None, threshold=10, include_claude=False, critical=None):
        stamp = time.time() if now is None else now
        if not finite(threshold) or not 0 <= threshold <= 30:
            raise TeamError("Quota warning threshold must be 0–30 percent")
        if critical is None:
            critical = self._critical_percent()
        if not finite(critical) or not 0 <= critical <= 15:
            raise TeamError("Quota critical threshold must be 0–15 percent")
        transitions = []
        with self.store.transaction() as db:
            if not has_native_quota(db):
                return []
            holds = has_quota_holds(db)
            claude_shared = (
                include_claude
                and isinstance(parse_shared_claude(self.store.state), tuple)
            )
            providers = "('codex','agy','claude')" if claude_shared else "('codex','agy')"
            rows = db.execute(f"""SELECT s.* FROM native_quota_sources s WHERE s.provider IN {providers} AND EXISTS(
                SELECT 1 FROM peer_members pm JOIN peer_teams t ON t.id=pm.team_id
                WHERE pm.member_id=s.member_id AND pm.state='active' AND t.state IN ('active','paused'))""").fetchall()
            for row in rows:
                meta = json.loads(row["snapshot"])
                prior = db.execute(
                    "SELECT * FROM native_quota_policy WHERE member_id=?",
                    (row["member_id"],),
                ).fetchone()
                view = source_view(row, now=stamp)
                selected = self._effective_windows(row, view, stamp)
                own_restrictive = self._own_restrictive_windows(row, view, stamp)
                fresh = row["association"] == "verified" and (
                    not view["stale"]
                    or (
                        row["provider"] == "claude"
                        and 0 <= stamp - row["received_at"] < FRESH_SECONDS
                        and bool(selected)
                    )
                )
                evidence_row, evidence_meta, evidence_view = row, meta, view
                related = self._related_sources(db, row, rows)
                by_bucket = {}
                fresh_related = []
                for r in related:
                    is_own = r["member_id"] == row["member_id"]
                    r_fresh = (
                        fresh
                        if is_own
                        else (
                            0 <= stamp - r["observed_at"] < FRESH_SECONDS
                            or (
                                r["provider"] == "claude"
                                and 0 <= stamp - r["received_at"] < FRESH_SECONDS
                            )
                        )
                    )
                    if not r_fresh:
                        continue
                    r_meta = meta if is_own else json.loads(r["snapshot"])
                    r_view = view if is_own else source_view(r, now=stamp)
                    fresh_related.append((r, r_meta, r_view))
                    eff = (
                        selected
                        if is_own
                        else [
                            w
                            for w in self._effective_windows(r, r_view, stamp)
                            if applicable(w, row["provider"], row["model"])
                        ]
                    )
                    seen_buckets = set()
                    for w in eff:
                        seen_buckets.add(w["bucket"])
                        w_at = w.get("observed_at", r["observed_at"])
                        by_bucket.setdefault(w["bucket"], []).append(
                            {
                                "window": w,
                                "w_at": w_at,
                                "source_id": r["source_id"],
                                "row": r,
                                "meta": r_meta,
                                "view": r_view,
                                "is_own": is_own,
                            }
                        )
                    # Only the member's own verified row contributes aged-but-unexpired
                    # restrictive windows; sibling scans stay strictly fresh-only (Stage C deferred).
                    if is_own:
                        for w in own_restrictive:
                            if w["bucket"] in seen_buckets:
                                continue
                            w_at = w.get("observed_at", r["observed_at"])
                            by_bucket.setdefault(w["bucket"], []).append(
                                {
                                    "window": w,
                                    "w_at": w_at,
                                    "source_id": r["source_id"],
                                    "row": r,
                                    "meta": r_meta,
                                    "view": r_view,
                                    "is_own": True,
                                }
                            )
                winners = {}
                for bucket, cands in by_bucket.items():
                    best = pick_best_window(
                        cands, now=stamp, tolerance=WINDOW_MATCH_SECONDS
                    )
                    if best is not None:
                        winners[bucket] = best

                blocked = False
                positive = False
                known = [
                    c["window"]
                    for c in winners.values()
                    if window_has_percent(c["window"]) or c["window"].get("blocked") is True
                ]
                blocking_objs = []

                # Codex permission refusal on any fresh related reading blocks immediately.
                if row["provider"] == "codex":
                    refusals = [
                        (r, r_meta, r_view)
                        for r, r_meta, r_view in fresh_related
                        if r_meta.get("ordinary_allowed") is False
                    ]
                    if refusals:
                        refusals.sort(
                            key=lambda item: (
                                item[0]["observed_at"],
                                1 if item[0]["member_id"] == row["member_id"] else 0,
                                str(item[0]["source_id"]),
                            ),
                            reverse=True,
                        )
                        blocked, positive = True, False
                        evidence_row, evidence_meta, evidence_view = refusals[0]
                        blocking_objs = [
                            c
                            for c in winners.values()
                            if c["window"].get("blocked") is True
                        ]

                # Window-level exhaustion across per-bucket winners (plus own unexpired
                # exhaustion when not superseded by a later active reset generation).
                if not blocked:
                    blocking_cands = [
                        c
                        for c in winners.values()
                        if (
                            row["provider"] in {"agy", "claude"}
                            and window_exhausted(c["window"])
                        )
                        or (
                            row["provider"] == "codex"
                            and c["window"].get("blocked") is True
                        )
                    ]
                    if fresh:
                        blocking_buckets = {c["window"]["bucket"] for c in blocking_cands}
                        for w in own_restrictive:
                            if w["bucket"] in blocking_buckets:
                                continue
                            is_own_blk = (
                                row["provider"] in {"agy", "claude"}
                                and window_exhausted(w)
                            ) or (
                                row["provider"] == "codex"
                                and w.get("blocked") is True
                            )
                            if not is_own_blk:
                                continue
                            win = winners.get(w["bucket"])
                            superseded_gen = (
                                win is not None
                                and not window_exhausted(win["window"])
                                and window_has_percent(win["window"])
                                and win["window"]["remaining"] > 0
                                and window_has_reset(w)
                                and window_has_reset(win["window"])
                                and win["window"]["resets_at"]
                                > w["resets_at"] + WINDOW_MATCH_SECONDS
                            )
                            if not superseded_gen:
                                blocking_cands.append(
                                    {
                                        "window": w,
                                        "w_at": w.get("observed_at", row["observed_at"]),
                                        "source_id": row["source_id"],
                                        "row": row,
                                        "meta": meta,
                                        "view": view,
                                        "is_own": True,
                                    }
                                )
                    if blocking_cands:
                        driver_cand = max(
                            blocking_cands,
                            key=lambda c: (
                                c["w_at"],
                                1 if c["is_own"] else 0,
                                1 if c["window"].get("blocked") is True else 0,
                                str(c["source_id"]),
                            ),
                        )
                        blocked, positive = True, False
                        evidence_row = driver_cand["row"]
                        evidence_meta = driver_cand["meta"]
                        evidence_view = driver_cand["view"]
                        blocking_objs = blocking_cands
                        merged_known = {c["window"]["bucket"]: c["window"] for c in winners.values()}
                        for c in blocking_cands:
                            merged_known[c["window"]["bucket"]] = c["window"]
                        known = list(merged_known.values())

                if not blocked:
                    low_winners = [
                        c
                        for c in winners.values()
                        if window_has_percent(c["window"])
                        and c["window"]["remaining"] <= threshold
                        and (
                            row["provider"] != "codex"
                            or c["meta"].get("ordinary_allowed") is True
                        )
                    ]
                    if low_winners:
                        low_driver = min(
                            low_winners,
                            key=lambda c: (
                                c["window"]["remaining"],
                                -c["w_at"],
                                0 if c["is_own"] else 1,
                                str(c["source_id"]),
                            ),
                        )
                        positive = True
                        evidence_row = low_driver["row"]
                        evidence_meta = low_driver["meta"]
                        evidence_view = low_driver["view"]
                        known = [
                            c["window"]
                            for c in winners.values()
                            if window_has_percent(c["window"])
                        ]
                    elif fresh:
                        own_fresh_known = [
                            w for w in selected if window_has_percent(w)
                        ]
                        if row["provider"] == "codex":
                            positive = meta.get("ordinary_allowed") is True
                        else:
                            positive = bool(own_fresh_known) and all(
                                w["remaining"] > 0 for w in own_fresh_known
                            )
                        known = [
                            c["window"]
                            for c in winners.values()
                            if window_has_percent(c["window"])
                        ] or own_fresh_known
                        evidence_row, evidence_meta, evidence_view = row, meta, view

                if prior and prior["posture"] == "cooldown" and not blocked:
                    # A cached positive value from another window cannot clear a zero.
                    # Recovery must come from the native source that established it, with
                    # fresh post-cooldown evidence on each still-applicable blocking bucket.
                    driver = next(
                        (
                            r
                            for r in related
                            if r["source_id"] == prior["blocking_source"]
                        ),
                        None,
                    )
                    driver_fresh = bool(
                        driver
                        and driver["observed_at"] > prior["evidence_at"]
                        and driver["observed_at"] <= stamp
                        and (
                            stamp - driver["observed_at"] < FRESH_SECONDS
                            or (
                                driver["provider"] == "claude"
                                and 0 <= stamp - driver["received_at"] < FRESH_SECONDS
                            )
                        )
                    )
                    if driver_fresh:
                        dmeta = json.loads(driver["snapshot"])
                        dview = source_view(driver, now=stamp)
                        dknown = [
                            w
                            for w in self._effective_windows(driver, dview, stamp)
                            if applicable(w, row["provider"], row["model"])
                            and window_has_percent(w)
                        ]
                        dknown_by_bucket = {w["bucket"]: w for w in dknown}
                        positive = (
                            dmeta.get("ordinary_allowed") is True
                            and not any(
                                w.get("blocked") is True
                                for w in self._effective_windows(driver, dview, stamp)
                                if applicable(w, row["provider"], row["model"])
                            )
                            if row["provider"] == "codex"
                            else bool(dknown)
                            and all(w["remaining"] > 0 for w in dknown)
                        )
                        if positive and row["provider"] in {"agy", "claude"}:
                            needed = current_blocking(
                                json.loads(prior["blocking_windows"]),
                                row["provider"],
                                row["model"],
                            )
                            for bucket in needed:
                                dw = dknown_by_bucket.get(bucket)
                                if dw is None:
                                    positive = False
                                    break
                                dw_at = dw.get("observed_at", driver["observed_at"])
                                if not (
                                    dw_at > prior["evidence_at"]
                                    and window_fresh_age(dw_at, stamp)
                                    and dw["remaining"] > 0
                                ):
                                    positive = False
                                    break
                        if positive and driver["member_id"] == row["member_id"]:
                            if any(
                                window_exhausted(w)
                                for w in self._own_restrictive_windows(driver, dview, stamp)
                            ):
                                positive = False
                        if positive:
                            evidence_row, evidence_meta, evidence_view = (
                                driver,
                                dmeta,
                                dview,
                            )
                            # Keep own unexpired low windows (e.g. weekly=5%) alongside
                            # recovered buckets so a 5h reset lands in conserve, not normal.
                            recovered_known = {w["bucket"]: w for w in dknown}
                            if fresh:
                                for w in own_restrictive:
                                    if (
                                        w["bucket"] not in recovered_known
                                        and window_has_percent(w)
                                    ):
                                        recovered_known[w["bucket"]] = w
                            known = list(recovered_known.values())
                    else:
                        positive = False
                resets = [
                    w.get("resets_at")
                    for w in known
                    if window_exhausted(w)
                ]
                reset = (
                    max(resets)
                    if resets and all(finite(r) and r > 0 for r in resets)
                    else None
                )
                if blocked:
                    posture, reason = (
                        "cooldown",
                        "原生客户端报告当前模型额度受限；自动等待新的恢复证据。",
                    )
                elif (
                    prior
                    and prior["posture"] == "cooldown"
                    and not (
                        positive and evidence_row["observed_at"] > prior["evidence_at"]
                    )
                ):
                    posture, reset = "cooldown", self._latest_cooldown_reset(
                        row, prior, related, stamp
                    )
                    reason = (
                        "曾确认额度耗尽；等待原生客户端刷新，重置时间经过不等于已恢复。"
                    )
                elif positive:
                    posture = (
                        "conserve"
                        if known and min(w["remaining"] for w in known) <= threshold
                        else "normal"
                    )
                    reason = (
                        "原生额度偏低；请保留检查点并减少非必要交接。"
                        if posture == "conserve"
                        else "原生客户端提供了当前可用额度；这不代表会话在线。"
                    )
                elif not fresh and retained_posture(row, prior, related, stamp):
                    continue  # an aging reading keeps its posture until its window resets
                else:
                    posture, reason = (
                        "unknown",
                        "额度数据未关联、缺失或已过期；未据此判断为零。",
                    )
                if blocked:
                    evidence = max(
                        (c["w_at"] for c in blocking_objs),
                        default=evidence_row["observed_at"],
                    )
                elif positive:
                    evidence = evidence_row["observed_at"]
                elif prior:
                    evidence = prior["evidence_at"]
                else:
                    evidence = row["observed_at"]
                blocking_windows = (
                    sorted(
                        w["bucket"]
                        for w in known
                        if window_exhausted(w)
                    )
                    if blocked
                    else json.loads(prior["blocking_windows"])
                    if prior and posture == "cooldown"
                    else []
                )
                if blocked and prior and prior["posture"] == "cooldown":
                    # A partial refresh cannot silently forget another exhausted bucket,
                    # but one this reading reports as available again no longer holds.
                    refreshed = {
                        w["bucket"]
                        for w in known
                        if window_has_percent(w) and w["remaining"] > 0
                    }
                    blocking_windows = sorted(
                        set(blocking_windows)
                        | (set(json.loads(prior["blocking_windows"])) - refreshed)
                    )
                source_key = (
                    evidence_row["source_id"]
                    if blocked
                    else prior["blocking_source"]
                    if prior and posture == "cooldown"
                    else evidence_fingerprint(evidence_row)
                    if posture in {"normal", "conserve"}
                    else None
                )
                changed = not prior or (
                    prior["posture"],
                    prior["reason"],
                    prior["resets_at"],
                    prior["evidence_at"],
                    prior["blocking_source"],
                    prior["blocking_windows"],
                ) != (
                    posture,
                    reason,
                    reset,
                    evidence,
                    source_key,
                    json.dumps(blocking_windows),
                )
                if not changed:
                    continue
                revision = prior["revision"] + 1 if prior else 1
                db.execute(
                    """INSERT INTO native_quota_policy(member_id,posture,reason,resets_at,updated,evidence_at,blocking_source,revision,blocking_windows)
                    VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(member_id) DO UPDATE SET posture=excluded.posture,
                    reason=excluded.reason,resets_at=excluded.resets_at,updated=excluded.updated,evidence_at=excluded.evidence_at,
                    blocking_source=excluded.blocking_source,revision=excluded.revision,blocking_windows=excluded.blocking_windows""",
                    (
                        row["member_id"],
                        posture,
                        reason,
                        reset,
                        stamp,
                        evidence,
                        source_key,
                        revision,
                        json.dumps(blocking_windows),
                    ),
                )
                availability = read_availability(db, row["member_id"], now=stamp)
                # Never release or replace a human/native peer's explicit hold.
                if not (
                    availability["status"] == "cooldown"
                    and availability["recorded_by"] != RECORDER
                ):
                    observations = [
                        {
                            "source": evidence_meta["source"],
                            "scope": "window",
                            "bucket": w["bucket"],
                            "observed_at": w_seen,
                            "expires_at": w_seen + FRESH_SECONDS,
                            "remaining": w.get("remaining"),
                            "unit": "percent"
                            if w.get("remaining") is not None
                            else None,
                            "resets_at": w.get("resets_at")
                            if window_has_reset(w) and w["resets_at"] > w_seen
                            else None,
                        }
                        for w in evidence_view["windows"]
                        if applicable(w, row["provider"], row["model"])
                        for w_seen in [w.get("observed_at", evidence_row["observed_at"])]
                    ][:8]
                    observations = validate_observations(
                        observations, max(stamp, evidence_row["observed_at"])
                    )
                    _save_availability(
                        db,
                        row["member_id"],
                        availability["revision"],
                        "cooldown" if posture == "cooldown" else "ready",
                        reason,
                        None,
                        stamp,
                        RECORDER,
                    )
                    db.execute(
                        """INSERT INTO member_quota(member_id,posture,availability_revision,observations)
                        VALUES(?,?,?,?) ON CONFLICT(member_id) DO UPDATE SET posture=excluded.posture,
                        availability_revision=excluded.availability_revision,observations=excluded.observations""",
                        (
                            row["member_id"],
                            posture,
                            availability["revision"] + 1,
                            json.dumps(observations, ensure_ascii=False),
                        ),
                    )
                release = bool(
                    prior
                    and prior["posture"] == "cooldown"
                    and posture in {"normal", "conserve"}
                )
                entering = posture in {"cooldown", "conserve"} and (
                    not prior or prior["posture"] != posture
                )
                if (
                    holds
                    and entering
                    and not release
                    and self._already_announced(db, row["member_id"], posture, stamp)
                ):
                    # W1b: an unknown spell between two readings of the same low or
                    # exhausted window is not news; a new reset window is.
                    entering = False
                if entering or release:
                    transitions.append(
                        {
                            "member_id": row["member_id"],
                            "posture": posture,
                            "reason": reason,
                            "account_key": row["account_key"],
                        }
                    )
                    if holds:
                        self._record_announcement(
                            db,
                            row["member_id"],
                            posture,
                            self._episode_reset(posture, reset, known, threshold),
                            stamp,
                        )
                elif holds and posture == "normal":
                    low_until = self._low_window_until(row, related, stamp, threshold)
                    if low_until is None:
                        # Only an unknown spell is transparent: a real recovery ends the
                        # announced episode, so a later drop in the same window is news again.
                        db.execute(
                            """UPDATE native_quota_holds SET notified_posture='normal',notified_reset=NULL,updated=?
                            WHERE member_id=? AND notified_posture IS NOT NULL AND notified_posture<>'normal'""",
                            (stamp, row["member_id"]),
                        )
                    else:
                        # A verdict that merely lacks the low window is not a recovery: the
                        # announced episode stays open. One announced without an end (a low
                        # window with no reset) takes the outstanding window's reset, or
                        # nothing but a later normal verdict could ever end it.
                        db.execute(
                            """UPDATE native_quota_holds SET notified_reset=?,updated=?
                            WHERE member_id=? AND notified_posture IS NOT NULL
                            AND notified_posture<>'normal' AND notified_reset IS NULL""",
                            (low_until, stamp, row["member_id"]),
                        )
            if holds:
                self._sync_quota_holds(db, rows, stamp, critical)
            self._sync_dynamic_hold_resets(db, rows, stamp, threshold)
            transitions.extend(self._release_holds(db, rows, stamp, threshold))
            self._notify(db, transitions)
        return transitions

    def _critical_percent(self):
        """The configured critical line; no or an invalid configuration means none."""
        from .quota_collector import configuration  # the collector imports this module

        try:
            config = configuration(self.store.state)
        except (OSError, ValueError):
            return 0
        return config["critical_percent"] if config["enabled"] else 0

    @staticmethod
    def _episode_reset(posture, reset, known, threshold):
        """When the announced cooldown/conserve episode ends: its binding windows' reset."""
        if posture == "cooldown":
            return reset
        if posture != "conserve":
            return None
        low = [
            w
            for w in known
            if w.get("remaining") is not None and w["remaining"] <= threshold
        ]
        resets = [w.get("resets_at") for w in low]
        if low and all(finite(r) and r > 0 for r in resets):
            return max(resets)
        return None

    @staticmethod
    def _low_window_until(row, related, stamp, threshold):
        """Until when the account's latest word on this member's windows is still low.

        The latest reset among the windows still low, or None when none is.

        A reading leaves the verdict when it ages, but the window it described has not
        refilled. So each window follows its newest reading with a known remainder, at any
        age, while that reading's reset is still ahead; at equal times the lower value
        counts. Only readings the verdict itself would accept are used: the window applies
        to the reporting session's model and to this member's.

        Live 12-09: a session whose own status line omits the five-hour window read
        "normal" each time the sibling reporting 3% went quiet for five minutes, and was
        announced "→ conserve" four times in two hours on that one window.
        """
        latest = {}
        for source in related:
            for w in json.loads(source["snapshot"]).get("windows") or []:
                at = w.get("observed_at", source["observed_at"])
                reset = w.get("resets_at")
                if (
                    not finite(w.get("remaining"))
                    or not finite(at)
                    or at > stamp
                    or not finite(reset)
                    or reset <= stamp
                    or not applicable(w, source["provider"], source["model"])
                    or not applicable(w, row["provider"], row["model"])
                ):
                    continue
                held = latest.get(w["bucket"])
                if held is None or (at, -w["remaining"]) > (held[0], -held[1]):
                    latest[w["bucket"]] = (at, w["remaining"], reset)
        return max(
            (reset for _, remaining, reset in latest.values() if remaining <= threshold),
            default=None,
        )

    @staticmethod
    def _already_announced(db, member_id, posture, stamp):
        note = db.execute(
            "SELECT notified_posture,notified_reset FROM native_quota_holds WHERE member_id=?",
            (member_id,),
        ).fetchone()
        return bool(
            note
            and note["notified_posture"] == posture
            and (note["notified_reset"] is None or stamp < note["notified_reset"])
        )

    @staticmethod
    def _record_announcement(db, member_id, posture, episode_reset, stamp):
        db.execute(
            """INSERT INTO native_quota_holds(member_id,notified_posture,notified_reset,updated)
            VALUES(?,?,?,?) ON CONFLICT(member_id) DO UPDATE SET
            notified_posture=excluded.notified_posture,notified_reset=excluded.notified_reset,
            updated=excluded.updated""",
            (member_id, posture, episode_reset, stamp),
        )

    def _sync_quota_holds(self, db, rows, stamp, critical):
        """W1: one bounded hold per member, read by its waits.

        The policy verdict holds an exhausted (cooldown) member until its known reset, and
        a window at or below the critical line holds until that window's reset. Each
        window is judged on its freshest reading across the member's account: a sleeping
        member is held, and released, by a sibling's reading. An aging reading or an
        unknown posture keeps a critical hold: missing evidence is not recovery. It ends
        at its own time, when a model switch leaves the bucket inapplicable, or when a
        newer reading reports the bucket again. An unknown reset never holds, and neither
        does one more than HOLD_LIMIT_SECONDS away.
        """
        seen = set()
        for row in rows:
            member = row["member_id"]
            seen.add(member)
            prior = db.execute(
                "SELECT * FROM native_quota_holds WHERE member_id=?", (member,)
            ).fetchone()
            parts = []
            if row["association"] == "verified":
                policy = db.execute(
                    "SELECT posture,resets_at,evidence_at,blocking_windows FROM native_quota_policy WHERE member_id=?",
                    (member,),
                ).fetchone()
                if (
                    policy
                    and policy["posture"] == "cooldown"
                    and finite(policy["resets_at"])
                    and policy["resets_at"] > 0
                    and policy["resets_at"] + HOLD_GRACE_SECONDS > stamp
                    and policy["resets_at"] - stamp <= HOLD_LIMIT_SECONDS
                ):
                    blocking = json.loads(policy["blocking_windows"])
                    if row["provider"] in {"agy", "claude"}:
                        # After a model switch only the current family's buckets bind.
                        blocking = current_blocking(
                            blocking, row["provider"], row["model"]
                        )
                    parts.extend(
                        {
                            "kind": "cooldown",
                            "bucket": bucket,
                            "until": policy["resets_at"] + HOLD_GRACE_SECONDS,
                            "evidence_at": policy["evidence_at"],
                        }
                        for bucket in blocking
                    )
                freshest_cands = {}
                for source in self._fresh_account_sources(db, row, stamp):
                    view = source_view(source, now=stamp)
                    for w in self._effective_windows(source, view, stamp):
                        if w.get("remaining") is None or not applicable(
                            w, row["provider"], row["model"]
                        ):
                            continue
                        at = w.get("observed_at", source["observed_at"])
                        freshest_cands.setdefault(w["bucket"], []).append(
                            {
                                "window": w,
                                "w_at": at,
                                "source_id": source["source_id"],
                            }
                        )
                freshest = {}
                for bucket, cands in freshest_cands.items():
                    best = pick_best_window(
                        cands, now=stamp, tolerance=WINDOW_MATCH_SECONDS
                    )
                    if best is not None:
                        freshest[bucket] = (best["w_at"], best["window"])
                reported = {}
                for w_at, w in freshest.values():
                    reported[w["bucket"]] = w_at
                    reset = w.get("resets_at")
                    if (
                        critical > 0
                        and 0 < w["remaining"] <= critical
                        and finite(reset)
                        and stamp < reset <= stamp + HOLD_LIMIT_SECONDS
                    ):
                        parts.append(
                            {
                                "kind": "critical",
                                "bucket": w["bucket"],
                                "until": reset + HOLD_GRACE_SECONDS,
                                "evidence_at": w_at,
                                # What applicable() needs to judge a later model switch.
                                **{k: w[k] for k in ("group", "model") if k in w},
                            }
                        )
                held = {p["bucket"] for p in parts}
                for part in json.loads(prior["binding"]) if prior else []:
                    if (
                        part.get("kind") == "critical"
                        and part["bucket"] not in held
                        and finite(part.get("until"))
                        and part["until"] > stamp
                        and applicable(part, row["provider"], row["model"])
                        # A newer reading of this bucket decides; it no longer holds.
                        and not (
                            part["bucket"] in reported
                            and reported[part["bucket"]] > part["evidence_at"]
                        )
                    ):
                        parts.append(part)
            self._save_hold(db, member, prior, parts, stamp)
        # A member no longer reconciled here (left its teams, or Claude management was
        # switched off) keeps no automatic hold: without fresh judgement, fail open.
        for stale in db.execute(
            "SELECT * FROM native_quota_holds WHERE hold_until IS NOT NULL"
        ).fetchall():
            if stale["member_id"] not in seen:
                self._save_hold(db, stale["member_id"], stale, [], stamp)

    @staticmethod
    def _save_hold(db, member_id, prior, parts, stamp):
        parts = sorted(parts, key=lambda p: (p["bucket"], p["kind"]))
        value = (
            max((p["until"] for p in parts), default=None),
            None
            if not parts
            else "cooldown"
            if any(p["kind"] == "cooldown" for p in parts)
            else "critical",
            json.dumps(parts, sort_keys=True),
            max((p["evidence_at"] for p in parts), default=None),
        )
        if prior and (
            prior["hold_until"],
            prior["kind"],
            prior["binding"],
            prior["evidence_at"],
        ) == value:
            return
        if not prior and not parts:
            return
        db.execute(
            """INSERT INTO native_quota_holds(member_id,hold_until,kind,binding,evidence_at,updated)
            VALUES(?,?,?,?,?,?) ON CONFLICT(member_id) DO UPDATE SET hold_until=excluded.hold_until,
            kind=excluded.kind,binding=excluded.binding,evidence_at=excluded.evidence_at,
            updated=excluded.updated""",
            (member_id, *value, stamp),
        )

    @staticmethod
    def _latest_cooldown_reset(row, prior, related, stamp):
        """Track dynamically shifting reset times across same-account sources during cooldown."""
        blocking = current_blocking(
            json.loads(prior["blocking_windows"]), row["provider"], row["model"]
        )
        if not blocking:
            return prior["resets_at"]
        cands_by_bucket = {}
        for candidate in related:
            for w in json.loads(candidate["snapshot"]).get("windows", []):
                bucket = w.get("bucket")
                w_at = w.get("observed_at", candidate["observed_at"])
                if (
                    bucket in blocking
                    and window_exhausted(w)
                    and window_has_reset(w)
                    and finite(w_at)
                    and prior["evidence_at"] <= w_at <= stamp
                ):
                    cands_by_bucket.setdefault(bucket, []).append(
                        {
                            "window": w,
                            "w_at": w_at,
                            "source_id": candidate["source_id"],
                        }
                    )
        latest_resets = {}
        for bucket, cands in cands_by_bucket.items():
            max_at = max(c["w_at"] for c in cands)
            best = pick_best_window(
                [c for c in cands if c["w_at"] == max_at],
                now=stamp,
                tolerance=WINDOW_MATCH_SECONDS,
                allow_ended=True,
            )
            if best is not None:
                latest_resets[bucket] = best["window"]["resets_at"]
        if len(latest_resets) == len(blocking):
            return max(latest_resets.values())
        return prior["resets_at"]

    def _fresh_account_sources(self, db, row, stamp):
        all_verified = db.execute(
            "SELECT * FROM native_quota_sources WHERE provider=? AND association='verified'",
            (row["provider"],),
        ).fetchall()
        matched = self._related_sources(db, row, all_verified)
        return [
            r
            for r in matched
            if r["observed_at"] <= stamp
            and (
                stamp - r["observed_at"] < FRESH_SECONDS
                or (
                    r["provider"] == "claude"
                    and 0 <= stamp - r["received_at"] < FRESH_SECONDS
                )
            )
        ]

    def _sync_dynamic_hold_resets(self, db, rows, stamp, threshold):
        """Keep window-bound cooldown resume_after aligned when the provider's resets_at shifts."""
        for row in rows:
            if row["association"] != "verified":
                continue
            availability = read_availability(db, row["member_id"], now=stamp)
            if (
                availability["status"] != "cooldown"
                or availability["recorded_by"] == RECORDER
                or availability["resume_after"] is None
                or availability["resume_due"]
            ):
                continue
            bucket = hold_window(db, row["member_id"], availability)
            if bucket is None:
                continue
            bucket_cands = []
            for source in self._fresh_account_sources(db, row, stamp):
                meta = json.loads(source["snapshot"])
                view = source_view(source, now=stamp)
                for w in self._effective_windows(source, view, stamp):
                    if w["bucket"] != bucket:
                        continue
                    w_at = w.get("observed_at", source["observed_at"])
                    if w_at > availability["updated"]:
                        bucket_cands.append(
                            {
                                "window": w,
                                "w_at": w_at,
                                "source_id": source["source_id"],
                                "meta": meta,
                            }
                        )
            if not bucket_cands:
                continue
            max_at = max(c["w_at"] for c in bucket_cands)
            best_match = pick_best_window(
                [c for c in bucket_cands if c["w_at"] == max_at],
                now=stamp,
                tolerance=WINDOW_MATCH_SECONDS,
            )
            if best_match is None:
                continue
            match = best_match["window"]
            meta = best_match["meta"]
            if not window_has_reset(match):
                continue
            still_constrained = (
                bool(match.get("blocked"))
                or (
                    match.get("remaining") is not None
                    and match["remaining"] <= max(threshold, 1)
                )
                or (
                    row["provider"] == "codex"
                    and meta.get("ordinary_allowed") is False
                )
            )
            new_reset = match["resets_at"]
            # Only track live shifts while the bucket is still constrained; if the bucket
            # rolled into a brand-new replenished cycle, _release_holds releases it early.
            if not still_constrained or abs(new_reset - availability["resume_after"]) < 60:
                continue
            db.execute(
                "UPDATE member_availability SET resume_after=? WHERE member_id=? AND revision=?",
                (new_reset, row["member_id"], availability["revision"]),
            )
            quota_row = db.execute(
                "SELECT observations FROM member_quota WHERE member_id=? AND availability_revision=?",
                (row["member_id"], availability["revision"]),
            ).fetchone()
            if quota_row:
                obs = json.loads(quota_row["observations"])
                for item in obs:
                    if item.get("bucket") == bucket:
                        item["resets_at"] = new_reset
                db.execute(
                    "UPDATE member_quota SET observations=? WHERE member_id=? AND availability_revision=?",
                    (
                        json.dumps(obs, ensure_ascii=False),
                        row["member_id"],
                        availability["revision"],
                    ),
                )

    def _release_holds(self, db, rows, stamp, threshold):
        """End an explicit hold once fresh native evidence shows work can continue.

        Two kinds, both never for a hold the monitor recorded itself:
        - A held pause bound to a window (hold_window) ends early once the provider reports
          that this window has reset.
        - A pause whose own end has passed (resume_due) ends once a reading taken at or after
          that end shows the member's applicable windows allow work. Until then the record
          keeps saying it expired; an expired timer alone never makes a member ready.
        Neither clears while the automatic policy holds the member in cooldown: that one
        clears only through the native source that reported the exhaustion. The evidence is
        the freshest verified reading of the same provider, from this member or any enrolled
        source on its verified account (as the workbench shows it), observed after the hold
        was recorded. It must allow work (Codex: ordinary use allowed; others: a positive
        remainder with no exhausted applicable window). Indefinite holds stay. After the
        release the record is the monitor's, like any member that was never held.
        """
        released = []
        for row in rows:
            availability = read_availability(db, row["member_id"], now=stamp)
            if availability["status"] != "cooldown" or availability["recorded_by"] == RECORDER:
                continue
            if row["association"] != "verified":
                continue
            expired = availability["resume_due"]
            bucket = None if expired else hold_window(db, row["member_id"], availability)
            if not expired and bucket is None:
                continue
            policy = db.execute(
                "SELECT posture FROM native_quota_policy WHERE member_id=?",
                (row["member_id"],),
            ).fetchone()
            if policy and policy["posture"] == "cooldown":
                continue
            since = (
                max(availability["updated"], availability["resume_after"])
                if expired
                else availability["updated"]
            )
            sources = self._fresh_account_sources(db, row, stamp)
            related = [  # those taken after the hold was recorded (and after its end)
                r
                for r in sources
                if (since <= r["observed_at"] if expired else since < r["observed_at"])
                and availability["updated"] < r["observed_at"]
            ]
            if expired:
                evidence = expired_release_evidence(
                    row, sources, related, stamp, since=since
                )
                if evidence is None:
                    continue
                candidate, meta, windows = evidence
                reported = [w for w in windows if w.get("remaining") is not None]
                window = (
                    min(reported, key=lambda w: w["remaining"])
                    if reported
                    else windows[0]
                    if windows
                    else {}
                )
                bucket = window.get("bucket", "额度")
                related = []  # decided above
            evidence = None
            if not expired:
                bucket_cands = []
                for candidate in related:
                    view = source_view(candidate, now=stamp)
                    c_windows = [
                        w
                        for w in view["windows"]
                        if applicable(w, row["provider"], row["model"]) and not w["stale"]
                    ]
                    for w in c_windows:
                        if w["bucket"] == bucket:
                            w_at = w.get("observed_at", candidate["observed_at"])
                            if w_at > availability["updated"]:
                                bucket_cands.append(
                                    {
                                        "window": w,
                                        "w_at": w_at,
                                        "source_id": candidate["source_id"],
                                        "candidate": candidate,
                                        "meta": json.loads(candidate["snapshot"]),
                                        "windows": c_windows,
                                    }
                                )
                chosen = pick_best_window(
                    bucket_cands, now=stamp, tolerance=WINDOW_MATCH_SECONDS
                )
                if chosen is not None:
                    evidence = (chosen["candidate"], chosen["meta"], chosen["windows"])
            if expired:
                pass  # evidence, windows and bucket were decided per bucket above
            elif evidence is None:
                continue
            else:
                candidate, meta, windows = evidence
                window = next(w for w in windows if w["bucket"] == bucket)
                own_view = source_view(row, now=stamp)
                own_veto = any(
                    window_exhausted(w)
                    and w["bucket"] != bucket
                    and not any(
                        cw["bucket"] == w["bucket"]
                        and not window_exhausted(cw)
                        and window_has_percent(cw)
                        and cw["remaining"] > 0
                        and cw.get("observed_at", candidate["observed_at"])
                        > w.get("observed_at", row["observed_at"])
                        and window_fresh_age(
                            cw.get("observed_at", candidate["observed_at"]), stamp
                        )
                        and (
                            not window_has_reset(w)
                            or (
                                window_has_reset(cw)
                                and cw["resets_at"]
                                >= w["resets_at"] - WINDOW_MATCH_SECONDS
                            )
                        )
                        for cw in windows
                    )
                    for w in self._own_restrictive_windows(row, own_view, stamp)
                )
                if (
                    not window_has_reset(window)
                    or window["resets_at"] <= availability["resume_after"] + WINDOW_MATCH_SECONDS
                    or own_veto
                    or any(window_exhausted(w) for w in windows)
                    or (row["provider"] == "codex" and meta.get("ordinary_allowed") is not True)
                    or (row["provider"] != "codex" and not (window.get("remaining") or 0) > 0)
                ):
                    continue
            remaining = window.get("remaining")
            known = [w["remaining"] for w in windows if w.get("remaining") is not None]
            posture = "conserve" if known and min(known) <= threshold else "normal"
            ends = time.strftime("%m-%d %H:%M", time.localtime(availability["resume_after"]))
            left = f"剩余 {remaining:g}%" if remaining is not None else "允许继续使用"
            reason = (
                f"{availability['recorded_by']} 记录的暂停已于 {ends} 到期；"
                f"原生客户端报告 {bucket} {left}，已恢复为可用。"
                if expired
                else f"原生客户端报告 {bucket} 已进入新的额度窗口"
                + (f"（剩余 {remaining:g}%）" if remaining is not None else "")
                + f"；{availability['recorded_by']} 记录的暂停原定到 {ends}，现提前结束。"
            )
            observations = validate_observations(
                [
                    {
                        "source": w.get("source") or meta["source"],
                        "scope": "window",
                        "bucket": w["bucket"],
                        "observed_at": seen,
                        "expires_at": seen + FRESH_SECONDS,
                        "remaining": w.get("remaining"),
                        "unit": "percent" if w.get("remaining") is not None else None,
                        "resets_at": w.get("resets_at")
                        if window_has_reset(w) and w["resets_at"] > seen
                        else None,
                    }
                    for w in windows
                    for seen in [w.get("observed_at") or candidate["observed_at"]]
                ][:8],
                max(stamp, candidate["observed_at"]),
            )
            _save_availability(
                db, row["member_id"], availability["revision"], "ready", reason, None, stamp, RECORDER
            )
            db.execute(
                """INSERT INTO member_quota(member_id,posture,availability_revision,observations)
                VALUES(?,?,?,?) ON CONFLICT(member_id) DO UPDATE SET posture=excluded.posture,
                availability_revision=excluded.availability_revision,observations=excluded.observations""",
                (
                    row["member_id"],
                    posture,
                    availability["revision"] + 1,
                    json.dumps(observations, ensure_ascii=False),
                ),
            )
            released.append(
                {
                    "member_id": row["member_id"],
                    "posture": posture,
                    "reason": reason,
                    "account_key": row["account_key"],
                }
            )
        return released

    def _notify(self, db, transitions):
        grouped = {}
        for event in transitions:
            for row in db.execute(
                """SELECT t.id,m.alias FROM peer_members pm JOIN peer_teams t ON t.id=pm.team_id
                JOIN members m ON m.id=pm.member_id WHERE pm.member_id=? AND pm.state='active' AND t.state='active'""",
                (event["member_id"],),
            ):
                grouped.setdefault(
                    (row["id"], event["account_key"], event["posture"]), []
                ).append({**event, "alias": row["alias"]})
        for (team, _, posture), events in grouped.items():
            recipients = {
                r[0]
                for r in db.execute(
                    "SELECT member_id FROM peer_members WHERE team_id=? AND state='active'",
                    (team,),
                )
            }
            body = (
                "Native Team 自动额度监控（程序观测，不是模型报告）："
                + ", ".join(x["alias"] for x in events)
                + f" → {posture}。"
                + events[0]["reason"]
                + " 保留现有任务归属和检查点；其他成员可继续独立工作。接管在途写入仍需先确认原执行者已停止。"
            )
            PeerStore(self.store)._publish(
                db,
                events[0]["member_id"],
                team,
                "quota",
                body,
                "native-quota:" + new_id(),
                recipients,
            )
