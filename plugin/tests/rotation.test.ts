import { expect, mock, test } from 'claude-code/testing'

const BIN = '/x/bin/claude-profile'
const SID = 'S1'
const RESET = '2026-12-19T15:00:00+00:00'
const RESUME = '2026-12-19T15:01:00+00:00'
const PROMPT_RESUME =
  'Usage limits have reset on the work profile. Continue from where you stopped; for a Herdr sub-agent that ended on an API error, run herdr-agent send <id> --prompt continue --wait --close in the background instead of wait.'

type Reply = { exitCode?: number; json: unknown }
type Answer = unknown | ((argv: string[]) => Reply | unknown)

const TWO = [{ name: 'work', default: false }, { name: 'personal', default: true }]
const THREE = [...TWO, { name: 'spare', default: false }]

const bindings = (bound: boolean) => ({
  ok: true,
  bound,
  profiles: bound ? ['work', 'personal'] : [],
  resume_at: null,
  wait_target: null,
  last_target: null,
  poll_seconds: 15,
  warnings: [],
})

const next = (action: string, extra: Record<string, unknown> = {}) => ({
  ok: true,
  action,
  reason: 'test',
  current: 'work',
  candidates: [],
  target: null,
  resume_at: null,
  ...extra,
})

const switched = (target: string) => ({ ok: true, target, from: 'work', transport: 'supervisor', subagents: 0 })
const refused = (error: string): Reply => ({ exitCode: 3, json: { ok: false, error } })

function world(on: any, answers: Record<string, Answer>, opts: { agent?: string; status?: string } = {}) {
  const calls: string[][] = []
  const events: string[] = []
  const toasts: string[] = []
  const logs: string[] = []
  const asked: any[] = []
  const aborted: string[] = []
  const prompts: string[] = []
  let status = opts.status ?? 'idle'

  mock.env(on, opts.agent ? { HERDR_AGENT_ID: opts.agent, HERDR_ROOT_SESSION_ID: 'ROOT' } : {})
  on('process.hookEnv', () => ({
    value: { CLAUDE_PID: '42', CLAUDE_CODE_SESSION_ID: SID, CLAUDE_PLUGIN_ROOT: '/x/plugin' },
  }))
  on('command.register', (_: any, e: any) => ({ value: { name: e.name } }))
  on('session.info', () => ({ value: { state: { status } } }))
  on('ui.log', (_: any, e: any) => {
    logs.push(e.text)
    return { value: undefined }
  })
  on('ui.toast', (_: any, e: any) => {
    toasts.push(e.text)
    return { value: undefined }
  })
  on('session.start', (_: any, e: any) => ({ cwd: e.cwd }))
  on('session.measure', (_: any, e: any) => ({ changed: e.changed }))
  on('classic.StopFailure', () => ({}))
  on('turn.start', (_: any, e: any) => ({ turnId: e.turnId }))
  on('turn.abort', (_: any, e: any) => {
    aborted.push(e.turnId)
    events.push(`abort ${e.turnId}`)
    return { value: undefined }
  })
  on('prompt.submit', (_: any, e: any) => {
    prompts.push(e.text)
    events.push('prompt.submit')
    return { text: e.text }
  })
  on('tool.call', (_: any, e: any) => {
    asked.push(e)
    const qs = e.questions ?? e.input?.questions ?? []
    const label = typeof answers['?'] === 'string' ? (answers['?'] as string) : ''
    return { result: { questions: qs, answers: qs[0] ? { [qs[0].question]: label } : {} } }
  })
  on('process.run', (_: any, e: any) => {
    expect(e.argv[0]).toBe(BIN)
    const argv: string[] = e.argv.slice(1)
    calls.push(argv)
    events.push(argv.join(' '))
    const [verb = '', noun = ''] = argv
    const keyed = verb === 'switch' ? answers[`switch ${noun}`] ?? answers.switch : answers[`${verb} ${noun}`] ?? answers[verb]
    const raw = typeof keyed === 'function' ? (keyed as (a: string[]) => unknown)(argv) : keyed
    if (raw === undefined) return { value: { exitCode: 2, stdout: '', stderr: `unexpected: ${argv.join(' ')}` } }
    const reply: Reply = raw && typeof raw === 'object' && 'json' in raw ? (raw as Reply) : { json: raw }
    return { value: { exitCode: reply.exitCode ?? 0, stdout: JSON.stringify(reply.json), stderr: '' } }
  })

  return {
    calls,
    events,
    toasts,
    logs,
    asked,
    aborted,
    prompts,
    lines: () => calls.map(c => c.join(' ')),
    setStatus: (s: string) => {
      status = s
    },
  }
}

const start = ($: any) => $.session.start({ source: 'startup', cwd: '/tmp' })

test('a switch tick aborts the running turn without a dialog and switches with --continue', async ($: any, on) => {
  const clock = mock.clock(on)
  const w = world(on, {
    bindings: bindings(true),
    'rotation next': next('switch', { candidates: ['personal'] }),
    list: TWO,
    switch: switched('personal'),
  })
  await start($)
  await $.turn.start({ text: 'work on it', turnId: 'T1' })
  await clock.advance(15_000)
  expect(w.lines()).toContain('switch personal --session S1 --pid 42 --continue --rotation --json')
  expect(w.aborted).toEqual(['T1'])
  expect(w.events.indexOf('abort T1')).toBeLessThan(w.events.indexOf('switch personal --session S1 --pid 42 --continue --rotation --json'))
  expect(w.asked).toHaveLength(0)
  expect(w.toasts.some(t => t.includes('Switching from work to personal'))).toBe(true)
})

test('a refused candidate is reported and the next one is tried, then the loop stops', async ($: any, on) => {
  const clock = mock.clock(on)
  const w = world(on, {
    bindings: bindings(true),
    'rotation next': next('switch', { candidates: ['spare', 'personal', 'third'] }),
    list: THREE,
    'switch spare': refused('folder is not trusted in profile spare'),
    'switch personal': switched('personal'),
    'switch third': switched('third'),
  })
  await start($)
  await clock.advance(15_000)
  expect(w.calls.filter(c => c[0] === 'switch').map(c => c[1])).toEqual(['spare', 'personal'])
  const why = 'Profile rotation could not switch to spare: folder is not trusted in profile spare'
  expect(w.toasts.includes(why) || w.logs.includes(why)).toBe(true)
  expect(w.asked).toHaveLength(0)
})

test('a switch that is already running ends the candidate loop', async ($: any, on) => {
  const clock = mock.clock(on)
  const w = world(on, {
    bindings: bindings(true),
    'rotation next': next('switch', { candidates: ['spare', 'personal'] }),
    list: THREE,
    'switch spare': refused('a switch for session S1 is already running'),
    'switch personal': switched('personal'),
  })
  await start($)
  await clock.advance(15_000)
  expect(w.calls.filter(c => c[0] === 'switch').map(c => c[1])).toEqual(['spare'])
})

test('wait records the resume time once, never switches and toasts once over several ticks', async ($: any, on) => {
  const clock = mock.clock(on)
  let waiting = false
  const w = world(on, {
    bindings: bindings(true),
    'rotation next': () =>
      waiting
        ? next('none', { reason: 'waiting' })
        : next('wait', { target: 'personal', resume_at: RESUME }),
    'rotation wait': () => {
      waiting = true
      return { ok: true }
    },
    list: TWO,
    switch: switched('personal'),
  })
  await start($)
  await clock.advance(15_000)
  await clock.advance(15_000)
  await clock.advance(15_000)
  expect(w.lines().filter(l => l.startsWith('rotation next'))).toHaveLength(3)
  expect(w.lines().filter(l => l.startsWith('rotation wait'))).toEqual([
    `rotation wait --session S1 --target personal --resume-at ${RESUME} --json`,
  ])
  expect(w.calls.some(c => c[0] === 'switch')).toBe(false)
  expect(w.toasts).toHaveLength(1)
})

test('resume submits the resume prompt, then marks the session resumed', async ($: any, on) => {
  const clock = mock.clock(on)
  const w = world(on, {
    bindings: bindings(true),
    'rotation next': next('resume', { target: 'work', resume_at: RESUME }),
    'rotation resumed': { ok: true },
  })
  await start($)
  await clock.advance(15_000)
  await clock.settle()
  expect(w.prompts[0]).toBe(PROMPT_RESUME)
  const submitted = w.events.indexOf('prompt.submit')
  const resumed = w.events.indexOf('rotation resumed --session S1 --json')
  expect(submitted).toBeGreaterThan(-1)
  expect(resumed).toBeGreaterThan(submitted)
  expect(w.calls.some(c => c[0] === 'switch')).toBe(false)
})

test('a tick while a dialog is pending does not ask the CLI for a rotation', async ($: any, on) => {
  const clock = mock.clock(on)
  const w = world(
    on,
    {
      bindings: bindings(true),
      'rotation next': next('switch', { candidates: ['personal'] }),
      list: TWO,
      switch: switched('personal'),
    },
    { status: 'waiting' },
  )
  await start($)
  await clock.advance(15_000)
  await clock.advance(15_000)
  expect(w.lines().some(l => l.startsWith('rotation next'))).toBe(false)
  expect(w.calls.some(c => c[0] === 'switch')).toBe(false)
  w.setStatus('idle')
  await clock.advance(15_000)
  expect(w.lines().filter(l => l.startsWith('rotation next'))).toHaveLength(1)
})

test('a sub-agent reports its limits with --agent and never binds, rotates or switches', async ($: any, on) => {
  const clock = mock.clock(on)
  const w = world(
    on,
    {
      bindings: bindings(true),
      'rotation next': next('switch', { candidates: ['personal'] }),
      'limits report': { ok: true, profile: 'work', blocked: true },
      list: TWO,
      switch: switched('personal'),
    },
    { agent: 'a1' },
  )
  on('session.usage', () => ({
    value: { startedAt: 0, context: { window: 200_000 }, rateLimits: [{ kind: 'five_hour', percentUsed: 100, resetsAt: RESET }] },
  }))
  await start($)
  await $.session.measure({
    context: { window: 200_000 },
    rateLimits: [{ kind: 'five_hour', percentUsed: 100, resetsAt: RESET }],
    changed: ['rateLimits'],
  })
  await $.classic.StopFailure({ error: 'rate_limit' })
  await clock.advance(60_000)
  expect(w.lines()).toEqual([
    `limits report --session S1 --agent a1 --window five_hour=100@${RESET} --json`,
    `limits report --session S1 --agent a1 --window five_hour=100@${RESET} --exhausted --json`,
  ])
  expect(w.calls.some(c => ['switch', 'rotation', 'bind', 'bindings'].includes(c[0] ?? ''))).toBe(false)
})

test('a root session without a binding starts no rotation timer', async ($: any, on) => {
  const clock = mock.clock(on)
  const w = world(on, {
    bindings: bindings(false),
    'rotation next': next('switch', { candidates: ['personal'] }),
    list: TWO,
    switch: switched('personal'),
  })
  await start($)
  await clock.advance(120_000)
  expect(w.lines()).toEqual(['bindings --session S1 --json'])
})

test('/switch-profile personal switches without a picker', async ($: any, on) => {
  const w = world(on, { list: TWO, current: { name: 'work' }, switch: switched('personal') })
  const out = await $.command.run({ command: 'switch-profile', args: 'personal' })
  expect(w.asked).toHaveLength(0)
  expect(w.lines()).toContain('switch personal --session S1 --pid 42 --json')
  expect(out.text).toContain('Switching from work to personal')
})

test('/switch-profile appends the warnings of the switch result to its text', async ($: any, on) => {
  const warning = 'ANTHROPIC_API_KEY is set; it overrides the profile login, so the account may not change'
  const w = world(on, {
    list: TWO,
    current: { name: 'work' },
    switch: { ...switched('personal'), warnings: [warning] },
  })
  const out = await $.command.run({ command: 'switch-profile', args: 'personal' })
  expect(w.lines()).toContain('switch personal --session S1 --pid 42 --json')
  expect(out.text).toContain('Switching from work to personal')
  expect(out.text).toContain(warning)
})

test('/switch-profile keeps the warnings when the switch is refused', async ($: any, on) => {
  const warning = 'CLAUDE_CODE_OAUTH_TOKEN is set; it overrides the profile login, so the account may not change'
  world(on, {
    list: TWO,
    current: { name: 'work' },
    switch: { exitCode: 3, json: { ok: false, error: 'profile personal is not logged in', warnings: [warning] } },
  })
  const out = await $.command.run({ command: 'switch-profile', args: 'personal' })
  expect(out.text).toContain('Cannot switch to personal: profile personal is not logged in')
  expect(out.text).toContain(warning)
})

test('a rotation switch passes --rotation and shows the warnings in its toast', async ($: any, on) => {
  const clock = mock.clock(on)
  const warning = 'ANTHROPIC_AUTH_TOKEN is set; it overrides the profile login, so the account may not change'
  const w = world(on, {
    bindings: bindings(true),
    'rotation next': next('switch', { candidates: ['personal'] }),
    list: TWO,
    switch: { ...switched('personal'), warnings: [warning] },
  })
  await start($)
  await clock.advance(15_000)
  expect(w.lines()).toContain('switch personal --session S1 --pid 42 --continue --rotation --json')
  expect(w.toasts.some(t => t.includes(warning))).toBe(true)
})

test('/switch-profile nope lists the profiles and does not switch', async ($: any, on) => {
  const w = world(on, { list: TWO, current: { name: 'work' }, switch: switched('personal') })
  const out = await $.command.run({ command: 'switch-profile', args: 'nope' })
  expect(out.text).toBe('Unknown profile nope. Profiles: work, personal.')
  expect(w.calls.some(c => c[0] === 'switch')).toBe(false)
  expect(w.asked).toHaveLength(0)
})

test('/bind-profiles with two profiles binds both without a picker', async ($: any, on) => {
  const w = world(on, {
    list: TWO,
    current: { name: 'work' },
    bind: { ok: true, session_id: SID, profiles: ['work', 'personal'], warnings: [] },
    bindings: bindings(true),
  })
  const out = await $.command.run({ command: 'bind-profiles', args: '' })
  expect(w.asked).toHaveLength(0)
  expect(w.lines()).toContain('bind --session S1 --pid 42 work personal --json')
  expect(out.text).toContain('rotates through work → personal')
})

test('/bind-profiles with three profiles asks a multi-select of the other profiles', async ($: any, on) => {
  const w = world(on, {
    list: THREE,
    current: { name: 'work' },
    bind: { ok: true, session_id: SID, profiles: ['work', 'personal', 'spare'], warnings: ['w1'] },
    bindings: bindings(true),
    '?': 'personal, spare',
  })
  const out = await $.command.run({ command: 'bind-profiles', args: '' })
  expect(w.asked).toHaveLength(1)
  const question = (w.asked[0].questions ?? w.asked[0].input?.questions)[0]
  expect(question.multiSelect).toBe(true)
  expect(question.options.map((o: any) => o.label)).toEqual(['personal', 'spare'])
  expect(w.lines()).toContain('bind --session S1 --pid 42 work personal spare --json')
  expect(out.text).toContain('Warning: w1')
})

test('a sub-agent refuses /bind-profiles and /switch-profile', async ($: any, on) => {
  const w = world(
    on,
    {
      list: TWO,
      current: { name: 'work' },
      bind: { ok: true, session_id: SID, profiles: ['work', 'personal'], warnings: [] },
      bindings: bindings(true),
      switch: switched('personal'),
    },
    { agent: 'a1' },
  )
  const bound = await $.command.run({ command: 'bind-profiles', args: 'work personal' })
  const moved = await $.command.run({ command: 'switch-profile', args: 'personal' })
  expect(bound.text).toContain('Run /bind-profiles in the root session')
  expect(moved.text).toContain('Run /switch-profile in the root session')
  expect(w.calls).toHaveLength(0)
  expect(w.asked).toHaveLength(0)
})

test('after every candidate is refused, no auto switch runs for 5 minutes, then it retries', async ($: any, on) => {
  const clock = mock.clock(on)
  const w = world(on, {
    bindings: bindings(true),
    'rotation next': next('switch', { candidates: ['spare', 'personal'] }),
    list: THREE,
    'switch spare': refused('folder is not trusted in profile spare'),
    'switch personal': refused('no transport for this session'),
  })
  await start($)
  await $.turn.start({ text: 'work on it', turnId: 'T1' })
  await clock.advance(15_000)
  const switches = () => w.calls.filter(c => c[0] === 'switch').map(c => c[1])
  expect(switches()).toEqual(['spare', 'personal'])
  expect(w.aborted.length).toBeGreaterThan(0)
  const aborts = w.aborted.length
  const toasts = w.toasts.length
  await $.turn.start({ text: 'go on', turnId: 'T2' })
  for (let i = 0; i < 19; i++) await clock.advance(15_000)
  expect(w.lines().filter(l => l.startsWith('rotation next')).length).toBeGreaterThan(10)
  expect(switches()).toEqual(['spare', 'personal'])
  expect(w.aborted).toHaveLength(aborts)
  expect(w.toasts).toHaveLength(toasts)
  await clock.advance(15_000)
  expect(switches()).toEqual(['spare', 'personal', 'spare', 'personal'])
})

test('a refused candidate set backs off, but a different candidate set is tried at once', async ($: any, on) => {
  const clock = mock.clock(on)
  let candidates = ['spare']
  const w = world(on, {
    bindings: bindings(true),
    'rotation next': () => next('switch', { candidates }),
    list: THREE,
    'switch spare': refused('folder is not trusted in profile spare'),
    'switch personal': switched('personal'),
  })
  await start($)
  await clock.advance(15_000)
  await clock.advance(15_000)
  const switches = () => w.calls.filter(c => c[0] === 'switch').map(c => c[1])
  expect(switches()).toEqual(['spare'])
  candidates = ['personal', 'spare']
  await clock.advance(15_000)
  expect(switches()).toEqual(['spare', 'personal'])
})

test('the same refused candidates under a different current are tried at once', async ($: any, on) => {
  const clock = mock.clock(on)
  let current = 'work'
  const w = world(on, {
    bindings: bindings(true),
    'rotation next': () => next('switch', { current, candidates: ['spare'] }),
    list: THREE,
    'switch spare': refused('folder is not trusted in profile spare'),
  })
  await start($)
  await clock.advance(15_000)
  await clock.advance(15_000)
  const switches = () => w.calls.filter(c => c[0] === 'switch').map(c => c[1])
  expect(switches()).toEqual(['spare'])
  current = 'personal'
  await clock.advance(15_000)
  expect(switches()).toEqual(['spare', 'spare'])
})

test('a success after a refusal clears the backoff, so the refused set is retried within 5 minutes', async ($: any, on) => {
  const clock = mock.clock(on)
  let candidates = ['spare']
  const w = world(on, {
    bindings: bindings(true),
    'rotation next': () => next('switch', { candidates }),
    list: THREE,
    'switch spare': refused('folder is not trusted in profile spare'),
    'switch personal': switched('personal'),
  })
  await start($)
  await clock.advance(15_000)
  const switches = () => w.calls.filter(c => c[0] === 'switch').map(c => c[1])
  expect(switches()).toEqual(['spare'])
  candidates = ['personal']
  await clock.advance(15_000)
  expect(switches()).toEqual(['spare', 'personal'])
  candidates = ['spare']
  await clock.advance(15_000)
  expect(switches()).toEqual(['spare', 'personal', 'spare'])
})
