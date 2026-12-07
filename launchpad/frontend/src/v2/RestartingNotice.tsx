import { useTranslation } from "react-i18next";

import { Icon } from "../components/Icon";

/**
 * During a deploy the backend is down for ~11 s. While the
 * shell's health probe fails (`useHealth`, every 3 s while down) this non-blocking notice
 * says the console is updating — the page and any unsaved form stay as they are, and a GET
 * the page makes meanwhile retries by itself (`lib/api.ts`). Once health answers on a new
 * build the `NewVersionBanner` takes over.
 */
export function RestartingNotice({ down }: { down: boolean }) {
  const { t } = useTranslation();
  if (!down) return null;
  return (
    <div className="v2-new-version restarting" role="status" data-testid="v2-restarting">
      <Icon name="loading" size={14} />
      <span>{t("v2.restarting.text")}</span>
    </div>
  );
}
