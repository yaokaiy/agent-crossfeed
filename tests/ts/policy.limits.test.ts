import { expect, test } from 'claude-code/testing'
import * as policy from '../../hooks/policy'

const NOW = 1794902400000
const MINUTE = 60000
const DAY = 1440 * MINUTE
const bucket = { label: 'Fable', family: 'fable' as const, usedPercent: 62, resetsAt: NOW + 4.5 * DAY }

test('familyOf maps every form', async () => {
  for (const [model, family] of [
    ['fable', 'fable'], ['claude-fable-5-2', 'fable'], ['Fable 5.2', 'fable'], ['fable[1m]', 'fable'],
    ['opus', 'opus'], ['claude-opus-5-5', 'opus'], ['claude-sonnet-5-5', 'sonnet'], ['haiku', 'haiku'],
    ['inherit', undefined], ['', undefined], [undefined, undefined], ['gpt-6-astra', undefined],
  ] as const) expect(policy.familyOf(model)).toBe(family)
})

test('bucketState follows the even-pace line and freshness boundaries', async () => {
  for (const [usedPercent, state] of [[40, 'ok'], [40.8, 'ahead'], [100, 'full'], [104, 'full']] as const) {
    const view = policy.bucketState({ ...bucket, usedPercent }, NOW, NOW)
    expect(view.state).toBe(state)
    expect(Math.abs((view.line ?? 0) - 100 * 2.5 / 7) < 0.00001).toBe(true)
  }
  for (const [usedPercent, state] of [[79, 'ok'], [80, 'ahead']] as const) {
    expect(policy.bucketState({ ...bucket, usedPercent, resetsAt: undefined }, NOW, NOW)).toEqual({ state, line: undefined })
  }
  for (const [offset, state] of [[-21 * MINUTE, 'unknown'], [6 * MINUTE, 'unknown'], [-20 * MINUTE, 'ahead'], [5 * MINUTE, 'ahead']] as const) {
    expect(policy.bucketState(bucket, NOW + offset, NOW).state).toBe(state)
  }
  expect(policy.bucketState({ ...bucket, resetsAt: NOW - DAY }, NOW, NOW).line).toBe(100)
  expect(policy.bucketState({ ...bucket, resetsAt: NOW + 9 * DAY }, NOW, NOW).line).toBe(0)
  expect(policy.bucketState({ ...bucket, resetsAt: undefined }, NOW, NOW, bucket.resetsAt)).toEqual(policy.bucketState(bucket, NOW, NOW))
  expect(policy.bucketState(bucket, NOW, NOW, NOW + DAY)).toEqual(policy.bucketState(bucket, NOW, NOW))
  const line = policy.bucketState(bucket, NOW, NOW).line!
  expect(policy.bucketState({ ...bucket, usedPercent: line + 5 }, NOW, NOW).state).toBe('ahead')
  expect(policy.bucketState({ ...bucket, usedPercent: line + 5 - 0.0001 }, NOW, NOW).state).toBe('ok')
})

test('subagentFamily resolves only inherited calls through the parent', async () => {
  expect(policy.subagentFamily(undefined, 'claude-fable-5-2')).toBe('fable')
  expect(policy.subagentFamily('inherit', 'claude-fable-5-2')).toBe('fable')
  expect(policy.subagentFamily('opus', 'claude-fable-5-2')).toBe('opus')
  expect(policy.subagentFamily('', undefined)).toBe(undefined)
})

for (const resetOffset of [-MINUTE, 0, MINUTE]) {
  test(`ended weekly readings stop steering at reset offset ${resetOffset}`, async () => {
    const ended = { ...bucket, usedPercent: 100, resetsAt: NOW + resetOffset }
    const view = { bucket: ended, ...policy.bucketState(ended, NOW - 2 * MINUTE, NOW) }
    expect(view.state).toBe(resetOffset <= 0 ? 'unknown' : 'full')
    if (resetOffset <= 0) expect(view.line).toBe(100)
    expect(policy.bucketState({ ...ended, resetsAt: undefined }, NOW - 2 * MINUTE, NOW, ended.resetsAt)).toEqual({ state: view.state, line: view.line })
  })
}
