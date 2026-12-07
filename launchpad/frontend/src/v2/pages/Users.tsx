import { useTranslation } from "react-i18next";
import { useSearchParams } from "react-router-dom";

import { useAuth } from "../../auth/auth-context";
import { Icon } from "../../components/Icon";
import { PLATFORM_ROLES_VIEW } from "../accessPaths";
import { Card, PageHeader } from "../ui";
import { PlatformRolesPage } from "./access/PlatformRolesPage";
import { UserDetail } from "./users/UserDetail";
import { UserList } from "./users/UserList";
import "./users/users.css";

/**
 * 用户管理 — admin-only console account management: registration statistics,
 * approvals (with workspace grants), validity extension, enable/disable, role,
 * agent permissions, workspace grants and delete — and, on the same account's page, what
 * the account reaches in the data service (its roles there, a group's included). The list
 * keeps `?status=`/`?q=`/`?page=`; one account is `?view=detail&user=<username>`;
 * `?view=platform-roles` is the data service's platform roles as a whole.
 */
export function V2Users() {
  const { t } = useTranslation();
  const { isAdmin } = useAuth();
  const [params, setParams] = useSearchParams();

  // Members never fire the admin-only requests (the backend would 403 them).
  if (!isAdmin) {
    return (
      <>
        <PageHeader title={t("nav.users")} desc={t("auth.adminRequired.meta")} />
        <Card>
          <div className="v2-users-forbidden" data-testid="users-forbidden-body">
            <Icon name="no-access" size={32} />
            <b>{t("auth.adminRequired.title")}</b>
            <span>{t("usersPage.forbiddenBody")}</span>
          </div>
        </Card>
      </>
    );
  }

  const username = params.get("user");
  if (params.get("view") === "detail" && username) return <UserDetail key={username} username={username} />;
  if (params.get("view") === PLATFORM_ROLES_VIEW) return <PlatformRolesPage onBack={() => setParams({})} />;
  return <UserList />;
}
