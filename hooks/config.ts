export type Mode = 'auto' | 'off'

export type Config = {
  mode: Mode
  eligibleTypes: string[]
  stretchContextBudget: number
  stretchCalls: number
  codexStopPercent: number
  shedPercent: number
  timeoutMinutes: number
}

export const DEFAULTS: Config = {
  mode: 'auto',
  eligibleTypes: ['general-purpose', 'claude'],
  stretchContextBudget: 3000000,
  stretchCalls: 12,
  codexStopPercent: 85,
  shedPercent: 85,
  timeoutMinutes: 30,
}

function positiveNumber(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : fallback
}

export function toConfig(options: Record<string, unknown> | undefined): Config {
  const values = options ?? {}
  return {
    mode: values.mode === 'off' ? 'off' : 'auto',
    eligibleTypes: typeof values.eligibleTypes === 'string'
      ? values.eligibleTypes.split(',').map(type => type.trim()).filter(type => type.length > 0)
      : [...DEFAULTS.eligibleTypes],
    stretchContextBudget: positiveNumber(values.stretchContextBudget, DEFAULTS.stretchContextBudget),
    stretchCalls: positiveNumber(values.stretchCalls, DEFAULTS.stretchCalls),
    codexStopPercent: typeof values.codexStopPercent === 'number' && values.codexStopPercent > 0 && values.codexStopPercent <= 100
      ? values.codexStopPercent : DEFAULTS.codexStopPercent,
    shedPercent: typeof values.shedPercent === 'number' && values.shedPercent > 0 && values.shedPercent <= 100
      ? values.shedPercent : DEFAULTS.shedPercent,
    timeoutMinutes: positiveNumber(values.timeoutMinutes, DEFAULTS.timeoutMinutes),
  }
}
