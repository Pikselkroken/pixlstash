// The star keys (#2139): a digit rates only when it is pressed on its own, so
// Ctrl+2 no longer sets two stars.
//
// The digit is read by POSITION (`e.code`), never by character: a French
// layout needs Shift for the digits themselves, and macOS Option+digit types a
// symbol.

import { isApplePlatform } from "./shortcutHints";

/**
 * The digit under the pressed key, by position: `Digit0`-`Digit9` and the
 * numpad while it types digits. Falls back to `e.key` only when the event
 * carries no code at all.
 *
 * @param {KeyboardEvent} e
 * @returns {number|null}
 */
export function digitFromEvent(e) {
  const code = e?.code || "";
  const typedDigit = /^[0-9]$/.test(e?.key || "");
  const match = /^(?:Digit|Numpad)([0-9])$/.exec(code);
  // With Num Lock off a numpad key is an arrow, Home or End: the code still
  // says Numpad4, but the key it types is no digit.
  if (match && (code.startsWith("Digit") || typedDigit)) return Number(match[1]);
  if (!code && typedDigit) return Number(e.key);
  return null;
}

/**
 * The letter a press types, lower case, whatever is held and with Caps Lock
 * on or off. By character, unlike the digits: a letter key is the one that
 * carries the letter, on every layout.
 *
 * @param {KeyboardEvent} e
 * @returns {string|null}
 */
export function letterFromEvent(e) {
  const key = e?.key || "";
  return /^[a-z]$/i.test(key) ? key.toLowerCase() : null;
}

/**
 * The letter of a press with no modifier held.
 *
 * @param {KeyboardEvent} e
 * @returns {string|null} null when a modifier is held or it is no letter.
 */
export function bareLetter(e) {
  if (e.ctrlKey || e.shiftKey || e.altKey || e.metaKey) return null;
  return letterFromEvent(e);
}

/**
 * The digit of a press with no modifier held, for the star keys.
 *
 * @param {KeyboardEvent} e
 * @returns {number|null} 0-9, or null when a modifier is held or it is no digit.
 */
export function bareDigit(e) {
  if (e.ctrlKey || e.shiftKey || e.altKey || e.metaKey) return null;
  return digitFromEvent(e);
}

/**
 * Whether Ctrl, Alt or Meta is held as a chord. AltGr is no chord: it types a
 * character, such as `[` (AltGr+8 on a German layout). Windows sends AltGr as
 * Ctrl+Alt, so Chromium sets both flags with it, and marks the press with the
 * AltGraph modifier state. A Mac types these characters with Option, which
 * Chromium and Safari report as Alt alone, so Option alone is no chord there.
 * AltGr or Option pressed by itself types nothing and stays a chord.
 *
 * For a shortcut read by character (`e.key`). A real Ctrl+[ or Ctrl+Alt+[
 * carries no AltGraph state and still counts as a chord.
 *
 * @param {KeyboardEvent} e
 * @returns {boolean}
 */
export function chordHeld(e) {
  if (e.metaKey) return true;
  const types = e.key?.length === 1;
  if (types && e.getModifierState?.("AltGraph")) return false;
  return Boolean(e.ctrlKey || (e.altKey && !(types && isApplePlatform())));
}
