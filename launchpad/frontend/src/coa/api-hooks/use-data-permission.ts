// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { useOwnGrantsState } from "@components/OwnGrants";
import {
  dataPermission,
  denialReason,
  type DataAction,
  type DataPermission,
} from "@utils/data-permissions";
import { useAppI18n } from "../i18n/LocaleProvider";

export interface DataPermissionState {
  permission: DataPermission;
  /** True only when the person's roles are known not to include the action. */
  denied: boolean;
  /** The person's grants have not answered yet (the first page of a session). */
  pending: boolean;
  /**
   * Not to be offered now: denied, or not known yet. A page leaves the
   * action's controls out while this holds, so a control is never drawn and
   * then taken away; it appears once the grants answer and include it.
   */
  withheld: boolean;
  /**
   * Why, in the reader's language, where the reader is told instead: the two
   * controls shown disabled, and a form opened by its address
   * (`utils/data-permissions` `DENIAL_REASONS`).
   */
  reason: string | undefined;
}

/**
 * Whether the signed-in person's own grants include `action` (on
 * `namespaceId`, for an action on a namespace). The data service decides every
 * request; this only tells a page whether to offer a control (`utils/data-permissions`):
 * an unknown answer offers it, a pending one does not yet.
 *
 * The grants are the ones the data pages' layout reads once (`OwnGrantsProvider`).
 */
export function useDataPermission(
  action: DataAction,
  namespaceId?: string,
): DataPermissionState {
  const { t } = useAppI18n();
  const { grants, pending } = useOwnGrantsState();
  const permission = dataPermission(action, grants, namespaceId);
  const denied = permission === "denied";
  const why = denied ? denialReason(action) : undefined;
  return {
    permission,
    denied,
    pending,
    withheld: denied || pending,
    reason: why ? t(why) : undefined,
  };
}
