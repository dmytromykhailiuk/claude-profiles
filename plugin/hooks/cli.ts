import type { AskOptions, EngineInterface, ProcessRunResult } from 'claude-code'

export type Cli = (args: string[], timeoutMs?: number) => Promise<ProcessRunResult>

export type Herdr = { agentId?: string; rootSessionId?: string }

function binOf(env: Record<string, string>): string | undefined {
  const root = env.CLAUDE_PLUGIN_ROOT
  if (!root) return undefined
  return root.replace(/\/+$/, '').replace(/\/[^/]+$/, '') + '/bin/claude-profile'
}

export async function makeCli(
  $: EngineInterface,
  env: Record<string, string>,
  probe: string[] = ['list', '--json'],
): Promise<{ cli: Cli; listed: ProcessRunResult }> {
  const bound = (bin: string): Cli => (args, timeoutMs = 30_000) => $.process.run([bin, ...args], { env, timeoutMs })
  const own = binOf(env)
  if (own) {
    try {
      const cli = bound(own)
      return { cli, listed: await cli(probe) }
    } catch {}
  }
  const cli = bound('claude-profile')
  return { cli, listed: await cli(probe) }
}

export function parse<T>(r: ProcessRunResult): T | undefined {
  try {
    return JSON.parse(r.stdout) as T
  } catch {
    return undefined
  }
}

export function failure(what: string, r: ProcessRunResult): string {
  const refused = parse<{ error?: unknown }>(r)
  if (refused && typeof refused.error === 'string' && refused.error) return `claude-profile ${what}: ${refused.error}`
  const detail = (r.stderr || r.stdout).trim().split('\n').pop() || `exit ${r.exitCode}`
  return `claude-profile ${what} failed: ${detail}`
}

export async function ask(
  $: EngineInterface,
  question: string,
  options: readonly string[] | AskOptions,
): Promise<string | undefined> {
  try {
    return await $.ui.ask(question, options)
  } catch {
    return undefined
  }
}

export async function herdr($: EngineInterface): Promise<Herdr> {
  const [agentId, rootSessionId] = await Promise.all([$.env.get('HERDR_AGENT_ID'), $.env.get('HERDR_ROOT_SESSION_ID')])
  return { agentId: agentId || undefined, rootSessionId: rootSessionId || undefined }
}

export function message(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}
