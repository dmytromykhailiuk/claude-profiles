import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, writeFileSync, readdirSync, existsSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const DASHBOARD = join(here, '..', 'statusline', 'dashboard.js');
const TRANSCRIPT = join(here, 'fixtures', 'statusline', 'transcript.jsonl');
const strip = (s) => s.replace(/\x1b\]8;;[^\x1b]*\x1b\\/g, '').replace(/\x1b\[[0-9;]*m/g, '');

function sandbox(config) {
  const root = mkdtempSync(join(tmpdir(), 'cp-statusline-'));
  const home = join(root, 'home');
  const state = join(root, 'state');
  const configFile = join(root, 'config.json');
  if (config) writeFileSync(configFile, JSON.stringify(config));
  const env = {
    PATH: process.env.PATH,
    HOME: home,
    XDG_CONFIG_HOME: join(root, 'xdg-config'),
    XDG_STATE_HOME: join(root, 'xdg-state'),
    XDG_DATA_HOME: join(root, 'xdg-data'),
    CLAUDE_PROFILES_CONFIG: configFile,
    CLAUDE_PROFILES_STATE: state,
    COLUMNS: '200',
  };
  return { root, home, state, env };
}

function run(sb, input, extraEnv = {}) {
  return spawnSync(process.execPath, [DASHBOARD], {
    input: typeof input === 'string' ? input : JSON.stringify(input),
    env: { ...sb.env, ...extraEnv },
    encoding: 'utf8',
  });
}

const sample = () => ({
  session_id: 'sess-1',
  transcript_path: TRANSCRIPT,
  model: { display_name: 'Opus' },
  effort: { level: 'high' },
  thinking: { enabled: true },
  rate_limits: {
    five_hour: { used_percentage: 30, resets_at: Math.floor(Date.now() / 1000) + 7200 },
    seven_day: { used_percentage: 70, resets_at: Math.floor(Date.now() / 1000) + 86400 * 3 },
  },
  context_window: {
    context_window_size: 200000,
    used_percentage: 12,
    current_usage: { input_tokens: 20000, cache_creation_input_tokens: 2000, cache_read_input_tokens: 2000 },
  },
  cost: { total_cost_usd: 1.234 },
});

function walk(dir) {
  const out = [];
  if (!existsSync(dir)) return out;
  for (const n of readdirSync(dir)) {
    const p = join(dir, n);
    out.push(p);
    if (statSync(p).isDirectory()) out.push(...walk(p));
  }
  return out;
}

test('renders three lines with no stderr', () => {
  const sb = sandbox({ default_profile: 'personal', profiles: { personal: { color: 'green' } } });
  const r = run(sb, sample());
  assert.equal(r.status, 0);
  assert.equal(r.stderr, '');
  const lines = r.stdout.split('\n');
  assert.equal(lines.length, 3);
  const plain = lines.map(strip);
  assert.match(plain[0], /\[personal\] ◆ Opus · high · thinking/);
  assert.match(plain[0], /5h .* 70% left/);
  assert.match(plain[0], /7d .* 30% left/);
  assert.match(plain[0], /\$1\.23/);
  assert.match(plain[1], /ctx .* 12% 24\.0k\/200k/);
  assert.match(plain[2], /System/);
  assert.match(plain[2], /History/);
});

test('tag name and colour come from the config', () => {
  const sb = sandbox({
    default_profile: 'main',
    base_dir: join(tmpdir(), 'no-such-base'),
    profiles: { main: { config_dir: join(tmpdir(), 'no-such-base'), color: 'blue' } },
  });
  const r = run(sb, sample());
  assert.match(r.stdout, /\x1b\[1m\x1b\[38;2;120;170;255m\[main\]/);

  const other = join(sb.root, 'work-dir');
  const sb2 = sandbox({
    default_profile: 'main',
    base_dir: join(tmpdir(), 'no-such-base'),
    profiles: { main: { config_dir: join(tmpdir(), 'no-such-base'), color: 'blue' }, work: { config_dir: other, color: 'orange' } },
  });
  const r2 = run(sb2, sample(), { CLAUDE_CONFIG_DIR: other });
  assert.match(r2.stdout, /\x1b\[1m\x1b\[38;2;245;150;70m\[work\]/);

  const r3 = run(sb2, sample(), { CLAUDE_CONFIG_DIR: join(sb2.root, '.claude-side') });
  assert.match(strip(r3.stdout), /\[side\]/);
});

test('without a config the tag is default and green', () => {
  const sb = sandbox(null);
  const r = run(sb, sample());
  assert.equal(r.status, 0);
  assert.match(r.stdout, /\x1b\[1m\x1b\[38;2;80;200;120m\[default\]/);
});

test('thresholds come from the config', () => {
  const sb = sandbox({ statusline: { warn_pct: 10, crit_pct: 20 } });
  const r = run(sb, sample());
  assert.match(r.stdout, /\x1b\[38;2;240;85;85m━/);
  const sb2 = sandbox(null);
  const r2 = run(sb2, sample());
  assert.doesNotMatch(r2.stdout.split('\n')[1], /\x1b\[38;2;240;85;85m█?━?/);
});

test('files are written only under the temp state dir', () => {
  const sb = sandbox({ default_profile: 'personal' });
  const r = run(sb, sample());
  assert.equal(r.status, 0);
  const files = walk(sb.state);
  assert.ok(files.some((f) => f.endsWith(join('statusline', 'cache', 'sess-1.json'))));
  assert.ok(files.some((f) => f.endsWith(join('statusline', 'details', 'sess-1', 'overview.html'))));
  assert.match(r.stdout, new RegExp(`file://${sb.state.replace(/[/\\.]/g, '\\$&')}/statusline/details/sess-1/overview\\.html`));
  assert.deepEqual(walk(sb.home), []);
  assert.deepEqual(readdirSync(sb.root).sort(), ['config.json', 'state'].sort());
});

test('garbage stdin still prints a tag and exits 0', () => {
  const sb = sandbox({ default_profile: 'personal', profiles: { personal: { color: 'cyan' } } });
  for (const input of ['not json {{{', '', '[]', 'null', '{"transcript_path": 5, "session_id": {}}']) {
    const r = run(sb, input);
    assert.equal(r.status, 0);
    assert.equal(r.stderr, '');
    assert.match(strip(r.stdout), /\[personal\]/);
  }
});

test('missing transcript does not crash', () => {
  const sb = sandbox(null);
  const d = sample();
  d.transcript_path = join(sb.root, 'missing.jsonl');
  const r = run(sb, d);
  assert.equal(r.status, 0);
  assert.equal(r.stderr, '');
  assert.match(strip(r.stdout), /\[default\]/);
});
