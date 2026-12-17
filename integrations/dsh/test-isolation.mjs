// Offline native Harness acceptance. No provider, account, user session or real ledger.
import assert from 'node:assert/strict'
import { createHash, randomUUID } from 'node:crypto'
import { execFileSync } from 'node:child_process'
import { mkdtempSync, realpathSync, rmSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

const root = resolve(import.meta.dirname, '../..')
const command = join(root, '.venv/bin/native-team')
const dshBin = realpathSync(process.argv[2])
const req = createRequire(dshBin)
const load = name => import(pathToFileURL(req.resolve('@deepseek-ai/' + name)))
const { Context } = await load('cordis')
const { bindScopeParent } = await load('dsh-scope')
const state = realpathSync(mkdtempSync(join(tmpdir(), 'nt-dsh-')))
const lane = { project: state, alias: 'fixture-dsh' }
const owner = randomUUID()
const pinPath = join(state, 'dsh-bindings.json')
const pin = { ...lane, session_sha256: createHash('sha256').update(owner).digest('hex') }
const configure = bindings => writeFileSync(pinPath, JSON.stringify(bindings), { mode: 0o600 })
const prefix = 'mcp__native-team__'

function fixture() {
  return execFileSync(join(dirname(command), 'python'), ['-B','-c', `
import sys
from pathlib import Path
from native_team.store import Store
from native_team.schema import migrate
from native_team.peers import PeerStore
p=Path(sys.argv[1])
s=Store(p)
migrate(s)
a=s.join("agy", "fixture-control", p)["id"]
s.join("dsh", "fixture-dsh", p)
peers=PeerStore(s)
t=peers.create(a, "Isolated", "No user data", ["fixture-control","fixture-dsh"], "test")["id"]
page=peers.sync(a,t)
peers.acknowledge(a,t,page["team"]["epoch"],page["cursor"])
for n in range(3):
    peers.message(a,t,"direct","sample-"+str(n),"test-"+str(n),["fixture-dsh"])
print(t)
`,state], {cwd:root, encoding:'utf8'}).trim()
}

async function run(team_id, previous) {
  const ctx = new Context()
  const handles = []
  async function create(sessionId, parent) {
    const h = await ctx.agents.create({ sessionId,
      ...(parent && { meta: { parentSession: parent.session.id },
        setup: (_, child) => { bindScopeParent(child, parent) } }) })
    handles.push(h)
    return h.agent
  }
  async function call(agent, name, args = {}, denied = false) {
    const { results: [{ result }] } = await ctx.tools.execute({
      agent, signal: AbortSignal.timeout(12000),
      calls: [{ type: 'tool-call', id: randomUUID(), name: prefix + name, arguments: JSON.stringify(args) }]
    })
    if (denied) {
      assert.ok(result.isError, name + ' must reject a foreign agent')
      assert.ok(!JSON.stringify(result).includes('sample-'))
      return
    }
    assert.ok(!result.isError, name + ' failed: ' + JSON.stringify(result.content)?.slice(0,220))
    return result.value.structuredContent ?? JSON.parse(result.value.content[0].text)
  }
  try {
    for (const id of ['session-store','session-data-persisted','session-projection','agent',
                      'llm','system-prompt','tools','tool-registry-native','agent-loop']) {
      const m = await load('dsh-' + id)
      await ctx.plugin(m.default ?? m, {}).await()
    }
    const plugin = await import('./session.mjs')
    const config = { dshBin, command, state, ...lane }
    const mounted = ctx.plugin(plugin, config)
    await mounted.await()
    const other = await create(randomUUID())
    await call(other, 'team_join', lane, true)
    const primary = await create(owner)
    const joined = await call(primary, 'team_join', lane)
    assert.equal(joined.participant.provider, 'dsh')
    assert.equal(joined.client.wake, 'manual')
    if (previous) assert.equal(joined.participant.id, previous)
    assert.equal((await call(primary, 'team_state')).teams[0].id, team_id)
    await call(other, 'team_state', {}, true)
    const child = await create(randomUUID(), primary)
    for (const foreign of [other, child, undefined]) {
      await call(foreign, 'team_join', lane, true)
      await call(foreign, 'peer_sync', { team_id }, true)
      await call(foreign, 'peer_board', { team_id, revision: 0, current_work:'wrong', next_step:'stop' }, true)
    }
    const entry = ctx.tools.get(prefix+'team_state',primary)
    assert.ok(entry)
    await assert.rejects(entry.execute({}, {agent:other,signal:AbortSignal.timeout(2000)}))
    if (!previous) {
      const bodies = []
      let page
      do {
        page = await call(primary, 'peer_sync', {team_id, limit:1, after:page?.cursor})
        bodies.push(...page.messages.map(m=>m.body))
        assert.ok(bodies.length<=8)
      } while(page.more)
      assert.deepEqual(bodies.filter(b=>b.startsWith('sample-')),['sample-0','sample-1','sample-2'])
      const ack = await call(primary, 'peer_ack', {team_id, epoch:page.team.epoch, through_seq:page.cursor})
      assert.equal(ack.sync_required,false)
      const board = await call(primary, 'peer_board', { team_id, revision:0, current_work:'verified', next_step:'stop' })
      assert.equal(board.revision,1)
    } else {
      const page = await call(primary, 'peer_sync', {team_id})
      assert.equal(page.messages.length,0)
      assert.ok(page.board.some(slot=>slot.current==='verified' && slot.revision===1))
    }
    configure([])
    await call(primary,'team_state',{},true)
    configure([pin])
    await mounted.dispose()
    await call(primary,'team_state',{},true)
    await ctx.plugin(plugin, config).await()
    assert.equal((await call(primary, 'team_join', lane)).participant.id, joined.participant.id)
    await call(other,'team_state',{},true)
    await assert.rejects(entry.execute({}, {agent:primary,signal:AbortSignal.timeout(2000)}))
    const restored = ctx.tools.get(prefix+'team_state',primary)
    await handles.find(h=>h.agent===primary).dispose()
    await assert.rejects(restored.execute({}, {agent:primary,signal:AbortSignal.timeout(2000)}))
    await call(other,'team_state',{},true)
    return joined.participant.id
  } finally {
    for (const h of handles.reverse()) await h.dispose()
    await ctx.fiber.dispose()
  }
}

try {
  const team = fixture()
  configure([pin])
  const member = await run(team)
  await run(team, member)
  console.log('PASS · native conversations, inherited child, no context, retained tool, paging, ACK, board, revocation, restart')
} finally {
  rmSync(state,{ recursive:true, force:true })
}
