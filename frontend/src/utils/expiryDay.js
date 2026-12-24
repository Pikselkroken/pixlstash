// The day a share link or access token ends on, picked in a date field.
//
// A date field gives a bare "2026-12-25". Both `new Date("2026-12-25")` and the
// server read that as a day in UTC, which starts and ends at another time for
// almost everyone. These read it as a day on this device.

/**
 * A moment's day on this device, in a date field's form.
 *
 * @param {Date} date
 * @returns {string} e.g. `2026-12-25`.
 */
function localDay(date) {
  const year = String(date.getFullYear()).padStart(4, "0");
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

/** The first day the share dialog offers: tomorrow. */
export function firstExpiryDay() {
  const date = new Date();
  date.setDate(date.getDate() + 1);
  return localDay(date);
}

/** The last day an expiry can have: a year from today. */
export function lastExpiryDay() {
  const date = new Date();
  date.setFullYear(date.getFullYear() + 1);
  return localDay(date);
}

/**
 * Why a chosen day cannot be used.
 *
 * @param {string|null} day - a date field's value.
 * @returns {string} the sentence to show, or `""` when the day is fine.
 */
export function expiryDayError(day) {
  if (!day) return "";
  if (day < localDay(new Date())) return "Expiry date must be in the future.";
  if (day > lastExpiryDay()) {
    return "Expiry date cannot be more than 1 year from now.";
  }
  return "";
}

/**
 * The last second of a chosen day on this device, for the server.
 *
 * @param {string|null} day - a date field's value.
 * @returns {string|null} an ISO time in UTC, or null when no day is chosen.
 */
export function expiryTime(day) {
  if (!day) return null;
  const [year, month, date] = day.split("-").map(Number);
  return new Date(year, month - 1, date, 23, 59, 59).toISOString();
}
