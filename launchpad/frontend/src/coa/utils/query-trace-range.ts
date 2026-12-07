// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { isoFromMs, parseTimestamp } from "../../lib/timestamps";

/**
 * Time range of the query history list. The picker holds either a relative
 * range ("last 24 hours") or two absolute instants; the server takes `from`
 * and `to` as ISO 8601 with a zone, so both become UTC instants here.
 */
import type { DateRangePickerProps } from "@cloudscape-design/components/date-range-picker";

export const DEFAULT_TIME_RANGE: DateRangePickerProps.RelativeValue = {
  type: "relative",
  amount: 24,
  unit: "hour",
  key: "last-24-hours",
};

const UNIT_MS: Readonly<Record<string, number>> = {
  second: 1000,
  minute: 60 * 1000,
  hour: 60 * 60 * 1000,
  day: 24 * 60 * 60 * 1000,
  week: 7 * 24 * 60 * 60 * 1000,
};

export interface ResolvedTimeRange {
  from: string;
  to: string;
}

function toInstant(value: string): Date | undefined {
  return parseTimestamp(value) ?? undefined;
}

/**
 * `from` / `to` for a picker value, or `undefined` when the value cannot be
 * read as a range (a unit this page does not offer, an unparsable date, or a
 * start after the end).
 *
 * A relative range ends at `now` and is resolved when the filters are
 * applied, not per page: the server requires a page token to come back with
 * the `from` and `to` that produced it.
 */
export function resolveTimeRange(
  value: DateRangePickerProps.Value | null,
  now: Date,
): ResolvedTimeRange | undefined {
  if (!value) return undefined;
  if (value.type === "relative") {
    const unit = UNIT_MS[value.unit];
    if (!unit || !(value.amount > 0)) return undefined;
    return {
      from: isoFromMs(now.getTime() - value.amount * unit),
      to: now.toISOString(),
    };
  }
  const start = toInstant(value.startDate);
  const end = toInstant(value.endDate);
  if (!start || !end || start.getTime() > end.getTime()) return undefined;
  return { from: start.toISOString(), to: end.toISOString() };
}
