import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";

import { browserNavigation } from "../../../auth/AuthGate";
import { apiAccessApi, type ApiPairingInfo } from "../../../lib/api";
import { useWorkspace } from "../../../workspace/workspace-context";
import { fmtTime } from "../../format";
import { Alert, Button, Card, Descriptions, Field, LinkButton, PageHeader, Spin } from "../../ui";
import { caughtText, days, errorText, isWholeCode, PAGE, tidyCode } from "./common";

/**
 * Confirm a program that asked to be paired — the page the program opens in the browser
 * (with its code in the address) or prints the address of (the person types the code).
 *
 * The page exists to stop a person from confirming somebody else's request: it shows what
 * the program says it is, which machine it says it runs on and when it asked, repeats
 * the code to compare with the program's, and asks for a deliberate tick before the button
 * works. Confirming then leaves for unified sign-in, where the password is entered again;
 * the console comes back here with `confirmed=1` or `error=<code>`.
 */
export function PairConfirm({
  code,
  confirmed,
  error,
}: {
  /** the user code from the address bar, if the program put it there */
  code: string;
  confirmed: boolean;
  /** why the confirmation did not go through (the console's redirect back) */
  error: string | null;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { current } = useWorkspace();
  const [typed, setTyped] = useState(tidyCode(code));
  const [pairing, setPairing] = useState<ApiPairingInfo | null>(null);
  const [loading, setLoading] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [ticked, setTicked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [denied, setDenied] = useState(false);

  const lookUp = async (value: string) => {
    setLoading(true);
    setProblem(null);
    setPairing(null);
    setTicked(false);
    try {
      setPairing(await apiAccessApi.pairing(value));
    } catch (err) {
      setProblem(caughtText(t, err));
    } finally {
      setLoading(false);
    }
  };

  // a code in the address is looked up once; nothing is confirmed without the person
  const initial = tidyCode(code);
  useEffect(() => {
    if (!confirmed && !error && isWholeCode(initial)) void lookUp(initial);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per address
  }, [initial, confirmed, error]);

  const startOver = () => {
    setPairing(null);
    setProblem(null);
    setDenied(false);
    setTyped("");
    navigate(`${PAGE}?view=pair`, { replace: true });
  };

  const confirm = async () => {
    if (!pairing) return;
    if (!current) {
      setProblem(t("apiAccess.pair.noWorkspace"));
      return;
    }
    setBusy(true);
    setProblem(null);
    try {
      const { redirect } = await apiAccessApi.approve(pairing.user_code, current.id);
      browserNavigation.assign(redirect); // unified sign-in's password page
    } catch (err) {
      setProblem(caughtText(t, err));
      setBusy(false);
    }
  };

  const deny = async () => {
    if (!pairing) return;
    setBusy(true);
    try {
      await apiAccessApi.deny(pairing.user_code);
      setDenied(true);
      setPairing(null);
    } catch (err) {
      setProblem(caughtText(t, err));
    } finally {
      setBusy(false);
    }
  };

  const header = <PageHeader title={t("apiAccess.pair.title")} desc={t("apiAccess.pair.desc")} />;

  if (confirmed) {
    return (
      <>
        {header}
        <Card title={t("apiAccess.pair.confirmedTitle")} testId="v2-api-pair-confirmed">
          <Alert tone="success">{t("apiAccess.pair.confirmedBody")}</Alert>
          <p className="v2-muted" data-testid="v2-api-pair-signout-note">{t("apiAccess.signOutEnds")}</p>
          <p>
            <LinkButton onClick={() => navigate(PAGE)} testId="v2-api-pair-to-list">
              {t("apiAccess.pair.toList")}
            </LinkButton>
          </p>
        </Card>
      </>
    );
  }
  if (error) {
    return (
      <>
        {header}
        <Card title={t("apiAccess.errors.title")} testId="v2-api-pair-error">
          <Alert tone="error">{errorText(t, error)}</Alert>
          <p>
            <LinkButton onClick={startOver} testId="v2-api-pair-error-other">{t("apiAccess.pair.other")}</LinkButton>
          </p>
        </Card>
      </>
    );
  }
  if (denied) {
    return (
      <>
        {header}
        <Card testId="v2-api-pair-denied">
          <Alert tone="info">{t("apiAccess.pair.denied")}</Alert>
          <p>
            <LinkButton onClick={startOver} testId="v2-api-pair-other">{t("apiAccess.pair.other")}</LinkButton>
          </p>
        </Card>
      </>
    );
  }

  return (
    <>
      {header}
      {!pairing && (
        <Card title={t("apiAccess.pair.enterTitle")} testId="v2-api-pair-enter">
          <form
            className="v2-api-access-code-form"
            onSubmit={(event) => {
              event.preventDefault();
              if (isWholeCode(typed)) void lookUp(typed);
            }}
          >
            <Field label={t("apiAccess.pair.codeLabel")} hint={t("apiAccess.pair.codeHint")} error={problem}>
              <input
                className="v2-input mono"
                value={typed}
                autoComplete="off"
                spellCheck={false}
                onChange={(e) => setTyped(tidyCode(e.target.value))}
                data-testid="v2-api-pair-code"
              />
            </Field>
            <Button kind="primary" type="submit" disabled={loading || !isWholeCode(typed)} testId="v2-api-pair-lookup">
              {t("apiAccess.pair.lookUp")}
            </Button>
          </form>
          {loading && <Spin />}
        </Card>
      )}
      {pairing && (
        <Card testId="v2-api-pair-details">
          <Alert tone="warn" testId="v2-api-pair-warning">
            <b>{t("apiAccess.pair.warnTitle")}</b>
            <br />
            {t("apiAccess.pair.warnBody", { days: days(pairing.credential_ttl_seconds) })}
          </Alert>
          <Alert tone="info" testId="v2-api-pair-not-channel">
            {t("apiAccess.pair.notChannel", { days: days(pairing.credential_ttl_seconds) })}{" "}
            <LinkButton onClick={() => navigate(`${PAGE}?view=bind`)} testId="v2-api-pair-to-bind">
              {t("apiAccess.pair.toBind")}
            </LinkButton>
          </Alert>
          <div className="v2-api-access-usercode" data-testid="v2-api-pair-usercode">
            {pairing.user_code}
          </div>
          <Descriptions
            one
            items={[
              { label: t("apiAccess.pair.program"), value: pairing.client_name },
              { label: t("apiAccess.pair.machine"), value: pairing.client_host ?? "—" },
              { label: t("apiAccess.pair.at"), value: fmtTime(pairing.requested_at) },
              { label: t("apiAccess.pair.workspace"), value: current?.name ?? "—" },
            ]}
          />
          <label className="v2-api-access-tick">
            <input
              type="checkbox"
              checked={ticked}
              onChange={(e) => setTicked(e.target.checked)}
              data-testid="v2-api-pair-tick"
            />
            {t("apiAccess.pair.checkbox")}
          </label>
          {problem && <Alert tone="error">{problem}</Alert>}
          <div className="v2-api-access-actions">
            <Button kind="primary" disabled={!ticked || busy} onClick={() => void confirm()} testId="v2-api-pair-confirm">
              {t("apiAccess.pair.confirm")}
            </Button>
            <Button disabled={busy} onClick={() => void deny()} testId="v2-api-pair-deny">
              {t("apiAccess.pair.deny")}
            </Button>
            <span className="v2-muted">{t("apiAccess.pair.confirmHint")}</span>
          </div>
        </Card>
      )}
    </>
  );
}
