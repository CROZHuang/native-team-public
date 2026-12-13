"""Pure-stdlib Win32 process tree, lock probe, and directory event primitives.

All inspection uses documented kernel32 APIs (CreateToolhelp32Snapshot,
OpenProcess with PROCESS_QUERY_LIMITED_INFORMATION, GetProcessTimes,
QueryFullProcessImageNameW, ReadDirectoryChangesW). No process command lines,
environment variables, terminals, or conversation contents are ever read.
"""

import ctypes
import os
from pathlib import Path
import re
import struct
import time

from .file_locks import acquire_exclusive_nowait

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259

FILE_LIST_DIRECTORY = 0x0001
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_NOTIFY_CHANGE_FILE_NAME = 0x00000001
FILE_NOTIFY_CHANGE_SIZE = 0x00000008
FILE_NOTIFY_CHANGE_LAST_WRITE = 0x00000010

WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
ERROR_IO_PENDING = 997
ERROR_NOT_FOUND = 1168

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
PROBE_ATTEMPTS = 20
PROBE_DELAY = 0.01

_AGY_EXE_RE = re.compile(r"agy(?:\.\d+\.old)?(?:\.exe)?", re.IGNORECASE)

if os.name == "nt":
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]
else:
    wintypes = None
    PROCESSENTRY32W = None
    FILETIME = None
    OVERLAPPED = None


_KERNEL32 = None


def _kernel32():
    global _KERNEL32
    if _KERNEL32 is not None:
        return _KERNEL32
    if os.name != "nt":
        raise OSError("Win32 kernel32 is only available on Windows")
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE

    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wintypes.BOOL

    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.restype = wintypes.BOOL

    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE

    k32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    k32.GetProcessTimes.restype = wintypes.BOOL

    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL

    k32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE

    k32.CreateEventW.argtypes = [
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    k32.CreateEventW.restype = wintypes.HANDLE

    k32.ResetEvent.argtypes = [wintypes.HANDLE]
    k32.ResetEvent.restype = wintypes.BOOL

    k32.ReadDirectoryChangesW.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(OVERLAPPED),
        ctypes.c_void_p,
    ]
    k32.ReadDirectoryChangesW.restype = wintypes.BOOL

    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD

    k32.GetOverlappedResult.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(OVERLAPPED),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
    ]
    k32.GetOverlappedResult.restype = wintypes.BOOL

    k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
    k32.CancelIoEx.restype = wintypes.BOOL

    _KERNEL32 = k32
    return k32


def _valid_handle(handle):
    return bool(handle) and handle != INVALID_HANDLE_VALUE


def snapshot_tree():
    """Return {pid: (ppid, exe_basename)} for all visible Windows processes."""
    k32 = _kernel32()
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not _valid_handle(snap):
        raise ctypes.WinError(ctypes.get_last_error())
    procs = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        if k32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                procs[int(entry.th32ProcessID)] = (
                    int(entry.th32ParentProcessID),
                    str(entry.szExeFile),
                )
                if not k32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        k32.CloseHandle(snap)
    return procs


def _open_query(pid):
    if type(pid) is not int or pid <= 0:
        return None
    k32 = _kernel32()
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    return handle if _valid_handle(handle) else None


def process_creation_time(pid):
    """64-bit UTC FILETIME CreationTime for a currently running PID, or None."""
    handle = _open_query(pid)
    if handle is None:
        return None
    k32 = _kernel32()
    try:
        code = wintypes.DWORD(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None
        if code.value != STILL_ACTIVE:
            return None
        ct, et, kt, ut = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        if not k32.GetProcessTimes(
            handle,
            ctypes.byref(ct),
            ctypes.byref(et),
            ctypes.byref(kt),
            ctypes.byref(ut),
        ):
            return None
        return (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
    finally:
        k32.CloseHandle(handle)


def process_image_path(pid):
    """Full executable path for a live PID using QueryFullProcessImageNameW, or None."""
    handle = _open_query(pid)
    if handle is None:
        return None
    k32 = _kernel32()
    try:
        size = wintypes.DWORD(4096)
        buf = ctypes.create_unicode_buffer(size.value)
        if not k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return buf.value
    finally:
        k32.CloseHandle(handle)


def win_process_info(pid, tree=None):
    """Return process metadata matching Linux process_info(), or None if absent/dead."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        if tree is None:
            tree = snapshot_tree()
        entry = tree.get(pid)
        if entry is None:
            return None
        ppid, exe = entry
        ct = process_creation_time(pid)
        if ct is None:
            return None
        return {
            "pid": pid,
            "parent": ppid,
            "start": str(ct),
            "exe": exe,
        }
    except OSError:
        return None


def win_process_instance(pid=None):
    """Unique live OS process instance string (`win:<pid>:<creation_time>`), or None."""
    target = os.getpid() if pid is None else pid
    try:
        ct = process_creation_time(target)
    except OSError:
        return None
    return f"win:{target}:{ct}" if ct is not None else None


def win_agy_runtime(pid=None, tree=None):
    """Find the enclosing agy.exe process instance (`win:<pid>:<creation_time>`), or None."""
    cur = os.getpid() if pid is None else pid
    try:
        if tree is None:
            tree = snapshot_tree()
    except OSError:
        return None
    found_pid = None
    for _ in range(24):
        entry = tree.get(cur)
        if entry is None:
            break
        ppid, exe = entry
        if _AGY_EXE_RE.fullmatch(exe):
            found_pid = cur
        if ppid <= 0 or ppid == cur:
            break
        cur = ppid
    if found_pid is None:
        return None
    ct = process_creation_time(found_pid)
    if ct is None:
        return None
    return f"win:{found_pid}:{ct}"


def win_claude_client(pid, tree=None):
    """Find the enclosing Claude Code client process above an MCP server PID, or None."""
    try:
        if tree is None:
            tree = snapshot_tree()
    except OSError:
        return None
    entry = tree.get(pid)
    if entry is None:
        return None
    cur = entry[0]
    direct = True
    for _ in range(24):
        if cur <= 0 or cur == pid:
            return None
        parent_entry = tree.get(cur)
        if parent_entry is None:
            return None
        ppid, exe = parent_entry
        lower = exe.lower()
        full = process_image_path(cur)
        is_versioned_claude = False
        if full:
            parts = [p.lower() for p in Path(full).parts]
            is_versioned_claude = (
                len(parts) >= 3 and parts[-2] == "versions" and parts[-3] == "claude"
            )
        if (
            lower in {"claude.exe", "claude"}
            or is_versioned_claude
            or (direct and lower in {"node.exe", "node"})
        ):
            ct = process_creation_time(cur)
            if ct is None:
                return None
            return {
                "pid": cur,
                "parent": ppid,
                "start": str(ct),
                "exe": exe,
            }
        direct = False
        if ppid <= 0 or ppid == cur:
            return None
        cur = ppid
    return None


def find_root_ancestor(pid, root_pids, tree=None):
    """Climb up to 24 ancestors of `pid` and return the first matching root PID, or None."""
    if not root_pids or type(pid) is not int or pid <= 0:
        return None
    if tree is None:
        tree = snapshot_tree()
    entry = tree.get(pid)
    if entry is None:
        return None
    cur = entry[0]
    for _ in range(24):
        if cur in root_pids:
            return cur
        parent_entry = tree.get(cur)
        if parent_entry is None:
            return None
        ppid = parent_entry[0]
        if ppid <= 0 or ppid == cur:
            return None
        cur = ppid
    return None


def probe_lock_held(lock_path, probe_slot_path=None):
    """Return True if an exclusive lock is actively held on `lock_path`, False if free, None if unreadable.

    Never creates any file so read-only callers (workbench UI) stay strictly side-effect free.
    When `probe_slot_path` exists, concurrent probes serialize through it so one reader's
    transient probe is never mistaken for an active lock holder by another reader.
    """
    lock_path = Path(lock_path)
    if not lock_path.exists():
        return False

    def _probe_target():
        try:
            with lock_path.open("r+b" if os.name == "nt" else "r") as stream:
                try:
                    acquire_exclusive_nowait(stream)
                    return False
                except BlockingIOError:
                    return True
        except FileNotFoundError:
            return False
        except OSError:
            return None

    if probe_slot_path is None:
        return _probe_target()
    slot_path = Path(probe_slot_path)
    try:
        slot = slot_path.open("r+b" if os.name == "nt" else "r")
    except FileNotFoundError:
        return _probe_target()
    except OSError:
        return None
    with slot:
        for _ in range(PROBE_ATTEMPTS):
            try:
                acquire_exclusive_nowait(slot)
                break
            except BlockingIOError:
                time.sleep(PROBE_DELAY)
            except OSError:
                return None
        else:
            return None
        return _probe_target()


def parse_file_notify_buffer(raw):
    """Parse Windows FILE_NOTIFY_INFORMATION records into a list of changed filenames.

    Empty buffer (buffer overflow) returns None so callers treat anything as changed.
    """
    if not raw:
        return None
    names = []
    offset = 0
    total = len(raw)
    while offset < total:
        if total - offset < 12:
            return None
        next_offset, _action, name_len = struct.unpack_from("<III", raw, offset)
        end = offset + 12 + name_len
        if end > total:
            return None
        try:
            names.append(raw[offset + 12 : end].decode("utf-16-le"))
        except UnicodeDecodeError:
            return None
        if next_offset == 0:
            break
        offset += next_offset
    return names


class WinDirectoryWatch:
    """Overlapped ReadDirectoryChangesW watcher for instant ledger change notifications."""

    def __init__(self, directory):
        k32 = _kernel32()
        self._k32 = k32
        self._dir_handle = None
        self._event_handle = None
        self._buf = ctypes.create_string_buffer(65536)
        self._ov = OVERLAPPED()
        self._bytes = wintypes.DWORD(0)
        self._armed = False

        dir_handle = k32.CreateFileW(
            str(Path(directory).resolve()),
            FILE_LIST_DIRECTORY,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OVERLAPPED,
            None,
        )
        if not _valid_handle(dir_handle):
            raise ctypes.WinError(ctypes.get_last_error())
        event_handle = k32.CreateEventW(None, True, False, None)
        if not _valid_handle(event_handle):
            k32.CloseHandle(dir_handle)
            raise ctypes.WinError(ctypes.get_last_error())
        self._dir_handle = dir_handle
        self._event_handle = event_handle
        self._ov.hEvent = event_handle
        try:
            self._arm()
        except BaseException:
            self.close()
            raise

    def _arm(self):
        self._k32.ResetEvent(self._event_handle)
        self._ov.Internal = 0
        self._ov.InternalHigh = 0
        self._ov.Offset = 0
        self._ov.OffsetHigh = 0
        self._bytes.value = 0
        ok = self._k32.ReadDirectoryChangesW(
            self._dir_handle,
            self._buf,
            len(self._buf),
            False,
            FILE_NOTIFY_CHANGE_FILE_NAME
            | FILE_NOTIFY_CHANGE_SIZE
            | FILE_NOTIFY_CHANGE_LAST_WRITE,
            ctypes.byref(self._bytes),
            ctypes.byref(self._ov),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            if err != ERROR_IO_PENDING:
                raise ctypes.WinError(err)
        self._armed = True

    def wait_names(self, timeout_seconds):
        """Wait up to `timeout_seconds`. Returns [] on timeout, list[str] on events, or None on overflow."""
        if not self._armed:
            self._arm()
        ms = max(0, int(timeout_seconds * 1000))
        res = self._k32.WaitForSingleObject(self._event_handle, ms)
        if res == WAIT_TIMEOUT:
            return []
        if res != WAIT_OBJECT_0:
            self._armed = False
            raise ctypes.WinError(ctypes.get_last_error())
        transferred = wintypes.DWORD(0)
        ok = self._k32.GetOverlappedResult(
            self._dir_handle, ctypes.byref(self._ov), ctypes.byref(transferred), False
        )
        self._armed = False
        if not ok:
            err = ctypes.get_last_error()
            self._arm()
            raise ctypes.WinError(err)
        raw = bytes(self._buf[: transferred.value]) if transferred.value > 0 else b""
        self._arm()
        return parse_file_notify_buffer(raw)

    def close(self):
        if self._dir_handle is not None:
            if self._armed:
                self._k32.CancelIoEx(self._dir_handle, ctypes.byref(self._ov))
                transferred = wintypes.DWORD(0)
                self._k32.GetOverlappedResult(
                    self._dir_handle,
                    ctypes.byref(self._ov),
                    ctypes.byref(transferred),
                    True,
                )
                self._armed = False
            self._k32.CloseHandle(self._dir_handle)
            self._dir_handle = None
        if self._event_handle is not None:
            self._k32.CloseHandle(self._event_handle)
            self._event_handle = None
