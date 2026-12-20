import type { EngineInterface, ProcessRunResult, Register } from 'claude-code'
import { ask, failure, herdr, makeCli, message, parse, type Cli } from './cli'
import { registerRotation, startRotation } from './rotation'

type Profile = { name: string; default: boolean }
type Current = { name: string }
type SwitchResult = {
  ok: boolean
  target: string
  from: string
  transport: 'supervisor' | 'herdr-pane'
  subagents: number
  warnings?: string[]
  error?: string
}

export type SwitchOutcome = { ok: boolean; text: string; error?: string }

const turn = { plugin: 'switch-profile', key: 'turn' } as const
const CANCEL = 'Cancel'
const ABORT = 'Abort and switch'

export type Session = { cli: Cli; listed: ProcessRunResult; sid: string; pid: string }

export async function openSession($: EngineInterface, probe?: string[]): Promise<Session | string> {
  const env = await $.process.hookEnv()
  const pid = env.CLAUDE_PID
  if (!pid || !/^\d+$/.test(pid)) return 'Cannot find the Claude process id.'
  const sid = env.CLAUDE_CODE_SESSION_ID
  if (!sid) return 'Cannot find the session id.'
  try {
    const { cli, listed } = await makeCli($, env, probe)
    return { cli, listed, sid, pid }
  } catch (err) {
    return `Cannot run claude-profile: ${message(err)}`
  }
}

export async function listProfiles(
  session: Session,
): Promise<{ profiles: Profile[]; current: Current } | string> {
  const { cli, listed } = session
  const profiles = listed.exitCode === 0 ? parse<Profile[]>(listed) : undefined
  if (!Array.isArray(profiles)) return failure('list', listed)
  const shown = await cli(['current', '--json'])
  const current = shown.exitCode === 0 ? parse<Current>(shown) : undefined
  if (!current || typeof current.name !== 'string') return failure('current', shown)
  return { profiles: profiles.filter(p => typeof p.name === 'string'), current }
}

export async function turnRunning($: EngineInterface): Promise<string> {
  return (await $.state.get(turn)).value || ''
}

export async function runSwitch($: EngineInterface, target: string, { auto }: { auto: boolean }): Promise<SwitchOutcome> {
  const refuse = (text: string): SwitchOutcome => ({ ok: false, text, error: text })
  const info = await $.session.info()
  if (info.state?.status === 'waiting') return refuse('Answer the pending dialog first.')
  const session = await openSession($)
  if (typeof session === 'string') return refuse(session)
  const { cli, sid, pid } = session

  let cont = auto
  const running = await turnRunning($)
  if (running) {
    if (!auto) {
      const answer = await ask($, 'A turn is running. Abort it and switch?', [ABORT, CANCEL])
      if (answer !== ABORT) return refuse('Switch cancelled.')
    }
    try {
      await $.turn.abort({ turnId: running })
      cont = true
    } catch {
      const still = await turnRunning($)
      if (still === running) return refuse('Cannot abort the running turn; switch cancelled.')
    }
  }

  const argv = ['switch', target, '--session', sid, '--pid', pid, ...(cont ? ['--continue'] : []), ...(auto ? ['--rotation'] : []), '--json']
  let r: ProcessRunResult
  try {
    r = await cli(argv, 120_000)
  } catch (err) {
    return refuse(`claude-profile switch failed: ${message(err)}`)
  }
  const result = parse<SwitchResult>(r)
  if (!result || typeof result.ok !== 'boolean') return refuse(failure('switch', r))
  const aborted = running && cont ? 'The turn was aborted. ' : ''
  const warnings = Array.isArray(result.warnings) ? result.warnings.filter(w => typeof w === 'string' && w) : []
  const warned = (text: string) => (warnings.length > 0 ? `${text} Warning: ${warnings.join(' ')}` : text)
  if (!result.ok) {
    const error = result.error || `exit ${r.exitCode}`
    return { ok: false, text: warned(`${aborted}Cannot switch to ${target}: ${error}`), error }
  }
  if (result.subagents > 0) {
    return {
      ok: true,
      text: warned(
        `Switching ${result.subagents} sub-agents first; this can take a few minutes. Do not type in this session.`,
      ),
    }
  }
  return {
    ok: true,
    text: warned(`Switching from ${result.from} to ${result.target}; this session restarts in a moment.`),
  }
}

async function switchProfile($: EngineInterface, args: string): Promise<string> {
  const { agentId } = await herdr($)
  if (agentId) return 'Run /switch-profile in the root session; it switches the whole agent tree.'

  const info = await $.session.info()
  if (info.state?.status === 'waiting') return 'Answer the pending dialog first.'

  const session = await openSession($)
  if (typeof session === 'string') return session
  const listing = await listProfiles(session)
  if (typeof listing === 'string') return listing
  const { profiles, current } = listing
  const names = profiles.map(p => p.name)

  const named = args.trim().split(/\s+/)[0] || ''
  let target: string | undefined
  if (named) {
    if (!names.includes(named)) return `Unknown profile ${named}. Profiles: ${names.join(', ') || 'none'}.`
    if (named === current.name) return `This session already runs on ${current.name}.`
    target = named
  } else {
    const others = names.filter(name => name !== current.name).slice(0, 3)
    if (others.length === 0) return `No other profile to switch to; this session runs on ${current.name}.`
    target = await ask(
      $,
      `Switch this session from ${current.name} to which profile? It restarts on the new account; ` +
        'built-in Agent-tool sub-agents, background Bash commands and workflows of this session are lost.',
      [...others, CANCEL],
    )
    if (target === undefined || !others.includes(target)) return 'Switch cancelled.'
  }

  return (await runSwitch($, target, { auto: false })).text
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'switch-profile',
      description: 'Switch this session and its Herdr sub-agents to another Claude profile',
      argumentHint: '[NAME]',
      immediate: true,
      isTerminalOnly: true,
    })
    await startRotation($)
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

  on('command.run', { command: 'switch-profile' }, async ($, e) => ({
    text: await switchProfile($, e.args),
    isTextDisplayOnly: true,
  }))

  registerRotation(on)
}
