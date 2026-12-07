import { useState } from "react";
import { useTranslation } from "react-i18next";

import type { ConsoleUser } from "../../../lib/api";
import { useV2Toast } from "../../hooks";
import { Alert, Card, Field } from "../../ui";
import {
  type DataCreator,
  DEFAULT_MAX_DATA_DOMAINS,
  failureText,
  grantDataCreator,
  NAMESPACE_CREATOR_ROLE,
  problemText,
  revokeDataCreator,
  useDataCreator,
} from "./dataCreator";
import { GrantChip } from "./tags";

/**
 * The chip of an approval dialog: whether the account being approved may create data
 * domains. Renders nothing where the deployment has no data pages; where this
 * administrator cannot grant the role the chip is off, disabled, and says why.
 */
export function DataCreatorApprovalField({
  availability,
  on,
  onChange,
  testId,
}: {
  availability: DataCreator | null;
  on: boolean;
  onChange: (on: boolean) => void;
  testId: string;
}) {
  const { t } = useTranslation();
  if (!availability || availability.state === "absent") return null;
  const problem = availability.state === "problem" ? problemText(availability.why, availability.message) : null;
  return (
    <Field label={t("v2.users.dataRole.title")} hint={t("v2.users.dataRole.hint", { max: DEFAULT_MAX_DATA_DOMAINS })}>
      <div className="v2-users-chips" data-testid={testId}>
        <GrantChip
          on={on && !problem}
          disabled={problem !== null}
          title={NAMESPACE_CREATOR_ROLE}
          testId={`${testId}-creator`}
          onClick={() => onChange(!on)}
        >
          {t("v2.users.dataRole.creator")}
        </GrantChip>
      </div>
      {problem && (
        <p className="v2-users-chip-note" data-testid={`${testId}-why`}>
          {t(problem.key, problem.values)}
        </p>
      )}
    </Field>
  );
}

/**
 * On an account's page: the role as the data service holds it now, to grant or take back.
 * Renders nothing where the deployment has no data pages.
 */
export function DataRoleCard({ user }: { user: ConsoleUser }) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const { value, reload } = useDataCreator(user.email);
  const [busy, setBusy] = useState(false);
  if (!value || value.state === "absent") return null;

  const problem = value.state === "problem" ? problemText(value.why, value.message) : null;
  const on = value.state === "on";

  const toggle = async () => {
    setBusy(true);
    try {
      if (value.state === "on") {
        await revokeDataCreator(value.grantId);
        toast("success", t("v2.users.dataRole.revoked", { username: user.username }));
      } else {
        await grantDataCreator(user.email);
        toast("success", t("v2.users.dataRole.granted", { username: user.username }));
      }
    } catch (err) {
      toast("error", t("usersPage.actionFailed", { msg: failureText(err, t) }));
    } finally {
      setBusy(false);
      reload();
    }
  };

  return (
    <Card title={t("v2.users.dataRole.title")} sub={t("v2.users.dataRole.sub")} testId="v2-users-data-role">
      <div className="v2-users-chips">
        <GrantChip
          on={on}
          disabled={busy || problem !== null}
          title={NAMESPACE_CREATOR_ROLE}
          testId="v2-users-data-role-creator"
          onClick={() => void toggle()}
        >
          {t("v2.users.dataRole.creator")}
        </GrantChip>
      </div>
      {problem ? (
        <Alert tone="info" testId="v2-users-data-role-why">
          {t(problem.key, problem.values)}
        </Alert>
      ) : (
        <p className="v2-users-chip-note" data-testid="v2-users-data-role-hint">
          {on && value.limit !== undefined
            ? t("v2.users.dataRole.heldHint", { max: value.limit })
            : t("v2.users.dataRole.hint", { max: DEFAULT_MAX_DATA_DOMAINS })}
        </p>
      )}
    </Card>
  );
}
