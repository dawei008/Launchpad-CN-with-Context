import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useLocation, useSearchParams } from "react-router-dom";

import { api, errorMessage, type ScorecardAgent, type ScorecardRun } from "../../../lib/api";
import type { EvaluationRunInfo } from "../../../lib/evaluation";
import { useV2Toast } from "../../hooks";
import { Alert, Button, Descriptions, Field, Modal } from "../../ui";
import { backState } from "./back";
import { defaultRunName, RUN_NAME_MAX } from "./runName";
import { benchName, evaluatorList, runSourceText } from "./scorecardText";
import { useEvaluatorNames } from "../../useEvaluatorNames";
import { ReplayIdentityNotice } from "../../ReplayIdentityNotice";

/**
 * 再评一次: evaluate the agent as it is now on the source run's own scope (the same
 * dataset and pinned version, or the same window) with the same evaluators — one
 * `POST /api/eval/runs/{id}/rerun`. The task name is the person's to give: the box is
 * empty and shows the default name ("<benchmark> · #<current> · <MM-DD>") in grey, which
 * the run takes when nothing is typed — a name typed into a box that already held the
 * default would come out as the two run together. (CN: no budget notice — per-person budgets
 * are not ported.)
 */
export function RerunDialog({
  agent,
  source,
  onClose,
  onStarted,
}: {
  agent: ScorecardAgent;
  source: ScorecardRun;
  onClose: () => void;
  onStarted: (run: EvaluationRunInfo) => void;
}) {
  const { t } = useTranslation();
  useEvaluatorNames(); // custom evaluators by name
  const toast = useV2Toast();
  const [, setParams] = useSearchParams();
  const location = useLocation();
  const [fallbackName] = useState(() => defaultRunName(t, benchName(t, source.benchmark), agent.current_seq));
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmQuestions, setConfirmQuestions] = useState<string | null>(null);

  const start = async () => {
    const chosen = name.trim() || fallbackName;
    setBusy(true);
    setError(null);
    try {
      const run = await api.rerunEvaluationRun(source.id, {
        name: chosen.slice(0, RUN_NAME_MAX),
        // somebody else's questions, confirmed in the notice below (the backend refuses without)
        ...(confirmQuestions ? { confirm_questions: confirmQuestions } : {}),
      });
      toast("success", t("v2.scorecard.rerun.started", { name: run.name || chosen }));
      onStarted(run);
    } catch (err) {
      setError(errorMessage(err));
      setBusy(false);
    }
  };

  const seq = agent.current_seq;
  const size = source.benchmark.size;
  const data = [
    runSourceText(t, source),
    source.scope === "cloud" && !source.dataset_version ? t("v2.scorecard.rerun.draft") : null,
    size != null && source.scope !== "window" ? t("v2.scorecard.benchSize", { count: size }) : null,
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <Modal
      open
      title={t("v2.scorecard.rerun.title")}
      onClose={onClose}
      testId="v2-scorecard-rerun"
      footer={
        <>
          <Button onClick={onClose}>{t("v2.common.cancel")}</Button>
          <Button onClick={() => setParams({ view: "new", from: `run:${source.id}` }, { state: backState(location.search) })} testId="v2-scorecard-rerun-wizard">
            {t("v2.scorecard.rerun.wizard")}
          </Button>
          <Button kind="primary" disabled={busy} onClick={() => void start()} testId="v2-scorecard-rerun-confirm">
            {busy ? t("v2.scorecard.rerun.starting") : t("v2.scorecard.rerun.start")}
          </Button>
        </>
      }
    >
      <div className="v2-stack">
        <p className="v2-sc-intro">{t("v2.scorecard.rerun.intro")}</p>
        <Descriptions
          one
          items={[
            {
              label: t("v2.scorecard.rerun.agent"),
              value:
                seq != null
                  ? t("v2.scorecard.rerun.agentValue", { name: agent.name, seq })
                  : `${agent.name} · ${t("v2.scorecard.noVersion")}`,
            },
            { label: t("v2.scorecard.rerun.data"), value: data },
            { label: t("v2.scorecard.rerun.evaluators"), value: evaluatorList(t, source.evaluators) || "—" },
          ]}
        />
        {(source.scope === "dataset" || source.scope === "cloud") && (
          <ReplayIdentityNotice agentId={agent.agent_id} dataset={{ runId: source.id }} onQuestionsConfirmed={setConfirmQuestions} />
        )}
        <Field label={t("v2.tasks.colName")} hint={t("v2.scorecard.rerun.nameHint")}>
          <input
            className="v2-input"
            value={name}
            placeholder={fallbackName}
            maxLength={RUN_NAME_MAX}
            onChange={(e) => setName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !busy) void start();
            }}
            aria-label={t("v2.tasks.colName")}
            data-testid="v2-scorecard-rerun-name"
          />
        </Field>
        <Alert tone="info">
          {seq != null ? t("v2.scorecard.rerun.note", { seq }) : t("v2.scorecard.rerun.noteNoVersion")}
        </Alert>
        {error && <Alert tone="error">{error}</Alert>}
      </div>
    </Modal>
  );
}
