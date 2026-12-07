import { useContext } from "react";
import { useTranslation } from "react-i18next";
import { Link, useSearchParams } from "react-router-dom";

import { useAuth } from "../../auth/auth-context";
import { useDataPlatformRole } from "../../coa-shell/data-entitlement";
import { OwnDataRoles } from "../../coa-shell/embeds";
import { Icon } from "../../components/Icon";
import { hasFeature, useFeatures } from "../../lib/capabilities";
import { PLATFORM_ROLES_VIEW, platformRolesPath } from "../accessPaths";
import { fmtTime } from "../format";
import { DataEntitlementContext } from "../shell-slots";
import { Card, Descriptions, PageHeader, Spin, Tag } from "../ui";
import { AccessExplainer } from "./access/AccessExplainer";
import { PermissionRows } from "./access/PermissionRows";
import { PlatformRolesPage } from "./access/PlatformRolesPage";
import { permissionChips } from "./users/common";
import "./access/access.css";

/**
 * 我的权限 — what the signed-in person may do, in one place: their console account (role,
 * validity, the member permissions they hold) and their roles in the data service (the
 * data service's own "profile" page, shown inside this one). Every member's, a business
 * user included; it reads the caller's own account and their own grants and writes
 * nothing. `?view=platform-roles` is the data service's platform roles as a whole, for a
 * holder of one who is not an administrator of the console.
 */
export function V2MyAccess() {
  const { t } = useTranslation();
  const [params, setParams] = useSearchParams();
  const { authRequired, username, userId, role, isAdmin, can, accountExpiresAt } = useAuth();
  const { features } = useFeatures();
  const entitlement = useContext(DataEntitlementContext);
  // asked of the data service only for somebody it knows and lists data domains for
  const platformRole = useDataPlatformRole(entitlement === "open" ? userId : null);

  if (params.get("view") === PLATFORM_ROLES_VIEW) return <PlatformRolesPage onBack={() => setParams({})} />;

  return (
    <>
      <PageHeader title={t("nav.myAccess")} desc={t("v2.access.mine.desc")} />
      <AccessExplainer mine />

      <Card title={t("v2.access.mine.accountTitle")} sub={t("v2.access.mine.accountSub")} testId="v2-my-access-account">
        <Descriptions
          items={[
            { label: t("v2.users.field.username"), value: authRequired ? (username ?? "—") : t("v2.access.mine.openConsole") },
            {
              label: t("v2.users.col.role"),
              value: <Tag tone={isAdmin ? "blue" : "gray"}>{t(`v2.users.role.${isAdmin ? "admin" : (role ?? "member")}`)}</Tag>,
            },
            {
              label: t("v2.users.col.validity"),
              value: accountExpiresAt ? fmtTime(accountExpiresAt) : t("usersPage.neverExpires"),
            },
          ]}
        />
      </Card>

      <Card title={t("v2.access.mine.consoleTitle")} sub={t("v2.access.mine.consoleSub")} testId="v2-my-access-console">
        {isAdmin ? (
          <p className="v2-access-note" style={{ marginTop: 0 }} data-testid="v2-my-access-admin">
            {t("v2.access.mine.admin")}
          </p>
        ) : (
          <PermissionRows
            keys={permissionChips(hasFeature(features, "policy"))}
            testId="v2-my-access-perms"
            lead={(key) => (
              <>
                {can(key) ? (
                  <Tag tone="green" dot testId={`v2-my-access-perm-${key}`}>
                    {t("v2.access.mine.held")}
                  </Tag>
                ) : (
                  <Tag tone="gray" testId={`v2-my-access-perm-${key}`}>
                    {t("v2.access.mine.notHeld")}
                  </Tag>
                )}
                {t(`v2.users.perm.${key.replace(".", "_")}`)}
              </>
            )}
          />
        )}
      </Card>

      <Card title={t("v2.access.mine.dataTitle")} sub={t("v2.access.mine.dataSub")} testId="v2-my-access-data">
        {entitlement === "checking" ? (
          <Spin />
        ) : entitlement === "none" ? (
          <p className="v2-access-note" style={{ marginTop: 0 }} data-testid="v2-my-access-data-none">
            {t(authRequired && userId ? "v2.access.mine.dataNone" : "v2.access.mine.dataNoIdentity")}
          </p>
        ) : (
          <>
            <div className="v2-access-embed">
              <OwnDataRoles />
            </div>
            {platformRole && (
              <p className="v2-access-note" data-testid="v2-my-access-platform">
                {t("v2.access.mine.platformRole")}{" "}
                <Link className="v2-link" to={platformRolesPath(isAdmin)} data-testid="v2-my-access-platform-open">
                  {t("v2.access.platformRoles.title")}
                  <Icon name="angle-right" size={12} />
                </Link>
              </p>
            )}
          </>
        )}
      </Card>
    </>
  );
}
