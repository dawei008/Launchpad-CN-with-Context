import { useTranslation } from "react-i18next";

import { Icon } from "../../../components/Icon";
import type { DataIdentityReason } from "../../../lib/data-identity";

/**
 * A data tool call that read nothing because it carried no person's identity
 * (`lib/data-identity.ts`): what happened, whether asking again helps and whom to ask, in the
 * console's language and by the refusal's own reason — next to whatever the agent's model
 * made of the English tool error. `raw` is that error, kept under a toggle (the tool card
 * above already shows it when the notice follows a tool card).
 */
export function DataIdentityNotice({ reason, tool, raw }: { reason: DataIdentityReason; tool?: string | null; raw?: string }) {
  const { t } = useTranslation();
  return (
    <div className="v2-chat-auth v2-chat-data-identity" data-testid="data-identity-notice" data-reason={reason}>
      <div className="v2-chat-auth-head">
        <Icon name="user-off" size={15} />
        <strong>{t("v2.chat.dataIdentity.title")}</strong>
        {tool ? <span className="mono">{tool}</span> : null}
      </div>
      <div className="v2-chat-auth-body" data-testid="data-identity-text">
        {t(`v2.chat.dataIdentity.reason.${reason}`)}
      </div>
      {raw ? (
        <details className="v2-chat-policy-raw" data-testid="data-identity-raw">
          <summary data-testid="data-identity-raw-toggle">{t("v2.chat.dataIdentity.rawToggle")}</summary>
          <code>{raw}</code>
        </details>
      ) : null}
    </div>
  );
}
