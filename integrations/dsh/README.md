# DSH Web session isolation (local integration)

Only the approved conversation in a dedicated Harness profile gets Native Team tools.
Two browser tabs displaying the **same** conversation share its authority. A new
conversation, fork or child cannot use it. This is an application boundary for
native tool dispatch under a trusted local OS account. It does not sandbox
arbitrary shell commands, hostile plugins or someone who can edit that account's files.

The local MCP server now refuses an unbound `--client dsh` join. Do not configure
Native Team through the Web profile's general MCP manager. It shares one stdio
connection between conversations and omits the calling Agent on the wire.

## Local setup and recovery

1. Use a dedicated profile and an owner-selected existing Harness session.
   Verify the exact original session with its owner. Only use its metadata.
   Never pick the first caller, use a title or accept an identifier in tool arguments.
2. In the private Native Team state directory put a JSON array in
   `dsh-bindings.json`. Each entry has exactly three string fields. Use the
   canonical absolute `project`, the approved `alias` and `session_sha256`,
   the lower-case SHA-256 digest of the entire UTF-8 Harness session ID including
   its prefix and no trailing newline. A digest and a project/alias can each
   appear only once. Keep the file owner-only (0600 on Unix), regular, at most
   64 KiB. Write atomically. Do not commit this file or print identifiers.
3. Back up the profile privately. Remove only the old Native Team server in
   its MCP manager. Wait for the old child and its exclusive alias lock to exit.
   A previously loaded server can still be running older code.
4. Add one entry to this profile's `cordis.patch.yml`, retaining other settings.
   Use the real absolute CLI paths, resolving the dsh symlink to its package.
   The plugin uses the libraries shipped with that package.

```yaml
- insert:
    - id: native-team-session
      name: /absolute/path/to/agent-team/integrations/dsh/session.mjs
      config:
        alias: example-dsh
        project: /absolute/canonical/project
        dshBin: /absolute/path/to/dsh/lib/bin.js
        command: /absolute/path/to/agent-team/.venv/bin/native-team
        state: /absolute/private/native-team-state
```

5. Verify the Web host applied the change. Check the fresh
   `dsh-loaded-<alias>.json` receipt against the running host PID and installation
   time. Its attachment count is a snapshot during plugin load only. Zero is
   expected if the chosen session opens later. The receipt is never proof of
   online status, tool approval, joining, reading or completing work.
6. In the original conversation use the normal native approvals and `team_join`
   with the approved project and alias, then `team_state`, all `peer_sync` pages,
   and one final `peer_ack`. A new process needs a fresh join. No background
   wait, automatic resume or subscription telemetry is provided.

To revoke, remove the corresponding binding atomically. Further calls fail
closed. Unload the plugin to release the process. To recover from a stopped
child or change a binding, reload the plugin or reopen the approved session.
Leave the shared connector disabled on rollback. Never restore the old shared
connection to an enrolled member.

## Verification

Run from the repository root on a system with the editable Python environment
and DSH installed. Tested locally with DSH 0.3.0-rc.2 and Node 22 on Linux.
The Web check starts only disposable loopback hosts. Both Harness checks use
synthetic sessions, native tool dispatch, isolated ledgers and no model turns.

```bash
.venv/bin/python -B -m unittest discover -s tests -p test_dsh_client.py
node integrations/dsh/test-isolation.mjs "$(command -v dsh)"
.venv/bin/python -B integrations/dsh/test_web.py
```

Publish the plugin, startup instructions and server together only after the
separate release review. The local profile and its bindings stay private.
