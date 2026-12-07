import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";

import { copyBrowserText } from "../../../lib/browser-compat";
import { apiAccessApi, type IssuedApiCredential } from "../../../lib/api";
import { fmtTime } from "../../format";
import { useV2Toast } from "../../hooks";
import { Alert, Button, Card, Descriptions, LinkButton, PageHeader, Spin } from "../../ui";
import { errorText, PAGE } from "./common";

/**
 * The one-time display of a credential asked for on this page. The console returns here
 * from unified sign-in; the page then collects the credential (the server hands it over
 * once) and shows it until the person leaves. It is kept in this component's state only:
 * never in the address, never in storage.
 */
export function Issued({ confirmed, error }: { confirmed: boolean; error: string | null }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const toast = useV2Toast();
  const [issued, setIssued] = useState<IssuedApiCredential | null>(null);
  const [nothing, setNothing] = useState(false);
  const asked = useRef(false);

  useEffect(() => {
    if (!confirmed || error || asked.current) return;
    asked.current = true; // the server spends the request on the first answer: ask once
    apiAccessApi
      .collect()
      .then(setIssued)
      .catch(() => setNothing(true));
  }, [confirmed, error]);

  const back = () => navigate(PAGE, { replace: true });
  const copy = async () => {
    if (issued && (await copyBrowserText(issued.token))) toast("success", t("apiAccess.issued.copied"));
  };

  const header = <PageHeader title={t("apiAccess.issued.title")} />;
  if (error) {
    return (
      <>
        {header}
        <Card title={t("apiAccess.errors.title")} testId="v2-api-issued-error">
          <Alert tone="error">{errorText(t, error)}</Alert>
          <p>
            <LinkButton onClick={back} testId="v2-api-issued-error-back">{t("apiAccess.issued.back")}</LinkButton>
          </p>
        </Card>
      </>
    );
  }
  if (!confirmed || nothing) {
    return (
      <>
        {header}
        <Card testId="v2-api-issued-nothing">
          <Alert tone="info">{t("apiAccess.issued.nothing")}</Alert>
          <p>
            <LinkButton onClick={back} testId="v2-api-issued-back">{t("apiAccess.issued.back")}</LinkButton>
          </p>
        </Card>
      </>
    );
  }
  if (!issued) {
    return (
      <>
        {header}
        <Card>
          <Spin label={t("apiAccess.issued.collecting")} />
        </Card>
      </>
    );
  }
  return (
    <>
      {header}
      <Card testId="v2-api-issued">
        <Alert tone="warn">{t("apiAccess.issued.once")}</Alert>
        <p className="v2-muted" data-testid="v2-api-issued-signout-note">{t("apiAccess.signOutEnds")}</p>
        <pre className="v2-api-access-code token" data-testid="v2-api-issued-token">
          {issued.token}
        </pre>
        <div className="v2-api-access-actions">
          <Button kind="primary" onClick={() => void copy()} testId="v2-api-issued-copy">
            {t("apiAccess.issued.copy")}
          </Button>
          <Button onClick={back} testId="v2-api-issued-done">
            {t("apiAccess.issued.done")}
          </Button>
        </div>
        <Descriptions
          items={[
            { label: t("apiAccess.col.name"), value: issued.name },
            { label: t("apiAccess.col.expires"), value: fmtTime(issued.expires_at) },
          ]}
        />
      </Card>
    </>
  );
}
