// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useMemo } from "react";
import type { PaginationProps } from "@cloudscape-design/components/pagination";
import type { SelectProps } from "@cloudscape-design/components/select";
import type { TableProps } from "@cloudscape-design/components/table";
import type { ConsoleAccounts } from "@api-hooks/use-console-accounts";
import { granteeLabel, personLabel, principalOfInput } from "@utils/person";
import { localizeRoleDescription, localizeRoleName } from "@utils/role-text";
import { useAppI18n, type AppTranslate } from "../../i18n/LocaleProvider";
import { formatApiTime } from "../../../lib/timestamps";

interface Role {
  roleId?: string;
  name?: string;
  description?: string;
}

export interface Grant {
  grantId?: string;
  principalType?: string;
  principalId?: string;
  role?: string;
  grantedBy?: string;
  grantedAt?: string;
}

/** The principal a grant form sends, or the reason it sends none. */
export type Resolved = { principal: string } | { problem: string };

const ADDRESS = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const GROUP_NAME = /^[\w.-]+$/;

/**
 * The principal for what a grant form was given as a person.
 *
 * The data service knows a person by the address on their token: their mailbox, or for an
 * account without one the address the identity provider made up from the login name. So
 * where the console's accounts can be read, a login name is looked up and the account's
 * address is sent; a login name turned into the made-up address would name nobody when
 * the account has a mailbox. Where the accounts cannot be read, a login name stands for
 * the account without a mailbox that has it (the members page; a data domain's
 * Permissions page asks the console's back end instead, `namespacePerson`). An address is
 * sent as typed: an account that never signed in to the console is not in its list.
 */
export function personPrincipal(
  typed: string,
  accounts: ConsoleAccounts,
  t: AppTranslate,
): Resolved {
  const text = typed.trim();
  if (!text) return { problem: t("Principal ID is required") };
  if (text.includes("@")) {
    return ADDRESS.test(text)
      ? { principal: text }
      : { problem: t("Please enter a valid email address") };
  }
  if (!accounts.known && accounts.isLoading) {
    // An administrator's list is still on its way: a login name read now would
    // be taken for an account without a mailbox.
    return {
      problem: t("Reading the console's accounts. Try again in a moment."),
    };
  }
  if (!accounts.known) {
    const made = principalOfInput(text);
    return made
      ? { principal: made }
      : {
          problem: t(
            "Enter an e-mail address, or the login name of an account without one.",
          ),
        };
  }
  const principal = accounts.principalOf(text);
  return principal ? { principal } : { problem: noSuchLogin(text, t) };
}

/** What a data domain's grant form sends for a person: a principal, or a login name. */
export type PersonGrant = Resolved | { login: string };

const LOGIN_NAME = /^[^\s@]+$/;

/**
 * The person a data domain's Permissions page grants to.
 *
 * Where the console's accounts cannot be read (a data domain's owner who is not one of the
 * console's administrators), a login name is not turned into a principal here: the page
 * cannot tell whether the account has a mailbox. It goes to the console's back end, which
 * looks up the active account with that login name and sends the grant to the data
 * service as the person granting, under the account's address
 * (`POST /api/data-grants/{namespaceId}/by-login`). Everything else is `personPrincipal`.
 */
export function namespacePerson(
  typed: string,
  accounts: ConsoleAccounts,
  t: AppTranslate,
): PersonGrant {
  const text = typed.trim();
  if (text && !text.includes("@") && !accounts.known && !accounts.isLoading) {
    return LOGIN_NAME.test(text)
      ? { login: text }
      : { problem: t("Enter an e-mail address or a login name.") };
  }
  return personPrincipal(typed, accounts, t);
}

/** What the page says when the back end found no active account with the login name. */
export function noSuchLogin(name: string, t: AppTranslate): string {
  return t(
    "No active console account has the login name {name}. Check the spelling. An account that is waiting for approval, expired or disabled is not granted to by name, and somebody who has never signed in to the console is not listed: either can be granted by their account address instead.",
    { name },
  );
}

/** A group's name without the spaces around it; null when it is not one. */
export function groupPrincipal(typed: string): string | null {
  const name = typed.trim();
  return GROUP_NAME.test(name) ? name : null;
}

/**
 * The label and description of a grant form's field for a person. `byLogin`: the form
 * sends a login name to the console's back end where the accounts cannot be read
 * (`namespacePerson`), so any account's login name will do.
 */
export function personField(
  accounts: ConsoleAccounts,
  t: AppTranslate,
  { byLogin = false } = {},
): { label: string; description: string } {
  if (accounts.known)
    return {
      label: t("Login name"),
      description: t("The name this person signs in to the console with."),
    };
  return {
    label: t("E-mail or login name"),
    description: byLogin
      ? t(
          "The person's e-mail address, or the name they sign in to the console with.",
        )
      : t(
          "The person's e-mail address. For an account without an e-mail address, its login name. Both are on the person's My access page.",
        ),
  };
}

/** What a screen reader hears for a grant's selection box. */
export function selectGrantLabel(grant: Grant, t: AppTranslate): string {
  // A grant record without a principal is listed with an empty one.
  return t("Select grant for {principal}", {
    principal: granteeLabel(grant) || t("an unnamed principal"),
  });
}

/** The filter's count of matching members. */
export function matchCount(count: number, t: AppTranslate): string {
  return t(count === 1 ? "{count} match" : "{count} matches", { count });
}

/** Each role's name in the reader's language, by role id. */
export function useRoleNameMap(roles: readonly Role[]): Map<string, string> {
  const { t } = useAppI18n();
  return useMemo(
    () =>
      new Map(
        roles
          .filter((r) => r.roleId && r.name)
          .map((r) => [r.roleId!, localizeRoleName(r.roleId, r.name, t)]),
      ),
    [roles, t],
  );
}

/** The roles as the options of a role picker. */
export function useRoleOptions(roles: readonly Role[]): SelectProps.Option[] {
  const { t } = useAppI18n();
  return useMemo<SelectProps.Option[]>(
    () =>
      roles
        .filter((r) => r.roleId && r.name)
        .map((r) => ({
          value: r.roleId!,
          label: localizeRoleName(r.roleId, r.name, t),
          description: localizeRoleDescription(r.roleId, r.description, t),
        })),
    [roles, t],
  );
}

/**
 * Asks the server for the next page of grants once the table shows the last
 * page of the ones loaded so far.
 */
export function useNextPageAtEnd(
  pagination: PaginationProps,
  query: {
    hasNextPage: boolean;
    isFetchingNextPage: boolean;
    fetchNextPage: () => Promise<unknown>;
  },
): void {
  const { hasNextPage, isFetchingNextPage, fetchNextPage } = query;
  const pagesCount = pagination.pagesCount ?? 1;
  useEffect(() => {
    if (
      pagination.currentPageIndex >= pagesCount &&
      hasNextPage &&
      !isFetchingNextPage
    ) {
      // Errors are surfaced via the query's `error` state (shown in the table
      // empty/error slot); swallow the rejection to avoid an unhandled promise.
      fetchNextPage().catch(() => undefined);
    }
  }, [
    pagination.currentPageIndex,
    pagesCount,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
  ]);
}

/** Formats an ISO timestamp into a localized short date+time string, or "—". */
function formatDate(iso: string | undefined, locale: string): string {
  if (!iso) return "—";
  try {
    // in the console's display zone, like every other time it shows
    return (
      formatApiTime(iso, locale, {
        year: "numeric",
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      }) ?? "—"
    );
  } catch {
    return iso;
  }
}

/** The "Granted by" and "Granted at" columns of a grants table. */
export function grantedColumns<G extends Grant>(
  locale: string,
  t: AppTranslate,
): TableProps.ColumnDefinition<G>[] {
  return [
    {
      id: "grantedBy",
      header: t("Granted by"),
      cell: (g) => personLabel(g.grantedBy),
    },
    {
      id: "grantedAt",
      header: t("Granted at"),
      cell: (g) => formatDate(g.grantedAt, locale),
    },
  ];
}
