"""Keep a live native MCP connection's alias exclusive until disconnect."""

import hashlib
import os

from .file_locks import acquire_exclusive_nowait
from .quota_capture import atomic_json
from .store import TeamError

ALIAS_PROBE_LOCK = "alias-probe.lock"


class ConnectionIdentity:
    def __init__(self, state):
        self.state, self.lock, self.owner_path = state, None, None

    def acquire(self, provider, project, alias):
        if self.lock is not None:
            return
        digest = hashlib.sha256(f"{project}\0{alias}".encode()).hexdigest()
        lock = (self.state / f"{provider}-{digest}.lock").open("a")
        try:
            acquire_exclusive_nowait(lock)
        except BlockingIOError:
            lock.close()
            raise TeamError(
                f"This {provider} alias is held by another live native MCP connection; use your own alias or close the old connection"
            ) from None
        except BaseException:
            lock.close()
            raise
        self.lock = lock
        if os.name == "nt":
            self._write_windows_owner(provider, digest)

    def _write_windows_owner(self, provider, digest):
        try:
            from .win_proc import process_creation_time

            (self.state / ALIAS_PROBE_LOCK).open("a").close()
            pid = os.getpid()
            ct = process_creation_time(pid)
            if ct is None:
                return
            owner_path = self.state / f"{provider}-{digest}.owner.json"
            atomic_json(
                owner_path,
                {
                    "version": 1,
                    "provider": provider,
                    "pid": pid,
                    "start": str(ct),
                },
            )
            self.owner_path = owner_path
        except OSError:
            pass

    def close(self):
        if self.lock is not None:
            self.lock.close()
            self.lock = None
        if self.owner_path is not None:
            try:
                self.owner_path.unlink(missing_ok=True)
            except OSError:
                pass
            self.owner_path = None
