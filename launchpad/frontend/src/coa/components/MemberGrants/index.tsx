// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * What the two pages that list who holds which role have in common: the platform
 * members page (`pages/IdentityPage`) and a data domain's Permissions page
 * (`pages/NamespacePermissions`). Each page keeps its own requests, columns,
 * labels and form fields; these are the parts that are the same on both.
 */

import React, { useState } from "react";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import FormField from "@cloudscape-design/components/form-field";
import Modal from "@cloudscape-design/components/modal";
import Select from "@cloudscape-design/components/select";
import type { SelectProps } from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { PrincipalType } from "@coa/control-plane-client";
import { granteeLabel } from "@utils/person";
import { grantRoleName } from "@utils/role-text";
import { useAppI18n } from "../../i18n/LocaleProvider";
import type { Grant } from "./grants";

/**
 * Asks before the selected grants are revoked, revokes them, and names the
 * principals whose grant was not revoked. The question is the page's own.
 */
export function RevokeGrantsModal<G extends Grant>({
  visible,
  grants,
  question,
  roleNameMap,
  revoke,
  pending,
  onDismiss,
  onRevoked,
}: {
  visible: boolean;
  grants: G[];
  question: string;
  roleNameMap: Map<string, string>;
  revoke: (grant: G) => Promise<unknown>;
  pending: boolean;
  onDismiss: () => void;
  /** Every selected grant was revoked. */
  onRevoked: () => void;
}) {
  const { t } = useAppI18n();
  const [revokeError, setRevokeError] = useState<string | null>(null);

  const handleRevoke = () => {
    // One promise per grant (mutateAsync): a single mutation observer keeps
    // only the last mutate call's callbacks, so concurrent mutate() calls
    // would leave earlier ones unresolved and the modal would never close.
    Promise.allSettled(grants.map(revoke)).then((results) => {
      // allSettled keeps the order, so a rejection maps back to its grant.
      const failed = results
        .map((r, i) => (r.status === "rejected" ? grants[i]! : null))
        .filter((g): g is G => g !== null);
      if (failed.length > 0) {
        setRevokeError(
          t("Failed to revoke {failed} of {total}: {principals}", {
            failed: failed.length,
            total: results.length,
            principals: failed.map(granteeLabel).join(", "),
          }),
        );
      } else {
        setRevokeError(null);
        onRevoked();
      }
    });
  };

  return (
    <Modal
      visible={visible}
      onDismiss={onDismiss}
      header={t("Confirm revoke")}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onDismiss}>
              {t("Cancel")}
            </Button>
            <Button variant="primary" loading={pending} onClick={handleRevoke}>
              {t("Revoke")}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="s">
        {revokeError && (
          <StatusIndicator type="error">{revokeError}</StatusIndicator>
        )}
        <Box>{question}</Box>
        {grants.map((g) => (
          <Box key={g.grantId} variant="code">
            {granteeLabel(g)} ({grantRoleName(g.role, roleNameMap, t)})
          </Box>
        ))}
      </SpaceBetween>
    </Modal>
  );
}

/**
 * The frame of a grant form: Cancel and Grant, the form's error, and whether
 * the grant is to a user or a group. The page puts its own fields after these.
 */
export function GrantModalFrame({
  visible,
  header,
  error,
  principalType,
  onPrincipalTypeChange,
  canSubmit,
  submitting,
  onSubmit,
  onDismiss,
  children,
}: {
  visible: boolean;
  header: string;
  error: string | null;
  principalType: PrincipalType;
  onPrincipalTypeChange: (principalType: PrincipalType) => void;
  canSubmit: boolean;
  submitting: boolean;
  onSubmit: () => void;
  onDismiss: () => void;
  children: React.ReactNode;
}) {
  const { t } = useAppI18n();
  const principalTypeOptions: SelectProps.Option[] = [
    { value: PrincipalType.USER, label: t("User") },
    { value: PrincipalType.GROUP, label: t("Group") },
  ];
  return (
    <Modal
      visible={visible}
      onDismiss={onDismiss}
      header={header}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onDismiss}>
              {t("Cancel")}
            </Button>
            <Button
              variant="primary"
              onClick={onSubmit}
              loading={submitting}
              disabled={!canSubmit}
            >
              {t("Grant")}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="l">
        {error && <StatusIndicator type="error">{error}</StatusIndicator>}
        <FormField label={t("Type")}>
          <Select
            selectedOption={
              principalTypeOptions.find((o) => o.value === principalType) ??
              principalTypeOptions[0]!
            }
            onChange={({ detail }) =>
              onPrincipalTypeChange(
                detail.selectedOption.value as PrincipalType,
              )
            }
            options={principalTypeOptions}
          />
        </FormField>
        {children}
      </SpaceBetween>
    </Modal>
  );
}
