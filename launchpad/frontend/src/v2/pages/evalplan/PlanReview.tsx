import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import {
  api,
  type EvalPlan,
  type EvalPlanContent,
  type EvalPlanEvaluator,
  type EvalPlanGoldenTest,
  type EvalPlanOperation,
  type EvalPlanResource,
  type EvalPlanState,
} from "../../../lib/api";
import {
  asArray,
  asRecord,
  compactRule,
  type DeployedAgent,
  planBlockGoldenTest,
  planConfirmScenarios,
  planDropEvaluator,
  planEditScenario,
  MAX_SCENARIO_TURNS,
  planUnblockGoldenTest,
  type ScenarioEdit,
  scenarioEditOf,
  scenarioEditValid,
  scenariosWithoutAnswer,
  type TurnEdit,
} from "../../../lib/eval-plan";
import { EvalGateBadge } from "../../../components/EvalGateBadge";
import { planRecommendationGate, unresolvedBlockingCount } from "../../../lib/evalPlanGate";
import { localizedNote, type PlanNoteDetail } from "../../../lib/plan-notes";
import { Icon } from "../../../components/Icon";
import { Alert, Button, Confirm, Descriptions, Field, LinkButton, Modal, Table, Tag, type TagTone } from "../../ui";
import { NextStepsCard } from "./NextSteps";
import { evalResourceV2Link } from "./classicUrl";
import { SECTION_IDS } from "./common";
import { ValidationErrorList } from "./ValidationErrors";
import { errorDetails } from "../../../lib/validation-errors";

/**
 * The reviewed evaluation plan of one generated source — steps 2 to 4 of the "generate an
 * evaluation plan" wizard, one mounted component so the plan state survives the steps:
 *
 * - `edit`: review the mapping (generated test scenarios → dataset scenarios or blocked;
 *   suggestions → evaluators), confirm / rewrite / block scenarios, remove evaluators or
 *   edit as JSON — every change is a new plan revision;
 * - `confirm`: what exactly will be created, the disclosure, and the one click;
 * - `create`: the progress of the creation, retry, cleanup, and what to do next.
 *
 * Nothing here runs an evaluation or deploys an agent.
 */

export type PlanStage = "edit" | "confirm" | "create";

/** What the wizard's footer needs to know about the plan. */
export interface PlanProgress {
  loaded: boolean;
  /** the newest plan revision can be created as it stands */
  creatable: boolean;
  /** why it cannot (shown next to the disabled "next" button) */
  reason?: string;
  /** the newest plan revision already has an operation (the wizard is on its last step) */
  hasOperation: boolean;
  busy: boolean;
}

const POLL_MS = 3000;
const POLL_BACKOFF_MAX_MS = 15000;

const OP_TONE: Record<string, TagTone> = {
  queued: "gray",
  running: "blue",
  succeeded: "green",
  partial: "orange",
  failed: "red",
  cleaning: "blue",
  cleaned: "gray",
};

const RES_TONE: Record<string, TagTone> = {
  pending: "gray",
  accepted: "blue",
  ready: "green",
  failed: "red",
  conflict: "red",
  blocked: "gray",
  skipped: "gray",
  retained: "orange",
  deleted: "gray",
  delete_failed: "red",
};

const PLAN_TONE: Record<string, TagTone> = {
  draft: "orange",
  invalid: "red",
  approved: "green",
  superseded: "gray",
};

const CLOUD_KINDS = new Set(["judge", "derived", "code"]);
// the platform's own sentence on a scenario it drafted: said once above the table
const GENERATED_NOTE_CODES = new Set(["evaluation_plan.note.generated_scenario", "evaluation_plan.note.generated_conversation"]);
const HISTORY_VIEW_ID = "v2-evalplan-history-view";
const MAX_INPUT = 8000;
const MAX_ANSWER = 2000;

type Scenario = NonNullable<EvalPlanContent["scenarios"]>[number];
type Blocked = NonNullable<EvalPlanContent["blocked_golden_tests"]>[number];
type Recommendation = NonNullable<EvalPlanContent["recommendations"]>[number];

export function PlanReview({
  sourceId, stage, canMaterialize, workspaceId, apiMessage, onError, agent, onProgress, onStage,
}: {
  sourceId: string;
  stage: PlanStage;
  canMaterialize: boolean;
  workspaceId: string | null;
  apiMessage: (err: unknown) => string;
  onError: (message: string) => void;
  /** the Agent the plan was generated for (the next steps run an evaluation on it) */
  agent: DeployedAgent | null;
  onProgress?: (progress: PlanProgress) => void;
  /** asks the wizard to show another step (the creation started; a plan needs editing) */
  onStage?: (stage: PlanStage) => void;
}) {
  const { t } = useTranslation();
  const [state, setState] = useState<EvalPlanState | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const busyRef = useRef(false);
  const [jsonDraft, setJsonDraft] = useState<string | null>(null);
  const [jsonError, setJsonError] = useState<string | null>(null);
  const [acknowledged, setAcknowledged] = useState(false);
  const [confirmRedraft, setConfirmRedraft] = useState(false);
  const [editing, setEditing] = useState<{ goldenTestId: string; form: ScenarioEdit } | null>(null);
  const [confirmCleanup, setConfirmCleanup] = useState<EvalPlanOperation | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [blocking, setBlocking] = useState<{ goldenTestId: string; reason: string } | null>(null);
  const [pollError, setPollError] = useState<string | null>(null);
  const [pollFailures, setPollFailures] = useState(0);
  // the earlier-plan operation opened read-only from 「更早的操作」
  const [viewing, setViewing] = useState<string | null>(null);

  // staleness: a generation bumps on every source/workspace change and on unmount
  const generation = useRef(0);
  const alive = useRef(true);
  const ctx = useRef({ sourceId, workspaceId });
  ctx.current = { sourceId, workspaceId };
  const stillCurrent = useCallback((gen: number) => alive.current && generation.current === gen, []);

  const load = useCallback(() => {
    const gen = generation.current;
    const { sourceId: cid, workspaceId: wid } = ctx.current;
    setLoadError(null);
    void api
      .evalPlan(cid, wid)
      .then((res) => { if (stillCurrent(gen)) setState(res); })
      .catch((err) => { if (stillCurrent(gen)) setLoadError(apiMessage(err)); });
  }, [apiMessage, stillCurrent]);

  useEffect(() => {
    alive.current = true;
    generation.current += 1;
    setState(null);
    setJsonDraft(null);
    setJsonError(null);
    setActionError(null);
    setBusy(false);
    busyRef.current = false;
    setPollError(null);
    setPollFailures(0);
    setAcknowledged(false);
    setConfirmRedraft(false);
    setEditing(null);
    setConfirmCleanup(null);
    setViewing(null);
    load();
    return () => {
      alive.current = false;
      generation.current += 1;
    };
  }, [sourceId, workspaceId, load]);

  const plans = asArray<EvalPlan>(state?.plans);
  const current = plans.length ? plans[plans.length - 1] : null;
  const operations = asArray<EvalPlanOperation>(state?.operations);
  // the operation of THIS plan revision only — never a fallback to an older one
  const operation = current ? operations.find((o) => o.plan_id === current.id) ?? null : null;
  const history = operations.filter((o) => o.id !== operation?.id);
  const viewed = viewing ? history.find((o) => o.id === viewing) ?? null : null;
  // a newer plan revision with no operation of its own says that an earlier
  // revision already created assets (the latest one whose operation still stands) — they
  // live on under 「更早的操作」, not gone
  const earlier = current && !operation
    ? history
      .filter((o) => o.plan_revision < current.revision && (o.status === "succeeded" || o.status === "partial"))
      .sort((a, b) => b.plan_revision - a.plan_revision)[0] ?? null
    : null;
  const earlierDataset = earlier
    ? asArray<EvalPlanResource>(earlier.resources).find((r) => r.kind === "dataset" && asRecord(r.result).dataset_id) ?? null
    : null;
  const openHistory = (id: string) => {
    setViewing(id);
    requestAnimationFrame(() => document.getElementById(HISTORY_VIEW_ID)?.scrollIntoView?.({ block: "nearest", behavior: "smooth" }));
  };
  // poll a live operation, retrying after failures with backoff and a visible error
  useEffect(() => {
    if (!operation || !(operation.status === "queued" || operation.status === "running")) {
      setPollError(null);
      return;
    }
    const gen = generation.current;
    const { sourceId: cid, workspaceId: wid } = ctx.current;
    const opId = operation.id;
    const delay = Math.min(POLL_MS * 2 ** pollFailures, POLL_BACKOFF_MAX_MS);
    const timer = window.setTimeout(() => {
      void api
        .evalPlanOperation(cid, opId, wid)
        .then((res) => {
          if (!stillCurrent(gen)) return;
          setPollError(null);
          setPollFailures(0);
          setState((prev) => prev
            ? { ...prev, operations: prev.operations.map((o) => (o.id === res.operation.id ? res.operation : o)) }
            : prev);
        })
        .catch((err) => {
          if (!stillCurrent(gen)) return;
          setPollError(apiMessage(err));
          setPollFailures((n) => n + 1);
        });
    }, delay);
    return () => window.clearTimeout(timer);
  }, [operation, pollFailures, apiMessage, stillCurrent]);

  const run = useCallback(
    async (
      fn: () => Promise<EvalPlanState | { operation: EvalPlanOperation }>,
      after?: () => void,
    ) => {
      if (busyRef.current) return;
      const gen = generation.current;
      busyRef.current = true;
      setBusy(true);
      setActionError(null);
      try {
        const res = await fn();
        if (!stillCurrent(gen)) return;
        after?.();
        if ("plans" in res) setState(res);
        else {
          setState((prev) => prev
            ? {
              ...prev,
              operations: prev.operations.some((o) => o.id === res.operation.id)
                ? prev.operations.map((o) => (o.id === res.operation.id ? res.operation : o))
                : [...prev.operations, res.operation],
            }
            : prev);
          load(); // the plan's own status (draft → approved) changed too
        }
      } catch (err) {
        if (!stillCurrent(gen)) return;
        const message = apiMessage(err);
        setActionError(message);
        onError(message);
      } finally {
        if (stillCurrent(gen)) {
          busyRef.current = false;
          setBusy(false);
        }
      }
    },
    [apiMessage, onError, stillCurrent, load],
  );

  const edit = (content: Record<string, unknown>, after?: () => void) =>
    void run(() => api.evalPlanEdit(sourceId, content, workspaceId), after);

  // a fresh platform draft: the current draft's edits are discarded (confirmed first)
  const redraft = () =>
    run(() => api.evalPlanPrepare(sourceId, workspaceId), () => setJsonDraft(null));

  const saveJson = () => {
    if (jsonDraft === null) return;
    let parsed: Record<string, unknown>;
    try {
      parsed = JSON.parse(jsonDraft) as Record<string, unknown>;
    } catch (err) {
      setJsonError(err instanceof Error ? err.message : String(err));
      return;
    }
    setJsonError(null);
    edit(parsed, () => setJsonDraft(null));
  };

  const content = asRecord(current?.content) as Partial<EvalPlanContent>;
  const evaluators = asArray<EvalPlanEvaluator>(content.evaluators);
  const recommendations = asArray<Recommendation>(content.recommendations);
  const scenarios = asArray<Scenario>(content.scenarios);
  const blocked = asArray<Blocked>(content.blocked_golden_tests);
  const noteDetails = current?.note_details;
  const invalid = !!current && current.validation_errors.length > 0;
  const reviewPending = scenarios.filter((s) => s?.review_required).length;
  // every validation error is the server's "scenarios need review" (its code, not its wording)
  const errorCodes = asArray<{ code?: string }>(current?.validation_error_details).map((d) => d?.code);
  const onlyReviewPending = !!current && current.status === "invalid" && reviewPending > 0
    && errorCodes.length > 0 && errorCodes.every((code) => code === "evaluation_plan.review_pending");
  // A plan whose members have the expected shape is shown as tables even while it
  // does not validate yet; only a malformed plan falls back to the raw dump.
  const structured = !!current && Array.isArray(content.scenarios) && Array.isArray(content.evaluators);
  const summary = current?.summary;
  const creatable = !!current && current.status === "draft" && !invalid && canMaterialize && !operation;
  const createReason = !current
    ? undefined
    : !canMaterialize
      ? t("evalPlan.noPermission")
      : invalid
        ? reviewPending ? t("evalPlan.reviewPending", { n: reviewPending }) : t("evalPlan.fixErrors")
        : jsonDraft !== null ? t("evalPlan.jsonOpen") : undefined;
  const opResources = asArray<EvalPlanResource>(operation?.resources);
  const rowEditable = stage === "edit" && !operation && jsonDraft === null;
  const currentContent = asRecord(current?.content);
  const goldenTests = asArray<EvalPlanGoldenTest>(state?.golden_tests);
  const unanswered = scenariosWithoutAnswer(currentContent);
  const hasOperation = !!operation;

  // the wizard's footer follows the plan
  const progressRef = useRef(onProgress);
  progressRef.current = onProgress;
  const loaded = state !== null;
  const proceed = creatable && jsonDraft === null;
  useEffect(() => {
    progressRef.current?.({ loaded, creatable: proceed, reason: createReason, hasOperation, busy });
  }, [loaded, proceed, createReason, hasOperation, busy]);
  // a plan that already has its operation belongs on the last step; one that stopped
  // being creatable while the person looks at the confirmation goes back to the editor
  const stageRef = useRef(onStage);
  stageRef.current = onStage;
  useEffect(() => {
    if (!loaded) return;
    if (hasOperation && stage !== "create") stageRef.current?.("create");
    else if (!hasOperation && stage === "create") stageRef.current?.("edit");
    else if (!hasOperation && stage === "confirm" && !proceed) stageRef.current?.("edit");
  }, [loaded, hasOperation, proceed, stage]);

  // scenario rows and blocked golden tests share one table
  type Row = { kind: "scenario"; s: Scenario } | { kind: "blocked"; b: Blocked };
  const rows: Row[] = [
    ...scenarios.map((s): Row => ({ kind: "scenario", s })),
    ...blocked.map((b): Row => ({ kind: "blocked", b })),
  ];

  return (
    <>
      <section id={SECTION_IDS.evaluation} className="v2-card" data-testid="v2-evalplan" data-workspace={workspaceId ?? ""}>
        <div className="v2-card-body">
          <h2 className="v2-sec-title">
            {t(`evalPlan.stageTitle.${stage}`)}
            <span className="sub">{t(`evalPlan.stageSub.${stage}`)}</span>
            {current && (
              <span className="end">
                <Tag tone="outline">{t("evalPlan.planRevision", { n: current.revision })}</Tag>
                {/* a plan whose only "error" is scenarios waiting for the person is not broken:
                    it says how many wait, in the waiting colour */}
                {onlyReviewPending
                  ? <Tag tone="orange" dot testId="v2-evalplan-status">{t("evalPlan.planStatus.reviewPending", { n: reviewPending })}</Tag>
                  : <Tag tone={PLAN_TONE[current.status] ?? "gray"} dot testId="v2-evalplan-status">{t(`evalPlan.planStatus.${current.status}`)}</Tag>}
              </span>
            )}
          </h2>
          {stage === "edit" && <Alert>{t("evalPlan.scopeNote")}</Alert>}
          {earlier && stage !== "create" && (
            <div style={{ marginTop: 8 }}>
              <Alert
                testId="v2-evalplan-earlier-assets"
                action={
                  <span className="v2-actions">
                    {earlierDataset && evalResourceV2Link(earlierDataset) && (
                      <Link to={evalResourceV2Link(earlierDataset)!} data-testid="v2-evalplan-earlier-assets-dataset">{t("evalPlan.openDataset")} ›</Link>
                    )}
                    <LinkButton onClick={() => openHistory(earlier.id)} testId="v2-evalplan-earlier-assets-view">
                      {t("evalPlan.historyView")}
                    </LinkButton>
                  </span>
                }
              >
                {earlierDataset
                  ? t("evalPlan.earlierAssets", { plan: earlier.plan_revision, dataset: String(asRecord(earlierDataset.result).dataset_id) })
                  : t("evalPlan.earlierAssetsNoDataset", { plan: earlier.plan_revision })}
              </Alert>
            </div>
          )}
          {loadError && (
            <Alert tone="error" action={<LinkButton onClick={load} testId="v2-evalplan-reload">{t("evalPlan.refresh")}</LinkButton>}>
              {loadError}
            </Alert>
          )}

          <div className="v2-toolbar">
            {stage === "edit" && current && !operation && jsonDraft === null && (
              <>
                {reviewPending > 0 && (
                  <Button kind="primary" disabled={busy} onClick={() => edit(planConfirmScenarios(currentContent))}
                    testId="v2-evalplan-confirm-all">
                    {t("evalPlan.confirmScenarios", { n: reviewPending })}
                  </Button>
                )}
                <Button disabled={busy} onClick={() => setJsonDraft(JSON.stringify(current.content, null, 2))}
                  testId="v2-evalplan-edit-json">
                  {t("evalPlan.editJson")}
                </Button>
                <Button disabled={busy} onClick={() => setConfirmRedraft(true)} testId="v2-evalplan-redraft">
                  {t("evalPlan.prepareAgain")}
                </Button>
              </>
            )}
            {current && summary && (
              <div className="end">
                <span className="v2-muted mono" style={{ fontSize: 12 }} data-testid="v2-evalplan-summary">
                  {t("evalPlan.summaryLine", {
                    scenarios: summary.scenarios,
                    blocked: summary.blocked_golden_tests,
                    cloud: summary.cloud_evaluators,
                    lambdas: summary.lambda_functions,
                    unresolved: summary.unresolved_recommendations,
                  })}
                  {" · "}
                  {current.content_hash.slice(0, 12)}
                </span>
              </div>
            )}
          </div>

          {!current && !loadError && (
            <div className="v2-muted" style={{ padding: "12px 0" }} data-testid="v2-evalplan-empty">
              {state ? t("evalPlan.empty") : t("common.loading")}
            </div>
          )}

          {invalid && stage === "edit" && (
            <Alert tone={onlyReviewPending ? "warn" : "error"}>
              {reviewPending ? t("evalPlan.reviewNote") : t("evalPlan.invalidNote")}
              <ValidationErrorList
                errors={errorDetails(current!.validation_errors, current!.validation_error_details)}
                testId="v2-evalplan-errors"
              />
            </Alert>
          )}
          {actionError && <Alert tone="error">{actionError}</Alert>}

          {stage === "edit" && unanswered > 0 && current && !invalid && jsonDraft === null && (
            <div style={{ marginTop: 8 }}>
              <Alert testId="v2-evalplan-unanswered">{t("evalPlan.unanswered", { n: unanswered })}</Alert>
            </div>
          )}

          {current && stage === "confirm" && structured && (
            <div className="v2-evalplan-section" data-testid="v2-evalplan-confirm">
              <Descriptions
                items={[
                  { label: t("evalPlan.confirm.agent"), value: agent?.agentName ?? "—" },
                  { label: t("evalPlan.confirm.dataset"), value: <span className="mono">{String(asRecord(content.dataset).name ?? "")}</span> },
                  { label: t("evalPlan.confirm.scenarios"), value: t("evalPlan.confirm.scenariosValue", { n: scenarios.length, blocked: blocked.length, unanswered }) },
                  { label: t("evalPlan.confirm.evaluators"), value: t("evalPlan.confirm.evaluatorsValue", {
                    existing: summary?.evaluators_by_kind?.existing ?? 0, cloud: summary?.cloud_evaluators ?? 0, lambdas: summary?.lambda_functions ?? 0,
                  }) },
                  { label: t("evalPlan.confirm.plan"), value: <span className="mono">r{current.revision} · {current.content_hash.slice(0, 16)}…</span> },
                  { label: t("evalPlan.confirm.workspace"), value: workspaceId ?? "—" },
                ]}
              />
              <div style={{ marginTop: 12 }}><Alert tone="warn">{t("evalPlan.disclosure")}</Alert></div>
              <label className="v2-evalplan-ack">
                <input type="checkbox" checked={acknowledged} disabled={busy}
                  onChange={(e) => setAcknowledged(e.target.checked)} data-testid="v2-evalplan-acknowledge" />
                <span>{t("evalPlan.acknowledge")}</span>
              </label>
              <div className="v2-evalplan-actions">
                <Button kind="primary" disabled={!creatable || !acknowledged || busy}
                  title={!acknowledged ? t("evalPlan.acknowledgeFirst") : createReason}
                  onClick={() => {
                    const plan = current;
                    void run(() => api.evalPlanMaterialize(sourceId, plan.revision, plan.content_hash, workspaceId));
                  }}
                  testId="v2-evalplan-create">
                  {t("evalPlan.create")}
                </Button>
                {summary && summary.unresolved_recommendations > 0 && (
                  <span className="v2-muted" style={{ fontSize: 12 }}>
                    {t("evalPlan.unresolvedHint", { n: summary.unresolved_recommendations })}
                  </span>
                )}
              </div>
            </div>
          )}

          {current && jsonDraft !== null && (
            <div className="v2-evalplan-section" data-testid="v2-evalplan-json">
              <h3>{t("evalPlan.jsonTitle")}</h3>
              <textarea className="v2-textarea code" style={{ width: "100%", minHeight: 320 }}
                value={jsonDraft} onChange={(e) => setJsonDraft(e.target.value)} />
              {jsonError && <div style={{ marginTop: 8 }}><Alert tone="error"><span className="mono">{jsonError}</span></Alert></div>}
              <div className="v2-row" style={{ marginTop: 8 }}>
                <Button kind="primary" disabled={busy} onClick={saveJson} testId="v2-evalplan-json-save">{t("evalPlan.saveRevision")}</Button>
                <Button onClick={() => { setJsonDraft(null); setJsonError(null); }} testId="v2-evalplan-json-cancel">{t("evalPlan.cancel")}</Button>
              </div>
            </div>
          )}

          {current && !structured && jsonDraft === null && (
            <div className="v2-evalplan-section">
              <h3>{t("evalPlan.rawTitle")}</h3>
              <pre className="v2-pre">{JSON.stringify(current.content, null, 2)}</pre>
            </div>
          )}

          {current && structured && jsonDraft === null && stage !== "create" && (
            <>
              {rows.length > 0 && (
                <div className="v2-evalplan-section" data-testid="v2-evalplan-scenarios">
                  <h3>{t("evalPlan.scenarios")}</h3>
                  <Table
                    density="dense"
                    rows={rows}
                    rowKey={(r) => (r.kind === "scenario" ? `s-${r.s?.scenario_id}` : `b-${r.b?.golden_test_id}`)}
                    columns={[
                      {
                        key: "gt",
                        title: t("evalPlan.col.goldenTest"),
                        width: "18%",
                        render: (r) => {
                          const gt = String(r.kind === "scenario" ? r.s?.golden_test_id ?? "" : r.b?.golden_test_id ?? "");
                          const item = r.kind === "scenario" ? String(r.s?.scenario_id ?? "") : "";
                          return (
                            <>
                              <span className="mono">{gt}</span>
                              {/* the dataset item id, when it is not the same word */}
                              {item && item !== gt && <span className="sub mono">{t("evalPlan.col.scenario")} {item}</span>}
                            </>
                          );
                        },
                      },
                      {
                        key: "turns",
                        title: t("evalPlan.col.turns"),
                        render: (r) => r.kind === "blocked"
                          ? <span className="v2-muted">{String(r.b?.reason ?? "")}</span>
                          : <ScenarioTurns s={r.s} />,
                      },
                      {
                        key: "status",
                        title: t("evalPlan.col.status"),
                        render: (r) => r.kind === "blocked"
                          ? <Tag tone="orange">{t("evalPlan.blocked")}</Tag>
                          : (
                            <>
                              <Tag tone={r.s?.review_required ? "orange" : "green"}>
                                {r.s?.review_required ? t("evalPlan.reviewRequired") : t("evalPlan.confirmed")}
                              </Tag>
                              {/* the platform's own sentence on a generated scenario is said once,
                                  above the table: here it is the tag's tooltip; a note somebody
                                  wrote is shown */}
                              {r.s?.note
                                && GENERATED_NOTE_CODES.has(String(noteDetails?.scenarios?.[String(r.s?.scenario_id ?? "")]?.parts?.[0]?.code))
                                ? null
                                : r.s?.note && <span className="sub" title={r.s.note}>{r.s.note}</span>}
                            </>
                          ),
                      },
                      {
                        key: "ops",
                        title: t("v2.common.actions"),
                        className: "right",
                        render: (r) => {
                          if (!rowEditable) return null;
                          if (r.kind === "blocked") {
                            const id = String(r.b?.golden_test_id);
                            return (
                              <div className="v2-actions">
                                <LinkButton disabled={busy} testId={`v2-evalplan-unblock-${id}`} onClick={() => {
                                  const next = planUnblockGoldenTest(currentContent, goldenTests, id);
                                  if (next) edit(next);
                                  else onError(t("evalPlan.unblockMissing", { id }));
                                }}>
                                  {t("evalPlan.unblock")}
                                </LinkButton>
                              </div>
                            );
                          }
                          const id = String(r.s?.golden_test_id);
                          if (blocking?.goldenTestId === id) {
                            return (
                              <div className="v2-evalplan-inline-form">
                                <input className="v2-input" value={blocking.reason} autoFocus
                                  placeholder={t("evalPlan.blockReasonPlaceholder")}
                                  onChange={(e) => setBlocking({ ...blocking, reason: e.target.value })}
                                  data-testid="v2-evalplan-block-reason" />
                                <div className="v2-actions">
                                  <LinkButton disabled={busy} onClick={() => setBlocking(null)} testId="v2-evalplan-block-cancel">{t("evalPlan.cancel")}</LinkButton>
                                  <LinkButton danger disabled={busy || !blocking.reason.trim()}
                                    testId="v2-evalplan-block-confirm"
                                    title={t("evalPlan.blockReasonRequired")}
                                    onClick={() => {
                                      const reason = blocking.reason.trim();
                                      setBlocking(null);
                                      edit(planBlockGoldenTest(currentContent, id, reason));
                                    }}>
                                    {t("evalPlan.blockConfirm")}
                                  </LinkButton>
                                </div>
                              </div>
                            );
                          }
                          return (
                            <div className="v2-actions">
                              {r.s?.review_required && (
                                <LinkButton disabled={busy} testId={`v2-evalplan-confirm-${id}`}
                                  onClick={() => edit(planConfirmScenarios(currentContent, id))}>
                                  {t("evalPlan.confirmOne")}
                                </LinkButton>
                              )}
                              <LinkButton disabled={busy} testId={`v2-evalplan-edit-${id}`}
                                onClick={() => setEditing({ goldenTestId: id, form: scenarioEditOf(asRecord(r.s)) })}>
                                {t("evalPlan.editScenario")}
                              </LinkButton>
                              <LinkButton danger disabled={busy} testId={`v2-evalplan-block-${id}`}
                                onClick={() => setBlocking({ goldenTestId: id, reason: "" })}>
                                {t("evalPlan.block")}
                              </LinkButton>
                            </div>
                          );
                        },
                      },
                    ]}
                  />
                </div>
              )}
              {evaluators.length > 0 && (
                <div className="v2-evalplan-section" data-testid="v2-evalplan-evaluators">
                  <h3>{t("evalPlan.evaluators")}</h3>
                  <Table
                    density="dense"
                    rows={evaluators}
                    rowKey={(e) => String(e?.key)}
                    columns={[
                      {
                        key: "key",
                        title: t("evalPlan.col.key"),
                        render: (e) => (
                          <>
                            <span className="mono">{String(e?.key ?? "")}</span>
                            <span className="sub">{entryTitle(t, e)}</span>
                          </>
                        ),
                      },
                      {
                        key: "kind",
                        title: t("evalPlan.col.kind"),
                        render: (e) => {
                          const kind = String(e?.kind ?? "");
                          return (
                            <span className="v2-tags">
                              <Tag tone={CLOUD_KINDS.has(kind) ? "blue" : "gray"}>{t(`evalPlan.kind.${kind}`, kind)}</Tag>
                              {e?.draft && <Tag tone="orange">{t("evalPlan.draftRubric")}</Tag>}
                            </span>
                          );
                        },
                      },
                      { key: "def", title: t("evalPlan.col.definition"), render: (e) => <EvaluatorDefinition e={e} noteDetail={noteDetails?.evaluators?.[String(e?.key ?? "")]} /> },
                      {
                        key: "gts",
                        title: t("evalPlan.col.goldenTests"),
                        render: (e) => {
                          const gts = asArray<string>(e?.golden_test_ids);
                          return <span className="mono">{gts.length ? gts.join(", ") : t("evalPlan.allGoldenTests")}</span>;
                        },
                      },
                      {
                        key: "gate",
                        title: t("evalPlan.col.gate"),
                        className: "nowrap",
                        render: (e) => (
                          <EvalGateBadge blocking={e?.blocking} threshold={e?.threshold} metric={e?.metric ?? null}
                            testId={`v2-evalplan-gate-${String(e?.key ?? "")}`} />
                        ),
                      },
                      {
                        key: "status",
                        title: t("evalPlan.col.status"),
                        render: (e) => {
                          const res = opResources.find((r) => r.plan_key === e?.key);
                          if (res) return <ResourceStatus res={res} />;
                          return <Tag tone="gray">
                            {CLOUD_KINDS.has(String(e?.kind ?? "")) ? t("evalPlan.notCreated") : t("evalPlan.existingRef")}
                          </Tag>;
                        },
                      },
                      ...(rowEditable ? [{
                        key: "ops",
                        title: t("v2.common.actions"),
                        className: "right",
                        render: (e: EvalPlanEvaluator) => (
                          <div className="v2-actions">
                            <LinkButton danger disabled={busy} testId={`v2-evalplan-drop-${String(e?.key ?? "")}`}
                              onClick={() => edit(planDropEvaluator(currentContent, String(e?.key ?? "")))}>
                              {t("evalPlan.dropEvaluator")}
                            </LinkButton>
                          </div>
                        ),
                      }] : []),
                    ]}
                  />
                </div>
              )}
              {recommendations.length > 0 && (
                <div className="v2-evalplan-section" data-testid="v2-evalplan-recommendations">
                  <h3>{t("evalPlan.recommendations")}</h3>
                  {unresolvedBlockingCount(recommendations) > 0 && (
                    <Alert tone="error">
                      <span data-testid="v2-evalplan-unresolved-blocking">
                        {t("evalPlan.unresolvedBlockingHint", { n: unresolvedBlockingCount(recommendations) })}
                      </span>
                    </Alert>
                  )}
                  <Table
                    density="dense"
                    rows={recommendations}
                    rowKey={(r) => String(r?.index)}
                    columns={[
                      { key: "i", title: "#", width: 48, render: (r) => <span className="mono">{Number(r?.index ?? 0) + 1}</span> },
                      { key: "text", title: t("evalPlan.col.recommendation"), render: (r) => String(r?.text ?? "") },
                      {
                        key: "gate",
                        title: t("evalPlan.col.gateIntent"),
                        className: "nowrap",
                        render: (r) => {
                          const g = planRecommendationGate(r);
                          return g ? (
                            <EvalGateBadge blocking={g.blocking} threshold={g.threshold} metric={g.metric} source={g.source}
                              testId={`v2-evalplan-rec-gate-${String(r?.index ?? "")}`} />
                          ) : <span className="v2-muted">—</span>;
                        },
                      },
                      {
                        key: "map",
                        title: t("evalPlan.col.mappedTo"),
                        render: (r) => <span className="mono">{asArray<string>(r?.mapped_to).join(", ") || "—"}</span>,
                      },
                      {
                        key: "status",
                        title: t("evalPlan.col.status"),
                        render: (r) => (
                          <>
                            <Tag tone={r?.status === "mapped" ? "green" : r?.status === "declined" ? "gray" : "orange"}>
                              {t(`evalPlan.recStatus.${r?.status ?? "unresolved"}`)}
                            </Tag>
                            {r?.note && (
                              <span className="sub" title={r.note} data-testid={`v2-evalplan-rec-note-${String(r?.index ?? "")}`}>
                                {localizedNote(t, r.note, noteDetails?.recommendations?.[String(r?.index ?? "")])}
                              </span>
                            )}
                          </>
                        ),
                      },
                    ]}
                  />
                </div>
              )}

            </>
          )}

          {operation && stage === "create" && (
            <OperationView
              operation={operation}
              pollError={pollError}
              canMaterialize={canMaterialize}
              busy={busy}
              onRefresh={() => { setPollFailures(0); load(); }}
              onRetry={() => void run(() => api.evalPlanOperationRetry(sourceId, operation.id, workspaceId))}
              onCleanup={() => setConfirmCleanup(operation)}
            />
          )}

          {history.length > 0 && stage !== "confirm" && (
            <div className="v2-evalplan-section" data-testid="v2-evalplan-history">
              <h3>{t("evalPlan.history")}</h3>
              <Table
                density="dense"
                rows={history}
                rowKey={(o) => o.id}
                columns={[
                  { key: "plan", title: t("evalPlan.col.plan"), render: (o) => <span className="mono">r{o.plan_revision} · {o.plan_hash.slice(0, 12)}</span> },
                  { key: "status", title: t("evalPlan.col.status"), render: (o) => <Tag tone={OP_TONE[o.status] ?? "gray"}>{t(`evalPlan.opStatus.${o.status}`)}</Tag> },
                  { key: "by", title: t("evalPlan.col.approvedBy"), render: (o) => o.approved_by },
                  {
                    key: "ops",
                    title: t("v2.common.actions"),
                    className: "right",
                    // 「查看」 first — the destructive cleanup was a row's only action
                    render: (o) => (
                      <div className="v2-actions">
                        <LinkButton onClick={() => (viewing === o.id ? setViewing(null) : openHistory(o.id))}
                          testId={`v2-evalplan-history-view-${o.id}`}>
                          {viewing === o.id ? t("evalPlan.historyHide") : t("evalPlan.historyView")}
                        </LinkButton>
                        {canMaterialize && o.status !== "cleaned" && o.status !== "running" && o.status !== "queued" && (
                          <LinkButton danger disabled={busy} onClick={() => setConfirmCleanup(o)} testId={`v2-evalplan-history-cleanup-${o.id}`}>{t("evalPlan.cleanup")}</LinkButton>
                        )}
                      </div>
                    ),
                  },
                ]}
              />
              {viewed && (
                <div id={HISTORY_VIEW_ID}>
                  <OperationView
                    readOnly
                    operation={viewed}
                    pollError={null}
                    canMaterialize={false}
                    busy={busy}
                    onRefresh={() => undefined}
                    onRetry={() => undefined}
                    onCleanup={() => undefined}
                  />
                </div>
              )}
            </div>
          )}
        </div>
      </section>

      {operation && operation.status === "succeeded" && stage === "create" && (
        <NextStepsCard operation={operation} deployed={agent} />
      )}

      <Confirm
        open={confirmRedraft}
        title={t("evalPlan.redraftTitle")}
        body={t("evalPlan.redraftBody")}
        confirmLabel={t("evalPlan.prepareAgain")}
        onConfirm={() => {
          setConfirmRedraft(false);
          void redraft();
        }}
        onClose={() => setConfirmRedraft(false)}
      />
      <Modal
        open={editing !== null}
        wide
        title={t("evalPlan.editScenarioTitle", { id: editing?.goldenTestId ?? "" })}
        onClose={() => setEditing(null)}
        testId="v2-evalplan-scenario-form"
        footer={
          <>
            <Button onClick={() => setEditing(null)} testId="v2-evalplan-scenario-cancel">{t("evalPlan.cancel")}</Button>
            <Button kind="primary" disabled={busy || !editing || !scenarioEditValid(editing.form)} testId="v2-evalplan-scenario-save"
              onClick={() => {
                const target = editing;
                setEditing(null);
                if (target) edit(planEditScenario(currentContent, target.goldenTestId, target.form));
              }}>
              {t("evalPlan.saveScenario")}
            </Button>
          </>
        }
      >
        {editing && (
          <div className="v2-stack">
            {/* every turn of the conversation, in the order it is replayed in ONE session */}
            {editing.form.turns.length > 1 && <Alert>{t("evalPlan.form.turnsNote", { n: editing.form.turns.length })}</Alert>}
            {editing.form.turns.map((turn, k) => {
              const many = editing.form.turns.length > 1;
              const setTurn = (patch: Partial<TurnEdit>) => setEditing({
                ...editing,
                form: { ...editing.form, turns: editing.form.turns.map((x, i) => (i === k ? { ...x, ...patch } : x)) },
              });
              return (
                <div key={k} className="v2-stack" data-testid={`v2-evalplan-scenario-turn-${k}`}>
                  <Field label={many ? t("evalPlan.form.inputN", { n: k + 1 }) : t("evalPlan.form.input")} required full>
                    <textarea className="v2-textarea" rows={many ? 2 : 3} maxLength={MAX_INPUT} value={turn.input}
                      data-testid={k === 0 ? "v2-evalplan-scenario-input" : `v2-evalplan-scenario-input-${k}`}
                      onChange={(e) => setTurn({ input: e.target.value })} />
                  </Field>
                  <Field label={many ? t("evalPlan.form.expectedResponseN", { n: k + 1 }) : t("evalPlan.form.expectedResponse")}
                    hint={k === editing.form.turns.length - 1 ? t("evalPlan.form.expectedResponseHint") : undefined} full>
                    <textarea className="v2-textarea" rows={many ? 2 : 3} maxLength={MAX_ANSWER} value={turn.expectedResponse}
                      data-testid={k === 0 ? "v2-evalplan-scenario-answer" : `v2-evalplan-scenario-answer-${k}`}
                      onChange={(e) => setTurn({ expectedResponse: e.target.value })} />
                  </Field>
                  {many && (
                    <div>
                      <LinkButton danger testId={`v2-evalplan-scenario-remove-turn-${k}`}
                        onClick={() => setEditing({ ...editing, form: { ...editing.form, turns: editing.form.turns.filter((_, i) => i !== k) } })}>
                        {t("evalPlan.form.removeTurn", { n: k + 1 })}
                      </LinkButton>
                    </div>
                  )}
                </div>
              );
            })}
            <div>
              <Button disabled={editing.form.turns.length >= MAX_SCENARIO_TURNS} testId="v2-evalplan-scenario-add-turn"
                title={t("evalPlan.form.addTurnHint")}
                onClick={() => setEditing({ ...editing, form: { ...editing.form, turns: [...editing.form.turns, { input: "", expectedResponse: "" }] } })}>
                <Icon name="add" size={14} />
                {t("evalPlan.form.addTurn")}
              </Button>
            </div>
            <Field label={t("evalPlan.form.assertions")} hint={t("evalPlan.form.assertionsHint")} full>
              <textarea className="v2-textarea" rows={3} value={editing.form.assertions}
                data-testid="v2-evalplan-scenario-assertions"
                onChange={(e) => setEditing({ ...editing, form: { ...editing.form, assertions: e.target.value } })} />
            </Field>
            <Field label={t("evalPlan.form.expectedTools")} hint={t("evalPlan.form.expectedToolsHint")} full>
              <textarea className="v2-textarea code" rows={2} value={editing.form.expectedTrajectory}
                data-testid="v2-evalplan-scenario-tools"
                onChange={(e) => setEditing({ ...editing, form: { ...editing.form, expectedTrajectory: e.target.value } })} />
            </Field>
          </div>
        )}
      </Modal>
      <Confirm
        open={confirmCleanup !== null}
        danger
        title={t("evalPlan.cleanupTitle")}
        body={t("evalPlan.cleanupBody", { plan: confirmCleanup?.plan_revision ?? 0 })}
        confirmLabel={t("evalPlan.cleanupConfirm")}
        onConfirm={() => {
          const op = confirmCleanup;
          setConfirmCleanup(null);
          if (op) void run(() => api.evalPlanOperationCleanup(sourceId, op.id, workspaceId));
        }}
        onClose={() => setConfirmCleanup(null)}
      />
    </>
  );
}

function ScenarioTurns({ s }: { s: Scenario }) {
  const { t } = useTranslation();
  const turns = asArray<{ input?: string; expected_response?: string }>(s?.turns);
  const assertions = asArray<string>(s?.assertions);
  const tools = asArray<string>(s?.expected_trajectory);
  const answered = turns.some((turn) => String(turn?.expected_response ?? "").trim());
  const id = String(s?.scenario_id ?? "");
  return (
    <div data-testid={`v2-evalplan-scenario-${id}`}>
      {/* what the user asks is what a reviewer reads first: shown, not folded away */}
      {turns.length > 1 ? (
        <ol className="v2-evalplan-turns v2-evalplan-question">
          {turns.map((turn, k) => <li key={k}>{String(turn?.input ?? "")}</li>)}
        </ol>
      ) : (
        <div className="v2-evalplan-question">{String(turns[0]?.input ?? "")}</div>
      )}
      <div className="v2-muted" style={{ fontSize: 12 }}>
        {[
          turns.length > 1 ? t("evalPlan.turnsCount", { n: turns.length }) : null,
          answered ? t("evalPlan.answerSet") : t("evalPlan.answerEmpty"),
          assertions.length ? t("evalPlan.checksN", { n: assertions.length }) : null,
          tools.length ? t("evalPlan.toolsN", { n: tools.length }) : null,
        ].filter(Boolean).join(" · ")}
      </div>
      <details>
        <summary style={{ cursor: "pointer", fontSize: 12 }} data-testid={`v2-evalplan-turns-${id}`}>{t("evalPlan.scenarioDetails")}</summary>
        <ol className="v2-evalplan-turns">
          {turns.map((turn, k) => (
            <li key={k}>
              <div>{String(turn?.input ?? "")}</div>
              {turn?.expected_response ? <div className="v2-muted">→ {turn.expected_response}</div> : null}
            </li>
          ))}
        </ol>
        {assertions.length > 0 && (
          <ul className="v2-list" style={{ fontSize: 12 }}>
            {assertions.map((line, k) => <li key={k}>{line}</li>)}
          </ul>
        )}
        {tools.length > 0 && (
          <div className="v2-muted mono" style={{ fontSize: 12 }}>
            {t("evalPlan.expectedTrajectory")}: {tools.join(" → ")}
          </div>
        )}
      </details>
    </div>
  );
}

/** The title of an entry: the two the platform adds by itself are said in the reader's
 *  language (their stored titles are English content of the plan). */
function entryTitle(t: (key: string) => string, e: EvalPlanEvaluator): string {
  if (e?.key === "draft_rubric" && e?.kind === "judge" && e?.draft) return t("evalPlan.platformEntry.draftRubric");
  if (e?.key === "expected_tools" && e?.kind === "code") return t("evalPlan.platformEntry.expectedTools");
  return String(e?.title ?? "");
}

function EvaluatorDefinition({ e, noteDetail }: { e: EvalPlanEvaluator; noteDetail?: PlanNoteDetail }) {
  const { t } = useTranslation();
  const kind = String(e?.kind ?? "");
  return (
    <div style={{ fontSize: 12.5, minWidth: 180 }}>
      {kind === "existing" && <div className="mono">{String(e?.evaluator_id ?? "")}</div>}
      {kind === "judge" && (
        <details className="mono">
          <summary style={{ cursor: "pointer" }} data-testid={`v2-evalplan-rubric-${String(e?.key ?? "")}`}>
            {e?.name} · {e?.level} · {e?.model_id} · {t("evalPlan.fullRubric")}
          </summary>
          <pre className="v2-pre" style={{ marginTop: 6 }}>{String(e?.instructions ?? "")}</pre>
          {asArray<{ value: number; label: string; definition: string }>(e?.rating_scale).length > 0 && (
            <ul className="v2-list">
              {asArray<{ value: number; label: string; definition: string }>(e?.rating_scale).map((r, k) => (
                <li key={k}>{r.value} · {r.label} — {r.definition}</li>
              ))}
            </ul>
          )}
        </details>
      )}
      {kind === "derived" && <div className="mono v2-muted">{e?.name} · {e?.base_evaluator_id} · {e?.model_id}</div>}
      {kind === "code" && (
        <details className="mono">
          <summary style={{ cursor: "pointer" }} data-testid={`v2-evalplan-rules-${String(e?.key ?? "")}`}>
            {e?.name} · {e?.level} · {t("evalPlan.rulesCount", { n: asArray(e?.rules?.checks).length })}
          </summary>
          <pre className="v2-pre" style={{ marginTop: 6 }}>
            {asArray<Record<string, unknown>>(e?.rules?.checks).map((c) => compactRule(c)).join("\n")}
          </pre>
        </details>
      )}
      {e?.note && (
        <div className="v2-muted" title={e.note} data-testid={`v2-evalplan-note-${String(e?.key ?? "")}`}>
          {localizedNote(t, e.note, noteDetail)}
        </div>
      )}
    </div>
  );
}

function OperationView({
  operation, pollError, canMaterialize, busy, onRefresh, onRetry, onCleanup, readOnly = false,
}: {
  operation: EvalPlanOperation;
  /** an earlier plan's operation opened from 「更早的操作」 — resources only */
  readOnly?: boolean;
  pollError: string | null;
  canMaterialize: boolean;
  busy: boolean;
  onRefresh: () => void;
  onRetry: () => void;
  onCleanup: () => void;
}) {
  const { t } = useTranslation();
  const live = operation.status === "running" || operation.status === "queued";
  const testId = readOnly ? "v2-evalplan-history-operation" : "v2-evalplan-operation";
  return (
    <div className="v2-evalplan-section" data-testid={testId} data-status={operation.status}>
      <h3 className="v2-row">
        {readOnly ? t("evalPlan.historyOperation", { plan: operation.plan_revision }) : t("evalPlan.operation")}
        <Tag tone={OP_TONE[operation.status] ?? "gray"} dot>{t(`evalPlan.opStatus.${operation.status}`)}</Tag>
        {live && !pollError && !readOnly && <LinkButton onClick={onRefresh} testId="v2-evalplan-operation-refresh">{t("evalPlan.refresh")}</LinkButton>}
      </h3>
      {/* the cloud account is an administrator's to read: the server sends it to nobody else */}
      <div className="v2-muted mono" style={{ fontSize: 12, marginBottom: 8 }} data-testid={readOnly ? "v2-evalplan-history-operation-meta" : "v2-evalplan-operation-meta"}>
        {t(operation.account_id ? "evalPlan.operationMetaAccount" : "evalPlan.operationMeta", {
          by: operation.approved_by,
          account: operation.account_id,
          region: operation.region,
          plan: operation.plan_revision,
          hash: operation.plan_hash.slice(0, 12),
          attempts: operation.attempts,
          max: operation.max_attempts,
        })}
      </div>
      {operation.error && <Alert tone="error"><span className="mono" style={{ whiteSpace: "pre-wrap" }}>{operation.error}</span></Alert>}
      {pollError && (
        <Alert tone="error" action={<LinkButton onClick={onRefresh} testId="v2-evalplan-poll-retry">{t("evalPlan.refresh")}</LinkButton>}>
          {t("evalPlan.pollError", { message: pollError })}
        </Alert>
      )}
      <Table
        density="dense"
        rows={asArray<EvalPlanResource>(operation.resources)}
        rowKey={(r) => r.key}
        testId={readOnly ? "v2-evalplan-history-resources" : "v2-evalplan-resources"}
        columns={[
          { key: "kind", title: t("evalPlan.col.resource"), render: (r) => <span className="mono">{t(`evalPlan.resource.${r.kind}`, r.kind)}</span> },
          {
            key: "name",
            title: t("evalPlan.col.name"),
            render: (r) => (
              <>
                <span className="mono" style={{ wordBreak: "break-all" }}>{r.name}</span>
                {r.code_group && <span className="sub">{t("evalPlan.forEvaluator", { name: r.code_group })}</span>}
              </>
            ),
          },
          { key: "status", title: t("evalPlan.col.status"), render: (r) => <ResourceStatus res={r} /> },
          { key: "details", title: t("evalPlan.col.details"), render: (r) => <ResourceDetails res={r} /> },
        ]}
      />
      <div style={{ marginTop: 8 }}><Alert>{t("evalPlan.registeredNote")}</Alert></div>
      {canMaterialize && !readOnly && (
        <div className="v2-row">
          {(operation.status === "partial" || operation.status === "failed")
            && operation.attempts < operation.max_attempts && (
            <Button disabled={busy} onClick={onRetry} testId="v2-evalplan-retry">{t("evalPlan.retry")}</Button>
          )}
          {operation.status !== "cleaned" && !live && operation.status !== "cleaning" && (
            <Button kind="danger" disabled={busy} onClick={onCleanup} testId="v2-evalplan-cleanup">
              {t("evalPlan.cleanup")}
            </Button>
          )}
        </div>
      )}
    </div>
  );
}

function ResourceStatus({ res }: { res: EvalPlanResource }) {
  const { t } = useTranslation();
  return (
    <>
      <span className="v2-tags">
        <Tag tone={RES_TONE[res.status] ?? "gray"}>{t(`evalPlan.resStatus.${res.status}`, res.status)}</Tag>
        {res.recovered && <Tag tone="gray">{t("evalPlan.recovered")}</Tag>}
      </span>
      {res.error && <div className="mono" style={{ color: "var(--v2-danger)", fontSize: 12, whiteSpace: "pre-wrap" }}>{res.error}</div>}
    </>
  );
}

function ResourceDetails({ res }: { res: EvalPlanResource }) {
  const { t } = useTranslation();
  const r = asRecord(res.result);
  const readback = asRecord(r.readback);
  const link = evalResourceV2Link(res);
  return (
    <div className="mono" style={{ fontSize: 12, wordBreak: "break-all" }}>
      {link && <div><Link to={link} data-testid={`v2-evalplan-open-${res.key}`}>{t("evalPlan.open")} ›</Link></div>}
      {res.kind === "dataset" && r.dataset_id ? (
        <div>{String(r.dataset_id)} · {t("evalPlan.items", { n: Number(r.item_count ?? 0) })}</div>
      ) : null}
      {(res.kind === "evaluator" || res.kind === "existing") && r.evaluator_id ? (
        <div>
          {String(r.evaluator_id)}
          {r.level ? ` · ${String(r.level)}` : ""}
          {res.reference_dependent ? ` · ${t("evalPlan.referenceDependent")}` : ""}
        </div>
      ) : null}
      {res.kind === "lambda_function" && (
        <div>
          {r.version_arn ? String(r.version_arn) : String(r.function_arn ?? "")}
          {res.digest ? <div>sha256 {String(res.digest).slice(0, 16)}…</div> : null}
          {Object.keys(readback).length ? (
            <div>
              {String(readback.Runtime ?? "")} · {String(readback.Handler ?? "")} · v{String(readback.Version ?? "")}
              {" · "}{String(readback.Timeout ?? "")}s · {String(readback.MemorySize ?? "")}MB
              {" · "}{t("evalPlan.reserved", { n: Number(readback.ReservedConcurrentExecutions ?? 0) })}
            </div>
          ) : null}
        </div>
      )}
      {res.kind === "lambda_role" && r.role_arn ? <div>{String(r.role_arn)}</div> : null}
      {res.kind === "role_grant" && r.role_arn ? (
        <div>
          {String(r.role_arn)} · {String(r.policy_name ?? "")}
          {asArray<string>(asRecord(asArray<Record<string, unknown>>(asRecord(r.policy_document).Statement)[0]).Resource).map((arn) => (
            <div key={arn}>→ {arn}</div>
          ))}
        </div>
      ) : null}
      {res.kind === "lambda_permission" && r.principal ? (
        <div>{String(r.principal)}{r.source_account ? ` · SourceAccount ${String(r.source_account)}` : ""} · v{String(r.qualifier ?? "")}</div>
      ) : null}
      {res.kind === "log_group" && r.retention_days ? <div>{t("evalPlan.retention", { n: Number(r.retention_days) })}</div> : null}
      {res.cleanup && res.cleanup.note ? <div className="v2-muted">{res.cleanup.note}</div> : null}
    </div>
  );
}
