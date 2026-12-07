import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { Icon } from "../../components/Icon";
import type { NavAccess, V2NavItem } from "../nav";
import { Card, PageHeader } from "../ui";

/**
 * What a member sees at the address of a page the sidebar does not list for them (a typed
 * address, a bookmark, a link from another page): which page it is, that the account lacks
 * the permission for it, which permissions open it and whom to ask. The page itself is not
 * mounted, so none of its requests are sent.
 */
export function V2NoPermission({ item, access }: { item: V2NavItem; access: Exclude<NavAccess, "ok"> }) {
  const { t } = useTranslation();
  const page = t(item.labelKey);
  const needed = (item.permissions ?? []).map((permission) => t(`v2.users.perm.${permission.replace(".", "_")}`));
  return (
    <>
      <PageHeader title={page} desc={t("v2.noPermission.meta")} />
      <Card>
        <div className="v2-no-permission" role="alert" data-testid="v2-no-permission" data-access={access}>
          <Icon name="no-access" size={32} />
          <b>{t("v2.noPermission.title")}</b>
          <span>
            {access === "admin"
              ? t("v2.noPermission.adminOnly", { page })
              : t(needed.length === 1 ? "v2.noPermission.needsOne" : "v2.noPermission.needsAny", {
                  page,
                  permissions: needed.join(t("v2.noPermission.or")),
                })}
          </span>
          {access === "permission" && <span>{t("v2.noPermission.contact")}</span>}
          <Link to="/v2/chat" className="v2-btn primary" data-testid="v2-no-permission-chat">
            {t("v2.noPermission.toChat")}
          </Link>
        </div>
      </Card>
    </>
  );
}
