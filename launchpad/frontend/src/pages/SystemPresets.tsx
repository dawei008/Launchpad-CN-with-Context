import { useTranslation } from "react-i18next";
import { Link, useNavigate } from "react-router-dom";

import { ViewHead } from "../components";
import { SystemPresetsPanel } from "./create/SystemPresetsPanel";

/**
 * `/agents/new` — the system presets: install, repair and uninstall what the platform
 * ships. It is the one page without a native V2 twin and renders inside
 * `<V2Shell classic />`. An agent is created in the V2 wizard (`/v2/agents?view=new`).
 */
export function SystemPresets() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  return (
    <section>
      <nav className="agents-crumb" aria-label={t("agents.breadcrumb")}>
        <Link to="/agents">{t("create.title")}</Link>
        <span aria-hidden="true"> / </span>
        <span>{t("agents.crumbNew")}</span>
      </nav>
      <ViewHead kicker={t("create.kicker")} title={t("create.system.title")} meta={t("create.system.sub")} />
      <div style={{ height: 18 }} />
      <SystemPresetsPanel onDetails={(id) => navigate(`/agents/${id}`)} />
    </section>
  );
}
