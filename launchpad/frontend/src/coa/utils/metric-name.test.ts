// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { METRIC_NAME_RE } from "./metric-name";

describe("METRIC_NAME_RE", () => {
  it.each(["monthly_revenue", "m", "Revenue2024", "a".repeat(128)])(
    "takes %s",
    (name) => {
      expect(METRIC_NAME_RE.test(name)).toBe(true);
    },
  );

  it.each([
    ["Chinese", "月度收入"],
    ["Chinese after a letter", "revenue_月度"],
    ["a leading digit", "2024_revenue"],
    ["a leading underscore", "_revenue"],
    ["a hyphen", "monthly-revenue"],
    ["a space", "monthly revenue"],
    ["129 characters", "a".repeat(129)],
    ["nothing", ""],
  ])("refuses %s", (_case, name) => {
    expect(METRIC_NAME_RE.test(name)).toBe(false);
  });
});

// The rule is the metric service's, written down a second time. If the two
// differ, the form refuses a name the service takes or sends one it refuses.
describe("the rule is the metric service's", () => {
  it("is the pattern and the length of MetricName in the model", () => {
    const model = readFileSync(
      resolve(
        __dirname,
        "../../../../../coa/models/src/main/smithy/metric-service.smithy",
      ),
      "utf8",
    );
    const declared = model.match(
      /@pattern\("([^"]+)"\)\s*\n@length\(min: (\d+), max: (\d+)\)\s*\nstring MetricName\b/,
    );
    expect(declared).not.toBeNull();
    const [, pattern, min, max] = declared!;
    expect(METRIC_NAME_RE.source).toBe(pattern);
    // The pattern's own bounds are the declared length.
    expect(METRIC_NAME_RE.test("a".repeat(Number(min)))).toBe(true);
    expect(METRIC_NAME_RE.test("a".repeat(Number(max)))).toBe(true);
    expect(METRIC_NAME_RE.test("a".repeat(Number(max) + 1))).toBe(false);
  });
});
