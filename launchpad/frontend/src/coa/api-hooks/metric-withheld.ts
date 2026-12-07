// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import type { MetricDefinition } from "./use-metrics";

/**
 * Whether the server withheld this metric's definition (its SQL dialects and
 * source table) from the caller, which it does for a role without
 * source-schema visibility or when it cannot evaluate that right.
 *
 * A stored metric always has both (create validation requires them), so both
 * missing at once can only mean they were withheld.
 */
export function isMetricDefinitionWithheld(
  m: Pick<MetricDefinition, "expression" | "sourceTable">,
): boolean {
  return (m.expression?.dialects ?? []).length === 0 && !m.sourceTable;
}

/**
 * Whether the server withheld this metric's expression alone, which it does
 * for a caller whose grant on the data domain carries a table or column
 * restriction: the text of an expression may hold a value the restriction
 * keeps from them. The names (the source table) are still there.
 *
 * A stored metric always has at least one dialect, so none at all beside a
 * source table can only mean the expression was withheld.
 */
export function isMetricExpressionWithheld(
  m: Pick<MetricDefinition, "expression" | "sourceTable">,
): boolean {
  return (m.expression?.dialects ?? []).length === 0 && !!m.sourceTable;
}
