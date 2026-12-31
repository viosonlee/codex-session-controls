// Local Unix socket only. Resolve the SDK from the installed CLI, never the task cwd.
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'
import { readFileSync, realpathSync } from 'node:fs'

const request = JSON.parse(readFileSync(0, 'utf8'))
let client
let outcome = 'unavailable'
try {
  const require = createRequire(realpathSync(request.cli))
  const { createPaseoClient } = await import(pathToFileURL(require.resolve('@getpaseo/client')))
  const WebSocket = require('ws')
  client = createPaseoClient({
    url: 'ws://localhost/ws',
    webSocketFactory: (_, options) => new WebSocket('ws+unix://' + request.socket + ':/ws', options),
    connectTimeoutMs: 2500,
    reconnect: { enabled: false }
  })
  outcome = 'blocked'
  try {
    await client.connect()
  } catch (error) {
    if (['ECONNREFUSED', 'ENOENT', 'ETIMEDOUT'].includes(error.code)) outcome = 'unavailable'
    throw error
  }
  const source = client.agents.ref(request.source)
  await source.refresh()
  const workspace = client.workspaces.ref(request.workspace)
  await workspace.refresh()
  if (source.workspaceId === workspace.id && source.runtimeInfo?.sessionId === request.session &&
      source.runtimeInfo?.provider === 'codex' && source.address.serverId === request.server &&
      realpathSync(workspace.directory) === request.cwd && realpathSync(source.cwd) === request.cwd) {
    if (request.probe) {
      outcome = 'ready'
    } else {
      // The daemon owns both steps once it admits this request. A slow
      // provider can finish creating the agent after the hook exits.
      outcome = 'unknown'
      let promptStarted = false
      const agent = await workspace.agents.create({
        config: {
          provider: 'codex/' + request.model,
          thinkingOptionId: request.effort || undefined,
          modeId: request.mode || undefined
        },
        idempotencyKey: request.key,
        agentId: request.key,
        ...(request.prompt ? { prompt: request.prompt, clientMessageId: request.key } : {}),
        onEvent(event) {
          if (event.phase === 'prompt_started' && event.agentId === request.key &&
              event.workspaceId === workspace.id) promptStarted = true
        },
        env: request.depth ? { CODEX_SESSION_CONTROLS_LAUNCH_DEPTH: String(request.depth) } : undefined,
        title: request.handoff ? 'Codex · 交接续办' : 'Codex · 新会话'
      })
      if (agent.id === request.key && agent.workspaceId === workspace.id) {
        // Creation can complete even when the initial prompt failed.
        outcome = 'created'
        if (request.prompt) outcome = promptStarted ? 'sent' : 'delivery_unknown'
      }
    }
  }
} catch {
  // Keep error text, environment and prompts out of both logs and hook output.
} finally {
  process.stdout.write(outcome + '\n')
  if (client) await client.close().catch(() => {})
}
