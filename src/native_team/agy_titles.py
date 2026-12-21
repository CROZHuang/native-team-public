"""Read-only AGY explicit title lookup from local `conversation_summaries.db`.

Reads only explicit `title` metadata for confirmed UUIDs; never reads `preview`,
`raw_summary`, FTS tables, or transcripts; never copies DB files; and only opens
SQLite in modes that will not create `-wal`/`-shm`.
"""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import math
from pathlib import Path
import re
import sqlite3

DB_NAME = "conversation_summaries.db"
DB_TIMEOUT = 0.2
_MAGIC = b"SQLite format 3\x00"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
_TS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?"
    r"(?:\s*(Z|z|UTC|[+-]\d{2}:?\d{2}))?(?:\s+[A-Z]{2,5})?(?:\s+m=[+-]?[0-9.]+)?$"
)
_COLS = (
    "conversation_id",
    "title",
    "last_modified_time",
    "parent_conversation_id",
    "nesting_depth",
    "app_data_dir",
)


def _homes(cli_home, desktop_home) -> list[tuple[str, Path]]:
    if cli_home is None and desktop_home is None:
        raw = [
            ("cli", Path.home() / ".gemini/antigravity-cli"),
            ("desktop", Path.home() / ".gemini/antigravity"),
        ]
    else:
        raw = [
            (kind, Path(home).expanduser())
            for kind, home in (("cli", cli_home), ("desktop", desktop_home))
            if home is not None and str(home).strip()
        ]
    out, seen = [], set()
    for kind, path in raw:
        try:
            canon = path.resolve()
        except OSError:
            canon = path
        if canon not in seen:
            seen.add(canon)
            out.append((kind, canon))
    return out


@contextmanager
def _open_ro(db_path: Path):
    """Open SQLite read-only only when no `-wal`/`-shm` sidecar will be created."""
    try:
        if not db_path.is_file():
            yield None
            return
        with db_path.open("rb") as f:
            hdr = f.read(20)
        if len(hdr) < 20 or hdr[:16] != _MAGIC:
            yield None
            return
        is_wal = hdr[18] == 2 and hdr[19] == 2
        wal = Path(f"{db_path}-wal")
        wal_size = wal.stat().st_size if wal.is_file() else 0
        shm_exists = Path(f"{db_path}-shm").is_file()
    except OSError:
        yield None
        return

    if is_wal and wal_size > 0 and not shm_exists:
        yield None  # Never create `-shm` or copy private DB; fast fallback.
        return

    suffix = "?mode=ro&immutable=1" if (is_wal and wal_size == 0) else "?mode=ro"
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + suffix, uri=True, timeout=DB_TIMEOUT)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={int(DB_TIMEOUT * 1000)}")
            conn.execute("PRAGMA query_only=ON")
        except Exception:
            conn.close()
            raise
    except (OSError, sqlite3.Error):
        yield None
        return
    with closing(conn):
        yield conn


def _parse_ts(value) -> tuple[int, int]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value) or value <= 0:
            return (0, 0)
        scale = 1 if value >= 1e17 else 1_000 if value >= 1e14 else 1_000_000 if value >= 1e11 else 1_000_000_000
        return (1, int(round(value * scale)))
    m = _TS_RE.match(value.strip()) if isinstance(value, str) else None
    if not m or int(m.group(1)) <= 1:
        return (0, 0)
    try:
        dt = datetime(*(int(m.group(i)) for i in range(1, 7)), tzinfo=timezone.utc)
    except ValueError:
        return (0, 0)
    tz, off = m.group(8) or "", 0
    if tz and tz not in ("Z", "z", "UTC"):
        d = tz[1:].replace(":", "")
        th, tm = int(d[:2]), int(d[2:4])
        if th > 23 or tm > 59:
            return (0, 0)
        off = (1 if tz[0] == "+" else -1) * (th * 3600 + tm * 60)
    delta = dt - _EPOCH
    nanos = int(m.group(7)[:9].ljust(9, "0")) if m.group(7) else 0
    return (1, (delta.days * 86400 + delta.seconds - off) * 1_000_000_000 + nanos)


def _is_subagent(parent_id, depth) -> bool:
    if parent_id not in (None, "") and (not isinstance(parent_id, str) or parent_id.strip()):
        return True
    if isinstance(depth, bool):
        return depth
    try:
        val = float(depth) if depth not in (None, "") else 0.0
        return math.isfinite(val) and val > 0
    except (TypeError, ValueError):
        return False


def _read_home(kind: str, home: Path, keys: list[str]):
    records, subagents = {}, set()
    with _open_ro(home / DB_NAME) as conn:
        if conn is None:
            return records, subagents
        try:
            avail = {r[1] for r in conn.execute("PRAGMA table_info(conversation_summaries)")}
            if not {"conversation_id", "title"} <= avail:
                return records, subagents
            sel = ", ".join(c for c in _COLS if c in avail)
            p_cols = {r[1] for r in conn.execute("PRAGMA table_info(conversation_parents)")}
            check_parents = {"conversation_id", "parent_id"} <= p_cols
            is_cli = int(kind == "cli")
            for i in range(0, len(keys), 400):
                chunk = keys[i : i + 400]
                ph = ",".join("?" * len(chunk))
                if check_parents:
                    for cid, pid in conn.execute(
                        f"SELECT conversation_id, parent_id FROM conversation_parents WHERE lower(conversation_id) IN ({ph})",
                        chunk,
                    ):
                        if isinstance(cid, str) and pid not in (None, "") and str(pid).strip():
                            subagents.add(cid.strip().lower())
                for row in conn.execute(
                    f"SELECT {sel} FROM conversation_summaries WHERE lower(conversation_id) IN ({ph})",
                    chunk,
                ):
                    rk = set(row.keys())
                    if not isinstance(row["conversation_id"], str):
                        continue
                    key = row["conversation_id"].strip().lower()
                    if key in subagents or _is_subagent(
                        row["parent_conversation_id"] if "parent_conversation_id" in rk else "",
                        row["nesting_depth"] if "nesting_depth" in rk else 0,
                    ):
                        subagents.add(key)
                        continue
                    ts = _parse_ts(row["last_modified_time"] if "last_modified_time" in rk else None)
                    app_dir = row["app_data_dir"].strip() if "app_data_dir" in rk and isinstance(row["app_data_dir"], str) else ""
                    owner = int(
                        (kind == "cli" and app_dir == "antigravity-cli")
                        or (kind == "desktop" and app_dir == "antigravity")
                        or (bool(app_dir) and app_dir == home.name)
                    )
                    rank = (*ts, owner, is_cli)
                    title = row["title"] if isinstance(row["title"], str) else None
                    if key not in records or rank > records[key][0]:
                        records[key] = (rank, title)
        except (OSError, sqlite3.Error):
            return {}, set()
    return records, subagents


def read_agy_titles(session_ids, *, cli_home=None, desktop_home=None) -> dict[str, str]:
    """Return `{uuid: explicit_title}` from local AGY summary DBs for confirmed UUIDs."""
    if session_ids is None or isinstance(session_ids, (str, bytes)):
        return {}
    canonical: dict[str, list[str]] = {}
    try:
        for item in session_ids:
            if isinstance(item, str) and _UUID_RE.fullmatch(item.strip()):
                sid = item.strip()
                canonical.setdefault(sid.lower(), []).append(sid)
    except TypeError:
        return {}
    homes = _homes(cli_home, desktop_home)
    if not canonical or not homes:
        return {}

    keys = sorted(canonical)
    best, subagents = {}, set()
    for kind, home in homes:
        recs, subs = _read_home(kind, home, keys)
        subagents.update(subs)
        for key, cand in recs.items():
            if key not in best or cand[0] > best[key][0]:
                best[key] = cand

    return {
        sid: best[key][1]
        for key, callers in canonical.items()
        if key not in subagents and key in best
        and isinstance(best[key][1], str) and best[key][1].strip()
        for sid in callers
    }
