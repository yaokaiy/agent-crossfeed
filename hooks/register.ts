import type { EngineInterface, HookFailure, Register, SessionRateLimit } from 'claude-code'
import type { BackgroundState } from '../types'
import type { Mode } from './config'
import { DEFAULTS, toConfig } from './config'
import { createCore } from './core'
import type { BackgroundRow, Core, DecisionRecord, Nudge, StopResult } from './core'
import type { AgentCall, ClaudeReading, CodexReading, UsageReading, Family } from './policy'
import { CODEX_MAX_AGE, shortProblem } from './policy'
import { staticSection } from './text'

const ROW_CAP = 500

type RowQueue = { rows: BackgroundRow[]; writing: boolean; dropped: number }
type StateWrites = Map<string, { value: BackgroundState; settled: Promise<void> }>
type BackgroundIO = { queue: RowQueue; writes: StateWrites }

function logFailure($: EngineInterface, message: string): void {
  try { $.ui.log(`crossfeed: ${message}`) } catch { /* Logging must not block the event. */ }
}

function failOpen<E, R>($: EngineInterface, e: E, next: ((event: E) => Promise<R>) & { error: HookFailure; event: string }): Promise<R> {
  logFailure($, `${next.event}: ${next.error.message ?? next.error.kind}`)
  return next(e)
}

// A clock that returns no usable time would poison every age the plugin keeps: fail the event instead.
async function clock($: EngineInterface): Promise<number> {
  const now: unknown = await $.clock.now()
  if (typeof now !== 'number' || !Number.isFinite(now)) throw new Error('the clock returned no usable time')
  return now
}

async function showStatus($: EngineInterface, core: Core, now: number): Promise<void> {
  try {
    await $.ui.status(core.status(now))
  } catch { /* The status line must not block the event. */ }
}

function claudeReading(rateLimits: readonly SessionRateLimit[]): ClaudeReading {
  const reading: ClaudeReading = {}
  for (const window of rateLimits) {
    if (!Number.isFinite(window.percentUsed) || (window.kind !== 'five_hour' && window.kind !== 'seven_day')) continue
    const reset = Date.parse(window.resetsAt ?? '')
    reading[window.kind === 'five_hour' ? 'fiveHour' : 'sevenDay'] = {
      percentUsed: window.percentUsed, resetsAt: Number.isFinite(reset) ? reset : undefined,
    }
  }
  return reading
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

async function readCodex($: EngineInterface, script: string): Promise<{ reading?: CodexReading; problem?: string; at?: number }> {
  try {
    const result = await $.process.run(['python3', '-I', script, 'quota'], { timeoutMs: 15000 })
    if (result.exitCode !== 0) return { problem: shortProblem(`quota probe exited with code ${result.exitCode}`) }
    if (result.isStdoutTruncated) return { problem: 'quota probe output was truncated' }
    let value: unknown
    try { value = JSON.parse(result.stdout) } catch { return { problem: 'quota probe returned invalid JSON' } }
    const problem = isRecord(value) ? shortProblem(value.app_server_error) : undefined
    if (isRecord(value) && value.source === 'none') {
      return { problem: problem ?? shortProblem(value.error) ?? 'quota probe returned no reading' }
    }
    if (!isRecord(value) || (value.source !== 'app-server' && value.source !== 'log') ||
        value.error !== null || typeof value.limit_reached !== 'boolean' || !Array.isArray(value.windows)) return { problem: problem ?? 'quota probe returned invalid data' }
    const windows: CodexReading['windows'] = []
    for (const window of value.windows) {
      if (!isRecord(window) || typeof window.minutes !== 'number' || !Number.isFinite(window.minutes) || window.minutes <= 0 ||
          typeof window.used_percent !== 'number' || !Number.isFinite(window.used_percent)) return { problem: problem ?? 'quota probe returned an invalid window' }
      const reset = window.resets_at
      if (reset !== null && reset !== undefined && (typeof reset !== 'number' || !Number.isFinite(reset * 1000) || Math.abs(reset * 1000) > 8640000000000000)) return { problem: problem ?? 'quota probe returned an invalid reset time' }
      windows.push({ minutes: window.minutes, usedPercent: window.used_percent, resetsAt: typeof reset === 'number' ? reset * 1000 : undefined })
    }
    // An unknown age is not a fresh reading. A log stamped slightly ahead of this clock counts as now.
    const age = value.age_s
    if (typeof age !== 'number' || !Number.isFinite(age) || age < -300) return { problem: problem ?? 'quota probe returned an invalid age' }
    const at = await clock($)
    const readAt = at - Math.max(0, age) * 1000
    if (!Number.isFinite(readAt)) return { problem: problem ?? 'quota probe returned an invalid age' }
    return { reading: { windows, limitReached: value.limit_reached, readAt }, problem, at }
  } catch (error) {
    return { problem: shortProblem(`quota probe failed: ${String(error)}`) }
  }
}

// The reading's time is taken when the probe answers, less the age of its data, so of two
// overlapping probes the one whose data is newer also has the later time, whichever started
// first. `at` is that answer time, the clock to judge the reading by.
export async function readUsage($: EngineInterface, script: string, fresh: boolean): Promise<{ reading?: UsageReading; problem?: string; at?: number }> {
  try {
    const result = await $.process.run(['python3', '-I', script, 'claude-usage', ...(fresh ? ['--fresh'] : [])], { timeoutMs: 25000 })
    const now = await clock($)
    if (result.exitCode !== 0) return { problem: `usage probe exited with code ${result.exitCode}` }
    if (result.isStdoutTruncated) return { problem: 'usage probe output was truncated' }
    let value: unknown
    try { value = JSON.parse(result.stdout.replace(/^\uFEFF/, '')) } catch { return { problem: 'usage probe returned invalid JSON' } }
    if (!isRecord(value) || (value.source !== 'usage' && value.source !== 'none') || !Array.isArray(value.buckets)) return { problem: 'usage probe returned invalid data' }
    const age = value.age_s
    if (typeof age !== 'number' || !Number.isInteger(age) || age < -300 || !Number.isFinite(now - Math.max(0, age) * 1000)) return { problem: 'usage probe returned an invalid age' }
    if (value.source === 'none') {
      if (value.buckets.length !== 0 || typeof value.error !== 'string' || !shortProblem(value.error)) return { problem: 'usage probe returned invalid data' }
      return { problem: shortProblem(value.error) }
    }
    if (value.error !== null) return { problem: 'usage probe returned invalid data' }
    const buckets: UsageReading['buckets'] = []
    for (const bucket of value.buckets) {
      if (!isRecord(bucket) || typeof bucket.label !== 'string' || !bucket.label.trim() ||
          typeof bucket.used_percent !== 'number' || !Number.isFinite(bucket.used_percent) || bucket.used_percent < 0 ||
          (bucket.family !== null && bucket.family !== 'fable' && bucket.family !== 'opus' && bucket.family !== 'sonnet' && bucket.family !== 'haiku')) return { problem: 'usage probe returned an invalid bucket' }
      const reset = bucket.resets_at
      if (reset !== null && (typeof reset !== 'number' || !Number.isFinite(reset * 1000) || Math.abs(reset * 1000) > 8640000000000000)) return { problem: 'usage probe returned an invalid reset time' }
      buckets.push({ label: bucket.label, family: bucket.family === null ? undefined : bucket.family as Family, usedPercent: bucket.used_percent, resetsAt: reset === null ? undefined : (reset as number) * 1000 })
    }
    return { reading: { buckets, readAt: now - Math.max(0, age) * 1000 }, at: now }
  } catch (error) {
    return { problem: shortProblem(`usage probe failed: ${String(error)}`) }
  }
}

// Takes the readings that are due side by side and keeps each as soon as it arrives,
// so neither probe delays the other or the other's result.
async function refreshReadings(
  $: EngineInterface, core: Core, script: string, now: number, due: { codex: boolean; usage: boolean },
): Promise<void> {
  await Promise.all([
    due.codex ? readCodex($, script).then(quota => core.setCodex(quota.reading, quota.problem, quota.at ?? now)) : undefined,
    due.usage ? readUsage($, script, false).then(usage => core.setUsage(usage.reading, usage.problem, usage.at ?? now)) : undefined,
  ])
}

// An unknown main model only means no model-limit steering, never a skipped reading.
async function mainModel($: EngineInterface): Promise<string | undefined> {
  try { return await $.session.model() } catch { return undefined }
}

async function sessionId($: EngineInterface): Promise<string | undefined> {
  try { return await $.session.id() } catch { return undefined }
}

async function readLockout($: EngineInterface, script: string): Promise<number | undefined> {
  try {
    const result = await $.process.run(['python3', '-I', script, 'lockout', '--last'], { timeoutMs: 5000 })
    if (result.exitCode !== 0 || result.isStdoutTruncated) return undefined
    const value: unknown = JSON.parse(result.stdout)
    if (!isRecord(value) || typeof value.reset_at !== 'string') return undefined
    const resetAt = Date.parse(value.reset_at)
    return Number.isFinite(resetAt) ? resetAt : undefined
  } catch { return undefined }
}

async function stashBrief($: EngineInterface, script: string, prompt: string): Promise<string | undefined> {
  try {
    const result = await $.process.run(['python3', '-I', script, 'stash'], { stdin: prompt, timeoutMs: 5000 })
    const path = result.stdout.trim()
    if (result.exitCode === 0 && !result.isStdoutTruncated && path.startsWith('/') && !path.includes('\0')) return path
  } catch (error) {
    logFailure($, `brief could not be saved: ${String(error)}`)
  }
  return undefined
}

function errorText(error: unknown): string {
  try { return String(error) } catch { return 'an error that cannot be shown' }
}

function queueRow($: EngineInterface, queue: RowQueue, script: string, row: BackgroundRow): void {
  queue.rows.push(row)
  if (queue.rows.length > ROW_CAP) {
    queue.rows.shift()
    queue.dropped += 1
  }
  if (!queue.writing) void drainRows($, queue, script)
}

async function drainRows($: EngineInterface, queue: RowQueue, script: string): Promise<void> {
  queue.writing = true
  try {
    while (queue.rows.length) {
      if (queue.dropped) {
        logFailure($, `record queue dropped ${queue.dropped} oldest rows`)
        queue.dropped = 0
      }
      const stdin = queue.rows.splice(0).map(row => JSON.stringify(row) + '\n').join('')
      try {
        const result = await $.process.run(['python3', '-I', script, 'record'], { stdin, timeoutMs: 5000 })
        if (result.exitCode !== 0) logFailure($, `record exited with code ${result.exitCode}`)
      } catch (error) { logFailure($, `record failed: ${errorText(error)}`) }
    }
  } finally {
    queue.writing = false
  }
}

async function loadBackground($: EngineInterface, writes: StateWrites, id: string | undefined): Promise<BackgroundState | undefined> {
  if (id === undefined) return undefined
  try {
    const ref = { plugin: 'agent-crossfeed', key: 'background', id } as const
    return writes.get(id)?.value ?? (await $.state.get(ref)).value
  } catch (error) {
    logFailure($, `background state read failed: ${errorText(error)}`)
    return undefined
  }
}

async function loadConversation($: EngineInterface, writes: StateWrites): Promise<[string | undefined, BackgroundState | undefined]> {
  const id = await sessionId($)
  return [id, await loadBackground($, writes, id)]
}

function saveBackground($: EngineInterface, writes: StateWrites, id: string | undefined, value: BackgroundState): void {
  if (id === undefined) return
  const last = writes.get(id)
  if (last?.value === value) return
  const settled = (last?.settled ?? Promise.resolve()).then(async () => {
    // A later snapshot includes this one's changes.
    if (writes.get(id)?.value !== value) return
    const ref = { plugin: 'agent-crossfeed', key: 'background', id } as const
    await $.state.set(ref, value)
  }).catch(error => logFailure($, `background state write failed: ${errorText(error)}`))
  writes.set(id, { value, settled })
}

function taskError(text: string): StopResult {
  if (/not running|already (?:ended|finished|completed|stopped)|(?:no|unknown) task|task[^\n]*not found/i.test(text)) {
    return { outcome: 'ended' }
  }
  return { outcome: 'error', reason: shortProblem(text) ?? 'TaskStop returned no confirmation' }
}

async function stopTask($: EngineInterface, id: string, enabled: () => boolean): Promise<StopResult | undefined> {
  try {
    const call = { tool: 'TaskStop', task_id: id } as const
    const check = await $.tool.check({ tool: call.tool, input: { task_id: id } })
    if (!enabled()) return undefined
    if (check.decision === 'deny') return { outcome: 'denied', reason: shortProblem(check.reason) ?? shortProblem(check.rule) }
    const ran = await $.tool.call(call)
    if (ran.deny !== undefined) return { outcome: 'denied', reason: shortProblem(ran.deny) }
    if (!ran.isError && ran.result?.task_id === id) return { outcome: 'stopped' }
    const message = isRecord(ran.result) ? shortProblem(ran.result.message) : undefined
    return taskError(ran.text ?? message ?? '')
  } catch (error) { return taskError(errorText(error)) }
}

function runBreaker(
  $: EngineInterface, io: BackgroundIO, core: Core, script: string, id: string | undefined, now: number, enabled: () => boolean,
): void {
  saveBackground($, io.writes, id, core.background.snapshot())
  for (const stop of core.beginStops(now)) {
    void stopTask($, stop.task.id, enabled).then(result => {
      const before = core.background.snapshot()
      const row = core.background.finishStop(stop, result)
      const after = core.background.snapshot()
      if (after !== before) saveBackground($, io.writes, id, after)
      if (row) queueRow($, io.queue, script, row)
    }).catch(error => logFailure($, `breaker failed: ${errorText(error)}`))
  }
}

// Never throws: a failed record must not fail the hook, which would replay the call through failOpen.
async function recordEvent($: EngineInterface, script: string, row: ({ type: 'decision' } & DecisionRecord) | ({ type: 'nudge' } & Nudge)): Promise<void> {
  try {
    const result = await $.process.run(['python3', '-I', script, 'record'], { stdin: JSON.stringify(row), timeoutMs: 5000 })
    if (result.exitCode !== 0) logFailure($, `${row.type} record exited with code ${result.exitCode}`)
    else if (JSON.parse(result.stdout).written !== 1) logFailure($, `${row.type} record skipped`)
  } catch (error) {
    logFailure($, `${row.type} record failed: ${errorText(error)}`)
  }
}

// Keep stretch rows in message order even if a new prompt arrives during a write.
// Context rows are independent, so delivering one need never wait for an end row.
type StretchWrites = { last: Promise<void> }

function recordNudge($: EngineInterface, script: string, writes: StretchWrites, nudge: Nudge): Promise<void> {
  const write = () => recordEvent($, script, { type: 'nudge', ...nudge })
  if (nudge.kind === 'context') return write()
  writes.last = writes.last.then(write)
  return writes.last
}

function positiveTokens(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : undefined
}

async function readContext($: EngineInterface): Promise<number | undefined> {
  try { return positiveTokens((await $.session.usage()).context?.tokens) }
  catch (error) { logFailure($, `context read failed: ${errorText(error)}`); return undefined }
}

async function compactThreshold($: EngineInterface): Promise<number | undefined> {
  try {
    const { breakdown } = (await $.session.usage({ breakdown: 'summary' })).context
    return breakdown?.isAutoCompactEnabled === true ? positiveTokens(breakdown.autoCompactThreshold) : undefined
  } catch (error) { logFailure($, `context breakdown failed: ${errorText(error)}`); return undefined }
}

async function mainLoopNotices($: EngineInterface, core: Core, script: string, writes: StretchWrites,
  now: number, current: () => boolean, tool?: string): Promise<string[]> {
  const context = await readContext($)
  if (!current()) return []
  const finish = core.observeContext(context)
  if (finish) {
    const threshold = await compactThreshold($)
    if (!current()) return []
    finish(threshold)
  }
  const reminder = tool === undefined ? undefined : core.toolCall(tool, now, context)
  const notices = core.takeNotices(now, reminder)
  for (const notice of notices) {
    if (!notice.nudge) continue
    const written = recordNudge($, script, writes, notice.nudge)
    if (notice.nudge.kind !== 'context') await written
  }
  return notices.map(note => note.text)
}

export const register: Register = (on, options) => {
  let core: Core | undefined
  const stretchWrites: StretchWrites = { last: Promise.resolve() }
  const backgroundIO: BackgroundIO = { queue: { rows: [], writing: false, dropped: 0 }, writes: new Map() }
  let script = ''
  let session: string | undefined
  let conversationChanged = false
  let conversationVersion = 0
  // The id of the session the last /clear or resume ended. The engine continues under another id,
  // so a refresh that still reads this one is early and stays pending.
  let endedSession: string | undefined
  // Track attempts separately from reading age: an unavailable or stale reading
  // must not trigger another subprocess on every call.
  let lastProbeAt = -Infinity
  let lastUsageProbeAt = -Infinity
  let mode: Mode = 'auto'
  let codexStopPercent = DEFAULTS.codexStopPercent
  // Readings of the session's usage and main model are applied in the order they were asked for:
  // a reply that arrives after a newer reading was applied is dropped, whichever hook asked. A
  // usage update's reading counts as asked for when its event came. Claude Code raises an update
  // whenever a window moves a whole point, so once the updates already raised are handled, the
  // reading held is at most under a point older than a dropped reply.
  let usageAsked = 0
  let usageApplied = 0
  let modelAsked = 0
  let modelApplied = 0

  function applyUsage(asked: number, reading: ClaudeReading, now: number): boolean {
    if (!core || asked <= usageApplied) return false
    usageApplied = asked
    core.measure(reading, now)
    return reading.fiveHour !== undefined
  }

  // A failed model read (undefined) clears the model, as before, but does not count as applied,
  // so an earlier read that answers later still sets it.
  function applyModel(asked: number, model: string | undefined, now: number): void {
    if (!core || asked <= modelApplied) return
    if (model !== undefined) modelApplied = asked
    core.setMainModel(model, now)
  }

  function refreshConversation(version: number, id: string | undefined, saved: BackgroundState | undefined): void {
    if (!conversationChanged || version !== conversationVersion || (id !== undefined && id === endedSession)) return
    session = id
    core?.newConversation(session, saved)
    conversationChanged = false
  }

  // A call that could be handed off wants a reading under 5 minutes old. A usage update re-reads
  // only a reading no call can use, so a stretch without such calls does not leave the status
  // line stale, and a failed read there never replaces a usable one.
  function needsCodex(now: number, call?: AgentCall): boolean {
    if (!core) return false
    const due = call === undefined
      ? mode !== 'off' && core.codexAge(now) > CODEX_MAX_AGE
      : core.needsCodex(call) && core.codexAge(now) > 5 * 60000
    if (!due || Math.abs(now - lastProbeAt) <= 5 * 60000) return false
    lastProbeAt = now
    return true
  }

  function needsUsage(now: number): boolean {
    if (!core || mode === 'off' || core.usageAge(now) <= 10 * 60000 || Math.abs(now - lastUsageProbeAt) <= 10 * 60000) return false
    lastUsageProbeAt = now
    return true
  }

  on('session.start', async ($, e, next) => {
    script = $.plugin.root + '/scripts/crossfeed.py'
    const config = toConfig(options)
    mode = config.mode
    codexStopPercent = config.codexStopPercent
    const version = ++conversationVersion
    session = await $.session.id()
    core = createCore(config, script, session, await loadBackground($, backgroundIO.writes, session))
    conversationChanged = false
    await $.command.register({ name: 'crossfeed', description: 'Show crossfeed status, report or change routing mode.', argumentHint: '[status|report|auto|off]' })
    const now = await clock($)
    lastProbeAt = -Infinity
    lastUsageProbeAt = -Infinity
    if (config.mode !== 'off') { lastProbeAt = now; lastUsageProbeAt = now }
    const [quota, lockout, usage] = await Promise.all([
      config.mode === 'off' ? Promise.resolve({ reading: undefined, problem: undefined, at: undefined }) : readCodex($, script),
      readLockout($, script),
      config.mode === 'off' ? Promise.resolve({ reading: undefined, problem: undefined, at: undefined }) : readUsage($, script, false),
    ])
    core.setCodex(quota.reading, quota.problem, quota.at ?? now)
    core.setLockout(lockout)
    const usageAsk = ++usageAsked
    const reading = claudeReading((await $.session.usage()).rateLimits)
    const observedAt = await clock($)
    if (applyUsage(usageAsk, reading, observedAt)) {
      runBreaker($, backgroundIO, core, script, session, observedAt, () => mode !== 'off' && version === conversationVersion)
    }
    const modelAsk = ++modelAsked
    applyModel(modelAsk, await mainModel($), now)
    if (mode !== 'off') core.setUsage(usage.reading, usage.problem, usage.at ?? now)
    await showStatus($, core, await clock($))
    return next(e)
  }).catch(failOpen)

  on('session.end', async ($, e, next) => {
    const end = core?.endMessage()
    const written = end ? recordNudge($, script, stretchWrites, end) : stretchWrites.last
    if (e.reason === 'clear' || e.reason === 'resume') {
      endedSession = e.sessionId
      conversationChanged = true
      conversationVersion += 1
    } else await written
    return next(e)
  }).catch(failOpen)

  on('session.measure', async ($, e, next) => {
    const usageAsk = ++usageAsked
    const version = conversationVersion
    if (conversationChanged) refreshConversation(version, ...await loadConversation($, backgroundIO.writes))
    if (core && version === conversationVersion) {
      const now = await clock($)
      const current = () => mode !== 'off' && version === conversationVersion
      if (version !== conversationVersion) return next(e)
      if (applyUsage(usageAsk, claudeReading(e.rateLimits), now)) {
        runBreaker($, backgroundIO, core, script, session, now, current)
      }
      const modelAsk = ++modelAsked
      applyModel(modelAsk, await mainModel($), now)
      await refreshReadings($, core, script, now, { codex: needsCodex(now), usage: needsUsage(now) })
      await showStatus($, core, await clock($))
    }
    return next(e)
  }).catch(failOpen)

  on('prompt.compose', async (_$, e, next) => {
    const result = await next(e)
    if (!script || mode === 'off') return result
    return { sections: [...result.sections, { id: 'agent-crossfeed:policy', text: staticSection(script, codexStopPercent), scope: 'session' as const }] }
  }).catch(failOpen)

  on('prompt.submit', async ($, e, next) => {
    const version = conversationVersion
    if (conversationChanged) refreshConversation(version, ...await loadConversation($, backgroundIO.writes))
    if (e.isMeta || e.command || !core) return next(e)
    const now = await clock($)
    if (version !== conversationVersion) return next(e)
    const end = core.endMessage()
    if (end) void recordNudge($, script, stretchWrites, end)
    const notices = await mainLoopNotices($, core, script, stretchWrites, now, () => version === conversationVersion)
    return next(notices.length ? { ...e, context: [...(e.context ?? []), ...notices] } : e)
  }).catch(failOpen)

  on('tool.call', { tool: 'Agent' }, async ($, e, next) => {
    const version = conversationVersion
    if (conversationChanged) refreshConversation(version, ...await loadConversation($, backgroundIO.writes))
    if (!core) return next(e)
    const now = await clock($)
    // A model-limit reading that arrives during the probes is judged against the main model.
    const firstModelAsk = ++modelAsked
    applyModel(firstModelAsk, await mainModel($), now)
    await refreshReadings($, core, script, now, { codex: needsCodex(now, e), usage: needsUsage(now) })
    // Take the session's own readings at decision time: a measure event may not have fired
    // yet in a session's first turn, and the main model may have changed during the probes.
    const usageAsk = ++usageAsked
    const reading = claudeReading((await $.session.usage()).rateLimits)
    const observedAt = await clock($)
    if (version !== conversationVersion) return next(e)
    if (applyUsage(usageAsk, reading, observedAt)) {
      runBreaker($, backgroundIO, core, script, session, observedAt, () => mode !== 'off' && version === conversationVersion)
    }
    const modelAsk = ++modelAsked
    applyModel(modelAsk, await mainModel($), now)
    // Decide at the time the decision is made, with no wait in between: a call that waited on
    // its reads must not date itself before a later call that has already been decided.
    const decidedAt = await clock($)
    const route = core.route(e, decidedAt)
    // Read before any await: an overlapping call may decide in the meantime.
    const record = core.lastRecord()
    const decision = core.lastDecision()
    // The decision may rest on readings newer than the ones the status line was drawn from.
    await showStatus($, core, decidedAt)
    if (!route || !record) {
      try { $.ui.log(decision) } catch { /* Logging must not block the call. */ }
      // The record is written while the subagent starts, not before it.
      const written = record ? recordEvent($, script, { type: 'decision', ...record }) : undefined
      try {
        return await next(e)
      } finally {
        await written
      }
    }
    const cwd = await $.session.cwd()
    const briefFile = await stashBrief($, script, e.prompt)
    const deny = core.denial(route, e, cwd, decidedAt, record, briefFile)
    try { $.ui.log(decision) } catch { /* Logging must not block the handoff. */ }
    await recordEvent($, script, { type: 'decision', ...record, brief_file: briefFile ?? null })
    return { deny }
  }).catch(failOpen)

  on('tool.call', async ($, e, next) => {
    const version = conversationVersion
    if (conversationChanged) refreshConversation(version, ...await loadConversation($, backgroundIO.writes))
    const ran = await next(e)
    // Only tool results from this conversation can contribute a step or a notice.
    if (ran.deny !== undefined || version !== conversationVersion || !core) return ran
    try {
      const result = ran.result
      if (!ran.isError && isRecord(result) && result.status === 'async_launched') {
        if (e.tool === 'Workflow' && typeof result.taskId === 'string' && result.taskId) {
          core.background.registerTask({ id: result.taskId, runId: typeof result.runId === 'string' ? result.runId : undefined })
        } else if (e.tool === 'Agent' && typeof result.agentId === 'string' && result.agentId) {
          core.background.registerAgent(result.agentId)
        }
        saveBackground($, backgroundIO.writes, session, core.background.snapshot())
      }
      if (e.agentId !== undefined || (e.tool === 'TaskStop' && next.origin.plugin === 'agent-crossfeed')) return ran
      const now = await clock($)
      // A tool finishing after /clear has no counted step or notice in the new prompt.
      if (version !== conversationVersion) return ran
      const notices = await mainLoopNotices($, core, script, stretchWrites, now, () => version === conversationVersion, String(e.tool))
      return notices.length ? { ...ran, context: [...(ran.context ?? []), ...notices] } : ran
    } catch { return ran }
  }).catch(failOpen)

  on('agent.spawn', async ($, e, next) => {
    const version = conversationVersion
    const usageAsk = ++usageAsked
    if (conversationChanged) refreshConversation(version, ...await loadConversation($, backgroundIO.writes))
    if (!core) return next(e)
    const active = core
    const reading = mode === 'off' ? undefined : claudeReading((await $.session.usage()).rateLimits)
    const now = await clock($)
    if (version !== conversationVersion) return next(e)
    if (reading && applyUsage(usageAsk, reading, now)) {
      runBreaker($, backgroundIO, active, script, session, now, () => mode !== 'off' && version === conversationVersion)
    }
    const { row, deny, background } = active.admission(e, now)
    if (deny) {
      if (row) queueRow($, backgroundIO.queue, script, { ...row, outcome: 'refused' })
      return { deny }
    }
    const id = session
    const ran = await next(e)
    // Once next() has started the agent, ledger failures must never retry the spawn.
    try {
      if (row) queueRow($, backgroundIO.queue, script, { ...row, outcome: ran.deny !== undefined ? 'refused' : ran.agentId ? 'started' : 'unconfirmed' })
      if (!ran.agentId) return ran
      if (version === conversationVersion) {
        active.background.started(e, ran.agentId, background)
        saveBackground($, backgroundIO.writes, id, active.background.snapshot())
      }
    } catch (error) { logFailure($, `spawn bookkeeping failed: ${errorText(error)}`) }
    return ran
  }).catch(failOpen)

  on('classic.StopFailure', async ($, e, next) => {
    const now = await clock($)
    const lockout = core?.stopFailure(e.error)
    if (lockout) {
      try { await $.process.run(['python3', '-I', script, 'lockout', '--reset-at', lockout.resetAt, ...(session === undefined ? [] : ['--session', session])]) }
      catch (error) { logFailure($, `lockout record failed: ${String(error)}`) }
    }
    if (core && mode !== 'off' && e.error === 'rate_limit') {
      const modelAsk = ++modelAsked
      applyModel(modelAsk, await mainModel($), now)
      lastUsageProbeAt = now
      const usage = await readUsage($, script, true)
      core.setUsage(usage.reading, usage.problem, usage.at ?? now)
      await showStatus($, core, now)
    }
    return next(e)
  }).catch(failOpen)

  on('command.run', { command: 'crossfeed' }, async ($, e, next) => {
    if (!core) return next(e)
    const args = e.args.trim()
    const now = await clock($)
    if (args === '' || args === 'status') return { text: core.describe(now) }
    if (args === 'report') return { text: (await $.process.run(['python3', '-I', script, 'report'])).stdout }
    if (args === 'auto' || args === 'always' || args === 'off') {
      mode = args === 'off' ? 'off' : 'auto'
      core.setMode(mode)
      await showStatus($, core, now)
      return { text: `crossfeed mode: ${mode} (this session)` }
    }
    return { text: 'usage: /crossfeed [status|report|auto|off]' }
  }).catch(failOpen)
}
