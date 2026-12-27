import { describe, expect, it } from 'vitest'
import { formatUk, ukTomorrow } from './time'

describe('formatUk', () => {
  it("UTC time remains unchanged in winter (GMT)", () => {
    expect(formatUk('2026-10-30T15:00:00Z')).toBe('Fri 15:00')
  })
  it ("adds 1 hour to UTC time in summer (BST)", () => {
    expect(formatUk('2026-10-23T23:30:00Z')).toBe('Sat 00:30')
  })
})


describe('ukTomorrow', () => {
  it.each([
    { name: 'a normal day', now: '2026-12-27T15:00:00Z', expected: '2026-12-28' },
    { name: 'the end of the year', now: '2026-12-31T15:00:00Z', expected: '2027-01-01' },
    { name: 'just after midnight in summer', now: '2026-06-20T23:30:00Z', expected: '2026-06-22' },
    { name: 'the day the clocks go back', now: '2026-10-24T23:30:00Z', expected: '2026-10-26' },
  ])('handles $name', ({ now, expected }) => {
    expect(ukTomorrow(new Date(now))).toBe(expected)
  })
})
