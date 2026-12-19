import type { EngineInterface, ProcessRunResult, Register } from 'claude-code'

type Profile = { name: string; default: boolean }
type Current = { name: string }
type SwitchResult = {
  ok: boolean
  target: string
  from: string
  transport: 'supervisor' | 'herdr-pane'
  subagents: number
  error?: string
}

const turn = { plugin: 'switch-profile', key: 'turn' } as const
const CANCEL = 'Cancel'
const ABORT = 'Abort and switch'

type Cli = (args: string[], timeoutMs?: number) => Promise<ProcessRunResult>

function binOf(env: Record<string, string>): string | undefined {
  const root = env.CLAUDE_PLUGIN_ROOT
  if (!root) return undefined
  return root.replace(/\/+$/, '').replace(/\/[^/]+$/, '') + '/bin/claude-profile'
}

async function makeCli($: EngineInterface, env: Record<string, string>): Promise<{ cli: Cli; listed: ProcessRunResult }> {
  const bound = (bin: string): Cli => (args, timeoutMs = 30_000) => $.process.run([bin, ...args], { env, timeoutMs })
  const own = binOf(env)
  if (own) {
    try {
      const cli = bound(own)
      return { cli, listed: await cli(['list', '--json']) }
    } catch {}
  }
  const cli = bound('claude-profile')
  return { cli, listed: await cli(['list', '--json']) }
}

function parse<T>(r: ProcessRunResult): T | undefined {
  try {
    return JSON.parse(r.stdout) as T
  } catch {
    return undefined
  }
}

function failure(what: string, r: ProcessRunResult): string {
  const detail = (r.stderr || r.stdout).trim().split('\n').pop() || `exit ${r.exitCode}`
  return `claude-profile ${what} failed: ${detail}`
}

async function ask($: EngineInterface, question: string, options: string[]): Promise<string | undefined> {
  try {
    return await $.ui.ask(question, options)
  } catch {
    return undefined
  }
}

async function switchProfile($: EngineInterface): Promise<string> {
  const agentId = await $.env.get('HERDR_AGENT_ID')
  if (agentId) return 'Run /switch-profile in the root session; it switches the whole agent tree.'

  const env = await $.process.hookEnv()
  const pid = env.CLAUDE_PID
  if (!pid || !/^\d+$/.test(pid)) return 'Cannot find the Claude process id.'
  const sid = env.CLAUDE_CODE_SESSION_ID
  if (!sid) return 'Cannot find the session id.'

  const info = await $.session.info()
  if (info.state?.status === 'waiting') return 'Answer the pending dialog first.'

  let cli: Cli
  let listed: ProcessRunResult
  try {
    ;({ cli, listed } = await makeCli($, env))
  } catch (err) {
    return `Cannot run claude-profile: ${err instanceof Error ? err.message : String(err)}`
  }
  const profiles = listed.exitCode === 0 ? parse<Profile[]>(listed) : undefined
  if (!Array.isArray(profiles)) return failure('list', listed)
  const shown = await cli(['current', '--json'])
  const current = shown.exitCode === 0 ? parse<Current>(shown) : undefined
  if (!current || typeof current.name !== 'string') return failure('current', shown)

  const others = profiles.map(p => p.name).filter(name => name !== current.name).slice(0, 3)
  if (others.length === 0) return `No other profile to switch to; this session runs on ${current.name}.`

  const target = await ask(
    $,
    `Switch this session from ${current.name} to which profile? It restarts on the new account; ` +
      'built-in Agent-tool sub-agents, background Bash commands and workflows of this session are lost.',
    [...others, CANCEL],
  )
  if (target === undefined || !others.includes(target)) return 'Switch cancelled.'

  let cont = false
  const running = (await $.state.get(turn)).value
  if (running) {
    const answer = await ask($, 'A turn is running. Abort it and switch?', [ABORT, CANCEL])
    if (answer !== ABORT) return 'Switch cancelled.'
    try {
      await $.turn.abort({ turnId: running })
      cont = true
    } catch {
      const still = (await $.state.get(turn)).value
      if (still === running) return 'Cannot abort the running turn; switch cancelled.'
    }
  }

  const argv = ['switch', target, '--session', sid, '--pid', pid, ...(cont ? ['--continue'] : []), '--json']
  let r: ProcessRunResult
  try {
    r = await cli(argv, 120_000)
  } catch (err) {
    return `claude-profile switch failed: ${err instanceof Error ? err.message : String(err)}`
  }
  const result = parse<SwitchResult>(r)
  if (!result || typeof result.ok !== 'boolean') return failure('switch', r)
  const aborted = cont ? 'The turn was aborted. ' : ''
  if (!result.ok) return `${aborted}Cannot switch to ${target}: ${result.error || `exit ${r.exitCode}`}`
  if (result.subagents > 0) {
    return `Switching ${result.subagents} sub-agents first; this can take a few minutes. Do not type in this session.`
  }
  return `Switching from ${result.from} to ${result.target}; this session restarts in a moment.`
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'switch-profile',
      description: 'Switch this session and its Herdr sub-agents to another Claude profile',
      immediate: true,
      isTerminalOnly: true,
    })
    return next(e)
  })

  on('turn.start', async ($, e, next) => {
    if (e.agentId === undefined) await $.state.set(turn, e.turnId)
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    if (e.agentId === undefined) {
      const { value } = await $.state.get(turn)
      if (value === e.turnId) await $.state.set(turn, '')
    }
    return next(e)
  })

  on('command.run', { command: 'switch-profile' }, async $ => ({
    text: await switchProfile($),
    isTextDisplayOnly: true,
  }))
}
