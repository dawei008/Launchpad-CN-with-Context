// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { useEffect, useState } from "react";

/** A single sample prompt shown on the empty playground. */
export interface ExampleQuestion {
  /** Short chip label. Falls back to `question` when omitted. */
  label?: string;
  /** Full natural-language query sent to the serve layer on click. */
  question: string;
  /** Optional tier hint (e.g. "T1", "T2", "T3") — display only. */
  tier?: string;
  /** Optional execution-path hint (e.g. "jdbc", "athena-federation") — display only. */
  path?: string;
}

interface QuestionsFile {
  questions?: ExampleQuestion[];
}

/**
 * Loads per-namespace sample prompts published to the UI origin at
 * `/questions/{namespaceId}.json` (same CloudFront origin that serves
 * `runtime-config.json`). The file is optional: if it is absent (404) or
 * malformed, this returns an empty list and the playground simply shows no
 * sample prompts.
 */
export interface ExampleQuestionsState {
  questions: ExampleQuestion[];
  /** The file's answer is in (questions, an empty list, a 404 or a failure). */
  settled: boolean;
}

export function useExampleQuestionsState(
  namespaceId: string,
): ExampleQuestionsState {
  const [state, setState] = useState<ExampleQuestionsState>({
    questions: [],
    settled: false,
  });

  useEffect(() => {
    if (!namespaceId) {
      setState({ questions: [], settled: false });
      return;
    }
    let cancelled = false;
    setState({ questions: [], settled: false });
    const settle = (questions: ExampleQuestion[]) => {
      if (!cancelled) setState({ questions, settled: true });
    };
    fetch(`/questions/${encodeURIComponent(namespaceId)}.json`, {
      headers: { Accept: "application/json" },
    })
      .then((res) => (res.ok ? res.json() : null))
      .then((data: QuestionsFile | null) => {
        settle(
          data && Array.isArray(data.questions)
            ? data.questions.filter(
                (q): q is ExampleQuestion =>
                  typeof q?.question === "string" && q.question.length > 0,
              )
            : [],
        );
      })
      .catch(() => settle([]));
    return () => {
      cancelled = true;
    };
  }, [namespaceId]);

  return state;
}

export function useExampleQuestions(namespaceId: string): ExampleQuestion[] {
  return useExampleQuestionsState(namespaceId).questions;
}
