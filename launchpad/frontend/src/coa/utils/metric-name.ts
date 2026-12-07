// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * A metric's name is its key: the last part of its address, what a grant's
 * list of allowed metrics and an exported file refer to, and, with the
 * synonyms, what a question is matched against. It cannot be changed once the
 * metric exists, so the form does not make one up: a name in another script
 * goes in the display label, and the words people ask with go in the synonyms.
 *
 * The rule is the metric service's for a metric created through it
 * (`MetricName` in `coa/models/src/main/smithy/metric-service.smithy`), written
 * down here a second time so the form can say it at the field; a test compares
 * the two. A metric that came in through an import may have a name outside it,
 * which is why the edit form does not check the name it shows.
 */
export const METRIC_NAME_RE = /^[a-zA-Z][a-zA-Z0-9_]{0,127}$/;
