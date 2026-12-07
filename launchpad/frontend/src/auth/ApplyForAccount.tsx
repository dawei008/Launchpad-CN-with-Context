import { useTranslation } from "react-i18next";

import { Icon } from "../components/Icon";

/**
 * "Apply for an account", under the sign-in button: a plain navigation to the backend
 * route that sends the browser on to the identity provider's own registration page.
 * The login name, the password and the contact address are typed there — this console
 * never sees them — and the account that creates cannot sign in until an administrator
 * approves it in Users. Rendered only while the backend offers it (`apply_url`).
 */
export function ApplyForAccount({ applyUrl }: { applyUrl: string }) {
  const { t } = useTranslation();
  return (
    <div className="v2-auth-apply" data-testid="auth-apply">
      <a className="v2-btn v2-auth-submit" href={applyUrl} data-testid="auth-apply-button">
        <Icon name="user-add" size={16} />
        {t("auth.apply.button")}
      </a>
      <p className="sub">{t("auth.apply.hint")}</p>
    </div>
  );
}
