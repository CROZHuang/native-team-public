"""Non-model native quota collection owned by the existing notification monitor."""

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
    TARGETS as CLAUDE_TARGETS,
    WINDOWS as CLAUDE_WINDOWS,
    read_observation,
    read_private_metadata,
    read_standalone_observation,
)
from .quota_capture import atomic_json, finite, pseudonym, read_json, text, timestamp
from .quota_native import CodexQuotaClient, capture_directory, publish_runtimes
from .quota_store import (
    QuotaStore,
    applicable,
    claude_display_sources,
    parse_shared_claude,
    shared_claude_account,
)
from .recovery import Recovery
from .schema import has_native_quota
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
        self.last_agy_probe_at = 0.0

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

    def collect_agy(self):
        with readonly_snapshot(self.store.state) as db:
            if db is None or not has_native_quota(db):
                raise ValueError("Native quota schema not installed")
            runtimes = publish_runtimes(db, self.store.state)
        directory = self.store.state / "quota"
        key = (directory / "identity.key").read_bytes()
        captured = rejected = 0
        for path in sorted(directory.glob("agy-*.json"))[:64]:
            try:
                captured += self._ingest_agy_file(path, runtimes, key)
            except (OSError, ValueError, TypeError, KeyError, TeamError):
                # One damaged/obsolete callback file must not hide another peer's zero.
                rejected += 1
        captured += self._ingest_standalone_agy(directory)
        captured += self._probe_agy_post_reset(directory, key)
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

    def _ingest_agy_file(self, path, runtimes, key):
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
            self.service.ingest(
                target["member_id"],
                expected,
                value["connection"],
                meta["session_key"],
                meta["model"],
                meta,
                value["observed_at"],
                value["received_at"],
                model_at=value["received_at"],  # this session's own statusline callback
            )
            self.seen[path.name] = signature
        return 1

    def _ingest_standalone_agy(self, directory):
        path = directory / "standalone-agy.json"
        if not path.exists():
            return 0
        try:
            raw = read_private_metadata(path, 65536)
        except (FileNotFoundError, OSError, ValueError):
            return 0
        accounts = raw.get("accounts") if isinstance(raw, dict) else None
        if not isinstance(accounts, dict) or not accounts:
            return 0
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
                or observed <= row["observed_at"]
                or not isinstance(meta, dict)
            ):
                continue
            sig_key = f"standalone-agy:{row['member_id']}"
            sig = (observed, received)
            if self.seen.get(sig_key) == sig:
                continue
            merged_meta = {
                **meta,
                "session_key": row["session_key"],
                "model": row["model"],
            }
            try:
                self.service.ingest(
                    row["member_id"],
                    row["source_id"],
                    row["connection"],
                    row["session_key"],
                    row["model"],
                    merged_meta,
                    observed,
                    max(received, row["received_at"]),
                )
                self.seen[sig_key] = sig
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

    def _probe_agy_post_reset(self, directory, key):
        """Throttled non-model `agy usage --json` probe only when an active AGY member passed reset."""
        now = time.time()
        if now - self.last_agy_probe_at < 120:
            return 0
        with readonly_snapshot(self.store.state) as db:
            if db is None or not has_native_quota(db):
                return 0
            rows = db.execute(
                """SELECT s.*, p.posture AS policy_posture, p.resets_at AS policy_reset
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
                av = read_availability(db, row["member_id"], now=now)
                needs_probe = False
                if av["status"] == "cooldown" and av["resume_due"]:
                    needs_probe = True
                elif (
                    row["policy_posture"] == "cooldown"
                    and finite(row["policy_reset"])
                    and 0 < row["policy_reset"] <= now
                    and row["observed_at"] < row["policy_reset"]
                ):
                    needs_probe = True
                else:
                    try:
                        for w in json.loads(row["snapshot"]).get("windows", []):
                            rst = w.get("resets_at")
                            rem = w.get("remaining")
                            if (
                                applicable(w, "agy", row["model"])
                                and finite(rst)
                                and 0 < rst <= now
                                and row["observed_at"] < rst
                                and (rem is None or rem <= 14)
                            ):
                                needs_probe = True
                                break
                    except (ValueError, TypeError):
                        pass
                if needs_probe:
                    waiting.append(row)
        if not waiting:
            return 0
        self.last_agy_probe_at = now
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
        probe_stamp = time.time()
        windows = [windows_by_bucket[k] for k in sorted(windows_by_bucket)]
        updated = 0
        for row in waiting:
            if row["account_key"] != probed_account:
                continue
            meta = {
                "provider": "agy",
                "source": "agy native statusline",
                "account_key": probed_account,
                "session_key": row["session_key"],
                "model": row["model"],
                "windows": windows,
            }
            try:
                self.service.ingest(
                    row["member_id"],
                    row["source_id"],
                    row["connection"],
                    row["session_key"],
                    row["model"],
                    meta,
                    probe_stamp,
                    max(probe_stamp, row["received_at"]),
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

    def collect_claude(self):
        with readonly_snapshot(self.store.state) as db:
            if db is None or not has_native_quota(db):
                raise ValueError("Native quota schema not installed")
            members = db.execute(CLAUDE_TARGETS).fetchall()
        directory = self.store.state / "quota"
        key = (directory / "identity.key").read_bytes()
        captured = rejected = 0
        for member in members:
            digest = pseudonym(key, "claude-session", member["native_id"])
            path = directory / f"claude-{digest}.json"
            try:
                value = read_observation(path, member["id"], digest)
                signature = (member["id"], value["received_at"])
                if self.seen.get(path.name) != signature:
                    self.service.ingest(
                        member["id"],
                        "claude-" + digest,
                        digest,
                        digest,
                        value["model"],
                        value["metadata"],
                        value["observed_at"],
                        value["received_at"],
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
        captured += self._ingest_standalone_claude(directory, members, key)
        detail = (
            f"{len(members)} 个已登记会话，{captured} 个已收到原生状态栏快照。"
            if members
            else "等待 Claude Code 会话登记。"
        )
        if rejected:
            detail += f"有 {rejected} 份快照未通过校验。"
        with readonly_snapshot(self.store.state) as db:
            account = shared_claude_account(self.store.state, db, now=time.time())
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

    def _ingest_standalone_claude(self, directory, members, key):
        if not members or parse_shared_claude(self.store.state) != ("machine",):
            return 0
        path = directory / "standalone-claude.json"
        if not path.exists():
            return 0
        try:
            standalone = read_standalone_observation(path)
        except (FileNotFoundError, OSError, ValueError):
            return 0
        s_windows = {
            w["bucket"]: w
            for w in standalone["metadata"].get("windows", [])
            if isinstance(w, dict) and w.get("bucket") in CLAUDE_WINDOWS
        }
        if not s_windows:
            return 0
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
            own_windows = {}
            if own and own["association"] == "verified":
                try:
                    for w in json.loads(own["snapshot"]).get("windows", []):
                        own_windows[w["bucket"]] = w
                except (ValueError, TypeError, KeyError):
                    own_windows = {}
            elif own and own["association"] != "verified":
                continue
            merged = []
            fresher = own is None
            for bucket in CLAUDE_WINDOWS:
                ow = own_windows.get(bucket)
                sw = s_windows.get(bucket)
                o_at = ow.get("observed_at") if isinstance(ow, dict) else None
                s_at = sw.get("observed_at") if isinstance(sw, dict) else None
                if finite(s_at) and (not finite(o_at) or s_at > o_at):
                    merged.append(dict(sw))
                    fresher = True
                elif isinstance(ow, dict):
                    merged.append(dict(ow))
                elif isinstance(sw, dict):
                    merged.append(dict(sw))
                else:
                    merged.append({"bucket": bucket, "remaining": None, "resets_at": None})
            if not fresher:
                continue
            observed = max(
                (w["observed_at"] for w in merged if finite(w.get("observed_at"))),
                default=standalone["observed_at"],
            )
            received = max(
                standalone["received_at"],
                own["received_at"] if own else 0,
                observed,
            )
            sig_key = f"standalone-claude:{member_id}"
            sig = (observed, standalone["received_at"])
            if self.seen.get(sig_key) == sig:
                continue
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
                )
                self.seen[sig_key] = sig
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
