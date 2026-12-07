// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import Alert from "@cloudscape-design/components/alert";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { useNavigate } from "react-router-dom";
import { useAppI18n } from "../i18n/LocaleProvider";

export interface ActionNotInRoleProps {
  /** What the reader cannot do here, as a sentence of its own. */
  header: string;
  /** What their role lacks, and whom to ask. */
  reason: string;
  /** Where the page leads back to: the list or the item the action is about. */
  back: { href: string; text: string };
}

/**
 * The page of an action the reader's roles do not include, opened by its
 * address: the pages that lead to it do not offer it to them
 * (`utils/data-permissions`). It says so and leads back, where a form would be
 * filled in and then refused by the service on its last step.
 */
export function ActionNotInRole({
  header,
  reason,
  back,
}: ActionNotInRoleProps) {
  const navigate = useNavigate();
  return (
    <Alert type="info" header={header} data-testid="action-not-in-role">
      <SpaceBetween size="xs">
        <span>{reason}</span>
        <Link
          href={back.href}
          onFollow={(event) => {
            event.preventDefault();
            navigate(back.href);
          }}
        >
          {back.text}
        </Link>
      </SpaceBetween>
    </Alert>
  );
}

/**
 * In place of such a page while the reader's own grants are still being read:
 * neither the form nor the sentence is right yet, and either would be
 * replaced by the other a moment later.
 */
export function ReadingOwnRoles() {
  const { t } = useAppI18n();
  return (
    <span data-testid="reading-own-roles">
      <StatusIndicator type="loading">{t("Loading")}</StatusIndicator>
    </span>
  );
}
