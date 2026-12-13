// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The console's accounts by login name, for the two pages that grant roles
 * (the members page and a data domain's Permissions page).
 *
 * The data service grants a role to a *principal*: the address the identity
 * provider gave the account (`<login name>@<realm>.invalid` for an account
 * without a mailbox). Nobody knows that by heart; people know login names. The
 * console's account list holds both, and a console administrator may read it —
 * so for them the members page takes a login name and shows one, and sends the
 * principal it stands for. The data service is told nothing more and decides the
 * same way.
 *
 * Somebody who may not read the list (a platform administrator of the data
 * service, or a data domain's owner, who is not one of the console's
 * administrators) gets `known: false`. A data domain's Permissions page then
 * sends a login name to the console's back end, which looks the account up
 * (`MemberGrants/grants.ts` `namespacePerson`); the members page asks for the
 * principal itself and says where to find it.
 */
import { useQuery } from "@tanstack/react-query";

import { api } from "../../lib/api";

const PAGE = 200;
/** More accounts than this are not read: the page then asks for the principal. */
const MOST = 5000;

export interface ConsoleAccounts {
  /** whether the list could be read (false while loading, and for a non-administrator) */
  known: boolean;
  isLoading: boolean;
  /** the principal of the ACTIVE account with this login name, if there is one */
  principalOf: (login: string) => string | undefined;
  /** the login name of the account with this principal, if there is one */
  loginOf: (principal: string | undefined) => string | undefined;
}

interface Directory {
  byLogin: Map<string, string>;
  byPrincipal: Map<string, string>;
}

async function readDirectory(): Promise<Directory | null> {
  const directory: Directory = { byLogin: new Map(), byPrincipal: new Map() };
  for (let offset = 0; offset < MOST; offset += PAGE) {
    let page;
    try {
      page = await api.listUsers({ limit: PAGE, offset });
    } catch {
      // Not the console's administrator, or the list cannot be had: no directory.
      return null;
    }
    for (const account of page.items) {
      if (!account.username || !account.email) continue;
      // Shown for every account; granted to by name only while the account is
      // one that may sign in: a pending, expired or disabled account is not
      // somebody a login name should quietly stand for.
      directory.byPrincipal.set(account.email.toLowerCase(), account.username);
      if (account.state === "active")
        directory.byLogin.set(account.username.toLowerCase(), account.email);
    }
    if (offset + PAGE >= page.total) return directory;
  }
  return null;
}

/** `enabled: false` reads nothing (a page whose reader grants nothing). */
export function useConsoleAccounts({ enabled = true } = {}): ConsoleAccounts {
  const { data, isLoading } = useQuery<Directory | null>({
    queryKey: ["console-accounts"],
    queryFn: readDirectory,
    retry: false,
    staleTime: 60_000,
    enabled,
  });
  return {
    known: Boolean(data),
    isLoading,
    principalOf: (login) => data?.byLogin.get(login.trim().toLowerCase()),
    loginOf: (principal) =>
      principal ? data?.byPrincipal.get(principal.trim().toLowerCase()) : undefined,
  };
}
