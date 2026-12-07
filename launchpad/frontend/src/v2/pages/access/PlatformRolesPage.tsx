import { useTranslation } from "react-i18next";

import { DataPlatformRoles } from "../../../coa-shell/embeds";
import { Card, FlowHeader } from "../../ui";
import "./access.css";

/**
 * The platform roles of the data service as a whole: every holder, a person or a group,
 * to grant and to revoke. A sub-page (`?view=platform-roles`) of the Users page for an
 * administrator of the console, and of "My access" for a holder of a platform role who is
 * not one. What it shows is the data service's own page (its Identity page), which decides
 * who reads it and who changes it.
 */
export function PlatformRolesPage({ onBack }: { onBack: () => void }) {
  const { t } = useTranslation();
  return (
    <>
      <FlowHeader title={t("v2.access.platformRoles.title")} onBack={onBack} />
      <Card testId="v2-access-platform-roles">
        <p className="v2-access-note" style={{ marginTop: 0, marginBottom: 12 }}>
          {t("v2.access.platformRoles.lead")}
        </p>
        <div className="v2-access-embed">
          <DataPlatformRoles />
        </div>
      </Card>
    </>
  );
}
