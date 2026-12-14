"""Offer bounded recovery to an already-running, native-owned read-only watch.

The monitor records an offer; only agy's native background completion can wake a model.
Neither reset time nor an offer releases availability, claims work or proves execution.
"""


try:
    import fcntl
except ImportError:
    fcntl = None
import hashlib
import json
import os
from pathlib import Path
import time

from .checkouts import project_path
from .availability import read_availability
from .file_locks import acquire_exclusive_nowait
from .peers import PeerStore
from .quota_capture import (
    atomic_json,
    finite,
    pick_best_window,
    process_info,
    read_json,
    window_exhausted,
    window_has_reset,
)
from .quota_native import enrolled_agy_runtimes, enrolled_claude_clients
from .quota_store import FRESH_SECONDS, RECORDER, applicable, current_blocking
from .schema import has_recovery
from .startup import console_entry
from .store import TeamError

RESET_GRACE = 90
RECEIPT_GRACE = 120
WAITS_DIR = "waits"
WAIT_PROBE_LOCK = "probe.lock"


class WaitRegistration:
    """Hold an OS-locked wait metadata entry on Windows so `_watches` never reads cmdlines."""

    def __init__(self, state, project, alias, mode, *, enabled=None):
        self.state = Path(state)
        self.project = str(project)
        self.alias = alias
        self.mode = mode
        self.enabled = (os.name == "nt") if enabled is None else enabled
        self._lock = None
        self._lock_path = None
        self._meta_path = None

    def __enter__(self):
        if not self.enabled or os.name != "nt":
            return self
        try:
            from .win_proc import probe_lock_held, process_creation_time

            pid = os.getpid()
            ct = process_creation_time(pid)
            if ct is None:
                return self
            waits_dir = self.state / WAITS_DIR
            waits_dir.mkdir(parents=True, exist_ok=True)
            probe_slot = waits_dir / WAIT_PROBE_LOCK
            probe_slot.open("a").close()
            # Best-effort sweep of unheld leftover entries from previous crashed waits.
            for old_meta in list(waits_dir.glob("wait-*.json"))[:32]:
                old_lock = old_meta.with_suffix(".lock")
                if probe_lock_held(old_lock, probe_slot) is False:
                    try:
                        old_meta.unlink(missing_ok=True)
                        old_lock.unlink(missing_ok=True)
                    except OSError:
                        pass
            stem = f"wait-{pid}-{ct}"
            lock_path = waits_dir / f"{stem}.lock"
            meta_path = waits_dir / f"{stem}.json"
            lock = lock_path.open("a")
            try:
                acquire_exclusive_nowait(lock)
            except BaseException:
                lock.close()
                return self
            self._lock = lock
            self._lock_path = lock_path
            self._meta_path = meta_path
            atomic_json(
                meta_path,
                {
                    "version": 1,
                    "pid": pid,
                    "start": str(ct),
                    "instance": f"win:{pid}:{ct}",
                    "mode": self.mode,
                    "project": self.project,
                    "alias": self.alias,
                    "state": str(self.state.resolve()),
                },
            )
        except OSError:
            self._cleanup()
        return self

    def _cleanup(self):
        if self._lock is not None:
            try:
                self._lock.close()
            except OSError:
                pass
            self._lock = None
        for path in (self._meta_path, self._lock_path):
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        self._meta_path = None
        self._lock_path = None

    def __exit__(self, *exc):
        self._cleanup()


def process_instance(pid=None, proc=Path("/proc")):
    if os.name == "nt" and proc == Path("/proc"):
        from .win_proc import win_process_instance

        return win_process_instance(pid)
    # The native sandbox may have a PID namespace. /proc/self is authoritative even
    # when /proc is mounted from a different namespace than os.getpid(). Compare
    # the innermost PID + namespace inode + start time, which the host can also read.
    base = proc / (str(pid) if pid is not None else "self")
    try:
        stat = (base / "stat").read_text()
        started = stat[stat.rindex(")") + 2 :].split()[19]
        inner = next(
            line.split()[-1]
            for line in (base / "status").read_text().splitlines()
            if line.startswith("NSpid:")
        )
        namespace = (base / "ns/pid").stat().st_ino
        boot = (proc / "sys/kernel/random/boot_id").read_text().strip()
    except (OSError, ValueError, IndexError, StopIteration):
        return None
    return f"{boot}:{namespace}:{inner}:{started}"


def agy_lock_held(state, project, alias):
    """Return True if an agy alias lock is actively held, False if unlocked, None if unreadable."""
    return alias_lock_held(state, "agy", project, alias)


def alias_lock_held(state, provider, project, alias):
    """Whether a live MCP connection holds this agy or Claude alias: True, False, or None if unreadable."""
    digest = hashlib.sha256(f"{project}\0{alias}".encode()).hexdigest()
    state_dir = Path(state)
    path = state_dir / f"{provider}-{digest}.lock"
    if os.name == "nt":
        from .identity import ALIAS_PROBE_LOCK
        from .win_proc import probe_lock_held

        return probe_lock_held(path, state_dir / ALIAS_PROBE_LOCK)
    if fcntl is None:
        return None
    try:
        with path.open("rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
            return False
    except FileNotFoundError:
        return False
    except OSError:
        return None


def agy_watches(db, state, proc=Path("/proc")):
    """Inspect command options only in descendants of enrolled agy processes.

    No terminal, environment, provider database or conversation content is read.
    A helper started by Codex or an unrelated shell cannot stand in for a native watch.
    """
    runtimes = enrolled_agy_runtimes(db, state, proc)
    if not runtimes:
        return {"recovery": {}, "inbox": {}, "visible": set()}
    roots = {
        int(key.split(":")[1]): value["member_id"] for key, value in runtimes.items()
    }
    return _watches(db, state, roots, proc)


def claude_watches(db, state, proc=Path("/proc")):
    """Live inbox waits inside each enrolled Claude Code session, found as for agy.

    Claude has no recovery mode, so only "inbox" can be filled. "visible" lists the lanes
    whose client process was found: for any other lane a count would be a guess.
    """
    roots = enrolled_claude_clients(db, state, proc)
    if not roots:
        return {"recovery": {}, "inbox": {}, "visible": set()}
    return _watches(db, state, roots, proc)


def inbox_waits(db, state, proc=Path("/proc")):
    """How many inbox waits run inside each connected agy or Claude session: {member: count}.

    Only a session whose own client process was found is listed; for any other member a
    count would be a guess, and a closed session is not reported at all. Raises OSError
    where local processes cannot be inspected.
    """
    roots = {
        int(key.split(":")[1]): value["member_id"]
        for key, value in enrolled_agy_runtimes(db, state, proc).items()
    }
    roots.update(enrolled_claude_clients(db, state, proc))
    if not roots:
        return {}
    found = _watches(db, state, roots, proc)
    return {member: len(found["inbox"].get(member, [])) for member in found["visible"]}


def _win_watches(db, state, roots):
    """Discover live waits on Windows via kernel-locked wait entries + Win32 ancestor proof."""
    from .win_proc import (
        find_root_ancestor,
        probe_lock_held,
        process_creation_time,
        snapshot_tree,
    )

    members = {
        r["id"]: r
        for r in db.execute(
            "SELECT id,alias,project FROM members WHERE provider IN ('agy','claude')"
        )
    }
    result = {"recovery": {}, "inbox": {}}
    state_resolved = Path(state).resolve()
    waits_dir = state_resolved / WAITS_DIR
    if not waits_dir.is_dir():
        return {"recovery": {}, "inbox": {}, "visible": set(roots.values())}
    tree = snapshot_tree()
    probe_slot = waits_dir / WAIT_PROBE_LOCK
    for meta_path in sorted(waits_dir.glob("wait-*.json"))[:256]:
        lock_path = meta_path.with_suffix(".lock")
        if probe_lock_held(lock_path, probe_slot) is not True:
            continue
        try:
            meta = read_json(meta_path, 4096)
        except (FileNotFoundError, OSError, ValueError):
            continue
        if (
            not isinstance(meta, dict)
            or meta.get("version") != 1
            or type(meta.get("pid")) is not int
            or meta["pid"] <= 0
        ):
            continue
        pid = meta["pid"]
        ct = process_creation_time(pid)
        if ct is None or str(ct) != str(meta.get("start")):
            continue
        root_pid = find_root_ancestor(pid, roots, tree)
        if root_pid is None:
            continue
        actor = roots[root_pid]
        if actor not in members:
            continue
        mode = meta.get("mode", "all")
        if (
            mode not in {"recovery", "actionable", "all"}
            or meta.get("alias") != members[actor]["alias"]
        ):
            continue
        try:
            if (
                str(project_path(state_resolved, meta.get("project", "")))
                != members[actor]["project"]
            ):
                continue
            if Path(meta.get("state", "")).resolve() != state_resolved:
                continue
        except (OSError, ValueError, TeamError):
            continue
        instance = f"win:{pid}:{ct}"
        bucket = "recovery" if mode == "recovery" else "inbox"
        result[bucket].setdefault(actor, []).append(instance)
    return {
        "recovery": {
            actor: sorted(set(instances))
            for actor, instances in result["recovery"].items()
        },
        "inbox": {
            actor: sorted(set(instances))
            for actor, instances in result["inbox"].items()
        },
        "visible": set(roots.values()),
    }


def _watches(db, state, roots, proc):
    """Waits among the descendants of each member's own client process (roots: {pid: member})."""
    if os.name == "nt" and proc == Path("/proc"):
        return _win_watches(db, state, roots)
    members = {
        r["id"]: r
        for r in db.execute(
            "SELECT id,alias,project FROM members WHERE provider IN ('agy','claude')"
        )
    }
    executable = console_entry().resolve()
    infos = {}
    paths = [p for p in proc.iterdir() if p.name.isdigit()]
    for path in paths:
        info = process_info(int(path.name), proc)
        if info:
            infos[info["pid"]] = info
    result = {"recovery": {}, "inbox": {}}
    for pid, info in infos.items():
        if not info["exe"].startswith("python"):
            continue
        parent = info["parent"]
        for _ in range(24):
            if parent in roots or parent not in infos:
                break
            parent = infos[parent]["parent"]
        actor = roots.get(parent)
        if not actor:
            continue
        try:
            with (proc / str(pid) / "cmdline").open("rb") as stream:
                raw = stream.read(8193)
            if len(raw) > 8192:
                continue
            args = raw.rstrip(b"\0").decode().split("\0")
            # The installed Python console entry point (or a symlink to it, e.g.
            # ~/.local/bin/native-team) preserves exact argparse options.
            if len(args) < 3 or Path(args[1]).resolve() != executable:
                continue
            args = args[2:]
            options = {}
            if args and args[0] == "--state":
                options["--state"] = args[1]
                args = args[2:]
            if not args or args[0] != "wait":
                continue
            args = args[1:]
            if len(args) % 2 or len(set(args[::2])) != len(args) // 2:
                continue
            options.update(zip(args[::2], args[1::2]))
            mode = options.get("--mode", "all")
            if (
                "--project" not in options
                or mode not in {"recovery", "actionable", "all"}
                or options.get("--alias") != members[actor]["alias"]
            ):
                continue
            if (
                str(project_path(state, options["--project"]))
                != members[actor]["project"]
            ):
                continue
            if (
                Path(
                    options.get("--state", Path.home() / ".local/state/native-team")
                ).resolve()
                != Path(state).resolve()
            ):
                continue
            instance = process_instance(pid, proc)
            if instance:
                bucket = "recovery" if mode == "recovery" else "inbox"
                result[bucket].setdefault(actor, []).append(instance)
        except (OSError, ValueError, IndexError, UnicodeError):
            continue
    return {
        "recovery": {
            actor: sorted(instances) for actor, instances in result["recovery"].items()
        },
        "inbox": {
            actor: sorted(instances) for actor, instances in result["inbox"].items()
        },
        "visible": set(roots.values()),
    }


def native_watches(db, state, proc=Path("/proc")):
    """Discover live --mode recovery watches inside enrolled agy runtimes."""
    return agy_watches(db, state, proc)["recovery"]


def inbox_watches(db, state, proc=Path("/proc")):
    """Discover live --mode actionable/all watches inside enrolled agy runtimes."""
    return agy_watches(db, state, proc)["inbox"]


def read_recovery(db, actor):
    if not has_recovery(db):
        return None
    row = db.execute(
        "SELECT * FROM native_quota_recovery WHERE member_id=?", (actor,)
    ).fetchone()
    return dict(row) if row else None


def recovery_signal(db, actor, availability, instance):
    """Read-only predicate; process identity prevents duplicate/PID-reuse consumption."""
    value = read_recovery(db, actor)
    if (
        not value
        or value["state"] not in {"offered", "unconfirmed"}
        or value["target"] != instance
    ):
        return None
    if availability["status"] == "cooldown" and availability["recorded_by"] != RECORDER:
        return None  # an explicit pause, also once expired, until its release is recorded
    if not db.execute(
        """SELECT 1 FROM peer_members p JOIN peer_teams t ON t.id=p.team_id
        WHERE p.member_id=? AND p.state='active' AND t.state='active' LIMIT 1""",
        (actor,),
    ).fetchone():
        return None
    return value


def _incident(db, member, policy):
    """Use all recorded blocking windows, not just the latest partial refresh."""
    driver = db.execute(
        "SELECT * FROM native_quota_sources WHERE source_id=?",
        (policy["blocking_source"],),
    ).fetchone()
    if not driver or driver["association"] != "verified":
        return "", None
    own = db.execute(
        "SELECT * FROM native_quota_sources WHERE member_id=?", (member["id"],)
    ).fetchone()
    if (
        not own
        or own["association"] != "verified"
        or (
            driver["member_id"] != member["id"]
            and (not own["account_key"] or own["account_key"] != driver["account_key"])
        )
    ):
        return "", None
    driver_windows = {
        w["bucket"]: w
        for w in json.loads(driver["snapshot"])["windows"]
        if applicable(w, "agy", own["model"])
    }
    blocking = current_blocking(json.loads(policy["blocking_windows"]), "agy", own["model"])
    windows = dict(driver_windows)
    if own["account_key"] and blocking:
        peers = db.execute(
            """SELECT source_id, observed_at, snapshot FROM native_quota_sources
               WHERE provider='agy' AND association='verified' AND account_key=?""",
            (own["account_key"],),
        ).fetchall()
        cands_by_bucket = {}
        max_at = max(
            [driver["observed_at"]] + [p["observed_at"] for p in peers],
            default=driver["observed_at"],
        )
        for peer in peers:
            for w in json.loads(peer["snapshot"]).get("windows", []):
                bucket = w.get("bucket")
                if (
                    bucket not in blocking
                    or not applicable(w, "agy", own["model"])
                    or not window_exhausted(w)
                    or not window_has_reset(w)
                ):
                    continue
                w_at = w.get("observed_at", peer["observed_at"])
                drv = driver_windows.get(bucket)
                drv_at = (
                    drv.get("observed_at", driver["observed_at"])
                    if drv is not None
                    else policy["evidence_at"]
                )
                if finite(w_at) and (not finite(drv_at) or w_at >= drv_at):
                    cands_by_bucket.setdefault(bucket, []).append(
                        {
                            "window": w,
                            "w_at": w_at,
                            "source_id": peer["source_id"],
                        }
                    )
        for bucket, cands in cands_by_bucket.items():
            max_at = max(c["w_at"] for c in cands)
            best = pick_best_window(
                [c for c in cands if c["w_at"] == max_at],
                now=max_at,
                allow_ended=True,
            )
            if best is not None:
                windows[bucket] = best["window"]
    resets = [windows.get(bucket, {}).get("resets_at") for bucket in blocking]
    reset = max(resets) if resets and all(finite(r) and r > 0 for r in resets) else None
    key = hashlib.sha256(
        json.dumps(
            [driver["source_id"], own["account_key"], blocking, reset], sort_keys=True
        ).encode()
    ).hexdigest()
    return key, reset + RESET_GRACE if reset is not None else None


class Recovery:
    def __init__(self, store):
        self.store = store

    def reconcile(self, *, now=None, watches=None):
        stamp = time.time() if now is None else now
        if watches is None:
            with self.store.readonly() as db:
                watches = native_watches(db, self.store.state)
        with self.store.transaction() as db:
            if not has_recovery(db):
                return
            members = db.execute("""SELECT m.* FROM members m WHERE m.provider='agy' AND EXISTS(
                SELECT 1 FROM peer_members p JOIN peer_teams t ON t.id=p.team_id WHERE p.member_id=m.id
                AND p.state='active' AND t.state IN ('active','paused'))""").fetchall()
            for member in members:
                self._reconcile_member(db, member, watches.get(member["id"], []), stamp)

    def _reconcile_member(self, db, member, watches, stamp):
        actor = member["id"]
        old = read_recovery(db, actor)
        policy = db.execute(
            "SELECT * FROM native_quota_policy WHERE member_id=?", (actor,)
        ).fetchone()
        availability = read_availability(db, actor, now=stamp)
        active = db.execute(
            """SELECT t.id FROM peer_members p JOIN peer_teams t ON t.id=p.team_id
            WHERE p.member_id=? AND p.state='active' AND t.state='active'""",
            (actor,),
        ).fetchall()
        value = (
            dict(old)
            if old
            else dict(
                member_id=actor,
                incident="",
                due_at=None,
                target=None,
                offered_at=None,
                received_at=None,
                confirmed_at=None,
                state="unarmed",
                detail="",
                watch_count=0,
                updated=stamp,
            )
        )
        value["watch_count"] = len(watches)
        automatic = (
            availability["status"] == "cooldown"
            and availability["recorded_by"] == RECORDER
        )
        valid_incident = True
        reset_known = True
        if automatic and policy and policy["posture"] == "cooldown":
            incident, due = _incident(db, member, policy)
            valid_incident = bool(incident)
            reset_known = due is not None
            # A partial native refresh must not erase an already-spent attempt. Nor
            # may an older/reset-backwards snapshot reopen a previously attempted time.
            spent_later = (
                value["offered_at"] is not None
                and value["due_at"] is not None
                and due is not None
                and due <= value["due_at"]
            )
            if (
                incident
                and due is not None
                and incident != value["incident"]
                and not spent_later
            ):
                value.update(
                    incident=incident,
                    due_at=due,
                    target=None,
                    offered_at=None,
                    received_at=None,
                    confirmed_at=None,
                )
        verified = bool(
            value["incident"]
            and policy
            and policy["posture"] in {"normal", "conserve"}
            and 0 <= stamp - policy["evidence_at"] < FRESH_SECONDS
        )
        if verified and value["confirmed_at"] is None:
            value["confirmed_at"] = stamp
        if value["offered_at"] is not None:
            receipt = db.execute(
                """SELECT MIN(d.received_at) FROM peer_deliveries d JOIN peer_messages m ON m.id=d.message_id
                WHERE d.recipient=? AND m.request_key=? AND d.received_at IS NOT NULL""",
                (actor, "native-recovery:" + value["incident"]),
            ).fetchone()[0]
            value["received_at"] = receipt
        if not active:
            value.update(state="paused", detail="团队已暂停；不发起恢复尝试。")
        elif availability["status"] == "cooldown" and not automatic:
            value.update(
                state="explicit_hold",
                detail="人工暂停已到期；等待到期后的原生额度读数解除暂停，在此之前不发起恢复尝试。"
                if availability["resume_due"]
                else "保留人工或原生会话设置的冷却；不自动覆盖。",
            )
        elif automatic and not valid_incident:
            value.update(
                state="unknown_reset",
                detail="额度来源关联不完整；不使用旧来源的恢复时间。",
            )
        elif automatic and not reset_known:
            value.update(
                state="unknown_reset",
                detail="重置时间不完整；保留等待，不猜测恢复时间。",
            )
        elif automatic and value["received_at"] is not None:
            value.update(
                state="received",
                detail="原生会话已读取恢复通知；继续执行与额度确认分别核验。",
            )
        elif value["offered_at"] is not None and value["received_at"] is None:
            uncertain = stamp - value["offered_at"] >= RECEIPT_GRACE
            value.update(
                state="unconfirmed" if uncertain else "offered",
                detail="恢复信号已发出，尚无原生回执；同一重置不重复触发。"
                if uncertain
                else "已向原生恢复等待任务提供一次信号，等待原生回执。",
            )
        elif not watches:
            value.update(
                state="unarmed",
                detail="未发现原生恢复等待任务；窗口打开本身不能保证自动续跑。",
            )
        elif automatic and value["due_at"] is None:
            value.update(
                state="unknown_reset",
                detail="重置时间不完整；保留等待，不猜测恢复时间。",
            )
        elif automatic and stamp < value["due_at"]:
            value.update(
                state="waiting_reset",
                detail="原生恢复等待任务已就绪，等待已记录的重置时间。",
            )
        elif (automatic or verified) and value["offered_at"] is None:
            value.update(
                state="offered",
                target=watches[0],
                offered_at=stamp,
                detail="已向原生恢复等待任务提供一次信号，等待原生回执。",
            )
            for team in active:
                PeerStore(self.store)._publish(
                    db,
                    actor,
                    team["id"],
                    "quota",
                    "Native Team 自动恢复通知（程序信号，不是模型报告）：本会话的原生恢复等待任务获准进行一次恢复尝试。"
                    "重置时间不等于额度已恢复。若你已由原生客户端重新执行，请读取并确认团队上下文，核对原生额度或本次实际可执行状态，"
                    "用自己的 team_availability 记录恢复依据，再从检查点继续原授权任务。保留暂停、权限与任务归属；重新建立独立的 --mode recovery 等待任务。",
                    "native-recovery:" + value["incident"],
                    {actor},
                )
        else:
            value.update(
                state="armed",
                detail="原生恢复等待任务已就绪；当前没有自动冷却需要恢复。",
            )
        if old and all(old[k] == value[k] for k in value if k != "updated"):
            return
        value["updated"] = stamp
        columns = list(value)
        db.execute(
            f"INSERT INTO native_quota_recovery({','.join(columns)}) VALUES({','.join('?' for _ in columns)}) "
            "ON CONFLICT(member_id) DO UPDATE SET "
            + ",".join(f"{k}=excluded.{k}" for k in columns if k != "member_id"),
            [value[k] for k in columns],
        )
