// The notice a console user without any grant on the data pages gets in place of a page.
// When it is shown: data-access.ts.
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { useUser } from "../coa/auth";
import { personLabel } from "../coa/utils/person";
import { Button, Card, PageHeader } from "../v2/ui";
import { OWN_ACCOUNT_PATH } from "./data-access";

/** In place of every data page, when the identity provider the console signs in at cannot
 *  serve them. Not an error and nothing to retry: an administrator's choice of provider. */
export function DataPagesUnsupported() {
  const { t } = useTranslation();
  return (
    <div className="coa-notice" data-testid="coa-not-supported">
      <PageHeader title={t("v2.nav.groupData")} />
      <Card>
        <p className="coa-notice-lead" role="status">
          {t("v2.coa.notSupported")}
        </p>
        <p className="coa-notice-hint">{t("v2.coa.notSupportedHint")}</p>
      </Card>
    </div>
  );
}

/** In place of a data page, for a user without any grant. Not an error: nothing failed. */
export function NoDataAccess({ onRecheck }: { onRecheck: () => void }) {
  const { t } = useTranslation();
  const { user } = useUser();
  return (
    <div className="coa-notice" data-testid="coa-no-grant">
      <PageHeader title={t("v2.nav.groupData")} />
      <Card>
        <p className="coa-notice-lead" role="status">
          {t("v2.coa.noGrant")}
        </p>
        <p className="coa-notice-hint">{t("v2.coa.noGrantHint")}</p>
        {user?.email && <p className="coa-notice-hint">{t("v2.coa.noGrantAccount", { account: personLabel(user.email) })}</p>}
        <div className="coa-notice-actions">
          <Button kind="primary" onClick={onRecheck} testId="coa-no-grant-recheck">
            {t("v2.coa.noGrantRecheck")}
          </Button>
          <Link className="v2-link" to={OWN_ACCOUNT_PATH}>
            {t("v2.coa.noGrantProfile")}
          </Link>
        </div>
      </Card>
    </div>
  );
}
