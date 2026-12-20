"""Local display labels for already resolved members. Never resolve identity by name."""

import json
import os
from pathlib import Path
import re
import sqlite3
import unicodedata

_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_ANSI = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\|$)")
_PLACEHOLDERS = {"untitled", "(untitled)", "new session", "new chat", "new conversation",
                 "新会话", "新对话", "未命名", "未命名会话"}
_MAX_INDEX = 8 * 1024 * 1024


def clean_title(value):
    """One short, printable line for both the terminal and the HTML renderer."""
    if not isinstance(value, str):
        return ""
    value = _ANSI.sub("", value[:2048])
    value = "".join(
        c for c in " ".join(value.split())
        if unicodedata.category(c) not in {"Cc", "Cf", "Cs"} or c == "\u200d"
    ).strip()
    if value.casefold() in _PLACEHOLDERS:
        return ""
    return value if len(value) <= 160 else value[:159].rstrip() + "…"


def _codex_titles(home, ids):
    # The rename index is append-only. A later blank name clears an earlier one.
    # Don't fall back to an automatically generated first message or a rollout.
    titles = {}
    path = home / "session_index.jsonl"
    try:
        with path.open("rb") as f:
            start = max(0, f.seek(0, os.SEEK_END) - _MAX_INDEX)
            f.seek(start)
            if start:
                f.readline(_MAX_INDEX)
            for line in f.read(_MAX_INDEX).splitlines():
                if len(line) > 65536:
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError, RecursionError):
                    continue
                if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] in ids:
                    titles[row["id"]] = row.get("thread_name")
    except OSError:
        return {}
    return titles


def _claude_titles(home, ids):
    # Only an explicit custom title is suitable. Summary and firstPrompt are private.
    titles = {}
    try:
        projects = home / "projects"
        for index in projects.glob("*/sessions-index.json"):
            try:
                with index.open("rb") as f:
                    raw = f.read(_MAX_INDEX + 1)
                if len(raw) > _MAX_INDEX:
                    continue
                data = json.loads(raw)
            except (OSError, ValueError, UnicodeError, RecursionError):
                continue
            entries = data.get("entries") if isinstance(data, dict) else None
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("isSidechain"):
                    continue
                sid = entry.get("sessionId")
                if isinstance(sid, str) and sid in ids:
                    titles[sid] = entry.get("customTitle")
    except OSError:
        return {}
    return titles


def titles_for_members(members, *, agy_home=None, codex_home=None, claude_home=None):
    """Project confirmed session IDs to safe titles keyed by member ID, in one batch."""
    by_provider = {}
    for member in members:
        sid = member.get("session_id")
        if isinstance(sid, str) and _UUID.fullmatch(sid):
            by_provider.setdefault(member.get("provider"), {})[member["member_id"]] = sid
    result = {}
    for provider, bindings in by_provider.items():
        ids = set(bindings.values())
        try:
            if provider == "agy":
                from .agy_titles import read_agy_titles

                titles = read_agy_titles(ids, cli_home=agy_home)
            elif provider == "codex":
                home = codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex"
                titles = _codex_titles(Path(home).expanduser(), ids)
            elif provider == "claude":
                home = claude_home or os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
                titles = _claude_titles(Path(home).expanduser(), ids)
            else:
                continue
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            continue
        for member_id, sid in bindings.items():
            title = clean_title(titles.get(sid))
            if title:
                result[member_id] = title
    return result
