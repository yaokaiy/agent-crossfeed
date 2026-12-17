import { readFileSync, writeFileSync } from 'node:fs'
import { DEFAULTS } from '../../hooks/config.ts'
import {
  bucketState, codexStop, decide, familyOf, fit, headroomCause, INITIAL_PRESSURE, knownHeadroom, shortWindow,
} from '../../hooks/policy.ts'

const now = 1_800_000_000_000
const minute = 60_000
const week = 10080 * minute
const cases = []

function add(fn, input, expected) {
  cases.push({ fn, input, expected })
}

function fitCases() {
  const design = [
    'design', 'architect', 'architecture', 'ux', 'ui', 'frontend', 'front-end', 'front end',
    'css', 'styling', 'layout', 'look and feel', 'naming', 'brainstorm', 'brainstorming',
  ]
  const checks = [
    'pytest', 'unittest', 'npm test', 'npm run test', 'pnpm test', 'pnpm run test', 'yarn test',
    'cargo test', 'go test', 'make test', 'make check', 'tox', 'jest', 'vitest', 'mvn test',
    'gradle test', 'ctest', 'rspec', 'claude plugin test',
  ]
  const work = [
    'implement', 'implementing', 'refactor', 'refactoring', 'migrate', 'rename', 'port', 'convert',
    'fix failing', 'fix broken', 'fix the failing', 'fixing the broken', 'make pass',
    'make the suite pass', 'reproduce', 'bisect', 'triage', 'log', 'logs', 'flaky', 'upgrade', 'bump',
  ]
  const prompts = new Set([''])
  for (const [words, context] of [
    [design, 'implement; pytest; '], [checks, 'implement; '], [work, 'pytest; '],
  ]) {
    for (const word of words) {
      prompts.add(word)
      prompts.add(context + word)
      prompts.add(context + word[0].toUpperCase() + word.slice(1))
      // Vary each boundary independently: stems such as architect\w* can consume a suffix.
      for (const neighbour of ['x', '7', '_', '-', 'é', 'ß', 'K', 'ſ', 'İ', 'ı']) {
        prompts.add(context + neighbour + word)
        prompts.add(context + word + neighbour)
        prompts.add(context + neighbour + word + neighbour)
      }
    }
  }
  // Non-ASCII lookalikes inside tokens distinguish ASCII regexp folding from Unicode folding.
  for (const prompt of ['deſign', 'uİ', 'uı', 'implement; maKe test', 'pytest; flaKy',
    'pytest; reproduc', 'pytest; migrat']) prompts.add(prompt)
  for (const separator of ['\r', '\n', '\u2028', '\u2029']) {
    prompts.add('pytest; make one' + separator + 'two pass')
    prompts.add('implement' + separator + 'pytest')
  }
  for (const gap of ['😀'.repeat(19) + 'x', '😀'.repeat(20), '😀'.repeat(20) + 'x']) {
    prompts.add('pytest; make ' + gap + ' pass')
  }
  for (const padding of [292, 293, 294, 298, 299]) {
    prompts.add(' '.repeat(padding) + '😀design; implement; pytest')
  }
  prompts.add(' '.repeat(301) + 'implement; pytest')
  for (const prompt of prompts) {
    const input = { description: '', prompt }
    add('fit', input, fit(input))
  }
  for (const input of [
    { description: 'design', prompt: 'implement; pytest' },
    { description: 'implement', prompt: 'pytest' },
    { description: 'pytest', prompt: 'implement' },
    { prompt: 'implement; pytest' },
  ]) add('fit', input, fit(input))
}

function codexCases() {
  function headroom(codex, codexStopPercent) {
    add('knownHeadroom', { codex, codexStopPercent, now },
      knownHeadroom(codex, { ...DEFAULTS, codexStopPercent }, now))
  }

  const stops = [0.1, 85, 90, 99.9, 100]
  for (const minutes of [300, 360, 361, 1440, 10080, 1e308]) {
    const length = minutes * minute
    // The last length overflows JS milliseconds. Keep all reset timestamps finite and exact.
    const offsets = [undefined, -1, 0, 1, ...(Number.isFinite(length) ? [length / 2, length, length + 1] : [])]
    for (const offset of offsets) {
      const resetsAt = offset === undefined ? undefined : now + offset
      for (const codexStopPercent of stops) {
        const window = { minutes, usedPercent: 0, resetsAt }
        const stop = codexStop(window, { ...DEFAULTS, codexStopPercent }, now)
        add('codexStop', { window, codexStopPercent, now }, stop)
        for (const usedPercent of [stop - 0.001, stop, stop + 0.001]) {
          if (usedPercent > 100) continue
          headroom({ windows: [{ ...window, usedPercent }], readAt: now, limitReached: false }, codexStopPercent)
        }
      }
    }
  }

  const short = { minutes: 300, usedPercent: 20 }
  const long = { minutes: 10080, usedPercent: 80 }
  headroom(undefined, 85)
  const refusal = { windows: [], readAt: now, limitReached: true }
  add('headroomCause', { codex: refusal, codexStopPercent: 85, now }, headroomCause(refusal, DEFAULTS, now))
  for (const limitReached of [false, true]) {
    headroom({ windows: [], readAt: now, limitReached }, 85)
    for (const age of [-15 * minute - 1, -15 * minute, -15 * minute + 1, 0,
      15 * minute - 1, 15 * minute, 15 * minute + 1]) {
      headroom({ windows: [long], readAt: now - age, limitReached }, 85)
    }
  }
  const pairs = [
    [short, long], [{ ...short, usedPercent: 90 }, long], [short, { ...long, usedPercent: 85 }],
    [{ ...short, usedPercent: 90, resetsAt: now }, long], [short, { ...long, usedPercent: 85, resetsAt: now }],
  ]
  for (const [a, b] of pairs) {
    for (const windows of [[a, b], [b, a]]) headroom({ windows, readAt: now, limitReached: false }, 85)
  }
}

function decisionCases() {
  for (const tier of ['B', 'C']) {
    for (const mode of ['off', 'auto']) {
      for (const g of [0, 0.000001, 0.5, 1]) {
        const input = { tier, g, mode }
        add('decide', input, decide(input).handOff)
      }
    }
  }
}

function shortWindowCases() {
  function sample(observed, shedPercent) {
    const result = shortWindow(INITIAL_PRESSURE, observed, now, shedPercent)
    add('shortWindow', { observed, now, shedPercent }, { present: result !== undefined, shed: result?.shed })
  }
  sample(undefined, 85)
  for (const shedPercent of [0.1, 85, 90, 99.9, 100]) {
    for (const percentUsed of [shedPercent - 0.01, shedPercent, shedPercent + 0.01]) {
      if (percentUsed > 100) continue
      sample({ percentUsed, at: now }, shedPercent)
    }
  }
  for (const resetsAt of [undefined, now - 1, now, now + 1]) {
    for (const age of [10 * minute - 1, 10 * minute, 10 * minute + 1]) {
      sample({ percentUsed: 85, resetsAt, at: now - age }, 85)
    }
  }
}

function bucketCases() {
  function sample(usedPercent, readAt, resetsAt, sevenDayResetsAt) {
    const bucket = { label: 'Opus', usedPercent, resetsAt }
    add('bucketState', { bucket, readAt, now, sevenDayResetsAt },
      bucketState(bucket, readAt, now, sevenDayResetsAt).state)
  }
  for (const line of [0, 50, 75, 87.5]) {
    const reset = now + week * (1 - line / 100)
    for (const used of [line + 4.99, line + 5, line + 5.01]) {
      sample(used, now, reset)
      sample(used, now, undefined, reset)
    }
  }
  for (let used = 79; used <= 100; used++) sample(used, now)
  for (const age of [-5 * minute - 1, -5 * minute, -5 * minute + 1,
    20 * minute - 1, 20 * minute, 20 * minute + 1]) sample(100, now - age, now + week)
  for (const reset of [now - 1, now, now + 1]) {
    sample(100, now, reset, now + week)
    sample(100, now, undefined, reset)
  }
  sample(20, now, now + week, now - 1)
}

fitCases()
codexCases()
decisionCases()
shortWindowCases()
bucketCases()
for (const model of [undefined, '', 'inherit', 'gpt-6', 'claude-FaBLe-5', 'OPUS', 'Sonnet[1m]',
  'claude-haiku', 'sonnet-opus']) add('familyOf', { model }, familyOf(model))
for (const key of ['codexStopPercent', 'shedPercent']) add(key, {}, DEFAULTS[key])

// One case per line keeps diffs readable and lets a consumer locate a failing input.
const lines = cases.map(row => '    ' + JSON.stringify(row, (_key, value) => value === undefined ? null : value))
const content = '{\n  "version": 1,\n  "cases": [\n' + lines.join(',\n') + '\n  ]\n}\n'
const file = new URL('./policy-v1.json', import.meta.url)
if (process.argv.includes('--check')) {
  let current
  try {
    current = readFileSync(file, 'utf8')
  } catch (error) {
    if (!(error instanceof Error && 'code' in error && error.code === 'ENOENT')) throw error
  }
  if (current !== content) {
    console.error('policy-v1.json is missing or stale. Run node tests/conformance/generate.mjs.')
    process.exitCode = 1
  }
} else {
  writeFileSync(file, content)
}
