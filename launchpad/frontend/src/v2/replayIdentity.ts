import { parseTimestamp } from "../lib/timestamps";

/** Whole minutes from `now` to `until`, never negative. */
export function minutesLeft(until: string | null | undefined, now: number = Date.now()): number | null {
  const end = parseTimestamp(until);
  return end ? Math.max(0, Math.floor((end.getTime() - now) / 60000)) : null;
}
