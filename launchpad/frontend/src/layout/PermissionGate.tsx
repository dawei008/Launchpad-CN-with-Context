import type { ReactNode } from "react";
import { useLocation } from "react-router-dom";

import { useAuth } from "../auth/auth-context";
import { activeNavItem, navAccess } from "../v2/nav";
import { V2NoPermission } from "../v2/pages/NoPermission";

/**
 * A page the sidebar does not list for this member is not opened by typing its address
 * either: the same rule (`navAccess`) answers both, and the member reads who can open the
 * page instead of meeting the page's refused requests. An address under no sidebar entry
 * (a page reached from another page) is left to that page.
 */
export function PermissionGate({ children }: { children: ReactNode }) {
  const { pathname, search } = useLocation();
  const { isAdmin, can } = useAuth();
  const item = activeNavItem(pathname, search);
  const access = item ? navAccess(item, { isAdmin, can }) : "ok";
  if (item && access !== "ok") return <V2NoPermission item={item} access={access} />;
  return <>{children}</>;
}
