import type { BackgroundState, BackgroundTask as Task } from '../types'
import type { Config, Mode } from './config'
import { CODEX_MAX_AGE, FIVE_HOUR_WINDOW_MS, INITIAL_PRESSURE, bucketState, familyOf, subagentFamily, decide, eligible, fit, forecast, headroomCause, knownHeadroom, shortProblem, pressure, shortWindow, spawnOrigin, updatePressure, weeklyWindow } from './policy'
import type { AgentCall, ClaudeReading, CodexReading, UsageReading, BucketView, Family, FiveHour, HandOffReason, PressureState, ShortWindow, Spawn, SpawnOrigin, Tier } from './policy'
import { breakerNotice, contextNotice, limitLines, limitNotice, denyText, dispatchCommand, heredocDelimiter, paceWarning, pressureNotice, reserveNotice, shortWindowStatus, spawnDenial, statusLine, stretchReminder } from './text'

import type { LimitFact } from './text'

export type Route = { tier: 'A' | 'B'; reason: string }
type Stretch = { session: string | null; kind: 'stretch'; reasons: HandOffReason[]; calls: number; context: number | null; seq: number }
type ContextNudge = { session: string | null; kind: 'context'; tier: 200000 | 300000; context: number }
type StretchEnd = { session: string | null; kind: 'stretch-end'; calls: number; reminders: number }
export type Nudge = Stretch | ContextNudge | StretchEnd
export type Notice = { text: string; nudge?: Nudge }
type SpawnRow = { type: 'spawn'; session: string | null; origin: SpawnOrigin; run_id: string | null;
  agent_index: number | null; model: string | null; outcome: 'started' | 'refused' | 'unconfirmed' }
type SpawnFacts = Omit<SpawnRow, 'outcome'>
type BreakerRow = { type: 'breaker'; session: string | null; task_id: string; run_id: string | null;
  outcome: 'stopped' | 'denied' | 'error'; reason: string | null }
export type BackgroundRow = SpawnRow | BreakerRow
export type StopResult = { outcome: BreakerRow['outcome'] | 'ended'; reason?: string }
type Stop = { task: Task; session: string | null; conversation: number; window: number; reading: ShortWindow }

function createBackgroundProtection(config: Config, initialSession?: string, saved?: BackgroundState) {
  let session = initialSession
  let mode = config.mode
  let current = saved ?? { tasks: [], lineage: [] }
  let observed: (FiveHour & { at: number }) | undefined
  let resetAt = current.shed?.resetAt
  let window = 0
  let conversation = 0
  let paceAdvice: 'general' | 'tasks' | undefined
  let deliveredPaceAdvice: typeof paceAdvice
  let paceShort = false
  const stopping = new Map<Task, Stop>()
  const denied = new Set<Task>()
  let notices: Notice[] = []

  function windowAt(state: PressureState, now: number) {
    return shortWindow(state, observed, now, config.shedPercent)
  }

  function shedMatchesWindow(shed: NonNullable<BackgroundState['shed']>, now: number): boolean {
    if (resetAt !== undefined && shed.resetAt !== undefined) {
      return Math.abs(shed.resetAt - resetAt) <= CLOCK_SKEW
    }
    const { crossedAt } = shed
    if (crossedAt === undefined || crossedAt > now + CLOCK_SKEW) return false
    if (resetAt !== undefined) {
      return crossedAt >= resetAt - FIVE_HOUR_WINDOW_MS - CLOCK_SKEW && crossedAt < resetAt
    }
    return now - crossedAt < FIVE_HOUR_WINDOW_MS && (shed.resetAt === undefined || now < shed.resetAt)
  }

  function resetNotices(): void {
    notices = []
    paceAdvice = undefined
    deliveredPaceAdvice = undefined
    paceShort = false
  }

  function registerTask(task: Task): void {
    if (current.tasks.some(existing => existing.id === task.id)) return
    current = { ...current, tasks: [...current.tasks, task.runId ? task : { id: task.id }] }
  }

  function rememberAgent(agentId: string): void {
    if (!current.lineage.includes(agentId)) current = { ...current, lineage: [...current.lineage, agentId] }
  }

  return {
    snapshot: () => current,
    registerTask,
    registerAgent(agentId: string) {
      rememberAgent(agentId)
      registerTask({ id: agentId })
    },
    newConversation(id?: string, restored?: BackgroundState) {
      session = id
      conversation += 1
      current = restored ?? { tasks: [], lineage: [],
        ...(current.shed ? { shed: { ...current.shed, eligible: [] } } : {}) }
      resetNotices()
      denied.clear()
      stopping.clear()
    },
    setMode(nextMode: Mode) {
      mode = nextMode
      if (mode === 'off') {
        notices = []
        paceAdvice = deliveredPaceAdvice
      }
    },
    measure(reading: FiveHour, state: PressureState, now: number) {
      const { resetsAt } = reading
      const undatedCrossing = current.shed?.crossedAt ?? observed?.at
      // A full window's elapsed time or a known start after the crossing retires an undated cutoff.
      const moved = resetAt === undefined
        ? undatedCrossing !== undefined && (now - undatedCrossing >= FIVE_HOUR_WINDOW_MS ||
            (resetsAt !== undefined && resetsAt - FIVE_HOUR_WINDOW_MS > undatedCrossing + CLOCK_SKEW))
        : resetsAt === undefined ? now >= resetAt
          : Math.abs(resetsAt - resetAt) > CLOCK_SKEW || (now >= resetAt && resetsAt > now)
      if (moved) {
        current = { tasks: current.tasks, lineage: current.lineage }
        window += 1
        denied.clear()
        resetNotices()
      }
      resetAt = resetsAt ?? (moved ? undefined : resetAt)
      if (current.shed && !shedMatchesWindow(current.shed, now)) {
        current = { tasks: current.tasks, lineage: current.lineage }
      }
      observed = { ...reading, at: now }
      const latest = windowAt(state, now)
      const crossedPace = !paceShort && latest?.pace === true
      paceShort = latest?.pace === true
      if (!latest) return
      if (latest.shed && !current.shed) {
        current = { ...current, shed: {
          ...(resetAt === undefined ? {} : { resetAt }), crossedAt: now, eligible: current.tasks.map(task => task.id),
        } }
      } else if (current.shed && current.shed.resetAt === undefined && resetAt !== undefined) {
        current = { ...current, shed: { ...current.shed, resetAt } }
      }
      if (mode === 'off' || !crossedPace) return
      const remindAboutTasks = current.tasks.length > 0 && paceAdvice !== 'tasks'
      if (!paceAdvice || remindAboutTasks) {
        notices.push({ text: paceWarning(latest, remindAboutTasks) })
        paceAdvice = remindAboutTasks ? 'tasks' : 'general'
      }
    },
    describe(state: PressureState, now: number) {
      const latest = windowAt(state, now)
      return shortWindowStatus(config.shedPercent, latest ?? (!observed ? 'missing'
        : observed.resetsAt === undefined ? 'expired-age' : 'expired-reset'))
    },
    admission(spawn: Spawn, state: PressureState, now: number) {
      const fromBackground = !!spawn.parentAgentId && current.lineage.includes(spawn.parentAgentId)
      const background = !!spawn.workflow || spawn.background || fromBackground
      const latest = windowAt(state, now)
      const deny = mode !== 'off' && background && latest && (latest.shed || latest.pace)
        ? spawnDenial(latest, !!spawn.workflow) : undefined
      const row: SpawnFacts | undefined = mode === 'off' ? undefined : {
        type: 'spawn', session: session ?? null, origin: spawnOrigin(spawn), run_id: spawn.workflow?.runId ?? null,
        agent_index: spawn.workflow?.agentIndex ?? null, model: spawn.model ?? null,
      }
      return { row, deny, background }
    },
    started(spawn: Spawn, agentId: string, background: boolean) {
      const hasTask = spawn.isTeammate || (spawn.fork && !spawn.tool_use_id)
      if (background || hasTask) rememberAgent(agentId)
      if (hasTask) registerTask({ id: agentId })
    },
    beginStops(state: PressureState, now: number): Stop[] {
      const latest = windowAt(state, now)
      if (mode === 'off' || !latest?.shed || !current.shed) return []
      const eligible = new Set(current.shed.eligible)
      return current.tasks.filter(task => eligible.has(task.id) && !stopping.has(task)).map(task => {
        const stop = { task, session: session ?? null, conversation, window, reading: latest }
        stopping.set(task, stop)
        return stop
      })
    },
    finishStop(stop: Stop, result: StopResult | undefined): BreakerRow | undefined {
      const { task } = stop
      if (stopping.get(task) === stop) stopping.delete(task)
      if (!result) return undefined
      const { outcome, reason } = result
      if (stop.conversation === conversation) {
        if (outcome === 'ended' || outcome === 'stopped') {
          denied.delete(task)
          current = { ...current, tasks: current.tasks.filter(existing => existing !== task) }
        }
        if (stop.window === window && mode !== 'off' && (outcome === 'stopped' || outcome === 'denied')) {
          if (outcome === 'denied' && denied.has(task)) return undefined
          if (outcome === 'denied') denied.add(task)
          notices.push({ text: breakerNotice(stop.reading, task, outcome, reason) })
        }
      }
      if (outcome === 'ended') return undefined
      return { type: 'breaker', session: stop.session, task_id: task.id, run_id: task.runId ?? null, outcome, reason: reason ?? null }
    },
    takeNotices() {
      const queued = notices
      deliveredPaceAdvice = paceAdvice
      notices = []
      return queued
    },
  }
}

// One ledger line per routing decision, built from plain values when the call is decided.
export type DecisionRecord = {
  session: string | null
  mode: Mode
  agent_type: string | null
  model: string | null
  main_model: string | null
  from_subagent: boolean
  description: string | null
  brief_chars: number
  eligible: boolean
  tier: Tier | null
  tier_reason: string | null
  handed_off: boolean
  reason: string
  pressure: number
  five_hour: number | null
  forecast: number | null
  seven_day: number | null
  codex_headroom: number
  codex_weekly: number | null
  codex_age_s: number | null
  limit: { label: string; percent: number; state: 'ahead' | 'full' } | null
  brief_file: string | null
}

export type Core = {
  newConversation(session: string | undefined, background?: BackgroundState): void
  background: ReturnType<typeof createBackgroundProtection>
  admission(spawn: Spawn, now: number): ReturnType<Core['background']['admission']>
  beginStops(now: number): Stop[]
  setUsage(reading: UsageReading | undefined, problem: string | undefined, now: number): void
  usageAge(now: number): number
  setMainModel(model: string | undefined, now: number): void
  measure(reading: ClaudeReading, now: number): void
  setCodex(reading: CodexReading | undefined, problem?: string, now?: number): void
  setLockout(resetAtMs: number | undefined): void
  codexAge(now: number): number
  needsCodex(call: AgentCall): boolean
  route(call: AgentCall, now: number): Route | undefined
  lastRecord(): DecisionRecord | undefined
  denial(route: Route, call: AgentCall, cwd: string, now: number, decided: DecisionRecord, briefFile?: string): string
  lastDecision(): string
  toolCall(tool: string, now?: number, context?: number): { text: string; nudge: Stretch } | undefined
  observeContext(context: number | undefined): ((threshold?: number) => void) | undefined
  endMessage(): StretchEnd | undefined
  takeNotices(now?: number, reminder?: Notice): Notice[]
  userPrompt(now?: number): Notice[]
  stopFailure(error: string): { resetAt: string } | undefined
  setMode(mode: Mode): void
  status(now: number): string
  describe(now: number): string
}

const COUNTED_TOOLS = ['Bash', 'Edit', 'Write', 'Read', 'Grep', 'Glob', 'NotebookEdit']

const CLOCK_SKEW = 60000

export function createCore(config: Config, script: string, session?: string, saved?: BackgroundState): Core {
  let mode = config.mode
  const background = createBackgroundProtection(config, session, saved)
  let usage: UsageReading | undefined
  let usageProblem: string | undefined
  let usageAttempted = false
  let mainModel: string | undefined
  let latestNow: number | undefined
  const limitNotified = new Set<string>()
  let limitNotices: { family: Family; state: 'ahead' | 'full' }[] = []
  let reading: ClaudeReading = {}
  let codex: CodexReading | undefined
  let codexProblem: string | undefined
  let lockoutResetAt: number | undefined
  let lastRecord: DecisionRecord | undefined
  let state = INITIAL_PRESSURE
  let pressureNotified = false
  let reserveNotified = false
  let pendingPressure: string | undefined
  let pendingReserve: string | undefined
  let calls = 0
  let last = 0
  let seq = 0
  let tiers = { sent: 0, estimating: false }
  let contextGeneration = 0
  let contextNotices: Notice[] = []
  let lastDecision = 'last subagent call: none yet'

  function views(now: number): BucketView[] {
    return (usage?.buckets ?? []).map(bucket => ({ bucket, ...bucketState(bucket, usage!.readAt, now, reading.sevenDay?.resetsAt) }))
  }

  function familyViews(now: number): Map<Family, BucketView> {
    return new Map(views(now).filter(view => view.bucket.family !== undefined).map(view => [view.bucket.family!, view]))
  }

  function fact(view: BucketView | undefined): LimitFact | undefined {
    if (!view || (view.state !== 'ahead' && view.state !== 'full')) return undefined
    return { label: view.bucket.label, percent: view.bucket.usedPercent, line: view.line, resetsAt: view.bucket.resetsAt ?? reading.sevenDay?.resetsAt, state: view.state }
  }

  function familyFact(model: string | undefined, now: number): LimitFact | undefined {
    const family = familyOf(model)
    return family === undefined ? undefined : fact(familyViews(now).get(family))
  }

  function notifyLimit(now: number): void {
    latestNow = now
    if (mode === 'off') return
    const family = familyOf(mainModel)
    const limit = familyFact(mainModel, now)
    if (!family || !limit) return
    const key = family + ':' + limit.state
    if (limitNotified.has(key) || limitNotices.some(note => note.family === family && note.state === limit.state)) return
    // A full notice supersedes an ahead notice that has not yet been delivered.
    limitNotices = limitNotices.filter(note => note.family !== family)
    limitNotices.push({ family, state: limit.state })
  }

  function usageAge(now: number): number {
    return usage === undefined ? Infinity : Math.abs(now - usage.readAt)
  }

  function codexAge(now: number): number {
    // A reading dated ahead of the clock (the clock went back) is as untrusted as an old one.
    return codex === undefined ? Infinity : Math.abs(now - codex.readAt)
  }

  function routingInput(now: number) {
    return { mode, g: knownHeadroom(codex, config, now) ?? 0, headroomProblem: headroomCause(codex, config, now, codexProblem) }
  }

  function mainLoop(now: number) {
    const open = mode !== 'off' && (reading.fiveHour?.percentUsed ?? 0) < 90 && (knownHeadroom(codex, config, now) ?? 0) >= 0.5
    const limit = familyFact(mainModel, now)
    const reasons: HandOffReason[] = []
    if (open) {
      if (reading.fiveHour && pressure(state, reading) >= 0.3) reasons.push('pressure')
      if (limit) reasons.push('limit')
    }
    return { open, limit, reasons }
  }

  function status(now: number): string {
    return statusLine({
      mode,
      limits: views(now).filter(view => view.bucket.family === familyOf(mainModel) && view.bucket.family !== undefined || view.state === 'ahead' || view.state === 'full')
        .map(view => ({ label: view.bucket.label, percent: view.bucket.usedPercent, state: view.state })),
      u: reading.fiveHour?.percentUsed,
      F: forecast(state, reading, now),
      w: reading.sevenDay?.percentUsed,
      codexPercent: weeklyWindow(codex)?.usedPercent,
      codexAvailable: !!codex?.windows.length,
      codexStale: codex !== undefined && codexAge(now) > CODEX_MAX_AGE,
      P: pressure(state, reading),
      reserve: (reading.fiveHour?.percentUsed ?? 0) >= 90,
    })
  }

  function takeNotices(now = latestNow ?? 0, reminder?: Notice): Notice[] {
    notifyLimit(now)
    const { open, limit, reasons } = mainLoop(now)
    const queued: Notice[] = []
    if (pendingPressure && reasons.includes('pressure')) {
      queued.push({ text: pendingPressure })
      pendingPressure = undefined
      pressureNotified = true
    }
    if (pendingReserve) {
      queued.push({ text: pendingReserve })
      pendingReserve = undefined
    }
    queued.push(...background.takeNotices())
    for (const note of limitNotices) {
      if (open && familyOf(mainModel) === note.family && limit?.state === note.state) {
        queued.push({ text: limitNotice(limit) })
        limitNotified.add(note.family + ':' + note.state)
      }
    }
    limitNotices = []
    if (reminder) queued.push(reminder)
    queued.push(...contextNotices)
    contextNotices = []
    return queued
  }

  function endMessage(): StretchEnd | undefined {
    const row: StretchEnd | undefined = seq ? { kind: 'stretch-end', session: session ?? null, calls, reminders: seq } : undefined
    calls = 0
    last = 0
    seq = 0
    return row
  }

  function queueContext(tier: ContextNudge['tier'], context: number, threshold?: number): void {
    contextNotices.push({ text: contextNotice(tier, context, threshold),
      nudge: { kind: 'context', session: session ?? null, tier, context: Math.round(context) } })
  }

  function discardContext(): void {
    contextNotices = []
    tiers.estimating = false
    contextGeneration++
  }

  function setLockout(resetAtMs: number | undefined): void {
    if (resetAtMs !== undefined && Number.isFinite(resetAtMs)) {
      lockoutResetAt = Math.max(lockoutResetAt ?? -Infinity, resetAtMs)
    }
  }

  return {
    background,
    admission: (spawn, now) => background.admission(spawn, state, now),
    beginStops: now => background.beginStops(state, now),
    newConversation(nextSession, savedBackground) {
      session = nextSession
      background.newConversation(nextSession, savedBackground)
      pendingPressure = undefined
      pendingReserve = undefined
      pressureNotified = false
      reserveNotified = false
      limitNotified.clear()
      limitNotices = []
      endMessage()
      discardContext()
      tiers = { sent: 0, estimating: false }
    },

    setUsage(nextReading, problem, now) {
      usageAttempted = true
      // A probe that finished after a newer one carries the older reading; a held reading dated
      // ahead of the clock (the clock went back) is no reason to refuse a new one.
      if (nextReading && usage && nextReading.readAt < usage.readAt && usage.readAt - now <= 5 * 60000) return
      usage = nextReading
      usageProblem = shortProblem(problem)
      if (!usage) limitNotices = []
      notifyLimit(now)
    },

    usageAge,

    setMainModel(model, now) {
      mainModel = model
      notifyLimit(now)
    },

    measure(nextReading, now) {
      const nextState = updatePressure(state, nextReading, now, lockoutResetAt)
      if (nextState.windowResetsAt !== state.windowResetsAt) {
        pressureNotified = false
        reserveNotified = false
        pendingPressure = undefined
        pendingReserve = undefined
      }
      reading = nextReading
      state = nextState
      if (nextReading.fiveHour) background.measure(nextReading.fiveHour, state, now)
      notifyLimit(now)
      if ((reading.fiveHour?.percentUsed ?? 0) < 90 && pendingReserve) {
        pendingReserve = undefined
        reserveNotified = false
      }
      if (mode === 'off' || !reading.fiveHour) return
      const u = reading.fiveHour.percentUsed
      const P = pressure(state, reading)
      if (P >= 0.3 && !pressureNotified) {
        pendingPressure = pressureNotice({ u, F: forecast(state, reading, now), P })
      }
      if (u >= 90 && !reserveNotified) {
        pendingReserve = reserveNotice(u)
        reserveNotified = true
      }
    },

    setCodex(nextReading, problem, now = latestNow ?? nextReading?.readAt ?? 0) {
      latestNow = now
      if (nextReading && codex && nextReading.readAt < codex.readAt && codex.readAt - now <= 5 * 60000) return
      codexProblem = shortProblem(problem ?? nextReading?.problem)
      codex = nextReading === undefined ? undefined : { ...nextReading, problem: codexProblem }
    },

    setLockout,

    codexAge,

    needsCodex(call) {
      return mode !== 'off' && eligible(call, config).ok && fit(call).tier !== 'C'
    },

    route(call, now) {
      const eligibility = eligible(call, config)
      const P = pressure(state, reading)
      const family = subagentFamily(call.model, mainModel)
      const limit = family === undefined ? undefined : fact(familyViews(now).get(family))
      const input = routingInput(now)
      const record = (outcome: { eligible: boolean; tier?: Tier; tierReason?: string; handedOff: boolean; reason: string }): void => {
        const F = forecast(state, reading, now)
        const age = codexAge(now)
        lastRecord = mode === 'off' ? undefined : {
          session: session ?? null, mode, agent_type: call.subagent_type ?? null, model: call.model ?? null,
          main_model: mainModel ?? null, from_subagent: call.agentId !== undefined,
          description: call.description === undefined ? null : Array.from(call.description).slice(0, 100).join(''),
          brief_chars: call.prompt.length, eligible: outcome.eligible, tier: outcome.tier ?? null, tier_reason: outcome.tierReason ?? null,
          handed_off: outcome.handedOff, reason: outcome.reason,
          pressure: P, five_hour: reading.fiveHour?.percentUsed ?? null,
          forecast: F ?? null, seven_day: reading.sevenDay?.percentUsed ?? null,
          codex_headroom: input.g, codex_weekly: weeklyWindow(codex)?.usedPercent ?? null,
          codex_age_s: age === Infinity ? null : Math.round(age / 1000),
          limit: limit ? { label: limit.label, percent: limit.percent, state: limit.state } : null, brief_file: null,
        }
      }
      if (!eligibility.ok) {
        lastDecision = `last subagent call: stayed on Claude (${eligibility.reason})`
        record({ eligible: false, handedOff: false, reason: eligibility.reason })
        return undefined
      }
      const { tier, reason } = fit(call)
      const decision = decide({ tier, ...input })
      if (!decision.handOff || tier === 'C') {
        lastDecision = `last subagent call: stayed on Claude (${decision.reason})`
        record({ eligible: true, tier, tierReason: reason, handedOff: false, reason: decision.reason })
        return undefined
      }
      lastDecision = `last subagent call: handed to Codex (${reason})`
      record({ eligible: true, tier, tierReason: reason, handedOff: true, reason: decision.reason })
      return { tier, reason }
    },

    lastRecord: () => lastRecord,

    denial(route, call, cwd, now, decided, briefFile) {
      const { tier, reason } = route
      const delimiter = briefFile === undefined ? heredocDelimiter(call.prompt, now) : undefined
      const dispatchSession = decided.session ?? undefined
      const command = dispatchCommand({
        script, tier, dir: cwd, write: tier === 'A', worktree: call.isolation === 'worktree', session: dispatchSession,
        codexStopPercent: config.codexStopPercent, timeoutMinutes: config.timeoutMinutes, briefFile, delimiter,
      })
      const readings = {
        u: decided.five_hour ?? undefined, F: decided.forecast ?? undefined, codexPercent: decided.codex_weekly ?? undefined,
      }
      return denyText({ tier, reason, ...readings, command, saved: briefFile !== undefined, delimiter })
    },

    lastDecision: () => lastDecision,

    observeContext(context) {
      if (context === undefined) return
      if (context < 150000) {
        tiers = { sent: 0, estimating: false }
        return
      }
      if (mode === 'off' || tiers.estimating) return
      if (context >= 300000 && tiers.sent < 300000) {
        // Reserve the crossing before the hook waits for the local compaction estimate.
        const crossing = tiers
        crossing.estimating = true
        const generation = contextGeneration
        contextNotices = contextNotices.filter(note => note.nudge?.kind !== 'context' || note.nudge.tier !== 200000)
        return threshold => {
          if (generation !== contextGeneration) return
          crossing.sent = 300000
          crossing.estimating = false
          queueContext(300000, context, threshold)
        }
      }
      if (context >= 200000 && tiers.sent < 200000) {
        queueContext(200000, context)
        tiers.sent = 200000
      }
    },

    toolCall(tool, now = latestNow ?? 0, context) {
      if (!COUNTED_TOOLS.includes(tool)) return undefined
      calls += 1
      const interval = context === undefined ? config.stretchCalls
        : Math.min(config.stretchCalls, Math.max(6, Math.ceil(config.stretchContextBudget / context)))
      if (calls - last < interval) return undefined
      const { open, reasons, limit } = mainLoop(now)
      if (!open) return undefined
      last = calls
      seq++
      return { text: stretchReminder({ calls, context, limit, reasons, u: reading.fiveHour?.percentUsed, script, session, codexStopPercent: config.codexStopPercent }),
        nudge: { session: session ?? null, kind: 'stretch', reasons, calls, context: context === undefined ? null : Math.round(context), seq } }
    },

    takeNotices,

    endMessage,

    userPrompt(now) {
      endMessage()
      return takeNotices(now)
    },

    stopFailure(error) {
      if (error !== 'rate_limit' || !reading.fiveHour || reading.fiveHour.percentUsed < 95) return undefined
      const reset = reading.fiveHour.resetsAt
      setLockout(reset)
      return { resetAt: reset === undefined ? 'unknown' : new Date(reset).toISOString() }
    },

    setMode(nextMode) {
      mode = nextMode
      background.setMode(nextMode)
      if (mode === 'off') {
        discardContext()
        pendingPressure = undefined
        pendingReserve = undefined
        limitNotices = []
      }
    },

    status,

    describe(now) {
      const age = codexAge(now)
      const input = routingInput(now)
      const cause = input.headroomProblem
      const tiers = (['A', 'B'] as const).map(tier => {
        const decision = decide({ tier, ...input })
        return `tier ${tier} calls: ${decision.handOff ? 'handed to Codex' : `stay on Claude (${decision.reason})`}`
      })
      return [
        status(now),
        ...tiers,
        lastDecision,
        background.describe(state, now),
        `Codex headroom: ${input.g}${cause ? ` (${cause})` : ''}`,
        `Codex reading age: ${age === Infinity ? 'never read' : `${Math.round(age / 1000)} seconds`}`,
        ...limitLines(views(now).map(({ bucket, line, state }) => ({
          label: bucket.label, percent: bucket.usedPercent, line, state, ageSeconds: usageAge(now) / 1000,
        }))),
        ...(usageAttempted ? [`usage reading age: ${usageAge(now) === Infinity ? 'never read' : `${Math.round(usageAge(now) / 1000)} seconds`}${usageProblem ? ` (${usageProblem})` : ''}`] : []),
      ].join('\n')
    },
  }
}
