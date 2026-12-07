import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

import { api, type ReplayDatasetScope, type ReplayIdentity } from "../lib/api";
import { formatInZone, parseTimestamp } from "../lib/timestamps";
import { useLoad } from "./hooks";
import { minutesLeft } from "./replayIdentity";
import { Alert } from "./ui";

/**
 * What a person is told BEFORE they start a replay of an agent — an evaluation run that
 * replays a dataset, a round of canary traffic, a prompt optimisation's rollouts:
 * the replay is sent as THEM, so the agent calls the tools they may
 * call and reads the data they may read, and what it says is theirs and an administrator's
 * to read. For an agent that reads data through COA it needs their sign-in for as long as
 * it sends turns: the notice says until when that lasts and that signing out ends it. A
 * replay that cannot be sent as them at all says why here, before anything is started.
 *
 * With a `dataset` the same notice also says WHOSE questions will be sent:
 * a dataset is shared, so the questions may be somebody else's — and they are sent as the
 * person who starts the replay. Questions the caller neither wrote nor ran before have to
 * be confirmed here; `onQuestionsConfirmed` receives their fingerprint (or `null` when the box is
 * cleared, the dataset changes, or nothing needs confirming), and the call site sends it as
 * `confirm_questions`. The backend refuses the replay without it, so this is one notice,
 * not a second prompt.
 * Renders nothing while loading, without an agent, or when the question cannot be asked.
 */
export function ReplayIdentityNotice({
  agentId,
  dataset,
  onQuestionsConfirmed,
}: {
  agentId: string | null | undefined;
  dataset?: ReplayDatasetScope | null;
  onQuestionsConfirmed?: (fingerprint: string | null) => void;
}) {
  const { t, i18n } = useTranslation();
  const scope = `${dataset?.runId ?? ""}|${dataset?.datasetId ?? ""}|${dataset?.cloudDatasetId ?? ""}|${dataset?.version ?? ""}|${dataset?.split ?? ""}`;
  const load = useLoad<ReplayIdentity | null>(
    () => (agentId ? api.replayIdentity(agentId, dataset).catch(() => null) : Promise.resolve(null)),
    `replay-identity:${agentId ?? ""}:${scope}`,
  );
  const info = load.data;
  const questions = info?.questions ?? null;
  const [confirmed, setConfirmed] = useState<string | null>(null);
  const fingerprint = questions?.needs_confirmation ? questions.fingerprint : null;
  // what was confirmed is THIS content: another dataset, or the same one after an edit,
  // has another fingerprint and is not confirmed
  const ticked = fingerprint !== null && confirmed === fingerprint;
  useEffect(() => {
    onQuestionsConfirmed?.(ticked ? fingerprint : null);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- the callback is the call site's setter
  }, [ticked, fingerprint]);
  if (!agentId || !info) return null;
  if (!info.sendable && info.refusal) {
    return (
      <Alert tone="error" testId="v2-replay-identity" data-code={info.refusal.code}>
        <div>{t("v2.replayIdentity.refused")}</div>
        <div className="sub">
          {t(`v2.replayIdentity.code.${info.refusal.code.replace(/^evaluation\./, "")}`, { defaultValue: info.refusal.message })}
        </div>
      </Alert>
    );
  }
  const left = minutesLeft(info.sign_in_expires_at);
  const until = parseTimestamp(info.sign_in_expires_at);
  return (
    <Alert tone={info.needs.coa ? "warn" : "info"} testId="v2-replay-identity">
      <div>{t("v2.replayIdentity.asYou", { name: info.initiator ?? "" })}</div>
      {questions && !questions.mine && (
        <div className="sub" data-testid="v2-replay-identity-questions">
          {questions.author_known && questions.author
            ? t("v2.replayIdentity.othersQuestions", { author: questions.author, count: questions.count })
            : t("v2.replayIdentity.unknownQuestions", { count: questions.count })}
        </div>
      )}
      {fingerprint !== null && (
        <label className="sub" style={{ display: "flex", gap: 6, alignItems: "flex-start", marginTop: 4 }}>
          <input
            type="checkbox"
            data-testid="v2-replay-identity-confirm"
            checked={ticked}
            onChange={(e) => setConfirmed(e.target.checked ? fingerprint : null)}
          />
          <span>{t("v2.replayIdentity.confirmQuestions")}</span>
        </label>
      )}
      {info.needs.coa && until && left != null && (
        <div className="sub" data-testid="v2-replay-identity-sign-in">
          {t("v2.replayIdentity.signIn", {
            until: formatInZone(until, i18n.language, { hour: "2-digit", minute: "2-digit" }),
            hours: Math.floor(left / 60),
            minutes: left % 60,
          })}
        </div>
      )}
    </Alert>
  );
}
