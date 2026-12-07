import type { TFunction } from "i18next";

import { ApiError, type RegistryRecordOut } from "../../../lib/api";

export type RegistryRecord = RegistryRecordOut;

export function statusLabel(t: TFunction, status: string): string {
  return t(`v2.registry.status.${status}`, { defaultValue: status });
}

/** Why a record is in its state. The backend records a fixed English sentence
 *  (`registry_local.submit_record` / `update_record` …, `registry_console.PLATFORM_TARGET_REASON` /
 *  `MEMBER_TRIGGERED_REASON` / `REFRESHED_REASON`); the ones the console knows are said in its language, any
 *  other text is shown as written. */
const STATUS_REASONS: Record<string, string> = {
  "submitted via launchpad console": "submitted",
  "approved via launchpad console": "approved",
  "rejected via launchpad console": "rejected",
  "disabled via launchpad console": "disabled",
  "platform gateway target · system-owned · auto-approved by bootstrap/sync-defaults": "platformTarget",
  "platform gateway target · submitted by a member's sync / import · awaiting administrator approval": "memberSync",
  // `registry_local.update_record`: new content of a record goes back to review
  "updated — awaiting review": "updated",
  // `registry_console.REFRESHED_REASON`
  "refreshed from the gateway's tool list · awaiting administrator approval": "refreshed",
};

export function statusReasonText(t: TFunction, reason: string): string {
  const key = STATUS_REASONS[reason.trim()];
  return key ? t(`v2.registry.statusReason.${key}`) : reason;
}

export function typeLabel(t: TFunction, type: string): string {
  return t(`v2.registry.type.${type}`, { defaultValue: type });
}

/** 503 `registry.unavailable`: the account has no Registry — a full-page state. */
export function isRegistryUnavailable(err: unknown): err is ApiError {
  return err instanceof ApiError && err.code === "registry.unavailable";
}

/** The staging session behind an inspect is gone — expired, unknown, or
 *  foreign to this workspace/principal (404) — re-inspect the source. */
export function isStagingNotFound(err: unknown): boolean {
  return err instanceof ApiError && err.code === "registry.staging_not_found";
}
