import { createContext, useContext } from "react";

import type { AgentPermission, ConsoleRole } from "../lib/api";

export interface AuthContextValue {
  authRequired: boolean;
  username: string | null;
  /** `users.id` of the signed-in account — the ownership key the server compares
   *  `created_by` against; null for the config admin and on an open console */
  userId: string | null;
  role: ConsoleRole | null;
  email: string | null;
  /** ISO account-validity end; null = built-in admin / never expires */
  accountExpiresAt: string | null;
  /** admin-only surfaces (an open console keeps full local-operator access) */
  isAdmin: boolean;
  /** member-grantable agent-management capability (admins always pass) */
  can: (permission: AgentPermission) => boolean;
  logout: () => Promise<void>;
}

export const AuthContext = createContext<AuthContextValue>({
  authRequired: false,
  username: null,
  userId: null,
  role: null,
  email: null,
  accountExpiresAt: null,
  isAdmin: true,
  can: () => true,
  logout: async () => undefined,
});

export function useAuth() {
  return useContext(AuthContext);
}

/** What the gate knows about changes to the account under an open page. A context of its
 *  own: only the shell reads it, and a page that holds an `AuthContextValue` need not. */
export interface AccessWatchValue {
  /** How many times the role or the permissions changed under this page since it was
   *  loaded (an administrator changed the account); the shell says so once per change. */
  accessChanged: number;
  /** Read the account again — the shell asks on navigation and when the window is looked
   *  at again, so a grant shows up without a reload. `now` skips the pause between reads. */
  refreshAccess: (now?: boolean) => void;
}

export const AccessWatchContext = createContext<AccessWatchValue>({
  accessChanged: 0,
  refreshAccess: () => undefined,
});

export function useAccessWatch() {
  return useContext(AccessWatchContext);
}
