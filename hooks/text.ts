import { DEFAULTS } from './config'
import type { Mode } from './config'
import type { BucketState, HandOffReason, ShortWindow } from './policy'

export type LimitFact = { label: string; percent: number; line?: number; resetsAt?: number; state: 'ahead' | 'full' }

function windowReading(window: ShortWindow): string {
  const reset = window.resetsAt === undefined ? 'reset unknown' : 'resets at ' + new Date(window.resetsAt).toISOString()
  const pace = window.minutesLeft === undefined ? 'pace unknown'
    : `pace ${window.rate!.toFixed(2)} points/min, full in ${Math.max(0, Math.ceil(window.minutesLeft))} min`
  return `Claude 5h ${window.percentUsed}% used, ${reset}, ${pace}`
}

export function spawnDenial(window: ShortWindow, workflow: boolean): string {
  const resume = workflow ? ' The coordinator can resume the run after the reset (`resumeFromRunId`).' : ''
  return `${windowReading(window)}. crossfeed refuses new background Claude agents while the window is short; this agent did not start.${resume}`
}

export function paceWarning(window: ShortWindow, remindAboutTasks: boolean): string {
  return `crossfeed: ${windowReading(window)}. At this pace the 5-hour window will fill before reset.${remindAboutTasks ? ' Please keep a hand-off note.' : ''}`
}

export function shortWindowStatus(shedPercent: number, window: ShortWindow | 'missing' | 'expired-age' | 'expired-reset'): string {
  const prefix = `Claude 5h short window (shed line ${shedPercent}%): `
  if (window === 'missing') return prefix + 'unknown (no 5-hour reading)'
  if (window === 'expired-age') return prefix + 'unknown (reading without a reset expired after 10 minutes)'
  if (window === 'expired-reset') return prefix + 'unknown (reading expired at reset)'
  if (window.shed && window.pace) return prefix + 'short (shed and pace lines)'
  if (window.shed) return prefix + 'short (shed line)'
  return prefix + (window.pace ? 'short (pace line)' : 'not short')
}

export function breakerNotice(window: ShortWindow, task: { id: string; runId?: string }, outcome: 'stopped' | 'denied', reason?: string): string {
  const run = task.runId ? (outcome === 'stopped' ? ` (run ${task.runId}, resume via \`resumeFromRunId\` after reset)` : ` (run ${task.runId})`) : ''
  const detail = outcome === 'stopped' ? `Stopped task ${task.id}${run}.` : `TaskStop denied for task ${task.id}${run}. ${reason ?? 'Permission denied'}.`
  return `crossfeed: ${windowReading(window)}. ${detail} Please keep a hand-off note.`
}

export function shellQuote(s: string): string {
  return "'" + s.replace(/'/g, "'\\''") + "'"
}

export function heredocDelimiter(brief: string, now: number): string {
  const base = 'CROSSFEED_BRIEF_' + now.toString(36)
  let delimiter = base
  let counter = 0
  while (brief.includes(delimiter)) delimiter = base + '_' + ++counter
  return delimiter
}

function stopFlag(stop = DEFAULTS.codexStopPercent): string {
  return stop === DEFAULTS.codexStopPercent ? '' : ` --codex-stop ${stop}`
}

export function dispatchCommand(a: { script: string; dir: string; write: boolean; worktree: boolean; session?: string; timeoutMinutes?: number; briefFile?: string; delimiter?: string; codexStopPercent?: number }): string {
  const parts = ['python3', '-I', shellQuote(a.script), 'run', '--kind', 'subagent']
  parts.push('--dir', shellQuote(a.dir))
  if (a.write) parts.push('--write')
  if (a.worktree) parts.push('--worktree')
  if (a.session !== undefined) parts.push('--session', shellQuote(a.session))
  if (a.timeoutMinutes !== undefined && a.timeoutMinutes !== 30) parts.push('--timeout', String(a.timeoutMinutes))
  const brief = a.briefFile !== undefined ? '--brief-file ' + shellQuote(a.briefFile) : '<<' + shellQuote(a.delimiter ?? 'CROSSFEED_BRIEF_EOF')
  return `${parts.join(' ')}${stopFlag(a.codexStopPercent)} ${brief}`
}

export function denyText(a: { u?: number; F?: number; codexPercent?: number; command: string; saved: boolean; delimiter?: string }): string {
  const pace = a.F === undefined ? '' : `, on pace for ${Math.round(a.F)}%`
  const codex = a.codexPercent === undefined ? '' : `; Codex weekly ${Math.round(a.codexPercent)}%`
  const claude = a.u === undefined ? 'Claude 5h usage unknown' : `Claude 5h ${Math.round(a.u)}%${pace}`
  const why = `Why: ${claude}${codex}.`
  return [
    'crossfeed: run this on Codex instead of a Claude subagent.',
    why,
    a.saved ? 'The brief you just wrote is saved. Start this as a background Bash command:'
      : 'Start it as a background Bash command with the brief you just wrote, unchanged, as stdin:',
    a.command,
    ...(a.saved ? [] : ['<the brief>', a.delimiter ?? 'CROSSFEED_BRIEF_EOF']),
    'Add --write if the task must change files, drop it if not. Wait for the exit notification and do not poll. Check the result before you report it.',
  ].join('\n')
}

export const API_KEY_STATUS = 'CODEX_API_KEY is set. Codex jobs may be billed to that API key instead of the ChatGPT plan whose quota crossfeed shows.'
export const API_KEY_NOTICE = `crossfeed: ${API_KEY_STATUS} Tell the user before the first hand-off in this conversation.`

export function staticSection(script: string, codexStopPercent = DEFAULTS.codexStopPercent): string {
  const stop = stopFlag(codexStopPercent)
  return [
    '# crossfeed: handing work to Codex',
    'This session can hand self-contained work to the Codex CLI, which runs on a separate subscription. crossfeed watches both quotas and refuses a launch when Codex has no room.',
    '- When a subagent call is refused with a message that starts with "crossfeed:", run the command in that message. Do not retry the subagent.',
    '- Before your first command on each task, decide whether its core belongs on Codex. Do not wait for a reminder. Hand over substantial, self-contained execution that is worth writing a brief for and has a result you can check (run the tests and fix until they pass, a change across several files, a search or data analysis over many files): write a full brief and run it on Codex. Keep for yourself: talking with the user, design, architecture and UX decisions, steps that need tools only you have, work that takes a few quick commands, and edits under about 20 lines. A Claude model the user asked for, a reserve notice and a Codex stop take precedence.',
    '- Pass --stakes important when the owner says the work matters, its result will be published, or the work is hard to undo.',
    '- Launch heavy workflows one at a time while hand-offs are on.',
    `- Start a job as a background Bash command: \`python3 -I ${shellQuote(script)} run --kind task|review|research [--write]${stop}\` with the brief on stdin. \`task\` is execution; \`review\` and \`research\` are judgment, and crossfeed selects the model and effort from the role and stakes. You are notified when it exits. Never poll, sleep, or read its output early.`,
    '- A brief states the goal, the decisions already made, paths, constraints, the check command and the format of the answer. Codex sees none of this conversation.',
    `- Start an acceptance review with \`--kind review --artifact <id>\` and check its fixes with \`run --kind review --resume <job>${stop}\`. For other follow-up work, use \`run --resume <job>${stop}\` with the new instructions.`,
    '- While a write job runs, do not edit files in its directory.',
    `- A Codex result is a claim. Check it before you report it: after a write job, read the change list and run the check as \`python3 -I ${shellQuote(script)} check <job> -- <command>\`; after a read job that succeeded, verify its claims and record whether you used it as \`python3 -I ${shellQuote(script)} used <job> <yes|partly|no>\`.`,
    "- Exit code 75 means Codex is out of quota or at crossfeed's stop. For a review, the review did not run. Report it as not reviewed and rerun after the printed retry time, or after the Codex reset if no time is known. Do not review it yourself. For other jobs, do the work yourself.",
    '- Exit code 127 means the codex CLI was not found: do the work yourself and tell the user.',
  ].join('\n')
}

export function statusLine(a: {
  mode: Mode; u?: number; F?: number; w?: number;
  codexPercent?: number; codexAvailable?: boolean; codexStale?: boolean; P: number; reserve: boolean;
  limits?: { label: string; percent: number; state: BucketState }[];
}): string {
  if (a.mode === 'off') return 'crossfeed off'
  const parts = [`crossfeed ${a.mode}`]
  if (a.u !== undefined) {
    const pace = a.F === undefined ? '' : ` (pace ${Math.round(a.F)}%)`
    parts.push(`claude 5h ${Math.round(a.u)}%${pace}`)
  }
  if (a.w !== undefined) parts.push(`7d ${Math.round(a.w)}%`)
  for (const limit of a.limits ?? []) {
    if (limit.state === 'unknown') continue
    parts.push(`${limit.label.toLowerCase()} wk ${Math.round(limit.percent)}%${limit.state === 'ahead' || limit.state === 'full' ? ' ' + limit.state : ''}`)
  }
  const waiting = parts.length === 1 && a.codexPercent === undefined
  if (a.codexPercent !== undefined) parts.push(`codex wk ${Math.round(a.codexPercent)}%${a.codexStale ? ' stale' : ''}`)
  else if (!a.codexAvailable) parts.push('codex unavailable')
  else if (a.codexStale) parts.push('codex stale')
  parts.push(waiting ? 'waiting for a reading' : `pressure ${Math.round(a.P * 100) / 100}`)
  if (a.reserve) parts.push('reserve')
  return parts.join(' · ')
}

export function stretchReminder(a: { calls: number; context?: number; u?: number; script: string; session?: string; limit?: LimitFact; reasons: HandOffReason[]; codexStopPercent?: number }): string {
  const usage = a.limit
    ? `${a.limit.label} weekly ${Math.round(a.limit.percent)}% used, ${a.limit.state === 'full' ? 'limit used up' : 'ahead of pace'}.${a.u === undefined ? '' : ` Claude 5h ${Math.round(a.u)}%.`}`
    : a.u === undefined ? 'Claude 5h usage unknown.' : `Claude 5h ${Math.round(a.u)}%.`
  const session = a.session === undefined ? '' : ' --session ' + shellQuote(a.session)
  const command = `python3 -I ${shellQuote(a.script)} run --kind task${stopFlag(a.codexStopPercent)}${session}`
  const context = a.context === undefined ? '' : ` at about ${Math.floor(a.context / 1000)}k context`
  const detail = a.reasons.length ? '; ' + usage : '.'
  return `crossfeed: ${a.calls} main-loop tool calls since the last user prompt${context}${detail} Hand-offs are on (${a.reasons.join(', ') || 'context'}). Hand self-contained work to Codex with ${command} and the full brief on stdin. Add --write for work that should change project files. Start it as a background Bash command, wait for the exit notification, and check the result.`
}

export function contextNotice(context: number): string {
  return `crossfeed: the context is about ${Math.floor(context / 1000)}k tokens, and each main-loop request re-reads all of it. Saving the current item's state when it finishes and asking the user to /clear lets the next item start in a fresh conversation.`
}

export function pressureNotice(a: { u: number; F?: number; P: number }): string {
  const pace = a.F === undefined ? '' : `, on pace for ${Math.round(a.F)}%`
  return `crossfeed: Claude 5h ${Math.round(a.u)}%${pace}; pressure ${Math.round(a.P * 100) / 100}. Hand self-contained implementation, research and review work to Codex when it has headroom.`
}

export function reserveNotice(u: number): string {
  return `crossfeed: Claude 5h ${Math.round(u)}%; reserve. Please finish the current step, keep a hand-off note and start no new autonomous work.`
}


export function limitNotice(a: LimitFact): string {
  const reset = a.resetsAt === undefined ? undefined : new Date(a.resetsAt).toISOString().slice(0, 16).replace('T', ' ') + ' UTC'
  if (a.state === 'full') {
    return `crossfeed: ${a.label} weekly limit is used up (${Math.round(a.percent)}% used)${reset ? ` until ${reset}` : ''}. Hand self-contained execution to Codex when it has headroom.`
  }
  const pace = a.line === undefined ? 'ahead of pace' : `an even pace would be ${Math.round(a.line)}%`
  return `crossfeed: ${a.label} weekly ${Math.round(a.percent)}% used; ${pace}${reset ? ` (resets ${reset})` : ''}. Keep planning, decisions and review here; hand self-contained execution to Codex.`
}

export function limitLines(views: { label: string; percent: number; line?: number; state: BucketState; ageSeconds: number }[]): string[] {
  return views.map(view => `${view.label} weekly: ${Math.round(view.percent)}% used, even pace ${view.line === undefined ? 'unknown' : Math.round(view.line) + '%'}, ${view.state}, read ${Math.round(view.ageSeconds)} seconds ago`)
}
