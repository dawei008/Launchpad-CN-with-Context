// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React from "react";
import { Box, Button, SpaceBetween } from "@cloudscape-design/components";
import type { ExampleQuestion } from "@api-hooks/use-example-questions";
import { useAppI18n } from "../../../i18n/LocaleProvider";

export interface SamplePromptsProps {
  questions: ExampleQuestion[];
  onSelect: (question: string) => void;
  disabled?: boolean;
}

/**
 * Empty-state sample prompts for the playground. Renders one clickable chip per
 * example question; clicking sends the full question to the serve layer. Shown
 * only when the chat is empty and questions were published for the namespace.
 */
export const SamplePrompts: React.FC<SamplePromptsProps> = ({
  questions,
  onSelect,
  disabled = false,
}) => {
  const { t } = useAppI18n();

  if (questions.length === 0) {
    // No published samples and no metric to make a starter from: say in words
    // what can be asked, so that the page is not an input box and nothing else.
    return (
      <Box textAlign="center" color="text-body-secondary" padding="xl">
        <SpaceBetween size="xs" alignItems="center">
          <span>{t("Ask a question against the governed surface...")}</span>
          <Box
            fontSize="body-s"
            color="text-body-secondary"
            data-testid="sample-prompts-hint"
          >
            {t(
              "Ask in one sentence: a number (“total order amount last month”), a breakdown (“orders by status”), or what a document says (“how long may a return take”).",
            )}
          </Box>
        </SpaceBetween>
      </Box>
    );
  }

  return (
    <Box textAlign="center" padding="xl">
      <SpaceBetween size="m" alignItems="center">
        <Box color="text-body-secondary">
          {t("Try one of the sample prompts below, or type your own question.")}
        </Box>
        <div
          style={{
            display: "flex",
            flexWrap: "wrap",
            gap: "8px",
            justifyContent: "center",
            maxWidth: "760px",
          }}
        >
          {questions.map((q, i) => (
            <Button
              key={`${q.question}-${i}`}
              variant="normal"
              disabled={disabled}
              onClick={() => onSelect(q.question)}
              ariaLabel={q.question}
            >
              {q.label ?? q.question}
            </Button>
          ))}
        </div>
      </SpaceBetween>
    </Box>
  );
};
