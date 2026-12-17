// Host plugin for DSH. One registered conversation owns one stdio connection.
// The generic MCP manager cannot enforce this boundary across Web conversations.
import { createHash } from 'node:crypto'
import { lstatSync, readFileSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { isAbsolute, join } from 'node:path'

export const name = 'native-team-session'
export const inject = ['agents', 'tools']

function enrolled({ state, project, alias }, digest) {
  try {
    const path = join(state, 'dsh-bindings.json')
    const info = lstatSync(path)
    if (!info.isFile() || info.size > 65536) return false
    if (process.getuid && (info.uid !== process.getuid() || (info.mode & 0o077))) return false
    const bindings = JSON.parse(readFileSync(path, 'utf8'))
    if (!Array.isArray(bindings)) return false
    const sameLane = b => b.alias === alias && b.project === project
    const matches = bindings.filter(b => b.session_sha256 === digest || sameLane(b))
    return matches.length === 1 && sameLane(matches[0]) && matches[0].session_sha256 === digest
  } catch {
    return false
  }
}

export async function apply(ctx, config) {
  const { dshBin, command, state, project } = config
  if (![dshBin, command, state, project].every(isAbsolute)) throw new Error('Expected absolute Harness and Native Team paths')
  if (typeof config.alias !== 'string' || !/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}$/.test(config.alias)) {
    throw new Error('Invalid Native Team lane')
  }
  // Use the client's own installed protocol and rendering versions.
  const req = createRequire(dshBin)
  const { createMcpToolDefinition } = req('@deepseek-ai/dsh-mcp-client')
  const { Client } = req('@modelcontextprotocol/client')
  const { StdioClientTransport } = req('@modelcontextprotocol/client/stdio')
  const pending = new Map()
  const live = new AbortController()
  // The registry may not yet have selected its root during startup. Install
  // the guard now, and check the actual caller at dispatch, including PTC.
  ctx.tools.guard(execution => {
    if (execution.name.startsWith('mcp__native-team__') && !pending.has(execution.agent)) {
      return 'Native Team is unavailable in this conversation'
    }
  })
  ctx.effect(() => async () => {
    live.abort()
    await Promise.all([...pending.values()].map(close => close()))
  })

  async function attach(agent) {
    const id = agent.session.id
    if (!id || agent.id !== id || live.signal.aborted || pending.has(agent)) return
    const digest = createHash('sha256').update(id).digest('hex')
    if (!enrolled(config, digest)) return

    const client = new Client({ name, version: '1' }, { capabilities: {}, versionNegotiation: { mode: 'auto' } })
    const lifetime = new AbortController()
    const signal = AbortSignal.any([live.signal, lifetime.signal])
    const disposeTools = []
    let closing
    function close() {
      if (closing) return closing
      lifetime.abort()
      pending.delete(agent)
      for (const dispose of disposeTools.splice(0)) dispose()
      closing = client.close()
      return closing
    }
    pending.set(agent, close)
    agent.ctx.effect(() => close)
    const transport = new StdioClientTransport({
      command, args: ['--state', state, 'mcp', '--client', 'dsh'], cwd: state,
      env: { NATIVE_TEAM_DSH_SESSION_SHA256: digest, PYTHONDONTWRITEBYTECODE: '1' },
    })
    try {
      await client.connect(transport, { signal, timeout: 10000 })
      const { tools, nextCursor } = await client.listTools({}, { signal, timeout: 10000 })
      if (nextCursor || !tools.some(tool => tool.name === 'team_join')) throw new Error('Incomplete tool list')
      for (const tool of tools) {
        signal.throwIfAborted()
        const definition = createMcpToolDefinition(agent.ctx, {
          name: 'mcp__native-team__' + tool.name, rawName: tool.name,
          description: tool.description ?? '', inputSchema: tool.inputSchema, outputSchema: tool.outputSchema,
          call(args, execution) {
            // Scopes may be inherited. Check the executing Agent even for a retained
            // tool or a programmatic call, immediately before crossing stdio.
            if (signal.aborted || execution.agent !== agent || ctx.agents.get(id) !== agent ||
                agent.session.id !== id || !enrolled(config, digest)) {
              throw new Error('Native Team is unavailable in this conversation')
            }
            return client.callTool({ name: tool.name, arguments: args }, {
              signal: AbortSignal.any([signal, execution.signal]), timeout: 60000, toolDefinition: tool,
            })
          },
        })
        disposeTools.push(agent.ctx.tools.register(definition))
      }
    } catch {
      await close()
      // A missing team service must not prevent the owner from using the rest of DSH.
      ctx.logger.warn('Native Team unavailable. Check the scoped plugin and reopen the approved session.')
    }
  }
  ctx.on('agent/created', ({ agent }) => attach(agent))
  // A native plugin reload does not replay agent/created for existing Agents.
  for (const agent of ctx.agents.list()) await attach(agent)

  // Installation receipt only. This does not imply that any conversation is online.
  writeFileSync(join(state, 'dsh-loaded-' + config.alias + '.json'), JSON.stringify({
    host: process.pid, loaded: Date.now(), attachedAtLoad: pending.size,
  }), { mode: 0o600 })
}
