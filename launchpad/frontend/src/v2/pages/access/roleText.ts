// The data service's roles in the reader's language, for the console's own pages.
//
// COA's pages name a built-in role and say what it allows from one table
// (`coa/utils/role-text.ts`, in COA's catalogue). A console page that shows a person's data
// roles reads the same table, so the Users page, "My access" and the data pages never
// disagree about what a role is called or does.
import { useMemo, useSyncExternalStore } from "react";

import { formatAppMessage, type AppMessage } from "../../../coa/i18n/appMessages";
import { localizeRoleAllows, localizeRoleName } from "../../../coa/utils/role-text";
import { readLanguage, subscribeLanguage } from "../../../lib/language";

export interface DataRoleText {
  /** the role's name; `fromApi` is the name COA stores with a role it lists */
  name: (roleId: string, fromApi?: string) => string;
  /** what the role lets its holder do, in one sentence; undefined for a role without one */
  allows: (roleId: string) => string | undefined;
}

export function useDataRoleText(): DataRoleText {
  const locale = useSyncExternalStore(subscribeLanguage, readLanguage);
  return useMemo(() => {
    const t = (message: AppMessage) => formatAppMessage(locale, message);
    return {
      name: (roleId, fromApi) => localizeRoleName(roleId, fromApi, t),
      allows: (roleId) => localizeRoleAllows(roleId, t),
    };
  }, [locale]);
}
