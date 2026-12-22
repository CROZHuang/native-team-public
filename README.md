# Native Team

Native Team lets people who work in several native coding-agent conversations share a task, ask another session to review it, and see who has acknowledged the result. The local MCP server keeps team state in SQLite. The browser workbench shows the same record across projects.

## Run it locally

Use Python 3.12 or newer. From the repository root, create a virtual environment.

```sh
python -m venv .venv
```

On Linux or macOS, activate it with `source .venv/bin/activate`. In Windows PowerShell, use `.\.venv\Scripts\Activate.ps1`. You can also run the executables directly from the environment's `bin` or `Scripts` directory.

On an Intel Mac, the pinned `cryptography` dependency needs Xcode command-line tools, a recent Rust compiler and OpenSSL. With Homebrew, install `openssl@3` and `rust` and set `export OPENSSL_DIR="$(brew --prefix openssl@3)"` before installing. Intel compatibility is experimental. Upstream ended support for this architecture in version 49. [Upstream changelog](https://cryptography.io/en/50.0.2/changelog/#v49-0-0) · [Build instructions](https://cryptography.io/en/50.0.2/installation/#building-cryptography-on-macos)

```sh
python -m pip install -c requirements.lock .
native-team migrate
native-team teams
native-team ui
```

On a new installation the team directory is empty. The last command opens the read-only workbench on the loopback address printed in the terminal. To open the page yourself, use `native-team ui --no-open`. Closing its terminal stops the server. The ledger remains on disk.

**Finding a session.** The workbench shows the local session title beside the member's
stable `@alias`. Search for either in Overview, Tasks or Activity. In the interactive
`native-team resume` member list, press `/` to search, Enter to keep the filter, Space
to toggle a visible member and Esc to clear the filter. While filtered, only visible
checked members can launch. Command-line `--alias` arguments still take the original
alias without `@`.

Titles come from the bound session's local metadata (Codex rename index, agy CLI or
Desktop summary title, or Claude Code project index custom title). Refresh after
renaming. Missing, cleared or unavailable titles fall back to the alias. The lookup
does not use message previews. Titles stay out of shared records, peer messages,
session bindings and launch commands. Members with the same title remain distinct.

A team opens on **Live view**. Each session is a card on a canvas: drag the canvas to pan,
scroll or pinch to zoom, and drag a card to move it. Lines between cards show who has
exchanged messages, tasks and team decisions, and **Replay exchanges** acts the recent ones
out in order. The view reads the same record as the other tabs and changes nothing in the
ledger. Card positions are kept in your browser only. Each card carries a small mascot
whose face follows the record, and beside it the model that session's own client last
reported for the conversation it is on now; a conversation that has not named a model yet
shows none. The record keeps the newest 60 stretches per member of one conversation on one
model. When the monitor observes different models in successive readings from a session's
own client within the same conversation, that switch appears in the replay, the member's panel
and the workflow timeline (a team shows its newest 30), provided both readings fall within one
stretch of the member's time in the team. The monitor sees only each client's latest report, so
rapid switches between its readings may be missed. During a replay each label shows the
model in use at that moment, or "Model not recorded" where no reading from the session's own
client covers it; history starts when this version is installed. A replay from the present
starts with the team forming: members who were added later arrive in the order they joined.
On a return visit it replays only what arrived since
the last one. The caption under the canvas opens the message, task or decision it names, a
message's first line appears beside its sender, and decisions that still wait for answers
are listed in the middle. A switch on the canvas sets the same refresh control as the
toolbar; nothing refreshes while that control says Manual.

Choose **中文** or **English** in the workbench toolbar on Windows, Linux or macOS.
The workbench starts in Chinese and remembers your choice in the browser, including
when the local server starts on a new port. Switching reloads the current team and
tab. Reports, task titles and messages stay in the language their authors used.

### Quota alerts and terminal inspection

The browser workbench keeps its navigation focused on collaboration (**Live view**,
**Overview**, **Tasks & reviews**, **Activity**, **Workflow**, and **Team memory**) rather than
displaying raw model percentage meters. When every session is above its warning
thresholds, quota status stays silent in the UI; when a session or shared pool crosses
into a warning tier or cooldown, **Overview** and the member detail drawer display an
actionable alert badge alongside the dynamically tracked expected reset time.

For terminal troubleshooting or status-line collection setup, run `native-team quota`
(or `native-team quota --json`). On Linux and Windows it also lists, for each connected agy or Claude
Code session, how many inbox waits run inside that session's own client, so a session that
is idle with no wait armed stands out. In the workbench, a member with unread messages and
no such wait carries a note that the messages will not wake it. A count of zero is normal
while a session is in the middle of a turn, and nothing is said about a closed session or
on a system where local processes cannot be inspected. For agy and Claude Code, status-line callbacks can be
forwarded with `native-team workbench-quota-stream agy --` or
`native-team workbench-quota-stream claude --` followed by your existing renderer:

```text
native-team workbench-quota-stream agy -- node "/absolute/path/to/statusline.js"
```

The renderer receives its original input unchanged. Specify
`native-team --state <directory> workbench-quota-stream …` when using a custom state
directory.

### Cross-session quota policy and proactive alerts

When background quota collection is enabled (`native-team quota --enable`), the monitor
tracks account-level limits across enrolled teammates and standalone interactive windows:

- **Account-wide pooling and fallbacks**: Enrolled sessions share the freshest reading
  from the same verified account (or an owner-confirmed `quota/claude-shared-account.json`
  group). Unenrolled standalone agy and Claude Code status-line callbacks also contribute
  fresh account windows without enrolling those conversations. Account windows merge per
  bucket with per-window observation times so a stale repaint of one window cannot lift a
  lower or exhausted sibling bucket in the same reset cycle, while new resets and genuine
  drops take effect immediately. A standalone Claude window whose reset has passed, or one
  without a reset time that is over five minutes old, is never copied into a session's
  reading. When no persistent Codex control socket is running, the collector falls back to
  `codex app-server --listen stdio://` without making a model call.
- **Split weekly vs. 5-hour watermarks**: Optional thresholds in `quota/config.json`
  (`reserve_percent`, `warning_percent`, `critical_percent`, `manage_claude`,
  `primary_teams`) separate multi-day weekly budgets from short 5-hour burst limits.
  For example, with `reserve_percent: 14`, `warning_percent: 7`, and `critical_percent: 1`:
  - **Weekly windows (`14% / 7% / 1%`)**: At or below `14%`, new task dispatch on
    non-primary teams pauses to preserve interactive headroom while already claimed
    `working` tasks finish. At or below `7%`, peers enter `conserve` posture (deferring
    optional milestone wakes). At or below `1%`, active MCP tool responses attach a
    deduplicated `quota_alert` instructing the session to checkpoint its board or task
    and record `cooldown` before hitting `0%`.
  - **5-hour windows (`7% / 1%`)**: Short burst windows never freeze cross-team weekly
    dispatch; they trigger `conserve` at `7%` and a short checkpoint `cooldown` at `1%`
    until the 5-hour reset.
- **Quota holds in waits**: After `native-team migrate`, the monitor records one bounded
  hold per member. A window at or below `critical_percent`, or an exhausted one, holds the
  member's `--mode actionable` and `--mode all` waits until that window's reset plus 90
  seconds. A newer reading above the line, or a model switch that leaves the window
  inapplicable, ends the hold early.
  - **Above 0%**: pending work is reported when the hold ends, so a member that is about
    to run out is not woken into a turn it cannot finish.
  - **Exhausted (0%)**: the member is also in `cooldown`, which ends only on a fresh
    reading after the reset. Until then its wait returns at the idle deadline after the hold,
    not at the reset itself.
  - **Unknown reset, or one more than 8 days away**: no timed hold is recorded. An
    exhausted window still keeps the member in `cooldown` until a fresh reading.

  `conserve` and `cooldown` notices are sent once per window, not again after each gap in
  readings. A session whose own status line does not report the low window does not start a
  new notice each time it reads normal: the announced episode ends when that window is read
  again above the threshold, or when it resets.
- **Dynamic reset tracking and hooks**: Window-bound holds, recovery schedules, and
  Codex wake guards track shifting provider `resets_at` timestamps in both directions
  and defer wakes until post-reset verification succeeds. Optional read-only CLI hooks
  (`native-team agy-quota-hook` for agy `PreInvocation` and `native-team claude-quota-hook`
  for Claude Code `UserPromptSubmit`) emit one deduplicated reminder when a window crosses
  into a stricter tier.

### Update in place

```sh
native-team version
native-team update --check
native-team update
```

`update` installs the newest commit on `main` whose compatibility workflow passed on
every platform. Teams, tasks, messages and quota readings stay in the state directory,
which the update does not replace. Before reinstalling, it saves a verified copy of the
ledger in `backups/before-update-…` inside that directory. The new version then runs
its own `migrate`. `--check` shows the installed version and the target, lists the
commit titles in between when the installed commit is known, and changes nothing.
`--ref <commit>` installs a specific commit that passed the workflow, including an
older one. `--from <directory or archive>` installs a local source without that check.
Put `--state PATH` before the subcommand when you use a custom state directory.

On Linux, an active `native-team-monitor` user service that runs this installation is
restarted. Restart a monitor you started by hand yourself. Open conversations keep the
previous version until their MCP connection restarts, for example `/mcp` in Claude Code.
Conversations started afterwards use the new version. A development install made with
`pip install -e` is not changed; update its source tree instead.

On Windows, run the update through Python: `.\.venv\Scripts\python -m native_team update`.
An update started from `native-team.exe` cannot replace its own launcher, so it stops and
prints this command. Conversations, the workbench and the monitor can usually keep
running during the update. If pip reports a file in use, for example because the
environment is on a different drive from `%TEMP%` or a dependency with compiled code
changes, close them and run the update again. `python -m native_team` accepts every
other command as well.

## Connect conversations

Configure each participating client's native MCP settings to launch the installed `native-team` executable over stdio. Use the full executable path if the client starts outside the activated environment. Give each client its matching arguments.

| Client | Server arguments |
| --- | --- |
| Codex | `mcp --client codex` |
| Antigravity CLI (agy) | `mcp --client agy` |
| Claude Code | `mcp --client claude` |
| DeepSeek Harness (dsh) | started by its session plugin, see below |
| DeepSeek models in Codex CLI | `mcp --client deepseek`, in a Codex home of its own, see below |

In each chosen conversation, call `team_join` with an alias and the same absolute project directory. Codex uses its own thread UUID. Claude binds its own session UUID to an approved lane such as `claude-art`; the dedicated project-pinned lane requires separate local setup. Credentials and approvals stay with the native client.

Once the sessions have joined, one peer calls `peer_team` with the participating aliases. Peers use `team_state`, `peer_sync` and `peer_ack` to receive shared context. They can send a `peer_message`, assign a task with `peer_task_create`, and record the review separately from receipt. `peer_sync` also returns `since_last_ack`: up to ten one-line changes by other peers (boards, task transitions, decisions, member changes) since the snapshot the member last acknowledged. A `stale_scope` hint names members whose declared paths have not changed for 24 hours while they own no open task. `peer_task_report` accepts an optional `unverified` list of up to 16 short items, which the reviewer sees with the task. An executor reports once per claim. `blocked=True` means only that the work could not be done (no access, missing input, out of quota); finished work whose result is bad news, such as failing tests, is a normal report with the findings in `result`, so the reviewer can tell "could not do it" from "did it, and here is what is wrong". An idle agy or Claude session can arm its own read-only `native-team wait --project … --alias … --mode actionable`. Work arriving while a client is closed remains available when it reconnects.

An inactive member keeps their history and receives no new deliveries in that team.
If a named recipient is inactive, `peer_message` rejects the entire new send.
Broadcasts and automatic updates skip inactive recipients. Reactivation restores
access to the current team snapshot without replaying messages sent during inactivity.
An active member who is offline or on quota cooldown still receives queued messages.

Run `native-team migrate` to enforce this rule for already running servers, then
reconnect them for full validation. Older servers reject direct messages and handoffs
to inactive peers. For milestones and blockers they can report success after skipping
inactive names. Check `peer_receipts` before retrying. A key cannot be reused to
change the audience of an earlier delivery.

In a flat team, a Codex recipient can read ordinary messages immediately with
`peer_sync`. The monitor waits up to 30 seconds before waking Codex for a
`direct`, `user_instruction`, routine `milestone`, task report to its reviewer
or acceptance notice to its owner or creator. Each unread delivery keeps its
original deadline across restarts. Reading a page removes only those messages
from consideration. The first deadline across teams triggers one combined
wake on the next eligible monitor pass.

For urgent stops or changes of direction, send a `blocker` or a targeted
`handoff`. Both bypass the delay, as do assignments, revisions, escalations,
cancellations, membership changes and decisions. Message text never determines
urgency. Quota holds and inactive membership still apply. In conserve mode,
milestones alone wait for other work. A wake already reserved for the native
queue can still arrive after the message has been read.

DeepSeek Harness connects through a session plugin, not through its general MCP settings. `dsh web` shares one MCP connection between all conversations of a profile and does not tell the server which conversation is calling, so a server added there would let every conversation of that profile act as the member that joined. Native Team therefore refuses a `--client dsh` join that the plugin did not start. Follow the [setup guide](integrations/dsh/README.md): use a dedicated dsh profile, record the one approved conversation in a private `dsh-bindings.json` in the state directory, and load `integrations/dsh/session.mjs`, which starts `native-team mcp --client dsh` for that conversation only. The binding needs that conversation's session ID: in DSH 0.3.0-rc.2 the conversation title menu offers Copy Session ID. Save `dsh-bindings.json` as UTF-8 without a byte order mark. A new conversation, a fork or a subagent gets no Native Team tools. Use the plugin from the same checkout or archive you installed. If `native-team version` shows a commit, match it. If it says unknown and the original source is unavailable, reinstall both from one known revision. `native-team update` does not copy the plugin. The plugin was tested with DSH 0.3.0-rc.2 and Node 22 on Linux, and the compatibility workflow checks only the server side of this boundary; the two local checks in the guide need the Python environment at `.venv/bin` in the repository root. It separates conversations inside the client; it does not protect against other programs running under the same OS account. In this release DeepSeek Harness reads its inbox by hand: there is no background wait or recovery watch, so it runs `peer_sync` at the start of each turn and teammates wait for that turn. Native Team collects no quota reading for it (its posture stays unknown, and a manual pause still works), shows a model only when one is verified, and `native-team resume` never launches it. The installer does not write any DeepSeek Harness settings.

Codex CLI can also run a DeepSeek model through DeepSeek's API. Give that setup its own Codex home (set `CODEX_HOME` before starting `codex`) and add Native Team there with `mcp --client deepseek`. Every Codex thread started with that home then joins as a DeepSeek member, and the threads in your usual Codex home keep joining as `--client codex`. The member is the Codex thread making the call: Codex adds that thread's ID to every tool call (`_meta.threadId`), and the server checks it on the join and on every later call. A call without a valid ID, a call from another thread on a joined connection, and a `native_session_id` argument are refused, so a conversation cannot act as another thread. This relies on the local Codex program and does not protect against other programs running under the same OS account. Like DeepSeek Harness, it reads its inbox by hand in this release: no background wait, no recovery watch, no quota reading (it works through an API key), a model shown only when one is verified, and `native-team resume` never launches it. The workbench draws it with the DeepSeek mascot and labels it DeepSeek. The installer does not write any Codex settings.

The workbench draws every member with the mascot of its model family. By default that is the client's family: Codex is OpenAI, Claude Code is Anthropic, agy is Google, and DeepSeek Harness and `--client deepseek` are DeepSeek. A `--client deepseek` setup that runs another family's models through Codex CLI with an API key declares that family in its MCP configuration, for example `native-team mcp --client deepseek --model-provider qwen`. The values are `openai`, `anthropic`, `google`, `deepseek`, `qwen`, `kimi`, `glm`, `minimax`, `xai` and `relay`. Use `relay` for an API relay that serves several families: the workbench draws the visitor and labels it as an API relay (中转站). A relay that serves only one family declares that family. Every other client can only declare its own family (for example `--client codex --model-provider openai`); any other value stops the server with the reason. The declaration is a statement in the configuration, not a reading of the model a session runs, and it changes only the mascot and the label. Wake-ups, resume and quota readings stay those of the client: a `--client codex` member keeps its monitor and quota reading, and a `--client deepseek` member keeps the manual inbox, no quota reading and no resume. The workbench does not say that a declared family other than DeepSeek has no weekly limit, because no quota policy comes with the declaration.

The flag binds the member it first joins with. For a new member that is the declared family. A member that already joined without the flag can add only its client's default family (for `--client deepseek`, `deepseek`). After that, a reconnect without the flag or with another value is refused. To run another family, start a new conversation and join it under a new alias; the same conversation cannot take a second alias in a project.

Run `native-team migrate` before adding the flag: an explicit flag on a ledger that cannot record it is refused, never shown as the default family. Changing an MCP configuration does nothing to a server that is already running, so reconnect the MCP servers whose configuration gains the flag, and restart `native-team ui` so the workbench reads the new field. An MCP server still running older code ignores the flag and the binding, and older code started with the flag refuses to start because it does not know the option. To go back to older code, first remove `--model-provider` from the MCP configuration (the binding stays in the ledger); when you upgrade again, put back the same value. Older code draws these members as the DeepSeek whale (grey when inactive) and leaves their records as they are.

All participating clients must reach the same local state directory. The default is `.local/state/native-team` in the user's home. Put `--state PATH` before the subcommand to use a different private directory. On Windows choose an NTFS location with account-appropriate access controls.

### Resume a team after a restart

After an OS reboot or terminal restart, run `native-team resume` to inspect live session locks and reopen offline teammates in one step:

```sh
native-team resume
native-team resume --team "TeamName" --all-offline
native-team resume --dry-run --json
```

In an interactive terminal, `native-team resume` opens a two-level picker (teams first, then member sessions) with offline active CLI peers pre-selected and already-connected MCP sessions skipped to prevent lock collisions. Codex and Claude Code sessions resolve their recorded native UUIDs directly; agy sessions match their local `conversations/` and `brain/` identifiers cryptographically against `native_quota_sources.session_key` (or an optional local `resume-sessions.json` binding) without storing plaintext conversation IDs in the ledger. Pre-exit models and reasoning effort are inherited from recent quota readings and bounded local session tails for Codex, Claude Code, and agy (pass `--no-inherit-model` to skip transcript reads and use CLI defaults, or `--model`/`--effort` to override).

Terminal grouping works across Windows, macOS, and Linux (`--window-mode team` opens a dedicated window or session per team by default; `--window-mode current` reuses the active window):
- **Windows**: batches per-team tabs in Windows Terminal (`wt.exe -w <team>`), falling back to standalone PowerShell windows; bound agy sessions use delayed console prompt injection after experiment refresh.
- **macOS**: groups per-team tabs in iTerm2 or opens titled Terminal.app windows via `osascript` (no Accessibility permission required), uses `tmux` inside `$TMUX` or detached per-team `tmux` sessions over SSH, detects `Codex.app` in `/Applications` or `~/Applications`, and uses a stdlib PTY proxy for delayed agy prompt injection.
- **Linux**: opens per-team windows/tabs in GNOME Terminal (`gnome-terminal`) on desktop sessions, uses `tmux new-window` inside `$TMUX` or detached per-team `tmux` sessions (`tmux attach -t <session>`) when headless/SSH, and uses the same stdlib PTY proxy for delayed agy prompt injection.

Explicitly selected Codex members open directly in Codex Desktop via `codex://threads/<uuid>` when installed (`--codex-mode auto|desktop|cli`) while `native-team monitor` continues handling background wakeups. If a native terminal launcher is unavailable or returns an error, `native-team resume` prints ready-to-run copyable commands.

## Review changes across rounds

After `native-team migrate`, the executor can include an optional `changes` object in
`peer_task_report`. Generate one for individual files in the task's declared write scope:

```sh
native-team task-manifest --project . --paths src/app.py src/menu.py
```

Add `--base HEAD` to identify additions and deletions relative to a commit. Without Git the
helper fingerprints existing files, including binaries. Reports accept up to 64 entries and
32 KiB of metadata. Include the complete selection for each round. Omitting the manifest
in a later report leaves that report's change list empty.

Open the task in the workbench and check the files you have reviewed. After a revised report,
a changed fingerprint reopens that file. These marks are personal to the browser profile
and origin. Use the same local UI port across restarts to keep them visible. Task acceptance
still requires the designated reviewer. The workbench reads submitted metadata from the ledger.

## Working in linked Git worktrees

Enroll from the root of an existing linked checkout. On an upgraded ledger, Native Team
recognizes the main repository by verifying Git's worktree metadata in both directions.
Each member retains its own checkout. In the same checkout overlapping write scopes block;
across linked checkouts the workbench and `native-team status` identify paths to reconcile
before merging. Changing checkouts requires releasing open writing claims and declared active
write scopes. Existing worktree-local project records keep their historical project identity.
Worktree creation, branch operations and merges remain with the developer.

## Test the release

The **Native Team compatibility** GitHub Actions workflow runs on push, pull request or manual dispatch. One build produces a Python wheel. Every test job checks its SHA-256, installs it into a fresh virtual environment and runs the same tests. No provider account or API key is required.

| Test job | Native runner |
| --- | --- |
| Linux x64 | `ubuntu-24.04` |
| Windows x64 | `windows-2025` |
| macOS Apple Silicon | `macos-15` |
| macOS Intel (experimental, source-built dependency) | `macos-15-intel` |

The suite exercises real MCP stdio subprocesses, a five-peer handoff, Claude session binding, wait/ack/reconnect behavior, lock release on process exit, and the installed workbench's HTML, JavaScript and API. A Windows host needs directory-symlink privileges to run the two tests for the optional project pin. Any such skips appear in the job log.

To reproduce one job locally, use an empty `dist` directory and run:

```sh
python -m pip wheel --no-deps --wheel-dir dist .
python scripts/check_release.py dist
```

Core inbox waiting uses `inotify` on Linux and `ReadDirectoryChangesW` (`win32_notify`) on Windows, where an idle wait reads the ledger again only when the ledger or its write-ahead log changes (at most four times a second during a burst of commits), and checks the read-only ledger once per second when idle on macOS. Coordination uses forward-slash project-relative paths such as `src/ui`; on Windows and macOS it treats case and Unicode spelling variants as overlapping write reservations.

Use each Actions job's result for the commit you plan to run. Signed-in model turns, automatic startup at OS login and provider quota recovery require separate native acceptance. Process-based agy quota-recovery observation (`--mode recovery`) is supported on Linux and Windows; `systemd` user-service installation is Linux-specific.

Released under the [MIT License](LICENSE).
