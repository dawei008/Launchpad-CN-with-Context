// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/** Converts grant-override editor rows into the canonical wire shape. */

/**
 * A single editable column-denylist row, as used by the `ColumnDenylistEditor`
 * UI. Kept structurally compatible with the component's `ColumnDenylistRow`.
 */
export interface ColumnDenylistRowValue {
  table: string;
  columns: string[];
}

/**
 * Converts editor rows into the canonical wire map (`Record<string, string[]>`).
 *
 * The table name is trimmed and each column is trimmed; rows with a blank
 * table name are dropped, and duplicate columns are removed (first occurrence
 * wins).
 *
 * A row that names a table and no column is kept, as an entry with no column:
 * it is how a registered view is opened to a principal with a column denylist
 * (the view needs an entry of its own, which may deny nothing).
 *
 * Rows that name the same table add up. A later row never lifts what an
 * earlier one denies, as the grants of one principal add up on the server.
 */
export function columnDenylistRowsToMap(
  rows: ColumnDenylistRowValue[],
): Record<string, string[]> {
  const out: Record<string, string[]> = {};
  for (const { table, columns } of rows) {
    const trimmedTable = table.trim();
    if (!trimmedTable) continue;
    const cols = columns.map((c) => c.trim()).filter(Boolean);
    out[trimmedTable] = Array.from(
      new Set([...(out[trimmedTable] ?? []), ...cols]),
    );
  }
  return out;
}
