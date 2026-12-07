// Who the data pages are shown to: the person the console's own session belongs to, and
// nobody else. The pages hold no token: their
// requests carry the console's session cookie, and the console's host adds that person's
// token on the way to COA. So there is no sign-in to do here — only one case to tell
// apart: the built-in administrator has no account at the identity provider, so COA has
// nobody to answer for, and the pages say so instead of loading.
import { useMemo, type ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { useAuth } from "../auth/auth-context";
import { UserProvider } from "../coa/auth";

export function CoaSession({ children }: { children: ReactNode }) {
  const { userId, username, email, logout } = useAuth();
  const { t } = useTranslation();
  const user = useMemo(
    // groups: the identity provider's, which the console does not keep; the Profile
    // page's roles come from COA's own grants
    () => (userId ? { userid: userId, name: username ?? "", email: email ?? "", groups: [] } : null),
    [userId, username, email],
  );
  if (!user)
    return (
      <div className="v2-empty" data-testid="coa-no-identity" role="note">
        <p>{t("v2.coa.noIdentity")}</p>
      </div>
    );
  return (
    <UserProvider user={user} logout={logout}>
      {children}
    </UserProvider>
  );
}
