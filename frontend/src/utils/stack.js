/**
 * Pure utility functions for working with image stack data.
 * These functions operate only on plain image/stack objects and have no
 * dependency on Vue reactive state or component props.
 */

export function getPictureStackId(img) {
  const stackId = img?.stack_id ?? img?.stackId ?? null;
  if (stackId == null) return null;
  return String(stackId);
}

/**
 * The grid's cards by id, keyed by the id as a string. Cards with no id are
 * left out.
 * @param {Array<Object>} images
 * @returns {Map<string, Object>}
 */
export function indexCardsById(images) {
  const byId = new Map();
  for (const img of images || []) {
    if (img?.id != null) byId.set(String(img.id), img);
  }
  return byId;
}

/**
 * The grid's cards grouped by stack id, each group in grid order. Cards that
 * are not in a stack are left out.
 * @param {Array<Object>} images
 * @returns {Map<string, Array<Object>>}
 */
export function groupCardsByStackId(images) {
  const byStack = new Map();
  for (const img of images || []) {
    if (img?.id == null) continue;
    const stackId = getPictureStackId(img);
    if (!stackId) continue;
    const held = byStack.get(stackId);
    if (held) held.push(img);
    else byStack.set(stackId, [img]);
  }
  return byStack;
}

export function normalizeStackIdValue(stackId) {
  if (stackId === null || stackId === undefined) return null;
  const asNumber = Number(stackId);
  if (Number.isNaN(asNumber)) return String(stackId);
  return asNumber;
}

export function getStackPositionValue(img) {
  if (!img) return null;
  const raw = img.stack_position ?? img.stackPosition ?? null;
  if (raw == null) return null;
  const value = Number(raw);
  return Number.isFinite(value) ? value : null;
}

export function getStackSmartScoreValue(img) {
  const raw = img?.smartScore ?? img?.smart_score ?? null;
  if (raw == null) return 0;
  const value = Number(raw);
  return Number.isFinite(value) ? value : 0;
}

function getStackCreatedAtTs(img) {
  if (!img?.created_at) return 0;
  const ts = new Date(img.created_at).getTime();
  return Number.isFinite(ts) ? ts : 0;
}

export function compareStackOrder(a, b) {
  const posA = getStackPositionValue(a);
  const posB = getStackPositionValue(b);
  if (posA !== null || posB !== null) {
    if (posA === null) return 1;
    if (posB === null) return -1;
    if (posA !== posB) return posA - posB;
  }
  const scoreA = Number(a?.score ?? 0);
  const scoreB = Number(b?.score ?? 0);
  if (scoreA !== scoreB) return scoreB - scoreA;
  const smartA = getStackSmartScoreValue(a);
  const smartB = getStackSmartScoreValue(b);
  if (smartA !== smartB) return smartB - smartA;
  const dateA = getStackCreatedAtTs(a);
  const dateB = getStackCreatedAtTs(b);
  if (dateA !== dateB) return dateB - dateA;
  const idA = Number(a?.id ?? 0);
  const idB = Number(b?.id ?? 0);
  return idA - idB;
}

export function sortStackMembers(members) {
  if (!Array.isArray(members)) return [];
  return members.slice().sort(compareStackOrder);
}

export function selectNewestStackMember(members) {
  if (!Array.isArray(members) || members.length === 0) return null;
  return members.reduce((best, current) => {
    if (!best) return current;
    const bestTs = getStackCreatedAtTs(best);
    const currentTs = getStackCreatedAtTs(current);
    if (currentTs !== bestTs) {
      return currentTs > bestTs ? current : best;
    }
    const bestId = Number(best?.id ?? 0);
    const currentId = Number(current?.id ?? 0);
    return currentId > bestId ? current : best;
  }, null);
}

/**
 * The card each stack folds to: the member with the lowest stack_position,
 * which is the server's cover. The list is in grid-sort order, so the first
 * member met is the cover only by chance (#3709). Members without a position
 * rank after those with one; ties keep the first met.
 */
export function buildStackLeaderMap(images) {
  const leaders = new Map();
  const bestPosition = new Map();
  for (const img of images) {
    const stackId = getPictureStackId(img);
    if (!stackId || img?.id == null) continue;
    const position = getStackPositionValue(img) ?? Infinity;
    if (!leaders.has(stackId) || position < bestPosition.get(stackId)) {
      leaders.set(stackId, String(img.id));
      bestPosition.set(stackId, position);
    }
  }
  return leaders;
}

export function getStackBadgeCount(img) {
  const count = Number(img?.stackCount ?? img?.stack_count ?? 0);
  return Number.isFinite(count) ? count : 0;
}

export function shouldShowStackBadge(img) {
  return getStackBadgeCount(img) > 1;
}

export function stackBadgeTitle(img) {
  const count = getStackBadgeCount(img);
  if (count <= 1) return '';
  return `Stack of ${count} images`;
}

export function buildStackReorderedMembers(stackItems, orderedIds, stackCount) {
  const byId = new Map(
      stackItems.filter((item) => item && item.id != null)
          .map((item) => [String(item.id), item]),
  );
  return orderedIds
      .map((id, idx) => {
        const item = byId.get(String(id));
        if (!item) return null;
        const next = {...item, stack_position: idx};
        if (idx === 0 && stackCount > 0) {
          next.stackCount = stackCount;
        } else {
          if (next.stackCount !== undefined) delete next.stackCount;
          if (next.stack_count !== undefined) delete next.stack_count;
        }
        return next;
      })
      .filter(Boolean);
}

export function applyStackOrderToList(source, stackId, orderedMembers) {
  if (!Array.isArray(source) || !source.length) return source;
  const result = [];
  let inserted = false;
  for (const item of source) {
    if (getPictureStackId(item) !== stackId) {
      result.push(item);
      continue;
    }
    if (inserted) continue;
    result.push(...orderedMembers);
    inserted = true;
  }
  return result;
}

/**
 * A stack's order after one step of Make cover / Move earlier / Move later.
 *
 * @param {Array<string>} orderedIds - the stack's members, cover first.
 * @param {string} id - the picture to move.
 * @param {"cover"|"earlier"|"later"} where
 * @returns {Array<string>|null} the new order, or null when the step is a no-op
 *   (the cover made cover, the first moved earlier, the last moved later) or
 *   the picture is not in the stack.
 */
export function moveStackMemberInOrder(orderedIds, id, where) {
  const ids = Array.isArray(orderedIds) ? orderedIds.map(String) : [];
  const key = String(id);
  const from = ids.indexOf(key);
  if (from === -1) return null;
  const to = where === 'cover' ? 0 : where === 'earlier' ? from - 1 : from + 1;
  if (to === from || to < 0 || to >= ids.length) return null;
  ids.splice(from, 1);
  ids.splice(to, 0, key);
  return ids;
}

/** "1st", "2nd", "3rd", "11th", "22nd": where a picture sits in its stack. */
export function stackOrdinal(n) {
  const value = Number(n);
  const tens = value % 100;
  if (tens >= 11 && tens <= 13) return `${value}th`;
  const suffix = { 1: 'st', 2: 'nd', 3: 'rd' }[value % 10] || 'th';
  return `${value}${suffix}`;
}
