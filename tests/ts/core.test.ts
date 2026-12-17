import { expect, test } from 'claude-code/testing'
import { DEFAULTS, toConfig } from '../../hooks/config'
import { createCore } from '../../hooks/core'
import type { Core } from '../../hooks/core'
import type { AgentCall, CodexReading } from '../../hooks/policy'

const BASE = 1794902400000
const MINUTE = 60000
const RESET = BASE + 300 * MINUTE
const SCRIPT = '/plugin/crossfeed.py'
const CWD = "/tmp/it's 检查"
const A = { prompt: 'Implement the parser described in docs/plan.md. '.repeat(4) + 'Check: pytest tests/test_parser.py' }
const B = { prompt: 'Research which vendors support the requested protocol and report with sources. '.repeat(3) }
const C = { prompt: 'Design the API for the billing module. '.repeat(4) }

function agentCall(core: Core, call: AgentCall, cwd: string, now: number): { deny: string } | undefined {
  const route = core.route(call, now)
  return route ? { deny: core.denial(call, cwd, now, core.lastRecord()!) } : undefined
}

function codex(now = BASE): CodexReading {
  return { windows: [{ minutes: 10080, usedPercent: 18, resetsAt: BASE + 5 * 1440 * MINUTE }], limitReached: false, readAt: now }
}

function measure(core: Core, percentUsed: number, now = BASE, resetsAt = RESET): void {
  core.measure({ fiveHour: { percentUsed, resetsAt } }, now)
}

function heavy(core: Core, start = BASE, reset = RESET): void {
  for (let minute = 0; minute <= 20; minute += 5) {
    measure(core, minute, start + minute * MINUTE, reset)
  }
  core.setCodex(codex(start + 20 * MINUTE))
}

function cleanStatus(core: Core, now = BASE): void {
  for (const text of [core.status(now), core.describe(now)]) {
    expect(text.includes('undefined')).toBe(false)
    expect(text.includes('NaN')).toBe(false)
    expect(text.endsWith('\n')).toBe(false)
  }
  expect(core.describe(now).includes('\n')).toBe(true)
}

test('a failed probe keeps the last billing answer and a new answer replaces it', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  const warned = () => core.describe(BASE).includes('CODEX_API_KEY')
  core.setCodex(undefined, 'quota probe exited with code 1', BASE)
  expect(warned()).toBe(false)
  core.setCodex(codex(), undefined, BASE, true)
  core.setCodex(undefined, 'quota probe exited with code 1', BASE)
  expect(warned()).toBe(true)
  core.setCodex(codex(), undefined, BASE, false)
  expect(warned()).toBe(false)
})

test('billing notice comes first, once per conversation, even without quota', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  const warning = 'crossfeed: CODEX_API_KEY is set. Codex jobs may be billed to that API key instead of the ChatGPT plan whose quota crossfeed shows. Tell the user before the first hand-off in this conversation.'
  const line = core.status(BASE)
  core.setCodex(undefined, undefined, BASE, true)
  expect(core.status(BASE)).toBe(line)
  expect(core.describe(BASE).split('\n').filter(s => s.includes('CODEX_API_KEY')).length).toBe(1)
  measure(core, 95)
  const first = core.userPrompt(BASE)
  expect(first.length).toBe(2)
  expect(first[0]?.text).toBe(warning)
  core.setCodex(codex(), undefined, BASE, true)
  expect(core.takeNotices(BASE)).toEqual([])
  core.newConversation('second')
  expect(core.takeNotices(BASE)).toEqual([{ text: warning }])
  core.setMode('off')
  core.newConversation('third')
  expect(core.userPrompt(BASE)).toEqual([])
})

test('weekly use alone leaves controller pressure at zero', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  core.measure({ sevenDay: { percentUsed: 99 } }, BASE)
  expect(core.status(BASE).endsWith('pressure 0')).toBe(true)
})

test('the breaker replaces an undated cutoff when a later reading establishes a new window', async () => {
  for (const [now, resetsAt] of [[BASE + 60 * MINUTE, RESET + 60 * MINUTE], [RESET + MINUTE, undefined]] as const) {
    const core = createCore(DEFAULTS, SCRIPT)
    core.measure({ fiveHour: { percentUsed: 85 } }, BASE)
    core.measure({ fiveHour: { percentUsed: 5, resetsAt } }, now)
    core.background.registerTask({ id: 'before-crossing' })
    core.measure({ fiveHour: { percentUsed: 85, resetsAt } }, now + MINUTE)
    core.background.registerTask({ id: 'after-crossing' })
    expect(core.beginStops(now + MINUTE).map(stop => stop.task.id)).toEqual(['before-crossing'])
  }
})

test('a reset learned for the same window preserves the breaker cutoff', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  core.background.registerTask({ id: 'before-crossing' })
  core.measure({ fiveHour: { percentUsed: 85 } }, BASE)
  core.background.registerTask({ id: 'after-crossing' })
  measure(core, 85, BASE + MINUTE)
  expect(core.beginStops(BASE + MINUTE).map(stop => stop.task.id)).toEqual(['before-crossing'])
})

test('resuming reuses an undated shed cutoff only in its own window', async () => {
  const original = ['before-old-crossing']
  const renewed = [...original, 'after-old-crossing']
  for (const [now, resetsAt, eligible] of [
    [BASE + 60 * MINUTE, RESET + 60 * MINUTE, renewed],
    [RESET + MINUTE, undefined, renewed],
    [BASE + 60 * MINUTE, RESET, original],
    [BASE + 60 * MINUTE, undefined, original],
  ] as const) {
    const core = createCore(DEFAULTS, SCRIPT, 'first')
    core.background.registerTask({ id: 'before-old-crossing' })
    core.measure({ fiveHour: { percentUsed: 85 } }, BASE)
    core.background.registerTask({ id: 'after-old-crossing' })
    const saved = core.background.snapshot()

    core.newConversation('second')
    core.measure({ fiveHour: { percentUsed: 30, resetsAt } }, now)
    core.newConversation('first', saved)
    core.measure({ fiveHour: { percentUsed: 85, resetsAt } }, now + MINUTE)
    core.background.registerTask({ id: 'after-resumed-crossing' })
    expect(core.beginStops(now + MINUTE).map(stop => stop.task.id)).toEqual(eligible)
  }
})

test('pace delivery survives an off/auto cycle exactly once', async () => {
  for (const registered of [true, false]) {
    const core = createCore(DEFAULTS, SCRIPT)
    if (registered) core.background.registerTask({ id: 'workflow' })
    const warnings = () => core.takeNotices().filter(note => note.text.includes('window will fill before reset'))
    measure(core, 10)
    measure(core, 50, BASE + 10 * MINUTE)
    core.setMode('off')
    measure(core, 50, BASE + 20 * MINUTE)
    expect(warnings()).toEqual([])
    core.setMode('auto')
    measure(core, 80, BASE + 30 * MINUTE)
    const delivered = warnings()
    expect(delivered.length).toBe(1)
    expect(delivered[0]!.text.includes('Please keep a hand-off note')).toBe(registered)
    core.setMode('off')
    measure(core, 80, BASE + 40 * MINUTE)
    core.setMode('auto')
    measure(core, 95, BASE + 50 * MINUTE)
    expect(warnings()).toEqual([])
  }
})

test('a later pace crossing queues hand-off advice for newly registered background work', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  measure(core, 10)
  measure(core, 50, BASE + 10 * MINUTE)
  const first = core.takeNotices()
  expect(first.some(note => note.text.includes('window will fill before reset'))).toBe(true)
  core.background.registerTask({ id: 'workflow' })
  measure(core, 50, BASE + 10 * MINUTE)
  expect(core.takeNotices().some(note => note.text.includes('hand-off note'))).toBe(false)
  measure(core, 50, BASE + 20 * MINUTE)
  measure(core, 80, BASE + 30 * MINUTE)
  expect(core.takeNotices().some(note => note.text.includes('Please keep a hand-off note'))).toBe(true)
  expect(core.takeNotices()).toEqual([])
})

test('status explains the shed threshold, short-window lines and missing or expired readings', async () => {
  const core = createCore({ ...DEFAULTS, shedPercent: 84 }, SCRIPT)
  const line = (now: number) => core.describe(now).split('\n').filter(text => text.startsWith('Claude 5h short window'))
  expect(line(BASE)).toEqual(['Claude 5h short window (shed line 84%): unknown (no 5-hour reading)'])
  core.measure({ fiveHour: { percentUsed: 84 } }, BASE)
  expect(line(BASE)).toEqual(['Claude 5h short window (shed line 84%): short (shed line)'])
  expect(line(BASE + 10 * MINUTE)).toEqual(['Claude 5h short window (shed line 84%): unknown (reading without a reset expired after 10 minutes)'])
  measure(core, 40, BASE + 11 * MINUTE)
  expect(line(BASE + 11 * MINUTE)).toEqual(['Claude 5h short window (shed line 84%): not short'])
  measure(core, 64, BASE + 21 * MINUTE)
  expect(line(BASE + 21 * MINUTE)).toEqual(['Claude 5h short window (shed line 84%): short (pace line)'])
  measure(core, 84, BASE + 31 * MINUTE)
  expect(line(BASE + 31 * MINUTE)).toEqual(['Claude 5h short window (shed line 84%): short (shed and pace lines)'])
  expect(line(RESET)).toEqual(['Claude 5h short window (shed line 84%): unknown (reading expired at reset)'])
})

test('implementation is handed off in a fresh low-usage window with a quoted command', async () => {
  const core = createCore(DEFAULTS, SCRIPT, 'session-1')
  core.setCodex(codex())
  measure(core, 5)
  const deny = agentCall(core, A, CWD, BASE)?.deny ?? ''
  expect(deny.startsWith('crossfeed:')).toBe(true)
  expect(deny.includes('--tier')).toBe(false)
  expect(deny.split('\n')[3]?.includes('--write')).toBe(false)
  expect(deny.includes("--dir '/tmp/it'\\''s 检查'")).toBe(true)
  expect(deny.includes("--session 'session-1'")).toBe(true)
  expect(deny.includes('Claude 5h 5%; Codex weekly 18%.')).toBe(true)
  cleanStatus(core)
})

test('routing requires a Codex reading and an enabled mode', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  expect(agentCall(core, A, CWD, BASE)).toBe(undefined)
  cleanStatus(core)
  core.setCodex(codex())
  expect(agentCall(core, A, CWD, BASE)).not.toBe(undefined)
  core.measure({ sevenDay: { percentUsed: 90 } }, BASE)
  expect(agentCall(core, A, CWD, BASE)).not.toBe(undefined)
  cleanStatus(core)
  core.setCodex(undefined)
  measure(core, 5)
  expect(agentCall(core, A, CWD, BASE)).toBe(undefined)
  core.setCodex(codex())
  core.setMode('off')
  expect(agentCall(core, A, CWD, BASE)).toBe(undefined)
  expect(core.status(BASE)).toBe('crossfeed off')
  cleanStatus(core)
})

test('tier B works at low pressure and uses a read-only command', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  core.setCodex(codex())
  measure(core, 0)
  expect(agentCall(core, B, CWD, BASE)).not.toBe(undefined)
  heavy(core)
  const deny = agentCall(core, B, CWD, BASE + 20 * MINUTE)?.deny ?? ''
  expect(deny.includes('--kind subagent')).toBe(true)
  expect(deny.split('\n')[3]?.includes('--write')).toBe(false)
  expect(deny.includes('on pace for 300%')).toBe(true)
  cleanStatus(core, BASE + 20 * MINUTE)
})

test('tier C, fork, empty briefs and Claude-only tools are never denied', async () => {
  const core = createCore({ ...DEFAULTS, mode: 'auto' }, SCRIPT)
  heavy(core)
  for (const call of [C, { ...A, subagent_type: 'fork' }, { prompt: '\r\n ' }, { ...A, prompt: A.prompt + ' Use AskUserQuestion.' }]) {
    expect(agentCall(core, call, CWD, BASE + 20 * MINUTE)).toBe(undefined)
  }
})

test('core forwards worktree and configured dispatch options', async () => {
  const core = createCore({ ...DEFAULTS, timeoutMinutes: 5 }, SCRIPT)
  core.setCodex(codex())
  measure(core, 5)
  const command = agentCall(core, { ...A, isolation: 'worktree' }, CWD, BASE)?.deny.split('\n')[3] ?? ''
  expect(command.includes('--worktree')).toBe(true)
  expect(command.includes('--effort')).toBe(false)
  expect(command.includes('--model')).toBe(false)
  expect(command.includes('--timeout 5')).toBe(true)
})

test('Codex age, stale readings and exhausted windows control admission', async () => {
  const core = createCore({ ...DEFAULTS, mode: 'auto' }, SCRIPT)
  expect(core.codexAge(BASE)).toBe(Infinity)
  core.setCodex(codex())
  expect(core.codexAge(BASE + MINUTE)).toBe(MINUTE)
  measure(core, 5)
  expect(agentCall(core, A, CWD, BASE + 16 * MINUTE)).toBe(undefined)
  core.setCodex({ ...codex(), limitReached: true })
  expect(agentCall(core, A, CWD, BASE)).toBe(undefined)
  core.setCodex({ ...codex(), windows: [] })
  expect(agentCall(core, A, CWD, BASE)).toBe(undefined)
  core.setCodex(undefined)
  expect(core.codexAge(BASE)).toBe(Infinity)
  cleanStatus(core)
})

test('pressure notices are queued once per window and drained once per prompt', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  heavy(core)
  expect(core.userPrompt().length).toBe(1)
  expect(core.userPrompt()).toEqual([])
  measure(core, 25, BASE + 25 * MINUTE)
  expect(core.userPrompt()).toEqual([])
  const next = BASE + 300 * MINUTE
  heavy(core, next, RESET + 300 * MINUTE)
  const notices = core.userPrompt()
  expect(notices.length).toBe(1)
  expect(notices[0]?.text.includes('pressure 0.3')).toBe(true)
})

test('reserve notices are once per window and reset jitter does not repeat them', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  core.setCodex(codex())
  measure(core, 89)
  expect(core.userPrompt().length).toBe(1)
  measure(core, 90, BASE + MINUTE)
  const notices = core.userPrompt()
  expect(notices.length).toBe(1)
  expect(notices[0]?.text.includes('reserve')).toBe(true)
  measure(core, 97, BASE + 2 * MINUTE, RESET + MINUTE)
  expect(core.userPrompt()).toEqual([])
  measure(core, 95, RESET, RESET + 300 * MINUTE)
  expect(core.userPrompt().length).toBe(1)
  expect(core.status(RESET).endsWith(' · reserve')).toBe(true)
  cleanStatus(core, RESET)
})

test('stretch reminders count only main-loop tools between reminders', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  heavy(core)
  for (let i = 0; i < 12; i++) {
    expect(core.toolCall('Agent')).toBe(undefined)
  }
  for (let i = 1; i < 12; i++) expect(core.toolCall('Bash')).toBe(undefined)
  expect(core.toolCall('Bash')?.text.includes('12 main-loop tool calls')).toBe(true)
  expect(core.toolCall('Bash')).toBe(undefined)
  core.userPrompt()
  for (let i = 1; i < 12; i++) expect(core.toolCall('Bash')).toBe(undefined)
  expect(core.toolCall('Bash')?.text.includes('12 main-loop tool calls')).toBe(true)
})

test('all seven counted tools contribute and low pressure permits a reminder', async () => {
  const core = createCore({ ...DEFAULTS, stretchCalls: 7 }, SCRIPT)
  heavy(core)
  for (const tool of ['Bash', 'Edit', 'Write', 'Read', 'Grep', 'Glob']) {
    expect(core.toolCall(tool)).toBe(undefined)
  }
  expect(core.toolCall('NotebookEdit')?.text.includes('7 main-loop tool calls')).toBe(true)
  const quiet = createCore(DEFAULTS, SCRIPT)
  measure(quiet, 5)
  quiet.setCodex(codex())
  for (let i = 1; i < 12; i++) expect(quiet.toolCall('Bash')).toBe(undefined)
  expect(quiet.toolCall('Bash')?.nudge.reasons).toEqual([])
})

test('off mode suppresses steering notices and reminders and mode changes stay local', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  heavy(core)
  core.setMode('off')
  expect(core.userPrompt()).toEqual([])
  measure(core, 95, BASE + 25 * MINUTE)
  expect(core.userPrompt()).toEqual([])
  for (let i = 0; i < 20; i++) expect(core.toolCall('Bash')).toBe(undefined)
  core.setMode('auto')
  expect(agentCall(core, B, CWD, BASE + 25 * MINUTE)?.deny.includes('--kind subagent')).toBe(true)
  expect(DEFAULTS.mode).toBe('auto')
  expect(createCore(DEFAULTS, SCRIPT).status(BASE)).toBe('crossfeed auto · codex unavailable · waiting for a reading')
})

test('lockouts require rate_limit and at least 95 percent usage', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  expect(core.stopFailure('rate_limit')).toBe(undefined)
  measure(core, 97)
  expect(core.stopFailure('rate_limit')).toEqual({ resetAt: '2026-11-17T13:00:00.000Z' })
  expect(core.stopFailure('overloaded')).toBe(undefined)
  measure(core, 40)
  expect(core.stopFailure('rate_limit')).toBe(undefined)
  core.measure({ fiveHour: { percentUsed: 95 } }, BASE)
  expect(core.stopFailure('rate_limit')).toEqual({ resetAt: 'unknown' })
  cleanStatus(core)
})

test('status reports current readings and selects the longest Codex window', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  core.measure({ fiveHour: { percentUsed: 5, resetsAt: RESET }, sevenDay: { percentUsed: 41 } }, BASE)
  core.setCodex({ ...codex(), windows: [{ minutes: 300, usedPercent: 91 }, ...codex().windows] })
  expect(core.status(BASE)).toBe('crossfeed auto · claude 5h 5% · 7d 41% · codex wk 18% · pressure 0')
  expect(agentCall(core, A, CWD, BASE)).toBe(undefined)
  core.setCodex({ ...codex(), windows: [{ minutes: 300, usedPercent: 10 }] })
  expect(core.status(BASE).includes('codex wk')).toBe(false)
  cleanStatus(core)
})

test('describe explains both tier decisions immediately after the status line', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  expect(core.describe(BASE).split('\n').slice(1, 3)).toEqual([
    'tier B calls: stay on Claude (no Codex reading)',
    'tier C calls: stay on Claude (no Codex reading)',
  ])
  measure(core, 0)
  core.setCodex(codex())
  expect(core.describe(BASE).split('\n').slice(1, 3)).toEqual([
    'tier B calls: handed to Codex', 'tier C calls: stay on Claude (tier C stays on Claude)',
  ])
  heavy(core)
  expect(core.describe(BASE + 20 * MINUTE).split('\n').slice(1, 3)).toEqual([
    'tier B calls: handed to Codex', 'tier C calls: stay on Claude (tier C stays on Claude)',
  ])
  core.setMode('off')
  expect(core.describe(BASE).split('\n').slice(1, 3)).toEqual([
    'tier B calls: stay on Claude (crossfeed is off)', 'tier C calls: stay on Claude (crossfeed is off)',
  ])
})

test('a new window discards queued pressure and reserve notices from the old window', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  measure(core, 97)
  measure(core, 5, RESET, RESET + 300 * MINUTE)
  expect(core.userPrompt()).toEqual([])
  measure(core, 97, RESET + MINUTE, RESET + 300 * MINUTE)
  const notices = core.userPrompt()
  expect(notices.length).toBe(1)
  expect(notices.every(notice => notice.text.includes('97%'))).toBe(true)
})

test('needsCodex only permits eligible non-C calls while routing is enabled', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  expect(core.needsCodex(A)).toBe(true)
  expect(core.needsCodex(B)).toBe(true)
  for (const call of [C, { ...A, subagent_type: 'Explore' }, { ...A, name: 'teammate' }, { prompt: '' }]) {
    expect(core.needsCodex(call)).toBe(false)
  }
  core.setMode('off')
  expect(core.needsCodex(A)).toBe(false)
  core.setMode('auto')
  expect(core.needsCodex(B)).toBe(true)
})

test('route returns the fit reason and denial uses the saved file or a safe fallback', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  core.setCodex(codex())
  measure(core, 5)
  const call = { ...A, prompt: A.prompt + '\r\nCROSSFEED_BRIEF_' + BASE.toString(36) + '\r\n$(touch pwned)' }
  const route = core.route(call, BASE)
  expect(route).toEqual({ tier: 'B', reason: 'not design or front-end work' })
  if (!route) throw new Error('expected handoff')
  const saved = core.denial(call, CWD, BASE, core.lastRecord()!, '/tmp/检查 brief.md')
  expect(saved.includes("--brief-file '/tmp/检查 brief.md'")).toBe(true)
  expect(saved.includes('The brief you just wrote is saved.')).toBe(true)
  expect(saved.includes('<<')).toBe(false)
  const fallback = core.denial(call, CWD, BASE, core.lastRecord()!)
  const delimiter = fallback.split('\n')[5] ?? ''
  expect(delimiter.startsWith('CROSSFEED_BRIEF_' + BASE.toString(36))).toBe(true)
  expect(call.prompt.includes(delimiter)).toBe(false)
  expect(fallback.includes("<<'" + delimiter + "'")).toBe(true)
})

test('describe remembers the last actual decision and preserves policy reasons', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  function last() { return core.describe(BASE).split('\n').find(line => line.startsWith('last subagent call:')) }
  expect(last()).toBe('last subagent call: none yet')
  core.route(A, BASE)
  expect(last()).toBe('last subagent call: stayed on Claude (no Codex reading)')
  measure(core, 5)
  core.route(A, BASE)
  expect(last()).toBe('last subagent call: stayed on Claude (no Codex reading)')
  core.setCodex(codex())
  core.route(A, BASE)
  expect(last()).toBe('last subagent call: handed to Codex (not design or front-end work)')
  core.setMode('off')
  expect(last()).toBe('last subagent call: handed to Codex (not design or front-end work)')
  core.route(A, BASE)
  expect(last()).toBe('last subagent call: stayed on Claude (crossfeed is off)')
  core.setMode('auto')
  core.route({ ...A, subagent_type: 'Explore' }, BASE)
  expect(last()).toBe('last subagent call: stayed on Claude (type Explore keeps its own setup)')
  core.route(C, BASE)
  expect(last()).toBe('last subagent call: stayed on Claude (tier C stays on Claude)')
  core.route(B, BASE)
  expect(last()).toBe('last subagent call: handed to Codex (not design or front-end work)')
  core.setCodex({ ...codex(), windows: [{ minutes: 10080, usedPercent: 84 }] })
  core.route(A, BASE)
  expect(last()).toBe('last subagent call: handed to Codex (not design or front-end work)')
})

const LIMIT_RESET = Date.parse('2026-11-23T22:00:00Z')
function limitCore(percent = 62, main = 'claude-fable-5-2', age = 0, fiveHour: number | undefined = 10) {
  const core = createCore(DEFAULTS, SCRIPT)
  if (fiveHour !== undefined) measure(core, fiveHour)
  core.setCodex(codex())
  core.setMainModel(main, BASE)
  core.setUsage({ readAt: BASE - age, buckets: [{ label: 'Fable', family: 'fable', usedPercent: percent, resetsAt: BASE + 4.5 * 1440 * MINUTE }] }, undefined, BASE)
  return core
}

test('limit notices fire once per family and state, including a later main-model change', async () => {
  const core = limitCore()
  const usage = { readAt: BASE, buckets: [{ label: 'Fable', family: 'fable' as const, usedPercent: 62, resetsAt: LIMIT_RESET }] }
  expect(core.takeNotices().length).toBe(1)
  core.setUsage(usage, undefined, BASE)
  expect(core.takeNotices()).toEqual([])
  core.setUsage({ ...usage, buckets: [{ ...usage.buckets[0]!, usedPercent: 100 }] }, undefined, BASE)
  expect(core.takeNotices()[0]?.text.includes('limit is used up')).toBe(true)
  core.setMainModel('opus', BASE)
  expect(core.takeNotices()).toEqual([])
  const switched = limitCore(62, 'opus')
  expect(switched.takeNotices()).toEqual([])
  switched.setMainModel('fable', BASE)
  expect(switched.takeNotices().length).toBe(1)
  const off = createCore({ ...DEFAULTS, mode: 'off' }, SCRIPT)
  off.setMainModel('fable', BASE)
  off.setUsage(usage, undefined, BASE)
  expect(off.takeNotices()).toEqual([])
})

test('stretch reminder fires on an ahead limit once per stretch without five-hour pressure', async () => {
  const core = limitCore()
  core.takeNotices()
  for (let i = 0; i < 11; i++) expect(core.toolCall('Read')).toBe(undefined)
  expect(core.toolCall('Read')?.text.includes('Fable weekly 62% used')).toBe(true)
  expect(core.toolCall('Read')).toBe(undefined)
  core.userPrompt()
  core.measure({}, BASE)
  for (let i = 0; i < 11; i++) core.toolCall('Read')
  expect(core.toolCall('Read')?.text.includes('Fable weekly 62% used')).toBe(true)
})

test('limit status and description show state, bounded probe problems', async () => {
  const core = limitCore()
  expect(core.status(BASE).includes('fable wk 62% ahead')).toBe(true)
  expect(core.describe(BASE).includes('usage reading age: 0 seconds')).toBe(true)
  core.setCodex(undefined)
  core.setUsage(undefined, 'broken\r\n检查', BASE)
  expect(core.takeNotices()).toEqual([])
  expect(core.usageAge(BASE)).toBe(Infinity)
  expect(core.describe(BASE).includes('usage reading age: never read (broken 检查)')).toBe(true)
})

test('stale limit notices and stretch reminders are not delivered later', async () => {
  const core = limitCore()
  expect(core.takeNotices(BASE + 21 * MINUTE)).toEqual([])
  for (let i = 0; i < 12; i++) expect(core.toolCall('Read', BASE + 21 * MINUTE)).toBe(undefined)
})

test('a dropped full notice can be queued again and is marked only on delivery', async () => {
  const core = limitCore(100)
  const now = BASE + 21 * MINUTE
  expect(core.takeNotices(now)).toEqual([])
  const fresh = { readAt: now, buckets: [{ label: 'Fable', family: 'fable' as const, usedPercent: 100, resetsAt: LIMIT_RESET }] }
  core.setCodex(codex(now))
  core.setUsage(fresh, undefined, now)
  core.setUsage(fresh, undefined, now)
  const notes = core.takeNotices(now)
  expect(notes.length).toBe(1)
  expect(notes[0]?.text.includes('Fable weekly limit is used up')).toBe(true)
  expect(core.takeNotices(now)).toEqual([])
  core.setUsage({ ...fresh, readAt: now + MINUTE }, undefined, now + MINUTE)
  expect(core.takeNotices(now + MINUTE)).toEqual([])
})

test('newConversation resets notices and stretch while retaining readings and pressure', async () => {
  const core = createCore({ ...DEFAULTS, stretchCalls: 2 }, SCRIPT, 'first-session')
  measure(core, 95)
  core.setCodex(codex())
  core.setMainModel('fable', BASE)
  core.setUsage({ readAt: BASE, buckets: [{ label: 'Fable', family: 'fable', usedPercent: 100, resetsAt: LIMIT_RESET }] }, undefined, BASE)
  expect(core.takeNotices(BASE).map(note => note.text.includes('reserve'))).toEqual([true])
  measure(core, 85)
  expect(core.takeNotices(BASE).length).toBe(2)
  core.setCodex(undefined)
  core.route(B, BASE)
  core.setCodex(codex())
  core.toolCall('Read', BASE)
  expect(core.toolCall('Read', BASE)?.text.includes("--session 'first-session'")).toBe(true)
  const status = core.status(BASE)
  core.newConversation('second-session')
  expect(core.status(BASE)).toBe(status)
  expect(core.usageAge(BASE)).toBe(0)
  expect(core.codexAge(BASE)).toBe(0)
  measure(core, 95)
  expect(core.takeNotices(BASE).map(note => note.text.includes('reserve'))).toEqual([true])
  measure(core, 85)
  expect(core.takeNotices(BASE).length).toBe(2)
  expect(core.takeNotices(BASE)).toEqual([])
  expect(core.toolCall('Read', BASE)).toBe(undefined)
  expect(core.toolCall('Read', BASE)?.text.includes("--session 'second-session'")).toBe(true)
  expect(agentCall(core, B, CWD, BASE)?.deny.includes("--session 'second-session'")).toBe(true)
  // Undelivered old pressure/reserve notices must also be discarded.
  core.newConversation(undefined)
  measure(core, 95)
  core.newConversation(undefined)
  core.setMainModel('opus', BASE)
  expect(core.takeNotices(BASE)).toEqual([])
  expect(agentCall(core, B, CWD, BASE)?.deny.includes('--session')).toBe(false)
})

function decisionCore(session = 'session-1') {
  const core = createCore(DEFAULTS, SCRIPT, session)
  core.setCodex(codex())
  measure(core, 5)
  core.setMainModel('claude-opus-5-5', BASE)
  return core
}

const RECORD_BASE = {
  session: 'session-1', mode: 'auto', agent_type: null, model: null, main_model: 'claude-opus-5-5', from_subagent: false,
  description: null, pressure: 0, five_hour: 5, forecast: null, seven_day: null,
  codex_headroom: 1, codex_weekly: 18, codex_age_s: 0, limit: null, brief_file: null,
}

test('a hand-off decision is recorded with its tier, policy reason and readings', async () => {
  const core = decisionCore()
  expect(core.route({ ...A, description: 'Implement parser' }, BASE)?.tier).toBe('B')
  expect(core.lastRecord()).toEqual({
    ...RECORD_BASE, description: 'Implement parser', brief_chars: A.prompt.length, eligible: true,
    tier: 'B', tier_reason: 'not design or front-end work', handed_off: true, reason: 'Codex has headroom',
  })
})

test('tier C and ineligible calls each get their own record', async () => {
  const core = decisionCore()
  core.route(C, BASE + 3000)
  expect(core.lastRecord()).toEqual({ ...RECORD_BASE, codex_age_s: 3, brief_chars: C.prompt.length, eligible: true, tier: 'C', tier_reason: 'design or front-end judgment', handed_off: false, reason: 'tier C stays on Claude' })
  core.route({ ...A, subagent_type: 'Explore', model: 'sonnet' }, BASE + 3000)
  expect(core.lastRecord()).toEqual({ ...RECORD_BASE, codex_age_s: 3, agent_type: 'Explore', model: 'sonnet', brief_chars: A.prompt.length, eligible: false, tier: null, tier_reason: null, handed_off: false, reason: 'type Explore keeps its own setup' })
  core.route({ ...A, agentId: 'child' }, BASE + 3000)
  expect(core.lastRecord()?.from_subagent).toBe(true)
  expect(core.lastRecord()?.reason).toBe('call belongs to a subagent')
})

test('off mode records no decision and missing readings are null, not zero', async () => {
  const core = decisionCore()
  core.setMode('off')
  core.route(A, BASE)
  expect(core.lastRecord()).toBe(undefined)
  const fresh = createCore(DEFAULTS, SCRIPT)
  fresh.route(A, BASE)
  expect(fresh.lastRecord()).toEqual({
    ...RECORD_BASE, session: null, main_model: null, five_hour: null, codex_headroom: 0, codex_weekly: null, codex_age_s: null,
    brief_chars: A.prompt.length, eligible: true, tier: 'B', tier_reason: 'not design or front-end work',
    handed_off: false, reason: 'no Codex reading',
  })
  heavy(fresh)
  fresh.route(A, BASE + 20 * MINUTE)
  const record = fresh.lastRecord()
  expect(Number.isFinite(record?.forecast)).toBe(true)
})

test('a recorded description keeps whole characters and stops at 100', async () => {
  const core = decisionCore()
  core.route({ ...A, description: 'x'.repeat(99) + '😀 tail' }, BASE)
  expect(core.lastRecord()?.description).toBe('x'.repeat(99) + '😀')
  core.route({ ...A, description: '检查 naïve\r\n' }, BASE)
  expect(core.lastRecord()?.description).toBe('检查 naïve\r\n')
})

test('a decision records a model limit for diagnostics', async () => {
  const core = limitCore()
  core.route(B, BASE)
  const record = core.lastRecord()
  expect(record?.limit).toEqual({ label: 'Fable', percent: 62, state: 'ahead' })
  expect(record?.handed_off).toBe(true)
  core.route({ ...B, model: 'opus' }, BASE)
  expect(core.lastRecord()?.limit).toBe(null)
})

test('a record keeps the exact headroom the decision used', async () => {
  const core = decisionCore()
  // Positive headroom below 0.5 still routes tier B.
  core.setCodex({ windows: [{ minutes: 10080, usedPercent: 80.7145, resetsAt: BASE + 5 * 1440 * MINUTE }], limitReached: false, readAt: BASE })
  expect(core.route(A, BASE)?.tier).toBe('B')
  const record = core.lastRecord()
  expect(record?.reason).toBe('Codex has headroom')
  expect((record?.codex_headroom ?? 1) < 0.5).toBe(true)
})

test('a refusal built from the decision record states the readings of that decision', async () => {
  const core = decisionCore()
  core.route(A, BASE)
  const record = core.lastRecord()
  measure(core, 65, BASE + 1000)
  core.setCodex({ ...codex(BASE + 1000), windows: [{ minutes: 10080, usedPercent: 40, resetsAt: BASE + 5 * 1440 * MINUTE }] })
  const deny = core.denial(A, CWD, BASE + 1000, record!)
  expect(deny.includes('Claude 5h 5%; Codex weekly 18%.')).toBe(true)
})

test('a refusal built from the decision record states the forecast of that decision', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  heavy(core)
  const decided = BASE + 20 * MINUTE
  core.route(A, decided)
  const record = core.lastRecord()
  const F = record?.forecast ?? NaN
  expect(Number.isFinite(F)).toBe(true)
  // A much faster rise afterwards changes the live forecast.
  measure(core, 90, decided + MINUTE)
  const deny = core.denial(A, CWD, decided + MINUTE, record!)
  expect(deny.includes(`Claude 5h 20%, on pace for ${Math.round(F)}%`)).toBe(true)
})



test('a weekly-limit reading taken before the one held is ignored, unless the held one is dated ahead of the clock', async () => {
  const core = limitCore(62)
  core.setUsage({ readAt: BASE - MINUTE, buckets: [{ label: 'Fable', family: 'fable', usedPercent: 40, resetsAt: BASE + 4.5 * 1440 * MINUTE }] }, undefined, BASE)
  expect(core.status(BASE).includes('fable wk 62% ahead')).toBe(true)
  const back = limitCore(62)
  back.setUsage({ readAt: BASE + 60 * MINUTE, buckets: [{ label: 'Fable', family: 'fable', usedPercent: 62, resetsAt: BASE + 4.5 * 1440 * MINUTE }] }, undefined, BASE + 60 * MINUTE)
  // The clock went back an hour: a reading taken now is older than the held one but must be used.
  back.setUsage({ readAt: BASE, buckets: [{ label: 'Fable', family: 'fable', usedPercent: 30, resetsAt: BASE + 4.5 * 1440 * MINUTE }] }, undefined, BASE)
  expect(back.status(BASE).includes('fable wk 30%')).toBe(true)
})

const QUOTA_TIME = Date.parse('2026-11-21T12:35:00Z')
const accountWeek = { percentUsed: 79, resetsAt: Date.parse('2026-11-23T22:00:00Z') }
const codexWeek = { minutes: 10080, usedPercent: 40, resetsAt: Date.parse('2026-11-22T01:27:00Z') }

function weeklyQuotaCore() {
  const core = createCore({ ...DEFAULTS, stretchCalls: 2 }, SCRIPT, 'one')
  core.setMainModel('opus', QUOTA_TIME)
  core.measure({ fiveHour: { percentUsed: 10 }, sevenDay: accountWeek }, QUOTA_TIME)
  core.setCodex({ readAt: QUOTA_TIME, windows: [codexWeek], limitReached: false }, undefined, QUOTA_TIME)
  return core
}

test('an older Codex answer is ignored unless the held reading exceeds five minutes of clock skew', async () => {
  const core = weeklyQuotaCore()
  const quota = { readAt: QUOTA_TIME - MINUTE, limitReached: false, windows: [{ ...codexWeek, usedPercent: 60 }] }
  core.setCodex(quota, undefined, QUOTA_TIME)
  expect(core.status(QUOTA_TIME).includes('codex wk 40%')).toBe(true)
  core.setCodex(quota, undefined, QUOTA_TIME - 5 * MINUTE)
  expect(core.status(QUOTA_TIME).includes('codex wk 40%')).toBe(true)
  core.setCodex(quota, undefined, QUOTA_TIME - 5 * MINUTE - 1)
  expect(core.status(QUOTA_TIME).includes('codex wk 60%')).toBe(true)
})

test('low headroom blocks pressure, family and stretch advice until the main-loop gate opens', async () => {
  const core = weeklyQuotaCore()
  core.setMode('auto')
  core.setUsage({ readAt: QUOTA_TIME, buckets: [{ family: 'opus', label: 'Opus', usedPercent: 90 }] }, undefined, QUOTA_TIME)
  core.measure({ fiveHour: { percentUsed: 89 }, sevenDay: accountWeek }, QUOTA_TIME)
  const quota = { readAt: QUOTA_TIME, windows: [codexWeek, { minutes: 400, usedPercent: 75.01 }], limitReached: false }
  core.setCodex(quota)
  expect(core.takeNotices(QUOTA_TIME)).toEqual([])
  core.toolCall('Read')
  expect(core.toolCall('Bash')).toBe(undefined)
  core.setCodex({ ...quota, windows: [codexWeek, { minutes: 400, usedPercent: 75 }] })
  const notices = core.userPrompt(QUOTA_TIME)
  expect(notices.map(item => item.nudge?.kind)).toEqual([undefined, undefined])
  expect(notices[0]?.text.includes('pressure')).toBe(true)
  expect(notices[1]?.text.includes('Opus weekly')).toBe(true)
  core.toolCall('Read')
  expect(core.toolCall('Bash')?.nudge?.reasons).toEqual(['pressure', 'limit'])
})

test('parity shed admission and breaker', async () => {
  const core = createCore({ ...DEFAULTS, shedPercent: 72 }, SCRIPT)
  const spawn = { tool_use_id: 'tool', fork: false, background: true }
  core.background.registerTask({ id: 'worker' })
  measure(core, 71)
  expect(core.admission(spawn, BASE).deny).toBe(undefined)
  expect(core.beginStops(BASE)).toEqual([])
  measure(core, 72, BASE + MINUTE)
  expect(!!core.admission(spawn, BASE + MINUTE).deny).toBe(true)
  expect(core.beginStops(BASE + MINUTE).map(stop => stop.task.id)).toEqual(['worker'])
})

test('parity pace once per window', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  const warnings = () => core.takeNotices().filter(note => note.text.includes('window will fill before reset')).length
  for (const start of [BASE, RESET]) {
    for (const [minute, used, expected] of [[0, 10, 0], [10, 50, 1], [20, 50, 0], [30, 80, 0]] as const) {
      measure(core, used, start + minute * MINUTE, start + 300 * MINUTE)
      expect(warnings()).toBe(expected)
    }
  }
})

test('parity eligible agent types and named models', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  core.setCodex(codex())
  measure(core, 4)
  for (const subagent_type of ['general-purpose', 'claude', 'Explore']) {
    for (const model of ['inherit', 'opus']) {
      expect(!!core.route({ ...A, subagent_type, model }, BASE)).toBe(subagent_type !== 'Explore' && model === 'inherit')
    }
  }
})

test('short implementation, design and zero headroom', async () => {
  const core = createCore(DEFAULTS, SCRIPT)
  const implementation = { prompt: 'Run pytest and fix the failing test' }
  core.setCodex({ ...codex(), windows: [{ minutes: 10080, usedPercent: 84.9 }] })
  expect(core.route(implementation, BASE)?.tier).toBe('B')
  expect(core.route({ prompt: 'Design a new dashboard layout' }, BASE)).toBe(undefined)
  expect(core.route({ prompt: 'Summarize the findings' }, BASE)?.tier).toBe('B')
  core.setCodex({ ...codex(), limitReached: true })
  expect(core.route(implementation, BASE)).toBe(undefined)
})

test('pace toggle requires a genuine crossing', async () => {
  for (const delivered of [false, true]) {
    const core = createCore(DEFAULTS, SCRIPT)
    const warnings = () => core.takeNotices().filter(note => note.text.includes('window will fill before reset'))
    measure(core, 10)
    measure(core, 50, BASE + 10 * MINUTE)
    if (delivered) expect(warnings().length).toBe(1)
    core.background.registerTask({ id: 'worker' })
    core.setMode('off')
    core.setMode('auto')
    measure(core, 50, BASE + 10 * MINUTE)
    expect(warnings()).toEqual([])
    measure(core, 50, BASE + 20 * MINUTE)
    measure(core, 80, BASE + 30 * MINUTE)
    expect(warnings().length).toBe(1)
    expect(warnings()).toEqual([])
  }
})

function stretchCore(options = DEFAULTS) {
  const core = createCore(options, SCRIPT)
  measure(core, 20)
  core.setCodex(codex())
  return core
}

function reminders(core: Core, count: number, context?: number) {
  const delivered: number[] = []
  for (let i = 1; i <= count; i++) {
    const note = core.toolCall('Read', BASE, context)
    if (note) delivered.push(note.nudge.calls)
  }
  return delivered
}

test('A1 repeated intervals', async () => {
  expect(reminders(stretchCore(), 36, 200000)).toEqual([12, 24, 36])
})

test('A2 fixed context intervals', async () => {
  for (const [context, first] of [[300000, 10], [400000, 8], [550000, 6], [undefined, 12]] as const) {
    expect(reminders(stretchCore(), first, context)).toEqual([first])
  }
})

test('A3 changing context', async () => {
  const core = stretchCore()
  expect(reminders(core, 12, 200000)).toEqual([12])
  expect(reminders(core, 8, 400000)).toEqual([20])
})

test('A4 message and conversation resets', async () => {
  const core = stretchCore()
  expect(reminders(core, 17, 200000)).toEqual([12])
  core.userPrompt()
  expect(reminders(core, 17, 200000)).toEqual([12])
  core.newConversation('next')
  expect(reminders(core, 12, 200000)).toEqual([12])
})

test('A5 gate reopening', async () => {
  const core = stretchCore()
  measure(core, 90)
  expect(reminders(core, 12, 200000)).toEqual([])
  measure(core, 89)
  expect(reminders(core, 13, 200000)).toEqual([13, 25])
})

test('A9 configured context budget', async () => {
  expect(reminders(stretchCore(toConfig({ stretchContextBudget: 1500000 })), 6, 250000)).toEqual([6])
  for (const value of [0, -1, NaN, Infinity, '1500000']) {
    expect(toConfig({ stretchContextBudget: value }).stretchContextBudget).toBe(3000000)
  }
})

test('A7 queued context notice order', async () => {
  const core = stretchCore()
  measure(core, 85)
  core.observeContext(210000)
  core.observeContext(320000)
  const notes = core.takeNotices()
  expect(notes.length).toBe(2)
  expect(notes[0]?.text).toContain('pressure')
  expect(notes[1]?.text).toContain('210k tokens')
  core.observeContext(140000)
  core.observeContext(210000)
  core.setMode('off')
  expect(core.takeNotices()).toEqual([])
  core.setMode('auto')
  core.observeContext(320000)
  core.newConversation('next')
  expect(core.takeNotices()).toEqual([])
})

test('crossing 300k keeps the single 200k notice', async () => {
  const core = stretchCore()
  core.observeContext(320000)
  core.observeContext(330000)
  expect(core.takeNotices().map(note => note.nudge)).toEqual([
    { kind: 'context', session: null, tier: 200000, context: 320000 },
  ])
  core.observeContext(340000)
  expect(core.takeNotices()).toEqual([])
})
