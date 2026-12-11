import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";

import { browserNavigation } from "../../../auth/AuthGate";
import { apiAccessApi, type ChannelBindingInfo, type ChannelBindingNumber } from "../../../lib/api";
import { fmtTime } from "../../format";
import { Alert, Button, Card, Descriptions, Field, LinkButton, PageHeader, Spin } from "../../ui";
import { caughtText, days, errorText, isWholeBindCode, PAGE, tidyBindCode } from "./common";

/**
 * Bind this account to a sender of a chat channel — the page a bot (Feishu) sends a
 * person to, with a ten-letter code the person types here
 * (`docs/cn/interfaces/channels.md` §3).
 *
 * It is NOT the page that connects a program (`PairConfirm`): another code shape, other
 * routes, and what it shows is what the console knows about a channel an administrator
 * registered — the bot, the one Agent it answers with, the environment (the channel's;
 * nothing is chosen here) and the tail of the sender's id, which the bot's message repeats
 * so that the person can compare. Confirming leaves for unified sign-in, where the password
 * is entered again; the console comes back with `confirmed=1&code=…` and the page then
 * shows the six digits the person sends back in the chat — to the bot and to nobody else.
 */
export function BindConfirm({
  code,
  confirmed,
  error,
}: {
  /** the binding code from the address bar (the console's own redirect back) */
  code: string;
  confirmed: boolean;
  /** why the confirmation did not go through (the console's redirect back) */
  error: string | null;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [typed, setTyped] = useState(confirmed || error ? "" : tidyBindCode(code));
  const [binding, setBinding] = useState<ChannelBindingInfo | null>(null);
  const [shown, setShown] = useState<ChannelBindingNumber | null>(null);
  const [loading, setLoading] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [ticked, setTicked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [denied, setDenied] = useState(false);

  const lookUp = async (value: string) => {
    setLoading(true);
    setProblem(null);
    setBinding(null);
    setTicked(false);
    try {
      setBinding(await apiAccessApi.binding(value));
    } catch (err) {
      setProblem(caughtText(t, err));
    } finally {
      setLoading(false);
    }
  };

  // after the password page: the number, asked for once per address. It lives in this
  // component's state only — not in the address, not in storage.
  const returned = tidyBindCode(code);
  useEffect(() => {
    if (!confirmed || error || !isWholeBindCode(returned)) return;
    let stale = false;
    setLoading(true);
    apiAccessApi
      .bindingNumber(returned)
      .then((answer) => {
        if (!stale) setShown(answer);
      })
      .catch((err: unknown) => {
        if (!stale) setProblem(caughtText(t, err));
      })
      .finally(() => {
        if (!stale) setLoading(false);
      });
    return () => {
      stale = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per address
  }, [returned, confirmed, error]);

  const startOver = () => {
    setBinding(null);
    setShown(null);
    setProblem(null);
    setDenied(false);
    setTyped("");
    navigate(`${PAGE}?view=bind`, { replace: true });
  };

  const confirm = async () => {
    if (!binding) return;
    setBusy(true);
    setProblem(null);
    try {
      const { redirect } = await apiAccessApi.approveBinding(binding.code);
      browserNavigation.assign(redirect); // unified sign-in's password page
    } catch (err) {
      setProblem(caughtText(t, err));
      setBusy(false);
    }
  };

  const deny = async () => {
    if (!binding) return;
    setBusy(true);
    try {
      await apiAccessApi.denyBinding(binding.code);
      setDenied(true);
      setBinding(null);
    } catch (err) {
      setProblem(caughtText(t, err));
    } finally {
      setBusy(false);
    }
  };

  const header = <PageHeader title={t("apiAccess.bind.title")} desc={t("apiAccess.bind.desc")} />;

  if (confirmed && !error) {
    return (
      <>
        {header}
        <Card title={t("apiAccess.bind.numberTitle")} testId="v2-api-bind-number-card">
          {loading && <Spin />}
          {problem && <Alert tone="error">{problem}</Alert>}
          {shown && (
            <>
              <p>{t("apiAccess.bind.numberBody", { bot: shown.channel.name })}</p>
              <div className="v2-api-access-usercode" data-testid="v2-api-bind-number">
                {shown.number}
              </div>
              <Alert tone="warn" testId="v2-api-bind-number-warning">
                <b>{t("apiAccess.bind.numberWarnTitle")}</b>
                <br />
                {t("apiAccess.bind.numberWarnBody", {
                  sender: shown.sender,
                  days: days(shown.credential_ttl_seconds),
                })}
              </Alert>
              <p className="v2-muted">
                {t("apiAccess.bind.numberEnds", { time: fmtTime(shown.expires_at), tries: shown.tries })}
              </p>
              <p className="v2-muted" data-testid="v2-api-bind-signout-note">{t("apiAccess.signOutEnds")}</p>
            </>
          )}
          <p>
            <LinkButton onClick={() => navigate(PAGE)} testId="v2-api-bind-to-list">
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
        <Card title={t("apiAccess.errors.title")} testId="v2-api-bind-error">
          <Alert tone="error">{errorText(t, error)}</Alert>
          <p>
            <LinkButton onClick={startOver} testId="v2-api-bind-error-other">{t("apiAccess.bind.other")}</LinkButton>
          </p>
        </Card>
      </>
    );
  }
  if (denied) {
    return (
      <>
        {header}
        <Card testId="v2-api-bind-denied">
          <Alert tone="info">{t("apiAccess.bind.denied")}</Alert>
          <p>
            <LinkButton onClick={startOver} testId="v2-api-bind-other">{t("apiAccess.bind.other")}</LinkButton>
          </p>
        </Card>
      </>
    );
  }

  return (
    <>
      {header}
      {!binding && (
        <Card title={t("apiAccess.bind.enterTitle")} testId="v2-api-bind-enter">
          <form
            className="v2-api-access-code-form"
            onSubmit={(event) => {
              event.preventDefault();
              if (isWholeBindCode(typed)) void lookUp(typed);
            }}
          >
            <Field label={t("apiAccess.bind.codeLabel")} hint={t("apiAccess.bind.codeHint")} error={problem}>
              <input
                className="v2-input mono"
                value={typed}
                autoComplete="off"
                spellCheck={false}
                onChange={(e) => setTyped(tidyBindCode(e.target.value))}
                data-testid="v2-api-bind-code"
              />
            </Field>
            <Button kind="primary" type="submit" disabled={loading || !isWholeBindCode(typed)} testId="v2-api-bind-lookup">
              {t("apiAccess.bind.lookUp")}
            </Button>
          </form>
          {loading && <Spin />}
        </Card>
      )}
      {binding && (
        <Card testId="v2-api-bind-details">
          <Alert tone="warn" testId="v2-api-bind-warning">
            <b>{t("apiAccess.bind.warnTitle")}</b>
            <br />
            {t("apiAccess.bind.warnBody", {
              sender: binding.sender,
              days: days(binding.credential_ttl_seconds),
            })}
          </Alert>
          <div className="v2-api-access-usercode" data-testid="v2-api-bind-usercode">
            {binding.code}
          </div>
          <Descriptions
            one
            items={[
              { label: t("apiAccess.bind.bot"), value: binding.channel.name },
              { label: t("apiAccess.bind.agent"), value: binding.agent.name ?? binding.agent.id },
              { label: t("apiAccess.bind.workspace"), value: binding.workspace.name ?? binding.workspace.id },
              { label: t("apiAccess.bind.sender"), value: binding.sender },
              { label: t("apiAccess.bind.at"), value: fmtTime(binding.requested_at) },
            ]}
          />
          <label className="v2-api-access-tick">
            <input
              type="checkbox"
              checked={ticked}
              onChange={(e) => setTicked(e.target.checked)}
              data-testid="v2-api-bind-tick"
            />
            {t("apiAccess.bind.checkbox")}
          </label>
          {problem && <Alert tone="error">{problem}</Alert>}
          <div className="v2-api-access-actions">
            <Button kind="primary" disabled={!ticked || busy} onClick={() => void confirm()} testId="v2-api-bind-confirm">
              {t("apiAccess.bind.confirm")}
            </Button>
            <Button disabled={busy} onClick={() => void deny()} testId="v2-api-bind-deny">
              {t("apiAccess.bind.deny")}
            </Button>
            <span className="v2-muted">{t("apiAccess.pair.confirmHint")}</span>
          </div>
        </Card>
      )}
    </>
  );
}
