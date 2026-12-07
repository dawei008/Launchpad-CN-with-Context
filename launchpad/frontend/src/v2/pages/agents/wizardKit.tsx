import { type Dispatch, type ReactNode, type SetStateAction, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { Icon } from "../../../components/Icon";
import {
  type AgentForm,
  type AttachableAgent,
  type AttachableKb,
  type AttachableMcp,
  type AttachableSkill,
  resolveKb,
  selectableKbs,
  sameSkill,
  skillNameFromPath,
  toggle,
} from "../../../lib/agent-spec";
import { api, type ByocUploadInfo, errorMessage, type InspectedSkill, type MemoryResourceRow } from "../../../lib/api";
import { type MethodCapabilities } from "../../../lib/capabilities";
import {
  CUSTOM_MODEL_OPTION,
  modelOption,
  modelOptionLabel,
  modelOptionsFor,
  modelUnavailableReason,
} from "../../../lib/models";
import { useV2Toast } from "../../hooks";
import { awsStatusLabel } from "../../awsStatus";
import { Alert, Button, Card, Field, Select, Spin } from "../../ui";

/** The live catalogs the configure step offers (a failed read leaves one empty). */
export interface WizardCatalogs {
  loading: boolean;
  gatewayTargets: AttachableMcp[];
  remoteMcp: AttachableMcp[];
  /** APPROVED A2A records — other Launchpad agents mountable as ask_<agent> tools */
  agents: AttachableAgent[];
  skills: AttachableSkill[];
  kbCatalog: AttachableKb[];
  memories: MemoryResourceRow[];
  /** per deploy method, the creation-time option domain (`GET /api/capabilities.methods`);
   *  null while unknown — then everything is offered and the server's 422 decides */
  methodCaps: MethodCapabilities | null;
}

/** Wizard state that is not part of the spec but must survive a step change. */
export interface WizardUi {
  customModel: boolean;
  /** skill sources attached without a registry record (name shown on the row) */
  customSkills: { name: string; path: string }[];
  byocUpload: ByocUploadInfo | null;
  byocUploading: boolean;
}

export interface SectionProps {
  form: AgentForm;
  /** merge a patch (or a patch computed from the latest form) into the draft */
  set: (patch: Partial<AgentForm> | ((prev: AgentForm) => Partial<AgentForm>)) => void;
  cat: WizardCatalogs;
  /** a validation message for `key`, shown once the member tried to continue */
  err: (key: string) => string | undefined;
  /** re-publish: the name is immutable on the backend */
  nameLocked?: boolean;
  /** re-publish of a converted agent: its exported code bakes the prompt */
  promptLocked?: boolean;
}

/** Checkbox list of a catalog; an empty catalog shows `empty`. `extra` are selected
 *  keys the catalog no longer carries (kept checked so a prefill/stored pick stays
 *  visible and removable). */
export function CheckList<T>({
  items,
  keyOf,
  labelOf,
  hintOf,
  disabledOf,
  selected,
  onToggle,
  empty,
  extra,
  testId,
}: {
  items: T[];
  keyOf: (item: T) => string;
  labelOf: (item: T) => ReactNode;
  hintOf?: (item: T) => string | undefined | null;
  disabledOf?: (item: T) => boolean;
  selected: string[];
  onToggle: (key: string) => void;
  empty: string;
  extra?: { key: string; label: ReactNode; hint?: string }[];
  testId?: string;
}) {
  if (items.length === 0 && !extra?.length) return <span className="v2-muted">{empty}</span>;
  return (
    <div className="v2-checks" data-testid={testId}>
      {items.map((item) => {
        const key = keyOf(item);
        const disabled = disabledOf?.(item) ?? false;
        return (
          <label key={key} className={disabled ? "v2-check disabled" : "v2-check"} title={hintOf?.(item) ?? undefined}>
            <input type="checkbox" checked={selected.includes(key)} disabled={disabled} onChange={() => onToggle(key)} />
            {labelOf(item)}
          </label>
        );
      })}
      {extra?.map((x) => (
        <label key={x.key} className="v2-check" title={x.hint}>
          <input type="checkbox" checked onChange={() => onToggle(x.key)} />
          {x.label}
        </label>
      ))}
    </div>
  );
}

/** The prompt every model picker shows while the catalog is empty: nothing is built in, so
 *  a fresh environment has no model until an administrator registers the model gateway. */
export function NoModelsNotice() {
  const { t } = useTranslation();
  return (
    <Alert
      tone="warn"
      testId="v2-no-models"
      action={
        <Link to="/v2/settings/model-providers" className="v2-link">
          {t("models.noneRegisteredAction")}
        </Link>
      }
    >
      {t("models.noneRegistered")}
    </Alert>
  );
}

/** Model pick (+ the harness-only output ceiling). */
export function ModelCard({
  form,
  set,
  err,
  custom,
  setCustom,
  note,
  knobs = false,
  locked = false,
}: Omit<SectionProps, "cat"> & {
  custom: boolean;
  setCustom: (on: boolean) => void;
  /** why the model cannot be changed (a converted agent) */
  note?: string;
  knobs?: boolean;
  /** read-only (a converted agent's exported code bakes its model) */
  locked?: boolean;
}) {
  const { t } = useTranslation();
  const options = modelOptionsFor();
  // a row whose provider has no key here is listed disabled with the SSM
  // parameter to create; a stored unavailable id shows the same text as the hint
  const unavailable = modelUnavailableReason(form.modelId);
  const unavailableTitle = (id: string) => {
    const reason = modelUnavailableReason(id);
    return reason ? t("models.unavailable", reason) : undefined;
  };
  const picked = modelOption(form.modelId);
  return (
    <Card title={t("v2.agents.model")}>
      {options.length === 0 && <NoModelsNotice />}
      <div className="v2-form cols-2">
        <Field
          label={t("v2.agents.model")}
          required
          error={err("model")}
          hint={
            note ??
            (custom || !picked
              ? undefined
              : unavailable
                ? t("models.unavailable", unavailable)
                : t("models.badge", { provider: picked.provider_label }))
          }
        >
          <Select
            value={custom ? CUSTOM_MODEL_OPTION : form.modelId}
            disabled={locked}
            onChange={(v) => {
              if (v === CUSTOM_MODEL_OPTION) setCustom(true);
              else {
                setCustom(false);
                set({ modelId: v });
              }
            }}
            testId="v2-agent-model"
            placeholder={t("models.choose")}
            options={[
              ...options.map((o) => ({
                value: o.model_id,
                label: modelOptionLabel(o, t("models.unavailableShort")),
                disabled: !o.available,
                title: unavailableTitle(o.model_id),
              })),
              { value: CUSTOM_MODEL_OPTION, label: t("v2.agents.wizard.customModel") },
            ]}
          />
        </Field>
        {custom ? (
          <Field label={t("v2.agents.wizard.customModelId")} required>
            <input
              className="v2-input mono"
              value={form.modelId}
              readOnly={locked}
              onChange={(e) => set({ modelId: e.target.value })}
              placeholder={t("create.configure.modelCustomPlaceholder")}
              data-testid="v2-agent-model-custom"
            />
          </Field>
        ) : (
          <Field label={t("v2.agents.wizard.modelId")}>
            <input className="v2-input mono" value={form.modelId} readOnly />
          </Field>
        )}
        {knobs && (
          <Field label={t("v2.agents.wizard.maxTokens")} hint={t("v2.agents.wizard.maxTokensHint")} error={err("maxTokens")}>
            <input
              className="v2-input"
              inputMode="numeric"
              value={form.maxTokens}
              onChange={(e) => set({ maxTokens: e.target.value })}
              data-testid="v2-agent-max-tokens"
            />
          </Field>
        )}
      </div>
    </Card>
  );
}

/** Skills (registry catalog + custom zip / git sources) and managed KBs. */
export function SkillsKbCard({
  form,
  set,
  cat,
  customSkills,
  setCustomSkills,
  kbNote,
}: SectionProps & {
  customSkills: WizardUi["customSkills"];
  setCustomSkills: Dispatch<SetStateAction<WizardUi["customSkills"]>>;
  kbNote: string;
}) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const fileRef = useRef<HTMLInputElement>(null);
  const [gitOpen, setGitOpen] = useState(false);
  const [gitUrl, setGitUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<{ stagingId: string; skills: InspectedSkill[]; picked: number[] } | null>(null);

  const kbs = selectableKbs(cat.kbCatalog);
  const extraSkills = form.skills
    .filter((path) => !cat.skills.some((s) => sameSkill(s.path, path)))
    .map((path) => {
      const custom = customSkills.find((c) => c.path === path);
      return {
        key: path,
        hint: path,
        label: (
          <>
            {custom ? custom.name : skillNameFromPath(path)}
            <span className="v2-muted"> · {t(custom ? "v2.agents.wizard.skillCustom" : "v2.agents.wizard.skillRegistry")}</span>
          </>
        ),
      };
    });
  const extraKbs = form.selectedKbs
    .filter((id) => !kbs.some((k) => k.kb_id === id))
    .map((id) => {
      const info = resolveKb(id, cat.kbCatalog, []);
      return { key: id, label: info.name, hint: info.description || info.name };
    });

  const toggleSkill = (path: string) => {
    // an Agent published with an earlier version of a Registry skill holds another path of
    // the same skill: one row, one choice (the server pins the approved version at publish)
    if (form.skills.some((s) => sameSkill(s, path))) {
      set((prev) => ({ skills: prev.skills.filter((s) => !sameSkill(s, path)) }));
      setCustomSkills((prev) => prev.filter((c) => c.path !== path));
    } else set((prev) => ({ skills: [...prev.skills, path] }));
  };

  // attach staged skills; returns whether every selection attached
  const attachStaged = async (stagingId: string, indices: number[]) => {
    const res = await api.attachSkillSources(stagingId, indices.map((index) => ({ index })));
    const attached = res.skills.filter((s) => s.ok && s.path);
    const failed = res.skills.filter((s) => !s.ok);
    if (attached.length) {
      set((prev) => ({ skills: [...prev.skills, ...attached.map((s) => s.path as string)] }));
      setCustomSkills((prev) => [...prev, ...attached.map((s) => ({ name: s.name, path: s.path as string }))]);
    }
    for (const item of failed) toast("error", `${item.name}: ${item.error ?? "attach failed"}`);
    return failed.length === 0;
  };

  const inspect = async (input: File | { url: string }) => {
    setBusy(true);
    try {
      const res = input instanceof File ? await api.inspectSkillZip(input) : await api.inspectSkillGit(input.url);
      const valid = res.skills.filter((s) => s.valid);
      if (valid.length === 1 && res.skills.length === 1) {
        // single-skill source (typical zip) — attach straight away
        if (await attachStaged(res.staging_id, [valid[0].index])) {
          setGitOpen(false);
          setGitUrl("");
        }
      } else {
        // monorepo — let the member pick which skills to attach
        setPending({ stagingId: res.staging_id, skills: res.skills, picked: [] });
      }
    } catch (err) {
      toast("error", errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const attachPicked = async () => {
    if (!pending || pending.picked.length === 0) return;
    setBusy(true);
    try {
      if (await attachStaged(pending.stagingId, pending.picked)) {
        setPending(null);
        setGitOpen(false);
        setGitUrl("");
      }
    } catch (err) {
      toast("error", errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const gitValid = gitUrl.trim().startsWith("https://");
  return (
    <Card title={t("v2.agents.wizard.skillsKb")}>
      <div className="v2-form">
        <Field label={t("v2.agents.wizard.skills")} hint={t("v2.agents.wizard.skillsHintSources")}>
          {cat.loading ? (
            <Spin />
          ) : (
            <CheckList
              items={cat.skills}
              keyOf={(s) => s.path}
              labelOf={(s) => s.name}
              hintOf={(s) => s.description || s.path}
              selected={form.skills.map((p) => cat.skills.find((s) => sameSkill(s.path, p))?.path ?? p)}
              onToggle={toggleSkill}
              empty={t("v2.agents.wizard.noSkills")}
              extra={extraSkills}
              testId="v2-agent-skills"
            />
          )}
          <div className="v2-row">
            <Button size="sm" disabled={busy} onClick={() => fileRef.current?.click()} testId="v2-agent-skill-zip">
              <Icon name="upload" size={13} />
              {t("v2.agents.wizard.skillUpload")}
            </Button>
            <Button size="sm" kind={gitOpen ? "soft" : undefined} disabled={busy} onClick={() => setGitOpen((v) => !v)} testId="v2-agent-skill-git">
              {t("v2.agents.wizard.skillGit")}
            </Button>
            {busy && <span className="v2-muted">{t("v2.agents.wizard.skillInspecting")}</span>}
            <input
              ref={fileRef}
              type="file"
              accept=".zip"
              hidden
              onChange={(e) => {
                const file = e.target.files?.[0];
                e.target.value = "";
                if (file) void inspect(file);
              }}
              data-testid="v2-agent-skill-zip-input"
            />
          </div>
          {gitOpen && (
            <div className="v2-row v2-agents-nowrap">
              <input
                className="v2-input mono"
                value={gitUrl}
                onChange={(e) => setGitUrl(e.target.value)}
                placeholder="https://github.com/org/repo[/subdir][@ref]"
                data-testid="v2-agent-skill-git-url"
              />
              <Button disabled={busy || !gitValid} onClick={() => void inspect({ url: gitUrl.trim() })} testId="v2-agent-skill-git-fetch">
                {t("create.configure.skillsGitFetch")}
              </Button>
            </div>
          )}
          {pending && (
            <div className="v2-agents-pending" data-testid="v2-agent-skill-pending">
              <span className="v2-muted">{t("v2.agents.wizard.skillPending")}</span>
              <div className="v2-checks">
                {pending.skills.map((s) => (
                  <label key={s.index} className={s.valid ? "v2-check" : "v2-check disabled"} title={s.valid ? s.description : s.errors.join("; ")}>
                    <input
                      type="checkbox"
                      disabled={!s.valid}
                      checked={pending.picked.includes(s.index)}
                      onChange={() => setPending({ ...pending, picked: toggle(pending.picked, s.index) })}
                    />
                    {s.name}
                  </label>
                ))}
              </div>
              <div className="v2-row">
                <Button size="sm" kind="primary" disabled={busy || pending.picked.length === 0} onClick={() => void attachPicked()}>
                  {t("create.configure.skillsAttach", { n: pending.picked.length })}
                </Button>
                <Button size="sm" onClick={() => setPending(null)}>
                  {t("v2.common.cancel")}
                </Button>
              </div>
            </div>
          )}
        </Field>
        <Field label={t("v2.agents.kbTitle")} hint={kbNote}>
          <CheckList
            items={kbs}
            keyOf={(kb) => kb.kb_id}
            labelOf={(kb) => kb.name}
            hintOf={(kb) => kb.description || kb.name}
            selected={form.selectedKbs}
            onToggle={(id) => set({ selectedKbs: toggle(form.selectedKbs, id) })}
            empty={t("v2.agents.wizard.noKbs")}
            extra={extraKbs}
            testId="v2-agent-kbs"
          />
        </Field>
      </div>
    </Card>
  );
}

/** Long-term memory + the per-agent memory pin (+ the harness loop bounds). */
export function MemoryCard({ form, set, cat, err, loop, note }: SectionProps & { loop: boolean; note?: string }) {
  const { t } = useTranslation();
  // only memories this workspace manages may be pinned (the API refuses others)
  const options = cat.memories.filter((m) => m.id && !m.is_default && m.managed);
  return (
    <Card title={t(loop ? "v2.agents.wizard.memory" : "v2.agents.wizard.memoryOnly")}>
      <div className="v2-form cols-2">
        <Field label={t("v2.agents.wizard.longTerm")} hint={t("v2.agents.wizard.longTermHint")}>
          <label className="v2-check">
            <input type="checkbox" checked={form.longTerm} onChange={(e) => set({ longTerm: e.target.checked })} data-testid="v2-agent-long-term" />
            {t("v2.agents.wizard.longTermOn")}
          </label>
        </Field>
        <Field label={t("v2.agents.wizard.memoryResource")} hint={t("create.configure.memoryResourceHint")}>
          <Select
            value={form.memoryId}
            onChange={(v) => set({ memoryId: v })}
            testId="v2-agent-memory"
            placeholder={t("v2.agents.wizard.memoryDefault")}
            options={[
              ...options.map((m) => ({
                value: m.id ?? "",
                // a memory that is not ACTIVE names its status in the console language
                label: `${m.name ?? m.id ?? ""}${m.status !== "ACTIVE" ? ` (${awsStatusLabel(t, m.status)})` : ""}`,
                disabled: m.status !== "ACTIVE",
              })),
              /* a pin the list no longer carries stays selectable; an unmanaged
                 one says so (re-publishing it is refused until re-pointed or adopted) */
              ...(form.memoryId && !options.some((m) => m.id === form.memoryId)
                ? [{
                    value: form.memoryId,
                    label: cat.memories.some((m) => m.id === form.memoryId && !m.managed)
                      ? `${form.memoryId} (${t("v2.memory.res.external")})`
                      : form.memoryId,
                  }]
                : []),
            ]}
          />
        </Field>
        {loop && (
          <>
            <Field label={t("v2.agents.wizard.maxIterations")} hint={t("v2.agents.wizard.maxIterationsHint")} error={err("maxIterations")}>
              <input
                className="v2-input"
                inputMode="numeric"
                value={form.maxIterations}
                onChange={(e) => set({ maxIterations: e.target.value })}
                data-testid="v2-agent-max-iterations"
              />
            </Field>
            <Field label={t("v2.agents.wizard.timeout")} hint={t("v2.agents.wizard.timeoutHint")} error={err("timeout")}>
              <input
                className="v2-input"
                inputMode="numeric"
                value={form.timeoutSeconds}
                onChange={(e) => set({ timeoutSeconds: e.target.value })}
                data-testid="v2-agent-timeout"
              />
            </Field>
          </>
        )}
      </div>
      {note && (
        <div className="v2-agents-foot">
          <Alert>{note}</Alert>
        </div>
      )}
    </Card>
  );
}
