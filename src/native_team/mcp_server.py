"""Project tools called by the native clients; no provider inference backend."""

import asyncio
import json
import os
from pathlib import Path
import re
import shlex
import stat
import time

from mcp.server.fastmcp import FastMCP
from pydantic import StrictFloat, StrictInt

from .monitor import running
from .identity import ConnectionIdentity
from .availability import Availability
from .peers import PeerStore
from .peer_tools import register
from .quota_alerts import attach_mcp_quota_alert
from .checkouts import project_path
from .store import (
    CLAUDE_ALIASES,
    DEFAULT_MODEL_PROVIDER,
    Store,
    TeamError,
    check_model_provider,
    client_capabilities,
    conversation_uuid,
)


_CANONICAL_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)


def _require_dsh_session(state, project, alias):
    """Only the session-scoped Harness plugin starts a child with a binding.

    The generic web MCP manager shares one connection across conversations.
    Never take this value from tool arguments. Recheck local revocation before
    every operation, including calls made on an already joined connection.
    """
    digest = os.environ.get("NATIVE_TEAM_DSH_SESSION_SHA256", "")
    refused = (
        "Use the approved DeepSeek Harness session and its scoped Native Team plugin"
    )
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise TeamError(refused)
    try:
        path = state / "dsh-bindings.json"
        if path.is_symlink():
            raise TeamError(refused)
        flags = (
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
        with os.fdopen(os.open(path, flags), "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or (
                os.name == "posix"
                and (info.st_uid != os.getuid() or info.st_mode & 0o077)
            ):
                raise TeamError(refused)
            data = handle.read(65537)
            if len(data) > 65536:
                raise TeamError(refused)
            bindings = json.loads(data.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        raise TeamError(refused) from None
    if not isinstance(bindings, list) or not all(isinstance(b, dict) for b in bindings):
        raise TeamError(refused)
    matches = [
        b
        for b in bindings
        if b.get("session_sha256") == digest
        or (b.get("project"), b.get("alias")) == (project, alias)
    ]
    if matches != [{"project": project, "alias": alias, "session_sha256": digest}]:
        raise TeamError(refused)


def serve(state, provider, model_provider=None):
    # A family this client may not declare stops the server before it opens the ledger,
    # so a misconfigured client never joins under the wrong mascot or capabilities.
    check_model_provider(provider, model_provider)
    store = Store(state)
    participant = None
    joined_thread = None  # deepseek: the Codex thread this connection joined as
    claude_needs_confirmation = False
    peers = PeerStore(store)
    identity = ConnectionIdentity(store.state)
    mcp = FastMCP(
        "native-team",
        instructions=(
            "Whole-work coordination for independent native clients. Join THIS conversation first. "
            "Flat teams are peers with individual workstreams; use peer_* tools for new teams. "
            "No permanent coordinator or provider seniority. Legacy pair tools keep their original contracts. "
            "Edits require user-authorized scope; declaring a scope is not OS permission. "
            "Do not use Session Hub. After receipt act on the returned action: review, continue, "
            "checkpoint, finish or report a real blocker. Never confuse a result with accepted work. "
            "agy and Claude Code own their native background waits. Claude uses its own UUID and approved lane. "
            "Keep native permissions; no /goal command required."
        ),
    )

    def codex_thread():
        """The Codex thread making THIS call, as the native host stamps it on the request.

        Codex CLI does not give MCP children CODEX_THREAD_ID; it adds _meta.threadId to every
        tool call and overwrites a caller's own value. Only that value counts: no environment or
        argument fallback, and only a canonical lowercase UUID (decision 5eefb65f).
        """
        try:
            meta = mcp.get_context().request_context.meta
        except (LookupError, ValueError):
            meta = None
        thread = (getattr(meta, "model_extra", None) or {}).get("threadId")
        if not isinstance(thread, str) or not _CANONICAL_UUID.fullmatch(thread):
            raise TeamError(
                "No Codex thread id came with this call; use this server from Codex CLI"
            )
        return thread

    def actor():
        if provider == "deepseek":
            thread = codex_thread()
            if joined_thread is not None and joined_thread != thread:
                raise TeamError(
                    "This Native Team connection belongs to another Codex thread; join from your own thread"
                )
        if participant is None:
            raise TeamError("Join this native conversation first")
        if provider == "dsh":
            _require_dsh_session(
                store.state, participant["project"], participant["alias"]
            )
        if claude_needs_confirmation:
            raise TeamError(
                "Rejoin with this Claude session's current UUID before using the team"
            )
        store.touch(participant["id"])
        return participant["id"]

    def changed(value):
        return {"changed": value, "coordination": store.status(actor())}

    @mcp.tool()
    def team_join(
        alias: str, project: str, native_session_id: str | None = None
    ) -> dict:
        """Join this conversation. Codex uses CODEX_THREAD_ID. DeepSeek in Codex CLI is the thread making the call. Claude uses CLAUDE_CODE_SESSION_ID or its own explicit session UUID when absent."""
        nonlocal participant, joined_thread, claude_needs_confirmation
        if provider == "deepseek":
            # The member is the Codex thread making this call (host metadata), never a named one.
            if native_session_id is not None:
                raise TeamError(
                    "DeepSeek in Codex CLI joins as its own Codex thread; leave native_session_id out"
                )
            thread = codex_thread()
            if joined_thread is not None and joined_thread != thread:
                raise TeamError(
                    "This Native Team connection belongs to another Codex thread; join from your own thread"
                )
        checkout = str(Path(project).expanduser().resolve())
        project = str(project_path(store.state, checkout))
        if provider == "claude":
            if claude_needs_confirmation and native_session_id is None:
                raise TeamError(
                    "Confirm the current Claude UUID explicitly or reconnect the MCP server"
                )
            # A failed rejoin after a native session switch must not leave the old identity usable.
            claude_needs_confirmation = participant is not None
        if participant and (participant["alias"], participant["project"]) != (
            alias,
            project,
        ):
            raise TeamError(
                "This native connection is already joined to another identity"
            )
        native_id = None
        if provider == "dsh":
            if native_session_id is not None:
                raise TeamError("DeepSeek Harness supplies its own session binding")
            _require_dsh_session(store.state, project, alias)
        elif provider == "codex":
            native_id = native_session_id or os.environ.get("CODEX_THREAD_ID")
        elif provider == "deepseek":
            native_id = thread
        elif provider == "claude":
            inherited = os.environ.get("CLAUDE_CODE_SESSION_ID")
            native_id = conversation_uuid(
                provider, inherited if inherited is not None else native_session_id
            )
            if (
                native_session_id is not None
                and conversation_uuid(provider, native_session_id) != native_id
            ):
                raise TeamError(
                    "The supplied session UUID differs from this Claude Code session"
                )
        if client_capabilities(provider)["identity"] == "connection" or (
            provider == "claude" and alias in CLAUDE_ALIASES
        ):
            identity.acquire(provider, project, alias)
        try:
            participant = store.join(provider, alias, checkout, native_id, model_provider)
            if provider == "deepseek":
                joined_thread = native_id
            claude_needs_confirmation = False
        except Exception:
            if participant is None:
                identity.close()
            raise
        result = {
            "participant": participant,
            "coordination": store.status(participant["id"], include_closed=False),
            "client": client_capabilities(provider),
            # What the connection config declared (shown as the mascot); not a model reading.
            "model_provider": {
                "value": model_provider or DEFAULT_MODEL_PROVIDER.get(provider),
                "declared": model_provider is not None,
                "default": DEFAULT_MODEL_PROVIDER.get(provider),
            },
        }
        if provider == "codex":
            result["notifications"] = (
                "persistent native Codex monitor active"
                if running(store.state)
                else "start the native-team-monitor user service"
            )
        elif provider == "claude":
            result["notifications"] = (
                "Read team_state, then peer_sync and peer_ack. When idle, run wait_command "
                "with Bash in the background in THIS session. Exit 0: sync, act, then re-arm. "
                "124: idle deadline. 1: inspect the error before retrying."
            )
            result["wait_command"] = shlex.join(
                [
                    "native-team",
                    "--state",
                    str(store.state),
                    "wait",
                    "--project",
                    project,
                    "--alias",
                    alias,
                    "--mode",
                    "actionable",
                    "--coalesce",
                    "3",
                ]
            )
        elif client_capabilities(provider)["wake"] == "manual":
            # No background wait or recovery watch: this client reads its inbox when its user
            # starts a turn, and the team sees nothing that claims it is online.
            result["notifications"] = (
                "manual inbox: no background wait in this release. At the start of each turn "
                "read team_state, run peer_sync (while more is true, call it again with after set "
                "to the returned cursor), peer_ack the last page, then act on the returned action "
                "(a task cannot be taken before the ack). Teammates wait for your next turn; "
                "nothing wakes this conversation."
            )
        else:
            from .startup import recovery_guidance

            result["notifications"] = (
                "native-owned event wait or authorized schedule; verify this conversation's actual continuation"
            )
            result["recovery_setup"] = recovery_guidance(project, alias, store.state)
        return result

    @mcp.tool()
    def team_state(include_closed: bool = False) -> dict:
        """Receive active legacy notices and inspect current teams. Request include_closed for historical or parked legacy details and outstanding closed legacy notices. Sync and acknowledge pending_closed_team_ids with peer_sync and peer_ack."""
        current = actor()
        inspect = store.receive if provider == "codex" else store.status
        result = inspect(current, include_closed=include_closed)
        result.update(peers.overview(current, include_closed=include_closed))
        result["availability"] = Availability(store).get(current)
        return attach_mcp_quota_alert(store.state, current, result)

    @mcp.tool()
    def team_availability(
        status: str | None = None,
        revision: int | None = None,
        reason: str = "",
        resume_after: str | StrictInt | StrictFloat | None = None,
    ) -> dict:
        """Read or record THIS conversation's quota cooldown; never infer quota or mutate a peer. Get revision before changing. None reset means unknown, not automatic recovery."""
        service, current = Availability(store), actor()
        if status is None:
            if revision is not None or reason or resume_after is not None:
                raise TeamError(
                    "Read availability without write parameters, or specify a status"
                )
            return service.get(current)
        return service.set(current, revision, status, reason, resume_after)

    @mcp.tool()
    def team_quota(
        posture: str | None = None,
        revision: int | None = None,
        reason: str = "",
        resume_after: str | StrictInt | StrictFloat | None = None,
        observations: list[dict] | None = None,
    ) -> dict:
        """Read/record THIS member's unknown/normal/conserve/cooldown posture. No provider queries. Snapshot fields: source, scope(account/model/window), non-secret bucket, observed_at, expires_at, optional remaining+unit and resets_at. Timestamps need timezone or epoch. Omit observations to preserve, [] to clear. Observations never schedule recovery or represent reserved/shared capacity. Read revision first; reload native MCP to discover this tool."""
        service, current = Availability(store), actor()
        if posture is None:
            if (
                revision is not None
                or reason
                or resume_after is not None
                or observations is not None
            ):
                raise TeamError(
                    "Read quota without write parameters, or specify a posture"
                )
            return service.get(current)
        return service.record(
            current, revision, posture, reason, resume_after, observations=observations
        )

    @mcp.tool()
    def team_work(
        intent: str, acceptance: str, next_step: str, request_key: str
    ) -> dict:
        """Coordinator records authorized work emerging from normal conversation; not native /goal."""
        return changed(store.start(actor(), intent, acceptance, next_step, request_key))

    @mcp.tool()
    def team_assign(
        work_id: str, owner: str, brief: str, acceptance: str, request_key: str
    ) -> dict:
        """Assign bounded work to an explicitly enrolled native agy adviser. Stable keys deduplicate."""
        return changed(
            store.assign(actor(), work_id, owner, brief, acceptance, request_key)
        )

    @mcp.tool()
    async def team_take(wait_seconds: int = 0) -> dict:
        """Native agy atomically takes/resumes its next assignment; wait is bounded to 45 seconds."""
        if type(wait_seconds) is not int or not 0 <= wait_seconds <= 45:
            raise TeamError("Wait must be from 0 to 45 seconds")
        current, deadline = actor(), time.monotonic() + wait_seconds
        while True:
            task = await asyncio.to_thread(store.take, current)
            if task or time.monotonic() >= deadline:
                return {"assignment": task, "coordination": store.status(current)}
            await asyncio.sleep(min(0.5, max(0, deadline - time.monotonic())))

    @mcp.tool()
    def team_report(
        assignment_id: str,
        revision: int,
        summary: str,
        evidence: str,
        blocked: bool = False,
    ) -> dict:
        """Assigned owner submits evidence for review, or an exact blocker; never accepts its own work."""
        return changed(
            store.report(actor(), assignment_id, revision, summary, evidence, blocked)
        )

    @mcp.tool()
    def team_review(
        assignment_id: str, revision: int, decision: str, explanation: str
    ) -> dict:
        """Coordinator accepts, revises (max two rounds), or blocks. Continue the returned next action."""
        return changed(
            store.decide(actor(), assignment_id, revision, decision, explanation)
        )

    @mcp.tool()
    def team_update(
        work_id: str, revision: int, state: str, next_step: str, evidence: str = ""
    ) -> dict:
        """Checkpoint active work, pause/block/cancel, or finish with integrated evidence after review."""
        return changed(
            store.update_work(actor(), work_id, revision, state, next_step, evidence)
        )

    register(mcp, peers, actor)
    try:
        mcp.run(transport="stdio")
    finally:
        identity.close()
