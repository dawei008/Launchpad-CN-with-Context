// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The questions the empty Playground offers to start with.
 *
 * Sample questions of a namespace are an optional file an operator publishes
 * (`/questions/<namespaceId>.json`, `use-example-questions`). Nothing in the
 * product writes that file, so in an environment where nobody did, the request
 * for it answers 404 on every visit and the page would have a bare input box.
 *
 * Where there is no such file the namespace's own metrics give the starters:
 * "What is <metric>?" for the first few. They are the questions the namespace
 * was set up to answer, and the person may read them (every role that may ask
 * may read metrics). A namespace without metrics, or a metrics list that cannot
 * be read, gives none, and the page then says in words what can be asked.
 */
import { useMemo } from "react";
import type { AppTranslate } from "../i18n/LocaleProvider";
import { useAppI18n } from "../i18n/LocaleProvider";
import {
  useExampleQuestionsState,
  type ExampleQuestion,
} from "./use-example-questions";
import { useListMetrics, type MetricDefinition } from "./use-metrics";

/** How many metrics become a starter. */
export const METRIC_STARTERS_MAX = 4;

/** One starter per metric, by the name a person reads (its label, else its name). */
export function metricStarters(
  metrics: readonly Pick<MetricDefinition, "name" | "label">[],
  t: AppTranslate,
): ExampleQuestion[] {
  const seen = new Set<string>();
  const starters: ExampleQuestion[] = [];
  for (const metric of metrics) {
    const name = (metric.label || metric.name || "").trim();
    if (!name || seen.has(name)) continue;
    seen.add(name);
    starters.push({ question: t("What is {metric}?", { metric: name }) });
    if (starters.length === METRIC_STARTERS_MAX) break;
  }
  return starters;
}

export function usePlaygroundStarters(namespaceId: string): ExampleQuestion[] {
  const { t } = useAppI18n();
  const published = useExampleQuestionsState(namespaceId);
  // Asked only once the file is known to be absent: published questions win.
  const wantMetrics = published.settled && published.questions.length === 0;
  const metrics = useListMetrics(wantMetrics ? namespaceId : "");
  const first = metrics.data?.pages[0]?.metrics;
  return useMemo(() => {
    if (published.questions.length > 0) return published.questions;
    return wantMetrics && first ? metricStarters(first, t) : [];
  }, [published.questions, wantMetrics, first, t]);
}
