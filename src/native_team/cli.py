import argparse
import json
from pathlib import Path
import sys
import time

from .checkouts import project_path
from .store import CLIENT_PROVIDERS, MODEL_PROVIDERS, Store, TeamError


def _monitor_warning(state):
    from .inspection import readonly_snapshot
    from .monitor import summary
    from .schema import available

    service = summary(state)
    if service["status"] not in {"stopped", "unresponsive", "degraded"}:
        return None
    with readonly_snapshot(state) as db:
        if db is None or not available(db):
            return None
        active_codex = db.execute(
            """SELECT count(DISTINCT pm.member_id) FROM peer_members pm
            JOIN peer_teams t ON t.id=pm.team_id JOIN members m ON m.id=pm.member_id
            WHERE t.state='active' AND pm.state='active' AND m.provider='codex'"""
        ).fetchone()[0]
        pending_codex = db.execute(
            """SELECT count(*) FROM peer_deliveries d
            JOIN peer_messages msg ON msg.id=d.message_id
            JOIN peer_members pm ON pm.team_id=msg.team_id AND pm.member_id=d.recipient
            JOIN peer_teams t ON t.id=msg.team_id
            JOIN members m ON m.id=d.recipient
            WHERE m.provider='codex' AND pm.state='active'
            AND (t.state='active' OR msg.kind='lifecycle')
            AND d.received_at IS NULL AND d.state='pending'"""
        ).fetchone()[0]
    if not active_codex and not pending_codex:
        return None
    backlog = (
        f" ({pending_codex} pending Codex notifications across active teams)"
        if pending_codex
        else f" ({active_codex} active Codex peers)"
    )
    hint = (
        "Inspect: systemctl --user status native-team-monitor"
        if sys.platform == "linux"
        else "Start the monitor with: native-team monitor"
    )
    if service["status"] == "unresponsive":
        return (
            "WARNING: Codex notification monitor holds its lock but its heartbeat stopped "
            f"{service['heartbeat_age']}s ago{backlog}; it may be hung. {hint}"
        )
    if service["status"] == "degraded":
        return (
            f"WARNING: Codex notification monitor is degraded{backlog}: "
            f"{service['backoff']} notification worker(s) are restarting with backoff "
            "or its recipient scan is retrying a database lock. "
            "Other recipients keep being served."
        )
    return (
        f"WARNING: Codex notification monitor is NOT running{backlog}; "
        f"Codex sessions will not wake automatically. {hint}"
    )


def _age(observed_at, now=None):
    """How long ago a native reading was taken, e.g. 「读数 12 分钟前」."""
    if observed_at is None:
        return ""
    seconds = max(0, (time.time() if now is None else now) - observed_at)
    if seconds < 60:
        return "读数不到 1 分钟前"
    if seconds < 3600:
        return f"读数 {int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"读数 {int(seconds // 3600)} 小时前"
    return f"读数 {int(seconds // 86400)} 天前"


def _expired(availability):
    return "暂停已于 " + time.strftime(
        "%m-%d %H:%M", time.localtime(availability["resume_after"])
    ) + " 到期，待原生读数确认"


def _print_claude_watch(watches, lead):
    """One line on a connected Claude lane's inbox wait, from local process evidence."""
    if watches is None:
        return
    if watches["inbox"] is None:
        print(lead + "监听任务：未知（未能识别这个会话的客户端进程；不推断为 0）")
    elif watches["inbox"]:
        print(lead + f"监听任务：收件箱等待 {watches['inbox']}")
    else:
        print(
            lead
            + "监听任务：收件箱等待 0（若会话正在执行回合则属正常；若已空闲则需在原窗口补挂 --mode actionable）"
        )


def _print_claude_windows(windows):
    from .claude_quota import WINDOWS

    for window in windows:
        if window["remaining"] is None:
            remaining = "未提供"
        elif window["stale"]:
            remaining = "待刷新"
        else:
            remaining = f"剩余 {window['remaining']:g}%"
        reset = window.get("resets_at")
        suffix = (
            time.strftime(" · 重置 %m-%d %H:%M %Z", time.localtime(reset))
            if reset is not None and reset > 0
            else ""
        )
        origin = window.get("shared_from") or window.get("source_alias")
        age = _age(window.get("observed_at"))
        detail = "，".join(x for x in (age, origin and f"来自 {origin}") if x)
        print(f"    {WINDOWS[window['bucket']]}：{remaining}{suffix}" + (f"（{detail}）" if detail else ""))


def main():
    parser = argparse.ArgumentParser(
        description="Coordination for independent native CLI teammates"
    )
    parser.add_argument(
        "--state", type=Path, default=Path.home() / ".local/state/native-team"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    stream = commands.add_parser("workbench-quota-stream", help="Collect local quota-only status-line readings for the workbench")
    stream.add_argument("provider", choices=("agy", "claude"))
    stream.add_argument("renderer", nargs=argparse.REMAINDER, help="Optional existing renderer command and arguments")
    commands.add_parser(
        "claude-quota-stream",
        help="Pass native status-line input to its configured renderer",
    )
    commands.add_parser(
        "agy-startup",
        help="Read-only native SessionStart reminder; unknown sessions are no-ops",
    )
    commands.add_parser(
        "agy-quota-hook",
        help="Read-only AGY PreInvocation proactive quota alert hook",
    )
    commands.add_parser(
        "claude-quota-hook",
        help="Read-only Claude UserPromptSubmit proactive quota alert hook",
    )
    commands.add_parser(
        "migrate", help="Back up and add flat-team tables, preserving legacy work"
    )
    wait_parser = commands.add_parser(
        "wait",
        help="Wait for an enrolled agy or Claude Code peer through its native background command",
    )
    wait_parser.add_argument("--project", type=Path, default=Path.cwd())
    wait_parser.add_argument("--alias", required=True)
    wait_parser.add_argument("--timeout", type=int, default=3600)
    wait_parser.add_argument(
        "--mode", choices=["all", "actionable", "recovery"], default="all"
    )
    wait_parser.add_argument(
        "--coalesce",
        type=float,
        default=0,
        help="Quiet-window seconds, 0–30; bursts have a bounded maximum delay",
    )
    wait_parser.add_argument(
        "--not-before",
        help="Do not finish ready before this epoch or ISO timestamp with timezone",
    )
    cooldown = commands.add_parser(
        "availability",
        help="Inspect or explicitly record quota posture and dated observations",
    )
    cooldown.add_argument("--project", type=Path, default=Path.cwd())
    cooldown.add_argument("--alias", required=True)
    cooldown.add_argument(
        "--set",
        dest="availability_status",
        choices=["ready", "cooldown", "unknown", "normal", "conserve"],
    )
    cooldown.add_argument(
        "--resume-after",
        help=(
            "Known reset epoch or ISO timestamp with timezone; omit if unknown. A cooldown "
            "set to the reset of the quota window recorded with it, or just before it, "
            "ends early once the provider reports that window has reset; to pause "
            "regardless of quota, give another time or none"
        ),
    )
    cooldown.add_argument("--reason", default="")
    cooldown.add_argument(
        "--observations-json",
        help="JSON list of dated, non-secret quota snapshots; [] clears; requires --set",
    )
    cooldown.add_argument("--json", action="store_true")
    quota = commands.add_parser(
        "quota",
        help="Inspect native quota collection and its enrolled account associations",
    )
    quota.add_argument("--json", action="store_true")
    toggle = quota.add_mutually_exclusive_group()
    toggle.add_argument(
        "--enable",
        action="store_true",
        help="Enable metadata-only collection in the existing monitor",
    )
    toggle.add_argument(
        "--disable",
        action="store_true",
        help="Stop collection; preserve records and explicit holds",
    )
    monitor = commands.add_parser(
        "monitor", help="Run persistent native Codex notifications; never drives agy"
    )
    monitor.add_argument("--codex", type=Path, default=Path.home() / ".local/bin/codex")
    mcp = commands.add_parser("mcp")
    mcp.add_argument("--client", choices=CLIENT_PROVIDERS, required=True)
    mcp.add_argument(
        "--model-provider",
        help="Model family this client runs, shown as the member's mascot (decision a39903cc). "
        "Only --client deepseek may declare a family other than its default; "
        f"one of: {', '.join(MODEL_PROVIDERS)}",
    )
    status = commands.add_parser(
        "status", help="Inspect progress without enrolling or waking clients"
    )
    status.add_argument("--project", type=Path, default=Path.cwd())
    status.add_argument(
        "--json",
        action="store_true",
        help="Includes this project’s task content; keep private",
    )
    teams = commands.add_parser(
        "teams", help="List team names and members across all projects, read-only"
    )
    teams.add_argument("--project", type=Path, help="Show only this project's teams")
    teams.add_argument("--json", action="store_true", help="Team directory as JSON")
    resume = commands.add_parser(
        "resume",
        help="Interactively select a team and fast-restart/auto-link offline member sessions",
    )
    resume.add_argument("--project", type=Path, help="Filter teams to one project")
    resume.add_argument("--team", help="Target team name or ID")
    resume.add_argument(
        "--alias",
        dest="aliases",
        action="append",
        help="Specific member alias to resume (repeatable)",
    )
    resume.add_argument(
        "--all-offline",
        action="store_true",
        help="Automatically resume all offline active members without interactive prompts",
    )
    resume.add_argument(
        "--bind",
        dest="binds",
        action="append",
        help="Save a local session binding (<alias>=<session_uuid>) before resuming",
    )
    resume.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview resolved session IDs and commands without launching terminals",
    )
    resume.add_argument(
        "--json",
        action="store_true",
        help="Output structured team/session resume inspection and launch plans as JSON",
    )
    resume.add_argument(
        "--no-services",
        action="store_true",
        help="Do not automatically start the background notification monitor",
    )
    resume.add_argument(
        "--in-place",
        action="store_true",
        help="Run a single resumed session directly in the current terminal",
    )
    resume.add_argument(
        "--window-mode",
        choices=("team", "current"),
        default="team",
        help="Terminal window grouping: 'team' (default, dedicated window/session per team) or 'current'",
    )
    resume.add_argument(
        "--codex-mode",
        choices=("auto", "desktop", "cli"),
        default="auto",
        help="How to open explicitly selected Codex sessions: 'auto' (Desktop deep-link if installed, else CLI), 'desktop', or 'cli'",
    )
    resume.add_argument(
        "--model",
        help="Override model for resumed sessions (default: inherit each session's pre-exit model)",
    )
    resume.add_argument(
        "--effort",
        help="Override reasoning effort for resumed sessions (e.g. low/medium/high/xhigh; default: inherit pre-exit effort)",
    )
    resume.add_argument(
        "--no-inherit-model",
        action="store_true",
        help="Do not inherit each session's pre-exit model/effort; use each CLI's global default",
    )
    resume_launch = commands.add_parser("resume-launch")
    resume_launch.add_argument("--agy", required=True)
    resume_launch.add_argument("--session", required=True)
    resume_launch.add_argument("--prompt", default="")
    resume_launch.add_argument("--model", default="")
    resume_launch.add_argument("--effort", default="")
    resume_launch.add_argument("--stagger", type=float, default=0.0)
    resume_launch.add_argument("--settle", type=float, default=1.5)
    resume_launch.add_argument("--ready-timeout", type=float, default=25.0)
    resume_launch.add_argument("extra_args", nargs=argparse.REMAINDER)
    ui = commands.add_parser("ui", help="Open the local read-only team workbench")
    ui.add_argument(
        "--port",
        type=int,
        default=0,
        help="Loopback port (default: choose a free port)",
    )
    ui.add_argument(
        "--no-open", action="store_true", help="Print the URL without opening a browser"
    )
    manifest = commands.add_parser(
        "task-manifest", help="Fingerprint individual files for a task report"
    )
    manifest.add_argument("--project", type=Path, required=True)
    manifest.add_argument("--paths", nargs="+", required=True)
    manifest.add_argument("--base")
    commands.add_parser("version", help="Show the installed version, install kind and commit")
    update = commands.add_parser(
        "update",
        help="Replace this installation with the newest CI-verified public commit; local data stays",
    )
    update.add_argument("--check", action="store_true", help="Show what would change and stop")
    target = update.add_mutually_exclusive_group()
    target.add_argument("--ref", help="Install this full commit SHA (it must have passed CI)")
    target.add_argument(
        "--from", dest="source", type=Path,
        help="Install a local source directory or archive instead (not CI-verified)",
    )
    update.add_argument("--yes", action="store_true", help="Do not ask for confirmation")
    args = parser.parse_args()
    if args.command not in ("mcp", "claude-quota-stream", "workbench-quota-stream"):
        # Redirected output on Windows uses a legacy code page that cannot encode every
        # path or title; escape what it cannot show instead of failing mid-command.
        # MCP speaks JSON over stdio and the quota streams pass bytes through unchanged.
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(errors="backslashreplace")
    try:
        if args.command == "task-manifest":
            from .change_manifest import build

            print(
                json.dumps(
                    build(args.project, args.paths, args.base), ensure_ascii=False
                )
            )
        elif args.command == "workbench-quota-stream":
            from .workbench_quota import statusline_stream

            renderer = args.renderer
            if renderer[:1] == ["--"]:
                renderer = renderer[1:]
            raise SystemExit(statusline_stream(sys.stdin.buffer, args.state, args.provider, renderer))
        elif args.command == "claude-quota-stream":
            from .claude_quota import forward_statusline

            forward_statusline(sys.stdin.buffer, sys.stdout.buffer, args.state)
        elif args.command == "agy-startup":
            from .startup import read_session_start

            print(
                json.dumps(
                    read_session_start(sys.stdin, args.state), ensure_ascii=False
                )
            )
        elif args.command == "agy-quota-hook":
            from .quota_alerts import read_agy_pre_invocation

            print(
                json.dumps(
                    read_agy_pre_invocation(sys.stdin, args.state), ensure_ascii=False
                )
            )
        elif args.command == "claude-quota-hook":
            from .quota_alerts import read_claude_prompt_hook

            out = read_claude_prompt_hook(sys.stdin, args.state)
            if out:
                print(json.dumps(out, ensure_ascii=False))
        elif args.command == "wait":
            from .waiting import wait

            result = wait(
                args.state,
                args.project,
                args.alias,
                args.timeout,
                mode=args.mode,
                coalesce=args.coalesce,
                not_before=args.not_before,
            )
            # Claude includes a completed background command's stdout in its conversation.
            provider = result.pop("provider")
            if provider == "claude":
                result = (
                    {"ready": True}
                    if result["ready"]
                    else {"ready": False, "reason": "deadline"}
                )
            print(json.dumps(result, ensure_ascii=False))
            if not result["ready"]:
                # An idle deadline is an expected outcome, not a new-work notification.
                raise SystemExit(124)
        elif args.command == "quota":
            from .quota_collector import set_enabled
            from .quota_store import RECORDER
            from .quota_view import quota_overview

            if args.enable or args.disable:
                set_enabled(args.state, args.enable)
            value = quota_overview(args.state)
            if args.json:
                print(json.dumps(value, ensure_ascii=False, indent=2))
            else:
                print("Native Team · 原生额度")
                warning = _monitor_warning(args.state)
                if warning:
                    print(f"  {warning}")
                print(
                    "自动采集："
                    + ("已启用" if value["collector"].get("enabled") else "未启用")
                )
                for provider in ("codex", "agy", "claude"):
                    status = value["collector"].get(provider, {})
                    print(f"  {provider}: {status.get('detail', '等待首次采集')}")
                shared = value["shared_claude_account"]
                shared_members = set()
                if shared and "error" in shared:
                    print("  " + shared["error"])
                elif shared:
                    print(
                        f"  {shared['team']} · Claude Code 共享订阅额度（{len(shared['members'])} 个成员）"
                    )
                    print("    成员：" + "、".join(shared["members"]))
                    _print_claude_windows(shared["windows"])
                    shared_members = {
                        (shared["project"], alias) for alias in shared["members"]
                    }
                    if shared["project"] is None:
                        # Machine-wide group: every listed Claude lane, in any project.
                        shared_members = {
                            (member["project"], member["alias"])
                            for member in value["members"]
                            if member["alias"] in shared["members"]
                        }
                    # Each connected lane's inbox wait belongs with the shared block.
                    for member in value["members"]:
                        if (
                            member["provider"] == "claude"
                            and (member["project"], member["alias"]) in shared_members
                        ):
                            _print_claude_watch(
                                member.get("watches"), f"    {member['alias']} "
                            )
                for member in value["members"]:
                    data = member["native_quota"]
                    availability = member["availability"]
                    recovery = member.get("recovery")
                    watches = member.get("watches")
                    claude_watch = None
                    if member["provider"] == "claude":
                        # A Claude lane has only an inbox wait; the lines further down
                        # describe agy's recovery and inbox watches.
                        claude_watch, watches = watches, None
                    if (
                        member["provider"] == "claude"
                        and (member["project"], member["alias"]) in shared_members
                    ):
                        if availability["held"]:
                            print(
                                f"    {member['alias']} 已登记冷却："
                                + availability["reason"]
                            )
                        elif availability["resume_due"]:
                            print(f"    {member['alias']} {_expired(availability)}")
                        continue
                    explicit_hold = (  # an expired pause holds until its release is recorded
                        availability["status"] == "cooldown"
                        and availability["recorded_by"] != RECORDER
                    )
                    if not data:
                        print(f"  {member['alias']}: 尚未收到可关联的原生额度数据")
                    elif member["provider"] == "claude":
                        print(
                            f"  {member['alias']} · Claude Code 订阅额度（按会话观测）"
                        )
                        if availability["held"]:
                            print("    已登记冷却：" + availability["reason"])
                        elif availability["resume_due"]:
                            print("    " + _expired(availability))
                    else:
                        print(
                            f"  {member['alias']} · {data['account']} · {data['model'] or '模型未知'}"
                            + f"（{_age(data.get('observed_at'))}）"
                        )
                        posture = (
                            "cooldown"
                            if availability["held"]
                            else "expired"
                            if availability["resume_due"]
                            else availability["posture"]
                        )
                        print(
                            "    状态："
                            + {
                                "expired": _expired(availability),
                                "cooldown": "冷却中",
                                "conserve": "节约额度",
                                "normal": "可尝试继续；额度待确认"
                                if data["stale"]
                                or (data.get("policy") or {}).get("posture")
                                == "cooldown"
                                else "额度可用",
                                "unknown": "待确认",
                            }.get(posture, posture)
                        )
                    _print_claude_watch(claude_watch, "    ")
                    if recovery:
                        print("    自动续跑：" + recovery["detail"])
                    elif explicit_hold and watches is not None:
                        print(
                            "    自动续跑："
                            + (
                                "人工暂停已到期；等待到期后的原生额度读数解除暂停。"
                                if availability["resume_due"]
                                else "保留人工或原生会话设置的冷却；不自动覆盖。"
                            )
                        )
                    eligible = (
                        not recovery
                        or recovery["state"] not in {"paused", "explicit_hold"}
                    ) and not explicit_hold
                    if watches is not None:
                        if watches["recovery"] is None or watches["inbox"] is None:
                            print(
                                "    监听任务：未知（当前环境无法检查本机进程；不推断为 0）"
                            )
                            if (
                                eligible
                                and recovery
                                and recovery["state"] == "unconfirmed"
                            ):
                                print(
                                    "    最小恢复动作：恢复通知尚无原生回执；请在该原 agy 窗口发送一条简短消息，令其同步待办并重新挂载监听。"
                                )
                        else:
                            print(
                                f"    监听任务：恢复等待 {watches['recovery']} · 收件箱等待 {watches['inbox']}"
                            )
                            if eligible:
                                if (
                                    recovery and recovery["state"] == "unconfirmed"
                                ) or (
                                    watches["recovery"] == 0 and watches["inbox"] == 0
                                ):
                                    print(
                                        "    最小恢复动作：自动续跑无法外部拉起已停止的 agy 回合；请在该原 agy 窗口发送一条简短消息，令其同步待办并重新挂载 --mode recovery 与空闲 --mode actionable 监听。"
                                    )
                                elif watches["recovery"] == 0:
                                    print(
                                        "    提示：缺少 --mode recovery 持续监听；请在该原 agy 窗口补挂，避免后续额度耗尽后无恢复等待。"
                                    )
                                elif watches["inbox"] == 0:
                                    print(
                                        "    提示：当前无空闲收件箱监听（若会话正在执行回合则属正常；若已空闲则需在原窗口补挂 --mode actionable）。"
                                    )
                    elif eligible and recovery and recovery["state"] == "unconfirmed":
                        print(
                            "    最小恢复动作：恢复通知尚无原生回执；请在该原 agy 窗口发送一条简短消息，令其同步待办并重新挂载监听。"
                        )
                    if not data:
                        continue
                    if member["provider"] == "claude":
                        _print_claude_windows(data["windows"])
                        continue
                    for window in data["windows"]:
                        if not window["applies"]:
                            continue
                        remaining = (
                            "待刷新"
                            if window["stale"]
                            else "未知"
                            if window.get("remaining") is None
                            else f"{window['remaining']:g}%"
                        )
                        borrowed = window.get("shared_from")
                        own = window.get("observed_at")
                        detail = (
                            f"（{_age(own)}，来自 {borrowed}）"
                            if borrowed
                            else f"（{_age(own)}）"
                            if own is not None and own != data.get("observed_at")
                            else ""
                        )
                        print(f"    {window['bucket']}: {remaining}{detail}")
                print(
                    "原生快照不预留额度；同一账户的数字不能相加。到达重置时间后仍需验证恢复。"
                )
        elif args.command == "availability":
            from .availability import (
                Availability,
                describe_availability,
                describe_observations,
                read_availability,
            )
            from .inspection import readonly_snapshot

            if not args.availability_status and (
                args.reason
                or args.resume_after is not None
                or args.observations_json is not None
            ):
                parser.error(
                    "--reason/--resume-after/--observations-json require --set"
                )
            project = str(project_path(args.state, args.project))
            with readonly_snapshot(args.state) as db:
                member = (
                    db.execute(
                        "SELECT id FROM members WHERE project=? AND alias=?",
                        (project, args.alias),
                    ).fetchone()
                    if db
                    else None
                )
                if member is None:
                    raise TeamError(
                        "Availability requires this project's already-enrolled alias"
                    )
                actor = member["id"]
                value = read_availability(db, actor)
            if args.availability_status:
                service = Availability(Store(args.state))
                extended = (
                    args.availability_status in {"unknown", "normal", "conserve"}
                    or args.observations_json is not None
                )
                extra = {}
                if extended:
                    try:
                        extra["observations"] = (
                            json.loads(args.observations_json)
                            if args.observations_json is not None
                            else None
                        )
                    except json.JSONDecodeError as error:
                        raise TeamError("Observations must be valid JSON") from error
                setter = service.record if extended else service.set
                status = (
                    "normal"
                    if extended and args.availability_status == "ready"
                    else args.availability_status
                )
                value = setter(
                    actor,
                    value["revision"],
                    status,
                    args.reason,
                    args.resume_after,
                    recorded_by="local operator",
                    **extra,
                )
            if args.json:
                print(json.dumps(value, ensure_ascii=False))
            else:
                print(f"{args.alias}: {describe_availability(value)}")
                if value["reason"]:
                    print(f"  Recorded reason: {value['reason']}")
                for line in describe_observations(value):
                    print(f"  Observation: {line}")
                print("Recorded availability is not a live quota or online check.")
        elif args.command == "ui":
            from .workbench import serve

            if not 0 <= args.port <= 65535:
                parser.error("--port must be between 0 and 65535")
            serve(args.state, args.port, not args.no_open)
        elif args.command == "teams":
            from .inspection import list_teams

            report = list_teams(args.state, args.project)
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return
            scope = (
                str(project_path(args.state, args.project))
                if args.project
                else "All projects"
            )
            print(f"Native Team · {scope} · {len(report)} teams")
            warning = _monitor_warning(args.state)
            if warning:
                print(f"  {warning}")
            for team in report:
                print(f"\n{team['name']}  [{team['state']}]")
                print(f"  Project: {team['project']}")
                members = ", ".join(
                    member["alias"]
                    + (f" ({member['state']})" if member["state"] != "active" else "")
                    for member in team["members"]
                )
                print(f"  Members ({len(team['members'])}): {members or 'none'}")
            if not report:
                print("No teams registered in this scope.")
            else:
                print(
                    "\nTeam status does not indicate whether each terminal is online."
                )
        elif args.command == "resume":
            from .resume import run_resume_cli

            raise SystemExit(
                run_resume_cli(
                    args.state,
                    project=args.project,
                    team=args.team,
                    aliases=args.aliases,
                    all_offline=args.all_offline,
                    binds=args.binds,
                    dry_run=args.dry_run,
                    as_json=args.json,
                    no_services=args.no_services,
                    in_place=args.in_place,
                    window_mode=args.window_mode,
                    codex_mode=args.codex_mode,
                    inherit_model=not args.no_inherit_model,
                    model_override=args.model,
                    effort_override=args.effort,
                )
            )
        elif args.command == "resume-launch":
            from .resume import run_agy_delayed_resume

            extra_args = args.extra_args
            if extra_args[:1] == ["--"]:
                extra_args = extra_args[1:]
            raise SystemExit(
                run_agy_delayed_resume(
                    args.agy,
                    args.session,
                    args.prompt,
                    model=args.model or None,
                    effort=args.effort or None,
                    stagger=args.stagger,
                    settle=args.settle,
                    ready_timeout=args.ready_timeout,
                    extra_args=extra_args or None,
                )
            )
        elif args.command == "version":
            from .updater import describe, installation

            print(describe(installation()))
        elif args.command == "update":
            from .updater import (
                UpdateError, apply, describe, plan, refuse_own_launcher, refuse_unpinned_downgrade,
            )

            try:
                if not args.check:
                    refuse_own_launcher()
                chosen = plan(ref=args.ref, source=args.source)
                print(f"Installed: {describe(chosen['installed'])}")
                if chosen["verified"]:
                    print(f"Target: {chosen['target']} (passed the compatibility workflow)")
                else:
                    print(f"Target: {chosen['spec']} (local source; not CI-verified)")
                if chosen["status"] == "diverged":
                    print(
                        "The installed commit and the target are on different lines of history "
                        "(after a history rewrite, or a pin from another branch); the target replaces it."
                    )
                elif chosen["status"] == "behind":
                    print("The target is older than this installation.")
                print("", flush=True)
                for title in chosen["titles"][:30]:
                    print(f"  · {title}")
                if len(chosen["titles"]) > 30:
                    print(f"  · … {len(chosen['titles']) - 30} more")
                if args.check or chosen["status"] == "identical":
                    if chosen["status"] == "identical":
                        print("Already up to date.")
                    return
                refuse_unpinned_downgrade(chosen, pinned=args.ref is not None)
                if not args.yes:
                    if not sys.stdin.isatty():
                        raise UpdateError("Confirm with --yes when no terminal is attached")
                    if input("Update now? Local teams, tasks and quota readings stay. [y/N] ").strip().lower() not in ("y", "yes"):
                        print("No changes made.")
                        return
                apply(args.state, chosen, pinned=args.ref is not None)
            except (UpdateError, ValueError) as error:
                raise TeamError(str(error)) from None
        elif args.command == "migrate":
            from .schema import migrate

            backup = migrate(Store(args.state))
            print(
                f"Native Team ledger ready; backup: {backup}"
                if backup
                else "Native Team ledger already current; no changes"
            )
        elif args.command == "monitor":
            from .monitor import serve

            serve(args.state, args.codex)
        elif args.command == "mcp":
            from .mcp_server import serve

            serve(args.state, args.client, args.model_provider)
        else:
            if not (args.state / "team.sqlite3").is_file():
                print("Native Team: no participants have joined yet")
                return
            store = Store(args.state)
            report = store.inspect(args.project)
            from .monitor import summary
            from .peers import PeerStore

            service = summary(args.state)
            report["monitor_active"] = service["running"]
            report["monitor_status"] = service["status"]
            report["teams"] = PeerStore(store).inspect(args.project)
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return
            print(f"Native Team · {report['project']}")
            monitor_label = {
                "running": "active",
                "stopped": "not running",
                "unresponsive": f"unresponsive (no heartbeat for {service['heartbeat_age']}s)",
                "degraded": f"degraded ({service['backoff']} worker(s) restarting)"
                if service["backoff"]
                else "degraded (retrying a database lock)",
            }.get(service["status"], "unknown")
            print("  Notification monitor: " + monitor_label)
            warning = _monitor_warning(args.state)
            if warning:
                print(f"  {warning}")
            for member in report["members"]:
                age = max(0, int(time.time() - member["last_seen"]))
                print(
                    f"  {member['alias']} [{member['provider']}]: last native tool contact {age}s ago"
                )
            for team in report["teams"]:
                print(f"  Team {team['name']}: {team['state']}")
                for member in team["members"]:
                    print(
                        f"    {member['alias']} [{member['provider']}, {member['state']}]: {member['lane'] or 'workstream not set'}"
                    )
                    if member.get("checkout") and (
                        member.get("branch")
                        or member["checkout"] != report["project"]
                        or member.get("merge_warnings")
                    ):
                        print(
                            f"      Checkout: {member.get('checkout', '')} {member.get('branch', '')}"
                        )
                    for warning in member.get("merge_warnings", []):
                        print(
                            f"      Merge review: {warning['alias']} · {', '.join(warning['paths'])}"
                        )
                    from .availability import (
                        describe_availability,
                        describe_observations,
                    )

                    if member.get("availability", {}).get("recorded"):
                        print(
                            f"      Availability: {describe_availability(member['availability'])}"
                        )
                        for line in describe_observations(member["availability"]):
                            print(f"      Observation: {line}")
                    waiting = member.get("waiting", {})
                    if waiting.get("unreceived_messages"):
                        print(
                            f"      {waiting['unreceived_messages']} unread important messages; oldest {int(waiting['message_age_seconds'])}s"
                        )
                    if waiting.get("pending_tasks"):
                        print(
                            f"      {waiting['pending_tasks']} tasks awaiting claim/review; oldest {int(waiting['task_age_seconds'])}s (reading is not completion)"
                        )
                print(f"    Tasks: {team['tasks'] or 'none'}")
                if team["delivery_attention"]:
                    print(
                        f"    Attention: {team['delivery_attention']} deliveries need native receipt inspection"
                    )
            for lead in report["coordinators"]:
                state = lead["status"]
                print(f"  {lead['alias']}: {state['action']}")
                print(
                    f"    {len(state['work'])} work items; {sum(t['state'] == 'accepted' for t in state['assignments'])}/{len(state['assignments'])} assignments accepted"
                )
                for notice in state["notifications"]:
                    if notice["received_at"] is None and notice["state"] in {
                        "failed",
                        "uncertain",
                        "queued_warning",
                    }:
                        print(
                            f"    Attention: notification {notice['state']}; native receipt unconfirmed"
                        )
                for work in state["work"]:
                    if (
                        work["state"] == "active"
                        and work["reminders"] >= 2
                        and time.time() - work["updated"] > 300
                    ):
                        print(
                            "    Attention: continuation reminders exhausted; inspect the native coordinator"
                        )
            print(
                "Tool contact is not proof of an active native schedule. Verify actual task transitions."
            )
    except (TeamError, OSError) as error:
        print(f"Native Team: {error}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
