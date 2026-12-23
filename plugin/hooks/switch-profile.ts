import type { EngineInterface, ProcessRunResult, Register } from 'claude-code'
import { ask, failure, herdr, makeCli, message, parse, type Cli } from './cli'
import { armRotation, registerRotation, startRotation } from './rotation'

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
  retryable?: boolean
}

export type SwitchOutcome = { ok: boolean; text: string; error?: string; retryable?: boolean }

const switchArgv = (target: string, sid: string, pid: string, cont: boolean, auto: boolean, mode: '--check' | '--checked' | undefined) => ['switch', target, '--session', sid, '--pid', pid, ...(cont ? ['--continue'] : []), ...(auto ? ['--rotation'] : []), ...(mode ? [mode] : []), '--json']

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

async function callSwitch(cli: Cli, argv: string[]): Promise<SwitchResult | string> {
  let r: ProcessRunResult
  try {
    r = await cli(argv, 120_000)
  } catch (err) {
    return `claude-profile switch failed: ${message(err)}`
  }
  const result = parse<SwitchResult>(r)
  if (!result || typeof result.ok !== 'boolean') return failure('switch', r)
  return result.ok || result.error ? result : { ...result, error: `exit ${r.exitCode}` }
}

export async function runSwitch($: EngineInterface, target: string, { auto }: { auto: boolean }): Promise<SwitchOutcome> {
  const refuse = (text: string, retryable = false): SwitchOutcome => ({ ok: false, text, error: text, retryable })
  const dialogOpen = async () => (await $.session.info()).state?.status === 'waiting'
  if (await dialogOpen()) return refuse('Answer the pending dialog first.', true)
  const session = await openSession($)
  if (typeof session === 'string') return refuse(session)
  const { cli, sid, pid } = session

  let cont = auto
  let aborted = ''
  let checked: SwitchResult | undefined
  const warned = (result: SwitchResult, text: string) => {
    const warnings = Array.isArray(result.warnings) ? result.warnings.filter(w => typeof w === 'string' && w) : []
    return warnings.length > 0 ? `${text} Warning: ${warnings.join(' ')}` : text
  }
  const refusedBy = (result: SwitchResult): SwitchOutcome => ({
    ok: false,
    text: warned(result, `${aborted}Cannot switch to ${target}: ${result.error}`),
    error: result.error,
    retryable: result.retryable === true,
  })

  if (await turnRunning($)) {
    const result = await callSwitch(cli, switchArgv(target, sid, pid, cont, auto, '--check'))
    if (typeof result === 'string') return refuse(result)
    if (!result.ok) return refusedBy(result)
    checked = result
    if (!auto) {
      const answer = await ask($, 'A turn is running. Abort it and switch?', [ABORT, CANCEL])
      if (answer !== ABORT) return refuse('Switch cancelled.')
    }
    if (await dialogOpen()) return refuse('Answer the pending dialog first.', true)
    const running = await turnRunning($)
    if (running) {
      try {
        await $.turn.abort({ turnId: running })
        cont = true
        aborted = 'The turn was aborted. '
      } catch {
        const still = await turnRunning($)
        if (still === running) return refuse('Cannot abort the running turn; switch cancelled.')
      }
    }
  }

  const result = await callSwitch(cli, switchArgv(target, sid, pid, cont, auto, checked ? '--checked' : undefined))
  if (typeof result === 'string') return refuse(result)
  if (!result.ok) return refusedBy(result)
  const { subagents } = checked ?? result
  if (subagents > 0) {
    return {
      ok: true,
      text: warned(
        result,
        `Switching ${subagents} sub-agents first; this can take a few minutes. Do not type in this session.`,
      ),
    }
  }
  return {
    ok: true,
    text: warned(result, `Switching from ${result.from} to ${result.target}; this session restarts in a moment.`),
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
    if (e.agentId === undefined) {
      await $.state.set(turn, e.turnId)
      void armRotation($)
    }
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
