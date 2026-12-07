import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";

import type { AgentPermission } from "../../../lib/api";
import { useFeatures } from "../../../lib/capabilities";
import { pagesOpenedBy, permissionDoesKey } from "./permissions";
import "./access.css";

/**
 * The console's member permissions, one per row: the control or the state the caller draws
 * for it (`lead`), then what holding it lets a member do and which pages it lists for them.
 */
export function PermissionRows({
  keys,
  lead,
  testId,
}: {
  keys: AgentPermission[];
  lead: (key: AgentPermission) => ReactNode;
  testId?: string;
}) {
  const { t } = useTranslation();
  const { features } = useFeatures();
  return (
    <ul className="v2-access-rows" data-testid={testId}>
      {keys.map((key) => {
        const pages = pagesOpenedBy(key, features).map((labelKey) => t(labelKey));
        return (
          <li key={key} data-testid={`v2-access-perm-${key}`}>
            <span className="name">{lead(key)}</span>
            <span className="what">
              {t(permissionDoesKey(key))}
              {pages.length > 0 && (
                <small data-testid={`v2-access-perm-pages-${key}`}>
                  {t("v2.access.perm.pages", { pages: pages.join(t("v2.access.listSeparator")) })}
                </small>
              )}
            </span>
          </li>
        );
      })}
    </ul>
  );
}
