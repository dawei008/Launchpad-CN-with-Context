import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { useLocation } from "react-router-dom";

import { useAccessWatch, useAuth } from "../auth/auth-context";
import { Icon } from "../components/Icon";
import { Button } from "./ui";

/**
 * An administrator changed this account's role or permissions while a page was open.
 * The gate reads the account again when a request is
 * refused for a role or a permission, and — asked from here — when the person moves to
 * another page or looks at the window again, so a grant shows up without a reload too.
 * When what the account may do did change, the navigation and the page already follow it
 * (a page it may no longer open reads "no permission" and whom to ask); this line says
 * why they changed. It stays until it is closed.
 */
export function AccessChangedNotice() {
  const { t } = useTranslation();
  const { authRequired } = useAuth();
  const { accessChanged, refreshAccess } = useAccessWatch();
  const { pathname } = useLocation();
  const [seen, setSeen] = useState(0);

  useEffect(() => {
    if (authRequired) refreshAccess();
  }, [authRequired, pathname, refreshAccess]);

  useEffect(() => {
    if (!authRequired) return;
    const look = () => {
      if (document.visibilityState === "visible") refreshAccess();
    };
    window.addEventListener("focus", look);
    document.addEventListener("visibilitychange", look);
    return () => {
      window.removeEventListener("focus", look);
      document.removeEventListener("visibilitychange", look);
    };
  }, [authRequired, refreshAccess]);

  if (accessChanged <= seen) return null;
  return (
    <div className="v2-new-version" role="status" data-testid="v2-access-changed">
      <Icon name="info" size={14} />
      <span>{t("auth.accessChanged")}</span>
      <span className="v2-new-version-actions">
        <Button size="sm" onClick={() => setSeen(accessChanged)} testId="v2-access-changed-ok">
          {t("v2.common.close")}
        </Button>
      </span>
    </div>
  );
}
