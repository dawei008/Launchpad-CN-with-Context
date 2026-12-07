import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link, useSearchParams } from "react-router-dom";

import { useAuth } from "../../../auth/auth-context";
import { Icon } from "../../../components/Icon";
import {
  A2A_SKILL_SEEDS,
  AGENT_NAME_RE,
  type AgentForm,
  type AgentFormCatalogs,
  agentFormValid,
  type AgentMethod,
  authToolIssues,
  buildAgentSpec,
  byocIssues,
  DEFAULT_HARNESS_TEMPLATE,
  defaultDeepseekTemplateModel,
  emptyAgentForm,
  entrypointAfterUpload,
  FILESYSTEM_METHODS,
  filesystemIssues,
  formFromStoredSpec,
  gatewaySelectionsValid,
  republishSpec,
  resolveKb,
  type StoredAgentExtras,
} from "../../../lib/agent-spec";
import { type AgentInfo, api, ApiError, type ByocPythonVersion, errorMessage } from "../../../lib/api";
import { useMethodCapabilities } from "../../../lib/capabilities";
import { adoptModelDefault, useModelDefaultsArrival } from "../../../lib/model-defaults";
import { defaultModelFor, isCustomModelId } from "../../../lib/models";
import { apiErrorRows, intOrNull, knobProblems, MAX_TOKENS_CEILING } from "../../../lib/agent-knobs";
import { useLoad, useV2Toast } from "../../hooks";
import { Alert, Button, Card, FlowHeader, OptionCard, Steps, Tag } from "../../ui";
import "./agents.css";
import {
  BasicCard,
  ByocArtifactCard,
  ByocBasicCard,
  ByocEnvCard,
  ByocModelsCard,
  FilesystemCard,
  HarnessToolsCard,
  ProtocolCard,
  StrandsToolsCard,
} from "./MethodSections";
import { useAgentNameCheck } from "./nameCheck";
import { MemoryCard, ModelCard, type SectionProps, SkillsKbCard, type WizardCatalogs, type WizardUi } from "./wizardKit";
import { IdentityCard } from "./IdentityCard";
import { WizardReview } from "./WizardReview";
import { DEEPSEEK_TEMPLATE_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS } from "../../../lib/agent-defaults";

const METHODS: AgentMethod[] = ["harness", "zip_runtime", "byoc"];
const isMethod = (m: string | null): m is AgentMethod => !!m && (METHODS as string[]).includes(m);

interface Draft {
  form: AgentForm;
  step: number;
  /** what a loaded agent carries besides the form (edit mode only) */
  extras: StoredAgentExtras | null;
}

/** The draft a landing starts on, honouring the address's prefills:
 *  `method=` preselects a method, `gateway=` / `skill=` a Registry record. */
function initialDraft(params: URLSearchParams): Draft {
  const method = params.get("method");
  const gateway = params.get("gateway");
  const skill = params.get("skill");
  const form = emptyAgentForm(isMethod(method) ? method : "harness");
  if (gateway) form.selectedGateway = [gateway];
  if (skill) form.skills = [skill];
  return { form, step: isMethod(method) || gateway || skill ? 1 : 0, extras: null };
}

/** An existing agent loaded for a re-publish: straight to the configure step. */
function editDraft(agent: AgentInfo): Draft {
  const { form, extras } = formFromStoredSpec(agent.method as AgentMethod, agent.name, agent.spec);
  return { form, step: 1, extras };
}

/**
 * Native V2 creation wizard for every form-driven method — self-built Harness
 * (rendered onto AgentCore Runtime), Strands (zip_runtime, HTTP or A2A), other
 * Agent SDK (container) and bring your own code (byoc). The form model, spec
 * builder and per-method validation live in `lib/agent-spec.ts`.
 *
 * With `edit` it is the re-publish editor: the form starts from the stored spec,
 * the method step is skipped (name and method are immutable on the backend), and
 * the save redeploys a new version onto the same AgentCore resource, carrying the
 * stored fields no form input owns (`republishSpec`).
 */
export function AgentWizard({ edit }: { edit?: AgentInfo } = {}) {
  const { t } = useTranslation();
  const [params, setParams] = useSearchParams();
  const toast = useV2Toast();
  const { can } = useAuth();
  const canDeploy = can("agents.deploy");
  const [initial] = useState(() => (edit ? editDraft(edit) : initialDraft(params)));
  const [step, setStep] = useState(initial.step);
  const [form, setForm] = useState<AgentForm>(initial.form);
  const [ui, setUi] = useState<Omit<WizardUi, "customSkills">>({
    // a stored id the dropdown does not offer rides the "Custom model ID…" branch
    customModel: edit ? isCustomModelId(initial.form.modelId) : false,
    byocUpload: null,
    byocUploading: false,
  });
  const [customSkills, setCustomSkills] = useState<WizardUi["customSkills"]>(initial.extras?.customSkills ?? []);
  // a NEW agent seeds the static default and adopts the configured `agent_default`
  // role when `GET /api/model-defaults` answers — unless the member already picked a model;
  // a re-publish keeps the stored id.
  useModelDefaultsArrival((defaults) => {
    if (edit) return;
    setForm((prev) => {
      const next = adoptModelDefault(prev.modelId, initial.form.modelId, defaults.agent_default);
      return next === prev.modelId ? prev : { ...prev, modelId: next };
    });
  });
  const [touched, setTouched] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<{ text: string; rows: string[] } | null>(null);
  // the staged zip, kept so a Python-version change can re-run the requirements
  // pre-resolve (re-staging the same bytes under the new target)
  const lastZip = useRef<File | null>(null);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  // a re-publish reuses the stored byoc upload unless a new zip is staged
  const storedUploadId = initial.extras?.byocUploadId ?? null;
  useEffect(() => {
    if (!storedUploadId) return;
    void api
      .getByocUpload(storedUploadId)
      .then((info) => alive.current && setUi((prev) => ({ ...prev, byocUpload: prev.byocUpload ?? info })))
      .catch(() => {
        /* manifest gone — the member must upload a fresh zip to change code */
      });
  }, [storedUploadId]);

  const set: SectionProps["set"] = (patch) =>
    setForm((prev) => ({ ...prev, ...(typeof patch === "function" ? patch(prev) : patch) }));
  const method = form.method;

  // Catalogs: a failed read leaves that section empty and never blocks the form.
  const attachables = useLoad(() => api.registryAttachables(), "attachables");
  const kbs = useLoad(() => api.listAttachableKnowledgeBases(), "kbs");
  const memories = useLoad(() => api.memoryResources(), "memories");
  // an option is offered only where the method renders it — read
  // from the capability declaration; an unreadable one (null) offers everything
  const methodCaps = useMethodCapabilities();
  // Unlike the catalogs above, a failed Connection read DOES block a spec whose
  // Identity rows name a Connection: nothing could verify it (authToolIssues).
  const connectionsLoad = useLoad(() => api.listConnections(), "connections");
  const connections = connectionsLoad.data?.connections ?? null;
  const cat: WizardCatalogs = useMemo(
    () => ({
      loading: attachables.loading,
      gatewayTargets: (attachables.data?.mcp_servers ?? []).filter((m) => m.gateway),
      remoteMcp: (attachables.data?.mcp_servers ?? []).filter((m) => !m.gateway),
      agents: attachables.data?.agents ?? [],
      skills: attachables.data?.skills ?? [],
      kbCatalog: kbs.data?.items ?? [],
      memories: memories.data?.items ?? [],
      methodCaps,
    }),
    [attachables.data, attachables.loading, kbs.data, memories.data, methodCaps],
  );
  const specCatalogs: AgentFormCatalogs = {
    gatewayTargets: cat.gatewayTargets,
    remoteMcp: cat.remoteMcp,
    agents: cat.agents,
    storedGatewayConfig: initial.extras?.storedGatewayConfig ?? {},
    storedA2aConfig: initial.extras?.storedA2aConfig ?? {},
    kbInfo: (id) => resolveKb(id, cat.kbCatalog, initial.extras?.specKbs ?? []),
  };

  // Switching method re-seeds the model (and the byoc allowed-models list) to the catalog
  // default — "" / an empty list while no model is registered.
  const reseedModel = () => {
    const seed = defaultModelFor();
    set({ modelId: seed, byocModels: seed ? [seed] : [] });
    setUi((prev) => ({ ...prev, customModel: false }));
  };
  const deepseek = method === "harness" && form.harnessTemplate === "deepseek";
  const pickMethod = (next: AgentMethod) => {
    if (next === method && !deepseek) return;
    set((prev) => ({
      method: next,
      harnessTemplate: DEFAULT_HARNESS_TEMPLATE,
      // leaving the DeepSeek card: its per-turn budget goes back to the ordinary default,
      // unless the user typed their own value
      timeoutSeconds:
        prev.timeoutSeconds === String(DEEPSEEK_TEMPLATE_TIMEOUT_SECONDS)
          ? String(DEFAULT_TIMEOUT_SECONDS)
          : prev.timeoutSeconds,
    }));
    reseedModel();
  };
  /** The DeepSeek Harness card: the harness method on its other agent loop, seeded with a
   *  model its runtime can reach (an OpenAI-compatible row; DeepSeek V3.2 when offered). */
  const pickDeepseek = () => {
    if (deepseek) return;
    set((prev) => ({
      method: "harness",
      harnessTemplate: "deepseek",
      modelId: defaultDeepseekTemplateModel(),
      // this template bounds each turn (not the session) with the budget: keep it per-turn
      // sized unless the user already changed it
      timeoutSeconds:
        prev.timeoutSeconds === String(DEFAULT_TIMEOUT_SECONDS)
          ? String(DEEPSEEK_TEMPLATE_TIMEOUT_SECONDS)
          : prev.timeoutSeconds,
    }));
    setUi((prev) => ({ ...prev, customModel: false }));
  };
  const changeProtocol = (next: "http" | "a2a") => {
    if (next === "http") set({ protocol: "http" });
    else set((prev) => ({ protocol: "a2a", a2aSkills: prev.a2aSkills.length ? prev.a2aSkills : A2A_SKILL_SEEDS }));
  };

  const uploadZip = async (file: File, python?: ByocPythonVersion) => {
    setUi((prev) => ({ ...prev, byocUploading: true }));
    try {
      const info = await api.uploadByocArtifact(file, python ?? form.byocPython);
      if (!alive.current) return;
      lastZip.current = file;
      setUi((prev) => ({ ...prev, byocUpload: info }));
      set((prev) => ({
        byocUploadId: info.upload_id,
        byocEntrypoint: entrypointAfterUpload(info.detected.entrypoint_candidates, prev.byocEntrypoint),
      }));
    } catch (err) {
      if (alive.current) toast("error", errorMessage(err));
    } finally {
      if (alive.current) setUi((prev) => ({ ...prev, byocUploading: false }));
    }
  };
  const changePython = (version: ByocPythonVersion) => {
    set({ byocPython: version });
    // the pre-resolve result is per-Python-version — re-check the staged zip
    if (lastZip.current && ui.byocUpload?.detected.has_requirements) void uploadZip(lastZip.current, version);
  };

  /* ── validation: the shared gate + per-field messages ───────────────── */
  const knobIssues =
    method === "harness"
      ? knobProblems({ max_tokens: form.maxTokens, max_iterations: form.maxIterations, timeout_seconds: form.timeoutSeconds }, t)
      : [];
  const valid = agentFormValid(form, specCatalogs, {
    knobIssues,
    byocUploading: ui.byocUploading,
    connections,
  });
  const problems = useMemo(() => {
    const out: Record<string, string> = {};
    if (!AGENT_NAME_RE.test(form.name)) out.name = t("v2.agents.wizard.errName");
    if (form.authTools.length) {
      const auth = authToolIssues(form, connections);
      if (auth.unsupported || auth.catalogPending || Object.keys(auth.rows).length) out.identity = "identity";
    }
    if (method === "byoc") {
      const b = byocIssues(form);
      if (b.models) out.byocModels = t("v2.agents.wizard.errByocModels");
      if (b.imageUri) out.byocImage = t("v2.agents.wizard.errByocImage");
      if (b.upload) out.byocUpload = t("v2.agents.wizard.errByocUpload");
      if (b.entrypoint) out.byocEntrypoint = t("v2.agents.wizard.errByocEntrypoint");
      return out;
    }
    if (!form.systemPrompt.trim()) out.prompt = t("v2.agents.wizard.errPrompt");
    if (!form.modelId.trim()) out.model = t("v2.agents.wizard.errModel");
    if (!gatewaySelectionsValid(form, specCatalogs)) out.gateway = t("v2.agents.wizard.errGateway");
    if (method === "harness") {
      const tokens = intOrNull(form.maxTokens);
      if (Number.isNaN(tokens) || (tokens !== null && (tokens < 1 || tokens > MAX_TOKENS_CEILING)))
        out.maxTokens = t("create.knobs.errors.maxTokens", { max: MAX_TOKENS_CEILING });
      const iterations = intOrNull(form.maxIterations);
      if (iterations === null || Number.isNaN(iterations) || iterations < 1 || iterations > 100)
        out.maxIterations = t("create.knobs.errors.maxIterations");
      const timeout = intOrNull(form.timeoutSeconds);
      if (timeout === null || Number.isNaN(timeout) || timeout < 10 || timeout > 3600)
        out.timeout = t("create.knobs.errors.timeout");
    }
    if (FILESYSTEM_METHODS.includes(method)) {
      const fs = filesystemIssues(form);
      if (fs.sessionMount || Object.keys(fs.rows).length || fs.duplicatePaths || fs.vpc) out.fs = "fs";
    }
    return out;
    // specCatalogs is derived from cat
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [form, method, cat, connections, t]);
  // whether the name is free is the server's word, said at the field as soon as it
  // is known — not held back until "next" like the form's own checks
  const nameTaken = useAgentNameCheck(form.name, !edit);
  const nameTakenText = nameTaken
    ? t(nameTaken === "exists" ? "v2.agents.wizard.errNameTaken" : "v2.agents.wizard.errNameReserved")
    : undefined;
  const err = (key: string) => (key === "name" && nameTakenText ? nameTakenText : touched ? problems[key] : undefined);

  const toReview = () => {
    setError(null);
    setTouched(true);
    if (valid && !nameTaken) setStep(2);
  };
  const next = () => (step === 0 ? setStep(1) : toReview());
  const select = (index: number) => (index < 2 ? setStep(index) : toReview());
  // edit has no method step: its Steps show configure + review only
  const firstStep = edit ? 1 : 0;

  const submit = async () => {
    if (submitting || !valid || nameTaken) return;
    setSubmitting(true);
    setError(null);
    try {
      const built = buildAgentSpec(form, specCatalogs);
      const res = edit
        ? await api.redeployAgent(edit.id, republishSpec(built, edit.spec))
        : await api.createAgent(built);
      toast("success", t(edit ? "v2.agents.wizard.redeployStarted" : "v2.agents.wizard.started", { name: res.agent.name }));
      setParams({ view: "detail", id: res.agent.id });
    } catch (e) {
      if (!alive.current) return;
      setError({ text: errorMessage(e), rows: e instanceof ApiError ? apiErrorRows(e.detail) : [] });
    } finally {
      if (alive.current) setSubmitting(false);
    }
  };

  const stepLabels = [t("v2.agents.wizard.stepMethod"), t("v2.agents.wizard.stepConfig"), t("v2.agents.wizard.stepReview")].slice(firstStep);
  // a converted agent's exported code bakes its prompt and model (the backend refuses
  // changing either on re-publish), so both are shown read-only
  const converted = Boolean((edit?.spec as { code_bundle?: unknown } | undefined)?.code_bundle);
  const section = { form, set, cat, err, nameLocked: Boolean(edit), promptLocked: converted };
  const skillsKb = (kbNote: string) => (
    <SkillsKbCard {...section} customSkills={customSkills} setCustomSkills={setCustomSkills} kbNote={kbNote} />
  );
  const modelCard = (extra: Partial<Parameters<typeof ModelCard>[0]> = {}) => (
    <ModelCard
      form={form}
      set={set}
      err={err}
      custom={ui.customModel}
      setCustom={(on) => setUi((prev) => ({ ...prev, customModel: on }))}
      {...extra}
    />
  );

  return (
    <>
      <FlowHeader
        title={edit ? t("v2.agents.wizard.editTitle", { name: edit.name }) : t("v2.agents.new")}
        onBack={() => setParams(edit ? { view: "detail", id: edit.id } : {})}
        steps={<Steps steps={stepLabels} current={step - firstStep} onSelect={(i) => select(i + firstStep)} />}
        end={
          <>
            <Button disabled={step === firstStep || submitting} onClick={() => setStep(step - 1)}>
              {t("v2.common.prev")}
            </Button>
            {step < 2 ? (
              <Button kind="primary" disabled={!canDeploy || ui.byocUploading} onClick={next} testId="v2-agent-wizard-next">
                {t("v2.common.next")}
              </Button>
            ) : (
              <Button kind="primary" disabled={submitting || !canDeploy || !valid || nameTaken !== null} onClick={() => void submit()} testId="v2-agent-wizard-submit">
                {t(edit ? "v2.agents.wizard.redeploy" : "v2.agents.wizard.submit")}
              </Button>
            )}
          </>
        }
      />
      {!canDeploy && <Alert tone="warn">{t("v2.agents.noPermission")}</Alert>}
      {edit && <Alert>{t("v2.agents.wizard.editNote")}</Alert>}
      {converted && <Alert>{t("v2.agents.wizard.convertedNote")}</Alert>}
      {error && (
        <Alert tone="error">
          {error.text}
          {error.rows.length > 0 && (
            <ul className="v2-agents-errrows mono">
              {error.rows.map((row, i) => (
                <li key={i}>{row}</li>
              ))}
            </ul>
          )}
        </Alert>
      )}
      {step === 1 && touched && !valid && <Alert tone="error">{t("v2.agents.wizard.fixErrors")}</Alert>}

      {step === 0 && (
        <>
          <Card title={t("v2.agents.wizard.methodTitle")} sub={t("v2.agents.wizard.methodSubNative")}>
            <div className="v2-options">
              {METHODS.map((m) => (
                <Fragment key={m}>
                  <OptionCard
                    title={t(`v2.agents.wizard.method.${m}`)}
                    desc={t(`v2.agents.wizard.method.${m}Desc`)}
                    on={method === m && !deepseek}
                    onClick={() => pickMethod(m)}
                    badge={m === "harness" ? <Tag tone="blue">{t("v2.agents.wizard.recommended")}</Tag> : undefined}
                    testId={`v2-agent-method-${m}`}
                  />
                  {/* the DeepSeek template is a Harness variant: it sits right after the self-built one */}
                  {m === "harness" && !edit && (
                    <OptionCard
                      title={t("v2.agents.wizard.method.harness_deepseek")}
                      desc={t("v2.agents.wizard.method.harness_deepseekDesc")}
                      on={deepseek}
                      onClick={pickDeepseek}
                      testId="v2-agent-method-harness-deepseek"
                    />
                  )}
                </Fragment>
              ))}
            </div>
          </Card>
          <Card title={t("v2.agents.wizard.otherWays")}>
            <div className="v2-row">
              <Link to="/agents/new" className="v2-btn">
                <Icon name="external" size={13} />
                {t("v2.agents.wizard.presets")}
              </Link>
            </div>
          </Card>
        </>
      )}

      {step === 1 && method === "harness" && (
        <>
          {deepseek && <Alert>{t("v2.agents.wizard.deepseekNote")}</Alert>}
          <BasicCard {...section} />
          {modelCard({ knobs: true })}
          <HarnessToolsCard {...section} />
          {skillsKb(t("create.configure.kbNote"))}
          <FilesystemCard form={form} set={set} touched={touched} />
          <MemoryCard {...section} loop />
        </>
      )}

      {step === 1 && method === "zip_runtime" && (
        <>
          <BasicCard {...section} />
          <ProtocolCard form={form} set={set} cat={cat} onProtocol={changeProtocol} />
          {modelCard(
            converted ? { note: t("v2.agents.wizard.convertedModelLocked"), locked: true } : {},
          )}
          <StrandsToolsCard {...section} />
          {(form.protocol === "http" || form.authTools.length > 0) && (
            <IdentityCard
              form={form}
              set={set}
              touched={touched}
              connections={connections}
              catalogError={Boolean(connectionsLoad.error)}
              onRetry={connectionsLoad.reload}
            />
          )}
          {skillsKb(t("create.configure.kbNoteDirect"))}
          <FilesystemCard form={form} set={set} touched={touched} />
          <MemoryCard {...section} loop={false} note={t("create.configure.note")} />
        </>
      )}

      {step === 1 && method === "byoc" && (
        <>
          <ByocBasicCard form={form} set={set} err={err} nameLocked={Boolean(edit)} />
          <ByocArtifactCard
            form={form}
            set={set}
            err={err}
            cat={cat}
            ui={{ ...ui, customSkills }}
            onUpload={(file) => void uploadZip(file)}
            onPython={changePython}
          />
          <ByocModelsCard form={form} set={set} err={err} />
          <ByocEnvCard form={form} set={set} />
          <IdentityCard
            form={form}
            set={set}
            touched={touched}
            connections={connections}
            catalogError={Boolean(connectionsLoad.error)}
            onRetry={connectionsLoad.reload}
          />
        </>
      )}

      {step === 2 && (
        <WizardReview
          form={form}
          cat={cat}
          ui={{ ...ui, customSkills }}
          shortTermOff={(edit?.spec as { memory?: { short_term?: boolean } } | undefined)?.memory?.short_term === false}
        />
      )}
    </>
  );
}
