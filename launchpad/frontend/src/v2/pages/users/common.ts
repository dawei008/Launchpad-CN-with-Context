import { AGENT_PERMISSIONS, type AgentPermission, type UserState, type UserStatusFilter } from "../../../lib/api";
import type { TagTone } from "../../ui";

export const USER_STATES: UserState[] = ["pending", "active", "expired", "disabled"];
export const STATUS_FILTERS: UserStatusFilter[] = ["all", ...USER_STATES];

/** Server-side page size of the account list (the backend pages, not the client). */
export const PAGE_SIZE = 25;

/** Grant every approved account the hub workspace unless the admin says otherwise. */
export const DEFAULT_GRANT = "default";

export const STATE_TONE: Record<UserState, TagTone> = {
  pending: "blue",
  active: "green",
  expired: "orange",
  disabled: "gray",
};

/**
 * A member's permission chips, in display order. `agents.convert` is a stored key
 * that no route uses, so it has no chip.
 */
export function permissionChips(policyOn: boolean): AgentPermission[] {
  return AGENT_PERMISSIONS.filter(
    (key) => key !== "agents.convert" && (key !== "policy.manage" || policyOn),
  );
}

/**
 * The chips of the approval dialog: the permissions a new account does NOT hold until
 * an administrator ticks them. A new account is a business user — it holds only
 * `identity.grant` (consenting to a tool acting as itself), which is not offered here.
 */
export function approvalPermissionChips(policyOn: boolean): AgentPermission[] {
  return permissionChips(policyOn).filter((key) => key !== "identity.grant");
}

/**
 * How long a newly approved account is valid when the server has not said yet
 * (`auth_account_valid_days`, served as `valid_days` by `/api/users/stats`).
 */
export const DEFAULT_VALID_DAYS = 90;

/** Upper bound the backend accepts for one extension. */
export const MAX_EXTEND_DAYS = 3650;

export function clampDays(raw: string): number {
  return Math.min(MAX_EXTEND_DAYS, Math.max(1, Math.round(Number(raw)) || 1));
}

/** An administrator because of the account's group at the identity provider: the
 *  provider decides the role and the validity, the console cannot change them. */
export function roleFromProvider(user: { role_source?: string | null }): boolean {
  return user.role_source === "idp_group";
}

export function isStatusFilter(value: string | null): value is UserStatusFilter {
  return value !== null && (STATUS_FILTERS as string[]).includes(value);
}
