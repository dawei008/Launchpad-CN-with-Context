import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link, useSearchParams } from "react-router-dom";

import { useAuth } from "../../auth/auth-context";
import { methodLabel } from "../../components/methodChipMeta";
import {
  type AgentInfo,
  api,
  type ChatSessionInfo,
  errorMessage,
  type EvalPlanSource,
} from "../../lib/api";
import { readLanguage } from "../../lib/language";
import { errorDetails } from "../../lib/validation-errors";
import { useWorkspace } from "../../workspace/workspace-context";
import { fmtTime } from "../format";
import { useLoad, useV2Toast } from "../hooks";
import { Alert, Button, Card, Confirm, Field, LinkButton, PageHeader, SearchInput, Spin, Table, Tag, type TagTone } from "../ui";
import "./evalplan/evalplan.css";
import { PlanReview, type PlanProgress, type PlanStage } from "./evalplan/PlanReview";
import { ValidationErrorList } from "./evalplan/ValidationErrors";

/**
 * "Generate an evaluation plan" — the wizard of the evaluation centre (`/v2/eval/plan`).
 *
 * 1. choose an Agent, say what it must do well and must never do (optional, recommended)
 *    and offer a few of your own conversations with it as a reference;
 * 2. a background task has a model draft test scenarios and evaluator suggestions; the
 *    platform turns them into a plan you edit;
 * 3. confirm what one click will create;
 * 4. the dataset and the evaluators are created — progress, retry, cleanup, next steps.
 *
 * The address carries the state: `?agent=<id>` preselects an Agent (the entry on the
 * Agent's page), `?source=<id>` opens one generation (a reload, a link from the list).
 */

const MAX_REQUIREMENT = 2000;
const MAX_SEEDS = 5;
const POLL_MS = 2500;
const POLL_MAX_MS = 15000;
const STEP_KEYS = ["agent", "plan", "confirm", "create"] as const;

const STATUS_TONE: Record<string, TagTone> = { queued: "gray", generating: "blue", ready: "green", failed: "red" };

function toolSummary(agent: AgentInfo): { names: string; n: number } {
  const spec = agent.spec ?? {};
  const refs = Array.isArray(spec.tools) ? (spec.tools as { name?: unknown }[]) : [];
  const names = refs.map((ref) => String(ref?.name ?? "")).filter(Boolean);
  const extra = [
    ...(Array.isArray(spec.skills) ? (spec.skills as unknown[]) : []),
    ...(Array.isArray(spec.knowledge_bases) ? (spec.knowledge_bases as unknown[]) : []),
  ].length;
  return { names: names.slice(0, 3).join(", ") + (names.length > 3 ? "…" : ""), n: names.length + extra };
}

export function V2EvalPlan() {
  const { t } = useTranslation();
  const { can } = useAuth();
  const toast = useV2Toast();
  const { current: workspace } = useWorkspace();
  const workspaceId = workspace?.id ?? null;
  const [params, setParams] = useSearchParams();
  const sourceId = params.get("source");
  const wantedAgent = params.get("agent");

  // ── step 1 ────────────────────────────────────────────────────────────────
  const agents = useLoad(() => api.listAgents().then((res) => res.agents), `evalplan-agents:${workspaceId}`);
  const sources = useLoad(
    () => api.evalPlanSources(workspaceId).then((res) => res.sources),
    `evalplan-sources:${workspaceId}`,
  );
  const [query, setQuery] = useState("");
  const [agentId, setAgentId] = useState<string | null>(wantedAgent);
  const [shouldDo, setShouldDo] = useState("");
  const [mustNot, setMustNot] = useState("");
  const [seeds, setSeeds] = useState<string[]>([]);
  const [sessions, setSessions] = useState<{ agentId: string; rows: ChatSessionInfo[]; error: string | null } | null>(null);
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);
  const [discard, setDiscard] = useState<EvalPlanSource | null>(null);

  const choices = useMemo(
    () => (agents.data ?? []).filter((a) => a.status !== "deleted" && !a.system),
    [agents.data],
  );
  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return q ? choices.filter((a) => a.name.toLowerCase().includes(q) || a.id.toLowerCase().includes(q)) : choices;
  }, [choices, query]);
  const plansOf = useMemo(() => {
    const count = new Map<string, number>();
    for (const row of sources.data ?? []) count.set(row.agent_id, (count.get(row.agent_id) ?? 0) + 1);
    return count;
  }, [sources.data]);
  const picked = choices.find((a) => a.id === agentId) ?? null;

  // the picked Agent's conversations the caller may read (the server lists only those)
  useEffect(() => {
    setSeeds([]);
    if (!picked) {
      setSessions(null);
      return;
    }
    let live = true;
    const id = picked.id;
    api.listChatSessions(id)
      .then((res) => { if (live) setSessions({ agentId: id, rows: res.sessions.filter((s) => s.turns > 0), error: null }); })
      .catch((err) => { if (live) setSessions({ agentId: id, rows: [], error: errorMessage(err) }); });
    return () => { live = false; };
  }, [picked?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  const open = useCallback((id: string | null) => {
    setParams((prev) => {
      const next = new URLSearchParams(prev);
      if (id) next.set("source", id);
      else next.delete("source");
      next.delete("agent");
      return next;
    });
  }, [setParams]);

  const start = () => {
    if (!picked || starting) return;
    setStarting(true);
    setStartError(null);
    api.evalPlanSourceStart({
      agent_id: picked.id,
      should_do: shouldDo.trim(),
      must_not: mustNot.trim(),
      language: readLanguage() === "en" ? "en" : "zh",
      session_ids: seeds,
    }, workspaceId)
      .then((res) => {
        setSource(res.source);
        open(res.source.id);
      })
      .catch((err) => setStartError(errorMessage(err)))
      .finally(() => setStarting(false));
  };

  // ── steps 2–4: one generation ──────────────────────────────────────────────
  const [source, setSource] = useState<EvalPlanSource | null>(null);
  const [sourceError, setSourceError] = useState<string | null>(null);
  const [pollFailures, setPollFailures] = useState(0);
  const [stage, setStage] = useState<PlanStage>("edit");
  const [progress, setProgress] = useState<PlanProgress | null>(null);
  const [restarting, setRestarting] = useState(false);
  const live = useRef(true);
  // set on every mount: under StrictMode an effect is mounted, cleaned up and mounted
  // again, and a ref that is only cleared would drop every poll answer afterwards
  useEffect(() => {
    live.current = true;
    return () => { live.current = false; };
  }, []);

  useEffect(() => {
    setSourceError(null);
    setPollFailures(0);
    setStage("edit");
    setProgress(null);
    if (!sourceId) {
      setSource(null);
      return;
    }
    if (source?.id === sourceId) return;
    setSource(null);
    let current = true;
    api.evalPlanSource(sourceId, workspaceId)
      .then((res) => { if (current) setSource(res.source); })
      .catch((err) => { if (current) setSourceError(errorMessage(err)); });
    return () => { current = false; };
  }, [sourceId, workspaceId]); // eslint-disable-line react-hooks/exhaustive-deps

  const generating = source?.status === "queued" || source?.status === "generating";
  useEffect(() => {
    if (!source || !generating) return;
    const id = source.id;
    const timer = window.setTimeout(() => {
      api.evalPlanSource(id, workspaceId)
        .then((res) => {
          if (!live.current) return;
          setPollFailures(0);
          setSourceError(null);
          setSource((prev) => (prev?.id === id ? res.source : prev));
        })
        .catch((err) => {
          if (!live.current) return;
          setSourceError(t("evalWizard.generation.pollError", { message: errorMessage(err) }));
          setPollFailures((n) => n + 1);
        });
    }, Math.min(POLL_MS * 2 ** pollFailures, POLL_MAX_MS));
    return () => window.clearTimeout(timer);
  }, [source, generating, pollFailures, workspaceId, t]);

  const restart = () => {
    if (!source || restarting) return;
    setRestarting(true);
    api.evalPlanSourceRestart(source.id, workspaceId)
      .then((res) => setSource(res.source))
      .catch((err) => toast("error", errorMessage(err)))
      .finally(() => setRestarting(false));
  };

  const step = !sourceId ? 0 : stage === "edit" || source?.status !== "ready" ? 1 : stage === "confirm" ? 2 : 3;
  const agentOfSource = source
    ? (agents.data ?? []).find((a) => a.id === source.agent_id) ?? null
    : null;
  const deployed = source ? {
    agentId: source.agent_id,
    agentName: source.agent_name,
    agentStatus: agentOfSource?.status ?? null,
    jobStatus: agentOfSource?.status === "active" ? "succeeded" : null,
  } : null;

  return (
    <>
      <PageHeader title={t("evalWizard.title")} desc={t("evalWizard.desc")} />
      <div className="v2-evalplan-wizard" data-testid="v2-evalplan-wizard" data-step={step + 1}>
        <ol className="v2-evalplan-steps" aria-label={t("evalWizard.title")}>
          {STEP_KEYS.map((key, i) => {
            const label = (
              <>
                <span className="n">{t("evalWizard.stepN", { n: i + 1 })}</span>
                <span className="l">{t(`evalWizard.steps.${key}`)}</span>
              </>
            );
            // back to an earlier step of the same plan; the first step starts over
            const back = i < step && !(step === 3) && (i === 0 || i === 1)
              ? () => (i === 0 ? open(null) : setStage("edit"))
              : null;
            return (
              <li key={key} className={i === step ? "on" : i < step ? "done" : ""} aria-current={i === step ? "step" : undefined}
                data-testid={`v2-evalplan-step-${i + 1}`}>
                {back ? <button type="button" onClick={back} data-testid={`v2-evalplan-step-back-${i + 1}`}>{label}</button> : label}
              </li>
            );
          })}
        </ol>

        <div className="v2-evalplan-body">
          {step === 0 && (
            <>
              <Card title={t("evalWizard.agent.tableTitle")} sub={choices.length ? `(${choices.length})` : undefined} testId="v2-evalplan-agents">
                <div className="v2-toolbar">
                  <SearchInput value={query} onChange={setQuery} placeholder={t("evalWizard.agent.search")} />
                </div>
                {agents.error && <Alert tone="error">{t("evalWizard.agent.loadError", { message: agents.error })}</Alert>}
                {agents.loading && !agents.data ? <Spin /> : shown.length === 0 ? (
                  <div className="v2-muted" style={{ padding: "12px 0" }} data-testid="v2-evalplan-agents-empty">
                    {choices.length === 0 ? t("evalWizard.agent.empty") : t("evalWizard.agent.noMatch", { q: query.trim() })}
                  </div>
                ) : (
                  <Table
                    density="dense"
                    rows={shown}
                    rowKey={(a) => a.id}
                    columns={[
                      {
                        key: "pick",
                        title: "",
                        width: 36,
                        render: (a) => (
                          <input type="radio" name="evalplan-agent" className="v2-evalplan-pick" checked={agentId === a.id}
                            aria-label={a.name} onChange={() => setAgentId(a.id)} data-testid={`v2-evalplan-agent-${a.id}`} />
                        ),
                      },
                      {
                        key: "name",
                        title: t("evalWizard.agent.col.name"),
                        render: (a) => (
                          <>
                            <LinkButton onClick={() => setAgentId(a.id)} testId={`v2-evalplan-agent-name-${a.id}`}>{a.name}</LinkButton>{" "}
                            <span className="mono v2-muted" style={{ fontSize: 12 }}>{a.id.slice(0, 8)}</span>
                            {a.status !== "active" && (
                              <span className="sub" title={t("evalWizard.agent.notActiveHint")}>{t("evalWizard.agent.notActive")}</span>
                            )}
                          </>
                        ),
                      },
                      { key: "method", title: t("evalWizard.agent.col.method"), render: (a) => methodLabel(a.method) },
                      {
                        key: "tools",
                        title: t("evalWizard.agent.col.tools"),
                        render: (a) => {
                          const { names, n } = toolSummary(a);
                          return n === 0
                            ? <span className="v2-muted">{t("evalWizard.agent.toolsNone")}</span>
                            : t("evalWizard.agent.toolsCount", { names: names || "—", n });
                        },
                      },
                      {
                        key: "plans",
                        title: t("evalWizard.agent.col.plans"),
                        render: (a) => {
                          const n = plansOf.get(a.id) ?? 0;
                          return n === 0
                            ? <span className="v2-muted">{t("evalWizard.agent.plansNone")}</span>
                            : t("evalWizard.agent.plansCount", { n });
                        },
                      },
                    ]}
                  />
                )}
              </Card>

              <Card title={t("evalWizard.requirements.heading")} testId="v2-evalplan-requirements">
                <p className="v2-evalplan-lead" style={{ margin: "0 0 12px" }}>{t("evalWizard.requirements.lead")}</p>
                <div className="v2-evalplan-two">
                  <Field full label={<>{t("evalWizard.requirements.shouldDo")}<span className="v2-evalplan-count">{t("evalWizard.requirements.count", { n: shouldDo.length, max: MAX_REQUIREMENT })}</span></>}>
                    <textarea className="v2-textarea" rows={5} maxLength={MAX_REQUIREMENT} value={shouldDo}
                      placeholder={t("evalWizard.requirements.shouldDoPlaceholder")}
                      onChange={(e) => setShouldDo(e.target.value)} data-testid="v2-evalplan-should-do" />
                  </Field>
                  <Field full label={<>{t("evalWizard.requirements.mustNot")}<span className="v2-evalplan-count">{t("evalWizard.requirements.count", { n: mustNot.length, max: MAX_REQUIREMENT })}</span></>}>
                    <textarea className="v2-textarea" rows={5} maxLength={MAX_REQUIREMENT} value={mustNot}
                      placeholder={t("evalWizard.requirements.mustNotPlaceholder")}
                      onChange={(e) => setMustNot(e.target.value)} data-testid="v2-evalplan-must-not" />
                  </Field>
                </div>
              </Card>

              {picked && (
                <Card title={t("evalWizard.seeds.heading")} sub={t("evalWizard.seeds.max", { max: MAX_SEEDS })} testId="v2-evalplan-seeds">
                  <p className="v2-evalplan-lead" style={{ margin: "0 0 8px" }}>{t("evalWizard.seeds.lead")}</p>
                  {sessions?.error && <Alert tone="error">{t("evalWizard.seeds.loadError", { message: sessions.error })}</Alert>}
                  {!sessions || sessions.agentId !== picked.id ? <Spin /> : sessions.rows.length === 0 && !sessions.error ? (
                    <div className="v2-muted" data-testid="v2-evalplan-seeds-empty">{t("evalWizard.seeds.none")}</div>
                  ) : (
                    <ul className="v2-evalplan-seeds">
                      {sessions.rows.slice(0, 30).map((s) => {
                        const on = seeds.includes(s.session_id);
                        return (
                          <li key={s.session_id}>
                            <label>
                              <input type="checkbox" checked={on} disabled={!on && seeds.length >= MAX_SEEDS}
                                data-testid={`v2-evalplan-seed-${s.session_id}`}
                                onChange={() => setSeeds((prev) => (on ? prev.filter((x) => x !== s.session_id) : [...prev, s.session_id]))} />
                              <span className="preview">{s.preview || s.session_id}</span>
                              <span className="meta">{t("evalWizard.seeds.turns", { n: s.turns })} · {fmtTime(s.last_at)}</span>
                            </label>
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </Card>
              )}

              {startError && <Alert tone="error" testId="v2-evalplan-start-error">{startError}</Alert>}
              <div className="v2-evalplan-foot">
                {!picked && <span className="why">{t("evalWizard.pickFirst")}</span>}
                <Link className="v2-btn" to="/v2/eval/insights" data-testid="v2-evalplan-cancel">{t("evalWizard.cancel")}</Link>
                <Button kind="primary" disabled={!picked || starting || !can("eval.run")} onClick={start} testId="v2-evalplan-start">
                  {starting ? t("evalWizard.starting") : t("evalWizard.start")}
                </Button>
              </div>

              {(sources.data?.length ?? 0) > 0 && (
                <Card title={t("evalWizard.recent.title")} testId="v2-evalplan-recent">
                  <Table
                    density="dense"
                    rows={(sources.data ?? []).slice(0, 20)}
                    rowKey={(row) => row.id}
                    columns={[
                      { key: "agent", title: t("evalWizard.recent.col.agent"), render: (row) => <>{row.agent_name} <span className="mono v2-muted" style={{ fontSize: 12 }}>r{row.revision}</span></> },
                      {
                        key: "status",
                        title: t("evalWizard.recent.col.status"),
                        render: (row) => (
                          // ONE status: a generation whose dataset and evaluators exist is past
                          // "to review" — it reads "created" (the operations the server counts
                          // are the ones not cleaned up)
                          (row.operations ?? 0) > 0
                            ? <Tag tone="green" testId={`v2-evalplan-recent-status-${row.id}`}>{t("evalWizard.recent.created")}</Tag>
                            : <Tag tone={STATUS_TONE[row.status] ?? "gray"} testId={`v2-evalplan-recent-status-${row.id}`}>{t(`evalWizard.status.${row.status}`)}</Tag>
                        ),
                      },
                      {
                        key: "content",
                        title: t("evalWizard.recent.col.content"),
                        render: (row) => row.status === "ready"
                          ? t("evalWizard.recent.content", { tests: row.golden_tests, recs: row.evaluator_recommendations })
                          : <span className="v2-muted">—</span>,
                      },
                      { key: "by", title: t("evalWizard.recent.col.by"), render: (row) => row.created_by_name ?? "—" },
                      { key: "at", title: t("evalWizard.recent.col.at"), render: (row) => fmtTime(row.created_at) },
                      {
                        key: "ops",
                        title: t("v2.common.actions"),
                        className: "right",
                        render: (row) => (
                          <div className="v2-actions">
                            <LinkButton onClick={() => open(row.id)} testId={`v2-evalplan-open-${row.id}`}>{t("evalWizard.recent.open")}</LinkButton>
                            {(row.operations ?? 0) === 0 && row.status !== "queued" && row.status !== "generating" && (
                              <LinkButton danger onClick={() => setDiscard(row)} testId={`v2-evalplan-discard-${row.id}`}>{t("evalWizard.recent.discard")}</LinkButton>
                            )}
                          </div>
                        ),
                      },
                    ]}
                  />
                </Card>
              )}
            </>
          )}

          {step > 0 && sourceError && !source && (
            <Alert tone="error" testId="v2-evalplan-source-missing" action={<LinkButton onClick={() => open(null)} testId="v2-evalplan-missing-back">{t("evalWizard.generation.backToAgent")}</LinkButton>}>
              {t("evalWizard.sourceMissing")} <span className="mono">{sourceError}</span>
            </Alert>
          )}
          {step > 0 && !source && !sourceError && <Spin />}

          {/* `step > 0`: the source is set a moment before the address names it (starting)
              and cleared a moment after the address stops (going back); step 1 shows neither */}
          {step > 0 && source && source.status !== "ready" && (
            <Card title={source.status === "failed" ? t("evalWizard.generation.failedTitle") : t("evalWizard.generation.heading", { name: source.agent_name })}
              testId="v2-evalplan-generation">
              <div data-status={source.status} data-stage={source.stage}>
                <ol className="v2-evalplan-stages">
                  {source.stages.map((key, i) => {
                    const at = source.stages.indexOf(source.stage);
                    const failed = source.status === "failed" && i === at;
                    const state = failed ? "failed" : i < at ? "done" : i === at && source.status !== "queued" ? "on" : "";
                    return (
                      <li key={key} className={state} data-testid={`v2-evalplan-stage-${key}`} data-state={state}>
                        <span className="mark" aria-hidden="true">{failed ? "✕" : state === "done" ? "✓" : state === "on" ? "…" : "·"}</span>
                        <span>
                          {t(`evalWizard.generation.stage.${key}`)}
                          {key === "generate" && source.attempts > 0 && (
                            <span className="extra"> · {t("evalWizard.generation.attempt", { n: source.attempts, max: source.max_attempts })}</span>
                          )}
                        </span>
                      </li>
                    );
                  })}
                </ol>
                {generating && source.attempts > 1 && <Alert tone="warn">{t("evalWizard.generation.retrying")}</Alert>}
                {generating && (
                  <div className="v2-muted" style={{ fontSize: 12 }}>
                    {source.model_id ? `${t("evalWizard.generation.model", { model: source.model_id })} · ` : ""}
                    {t("evalWizard.generation.wait")}
                  </div>
                )}
                {generating && sourceError && <div style={{ marginTop: 8 }}><Alert tone="error">{sourceError}</Alert></div>}
                {source.status === "failed" && (
                  <>
                    <Alert tone="error" testId="v2-evalplan-generation-error">
                      {source.error}
                      {source.error_details.length > 0 && (
                        <>
                          <div style={{ marginTop: 6, fontWeight: 700 }}>{t("evalWizard.generation.errors")}</div>
                          <ValidationErrorList errors={errorDetails(source.error_details.map((d) => d.message), source.error_details)}
                            testId="v2-evalplan-generation-errors" />
                        </>
                      )}
                    </Alert>
                    <div className="v2-muted" style={{ fontSize: 12, marginTop: 8 }}>{t("evalWizard.generation.failedHint")}</div>
                    <div className="v2-evalplan-foot" style={{ marginTop: 12 }}>
                      <Button onClick={() => open(null)} testId="v2-evalplan-failed-back">{t("evalWizard.generation.backToAgent")}</Button>
                      <Button kind="primary" disabled={restarting || !can("eval.run")} onClick={restart} testId="v2-evalplan-regenerate">
                        {t("evalWizard.generation.retry")}
                      </Button>
                    </div>
                  </>
                )}
              </div>
            </Card>
          )}

          {step > 0 && source && source.status === "ready" && (
            <>
              {stage === "edit" && (source.summary || source.notes.length > 0) && (
                <Alert testId="v2-evalplan-generated-note">
                  {source.summary && <div><strong>{t("evalWizard.generation.summary")}</strong>：{source.summary}</div>}
                  {source.notes.length > 0 && (
                    <details style={{ marginTop: source.summary ? 6 : 0 }}>
                      <summary style={{ cursor: "pointer" }} data-testid="v2-evalplan-notes-toggle">{t("evalWizard.generation.notes", { n: source.notes.length })}</summary>
                      <ul className="v2-list">{source.notes.map((note, i) => <li key={i} className="mono" style={{ fontSize: 12 }}>{note}</li>)}</ul>
                    </details>
                  )}
                </Alert>
              )}
              <PlanReview
                sourceId={source.id}
                stage={stage}
                canMaterialize={can("eval.run")}
                workspaceId={workspaceId}
                apiMessage={errorMessage}
                onError={(message) => toast("error", message)}
                agent={deployed}
                onProgress={setProgress}
                onStage={setStage}
              />
              <div className="v2-evalplan-foot" data-testid="v2-evalplan-foot">
                {stage === "edit" && (
                  <>
                    {progress?.reason && <span className="why" data-testid="v2-evalplan-why">{progress.reason}</span>}
                    <Button onClick={() => open(null)} testId="v2-evalplan-back">{t("evalWizard.footer.back")}</Button>
                    <Button kind="primary" disabled={!progress?.creatable || progress.busy} title={progress?.reason}
                      onClick={() => setStage("confirm")} testId="v2-evalplan-to-confirm">
                      {t("evalWizard.footer.toConfirm")}
                    </Button>
                  </>
                )}
                {stage === "confirm" && <Button onClick={() => setStage("edit")} testId="v2-evalplan-to-edit">{t("evalWizard.footer.toEdit")}</Button>}
                {stage === "create" && (
                  <>
                    <Link className="v2-btn" to="/v2/eval/data" data-testid="v2-evalplan-open-data">{t("evalWizard.footer.openData")}</Link>
                    <Button onClick={() => open(null)} testId="v2-evalplan-another">{t("evalWizard.footer.another")}</Button>
                  </>
                )}
              </div>
            </>
          )}
        </div>
      </div>

      <Confirm
        open={discard !== null}
        danger
        title={t("evalWizard.recent.discardTitle")}
        body={t("evalWizard.recent.discardBody")}
        confirmLabel={t("evalWizard.recent.discard")}
        onConfirm={() => {
          const row = discard;
          setDiscard(null);
          if (!row) return;
          api.evalPlanSourceDelete(row.id, workspaceId)
            .then(() => sources.reload())
            .catch((err) => toast("error", errorMessage(err)));
        }}
        onClose={() => setDiscard(null)}
      />
    </>
  );
}
