"""Boot an isolated dsh Web host, with two native Agents, no accounts or model turns."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DSH = Path(shutil.which("dsh")).resolve()

# A test-only plugin for the disposable host. No use of existing browser sessions.
PROBE = """
import { existsSync, writeFileSync } from 'node:fs'
import { setTimeout as delay } from 'node:timers/promises'
import { randomUUID } from 'node:crypto'
export const name = 'native-team-check'
export const inject = ['agents','tools','agentLoop','webApp']
export function apply(ctx, config) {
  async function check() {
    const save = stage => writeFileSync(config.report, stage)
    save('starting')
    const make = sessionId => ctx.agents.create({sessionId, meta: {cwd:config.project}})
    const a = await make(config.owner)
    const b = await make('session-'+randomUUID())
    const call = async (agent, name, args={}) => {
      const {results:[{result}]} = await ctx.tools.execute({
        agent, signal:AbortSignal.timeout(10000), calls:[{type:'tool-call',id:randomUUID(),
          name:'mcp__native-team__'+name, arguments:JSON.stringify(args)}]})
      return result
    }
    const count = h => ctx.tools.getAll(h.agent).filter(t=>t.name.startsWith('mcp__native-team__')).length
    if (config.reload) {
      if (count(a) || count(b)) return save('unexpected-shared-connector')
      save('reload')
      while (!existsSync(config.receipt)) await delay(100)
    }
    if (!count(a) || count(b)) return save('bad-scope')
    save('joining')
    const joined = await call(a.agent,'team_join',{alias:'fixture',project:config.project})
    if (joined.isError) return save('join-denied')
    save('checking')
    if (!(await call(b.agent,'team_state')).isError) return save('foreign-state')
    if (!(await call(b.agent,'team_join',{alias:'fixture',project:config.project})).isError) return save('foreign-join')
    if ((await call(a.agent,'team_state')).isError) return save('lost-owner')
    await b.dispose()
    await a.dispose()
    save('pass')
  }
  ctx.loader.await().then(check).catch(e=>writeFileSync(config.report,'error '+e.name+' '+String(e.code||'')))
}
"""


def check(home, reload):
    state = home / "test-state"
    state.mkdir(mode=0o700)
    profile = home / ".dsh/profiles/verify"
    profile.mkdir(parents=True)
    owner = "session-" + str(uuid.uuid4())
    config = {
        "state": str(state),
        "alias": "fixture",
        "project": str(home),
        "command": str(ROOT / ".venv/bin/native-team"),
        "dshBin": str(DSH),
    }
    report = home / "result"
    (home / "check.mjs").write_text(PROBE)
    (profile / "package.json").write_text(
        json.dumps(
            {
                "name": "dsh-profile-verify",
                "private": True,
                "dependencies": {},
                "dsh": {
                    "profile": {
                        "bundles": ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-web-app"]
                    }
                },
            }
        )
    )
    (profile / "cordis.yml").write_text("[]\n")
    (state / "dsh-bindings.json").write_text(
        json.dumps(
            [
                {
                    "session_sha256": hashlib.sha256(owner.encode()).hexdigest(),
                    "project": str(home),
                    "alias": "fixture",
                }
            ]
        )
    )
    (state / "dsh-bindings.json").chmod(0o600)
    receipt = state / "dsh-loaded-fixture.json"
    probe = {
        "id": "native-team-check",
        "name": str(home / "check.mjs"),
        "config": {
            "owner": owner,
            "project": str(home),
            "report": str(report),
            "reload": reload,
            "receipt": str(receipt),
        },
    }
    plugin = {
        "id": "native-team-session",
        "name": str(HERE / "session.mjs"),
        "config": config,
    }

    def install(entries):
        candidate = profile / "candidate"
        candidate.write_text(json.dumps([{"insert": entries}]))
        candidate.replace(profile / "cordis.patch.yml")

    install([probe] if reload else [probe, plugin])
    env = {
        "HOME": str(home),
        "DSH_HOME": str(home / ".dsh"),
        "PATH": os.environ["PATH"],
        "DSH_TELEMETRY_DISABLED": "1",
        "LANG": "C.UTF-8",
    }
    # Keep a normal stderr descriptor for the host, never forward launch URLs.
    with (
        tempfile.TemporaryFile() as diagnostics,
        subprocess.Popen(
            [
                str(DSH),
                "--profile",
                "verify",
                "--no-open",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
            ],
            cwd=home,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=diagnostics,
        ) as process,
    ):
        try:
            deadline = time.monotonic() + 35
            stage = "startup"
            installed = not reload
            while process.poll() is None and time.monotonic() < deadline:
                if report.is_file():
                    stage = report.read_text()
                    if stage == "reload" and not installed:
                        install([probe, plugin])
                        installed = True
                    if stage not in ("", "starting", "joining", "checking", "reload"):
                        break
                time.sleep(0.2)
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if stage != "pass" or json.loads(receipt.read_text())["host"] != process.pid:
            raise SystemExit(
                f"Web isolation test stopped at {stage} (host exit {process.returncode})"
            )
        print(
            "PASS · dsh Web",
            "hot reload" if reload else "cold start",
            "· scoped discovery, owner join, foreign state and join denied, owner still available",
        )


if __name__ == "__main__":
    for reload in (False, True):
        with tempfile.TemporaryDirectory(prefix="native-dsh-web-") as tmp:
            check(Path(tmp).resolve(), reload)
