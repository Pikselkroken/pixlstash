import { describe, it, expect } from 'vitest'
import { computed, isReactive, ref } from 'vue'
import {
  getPictureStackId,
  groupCardsByStackId,
  indexCardsById,
  rawRows,
  normalizeStackIdValue,
  getStackPositionValue,
  getStackSmartScoreValue,
  compareStackOrder,
  sortStackMembers,
  selectNewestStackMember,
  buildStackLeaderMap,
  getStackBadgeCount,
  shouldShowStackBadge,
  stackBadgeTitle,
  moveStackMemberInOrder,
  stackOrdinal,
} from './stack.js'

describe('getPictureStackId', () => {
  it('returns stringified stack_id', () => {
    expect(getPictureStackId({ stack_id: 5 })).toBe('5')
  })

  it('falls back to stackId camelCase', () => {
    expect(getPictureStackId({ stackId: 3 })).toBe('3')
  })

  it('returns null when no stack id is present', () => {
    expect(getPictureStackId({})).toBeNull()
    expect(getPictureStackId(null)).toBeNull()
  })
})

describe('normalizeStackIdValue', () => {
  it('converts numeric-looking strings to numbers', () => {
    expect(normalizeStackIdValue('7')).toBe(7)
  })

  it('keeps non-numeric strings as strings', () => {
    expect(normalizeStackIdValue('abc')).toBe('abc')
  })

  it('returns null for null / undefined', () => {
    expect(normalizeStackIdValue(null)).toBeNull()
    expect(normalizeStackIdValue(undefined)).toBeNull()
  })
})

describe('getStackPositionValue', () => {
  it('returns numeric position from stack_position', () => {
    expect(getStackPositionValue({ stack_position: 2 })).toBe(2)
  })

  it('falls back to stackPosition camelCase', () => {
    expect(getStackPositionValue({ stackPosition: 1 })).toBe(1)
  })

  it('returns null for missing or non-finite values', () => {
    expect(getStackPositionValue({})).toBeNull()
    expect(getStackPositionValue({ stack_position: 'x' })).toBeNull()
    expect(getStackPositionValue(null)).toBeNull()
  })
})

describe('getStackSmartScoreValue', () => {
  it('returns smartScore when present', () => {
    expect(getStackSmartScoreValue({ smartScore: 0.8 })).toBeCloseTo(0.8)
  })

  it('falls back to smart_score snake_case', () => {
    expect(getStackSmartScoreValue({ smart_score: 0.5 })).toBeCloseTo(0.5)
  })

  it('returns 0 for missing or non-finite values', () => {
    expect(getStackSmartScoreValue({})).toBe(0)
    expect(getStackSmartScoreValue({ smartScore: NaN })).toBe(0)
  })
})

describe('compareStackOrder', () => {
  it('sorts by explicit stack_position first (ascending)', () => {
    const a = { stack_position: 1, score: 5 }
    const b = { stack_position: 0, score: 5 }
    expect(compareStackOrder(a, b)).toBeGreaterThan(0)
    expect(compareStackOrder(b, a)).toBeLessThan(0)
  })

  it('pushes items without position after those with position', () => {
    const withPos = { stack_position: 0 }
    const noPos = {}
    expect(compareStackOrder(noPos, withPos)).toBeGreaterThan(0)
  })

  it('falls back to score (descending) when positions are equal/absent', () => {
    const high = { score: 9 }
    const low = { score: 3 }
    expect(compareStackOrder(high, low)).toBeLessThan(0)
    expect(compareStackOrder(low, high)).toBeGreaterThan(0)
  })

  it('falls back to id (ascending) as final tiebreaker', () => {
    const a = { id: 10, score: 5 }
    const b = { id: 5, score: 5 }
    expect(compareStackOrder(a, b)).toBeGreaterThan(0)
  })
})

describe('sortStackMembers', () => {
  it('returns an empty array for non-array input', () => {
    expect(sortStackMembers(null)).toEqual([])
  })

  it('does not mutate the original array', () => {
    const members = [
      { id: 2, score: 3, stack_position: 1 },
      { id: 1, score: 3, stack_position: 0 },
    ]
    const original = [...members]
    sortStackMembers(members)
    expect(members).toEqual(original)
  })

  it('orders by stack_position ascending', () => {
    const members = [
      { id: 1, score: 5, stack_position: 2 },
      { id: 2, score: 5, stack_position: 0 },
      { id: 3, score: 5, stack_position: 1 },
    ]
    const sorted = sortStackMembers(members)
    expect(sorted.map((m) => m.id)).toEqual([2, 3, 1])
  })
})

describe('selectNewestStackMember', () => {
  it('returns null for empty/non-array input', () => {
    expect(selectNewestStackMember([])).toBeNull()
    expect(selectNewestStackMember(null)).toBeNull()
  })

  it('returns the member with the most recent created_at', () => {
    const members = [
      { id: 1, created_at: '2023-01-01T00:00:00Z' },
      { id: 2, created_at: '2024-06-01T00:00:00Z' },
      { id: 3, created_at: '2022-01-01T00:00:00Z' },
    ]
    expect(selectNewestStackMember(members).id).toBe(2)
  })

  it('selects the highest id when created_at timestamps are equal', () => {
    const ts = '2024-01-01T00:00:00Z'
    const members = [
      { id: 3, created_at: ts },
      { id: 7, created_at: ts },
      { id: 5, created_at: ts },
    ]
    expect(selectNewestStackMember(members).id).toBe(7)
  })
})

describe('buildStackLeaderMap', () => {
  it('returns a map from stackId to leading image id', () => {
    const images = [
      { id: 10, stack_id: 1, score: 9, stack_position: 0 },
      { id: 11, stack_id: 1, score: 3, stack_position: 1 },
      { id: 20, stack_id: 2, score: 7, stack_position: 0 },
    ]
    const leaders = buildStackLeaderMap(images)
    expect(leaders.get('1')).toBe('10')
    expect(leaders.get('2')).toBe('20')
  })

  it('ignores images with no stack id', () => {
    const images = [{ id: 5 }, { id: 10, stack_id: 3, stack_position: 0 }]
    const leaders = buildStackLeaderMap(images)
    expect(leaders.size).toBe(1)
  })

  it('picks the cover, not the first member in grid order (#3709)', () => {
    const images = [
      { id: 11, stack_id: 1, stack_position: 2 },
      { id: 12, stack_id: 1 },
      { id: 10, stack_id: 1, stack_position: 0 },
      { id: 13, stack_id: 1, stack_position: 1 },
    ]
    expect(buildStackLeaderMap(images).get('1')).toBe('10')
  })

  it('keeps the first member met when none has a position', () => {
    const images = [
      { id: 11, stack_id: 1 },
      { id: 10, stack_id: 1 },
    ]
    expect(buildStackLeaderMap(images).get('1')).toBe('11')
  })
})

describe('getStackBadgeCount', () => {
  it('returns stackCount when present', () => {
    expect(getStackBadgeCount({ stackCount: 4 })).toBe(4)
  })

  it('falls back to stack_count snake_case', () => {
    expect(getStackBadgeCount({ stack_count: 3 })).toBe(3)
  })

  it('returns 0 when absent or non-finite', () => {
    expect(getStackBadgeCount({})).toBe(0)
    expect(getStackBadgeCount(null)).toBe(0)
  })
})

describe('shouldShowStackBadge', () => {
  it('returns true only when count > 1', () => {
    expect(shouldShowStackBadge({ stackCount: 2 })).toBe(true)
    expect(shouldShowStackBadge({ stackCount: 1 })).toBe(false)
    expect(shouldShowStackBadge({ stackCount: 0 })).toBe(false)
  })
})

describe('stackBadgeTitle', () => {
  it('includes the count in the title string', () => {
    const title = stackBadgeTitle({ stackCount: 5 })
    expect(title).toContain('5')
  })

  it('returns empty string when count is <= 1', () => {
    expect(stackBadgeTitle({ stackCount: 1 })).toBe('')
    expect(stackBadgeTitle({})).toBe('')
  })
})

describe('moveStackMemberInOrder', () => {
  const order = ['10', '11', '12', '13']

  it('makes a picture the cover by moving it to the front', () => {
    expect(moveStackMemberInOrder(order, 12, 'cover')).toEqual(['12', '10', '11', '13'])
  })

  it('moves one step earlier and one step later', () => {
    expect(moveStackMemberInOrder(order, '12', 'earlier')).toEqual(['10', '12', '11', '13'])
    expect(moveStackMemberInOrder(order, '11', 'later')).toEqual(['10', '12', '11', '13'])
  })

  it('answers null for a step that changes nothing', () => {
    expect(moveStackMemberInOrder(order, '10', 'cover')).toBeNull()
    expect(moveStackMemberInOrder(order, '10', 'earlier')).toBeNull()
    expect(moveStackMemberInOrder(order, '13', 'later')).toBeNull()
    expect(moveStackMemberInOrder(order, '99', 'cover')).toBeNull()
  })

  it('leaves the order it was given alone', () => {
    const given = ['1', '2']
    moveStackMemberInOrder(given, '2', 'cover')
    expect(given).toEqual(['1', '2'])
  })
})

describe('stackOrdinal', () => {
  it('names a position the way the menu header reads it', () => {
    expect([1, 2, 3, 4, 11, 12, 13, 21, 22, 23, 111].map(stackOrdinal)).toEqual([
      '1st', '2nd', '3rd', '4th', '11th', '12th', '13th', '21st', '22nd', '23rd', '111th',
    ])
  })
})

// The grid's id indexes (ImageGrid's gridCardById and gridCardsByStackId).
describe('indexCardsById', () => {
  it('finds each card by its id as a string and skips cards with no id', () => {
    const a = { id: 1 }
    const b = { id: '2' }
    const byId = indexCardsById([a, b, { name: 'no id' }, null])
    expect([...byId.keys()]).toEqual(['1', '2'])
    expect(byId.get('1')).toBe(a)
    expect(byId.get('2')).toBe(b)
  })
})

describe('groupCardsByStackId', () => {
  it('groups stacked cards in grid order and skips unstacked ones', () => {
    const a = { id: 1, stack_id: 7 }
    const loose = { id: 2 }
    const b = { id: 3, stack_id: 7 }
    const c = { id: 4, stackId: 9 }
    const byStack = groupCardsByStackId([a, loose, b, c, { stack_id: 7 }])
    expect([...byStack.keys()]).toEqual(['7', '9'])
    expect(byStack.get('7')).toEqual([a, b])
    expect(byStack.get('9')).toEqual([c])
  })
})

// Passes over a whole library read plain rows (#4156).
describe('rawRows', () => {
  it('follows the list, with one dependency however many rows it has', () => {
    const rows = ref(Array.from({ length: 500 }, (_, i) => ({ id: i })))
    let tracked = 0
    const ids = computed(() => rawRows(rows.value).map((row) => row.id), {
      onTrack: () => (tracked += 1),
    })
    expect(ids.value).toHaveLength(500)
    // The ref and its array. Through the proxies it would be 500 and more.
    expect(tracked).toBeLessThan(5)

    rows.value[1] = { id: 'replaced' }
    expect(ids.value[1]).toBe('replaced')
    rows.value.push({ id: 'added' })
    expect(ids.value.at(-1)).toBe('added')
    rows.value = rows.value.slice(0, 2)
    expect(ids.value).toEqual([0, 'replaced'])
  })

  it('unwraps rows that were stored as proxies, and takes a missing list', () => {
    const rows = ref([{ id: 1 }, { id: 2 }])
    rows.value = rows.value.filter((row) => row.id === 2)
    expect(rawRows(rows.value).some(isReactive)).toBe(false)
    expect(rawRows(null)).toEqual([])
  })
})

describe('the card indexes', () => {
  it('hand out the reactive card, but depend on the list alone', () => {
    const cards = ref(Array.from({ length: 500 }, (_, i) => ({ id: i, stack_id: 1 })))
    for (const index of [indexCardsById, groupCardsByStackId]) {
      const keys = new Set()
      const built = computed(() => index(cards.value), {
        onTrack: ({ key }) => keys.add(key),
      })
      const card = [...built.value.values()].flat()[0]
      expect(isReactive(card)).toBe(true)
      expect(keys.has('id')).toBe(false)
      expect(keys.has('stack_id')).toBe(false)
    }
  })
})
