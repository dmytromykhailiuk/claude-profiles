import type { EngineInterface, On, ProcessRunResult, SessionRateLimit, Timer } from 'claude-code'
import { ask, failure, herdr, makeCli, message, parse } from './cli'
import { listProfiles, openSession, runSwitch, turnRunning, type Session } from './switch-profile'

type BindReply = { ok: boolean; session_id: string; profiles: string[]; warnings: string[] }
type UnbindReply = { ok: boolean; session_id: string }
type BindingsReply = {
  ok: boolean
  bound: boolean
  profiles: string[]
  resume_at: string | null
  wait_target: string | null
  last_target: string | null
  poll_seconds: number
  warnings: string[]
}
type LimitsReportReply = { ok: boolean; profile: string | null; blocked: boolean }
type RotationNextReply = {
  ok: boolean
  action: 'none' | 'switch' | 'wait' | 'resume'
  reason: string
  current: string | null
  candidates: string[]
  target: string | null
  resume_at: string | null
}
type OkReply = { ok: boolean }

export const PROMPT_RESUME =
  'Usage limits have reset on the {profile} profile. Continue from where you stopped; for a Herdr sub-agent that ended on an API error, run herdr-agent send <id> --prompt continue --wait --close in the background instead of wait.'

const bindArgv = (sid: string, pid: string, names: string[]) => ['bind', '--session', sid, '--pid', pid, ...names, '--json']
const unbindArgv = (sid: string) => ['unbind', '--session', sid, '--json']
const bindingsArgv = (sid: string) => ['bindings', '--session', sid, '--json']
const reportArgv = (sid: string, agentId: string | undefined, windows: string[], exhausted: boolean) => ['limits', 'report', '--session', sid, ...(agentId ? ['--agent', agentId] : []), ...windows.flatMap(w => ['--window', w]), ...(exhausted ? ['--exhausted'] : []), '--json']
const nextArgv = (sid: string) => ['rotation', 'next', '--session', sid, '--json']
const waitArgv = (sid: string, target: string, resumeAt: string) => ['rotation', 'wait', '--session', sid, '--target', target, '--resume-at', resumeAt, '--json']
const resumedArgv = (sid: string) => ['rotation', 'resumed', '--session', sid, '--json']

const WINDOWS = ['five_hour', 'seven_day']
const LOCK_HOLDER = /\s*\(pid \d+\)/g
const BACKOFF_MS = 60_000

type Refusals = {
  sid: string
  last: Map<string, { why: string; at: number }>
  all?: { key: string; at: number }
}

let ticker: Timer | undefined
let ticking = false
let armedSid: string | undefined
let arming = 0
let refusals: Refusals = { sid: '', last: new Map() }

function resetRefusals(sid: string): void {
  refusals = { sid, last: new Map() }
}

function refusalsOf(sid: string): Refusals {
  if (refusals.sid !== sid) resetRefusals(sid)
  return refusals
}

function stopTicker(): void {
  ticker?.cancel()
  ticker = undefined
}

function startTicker($: EngineInterface, seconds: number): void {
  stopTicker()
  const period = Number.isFinite(seconds) && seconds >= 1 ? Math.round(seconds * 1000) : 15_000
  ticker = $.clock.every(period, () => void tick($))
}

function lines(items: unknown): string[] {
  return Array.isArray(items) ? items.filter((w): w is string => typeof w === 'string' && w.length > 0) : []
}

function when(iso: string): string {
  const at = new Date(iso)
  return Number.isNaN(at.getTime()) ? iso : at.toLocaleString()
}

function windowArg(limit: SessionRateLimit): string {
  return `${limit.kind}=${limit.percentUsed}${limit.resetsAt ? `@${limit.resetsAt}` : ''}`
}

async function arm($: EngineInterface, sid: string, call: () => Promise<ProcessRunResult>): Promise<string[]> {
  const mine = ++arming
  armedSid = undefined
  const r = await call()
  if (mine !== arming) return []
  const bindingsOut = r.exitCode === 0 ? parse<BindingsReply>(r) : undefined
  if (bindingsOut?.ok === true) armedSid = sid
  else $.ui.log(failure('bindings', r), { to: 'debug' })
  if (bindingsOut?.ok !== true || bindingsOut.bound !== true) {
    stopTicker()
    return []
  }
  startTicker($, bindingsOut.poll_seconds)
  return lines(bindingsOut.warnings)
}

async function sessionId($: EngineInterface): Promise<{ env: Record<string, string>; sid?: string }> {
  const env = await $.process.hookEnv()
  return { env, sid: env.CLAUDE_CODE_SESSION_ID || undefined }
}

async function report($: EngineInterface, limits: SessionRateLimit[], exhausted: boolean): Promise<void> {
  const windows = limits.filter(w => WINDOWS.includes(w.kind) && Number.isFinite(w.percentUsed)).map(windowArg)
  if (windows.length === 0 && !exhausted) return
  const { agentId } = await herdr($)
  const { env, sid } = await sessionId($)
  if (!sid) return
  const { listed } = await makeCli($, env, reportArgv(sid, agentId, windows, exhausted))
  const reportOut = listed.exitCode === 0 ? parse<LimitsReportReply>(listed) : undefined
  if (reportOut?.ok !== true) {
    $.ui.log(failure('limits report', listed), { to: 'debug' })
    return
  }
  if (!agentId && ticker && reportOut.blocked === true) await tick($)
}

async function trySwitch($: EngineInterface, known: Refusals, candidates: string[]): Promise<'switched' | 'stopped' | 'refused'> {
  for (const candidate of candidates) {
    const outcome = await runSwitch($, candidate, { auto: true })
    if (outcome.ok) {
      $.ui.toast(`Usage limits reached. ${outcome.text}`, { timeoutMs: 10_000 })
      return 'switched'
    }
    const why = outcome.error || outcome.text
    const before = known.last.get(candidate)?.why
    known.last.set(candidate, { why, at: await $.clock.now() })
    if (before?.replace(LOCK_HOLDER, '') !== why.replace(LOCK_HOLDER, '')) {
      const text = `Profile rotation could not switch to ${candidate}: ${why}`
      $.ui.toast(text, { timeoutMs: 10_000 })
      $.ui.log(text)
    }
    if (outcome.retryable) return 'stopped'
  }
  return candidates.length > 0 ? 'refused' : 'stopped'
}

async function autoSwitch(
  $: EngineInterface,
  sid: string,
  current: string | null,
  candidates: string[],
): Promise<void> {
  const known = refusalsOf(sid)
  const key = JSON.stringify([current, [...candidates].sort()])
  if (known.all?.key === key && (await $.clock.now()) - known.all.at < BACKOFF_MS) return
  known.all = undefined
  const outcome = await trySwitch($, known, candidates)
  if (outcome === 'switched') resetRefusals(sid)
  if (outcome === 'refused') known.all = { key, at: await $.clock.now() }
}

async function tick($: EngineInterface): Promise<void> {
  if (ticking) return
  ticking = true
  try {
    await rotate($)
  } catch (err) {
    $.ui.log(`profile rotation failed: ${message(err)}`, { to: 'debug' })
  } finally {
    ticking = false
  }
}

async function rotate($: EngineInterface): Promise<void> {
  if ((await herdr($)).agentId) {
    stopTicker()
    return
  }
  const info = await $.session.info()
  if (info.state?.status === 'waiting') return
  const { env, sid } = await sessionId($)
  if (!sid) return
  const { cli, listed } = await makeCli($, env, nextArgv(sid))
  const nextOut = listed.exitCode === 0 ? parse<RotationNextReply>(listed) : undefined
  if (nextOut?.ok !== true) {
    $.ui.log(failure('rotation next', listed), { to: 'debug' })
    return
  }

  if (nextOut.action === 'none') {
    if (nextOut.reason === 'unbound') stopTicker()
    if (nextOut.reason === 'ok') resetRefusals(sid)
    return
  }

  if (nextOut.action === 'switch') {
    await autoSwitch($, sid, nextOut.current, lines(nextOut.candidates))
    return
  }

  resetRefusals(sid)

  if (nextOut.action === 'wait') {
    const target = nextOut.target
    const resumeAt = nextOut.resume_at
    if (!target || !resumeAt) return
    const r = await cli(waitArgv(sid, target, resumeAt))
    const ackOut = r.exitCode === 0 ? parse<OkReply>(r) : undefined
    if (ackOut?.ok !== true) {
      $.ui.log(failure('rotation wait', r), { to: 'debug' })
      return
    }
    $.ui.toast(`Every bound profile is out of usage; this session goes on with ${target} at ${when(resumeAt)}.`, {
      timeoutMs: 15_000,
    })
    return
  }

  if (nextOut.action === 'resume') {
    if (await turnRunning($)) return
    const profile = nextOut.target || nextOut.current || 'current'
    await $.prompt.submit({ text: PROMPT_RESUME.replace('{profile}', profile) })
    const r = await cli(resumedArgv(sid))
    const ackOut = r.exitCode === 0 ? parse<OkReply>(r) : undefined
    if (ackOut?.ok !== true) $.ui.log(failure('rotation resumed', r), { to: 'debug' })
  }
}

async function pickProfiles($: EngineInterface, session: Session): Promise<string[] | string> {
  const listing = await listProfiles(session)
  if (typeof listing === 'string') return listing
  const all = listing.profiles.map(p => p.name)
  const own = listing.current.name
  const others = all.filter(name => name !== own)
  if (others.length === 0) return 'Profile rotation needs at least two profiles; add one with claude-profile add NAME.'
  if (others.length === 1) return [own, ...others]
  if (others.length > 4) return `Name the profiles to rotate through: /bind-profiles ${all.slice(0, 3).join(' ')} ...`
  const picked = await ask(
    $,
    `Rotate this session from ${own} through which other profiles when its usage limits run out?`,
    { options: others, header: 'Profiles', multiSelect: true },
  )
  const chosen = (picked ?? '').split(',').map(name => name.trim()).filter(name => others.includes(name))
  if (chosen.length === 0) return 'Binding cancelled.'
  return [own, ...chosen]
}

async function bindProfiles($: EngineInterface, args: string): Promise<string> {
  const { agentId, rootSessionId } = await herdr($)
  if (agentId) {
    const root = rootSessionId ? ` (${rootSessionId})` : ''
    return `Run /bind-profiles in the root session${root}; only the root switches profiles.`
  }
  const session = await openSession($)
  if (typeof session === 'string') return session
  const { cli, sid, pid } = session
  const words = args.trim() ? args.trim().split(/\s+/) : []

  if (words.length === 1 && words[0] === 'off') {
    const r = await cli(unbindArgv(sid))
    const unbindOut = r.exitCode === 0 ? parse<UnbindReply>(r) : undefined
    if (unbindOut?.ok !== true) return failure('unbind', r)
    arming++
    stopTicker()
    resetRefusals(sid)
    return `Profile rotation is off for session ${unbindOut.session_id || sid}.`
  }

  if (words.length === 1 && words[0] === 'status') {
    const r = await cli(bindingsArgv(sid))
    const bindingsOut = r.exitCode === 0 ? parse<BindingsReply>(r) : undefined
    if (bindingsOut?.ok !== true) return failure('bindings', r)
    if (bindingsOut.bound !== true) return 'This session is bound to no profiles. Run /bind-profiles to bind it.'
    const status = [`Bound profiles, in rotation order: ${lines(bindingsOut.profiles).join(' → ')}.`]
    if (bindingsOut.last_target) status.push(`Last switch: to ${bindingsOut.last_target}.`)
    if (bindingsOut.wait_target && bindingsOut.resume_at) {
      status.push(`Waiting for usage to reset: goes on with ${bindingsOut.wait_target} at ${when(bindingsOut.resume_at)}.`)
    }
    for (const [profile, { why, at }] of refusalsOf(sid).last) {
      status.push(`Last refusal for ${profile} at ${when(new Date(at).toISOString())}: ${why}`)
    }
    status.push(`Checked every ${bindingsOut.poll_seconds} s.`)
    for (const warning of lines(bindingsOut.warnings)) status.push(`Warning: ${warning}`)
    return status.join('\n')
  }

  const names = words.length > 0 ? words : await pickProfiles($, session)
  if (typeof names === 'string') return names

  const r = await cli(bindArgv(sid, pid, names))
  const bindOut = r.exitCode === 0 ? parse<BindReply>(r) : undefined
  if (bindOut?.ok !== true) return failure('bind', r)
  resetRefusals(sid)
  await arm($, sid, () => cli(bindingsArgv(sid)))
  const text = [
    `Session ${bindOut.session_id || sid} rotates through ${lines(bindOut.profiles).join(' → ')} when usage limits run out.`,
  ]
  for (const warning of lines(bindOut.warnings)) text.push(`Warning: ${warning}`)
  return text.join('\n')
}

export async function armRotation($: EngineInterface): Promise<void> {
  try {
    if ((await herdr($)).agentId) return
    const { sid, env } = await sessionId($)
    if (!sid || sid === armedSid) return
    const warnings = await arm($, sid, async () => (await makeCli($, env, bindingsArgv(sid))).listed)
    for (const warning of warnings) $.ui.log(`Profile rotation: ${warning}`)
  } catch (err) {
    $.ui.log(`profile rotation did not start: ${message(err)}`, { to: 'debug' })
  }
}

export async function startRotation($: EngineInterface): Promise<void> {
  await $.command.register({
    name: 'bind-profiles',
    description: 'Bind profiles to this session and switch between them when usage limits run out',
    argumentHint: '[NAME...|off|status]',
    immediate: true,
    isTerminalOnly: true,
  })
  await armRotation($)
}

export function registerRotation(on: On): void {
  on('session.measure', async ($, e, next) => {
    if (e.changed.includes('rateLimits')) {
      try {
        await report($, e.rateLimits, false)
      } catch (err) {
        $.ui.log(`claude-profile limits report failed: ${message(err)}`, { to: 'debug' })
      }
    }
    return next(e)
  })

  on('classic.StopFailure', async ($, e, next) => {
    if (e.error === 'rate_limit') {
      try {
        await report($, (await $.session.usage()).rateLimits, true)
      } catch (err) {
        $.ui.log(`claude-profile limits report failed: ${message(err)}`, { to: 'debug' })
      }
    }
    return next(e)
  })

  on('command.run', { command: 'bind-profiles' }, async ($, e) => ({
    text: await bindProfiles($, e.args),
    isTextDisplayOnly: true,
  }))
}
