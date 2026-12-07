/**
 * The agent creation wizard's pure form model (`v2/pages/agents/`): the form, the
 * `AgentSpecInput` it posts and the per-method validation. Nothing here renders or
 * talks to the network.
 */
import type {
  AgentSpecInput,
  ByocArtifactKind,
  ConnectionKind,
  ByocConfigInput,
  ByocPythonVersion,
  HarnessNativeTool,
  InboundAuth,
  Toolkit,
} from "./api";
import type { MethodCapabilities } from "./capabilities";
import { defaultModelFor, modelOptionsFor } from "./models";
import { DEFAULT_HARNESS_NATIVE_TOOLS, DEFAULT_TIMEOUT_SECONDS } from "./agent-defaults";
import { DEFAULT_MAX_ITERATIONS, intOrNull } from "./agent-knobs";

export type AgentMethod = "harness" | "zip_runtime" | "byoc";

/** The agent loop a `harness` agent runs on (`AgentSpec.harness_template`): the self-built
 *  Harness, or DeepSeek Harness — the same bundle driven by the dsh runtime. */
export type HarnessTemplate = "launchpad" | "deepseek";
export const DEFAULT_HARNESS_TEMPLATE: HarnessTemplate = "launchpad";
/** The model the DeepSeek Harness template seeds when the catalog offers it. */
export const DEEPSEEK_TEMPLATE_PREFERRED_MODEL = "deepseek-v3.2";

/** The model a DeepSeek Harness form starts on: the preferred model when an available
 *  row serves it, else the first available row, else "". */
export function defaultDeepseekTemplateModel(): string {
  const rows = modelOptionsFor().filter((o) => o.available);
  const preferred = rows.find((o) => o.model_id.endsWith(DEEPSEEK_TEMPLATE_PREFERRED_MODEL));
  return (preferred ?? rows[0])?.model_id ?? "";
}

/** Same rule as the backend's `AgentSpec.name`. */
export const AGENT_NAME_RE = /^[a-z][a-z0-9-]{2,47}$/;

/**
 * The AgentCore builtin tool configs the console knows how to label, in display order.
 * Which of them (and which native tools, protocols, acting modes, artifact kinds)
 * the CURRENT method accepts is not a frontend constant: it is read from
 * `GET /api/capabilities.methods` (`optionOffered`); these lists only type the form and
 * seed the checkboxes, and `lib/method-capabilities.test.ts` pins them to the backend's
 * frozen declaration.
 */
export const BUILTIN_TOOLS = ["code-interpreter", "browser"] as const;

/** Keys of the list-valued fields of a method's declaration. */
export type MethodOptionField = "builtin_tools" | "native_tools" | "protocols" | "byoc_kinds" | "tool_auth_modes" | "tool_types";

/**
 * Whether the wizard may offer `value` for `field` on `method`. `null` = the capabilities
 * could not be read (older server / outage): offer everything and let the server's 422
 * `agent.method_unsupported` decide — never a silent narrowing on a failed read. A method
 * the server does not list is treated the same way.
 */
export function optionOffered(caps: MethodCapabilities | null, method: string, field: MethodOptionField, value: string): boolean {
  const own = caps?.[method];
  return !own || own[field].includes(value);
}

/** The boolean members (`memory`, `knowledge_bases`) of a method's declaration. */
export function flagOffered(caps: MethodCapabilities | null, method: string, field: "memory" | "knowledge_bases"): boolean {
  const own = caps?.[method];
  return !own || own[field];
}

/** `optionOffered` for a built-in tool (the Harness tools card). */
export function builtinOffered(name: string, method: AgentMethod, caps: MethodCapabilities | null): boolean {
  return optionOffered(caps, method, "builtin_tools", name);
}

/** A multi-select toggle: add `value` if absent, remove it if present. */
export function toggle<T>(list: T[], value: T): T[] {
  return list.includes(value) ? list.filter((v) => v !== value) : [...list, value];
}

// Platform toolkits selectable for the Strands ZIP method. `tools` lists the tool
// names the backend will emit — kept here only so the chips can show the resulting
// tool surface without a round-trip; the backend registry
// (backend/app/templates/toolkits/) stays the source of truth for what is emitted.
// `prompt` is the wizard-offered default system prompt: deliberately generic, so an
// agent built from it has prompt-fixable defects a config-bundle A/B can repair.
export const TOOLKITS: {
  name: Toolkit;
  tools: string[];
  prompt: string;
}[] = [
  {
    name: "hr_assistant",
    tools: [
      "get_pto_balance",
      "submit_pto_request",
      "lookup_hr_policy",
      "get_benefits_summary",
      "get_pay_stub",
    ],
    prompt: `You are a helpful HR Assistant for Acme Corp.

You help employees with:
- Checking PTO (paid time off) balances
- Submitting PTO requests
- Looking up HR policies (PTO, remote work, parental leave, code of conduct)
- Understanding employee benefits (health, dental, vision, 401k, life insurance)
- Retrieving pay stub information

Always use the available tools to answer questions accurately. Do not make up
policy details, benefit amounts, or pay information — look them up.
Be concise, professional, and friendly.`,
  },
];

export const TOOLKIT_PROMPTS = TOOLKITS.map((kit) => kit.prompt);

/** Tool names the selected toolkits contribute. Non-empty ⇒ they replace the
 *  template's own calculator/current_utc_time, matching what the backend emits. */
export const toolkitToolNames = (toolkits: Toolkit[]) =>
  TOOLKITS.filter((kit) => toolkits.includes(kit.name)).flatMap((kit) => kit.tools);

/** The prompt after turning a toolkit ON: its default prompt is offered, but the
 *  user's own text is never clobbered — only an empty box or another toolkit's
 *  untouched default is replaced. */
export const promptWithToolkit = (prev: string, kitPrompt: string) =>
  !prev.trim() || TOOLKIT_PROMPTS.includes(prev) ? kitPrompt : prev;

// AgentCore mount-path contract: exactly one level under /mnt
export const MOUNT_RE = /^\/mnt\/[a-zA-Z0-9._-]+$/;
export const DEFAULT_SESSION_MOUNT = "/mnt/workspace";
/** Methods whose spec carries `filesystem` (managed session storage only: no
 *  method takes a BYO S3/EFS mount). */
export const FILESYSTEM_METHODS: readonly AgentMethod[] = ["harness", "zip_runtime"];

export const skillNameFromPath = (path: string) =>
  path.replace(/\/+$/, "").split("/").pop() ?? path;

/** The Registry skill a path stands for, or `null` for a bundle attached without a
 *  record. A record's path names one VERSION of its files
 *  (`…/skills/_v/<id>/<name>/`, or the unversioned prefix `…/skills/<name>/`).
 *  Which version an Agent reads is the server's to decide at every publish — the one
 *  approved then — so in the wizard two paths of one Registry skill are one choice. */
export const registrySkillName = (path: string): string | null =>
  /^s3:\/\/[^/]+\/skills\/(?:_v\/[0-9a-f]{16}\/)?([a-z][a-z0-9-]{2,63})\/$/.exec(path)?.[1] ?? null;

export const sameSkill = (a: string, b: string): boolean => {
  if (a === b) return true;
  const name = registrySkillName(a);
  return name !== null && name === registrySkillName(b);
};

// byoc allowed-models cap — mirrors `BYOC_ALLOWED_MODELS_MAX` (backend
// `app/schemas/agent.py`); the bound is IAM policy size, not the catalog.
export const BYOC_MODELS_MAX = 20;

export const BYOC_KINDS: ByocArtifactKind[] = ["code_zip", "container_source", "container_image"];
export const BYOC_PYTHON_VERSIONS: ByocPythonVersion[] = [
  "PYTHON_3_13",
  "PYTHON_3_12",
  "PYTHON_3_11",
  "PYTHON_3_10",
];
export const pythonLabel = (v: ByocPythonVersion) =>
  v.replace("PYTHON_", "Python ").replace("_", ".");
export const BYOC_DEFAULT_ENTRYPOINT = "main.py";

/** After a zip is staged: keep the entrypoint if the scan found it, else take the
 *  first candidate (no candidates ⇒ keep what the member typed). */
export const entrypointAfterUpload = (candidates: string[], current: string) =>
  candidates.length && !candidates.includes(current) ? candidates[0] : current;

// agent-card skill editor row; tags edit as a comma-separated string
interface A2aSkillRow {
  name: string;
  description: string;
  tags: string;
}

export interface EnvRow {
  key: string;
  value: string;
}

// the two demo tools every zip template ships — seed the skills editor
export const A2A_SKILL_SEEDS: A2aSkillRow[] = [
  { name: "calculator", description: "Evaluate a basic arithmetic expression", tags: "math" },
  { name: "current time", description: "Report the current UTC date and time", tags: "time" },
];

// backend A2ASkill.id pattern is ^[a-z][a-z0-9_-]{0,63}$ — leading letter required
export const skillSlug = (name: string) =>
  name
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^[^a-z]+/, "")
    .replace(/-+$/, "")
    .slice(0, 64) || "skill";

// rows edit by name; ids must be unique in the spec → suffix repeats (faq, faq-2, …)
export const skillIds = (rows: A2aSkillRow[]): string[] => {
  const used = new Set<string>();
  return rows.map((row) => {
    const base = skillSlug(row.name);
    let id = base;
    for (let n = 2; used.has(id); n += 1) id = `${base.slice(0, 60)}-${n}`;
    used.add(id);
    return id;
  });
};

// APPROVED registry records the wizard offers for mounting.
/** One APPROVED A2A registry record the wizard may mount — `GET
 *  /api/registry/attachables` → `agents`. `runtime_arn` is set only when a live agent of
 *  this workspace owns the record; the consumer's role is granted exactly that ARN. */
export interface AttachableAgent {
  name: string;
  description: string;
  record_id: string;
  agent_id: string | null;
  runtime_arn: string | null;
  url: string | null;
  skills: { id: string; name: string; description: string }[];
  attachable: boolean;
  attachability_reason: string | null;
}

export interface AttachableMcp {
  name: string;
  description: string;
  url: string;
  gateway: boolean;
  record_id: string;
  gateway_id: string | null;
  gateway_arn: string | null;
  attachable: boolean;
  attachability_reason: string | null;
  auth_type: "aws_iam" | "none" | "oauth" | null;
}
export interface AttachableSkill {
  name: string;
  description: string;
  path: string;
}
// A managed KB offered by the catalog (only ACTIVE + MANAGED are selectable).
export interface AttachableKb {
  kb_id: string;
  name: string;
  description?: string;
  status?: string;
  type?: string;
}
// The redundant KB reference stored in the agent spec (name/description carried
// so the wizard can still render a chip if the KB later leaves the catalog).
interface KbRef {
  kb_id: string;
  name: string;
  description: string;
}

/** Only ACTIVE managed KBs are selectable; the catalog may already exclude
 *  non-managed KBs, so the type guard is defensive. */
export const selectableKbs = <T extends AttachableKb>(catalog: T[]) =>
  catalog.filter((k) => k.status === "ACTIVE" && (k.type == null || k.type === "MANAGED"));

/** Resolve a KB id to its name/description, preferring the live catalog and
 *  falling back to the loaded spec so out-of-catalog KBs keep their label. */
export const resolveKb = (id: string, catalog: AttachableKb[], specKbs: KbRef[]): KbRef => {
  const cat = catalog.find((k) => k.kb_id === id);
  if (cat) return { kb_id: id, name: cat.name, description: cat.description ?? "" };
  const stored = specKbs.find((k) => k.kb_id === id);
  return { kb_id: id, name: stored?.name ?? id, description: stored?.description ?? "" };
};

/** Gateway configs of a loaded spec. ``tools`` is the attachment's exact callable
 *  list (a reviewed narrowing or the record's declared tools) — it must survive an
 *  edit, or a redeploy would widen the attachment to the record's whole target. */
export type StoredGatewayConfig = Record<
  string,
  { record_id: string; gateway_id: string; tools?: string[] }
>;

/* ── tool-level outbound auth (AgentCore Identity Connections) ──────────── */

/** Same rules as the backend's `CONNECTION_NAME_RE` / rest tool name. */
export const CONNECTION_NAME_RE = /^[a-zA-Z0-9\-_]{1,128}$/;
export const REST_TOOL_NAME_RE = /^[a-zA-Z][a-zA-Z0-9_-]{0,63}$/;
/** Acting modes a tool can use (`obo` runs on a Gateway target instead). `as_user` (3LO)
 *  takes an OAuth2 Connection only. */
// Acting modes a tool-level Connection may use on the methods that render an identity
// client (zip_runtime / byoc); the authoritative set is the method declaration
// (`GET /api/capabilities.methods[m].tool_auth_modes`, pinned by lib/method-capabilities.test.ts).
export const SUPPORTED_ACTING_MODES = ["as_agent", "as_user"] as const;
export type ActingMode = (typeof SUPPORTED_ACTING_MODES)[number];
export const DEFAULT_KEY_NAME = "Authorization";

/** A tool's `auth` block as stored (the `connection` shape, or the
 *  `provider` / `flow` vocabulary, which the backend maps the same way). */
export interface StoredToolAuth {
  connection?: string;
  provider?: string;
  kind?: ConnectionKind;
  flow?: string;
  mode?: string;
  scopes?: string[];
  audience?: string | null;
  api_key?: { in?: "header" | "query"; name?: string } | null;
}

/**
 * One row of the wizard's Identity section: a `rest` tool (open or behind a
 * Connection) or an `mcp` tool behind a Connection. The row owns the tool's
 * `auth` block outright, so a re-publish always states it — see `republishSpec`.
 */
export interface AuthToolRow {
  type: "rest" | "mcp";
  name: string;
  url: string;
  description: string;
  /** "" ⇒ no Connection (an open rest API) */
  connection: string;
  kind: ConnectionKind;
  /** carried as stored; only `as_agent` passes validation today */
  mode: string;
  /** comma/space separated (oauth2 only) */
  scopes: string;
  audience: string;
  keyIn: "header" | "query";
  keyName: string;
  /** config keys the row does not edit (method, body, headers, …), carried verbatim */
  extraConfig: Record<string, unknown>;
}

export const emptyAuthToolRow = (type: AuthToolRow["type"] = "rest"): AuthToolRow => ({
  type,
  name: "",
  url: "",
  description: "",
  connection: "",
  kind: "oauth2",
  mode: "as_agent",
  scopes: "",
  audience: "",
  keyIn: "header",
  keyName: DEFAULT_KEY_NAME,
  extraConfig: {},
});

export interface StoredTool {
  type: string;
  name: string;
  config?: {
    url?: string;
    record_id?: string;
    gateway_id?: string;
    tools?: string[];
    [key: string]: unknown;
  };
  auth?: StoredToolAuth | null;
}

/** Whether a stored tool belongs to the Identity section rather than a catalog pick. */
export const isAuthTool = (tool: StoredTool) =>
  tool.type === "rest" || (tool.auth != null && typeof tool.auth === "object");

export function authRowFromStored(tool: StoredTool): AuthToolRow {
  const auth = tool.auth ?? null;
  const { url, description, ...extraConfig } = tool.config ?? {};
  const kind: ConnectionKind = auth?.kind ?? (auth?.flow === "API_KEY" ? "api_key" : "oauth2");
  return {
    type: tool.type === "mcp" ? "mcp" : "rest",
    name: tool.name,
    url: typeof url === "string" ? url : "",
    description: typeof description === "string" ? description : "",
    connection: auth?.connection ?? auth?.provider ?? "",
    kind,
    mode: auth?.mode ?? (auth?.flow === "USER_FEDERATION" ? "as_user" : "as_agent"),
    scopes: (auth?.scopes ?? []).join(", "),
    audience: auth?.audience ?? "",
    keyIn: auth?.api_key?.in ?? "header",
    keyName: auth?.api_key?.name ?? DEFAULT_KEY_NAME,
    extraConfig,
  };
}

export const splitScopes = (s: string) => s.split(/[\s,]+/).filter(Boolean);

/** The ToolRefs the Identity rows post. A row without a Connection sends
 *  `auth: null` explicitly — "open on purpose", which `republishSpec` never
 *  back-fills — while a tool that arrives without the key at all is one some
 *  other path built, whose stored auth a re-publish carries. */
export const authToolRefs = (rows: AuthToolRow[]) =>
  rows.map((row) => {
    const config: Record<string, unknown> = { ...row.extraConfig };
    if (row.url.trim()) config.url = row.url.trim();
    if (row.description.trim()) config.description = row.description.trim();
    const oauth = row.kind === "oauth2";
    const placement =
      !oauth && (row.keyIn !== "header" || row.keyName.trim() !== DEFAULT_KEY_NAME)
        ? { api_key: { in: row.keyIn, name: row.keyName.trim() || DEFAULT_KEY_NAME } }
        : {};
    return {
      type: row.type,
      name: row.name.trim(),
      config,
      auth: row.connection
        ? {
            connection: row.connection,
            kind: row.kind,
            mode: row.mode,
            scopes: oauth ? splitScopes(row.scopes) : [],
            ...(oauth && row.audience.trim() ? { audience: row.audience.trim() } : {}),
            ...placement,
          }
        : null,
    };
  });

/** Everything the member can set in the configure step, for every method. Fields a
 *  method does not use are carried (a method switch keeps them) but never sent. */
export interface AgentForm {
  method: AgentMethod;
  /** harness only: which agent loop the bundle runs */
  harnessTemplate: HarnessTemplate;
  name: string;
  modelId: string;
  systemPrompt: string;
  // harness-only inference knobs; free text so a half-typed number is validated
  maxTokens: string;
  maxIterations: string;
  timeoutSeconds: string;
  /** harness builtin tools */
  tools: string[];
  /** zip_runtime (HTTP) platform toolkits */
  toolkits: Toolkit[];
  selectedGateway: string[];
  selectedMcp: string[];
  /** APPROVED A2A records (other Launchpad agents) mounted as ask_<agent> tools */
  selectedAgents: string[];
  selectedKbs: string[];
  skills: string[];
  /** harness expert override; null ⇒ derived from attachments / Skills / native tools */
  allowedTools: string[] | null;
  nativeTools: HarnessNativeTool[];
  longTerm: boolean;
  /** "" ⇒ the workspace's shared default memory */
  memoryId: string;
  // managed session storage (harness / zip_runtime)
  sessionFs: boolean;
  sessionMount: string;
  // zip_runtime service protocol
  protocol: "http" | "a2a";
  a2aSkills: A2aSkillRow[];
  // byoc
  byocKind: ByocArtifactKind;
  /** the staged upload (code_zip / container_source); null until one is staged */
  byocUploadId: string | null;
  byocImageUri: string;
  byocEntrypoint: string;
  byocPython: ByocPythonVersion;
  byocInstallReqs: boolean;
  /** the aws-cn trace exporter layer for a Node container agent (default on) */
  byocCnTraceExporter: boolean;
  byocRawContract: boolean;
  /** every model the execution role will permit; [0] is the PRIMARY (= model_id) */
  byocModels: string[];
  byocEnvRows: EnvRow[];
  byocDescription: string;
  /** zip_runtime (HTTP) / byoc: rest + mcp tools with their Connection auth */
  authTools: AuthToolRow[];
  /** agent-scoped policies this agent opts into (`spec.policy_ids`) */
  policyIds: string[];
}

/** The fresh form a new agent starts on. */
export const emptyAgentForm = (method: AgentMethod = "harness"): AgentForm => ({
  method,
  harnessTemplate: DEFAULT_HARNESS_TEMPLATE,
  name: "",
  modelId: defaultModelFor(),
  systemPrompt: "",
  maxTokens: "",
  maxIterations: String(DEFAULT_MAX_ITERATIONS),
  timeoutSeconds: String(DEFAULT_TIMEOUT_SECONDS),
  tools: [],
  toolkits: [],
  selectedGateway: [],
  selectedMcp: [],
  selectedAgents: [],
  selectedKbs: [],
  skills: [],
  allowedTools: null,
  nativeTools: method === "harness" ? [...DEFAULT_HARNESS_NATIVE_TOOLS] : [],
  longTerm: true,
  memoryId: "",
  sessionFs: true,
  sessionMount: DEFAULT_SESSION_MOUNT,
  protocol: "http",
  a2aSkills: [],
  byocKind: "code_zip",
  byocUploadId: null,
  byocImageUri: "",
  byocEntrypoint: BYOC_DEFAULT_ENTRYPOINT,
  byocPython: "PYTHON_3_13",
  byocInstallReqs: true,
  byocCnTraceExporter: true,
  byocRawContract: false,
  byocModels: [defaultModelFor()].filter(Boolean),
  byocEnvRows: [],
  byocDescription: "",
  authTools: [],
  policyIds: [],
});

/** Spec fields read back when an existing agent is loaded into the form. */
export interface StoredAgentSpec {
  model_id?: string;
  // harness-only inference knob (absent on a spec stored without it)
  max_tokens?: number | null;
  /** absent on a spec stored without it: the self-built Harness */
  harness_template?: HarnessTemplate;
  // agent-loop bounds (backend defaults 10 / 180 when absent)
  max_iterations?: number;
  timeout_seconds?: number;
  system_prompt?: string;
  tools?: StoredTool[];
  toolkits?: Toolkit[];
  skills?: string[];
  allowed_tools?: string[] | null;
  native_tools?: HarnessNativeTool[];
  knowledge_bases?: KbRef[];
  memory?: { long_term?: boolean; memory_id?: string | null };
  protocol?: "http" | "a2a";
  a2a_skills?: { id?: string; name?: string; description?: string; tags?: string[] }[];
  env?: Record<string, string>;
  filesystem?: {
    session_storage?: { mount_path?: string } | null;
  };
  byoc?: ByocConfigInput;
  inbound_auth?: InboundAuth | null;
  policy_ids?: string[];
}

/** What a loaded agent contributes besides the form itself: the gateway configs and
 *  knowledge-base descriptors a re-publish must carry even if the live catalogs no
 *  longer list them, the custom (non-registry) Skill chips, and the stored upload. */
/** a2a attachment configs of a loaded spec, by ref name — re-published verbatim when the
 *  record no longer appears in the catalog (disabled / registry down) */
export type StoredA2aConfig = Record<string, NonNullable<StoredTool["config"]>>;

export interface StoredAgentExtras {
  storedGatewayConfig: StoredGatewayConfig;
  storedA2aConfig: StoredA2aConfig;
  specKbs: KbRef[];
  customSkills: { name: string; path: string }[];
  byocUploadId: string | null;
}

/**
 * An existing agent's stored spec as the form a re-publish starts from. Knobs come
 * back exactly as stored; a spec without `model_id` starts with no model chosen.
 */
export function formFromStoredSpec(
  method: AgentMethod,
  name: string,
  raw: unknown,
): { form: AgentForm; extras: StoredAgentExtras } {
  const spec = (raw ?? {}) as StoredAgentSpec;
  const base = emptyAgentForm(method);
  const storedModel = spec.model_id ?? "";
  const tools = spec.tools ?? [];
  const gatewayTools = tools.filter((x) => x.type === "gateway");
  const fs = spec.filesystem;
  const form: AgentForm = {
    ...base,
    name,
    modelId: storedModel,
    systemPrompt: spec.system_prompt ?? "",
    harnessTemplate: method === "harness" ? spec.harness_template ?? DEFAULT_HARNESS_TEMPLATE : DEFAULT_HARNESS_TEMPLATE,
    maxTokens: spec.max_tokens == null ? "" : String(spec.max_tokens),
    maxIterations: String(spec.max_iterations ?? DEFAULT_MAX_ITERATIONS),
    timeoutSeconds: String(spec.timeout_seconds ?? DEFAULT_TIMEOUT_SECONDS),
    tools: tools.filter((x) => x.type === "builtin").map((x) => x.name),
    toolkits: (spec.toolkits ?? []).filter((k) => TOOLKITS.some((x) => x.name === k)),
    selectedGateway: gatewayTools.map((x) => x.name),
    // an mcp tool carrying auth is an Identity row, not a catalog pick
    selectedMcp: tools.filter((x) => x.type === "mcp" && !isAuthTool(x)).map((x) => x.name),
    selectedAgents: tools.filter((x) => x.type === "a2a").map((x) => x.name),
    selectedKbs: (spec.knowledge_bases ?? []).map((k) => k.kb_id),
    skills: spec.skills ?? [],
    allowedTools: spec.allowed_tools ?? null,
    nativeTools: method === "harness" ? spec.native_tools ?? [] : [],
    longTerm: spec.memory?.long_term ?? true,
    memoryId: spec.memory?.memory_id ?? "",
    sessionFs: fs ? fs.session_storage != null : true,
    sessionMount: fs?.session_storage?.mount_path ?? DEFAULT_SESSION_MOUNT,
    protocol: spec.protocol ?? "http",
    a2aSkills: (spec.a2a_skills ?? []).map((s) => ({
      name: s.name ?? "",
      description: s.description ?? "",
      tags: (s.tags ?? []).join(", "),
    })),
  };
  if (method === "byoc" && spec.byoc) {
    Object.assign(form, {
      byocKind: spec.byoc.artifact_kind,
      byocUploadId: spec.byoc.upload_id ?? null,
      byocImageUri: spec.byoc.image_uri ?? "",
      byocEntrypoint: spec.byoc.entrypoint ?? "main.py",
      byocPython: spec.byoc.python_version ?? "PYTHON_3_13",
      byocInstallReqs: spec.byoc.install_requirements ?? true,
      byocCnTraceExporter: spec.byoc.cn_trace_exporter ?? true,
      byocRawContract: spec.byoc.invoke_contract === "raw",
      // a spec stored without allowed_models reads back as its one model
      byocModels: spec.byoc.allowed_models?.length ? spec.byoc.allowed_models : [storedModel],
      byocDescription: spec.system_prompt ?? "",
      byocEnvRows: Object.entries(spec.env ?? {}).map(([key, value]) => ({ key, value })),
    });
  }
  form.authTools = tools.filter(isAuthTool).map(authRowFromStored);
  form.policyIds = Array.isArray(spec.policy_ids) ? spec.policy_ids.filter((id) => typeof id === "string") : [];
  const storedGatewayConfig: StoredGatewayConfig = Object.fromEntries(
    gatewayTools.flatMap((tool) =>
      tool.config?.record_id && tool.config.gateway_id
        ? [[tool.name, {
            record_id: tool.config.record_id,
            gateway_id: tool.config.gateway_id,
            ...(Array.isArray(tool.config.tools) && tool.config.tools.length
              ? { tools: tool.config.tools.map(String) }
              : {}),
          }]]
        : [],
    ),
  );
  const storedA2aConfig: StoredA2aConfig = Object.fromEntries(
    tools.flatMap((tool) =>
      tool.type === "a2a" && tool.config?.record_id && tool.config.runtime_arn
        ? [[tool.name, tool.config]]
        : [],
    ),
  );
  return {
    form,
    extras: {
      storedGatewayConfig,
      storedA2aConfig,
      specKbs: spec.knowledge_bases ?? [],
      // custom (non-registry) skill paths get their chip name from the path tail
      customSkills: (spec.skills ?? [])
        .filter((p) => p.includes("/agent-skills/"))
        .map((p) => ({ name: skillNameFromPath(p), path: p })),
      byocUploadId: method === "byoc" ? spec.byoc?.upload_id ?? null : null,
    },
  };
}

/** What the builders need from the live catalogs. */
export interface AgentFormCatalogs {
  gatewayTargets: AttachableMcp[];
  remoteMcp: AttachableMcp[];
  /** APPROVED A2A records of this workspace */
  agents: AttachableAgent[];
  /** gateway configs carried by a loaded spec (re-publish of a gone record) */
  storedGatewayConfig: StoredGatewayConfig;
  /** a2a configs carried by a loaded spec (same re-publish guarantee) */
  storedA2aConfig?: StoredA2aConfig;
  kbInfo: (id: string) => KbRef;
}

// A2A attachments as ToolRefs. The live catalog row wins (it carries the
// current runtime ARN, card url and description); a pick the catalog no longer lists
// re-publishes its stored config verbatim; a pick with neither is dropped rather than
// sent half-formed — the backend would refuse it anyway (runtime_arn is mandatory).
export const a2aToolRefs = (form: AgentForm, cat: AgentFormCatalogs) =>
  form.selectedAgents.flatMap((n) => {
    const live = cat.agents.find((a) => a.name === n);
    if (live?.runtime_arn && live.attachable) {
      return [{
        type: "a2a",
        name: n,
        config: {
          record_id: live.record_id,
          runtime_arn: live.runtime_arn,
          ...(live.agent_id ? { agent_id: live.agent_id } : {}),
          ...(live.url ? { url: live.url } : {}),
          ...(live.description ? { description: live.description } : {}),
        },
      }];
    }
    const stored = cat.storedA2aConfig?.[n];
    return stored?.runtime_arn ? [{ type: "a2a", name: n, config: stored }] : [];
  });

// Gateway attachments as ToolRefs. Shared by the harness and zip_runtime
// branches below: the harness service performs the token exchange declaratively,
// a generated runtime does it in code, but the spec shape is the same one.
export const gatewayToolRefs = (form: AgentForm, cat: AgentFormCatalogs) =>
  form.selectedGateway.map((n) => {
    const server = cat.gatewayTargets.find((item) => item.name === n);
    const stored = cat.storedGatewayConfig[n];
    // the stored callable list stays with the SAME record; a different record starts
    // from its own target scope (the deployer's ``<name>___*``)
    const kept = stored?.tools && stored.record_id === server?.record_id ? { tools: stored.tools } : {};
    const config =
      server?.record_id && server.gateway_id
        ? { record_id: server.record_id, gateway_id: server.gateway_id, ...kept }
        : stored;
    return { type: "gateway", name: n, ...(config ? { config } : {}) };
  });

const mcpToolRefs = (form: AgentForm, cat: AgentFormCatalogs) =>
  form.selectedMcp.flatMap((n) => {
    const server = cat.remoteMcp.find((m) => m.name === n);
    return server ? [{ type: "mcp", name: n, config: { url: server.url } }] : [];
  });

export const byocEnv = (rows: EnvRow[]) =>
  Object.fromEntries(
    rows.map((row) => [row.key.trim(), row.value] as const).filter(([k]) => k.length > 0),
  );

export const byocModelList = (models: string[]) => models.map((m) => m.trim()).filter(Boolean);

export function buildByocSpec(form: AgentForm): AgentSpecInput {
  const env = byocEnv(form.byocEnvRows);
  const models = byocModelList(form.byocModels);
  const kind = form.byocKind;
  return {
    name: form.name,
    method: "byoc",
    // every entry is held to the catalog (model.not_allowed); entry [0] is the
    // primary the backend injects as env MODEL_ID (the whole list goes in as
    // ALLOWED_MODEL_IDS; user env rows win for both)
    model_id: models[0],
    // spec.system_prompt is optional for byoc; the field doubles as a description
    system_prompt: form.byocDescription,
    memory: { short_term: true, long_term: false },
    ...(Object.keys(env).length ? { env } : {}),
    // byoc tools are outbound-auth declarations for the member's own code
    ...(form.authTools.length ? { tools: authToolRefs(form.authTools) } : {}),
    ...(form.policyIds.length ? { policy_ids: form.policyIds } : {}),
    byoc: {
      artifact_kind: kind,
      ...(kind === "container_image"
        ? { image_uri: form.byocImageUri.trim() }
        : { upload_id: form.byocUploadId ?? "" }),
      ...(kind === "code_zip"
        ? {
            entrypoint: form.byocEntrypoint.trim() || BYOC_DEFAULT_ENTRYPOINT,
            python_version: form.byocPython,
            install_requirements: form.byocInstallReqs,
          }
        : { cn_trace_exporter: form.byocCnTraceExporter }),
      invoke_contract: form.byocRawContract ? "raw" : "launchpad_prompt",
      allowed_models: models,
    },
  };
}

export function buildOrdinarySpec(form: AgentForm, cat: AgentFormCatalogs): AgentSpecInput {
  const { method, maxTokens, maxIterations, timeoutSeconds, protocol, skills } = form;
  return {
    name: form.name,
    method,
    model_id: form.modelId.trim(), // a pasted custom id may carry stray whitespace
    // harness-only inference knob: sent only when set — never for the other methods,
    // whose schema refuses it
    ...(method === "harness" && intOrNull(maxTokens)
      ? { max_tokens: intOrNull(maxTokens) as number }
      : {}),
    // the template is sent only when it is not the default, so a self-built Harness posts
    // a spec without the field
    ...(method === "harness" && form.harnessTemplate !== DEFAULT_HARNESS_TEMPLATE
      ? { harness_template: form.harnessTemplate }
      : {}),
    // loop bounds round-trip as stored (the form starts on the backend defaults)
    ...(intOrNull(maxIterations) ? { max_iterations: intOrNull(maxIterations) as number } : {}),
    ...(intOrNull(timeoutSeconds) ? { timeout_seconds: intOrNull(timeoutSeconds) as number } : {}),
    system_prompt: form.systemPrompt,
    tools:
      method === "harness"
        ? [
            ...form.tools.map((n) => ({ type: "builtin", name: n })),
            ...gatewayToolRefs(form, cat),
            ...mcpToolRefs(form, cat),
            ...a2aToolRefs(form, cat),
          ]
        : // An HTTP zip runtime calls the shared Gateway (and mounted A2A peers) from
          // generated client code; the A2A server template carries neither client.
          method === "zip_runtime" && protocol === "http"
          ? [...gatewayToolRefs(form, cat), ...a2aToolRefs(form, cat), ...authToolRefs(form.authTools)]
          : [],
    memory: {
      short_term: true,
      long_term: form.longTerm,
      ...(form.memoryId ? { memory_id: form.memoryId } : {}),
    },
    ...(method === "zip_runtime"
      ? {
          protocol,
          ...(protocol === "a2a"
            ? {
                a2a_skills: (() => {
                  const rows = form.a2aSkills.filter((s) => s.name.trim());
                  const ids = skillIds(rows);
                  return rows.map((s, i) => ({
                    id: ids[i],
                    name: s.name.trim(),
                    description: s.description.trim(),
                    tags: s.tags.split(",").map((x) => x.trim()).filter(Boolean),
                  }));
                })(),
              }
            : {}),
        }
      : {}),
    // zip_runtime only, and never together with A2A — the backend rejects both.
    ...(method === "zip_runtime" && protocol === "http" && form.toolkits.length
      ? { toolkits: form.toolkits }
      : {}),
    ...(form.selectedKbs.length ? { knowledge_bases: form.selectedKbs.map(cat.kbInfo) } : {}),
    ...((method === "harness" || method === "zip_runtime") && skills.length ? { skills } : {}),
    ...(method === "harness"
      ? { allowed_tools: form.allowedTools, native_tools: form.nativeTools }
      : {}),
    filesystem: { session_storage: form.sessionFs ? { mount_path: form.sessionMount } : null },
    // agent-scoped policies are additive and only sent when chosen
    ...(form.policyIds.length ? { policy_ids: form.policyIds } : {}),
  } as AgentSpecInput;
}

/** The spec a create / re-publish posts for the form. */
export const buildAgentSpec = (form: AgentForm, cat: AgentFormCatalogs): AgentSpecInput =>
  form.method === "byoc" ? buildByocSpec(form) : buildOrdinarySpec(form, cat);

/**
 * Spec fields no form input owns: a converted agent's exported code and its
 * provenance, extra requirements, tool-description overrides.
 * A re-publish replaces the stored spec wholesale (`POST /api/agents/{id}/redeploy`),
 * so without these a converted agent would silently lose its exported code bundle and be
 * rebuilt from the template.
 */
export const REPUBLISH_CARRIED_FIELDS = [
  "code_bundle",
  "conversion_notes",
  // no form input constructs this (AWS_IAM-only build); carried so a legacy
  // stored value round-trips rather than being silently dropped on re-publish
  "inbound_auth",
  "requirements",
  "source_harness",
  "tool_description_overrides",
] as const;

/**
 * Per-tool fields a re-publish carries from the stored tool of the same type and
 * name when the built tool does not state them. The Identity rows always state
 * `auth` (an object, or `null` for "open on purpose"), so this only fills in a
 * tool some other path built — an auth block is never dropped by omission.
 */
export const REPUBLISH_CARRIED_TOOL_FIELDS = ["auth"] as const;

function carryToolFields(
  built: AgentSpecInput["tools"],
  stored: unknown,
): AgentSpecInput["tools"] {
  if (!built || !Array.isArray(stored)) return built;
  const byKey = new Map(
    (stored as StoredTool[]).map((tool) => [`${tool.type}:${tool.name}`, tool as unknown as Record<string, unknown>]),
  );
  return built.map((tool) => {
    const prior = byKey.get(`${tool.type}:${tool.name}`);
    if (!prior) return tool;
    const carried = Object.fromEntries(
      REPUBLISH_CARRIED_TOOL_FIELDS.flatMap((key) =>
        !(key in tool) && prior[key] != null ? [[key, prior[key]]] : [],
      ),
    );
    return { ...tool, ...carried };
  });
}

/** A re-publish of `stored`: the form's spec plus the stored fields it does not own. */
export function republishSpec(built: AgentSpecInput, stored: unknown): AgentSpecInput {
  const source = (stored ?? {}) as Record<string, unknown>;
  const carried = Object.fromEntries(
    REPUBLISH_CARRIED_FIELDS.flatMap((key) => (source[key] != null ? [[key, source[key]]] : [])),
  );
  // short-term memory has no form input (a new agent always gets it); an agent
  // deployed without it must not have memory switched on by an unrelated edit
  const storedShort = (source.memory as { short_term?: unknown } | undefined)?.short_term;
  const memory =
    built.memory && typeof storedShort === "boolean" ? { ...built.memory, short_term: storedShort } : built.memory;
  const tools = carryToolFields(built.tools, source.tools);
  return {
    ...carried,
    ...built,
    ...(memory ? { memory } : {}),
    ...(tools ? { tools } : {}),
  } as AgentSpecInput;
}

/* ── validation ─────────────────────────────────────────────────────────── */

/** Filesystem problems, per input (all false/empty ⇒ valid). Only the managed
 *  session mount exists, for harness / zip_runtime: no method takes a BYO
 *  S3/EFS mount. */
export interface FilesystemIssues {
  sessionMount: boolean;
  /** always empty: no method takes a BYO mount, which is what a row would be about */
  rows: Record<string, { arn: boolean; path: boolean }>;
  duplicatePaths: boolean;
  vpc: boolean;
}

export function filesystemIssues(form: AgentForm): FilesystemIssues {
  return {
    sessionMount: form.sessionFs && !MOUNT_RE.test(form.sessionMount),
    rows: {},
    duplicatePaths: false,
    vpc: false,
  };
}

export const filesystemValid = (form: AgentForm) => {
  if (!FILESYSTEM_METHODS.includes(form.method)) return true;
  const issues = filesystemIssues(form);
  return (
    !issues.sessionMount &&
    Object.keys(issues.rows).length === 0 &&
    !issues.duplicatePaths &&
    !issues.vpc
  );
};

/** A picked gateway must still be attachable; one that left the catalog is only
 *  kept when the loaded spec carried no config for it. */
export const gatewaySelectionsValid = (form: AgentForm, cat: AgentFormCatalogs) =>
  form.selectedGateway.every((name) => {
    const live = cat.gatewayTargets.find((gateway) => gateway.name === name);
    if (live) return live.attachable;
    return cat.storedGatewayConfig[name] == null;
  });

export const ECR_IMAGE_RE = /\.dkr\.ecr\./;

/** BYOC artifact problems (all false ⇒ valid). */
export interface ByocIssues {
  models: boolean;
  imageUri: boolean;
  upload: boolean;
  entrypoint: boolean;
}

export function byocIssues(form: AgentForm): ByocIssues {
  const image = form.byocKind === "container_image";
  return {
    models: !form.byocModels.some((m) => m.trim().length > 0),
    imageUri: image && !ECR_IMAGE_RE.test(form.byocImageUri.trim()),
    upload: !image && form.byocUploadId == null,
    entrypoint: form.byocKind === "code_zip" && !form.byocEntrypoint.trim().endsWith(".py"),
  };
}

export const byocValid = (form: AgentForm) =>
  form.method !== "byoc" || !Object.values(byocIssues(form)).some(Boolean);

/** A workspace Connection as the validation needs it (`GET /api/identity/connections`). */
export interface ConnectionRef {
  name: string;
  kind: ConnectionKind;
  /** "missing" ⇒ an audit row whose provider left the vault — not usable */
  status?: "ready" | "missing";
}

export interface AuthRowIssues {
  name?: "invalid" | "duplicate";
  url?: boolean;
  /** required: byoc / mcp rows need one; missing: not in the workspace catalog;
   *  kind: the name exists as the other kind */
  connection?: "required" | "missing" | "kind";
  mode?: boolean;
  scopes?: boolean;
}

/** Identity-section problems (all empty/false ⇒ valid). */
export interface AuthToolIssues {
  rows: Record<number, AuthRowIssues>;
  /** rows exist on a method/protocol that would not send them */
  unsupported: boolean;
  /** a row names a Connection but the catalog has not loaded (or failed) —
   *  nothing can be verified, so nothing is submitted */
  catalogPending: boolean;
}

const authToolsCarried = (form: Pick<AgentForm, "method" | "protocol">) =>
  form.method === "byoc" || (form.method === "zip_runtime" && form.protocol === "http");

/**
 * The stale-Connection guard: an edited agent whose stored auth names a Connection the
 * workspace no longer has must NOT be re-published with that auth silently
 * dropped — the row stays, flagged, and the form refuses to submit until the
 * member picks a live Connection or removes the tool.
 */
export function authToolIssues(form: AgentForm, connections: ConnectionRef[] | null | undefined): AuthToolIssues {
  const rows: AuthToolIssues["rows"] = {};
  const rowsOf = form.authTools;
  const names = rowsOf.map((row) => row.name.trim());
  const live = (connections ?? []).filter((c) => c.status !== "missing");
  let catalogPending = false;
  rowsOf.forEach((row, i) => {
    const issues: AuthRowIssues = {};
    const name = names[i];
    if (row.type === "rest" ? !REST_TOOL_NAME_RE.test(name) : !name) issues.name = "invalid";
    else if (names.indexOf(name) !== i) issues.name = "duplicate";
    const url = row.url.trim();
    if (form.method !== "byoc" && !/^https?:\/\//.test(url)) issues.url = true;
    if (!row.connection) {
      if (form.method === "byoc" || row.type === "mcp") issues.connection = "required";
    } else if (connections == null) {
      catalogPending = true;
    } else if (!live.some((c) => c.name === row.connection && c.kind === row.kind)) {
      issues.connection = live.some((c) => c.name === row.connection) ? "kind" : "missing";
    }
    if (
      row.connection &&
      (!(SUPPORTED_ACTING_MODES as readonly string[]).includes(row.mode) ||
        (row.mode === "as_user" && row.kind !== "oauth2"))
    )
      issues.mode = true;
    if (row.kind === "oauth2" && splitScopes(row.scopes).some((scope) => scope.length > 256)) issues.scopes = true;
    if (Object.keys(issues).length) rows[i] = issues;
  });
  return { rows, unsupported: rowsOf.length > 0 && !authToolsCarried(form), catalogPending };
}

export const authToolsValid = (form: AgentForm, connections: ConnectionRef[] | null | undefined) => {
  if (form.authTools.length === 0) return true;
  const issues = authToolIssues(form, connections);
  return !issues.unsupported && !issues.catalogPending && Object.keys(issues.rows).length === 0;
};

/** The configure step's gate for launch. `knobIssues`
 *  are the harness knob problems (`knobProblems`), empty for the other methods.
 *  `connections` is the workspace Connection catalog (null while loading). */
export function agentFormValid(
  form: AgentForm,
  cat: AgentFormCatalogs,
  opts: { knobIssues: string[]; byocUploading: boolean; connections?: ConnectionRef[] | null },
): boolean {
  if (!authToolsValid(form, opts.connections)) return false;
  if (form.method === "byoc") {
    return AGENT_NAME_RE.test(form.name) && byocValid(form) && !opts.byocUploading;
  }
  return (
    AGENT_NAME_RE.test(form.name) &&
    form.systemPrompt.trim().length > 0 &&
    // catalog picks are always non-empty; guards a cleared "Custom model ID…" input
    form.modelId.trim().length > 0 &&
    opts.knobIssues.length === 0 &&
    filesystemValid(form) &&
    gatewaySelectionsValid(form, cat)
  );
}

/**
 * Whether the console shows the "redeploy so the Gateway judges the real user" notice
 * (`policy_stale`). The API flag is derived from the last deploy's stamp, which is written
 * only when a runtime is READY — so an agent that is being created (or redeployed) reads
 * stale for the whole deploy, and "redeploy" cannot be acted on while one is running. The
 * flag itself is unchanged (the policy page's apply still lists a deploying agent as skipped).
 */
export function showPolicyStale(agent: { policy_stale?: boolean; status?: string }): boolean {
  return !!agent.policy_stale && agent.status !== "deploying";
}
