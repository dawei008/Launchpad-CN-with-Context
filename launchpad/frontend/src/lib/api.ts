/** Typed client for the Launchpad backend. */

import i18n from "../i18n";
import type { KBSourceBody, KnowledgeBaseDetail, UploadFilesResult } from "./knowledgeBases";
import type {
  EvaluationRunInfo,
  EvaluationRunResultRow,
  EvaluationRunResults,
  EvaluationRunResultsReason,
  EvaluationRunStatus,
  EvaluationScore,
  ExtractionCheck,
  ExtractionCheckSummary,
  InsightTrees,
  LogSource,
  RunRecommendation,
  RunRecommendationInputs,
  RunRecommendationKind,
  RunRecommendationSource,
} from "./evaluation";
import type { ModelProviderKind } from "./models";
import type { PlanNoteDetails } from "./plan-notes";
import { abortError, restartPause } from "./restartRetry";
import type { ManagedVideo, ManagedVideoCatalog, VideoCatalog, VideoContent } from "./videos";
import { WORKSPACE_HEADER } from "./workspace-header";

export interface AnnouncementContent {
  title: string;
  body: string;
  link_url: string | null;
  link_label: string | null;
}

export interface PublicAnnouncement extends AnnouncementContent {
  id: string;
  published_at: string;
}

export interface Announcement {
  id: string;
  content: AnnouncementContent;
  published_content: AnnouncementContent | null;
  status: "draft" | "published";
  has_unpublished_changes: boolean;
  revision: number;
  created_at: string;
  updated_at: string;
  published_at: string | null;
  created_by: string;
  updated_by: string;
}

export interface AnnouncementPage<T> {
  announcements: T[];
  total: number;
}

export interface StageInfo {
  name: string;
  /** `cancelled`: the agent was deleted while the job ran — the stage did not run / was stopped.
   *  `interrupted`: the stage's subprocess was stopped with the backend; the job is still
   *  `running` and resumes from this stage at the next backend start. */
  status: "pending" | "running" | "succeeded" | "skipped" | "failed" | "cancelled" | "interrupted";
  detail: string;
  started_at?: string;
  ended_at?: string;
}

export interface DeploymentInfo {
  id: string;
  agent_id: string;
  job_id: string | null;
  status: "running" | "succeeded" | "failed" | "cancelled";
  stages: StageInfo[];
  started_at: string | null;
  ended_at: string | null;
  /** Additive: the model catalog version this deployment rendered from. */
  catalog_version?: number | null;
}

/** `deployed with catalog v{deployed} · current v{current}`; `changed` = the
 *  agent's own model row differs → Redeploy to apply. */
export interface CatalogHint {
  deployed: number;
  current: number;
  changed: boolean;
}

export interface AgentInfo {
  id: string;
  name: string;
  method: "harness" | "zip_runtime" | "byoc" | "discovered_runtime";
  status: "draft" | "deploying" | "active" | "failed" | "deleted";
  /** Additive: `deploying` because a RE-publish of an agent that was running is under
   *  way (false for a first deploy). Such an agent stays in the Chat picker. */
  redeploying?: boolean;
  arn: string | null;
  resource_id: string | null;
  version: string | null;
  /** `users.id` of the creating account (the creator-or-admin gate on redeploy / delete
   *  checks it); null for the config admin / auth-disabled operator, system presets,
   *  discovered runtimes and rows whose owner had no account. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown. */
  created_by_name?: string | null;
  error: string | null;
  /** An ACTIVE agent whose later re-publish failed keeps serving its live
   * version; the failure is reported here instead of flipping `status` to `failed`.
   * Absent on older servers. A new redeploy clears both. */
  last_deploy_failed?: boolean;
  last_deploy_error?: string | null;
  /** a forced knowledge-base delete stripped a mount this agent's live Runtime
   * still carries as a retrieval tool — re-publish to drop it; the next publish clears both. */
  kb_stale?: boolean;
  last_strip?: { kb_ids: string[]; at: string; by?: string | null } | null;
  spec: Record<string, unknown>;
  /** The A2A registry record the last deploy created/refreshed, when Registry was available. */
  registry_record_id?: string | null;
  /**
   * Server-owned system identity; null for every ordinary agent. Set only by the
   * backend for a platform-managed preset — the console never derives it from
   * `spec` or `owner`, and the protected actions are refused server-side too.
   */
  system?: SystemAgentIdentity | null;
  /** Server verdict for the Runtime canary surface. A server may not send it:
   * optional here, and every reader treats "absent" as ineligible. */
  canary_capability?: {
    eligible: boolean;
    reason: string | null;
    reason_code: string | null;
    /** "harness" ⇒ the canary A/Bs two existing Harness versions */
    kind?: "harness";
  };
  /** Global parity (amendment 9): this agent's next deploy would render a different principal
   *  carrier (the user token) than its live version — redeploy it from the agent page
   *  so the Gateway interceptor decides its tool calls for the real user. */
  policy_stale?: boolean;
  /** Global parity (amendment 9): whether the LIVE version carries the user token (the principal
   *  carrier, `policy_applied.carrier`); null when the agent was never deployed under the rule. */
  policy_carrier?: boolean | null;
  /** Additive: the model catalog version the latest deployment rendered from vs
   *  the published one, and whether THIS agent's model row changed in between — `changed`
   *  is the Redeploy hint; a new unrelated model never raises it. Absent/null until a
   *  deployment carries the pin. */
  catalog_hint?: CatalogHint | null;
  invoke_capability: {
    eligible: boolean;
    reason: string | null;
    reason_code: string | null;
  };
  /** Absent on older servers; native support is always a server-owned verdict. */
  attachment_capability?: AttachmentCapability;
  /** Inbound auth of the LIVE runtime (deploy-time snapshot) — always "iam" in
   * this build. Discovered imports project their scanned authorizer type
   * here too. */
  inbound_auth_mode?: InboundAuthMode;
  inbound_auth_config?: { mode: InboundAuthMode } | null;
  created_at: string | null;
  updated_at: string | null;
  deployment?: DeploymentInfo;
  deployments?: DeploymentInfo[];
  revision?: number;
}

export interface AttachmentCapability {
  images: boolean;
  text: boolean;
  pdf: "native" | "text" | "unsupported";
  reason_code: string | null;
  accept: string[];
  max_files: number;
  max_file_bytes: number;
  max_total_bytes: number;
}

export interface ChatAttachment {
  name: string;
  media_type: string;
  data: string;
}

export interface ChatAttachmentMetadata {
  name: string;
  media_type: string;
  size: number;
  delivery: "native" | "text" | "pdf_text";
}

export interface ChatRequest {
  prompt: string;
  session_id: string | null;
  attachments?: ChatAttachment[];
}

export interface ChatStreamPayload {
  session_id?: string;
  /** `meta` of a console turn: the turn number to reattach with */
  turn?: number;
  /** `meta` of a console turn: the member who sent it (the reattach is theirs) */
  author?: string;
  text?: string;
  name?: string;
  code?: string;
  message?: string;
  attachments?: ChatAttachmentMetadata[];
  /** `tool` / `tool_input` / `tool_result`: the runtime's tool-use id */
  id?: string | null;
  /** `tool_input`: the call's arguments, ≤ 512 chars, never parsed */
  input?: string;
  /** `tool_result`: what came back, ≤ 256 chars (browser: title, final url,
   *  text length — never the page text) */
  summary?: string;
  /** `tool_result`: the runtime's `success` / `error` */
  status?: string;
  /** `done`: nothing renderable was streamed this turn — no text, tool call,
   *  consent ask, policy card or notice (a reasoning-only end_turn); the thread shows a
   *  placeholder instead of nothing */
  empty_turn?: boolean;
  /** `done`: the turn's sender stopped it; what had streamed is the answer */
  stopped?: boolean;
  /** `auth_required` (as_user consent ask) — see AuthRequiredEvent */
  provider?: string;
  tool?: string;
  url?: string;
  scopes?: string[];
  agent_id?: string;
  /** `truncated` event: `true` closes a turn the runtime could not finish
   *  at the model's token limit (the notice text arrived as the last delta); `false`
   *  separates a partial text from the continuation that follows it. */
  truncated?: boolean;
  stop_reason?: string;
  continuations?: number;
  /** `policy_denied`: a Gateway tool call the agent's Cedar bundle denied;
   *  also carries `tool` — see lib/policy-deny.ts. The `error` event with code
   *  `policy.denied` (the invoke gate) carries the same ids under `detail`. */
  tool_use_id?: string;
  reason?: string;
  policy_id?: string | null;
  decision_id?: string | null;
  /** `policy_denied` (additive): the denying policy's name, the engine stage that
   *  denied (`a` / `bt` / `final`; null when unknown) and whether the frame re-emits a
   *  Gateway interceptor denial (`gateway`) or is the runtime guard's own (`runtime`) */
  policy_name?: string | null;
  /** every determining policy the Gateway named, with the names the hub resolved
   *  (`{id: name}`; an unknown id names itself) */
  policy_ids?: string[];
  policy_names?: Record<string, string>;
  /** `policy_denied`: the engine attached to the deciding gateway — the card links its editor */
  engine_id?: string | null;
  stage?: PolicyDenyStage | null;
  source?: "runtime" | "gateway";
  /** `error` envelope detail, e.g. `{policy_ids, decision_id, mode}` for `policy.denied` */
  detail?: unknown;
}

export interface ChatHistoryMessage {
  role: string;
  text: string;
  name: string | null;
  attachments?: ChatAttachmentMetadata[];
  /** additive; `true` on an agent row closed at the model's token limit */
  truncated?: boolean;
  /** additive; `true` on the empty agent row of a turn that rendered nothing */
  empty_turn?: boolean;
  /** additive; `true` on the agent row of a turn its sender stopped */
  stopped?: boolean;
  /** additive, tool rows only — the bounded call summary the runtime streamed */
  tool_input?: string;
  tool_result_summary?: string;
  tool_result_status?: string;
  /** Additive, `policy` rows only — the deny card's facts the live frame carried */
  policy?: ChatHistoryPolicyFacts;
}

/** The engine stage a denial names: `a` (stateless), `bt` (temporal), `final` (the
 *  interceptor's own checks). (`invoke` is not a stage: policies decide tool calls only.) */
export type PolicyDenyStage = "a" | "bt" | "final";

export interface ChatHistoryPolicyFacts {
  engine_id?: string;
  policy_id?: string;
  policy_name?: string;
  stage?: PolicyDenyStage | string;
  source?: "runtime" | "gateway" | string;
  decision_id?: string;
  mode?: string;
}

export interface SystemAgentIdentity {
  managed: true;
  key: string;
  label: string;
  /** the version half of the template release the stored spec pins */
  version: string | null;
  protected_actions: string[];
}



export type SystemPresetStatus =
  | "configuration_required"
  | "not_installed"
  | "deploying"
  | "uninstalling"
  | "active"
  | "failed";

/** The maintenance operation that currently owns a preset row (uninstall job). */
export interface SystemPresetOperation {
  kind: "uninstall";
  job_id: string;
  job_status: "queued" | "running" | "succeeded" | "failed";
  attempt: number;
  error: string | null;
  /** the teardown failed (or its worker died) and another uninstall may retry it */
  retryable: boolean;
}

/** One row of `GET /api/system-agents` — ledger-only, never an AWS read. */
export interface SystemPresetInfo {
  key: string;
  name: string;
  label: string;
  description: string;
  method: "zip_runtime";
  /** the installed release was cut from another template version than this build's */
  update_available: boolean;
  status: SystemPresetStatus;
  /** what the workspace still lacks; `code` is localized, `message` is the fallback */
  requirements: { code: string; message: string }[];
  /** a live ordinary agent holding the reserved name (the preset never adopts it) */
  name_collision: { agent_id: string; agent_name: string; method: string } | null;
  agent_id: string | null;
  agent_status: string | null;
  error: string | null;
  /** An ACTIVE preset whose last repair failed keeps serving; `error` then
   * describes that attempt (absent on older servers) */
  last_deploy_failed?: boolean;
  job_id: string | null;
  deployment_id: string | null;
  deployment_status: string | null;
  /** the live runtime version (null until a deploy reached READY) */
  version?: string | null;
  /** this build's release of the preset's template — what a repair compares the stored
   *  spec against (null when the template cannot be read) */
  release?: SystemPresetRelease | null;
  /** why `release` is null — this build cannot read the preset's template;
   *  install and repair refuse with `409 system_agent.bundle_invalid` carrying the same
   *  message */
  release_error?: string | null;
  /** the release tag the stored spec pins (`<version>-<digest12>`) */
  installed_release?: string | null;
  /** Additive: the model catalog the installed snapshot pins (null before a
   *  pinned deployment) vs the current one — "snapshot states v12, current v14 → Repair". */
  catalog_version?: { installed: number | null; current: number };
  /** Additive: the ledger verdict "installed pin < current catalog stamp" the
   *  server's repair decision and the model-providers banner share — a bodiless install
   *  (`{}`) of such an active preset re-publishes without `force` (absent on older servers) */
  snapshot_behind?: boolean;
  /** the preset's current/last job (install, repair or uninstall); the
   *  log is read through `getSystemPresetJob` (administrator) */
  last_job?: SystemPresetJobSummary | null;
  /** the model the installed spec names: the `agent_default` role as it stood at the last
   *  install / repair; null when not installed */
  model_id: string | null;
  /** the installed model is not what the `agent_default` role resolves to
   *  now — the bodiless repair re-publishes the preset with the new model */
  default_changed?: boolean;
  /** set while an uninstall job owns the row (status `uninstalling`) */
  operation: SystemPresetOperation | null;
  /** server verdicts per operation: administrator + operation-specific readiness */
  can_install: boolean;
  can_repair: boolean;
  can_uninstall: boolean;
  updated_at: string | null;
}

export interface SystemPresetRelease {
  version: string;
  digest: string;
  tag: string;
}

export interface SystemPresetJobSummary {
  id: string;
  type: "deploy_agent" | "uninstall_system_agent" | string;
  status: "queued" | "running" | "succeeded" | "failed";
  error: string | null;
  created_at: string | null;
  updated_at: string | null;
  /** Additive: who asked for a repair — `auto` = the host's auto-repair sweep
   *  (the card reads 自动修复中 while it deploys), `null` = a card / API action (absent on
   *  older servers) */
  trigger?: "auto" | string | null;
  /** why it was re-published, e.g. `auto: catalog snapshot behind v10 < v20` */
  repair_reason?: string | null;
}

/** A Registry record as `GET /api/registry/records[/{id}]` projects it. */
export interface RegistryRecordOut {
  record_id: string;
  name: string;
  description: string;
  type: "A2A" | "MCP" | "AGENT_SKILLS";
  status: string;
  status_reason?: string | null;
  version: string | null;
  descriptors?: Record<string, unknown>;
  created_at: string | null;
  updated_at: string | null;
  /** `users.id` of the registering account (the ownership key — PUT / reimport / DELETE are
   *  creator-or-admin); null for the config admin, the A2A record of an agent with no recorded creator,
   *  gateway imports, platform defaults and rows stored without it (an administrator's). */
  created_by?: string | null;
  /** the registering account's username, display only */
  created_by_name?: string | null;
}

/** One hit of `GET /api/registry/records/search`: how it was found. */
export interface RegistrySearchHit extends RegistryRecordOut {
  /** `keyword`: the record contains the words; `semantic`: it is near the query in meaning */
  match: "keyword" | "semantic";
  /** cosine similarity of a semantic hit; null on a literal one */
  score: number | null;
}

/** `GET /api/registry/records/search`. `mode` is the search that answered: `semantic` while
 *  an embedding model is registered and answers (literal hits first, then the nearest
 *  records), else `keyword` with the `reason`. */
export interface RegistrySearchResult {
  records: RegistrySearchHit[];
  mode: "semantic" | "keyword";
  reason: "no_embedding_model" | "embedding_unavailable" | null;
  keyword_count: number;
  semantic_count: number;
}

/** `GET /api/registry/records/counts` — per-status record counts under the list's own
 *  visibility: the registry status tabs and the sidebar's pending badge.
 *  `total` also counts any status outside the five buckets. */
export interface RegistryCounts {
  pending: number;
  approved: number;
  draft: number;
  rejected: number;
  deprecated: number;
  total: number;
}

/** One managed KB as `GET /api/knowledge-bases` lists it (the members the preset
 *  editor needs; only ACTIVE + MANAGED rows are mountable). */
export interface AttachableKnowledgeBase {
  kb_id: string;
  name: string;
  description?: string;
  status?: string;
  type?: string;
}

/** `GET /api/registry/attachables` — APPROVED registry records an agent can mount. */
export interface AttachableMcpServer {
  name: string;
  description: string;
  url: string;
  /** a Gateway target (token exchange by the platform) vs a remote MCP URL */
  gateway: boolean;
  record_id: string;
  gateway_id: string | null;
  gateway_arn: string | null;
  attachable: boolean;
  attachability_reason: string | null;
  auth_type: "aws_iam" | "none" | "oauth" | null;
}

export interface AttachableSkillRow {
  name: string;
  description: string;
  path: string;
}

/** One APPROVED A2A record (another Launchpad agent) the wizard may mount.
 *  `runtime_arn` is set only when a live agent of this workspace owns the record. */
export interface AttachableAgentRow {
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

export interface RegistryAttachables {
  mcp_servers: AttachableMcpServer[];
  skills: AttachableSkillRow[];
  agents: AttachableAgentRow[];
}

/** Outbound auth of an AgentCore Gateway as the registry import classifies it. */
export type GatewayImportAuth = "aws_iam" | "none" | "oauth" | "unmapped";

/** One target row of `GET /api/registry/import-gateway/preview`. `record_id`/`status`
 *  describe the registry record already holding the target's name: `imported` when it is
 *  this gateway's own record, `held` when another server owns the name (the import will
 *  refuse it). `tools` counts the tools the import would declare; `tool_source` says where
 *  they come from (`live` tools/list, control-plane `schema`, or `none` = unknown). */
export interface GatewayImportTarget {
  target_id: string | null;
  target: string;
  target_status: string | null;
  tools: number;
  tool_source: "live" | "schema" | "none";
  record_id: string | null;
  status: string | null;
  imported: boolean;
  held: boolean;
  /** who holds the name when `held` (else null) — `origin: gateway` when the
   *  holder's server URL is a gateway of this same inventory, `member` for an external MCP
   *  server a member registered. */
  held_by?: GatewayImportHolder | null;
  /** what the target points at, from the inventory already listed — an
   *  MCP-server target's URL, a Lambda target's function ARN, an API Gateway target's
   *  `restApiId/stage`; null for schema-only targets. `endpoint_kind` = the
   *  `targetConfiguration` member (`mcpServer`, `lambda`, `openApiSchema`, …). */
  endpoint?: string | null;
  endpoint_kind?: string | null;
  /** for this gateway's own (imported) record — `member` when it waits in
   *  PENDING_APPROVAL because a member's sync / import only submitted it, else `platform`;
   *  null when there is no such record. */
  origin?: "member" | "platform" | null;
  /** true when the CALLER's import (an administrator's, on the platform gateway)
   *  would approve this DRAFT / PENDING_APPROVAL record. */
  will_approve?: boolean;
}

/** The registry record holding a target's name. */
export interface GatewayImportHolder {
  record_id: string | null;
  name: string | null;
  status: string | null;
  origin: "gateway" | "member";
  gateway_id?: string;
  gateway_name?: string;
}

export interface GatewayImportGateway {
  gateway_id: string;
  name: string;
  gateway_arn: string;
  gateway_url: string | null;
  auth: GatewayImportAuth;
  /** set when the authorizer has no Launchpad-managed credential (oauth / unmapped) */
  auth_warning: string | null;
  /** this workspace's own (bootstrap) gateway — imports are auto-approved by `system` */
  platform: boolean;
  /** the live tools/list failed; tool counts fell back to the control-plane schema */
  live_error: string | null;
  targets: GatewayImportTarget[];
  /** rows the caller's import of every target would approve, and how many of
   *  them a member submitted (0 for a member caller and for non-platform gateways) */
  will_approve?: number;
  member_submissions_to_approve?: number;
}

export interface GatewayImportPreview {
  gateways: GatewayImportGateway[];
}

/** One result item of `POST /api/registry/import-gateway`: created / already imported
 *  (`created: false`) / reconciled (a stuck platform record promoted) / failed (`error`). */
export interface GatewayImportResult {
  name: string;
  target: string;
  target_id: string | null;
  gateway_id: string;
  record_id: string | null;
  created: boolean;
  reconciled: boolean;
  /** only on an import sent with `refresh: true` (the console's dialog does not
   *  send it): whether this existing record was rewritten from its gateway's tool list */
  refreshed?: boolean;
  status: string | null;
  tool_source: "live" | "schema" | "none";
  auth_warning?: string;
  error?: string;
  error_code?: string;
  /** set with `error_code: registry.name_held` */
  held_by?: GatewayImportHolder;
}

export interface GatewayImportResponse {
  gateway_id: string;
  gateway_name: string;
  gateway_arn: string;
  auth: GatewayImportAuth;
  platform: boolean;
  /** true when this import approved the platform's records (an administrator's
   *  import of the platform gateway); a member's import only submits them */
  auto_approved?: boolean;
  live_error: string | null;
  results: GatewayImportResult[];
}

/**
 * `POST /api/system-agents/{key}/install` body. `{}` installs the preset, or repairs an
 * installed one when something moved (a newer release, the agent-default model, the model
 * catalog); `force` re-publishes even when nothing did. Nothing else is accepted: the
 * preset's spec is the platform's (any other member is 422).
 */
export interface SystemPresetInstallInput {
  force?: boolean;
}

export interface SystemPresetInstallResult {
  agent: AgentInfo;
  job_id: string | null;
  deployment_id: string | null;
  created: boolean;
  changed: boolean;
  preset: SystemPresetInfo;
}

/** A console chat turn running server-side, independent of any connection.
 *  `author` is the session's human actor — only they may reattach. */
export interface ChatLiveTurn {
  turn: number;
  /** events published so far — reattach with `from=<seq already seen>` */
  seq: number;
  started_at: string | null;
  /** `finishing` = the agent stream ended; the last rows are being persisted */
  state: "running" | "finishing";
  author: string | null;
}

/** One row of `GET /api/chat/{agent_id}/sessions`. */
export interface ChatSessionInfo {
  session_id: string;
  actor_id: string;
  turns: number;
  last_at: string | null;
  /** Set once the console explicitly ended the runtime session; `null` while live/idle. */
  ended_at: string | null;
  preview: string;
  /** Which entrance opened the session: the Chat console or `POST /v1/agents/{id}/invoke[-stream]`.
   *  Absent on a row that carries no such field: treat as `console`. */
  source?: "console" | "public_api" | string;
  /** the console turn still running server-side, else `null` (additive) */
  live_turn?: ChatLiveTurn | null;
  /** `users.id` of the account (in the console, or through `/v1`) that opened the
   *  session; null for the config admin and rows stored without it. Members list only
   *  their own sessions, administrators every session. */
  created_by?: string | null;
  /** Opener's username at the time (display only); null when unknown. */
  created_by_name?: string | null;
}

/** `POST /api/chat/{agent_id}/sessions/{session_id}/stop` */
export interface ChatSessionStopResult {
  session_id: string;
  ended: boolean;
  /** AWS no longer knew the session (already ended or idle-expired) — still a success. */
  already_ended: boolean;
  ended_at: string | null;
}

/** GET /api/agents/{id}/versions — the AWS-side version + endpoint set of one
 *  Runtime- or Harness-backed agent (read-only, allow-list projected). */
export interface AgentVersionRow {
  version: string | null;
  status: string | null;
  description: string | null;
  last_updated_at: string | null;
}

export interface AgentEndpointRow {
  name: string | null;
  live_version: string | null;
  target_version: string | null;
  status: string | null;
  description: string | null;
  created_at: string | null;
  last_updated_at: string | null;
  failure_reason: string | null;
}

export interface AgentVersionsInfo {
  kind: "runtime";
  resource_id: string;
  versions: AgentVersionRow[];
  endpoints: AgentEndpointRow[];
  /** highest version AWS reports */
  latest_version: string | null;
  /** the version the last Launchpad deploy recorded (Agent.version) */
  ledger_version: string | null;
  /** names among `stable`/`treatment` still present — canary leftovers */
  canary_endpoints: string[];
}

/** deployed = its publish succeeded (it has an AWS version); deploying / failed = its
 *  deployment is still running / failed; not_deployed = neither (e.g. a job lost
 *  before it ran). The version ledger the scorecards read. */
export type SnapshotState = "deployed" | "deploying" | "failed" | "not_deployed";

/** One row of `GET /api/agents/{id}/snapshots` — the spec one publish deployed.
 *  `spec` only on `GET /api/agents/{id}/snapshots/{seq}`. */
export interface SpecSnapshotInfo {
  seq: number;
  agent_id: string;
  /** the AWS version the publish left live; null until (unless) it succeeded */
  aws_version: string | null;
  deployed: boolean;
  state: SnapshotState;
  deployment_id: string | null;
  /** server-written: "baseline", "canary promoted", "recommendation accepted", … */
  note: string | null;
  created_by: string | null;
  created_by_name: string | null;
  created_at: string | null;
  spec?: Record<string, unknown>;
}

export type SpecChangeGroup =
  | "prompt"
  | "model"
  | "tools"
  | "skills"
  | "knowledge_bases"
  | "memory"
  | "guardrail"
  | "other";

/** One field-level difference of `GET /api/agents/{id}/snapshots/diff`. */
export interface SpecChange {
  /** dotted spec path, e.g. `memory.long_term` */
  path: string;
  group: SpecChangeGroup;
  kind: "added" | "removed" | "changed";
  before: unknown;
  after: unknown;
  /** list fields: members gained / lost (both empty on a pure re-order) */
  added?: unknown[];
  removed?: unknown[];
  /** a side of a whole-compared field over 2 KB reads `{length: n}` instead */
  elided?: boolean;
}

/** An omitted side (`from` / `to` null) is the agent's current spec. */
export interface SnapshotDiff {
  from: SpecSnapshotInfo | null;
  to: SpecSnapshotInfo | null;
  changes: SpecChange[];
}
export interface RuntimeCanaryMetric {
  /** evaluator id (CN metrics carry bare ids; an ARN's tail after `/` is the id) */
  evaluatorId?: string;
  label: string;
  polarity?: number;  // +1 = higher mean wins, -1 = lower mean wins
  control: { mean: number | null; sampleSize: number | null };
  variants: {
    name: string;
    mean: number | null;
    sampleSize: number | null;
    pValue?: number | null;
    percentChange?: number | null;
    isSignificant?: boolean;
    /** paired replay (Harness canary): questions scored on both sides and the
     *  per-question outcome from the candidate's side (polarity-aware) */
    pairs?: number;
    meanDiff?: number;
    wins?: number;
    losses?: number;
    ties?: number;
  }[];
  /** true when the comparison is paired question by question */
  paired?: boolean;
}

/** One change of the DEFAULT endpoint a canary rollback saw while it waited (`error`: a read that failed). */
export interface DefaultEndpointSeen {
  seen_at: string;
  status: string | null;
  live_version: string | null;
  target_version: string | null;
  error?: string;
}

/** One replayed question of a paired Harness canary verdict. */
export interface RuntimeCanaryInfo {
  id: string;
  name: string;
  champion_agent_id: string;
  champion_agent_name: string;
  challenger_agent_id: string;
  challenger_agent_name: string;
  status: "running" | "completed" | "rolled_back" | "cleaned";
  stage: string;
  stages: string[];
  running_action: string | null;
  progress: string | null;
  /** Additive: the running line's stable code + params; null for a plain-text
   *  line (absent on a response that carries no such field) — the console words the code, else shows `progress` */
  progress_code?: string | null;
  progress_params?: Record<string, unknown> | null;
  error: string | null;
  created_at: string | null;
  artifacts: {
    agent_meta?: {
      id: string;
      name: string;
      arn: string;
      resource_id: string;
      runtime_name: string;
    };
    edited_spec?: Record<string, unknown>;
    /** the evaluators BOTH arms are scored by (chosen at create); absent on
     *  a row created without the choice, which uses the default pair */
    online_evaluators?: string[];
    /** the one evaluator that decides the verdict; absent ⇒ the aggregate decides */
    primary_evaluator?: string;
    /** the fixed-n design chosen at create; absent on canaries without one */
    design?: CanaryDesign;
    // ``setup`` is persisted as a PARTIAL artifact (the block below) as soon as the
    // stable endpoint is up, so invoke keeps serving v_current during provisioning.
    // Everything after it only exists once the local A/B row is live — treat an
    // absent ab_test_id as "still provisioning", never as a complete setup.
    setup?: {
      /** the literal "invoke-chain": CN routes canary traffic in Launchpad's own invoke chain */
      gateway_id: string;
      // absent on a canary row stored without the version pair
      v_current?: string;
      stable_endpoint?: string;
      runtime_id?: string;
      test_name?: string;
      ab_test_id?: string;
      ramp_stage?: number;
      weights?: Record<string, number>;
      v_candidate?: string;
      // zip behind v_candidate; cleanup deletes it unless it is still live
      candidate_s3_key?: string;
      treatment_endpoint?: string;
      // copied from the top-level choice by setup (the default pair when the row has none)
      online_evaluators?: string[];
      primary_evaluator?: string;
      champion?: {
        target_name: string;
        online_eval_id: string;
      };
      challenger?: {
        target_name: string;
        online_eval_id: string;
      };
    };
    /** the local A/B definition (`ab_test_id` = `local_<id>`) the invoke chain routes on */
    abtest?: {
      ab_test_id: string;
      variants?: Record<string, unknown>[];
      execution_status?: string;
    };
    rounds?: {
      ramp_stage: number;
      weights: Record<string, number>;
      traffic_attempts: {
        sent: number;
        failed: number;
        baseline_n: number;
        /** the primary evaluator's own sample count before this stage's traffic
         *  (rows with a primary); the verdict waits for it to grow */
        primary_baseline_n?: number;
        dataset_id?: string;
        dataset_name?: string;
        completed_at?: string;
        // diagnostic breakdown of the send (e.g. {"200": 47, "429": 3});
        // absent on an attempt recorded without it
        status_counts?: Record<string, number>;
        // the replay job the evaluation worker ran for this attempt
        job_id?: string;
        job_state?: string;
        result_count?: number;
        arms?: Record<string, number>;
        dropped_sessions?: number;
      }[];
      verdict?: {
        verdict: string;
        avg_delta?: number;
        n?: number;
        significant?: boolean;
        baseline_n?: number;
        reason?: string;
        /** Additive: the reason's stable code + params, worded by the console */
        reason_code?: string;
        reason_params?: Record<string, unknown>;
        // scored records per arm (one evaluator score per session) and the
        // per-arm bar a directional verdict needs; absent on a verdict recorded without them
        arms_n?: { control: number; treatment: number };
        min_arm_n?: number;
        /** the evaluator that decided this verdict (absent ⇒ the aggregate
         *  decided); with it `arms_n` / `n` / `significant` are the primary's own */
        primary?: string;
        /** the primary's polarity-oriented delta (positive favours the candidate) */
        primary_delta?: number;
        /** the configured evaluators, and those with no score on both arms */
        evaluators?: string[];
        unscored?: string[];
        /** with a fixed-n design — the design, the planned per-arm n it was decided at,
         *  the primary's p-value, and `frozen` once the one test has run */
        design?: CanaryDesign;
        decided_at_n?: { control: number; treatment: number };
        p_value?: number;
        frozen?: boolean;
        /** every other evaluator, reference only (Holm-adjusted p) */
        secondary?: { evaluator: string; delta: number; p: number | null; p_holm: number | null;
          significant_holm: boolean }[];
        multiple_comparisons?: string;
        multiple_comparisons_k?: number;
        /** the deciding evaluator over the held-out scenarios only — reported, the
         *  verdict decides on all replayed scenarios */
        held_out?: { evaluator: string; arms_n: { control: number; treatment: number };
          delta: number; p: number | null; significant: boolean; note: string };
        metrics: RuntimeCanaryMetric[];
      };
    }[];
    complete?: {
      winner: string;
      ab_test_status: string;
      completed_at: string;
      promoted_version?: string;
      // ramp stage `complete` ran at; < 2 ⇒ a Harness canary completed early from 50/50
      completed_at_stage?: number;
      /** Additive: the verdict promoted on, its significance and whether the
       *  operator override carried it; absent on a canary completed without it */
      verdict?: string | null;
      significant?: boolean | null;
      override?: boolean;
    };
    rollback?: {
      winner: string;
      restored_version?: string;
      // Harness canaries re-publish this (control) version as the restored one
      restored_from_version?: string;
      restored_s3_key?: string;
      ab_test_status?: string;
      rolled_back_at?: string;
      /** what the DEFAULT endpoint was seen doing before production was handed back to it */
      default_endpoint?: DefaultEndpointSeen[];
    };
    /** the same for a rollback whose wait on DEFAULT failed (the canary is still running) */
    default_endpoint_seen?: DefaultEndpointSeen[];
    /** the rollback did not finish; the canary was cleaned up once DEFAULT served a version
     *  that is not the candidate — what DEFAULT said at that moment */
    rollback_abandoned?: {
      at: string;
      restore_version?: string | null;
      default_endpoint?: { status?: string | null; live_version?: string | null; target_version?: string | null };
    };
    cleanup?: { category: string; status: string; detail?: string }[];
  };
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created rows and rows stored without it. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  rows stored without it and resources created outside the console. */
  created_by_name?: string | null;
}

export interface JobEvent {
  ts: string;
  stage: string;
  level: string;
  msg: string;
}

export interface JobInfo {
  id: string;
  type: string;
  status: "queued" | "running" | "succeeded" | "failed";
  error: string | null;
  events: JobEvent[];
  /** job-type specific state (e.g. a conversation clear's step, blocker and result) */
  payload?: Record<string, unknown> | null;
}

export interface ByoMountInput {
  access_point_arn: string;
  mount_path: string;
}

export interface FilesystemInput {
  session_storage: { mount_path: string } | null;
  s3_files: ByoMountInput[];
  efs: ByoMountInput[];
}

export interface VpcNetworkInput {
  subnets: string[];
  security_groups: string[];
}

/**
 * A named, platform-owned bundle of local `@tool` functions the Strands zip
 * template inlines into the generated agent. Mirrors the backend `Toolkit`
 * literal (`backend/app/schemas/agent.py`).
 */
export type Toolkit = "hr_assistant";

export const HARNESS_NATIVE_TOOLS = ["shell", "file_operations"] as const;
export type HarnessNativeTool = (typeof HARNESS_NATIVE_TOOLS)[number];

/** BYOC (bring your own code) artifact reference — mirrors `ByocConfig`. */
export type ByocArtifactKind = "code_zip" | "container_source" | "container_image";
export type ByocPythonVersion = "PYTHON_3_10" | "PYTHON_3_11" | "PYTHON_3_12" | "PYTHON_3_13";

export interface ByocConfigInput {
  artifact_kind: ByocArtifactKind;
  upload_id?: string;
  image_uri?: string;
  entrypoint?: string;
  python_version?: ByocPythonVersion;
  install_requirements?: boolean;
  invoke_contract?: "launchpad_prompt" | "raw";
  /**
   * Every catalog model the code may call through the model gateway (1–20, unique).
   * Entry [0] is the primary (= spec.model_id, injected as env MODEL_ID); the
   * whole list reaches the runtime as env ALLOWED_MODEL_IDS (comma-separated).
   * Omitted ⇒ the backend treats it as [spec.model_id].
   */
  allowed_models?: string[];
  /** in aws-cn the platform adds its trace exporter layer on top of a Node
   *  container agent's image (default true); false opts out */
  cn_trace_exporter?: boolean;
  /** server-stamped at package time (the code_zip launcher; the container layer) */
  telemetry?: {
    instrumented?: boolean;
    reason?: string;
    cn_exporter?: "" | "applied" | "not_aws_cn" | "opted_out" | "not_node" | "unknown_runtime";
    runtime?: "" | "node" | "python";
    member_image?: string;
    layer_image?: string;
  };
  /** server-stamped after upload/deploy; rendered on the detail view only */
  provenance?: {
    sha256?: string;
    size_bytes?: number;
    original_filename?: string;
    uploaded_by?: string;
    uploaded_at?: string;
  };
}

/** GET /api/agents/{id}/trace-status. */
export interface AgentTraceStatus {
  cn_exporter: string;
  member_image: string;
  layer_image: string;
  /** the aws-cn trace exporter layer's start-up line (primary signal) */
  hook: { state: "attached" | "native" | "skipped" | "unavailable" | "not_started"; reason: string; at: string | null } | null;
  /** whether the newest session left spans (secondary signal) */
  traces: { session_id: string; arriving: boolean } | null;
  badge: "ok" | "unavailable" | "not_arriving" | "unknown";
}

/** POST /api/agents/uploads response — staged BYOC zip + detection summary. */
export interface ByocUploadInfo {
  upload_id: string;
  sha256: string;
  size_bytes: number;
  original_filename: string;
  uploaded_by: string;
  uploaded_at: string;
  entries_count: number;
  uncompressed_bytes: number;
  detected: {
    entrypoint_candidates: string[];
    has_requirements: boolean;
    has_dockerfile: boolean;
    agentcore_sdk_detected: boolean;
    /** where the zip would get the ADOT launcher from (the package stage decides
     *  from the built bundle); absent on a manifest staged without the check. */
    telemetry?: {
      adot: "vendored" | "requirements" | "pyproject_only" | "absent" | "node";
      /** a package.json zip is `node`; its ADOT Node version range */
      runtime?: "" | "node" | "python";
      adot_node?: string | null;
      /** whether a container_source deploy adds the aws-cn trace exporter layer */
      cn_exporter?: "will_apply" | "not_applicable";
    };
    /**
     * Upload-time dry resolve of the zip's requirements.txt against the deploy
     * target (linux/aarch64 + the selected Python). `failed` means the deploy's
     * package stage would fail the same way; `skipped` = the check could not
     * run (no requirements.txt, resolver timeout) and says nothing either way.
     * Absent on a manifest staged without the check.
     */
    requirements?: {
      status: "ok" | "failed" | "skipped";
      package_count: number | null;
      error: string | null;
    };
  };
}

export interface AgentSpecInput {
  name: string;
  method: string;
  /** The agent loop of a `harness` agent (`AgentSpec.harness_template`): omitted ⇒ the
   *  self-built Harness; `deepseek` ⇒ DeepSeek Harness. Fixed at creation. */
  harness_template?: "launchpad" | "deepseek";
  model_id?: string;
  /**
   * Harness-only inference knob (`AgentSpec.max_tokens`): the per-model-call output
   * ceiling. Omitted ⇒ the catalog row's default.
   */
  max_tokens?: number;
  system_prompt: string;
  /** agent-loop bounds per invocation (harness `maxIterations` / `timeoutSeconds`);
   * omitted ⇒ the backend defaults (10 / 180) */
  max_iterations?: number;
  timeout_seconds?: number;
  tool_description_overrides?: Record<string, string>;
  tools?: {
    type: string;
    name: string;
    config?: Record<string, unknown>;
    /** tool-level outbound auth; `null` = explicitly open (see `republishSpec`) */
    auth?: ToolAuthInput | null;
  }[];
  /**
   * Platform-owned local tool sets inlined into the generated agent (zip_runtime
   * only). Not a `tools` entry: a toolkit is source, not an external resource.
   */
  toolkits?: Toolkit[];
  skills?: string[];
  /**
   * Harness `allowedTools` expert override. Omitted/null derives the allowlist
   * from attachments, Skills and native_tools. Explicit patterns take precedence,
   * including "*" (all tools) and [] (no tools).
   */
  allowed_tools?: string[] | null;
  /** Harness only. Native execution/file access is opt-in; omitted defaults to []. */
  native_tools?: HarnessNativeTool[];
  // Managed KB references mounted onto the agent (harness method only).
  knowledge_bases?: { kb_id: string; name: string; description: string }[];
  /** agent-scoped policies this agent opts into (≤ 20; validated server-side). */
  policy_ids?: string[];
  /** `memory_id` pins one memory store; omitted ⇒ the workspace's shared default */
  memory?: { short_term: boolean; long_term: boolean; memory_id?: string };
  requirements?: string[];
  env?: Record<string, string>;
  filesystem?: FilesystemInput;
  network?: VpcNetworkInput;
  /** required iff method="byoc" */
  byoc?: ByocConfigInput;
  /** Inbound auth of this agent's Runtime. Omitted ⇒ inherit the workspace
   * default at deploy time; an explicit value pins the agent. */
  inbound_auth?: InboundAuth | null;
}

/** One skill discovered by /api/registry/skills/inspect (zip or git source). */
export interface InspectedSkill {
  index: number;
  name: string;
  description: string;
  version: string;
  files: string[];
  valid: boolean;
  errors: string[];
}

/** Result row from /api/agent-skills/import (attach-without-registering). */
export interface AttachedSkill {
  name: string;
  ok: boolean;
  path?: string;
  description?: string;
  error?: string;
  error_code?: string;
}

export class ApiError extends Error {
  code: string;
  detail: unknown;
  constructor(code: string, message: string, detail: unknown) {
    super(message);
    this.code = code;
    this.detail = detail;
  }
}

export const AUTH_UNAUTHORIZED_EVENT = "launchpad-unauthorized";
/** A request was refused for a role or a permission (`403 auth.forbidden` /
 *  `auth.permission_required`): the page showed something this account may not do any
 *  more — an administrator changed it since the page was loaded. The gate reads the
 *  account again (`AuthGate`), so the navigation and the page follow what it may do now. */
export const AUTH_ACCESS_REFUSED_EVENT = "launchpad-access-refused";
const ACCESS_REFUSED_CODES = new Set(["auth.forbidden", "auth.permission_required"]);
/** The routes the sign-in page itself calls. A 401 from one of them is its answer (a wrong
 *  password, nobody signed in), not a session that ended under an open page. Everything
 *  else under `/api/auth/` — a person's access credentials, pairings — is guarded like
 *  any page's requests. */
const SIGN_IN_ROUTES = new Set(["/api/auth/status", "/api/auth/login", "/api/auth/logout"]);

/**
 * Console copy for a backend error code, when `apiErrors.<code>` exists.
 *
 * The backend message is operator-facing English written for a log; a code the
 * console has copy for gets that copy instead, so the ~90 catch branches that
 * toast `err.message` show a translated string without each one mapping codes.
 * Pages that map codes themselves (`t(`apiErrors.${code}`, err.message)`) keep
 * working — they resolve the same key. A copy may name members of the answer's
 * `detail`, and may have a variant per `detail.status` (`agent.skill_not_approved` says
 * which skill, what state it is in and what to do about that state).
 */
export function localizedMessage(code: string, fallback: string, detail?: unknown): string {
  const key = `apiErrors.${code}`;
  if (!i18n.exists(key)) return fallback;
  const values = copyValues(detail);
  // "no model named and no default chosen" about a model ROLE (`detail.role`): there is
  // nothing to pick where it was refused, so the copy names the role as the Model roles tab does
  const roleLabel = `modelProviders.roles.role.${String(values.role ?? "")}.label`;
  if (code === "model.default_unset" && typeof values.role === "string" && i18n.exists(roleLabel)) {
    return i18n.t("models.roleUnset", { roleLabel: i18n.t(roleLabel) });
  }
  // a code may have one copy per state of the thing it is about (`<code>_<STATUS>`);
  // without that variant i18next falls back to the code's own copy
  const variant = typeof values.status === "string" ? { context: values.status } : {};
  return i18n.t(key, { ...values, ...variant });
}

/** The answer's `detail` as values a copy may name (`{{skill}}`): its text and number
 *  members only — a copy that names none is unchanged. */
function copyValues(detail: unknown): Record<string, string | number> {
  const values: Record<string, string | number> = {};
  if (detail && typeof detail === "object" && !Array.isArray(detail)) {
    for (const [name, value] of Object.entries(detail)) {
      if (typeof value === "string" || typeof value === "number") values[name] = value;
    }
  }
  return values;
}

async function parseResponse<T>(path: string, res: Response): Promise<T> {
  // Cloned before the body is consumed, so a parse failure can still show what
  // the wire actually carried — the error is undiagnosable without it.
  const clone = res.clone();
  // `undefined` marks a parse failure — JSON.parse itself can never yield it.
  const body: unknown = await res.json().catch(() => undefined);
  if (!res.ok) {
    if (res.status === 401 && !SIGN_IN_ROUTES.has(path.split("?", 1)[0])) {
      window.dispatchEvent(new Event(AUTH_UNAUTHORIZED_EVENT));
    }
    const env = (body ?? {}) as { code?: string; message?: string; detail?: unknown };
    const code = env.code ?? `http.${res.status}`;
    if (res.status === 403 && ACCESS_REFUSED_CODES.has(code)) {
      window.dispatchEvent(new Event(AUTH_ACCESS_REFUSED_EVENT));
    }
    throw new ApiError(code, localizedMessage(code, env.message ?? res.statusText, env.detail), env.detail);
  }
  if (body === undefined) {
    // A 200 whose body isn't JSON (backend mid-restart behind the dev proxy,
    // truncated response). Every console endpoint returns a JSON body, so
    // resolving `null` here poisons callers that stored the result as data
    // (e.g. a table's rows) and crashed far from the cause.
    const text = await clone.text().catch(() => "");
    const snippet = text ? JSON.stringify(text.slice(0, 120)) : "<empty body>";
    throw new ApiError(
      "http.invalid_json",
      `invalid JSON response from ${path}: ${snippet}`,
      null,
    );
  }
  return body as T;
}

/** Explicit `X-Workspace` for a request that must target the workspace a surface is
 *  displaying, whatever the shared selection says by the time it is sent (the fetch
 *  wrapper keeps a header the caller set). `undefined` ⇒ no pin. */
function pinnedWorkspace(workspaceId?: string | null): Record<string, string> | undefined {
  return workspaceId ? { [WORKSPACE_HEADER]: workspaceId } : undefined;
}

/** `headers` is narrowed to a plain record so the merge below is exhaustive. */
type RequestInitJson = Omit<RequestInit, "headers"> & { headers?: Record<string, string> };

/** During a deploy the backend is down ~11 s and nginx answers
 *  502 / 503 / 504 with its own HTML page. An idempotent GET / HEAD of the typed client rides
 *  that out: retried with a short backoff for at most this long. Every other method is sent
 *  ONCE — a POST / PUT / DELETE may already have run — and the caller keeps its form. The
 *  failure itself reads `apiErrors.http.50x` / `apiErrors.network`, never the raw status text. */
export const RESTART_RETRY_BUDGET_MS = 20_000;
const RESTART_BACKOFF_MS = [500, 1_000, 2_000, 3_000, 4_000, 5_000];
const GATEWAY_STATUSES = new Set([502, 503, 504]);

/** A gateway answer of the proxy, not of the backend: 502 / 503 / 504 WITHOUT the backend's
 *  JSON error envelope (a backend 503 such as `feature.unavailable` is a real answer). */
async function isRestartAnswer(res: Response): Promise<boolean> {
  if (!GATEWAY_STATUSES.has(res.status)) return false;
  const body: unknown = await res.clone().json().catch(() => undefined);
  return !(body && typeof body === "object" && "code" in body);
}

async function fetchRidingRestart(path: string, init: RequestInit): Promise<Response> {
  const method = (init.method ?? "GET").toUpperCase();
  if (method !== "GET" && method !== "HEAD") return fetch(path, init);
  const deadline = Date.now() + RESTART_RETRY_BUDGET_MS;
  for (let attempt = 0; ; attempt++) {
    if (init.signal?.aborted) throw abortError();
    let res: Response | undefined;
    let failure: unknown;
    try {
      res = await fetch(path, init);
    } catch (err) {
      if (!(err instanceof TypeError)) throw err; // an abort is never retried
      failure = err;
    }
    if (res && !(await isRestartAnswer(res))) return res;
    const wait = RESTART_BACKOFF_MS[Math.min(attempt, RESTART_BACKOFF_MS.length - 1)];
    if (Date.now() + wait > deadline) {
      if (res) return res;
      throw failure;
    }
    await restartPause(wait, init.signal); // abandonable (lib/restartRetry)
  }
}

/**
 * The AbortSignal of the synchronous scope `withSignal` opened. `useLoad` runs its
 * fetcher in one, so every typed-client call the fetcher STARTS (before its first `await`, or
 * a `Promise.all` batch) carries the page's signal: unmounting or re-reading the page aborts
 * the request and its restart-window retries, without each api function taking a parameter.
 * An explicit `init.signal` wins. Read once, synchronously, when `request` is entered.
 */
let scopeSignal: AbortSignal | undefined;

export function withSignal<T>(signal: AbortSignal | undefined, run: () => T): T {
  const outer = scopeSignal;
  scopeSignal = signal;
  try {
    return run();
  } finally {
    scopeSignal = outer;
  }
}

/** A read shared beyond the calling page (a module-level cache): never the page's signal. */
export function detached<T>(run: () => T): T {
  return withSignal(undefined, run);
}

async function request<T>(path: string, init?: RequestInitJson): Promise<T> {
  const signal = init?.signal ?? scopeSignal;
  const res = await fetchRidingRestart(path, {
    ...init,
    ...(signal ? { signal } : {}),
    // Merged, not spread over: an init that carries headers (the workspace-
    // targeted job poll) would otherwise drop the JSON content type.
    headers: { "Content-Type": "application/json", ...init?.headers },
  });
  return parseResponse<T>(path, res);
}

/** A route that answers `204 No Content` on success (the model registry's DELETEs): no body to parse;
 *  every non-2xx answer still goes through the envelope handling. */
async function requestEmpty(path: string, init?: RequestInitJson): Promise<void> {
  const signal = init?.signal ?? scopeSignal;
  const res = await fetchRidingRestart(path, {
    ...init,
    ...(signal ? { signal } : {}),
    headers: { "Content-Type": "application/json", ...init?.headers },
  });
  if (res.status === 204) return;
  await parseResponse<unknown>(path, res);
}

/** multipart POST — the browser sets the boundary Content-Type itself. */
async function requestForm<T>(
  path: string, form: FormData, workspaceId?: string | null,
): Promise<T> {
  const res = await fetch(path, {
    method: "POST", body: form, headers: pinnedWorkspace(workspaceId),
  });
  return parseResponse<T>(path, res);
}

/**
 * GET a console endpoint with the same envelope handling as the typed client,
 * for pages that fetch by path. A non-2xx or non-JSON answer throws an
 * `ApiError` instead of being folded into an empty result.
 */
export function getJson<T>(path: string): Promise<T> {
  return request<T>(path);
}

/** Console copy for a non-2xx `Response` a page fetched itself (same envelope rules). */
export async function responseMessage(res: Response): Promise<string> {
  try {
    await parseResponse<unknown>(res.url, res);
    return res.statusText;
  } catch (err) {
    return errorMessage(err);
  }
}

/**
 * Console copy for a failed load. `ApiError` messages are already localized;
 * a fetch-level `TypeError` means the request never got an HTTP answer
 * (backend down, network) and gets its own copy instead of "Failed to fetch".
 */
export function errorMessage(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  if (err instanceof TypeError) return i18n.t("apiErrors.network");
  return err instanceof Error ? err.message : String(err);
}

/* ── the "generate an evaluation plan" wizard: one generation for one Agent ──
   (backend `app/evaluation/plan`). A source is its creator's and administrators'. */

/** One generated test scenario of a source (reviewed in the plan, never run as is). */
export interface EvalPlanGoldenTest {
  id: string;
  input: string;
  /** what the user said before `input` in the same conversation, in order (absent for a
   *  one-message test): the scenario replays them as the earlier turns of ONE session */
  earlier_messages?: string[];
  /** may be empty: the reviewer fills it in when the right answer is known */
  expected_response?: string;
  expected_tools?: string[];
  forbidden_behavior?: string;
  pass_criteria?: string;
  evaluator?: string;
  /** where the scenario came from: the Agent's configuration, what the person typed, or
   *  one of the conversations they offered */
  source?: "agent_spec" | "requirement" | "seed_session";
  adversarial?: boolean;
}

/** One validation error as a stable code + params. `message` is the
 *  backend's English sentence, verbatim — the console shows it as the expandable detail
 *  and renders known codes in the reader's language (`lib/validation-errors.ts`). */
export interface ValidationErrorDetail {
  code: string;
  params: Record<string, unknown>;
  message: string;
}

export type EvalPlanSourceStatus = "queued" | "generating" | "ready" | "failed";
export type EvalPlanSourceStage = "collect" | "generate" | "validate" | "draft";

export interface EvalPlanSource {
  id: string;
  agent_id: string;
  agent_name: string;
  agent_method: string;
  created_by: string | null;
  created_by_name: string | null;
  requirements: { should_do?: string; must_not?: string; language?: string };
  /** identifiers and turn counts only — never the conversations' text */
  seed_sessions: { session_id: string; turns: number }[];
  revision: number;
  content_hash: string | null;
  status: EvalPlanSourceStatus;
  stage: EvalPlanSourceStage;
  stages: EvalPlanSourceStage[];
  attempts: number;
  max_attempts: number;
  model_id: string | null;
  error: string | null;
  error_code: string | null;
  error_details: ValidationErrorDetail[];
  /** what the platform repaired in the model's answer by itself */
  notes: string[];
  summary: string;
  golden_tests: number;
  evaluator_recommendations: number;
  tool_catalog: { open: boolean; names: number; patterns: number } | null;
  /** only on the list: plan revisions and operations (not cleaned) under the source */
  plans?: number;
  operations?: number;
  created_at: string | null;
  updated_at: string | null;
}

export interface EvalPlanStartBody {
  agent_id: string;
  should_do?: string;
  must_not?: string;
  language?: "zh" | "en";
  session_ids?: string[];
}


/* ── evaluation-assets plan ────────────────────────────────────────────── */

export type EvalPlanStatus = "draft" | "invalid" | "approved" | "superseded";
/** Every plan evaluator is one the evaluation engine runs: an existing id, or a judge /
 *  derived / code record the operation creates in the ledger. Tests no evaluator can
 *  compute are `blocked_golden_tests`, never evaluator entries. */
export type EvalPlanEvaluatorKind = "existing" | "judge" | "derived" | "code";

export interface EvalPlanEvaluator {
  kind: EvalPlanEvaluatorKind;
  key: string;
  title: string;
  golden_test_ids: string[];
  blocking: boolean;
  threshold: number | null;
  /** the metric the gate is stated on, carried from the recommendation */
  metric?: string | null;
  note?: string;
  evaluator_id?: string;
  name?: string;
  level?: string;
  instructions?: string;
  model_id?: string;
  base_evaluator_id?: string;
  rules?: { version: number; checks: Record<string, unknown>[] };
  rating_scale?: { value: number; label: string; definition: string }[];
  lambda_timeout_s?: number;
  draft?: boolean;
}

export interface EvalPlanContent {
  version: number;
  source_revision: number;
  source_content_hash: string;
  dataset: { name: string; locale: string; description: string };
  scenarios: {
    scenario_id: string;
    golden_test_id: string;
    turns: { input: string; expected_response?: string }[];
    expected_trajectory?: string[];
    assertions?: string[];
    note?: string;
    review_required?: boolean;
  }[];
  evaluators: EvalPlanEvaluator[];
  recommendations: {
    index: number;
    text: string;
    mapped_to: string[];
    status: "mapped" | "unresolved" | "declined";
    note?: string;
    /** the gate the recommendation states: absent on a plan drafted without it */
    blocking?: boolean | null;
    threshold?: number | null;
    metric?: string | null;
    intent_source?: "stated" | "parsed" | null;
  }[];
  blocked_golden_tests: { golden_test_id: string; reason: string }[];
  grant_workspace_execution_role: boolean;
  summary?: string;
}

export interface EvalPlanSummary {
  scenarios: number;
  blocked_golden_tests: number;
  evaluators_by_kind: Record<string, number>;
  cloud_evaluators: number;
  lambda_functions: number;
  iam_roles: number;
  role_grants: number;
  unresolved_recommendations: number;
  /** unresolved recommendations that ask for a gate — the plan is invalid while > 0 */
  unresolved_blocking_recommendations?: number;
}

export interface EvalPlan {
  id: string;
  source_id: string;
  source_revision: number;
  source_content_hash: string;
  revision: number;
  /** who wrote the revision: the platform's draft, or an edit */
  origin: "platform" | "member";
  status: EvalPlanStatus;
  content: Partial<EvalPlanContent> & Record<string, unknown>;
  content_hash: string;
  validation_errors: string[];
  /** the same errors, coded */
  validation_error_details?: ValidationErrorDetail[];
  /** the platform-written evaluator / recommendation notes, coded */
  note_details?: PlanNoteDetails;
  summary: EvalPlanSummary | null;
  created_by: string;
  created_at: string | null;
  operation_id: string | null;
}

export type EvalPlanOperationStatus =
  | "queued"
  | "running"
  | "succeeded"
  | "partial"
  | "failed"
  | "cleaning"
  | "cleaned";

export interface EvalPlanResource {
  kind: string;
  key: string;
  plan_key?: string;
  /** The code evaluator that owns this resource chain; absent on an operation recorded without it. */
  code_group?: string;
  name: string;
  status: string;
  definition?: string;
  error?: string | null;
  digest?: string;
  reference_dependent?: boolean;
  attempts?: number;
  result?: Record<string, unknown> | null;
  cleanup?: { at: string; ok: boolean; note: string | null } | null;
  owned?: boolean;
  recovered?: boolean;
  /** Review-required marker of the Lambda first-initialization RevisionId change. */
  review?: { kind: string; observed_revision_id?: string | null;
             observed_last_modified?: string | null; resolved_by?: string } | null;
  /** Append-only reviewed-recovery audit entries (no CloudTrail actor). */
  reviews?: Record<string, unknown>[];
  link?: string;
}

export interface EvalPlanOperation {
  id: string;
  source_id: string;
  plan_id: string;
  plan_revision: number;
  plan_hash: string;
  source_revision: number;
  approved_by: string;
  /** the AWS account the assets were created in — sent to an administrator only (null for
   *  the plan's owner, whose resources then carry names instead of ARNs) */
  account_id: string | null;
  region: string;
  pinned: Record<string, string | null>;
  status: EvalPlanOperationStatus;
  attempts: number;
  max_attempts: number;
  dataset_id: string | null;
  error: string | null;
  resources: EvalPlanResource[];
  created_at: string | null;
  updated_at: string | null;
  running: boolean;
  /** Always false: every operation packages one evaluator per function (`evaluation/plan/assets.py`). */
  requires_new_plan: boolean;
}

export interface EvalPlanState {
  source: EvalPlanSource;
  /** the generated test scenarios of the source (what a blocked one is re-drafted from) */
  golden_tests: EvalPlanGoldenTest[];
  plans: EvalPlan[];
  operations: EvalPlanOperation[];
  disclosure: string;
}

/* ── governance ────────────────────────────────────────────────────────── */

export interface GovernanceAttachability {
  attachable: boolean;
  reason: string | null;
  auth_type: "aws_iam" | "none" | "oauth" | null;
}

export interface GovernanceGatewaySummary {
  id: string;
  arn: string;
  name: string;
  description: string;
  status: string;
  status_reasons: string[];
  protocol_type: string;
  authorizer_type: string;
  url: string | null;
  role_arn: string | null;
  /** Whether the gateway is this environment's (the ledger's word, never a cloud tag). */
  managed: boolean;
  /** `environment`: the one the environment was set up with (always managed);
   *  `adopted`: brought in by an administrator; `null` for one that is not managed. */
  origin?: "environment" | "adopted" | null;
  target_count: number;
  targets: {
    id: string;
    name: string;
    status: string;
    description: string;
  }[];
  attachability: GovernanceAttachability;
  policy_test_available: boolean;
  updated_at: string | null;
}

export type GovernanceTargetSyncBlocker =
  | "not_mcp_server"
  | "static_tool_schema"
  | "pending_auth"
  | "synchronizing"
  | "not_ready";

export type GovernanceTargetProtocol = "mcp" | "http" | "inference" | "unknown";

/**
 * Which `TargetConfiguration` union member the target uses. `variant` is the
 * protocol's own union key (`lambda`, `mcpServer`, `passthrough`, `provider`, …)
 * and `null` when AWS set none the backend could name.
 */
export interface GovernanceTargetKind {
  protocol: GovernanceTargetProtocol;
  variant: string | null;
}

export interface GovernanceGatewayTarget {
  id: string;
  name: string;
  status: string;
  status_reasons: string[];
  description: string;
  kind: GovernanceTargetKind;
  listing_mode: string | null;
  last_synchronized_at: string | null;
  /** Server-derived SynchronizeGatewayTargets eligibility; never re-derive AWS rules here. */
  synchronizable: boolean;
  not_synchronizable_reason: GovernanceTargetSyncBlocker | null;
}

export interface GovernanceGatewayAction {
  name: string;
  target_id: string;
  target_name: string;
  description: string;
  input_schema: Record<string, unknown>;
  verified: boolean;
  source: "control_schema" | "live_tools_list" | "manual";
}

export interface GovernanceGatewayDetail extends GovernanceGatewaySummary {
  authorizer_configuration: Record<string, unknown> | null;
  protocol_configuration: Record<string, unknown> | null;
  targets: GovernanceGatewayTarget[];
  actions: GovernanceGatewayAction[];
  /** Names of `http` / `inference` targets — they carry no tool schema, so `actions` is empty for them by design. */
  actions_uncovered_targets: string[];
  external_tools_list_command?: string | null;
}

/** A gateway of the cloud account that is NOT this environment's: what the account's list
 *  says of it, for an administrator to adopt from. Never present for a member. */
export interface GovernanceUnmanagedGateway {
  id: string;
  name: string;
  description: string;
  status: string | null;
  updated_at: string | null;
  protocol_type: string | null;
  authorizer_type: string | null;
  managed: false;
}

export interface GovernanceGatewayListResponse {
  /** The environment's gateways: its own and the ones an administrator adopted. */
  gateways: GovernanceGatewaySummary[];
  /** The account's other MCP gateways — administrators only; empty for a member. */
  unmanaged_gateways?: GovernanceUnmanagedGateway[];
  account_id?: string | null;
  region?: string;
  cached?: boolean;
  cache_age_seconds?: number | null;
}

interface GovernanceGatewayListOptions {
  workspaceId?: string;
  /** Include live gateway reads from other ready, visible workspace regions in this account. */
  includeWorkspaceRegions?: boolean;
}

async function listGovernanceGateways(
  force = false, options: GovernanceGatewayListOptions = {},
): Promise<GovernanceGatewayListResponse> {
  const path = `/api/governance/gateways${force ? "?refresh=true" : ""}`;
  // Capture the page's cancellation scope before awaiting the first requests.
  const signal = scopeSignal;
  const home = request<GovernanceGatewayListResponse>(path, {
    headers: pinnedWorkspace(options.workspaceId), signal,
  });
  if (!options.includeWorkspaceRegions) return home;
  const [primary, visible] = await Promise.all([
    home, request<WorkspaceListResult>("/api/workspaces", { signal }),
  ]);
  const others = visible.workspaces.filter((w) =>
    w.bootstrap_status === "ready" && w.account_id === primary.account_id
    && w.region !== primary.region && w.id !== options.workspaceId,
  );
  const regions = await Promise.all(others.map((w) =>
    request<GovernanceGatewayListResponse>(path, {
      headers: pinnedWorkspace(w.id), signal,
    }),
  ));
  return {
    ...primary,
    gateways: [...new Map([primary, ...regions].flatMap((r) => r.gateways)
      .map((gateway) => [gateway.arn, gateway])).values()],
  };
}

export interface GovernanceManageResult {
  gateway_id: string;
  managed: boolean;
}

export type GovernanceRatePeriod = "second" | "minute";
export type GovernanceRateMetric = "requests" | "tokens" | "connections";

export interface GovernanceRateConfig {
  rate: number;
  period: GovernanceRatePeriod;
}

/** One `LimitEntry`: dimension values (in the parent's key set) + per-metric rate. */
export interface GovernanceRateLimitEntry {
  dimensions: Record<string, string>;
  requests?: GovernanceRateConfig[];
  tokens?: GovernanceRateConfig[];
  connections?: GovernanceRateConfig[];
}

export interface GovernanceRateLimit {
  id: string;
  gateway_id: string | null;
  description: string;
  /** Immutable after creation; `*` is only allowed in trailing positions. */
  dimension_keys: string[];
  entries: GovernanceRateLimitEntry[];
  status: string; // CREATING | ACTIVE | UPDATING | DELETING
  created_at: string | null;
  updated_at: string | null;
}

export interface GovernanceRateLimitListResponse {
  rate_limits: GovernanceRateLimit[];
}

export interface GovernanceRateLimitCreateRequest {
  dimension_keys: string[];
  entries: GovernanceRateLimitEntry[];
  description?: string | null;
}

export interface GovernanceRateLimitUpdateRequest {
  entries: GovernanceRateLimitEntry[];
  description?: string | null;
}

export interface GovernanceRateLimitDeleteResult {
  deleted: boolean;
  id: string;
  status: string;
}

export interface GovernanceToolInfo {
  name: string;
  source: "gateway" | "builtin";
  target?: string;
  description: string;
  inputSchema: Record<string, unknown>;
  auth: string;
  /** builtin rows only — the deploy methods that render this builtin into their runtime
   *  (read off the method declaration); a method not listed answers 422
   *  `agent.method_unsupported` on create (`agent.builtin_unsupported` is its `detail.legacy_code`) */
  methods?: string[];
}

export interface GovernanceToolCatalog {
  tools: GovernanceToolInfo[];
  gateway_url: string | null;
  /** the name of the gateway the tools were read from (`launchpad-gw-<env>`); null while
   *  the workspace has none */
  gateway_name?: string | null;
}

/* ── policy (Global AgentCore Policy model: engines own policies, engines attach to
 *    gateways; `/api/policy-engines`, `/api/gateways/{id}/policy-engine`) ─────────── */

export type PolicyStatus = "draft" | "active" | "retired";
/** Global's per-policy `enforcementMode` (ACTIVE | LOG_ONLY): a `log_only` policy records
 *  what it would deny and never denies. */
export type PolicyEnforcementMode = "active" | "log_only";
export type PolicyKind = "stateless" | "temporal";
/** A gateway attachment's mode (Global `policyEngineConfiguration.mode`): `LOG_ONLY` records
 *  every deny as would-deny and lets the call through, `ENFORCE` denies. */
export type PolicyAttachmentMode = "LOG_ONLY" | "ENFORCE";
export type PolicyDecisionOutcome = "allow" | "deny" | "would_deny" | "error";
/** `gateway` (the Gateway interceptor) and `simulate` are the sources written; `hub` (an
 *  invoke gate) and `runtime` (a runtime guard) are read from stored rows only. */
export type PolicyDecisionSource = "hub" | "runtime" | "simulate" | "gateway";
export type PolicyDecisionChannel = "chat" | "v1" | "system" | "runtime";
export type PolicyPrincipalKind = "user" | "agent" | "system";
/** Policies decide TOOL CALLS only (Global parity): there is no `invoke` action. */
export type PolicyAction = "call_tool" | "list_tool";
export type PolicyResourceKind = "tool";

/** One gateway an engine is attached to (`GET /api/policy-engines` → `attachments[]`). */
export interface PolicyEngineAttachment {
  gateway_id: string;
  gateway_name?: string | null;
  mode: PolicyAttachmentMode;
  attached_at?: string | null;
}

/** A `policy_engines` row — Global's PolicyEngine resource, many per workspace. */
export interface PolicyEngine {
  id: string;
  name: string;
  description: string | null;
  policy_count: number;
  attachments: PolicyEngineAttachment[];
  has_user_permit?: boolean;
  warnings?: string[];
  status?: "active" | "deleting" | string;
  created_by?: string | null;
  created_by_name?: string | null;
  created_at: string;
  updated_at?: string | null;
}

export interface PolicyEngineListResponse {
  engines: PolicyEngine[];
}

/** `POST /api/policy-engines` — 409 `policy_engine.name_taken`, 422 `policy_engine.invalid_name`. */
export interface PolicyEngineCreateRequest {
  name: string;
  description?: string | null;
}

export interface PolicyEngineUpdateRequest {
  description?: string | null;
}

/** One Cedar parse / schema finding (`ValidationReport.errors[]`). */
export interface PolicyValidationIssue {
  line: number | null;
  col: number | null;
  msg: string;
}

/** `POST /api/policy-engines/{id}/validate` and the `validation` embedded on a version. */
export interface PolicyValidationReport {
  ok: boolean;
  scope?: "launchpad_schema" | "gateway_active_set";
  errors: PolicyValidationIssue[];
  /** shape not pinned — rendered as text whichever form the server picks */
  warnings: (PolicyValidationIssue | string)[];
}

/** A `policy_versions` row; `published_at` null ⇒ a draft. */
export interface PolicyVersion {
  id: string;
  policy_id: string;
  version: number;
  statement: string;
  schema_digest?: string | null;
  validation: PolicyValidationReport | null;
  authored_by: string;
  created_at: string;
  published_at: string | null;
  published_by?: string | null;
  s3_key?: string | null;
  /** the compiled kind of this version (`temporal` when it carries a temporal rule) */
  kind?: PolicyKind;
}

/** `_policy_out` — a `policies` row (owned by ONE engine) plus the statement of its newest
 *  version. */
export interface Policy {
  id: string;
  engine_id: string;
  name: string;
  description: string | null;
  status: PolicyStatus;
  /** Global's `enforcementMode` */
  enforcement_mode: PolicyEnforcementMode;
  active_version: number | null;
  draft_version: number | null;
  created_by: string;
  created_at: string;
  updated_at: string;
  /** the newest version's Cedar (draft when one exists, else the ACTIVE one) */
  statement?: string;
  validation?: PolicyValidationReport | null;
  /** the compiled kind of the live version (else the editable one) */
  kind?: PolicyKind;
}

/** `GET /api/policy-engines/{eid}/policies/{pid}` — `_policy_out` + every version. */
export interface PolicyDetail extends Policy {
  versions: PolicyVersion[];
}

export interface PolicyListResponse {
  policies: Policy[];
}

/** `POST /api/policy-engines/{id}/policies` → 201 draft. */
export interface PolicyCreateRequest {
  name: string;
  statement: string;
  description?: string | null;
  enforcement_mode?: PolicyEnforcementMode;
  /** the editor template the statement was built from (journaled, not interpreted) */
  prefill?: string | null;
}

export interface PolicyUpdateRequest {
  statement: string;
  description?: string | null;
}

/** `POST …/{pid}/publish` — no confirmation fields (as in the Global console). */
export interface PolicyPublishRequest {
  /** defaults to the draft version */
  version?: number;
}

/** One earlier event of the simulated policy session. */
export interface PolicySimulateHistoryEvent {
  tool: string;
  kind: "request" | "response" | "error";
  input: Record<string, unknown>;
  output: Record<string, unknown>;
  /** ISO instant */
  at: string;
}

/** `POST /api/policy-engines/{id}/simulate` — one `call_tool` dry run against the engine's
 *  set, evaluated for the chosen gateway's resource. Nothing is called. */
export interface PolicySimulateRequest {
  gateway_id: string;
  principal: { kind: PolicyPrincipalKind; id: string };
  /** the calling agent of the tool call (Stage A) */
  agent_id?: string | null;
  /** the Gateway tool (`<target>___<tool>`) */
  tool: string;
  input: Record<string, unknown>;
  /** ISO instant of the request (default: now) */
  at?: string | null;
  history: PolicySimulateHistoryEvent[];
}

export type PolicyStageOutcome = "allow" | "deny";

/** One replayed event of a simulation (`result` on request events). */
export interface PolicyEngineTraceEntry {
  tool: string;
  kind: string;
  at_s: number;
  result?: { decision?: string; stage_a?: string; stage_bt?: string; code?: string; message?: string; [key: string]: unknown };
}

/** The engine's answer: Stage A (the agent may), Stage BT (on behalf of the principal), the
 *  final decision, the determining policies (`<policy_id>:v<n>`) and the replayed trace. */
export interface PolicySimulateResult {
  stage_a: PolicyStageOutcome;
  stage_bt: PolicyStageOutcome;
  final: PolicyStageOutcome;
  /** what a log-only policy would have decided (null when none applies) */
  log_only_would?: string | null;
  determining: string[];
  errors: string[];
  trace: PolicyEngineTraceEntry[];
  source_set: string;
  policy_versions: Record<string, number>;
  warnings: string[];
  decision_id?: string | null;
}

/** `_decision_out` — a `policy_decisions` row. */
export interface PolicyDecision {
  id: string;
  request_id: string | null;
  source: PolicyDecisionSource;
  channel: PolicyDecisionChannel;
  principal_kind: PolicyPrincipalKind | string;
  principal_id: string | null;
  principal_label: string | null;
  action: PolicyAction | string;
  resource_kind: PolicyResourceKind | string;
  resource_id: string | null;
  agent_id: string | null;
  session_id: string | null;
  /** the gateway whose interceptor decided (NOT NULL on `gateway` rows) and the engine that
   *  was attached to it at decision time */
  gateway_id?: string | null;
  gateway_name?: string | null;
  engine_id?: string | null;
  /** `gateway` rows only: the engine stage, the policy session, the engine's event sequence
   *  and store epoch, and the tool argument names (never values) */
  stage?: "invoke" | "a" | "bt" | "final" | string | null;
  /** Gateway rows, additive: an ALLOW a log_only policy would have denied — the
   *  interceptor records the note, not a would_deny decision */
  log_only_would?: boolean;
  session_psid?: string | null;
  /** `gateway` rows only (additive): the channel the call's principal token was minted on,
   *  and — for a replay the platform ran as its initiator (`eval` / `canary`) — the job the
   *  turn belonged to; the row's principal is then the person who started that replay */
  token_channel?: string | null;
  replay_job?: string | null;
  event_seq?: number | null;
  store_epoch?: string | null;
  input_keys?: string[];
  /** `gateway` rows only: when the hub ingested the interceptor's line (display
   *  zone) and the lag from the decision time; null for a row stored without it */
  ingested_at?: string | null;
  ingest_lag_ms?: number | null;
  decision: PolicyDecisionOutcome;
  /** the attachment mode the decision was made under (`LOG_ONLY` / `ENFORCE`; a stored row may
   *  carry the workspace modes `log_only` / `enforce` / `off`) */
  mode: PolicyAttachmentMode | string | null;
  policy_ids: string[];
  policy_versions: Record<string, number>;
  bundle_version: number | null;
  reason: string | null;
  latency_ms: number | null;
  created_at: string;
}

/** `GET /api/policy-engines/{id}/decisions` filters. */
export interface PolicyDecisionsQuery {
  gateway_id?: string;
  source?: PolicyDecisionSource | "";
  decision?: PolicyDecisionOutcome | "";
  agent_id?: string;
  principal?: string;
  /** ISO timestamp lower bound */
  since?: string;
  limit?: number;
}

export interface PolicyDecisionsResponse {
  decisions: PolicyDecision[];
  /** The CloudWatch decisions mirror (`/launchpad/policy/decisions[-env]`) — `ready` once the
   *  sink shipped into the group, `missing` when CloudWatch says the group does not exist yet,
   *  `unknown` before the first ship. Optional: the console shows its banner only while the
   *  server sends the field. */
  runtime_channel?: {
    status: "ready" | "missing" | "unknown" | string;
    reason: string | null;
    log_group?: string | null;
  } | null;
}

/** `GET /api/governance/gateways/{gid}/policy-engine` — the gateway's attachment (at most one engine). */
export interface GatewayPolicyEngine {
  attached: boolean;
  engine_id: string | null;
  engine_name: string | null;
  mode: PolicyAttachmentMode | null;
  attached_at?: string | null;
  /** The gateway is governed by ANOTHER environment's hub (its interceptor Lambda is
   *  named) — this console can neither attach, change nor detach (409 `gateway.policy_engine_foreign`) */
  foreign?: boolean;
  foreign_lambda?: string | null;
  /** the gateway's interceptor: attached to this gateway, the Lambda digest, the bundle version */
  interceptor?: {
    attached: boolean;
    lambda_digest?: string | null;
    bundle_version?: number | null;
  } | null;
  /** how a person's COA token travels on this gateway (the single-gateway read only): `sealed`
   *  — inside the principal token, opened by the interceptor — or `carried` — handed to the
   *  runtime while the interceptor is not attached. `needs_attach`: the gateway
   *  has the COA target and no interceptor; `has_target` null = its targets could not be listed */
  data_identity?: {
    target: string | null;
    interceptor_attached: boolean;
    path: "sealed" | "carried";
    has_target?: boolean | null;
    /** a target carries the data service's name and is not it (then `has_target` is false) */
    target_problem?: string | null;
    needs_attach?: boolean;
  } | null;
}

/** `PUT /api/governance/gateways/{gid}/policy-engine` — idempotent; 409 `gateway.policy_engine_busy`,
 *  422 `gateway.policy_engine_mode_invalid`, 422 `gateway.policy_engine_region` (the gateway lives
 *  in another region than the engine). */
export interface GatewayPolicyEngineAttachRequest {
  engine_id: string;
  mode: PolicyAttachmentMode;
}

/** `_change_out` — a `policy_changes` journal row of one engine. */
export interface PolicyChange {
  id: string;
  engine_id?: string | null;
  policy_id: string | null;
  version: number | null;
  operation: string;
  operator: string;
  status: "succeeded" | "failed";
  before: Record<string, unknown> | null;
  requested: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
  error: string | null;
  created_at: string;
}

export interface PolicyChangesResponse {
  changes: PolicyChange[];
}

/** `GET /api/policy-engines/{eid}/entities?gateway_id=` — simulator pickers and editor prefill:
 *  users, agents, the templates and the tools of THAT gateway (every attached
 *  gateway's tools without the filter). */
export interface PolicyEntityUser {
  id: string;
  username: string;
  role: ConsoleRole | string;
}

export interface PolicyEntityAgent {
  id: string;
  name: string;
  method: string;
  system: boolean;
}
/** A Gateway tool the agents' specs declare (ledger-derived). `name` is the tool id
 *  `<target>___<tool>` — or, when `pattern` is true, an fnmatch pattern such as `crm___*` that
 *  the prefill must keep verbatim inside `resource.name like "…"` and never turn into an
 *  entity literal. */
export interface PolicyEntityTool {
  id?: string;
  name: string;
  target: string;
  tool?: string | null;
  pattern?: boolean;
  /** the agents whose specs declare this row */
  agent_ids?: string[];
  source?: "declared" | string;
  gateway_id?: string | null;
  description?: string | null;
}
export interface PolicyEntities {
  users: PolicyEntityUser[];
  agents: PolicyEntityAgent[];
  tools: PolicyEntityTool[];
  /** the server's editor prefill templates (`backend/app/policy/templates/*.cedar`) — the
   *  console builders use them verbatim when present */
  templates?: { name: string; statement: string }[];
}

export interface CodeInterpreterDemoResult {
  stdout: string;
  session_id: string;
  latency_ms: number;
}

export interface BrowserDemoResult {
  url: string;
  title: string;
  session_id: string;
  latency_ms: number;
  live_view_url: string;
  live_view_expires_in: number;
  viewport: {
    width: number;
    height: number;
  };
  browser_identifier: string;
  web_bot_auth: boolean;
  profile_identifier: string | null;
  save_profile: boolean;
}

export interface BrowserDemoBrowserOption {
  identifier: string;
  name: string;
  description: string;
  status: string;
  web_bot_auth: boolean;
}

export interface BrowserDemoProfileOption {
  identifier: string;
  name: string;
  description: string;
  status: string;
  last_saved_at: string | null;
  last_saved_browser_identifier: string | null;
}

export interface BrowserDemoOptions {
  browsers: BrowserDemoBrowserOption[];
  profiles: BrowserDemoProfileOption[];
}

export interface BrowserDemoRequest {
  url: string;
  web_bot_auth: boolean;
  browser_identifier: string | null;
  profile_identifier: string | null;
  save_profile: boolean;
}

/* ── memory (the self-hosted memory console — read-only) ───────────────── */

export interface MemoryStrategy {
  strategy_id: string | null;
  name: string | null;
  description: string | null;
  /** SEMANTIC | USER_PREFERENCE | SUMMARIZATION | CUSTOM */
  type: string | null;
  status: string | null;
  namespaces: string[];
  namespace_templates: string[];
  created_at: string | null;
  updated_at: string | null;
}

export interface MemoryResource {
  id: string;
  arn: string | null;
  name: string | null;
  description: string | null;
  status: string | null;
  failure_reason: string | null;
  event_expiry_days: number | null;
  encryption_key_arn: string | null;
  execution_role_arn: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface MemorySibling {
  id: string | null;
  arn: string | null;
  status: string | null;
  created_at: string | null;
  updated_at: string | null;
  /** true for the singleton this console manages */
  is_platform: boolean;
}

export interface MemoryOverview {
  /** false before `make bootstrap` has provisioned the memory resource */
  configured: boolean;
  memory: MemoryResource | null;
  strategies: MemoryStrategy[];
  actor_count: number;
  /** the count above is one page only; true means there are more actors */
  actor_count_truncated: boolean;
  other_memories: MemorySibling[];
}

/** One row of the memory *resource management* view (`/api/memory/resources`). */
export interface MemoryResourceRow {
  id: string | null;
  arn: string | null;
  /** the name given at creation, or the default store's built-in name */
  name: string | null;
  status: string | null;
  created_at: string | null;
  updated_at: string | null;
  /** the workspace's bootstrap memory — delete-protected default */
  is_default: boolean;
  /** live agents whose spec pins this memory (default users excluded) */
  agents: { id: string; name: string }[];
  /** the workspace manages it (bootstrap, console-created or adopted). Anything
   *  else in the account is detected, not managed: no detail/edit/delete, and no
   *  agent may pin it — an administrator can adopt it. */
  managed: boolean;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created rows and rows stored without it. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  rows stored without it and resources created outside the console. */
  created_by_name?: string | null;
}

export interface MemoryResourceList {
  items: MemoryResourceRow[];
  default_id: string | null;
}

/** One long-term strategy as `GET/PUT /api/memory/resources/{id}` project it. */
export interface MemoryResourceStrategy {
  strategy_id: string | null;
  name: string | null;
  type: string | null;
  status: string | null;
  namespaces: string[];
}

/** Flexible namespace variable key as defined on the resource. */
export interface MemoryResourceNamespaceKey {
  key: string | null;
  allowed_values: string[] | null;
  regex_pattern: string | null;
}

/** Merge strategy v2 knobs of a store — defaults filled by the backend. */
export interface MemoryMergeSettings {
  /** recall recency half-life in days (1–3650, default 90) */
  recall_half_life_days: number;
  /** per-actor cap on active facts before consolidation (10–10000, default 200) */
  max_facts_per_actor: number;
  /** per-actor cap on active preferences (10–10000, default 100) */
  max_preferences_per_actor: number;
  /** soft TTL in days (7–3650); null = keep forever */
  long_term_ttl_days: number | null;
  /** rewrite the rolling actor summary every N extractions (1–100, default 5) */
  actor_summary_interval: number;
}

/** Partial patch of the knobs (`PUT`) or the subset set at create — `null` resets one. */
export type MemoryMergeSettingsInput = { [K in keyof MemoryMergeSettings]?: MemoryMergeSettings[K] | null };

/** Full detail of one memory resource (`GET /api/memory/resources/{id}`; also the
 *  reply of `POST /api/memory/resources` and `PUT /api/memory/resources/{id}`).
 *  No `agents` here — that annotation exists on the list rows only. */
export interface MemoryResourceDetail {
  id: string | null;
  arn: string | null;
  name: string | null;
  description: string | null;
  status: string | null;
  failure_reason: string | null;
  event_expiry_days: number | null;
  execution_role_arn: string | null;
  created_at: string | null;
  updated_at: string | null;
  is_default: boolean;
  strategies: MemoryResourceStrategy[];
  namespace_keys: MemoryResourceNamespaceKey[];
  /** merge strategy v2 knobs (absent from a backend that predates them) */
  merge?: MemoryMergeSettings;
  /** always true — the per-id routes answer 404 `memory.not_managed` otherwise */
  managed: boolean;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created rows and rows stored without it. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  rows stored without it and resources created outside the console. */
  created_by_name?: string | null;
}

/** `PUT /api/memory/resources/{id}` — both optional, at least one required.
 *  Only these two fields are editable from the console: strategies, namespace
 *  keys, execution role, indexed keys and stream delivery are never sent. */
export interface MemoryResourceUpdateInput {
  /** 1–4096 chars — UpdateMemory can replace a description but never clear it */
  description?: string;
  /** 7–365 days */
  event_expiry_days?: number;
  /** partial patch of the merge strategy v2 knobs */
  merge?: MemoryMergeSettingsInput;
}

export interface MemoryResourceCreateInput {
  /** CreateMemory name constraint: `[a-zA-Z][a-zA-Z0-9_]{0,47}` */
  name: string;
  description?: string;
  event_expiry_days?: number;
  /** subset of "semantic" | "user_preference" | "summarization" */
  strategies?: string[];
  /** flexible namespace variables — up to 5 keys per memory resource */
  namespace_keys?: MemoryNamespaceKeyInput[];
  /** merge strategy v2 knobs (omitted = defaults) */
  merge?: MemoryMergeSettingsInput;
}

/** One custom namespace variable key (CreateMemory `namespaceKeys` entry).
 *  Values are supplied at runtime via CreateEvent's
 *  `extractionConfig.namespaceVariables`; both rules apply when both are set. */
export interface MemoryNamespaceKeyInput {
  /** lowercase alphanumeric, starts with a letter, max 32 chars */
  key: string;
  /** up to 10 permitted values: `[a-z0-9][a-z0-9_-]*`, max 64 chars each */
  allowed_values?: string[];
  /** regex the runtime value must match, max 64 chars */
  regex_pattern?: string;
}

/** AgentCore keys memory on actorId alone, so the platform folds the agent in:
 *  `<agent_id>__<human>`. These fields are that id decoded. */
export interface MemoryActor {
  actor_id: string;
  agent_id: string | null;
  agent_name: string | null;
  human_actor: string;
  scoped: boolean;
}

export interface MemorySessionLedger {
  agent_id: string;
  agent_name: string | null;
  human_actor: string;
  turns: number;
  message_count: number;
}

export interface MemorySessionRow {
  session_id: string;
  actor_id: string;
  created_at: string | null;
  /** null for sessions the console never wrote (eval runs, /v1 callers) */
  ledger: MemorySessionLedger | null;
  /** set on a derived per-principal runtime session (`lpp-…`): the console conversation it
   *  is one principal's part of — the id the Chat page knows it by, and the one
   *  `GET /api/memory/events` also answers for */
  conversation_session_id?: string;
}

export interface MemoryEventPayload {
  /** `json` = an AgentCore JSON event payload (`{json: {content}}`), not a turn */
  kind: "conversational" | "blob" | "json";
  /** conversational role; always null for json and blob entries */
  role: string | null;
  /** conversational: the turn text. json: the value serialized as canonical
   *  JSON text (so `null`, `false`, `0` and `""` arrive as `"null"`, `"false"`,
   *  `"0"`, `'""'` — never as a missing payload). blob: null. */
  text: string | null;
  /** Harness message-envelope part kinds (text / toolUse / toolResult …); empty
   *  for plain-text turns. Lets a tool-only turn render as itself. */
  parts: string[];
  blob_bytes: number | null;
}

export interface MemoryEvent {
  event_id: string | null;
  at: string | null;
  branch: { name: string | null; root_event_id: string | null } | null;
  metadata: Record<string, unknown>;
  payload: MemoryEventPayload[];
}

export interface MemoryNamespace {
  strategy_id: string | null;
  strategy_name: string | null;
  strategy_type: string | null;
  template: string;
  namespace: string;
  /** false when a placeholder other than {actorId} remains unresolved in the
   *  middle of the path (trailing ones collapse into a prefix instead) */
  resolvable: boolean;
  /** true when trailing `{sessionId}`-style segments were dropped, so the
   *  namespace addresses every session of the actor (AWS matches by prefix) */
  prefix: boolean;
}

export interface MemoryRecord {
  record_id: string | null;
  /** Human-readable line: prose for SEMANTIC records, the extracted display
   *  field for strategies that store a structured object. */
  text: string;
  /** Parsed payload when the strategy stores JSON (USER_PREFERENCE,
   *  SUMMARIZATION), else null. */
  structured: Record<string, unknown> | null;
  /** The payload exactly as stored — never lost to the display transform. */
  raw_text: string;
  strategy_id: string | null;
  namespaces: string[];
  created_at: string | null;
  /** populated only by semantic retrieval: the v2 recall score
   *  (similarity × recency decay × confidence floor) */
  score: number | null;
  /** raw cosine similarity of a search hit; null on a listing */
  similarity?: number | null;
  metadata: Record<string, unknown>;
  /* op-history fields — optional: a backend without the merge strategy, or a document
   * stored without them, carries none, and such a record reads as active, confidence 1.0 */
  updated_at?: string | null;
  confidence?: number | null;
  superseded_by?: string | null;
  superseded_at?: string | null;
  supersedes?: string[];
  deleted_at?: string | null;
  expired_at?: string | null;
  /** add | update | supersede | delete | consolidate */
  last_op?: string | null;
  /** false when superseded, soft-deleted or expired (listed only with `include_superseded`) */
  active?: boolean;
}

export interface MemoryPage<T> {
  items: T[];
  next_token: string | null;
}

export interface MemoryRecordPage extends MemoryPage<MemoryRecord> {
  namespace: string;
  query?: string;
  /** whether the caller may delete records of the `actor_id` they asked with — an
   *  administrator always, a member their own memory. The page offers the action from it. */
  can_delete?: boolean;
}

export interface MemorySearchInput {
  query: string;
  actor_id?: string | null;
  strategy_id?: string | null;
  namespace?: string | null;
  top_k?: number;
}

/** Drops empty/nullish params so the backend never sees `?x=` (the preview
 *  memory API rejects empty strings inside its filter shape). */
function memoryQuery(params: Record<string, string | number | boolean | null | undefined>) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === "") continue;
    search.set(key, String(value));
  }
  const qs = search.toString();
  return qs ? `?${qs}` : "";
}

/* ── observability ─────────────────────────────────────────────────────── */

export interface ObsCache {
  hit: boolean;
  age_seconds: number;
}

export interface ObsTokens {
  /** the providers' UNCACHED prompt tokens */
  input: number;
  output: number;
  /** prompt-cache reads / writes, reported beside `input` (absent on older backends) */
  cache_read?: number;
  cache_write?: number;
  /** input + output + cache reads + cache writes */
  total: number;
}

export interface ObsDashboard {
  range: string;
  tiles: {
    traces: { total: number; ok: number; error: number };
    sessions: { total: number; agents: number };
    error_rate: number;
    latency: { p50_ms: number; p95_ms: number };
    tokens: ObsTokens;
  };
  series: { bucket: string; traces: number; errors: number; p50_ms: number; p95_ms: number }[];
  tokens_by_model: ({ model: string } & ObsTokens)[];
  top_tools: { tool: string; calls: number; errors: number; success_rate: number | null }[];
  /** Whose rows the figures count — the dashboard is computed from the rows of the caller's
   *  session and trace lists: `member` = what that member may read, `admin` = everything the
   *  administrator's lists hold. `truncated`: a list window (`trace_limit` / `session_limit`
   *  rows) was full, so the figures cover the newest rows only — an administrator is told
   *  when a window is full, a member when their OWN rows fill one (the page states the
   *  windows' sizes to a member always). `system_traces`: health-check traces left out of
   *  every figure. */
  scope: {
    viewer: "member" | "admin";
    trace_limit: number;
    session_limit: number;
    truncated: boolean;
    system_traces: number;
  };
  cache: ObsCache;
}

export interface ObsTraceRow {
  trace_id: string;
  time: string | null;
  root_operation: string;
  service: string | null;
  agent: string;
  session_id: string | null;
  duration_ms: number;
  span_count: number;
  llm_count: number;
  error_count: number;
  status: "ok" | "error";
  model: string | null;
  multi_model: boolean;
  tokens: ObsTokens;
}

export interface ObsTraces {
  range: string;
  traces: ObsTraceRow[];
  count: number;
  limit: number;
  cache: ObsCache;
}

export interface ObsSpan {
  span_id: string | null;
  parent_span_id: string | null;
  name: string;
  category: "llm" | "tool" | "memory" | "gateway" | "http" | "agent" | "other";
  kind: string | null;
  status: string;
  start_offset_ms: number;
  duration_ms: number;
  offset_pct: number;
  width_pct: number;
  model: string | null;
  finish_reason: string | string[] | null;
  tool_name: string | null;
  tokens: { input: number; output: number; cache_read: number; cache_write: number } | null;
}

export interface ObsSpanNode extends ObsSpan {
  depth: number;
  children: ObsSpanNode[];
}

export interface ObsMessageBlock {
  type: "text" | "tool_use" | "tool_result" | "other";
  text?: string;
  name?: string | null;
  input?: string;
  status?: string | null;
}

export interface ObsSpanMessage {
  role: string | null;
  finish_reason?: string;
  blocks: ObsMessageBlock[];
}

export interface ObsSpanMessages {
  input?: ObsSpanMessage[];
  output?: ObsSpanMessage[];
}

export interface ObsTraceDetail {
  trace_id: string;
  range: string;
  meta: {
    root_operation: string | null;
    service: string | null;
    agent: string;
    session_id: string | null;
    /** set when the trace ran in a derived per-principal runtime session (`lpp-…`): the
     *  conversation it belongs to — the id the Chat page and the session list show */
    conversation_session_id?: string | null;
    start: string | null;
    duration_ms: number;
    span_count: number;
    llm_count: number;
    status: "ok" | "error";
    tokens: ObsTokens;
  };
  tree: ObsSpanNode[];
  spans: (ObsSpan & {
    attributes: Record<string, unknown>;
    messages?: ObsSpanMessages | null;
  })[];
  cache: ObsCache;
}

export interface ObsSessionRow {
  session_id: string;
  service: string | null;
  agent: string;
  traces: number;
  llm_calls: number;
  errors: number;
  tokens: ObsTokens;
  first: string | null;
  last: string | null;
  platform: boolean;
}

export interface ObsSessions {
  range: string;
  sessions: ObsSessionRow[];
  count: number;
  limit: number;
  cache: ObsCache;
}

export interface ObsTranscriptTurn {
  role: string;
  text: string;
  at: string;
  /** additive; `true` on an ASSISTANT turn closed at the model's token limit */
  truncated?: boolean;
}

export interface ObsTranscript {
  available: boolean;
  reason?: string;
  detail?: string;
  actor_id?: string;
  agent_id?: string;
  agent_name?: string | null;
  // "experiment"/"external": sessions with no platform ledger row, resolved
  // straight from memory (A/B gateway traffic, /v1 callers, direct invokes)
  source?: "chat" | "eval" | "experiment" | "external";
  origin?: "memory" | "logs";
  run_id?: string | null;
  experiment_id?: string | null;
  experiment_name?: string | null;
  turns?: ObsTranscriptTurn[];
  /** additive; earlier user / agent rows of a long conversation that `turns`
   *  (the newest ones) does not carry */
  omitted?: number;
  long_term_records?: number | null;
}

export interface ObsSessionTranscript {
  session_id: string;
  transcript: ObsTranscript;
}

/** `GET /api/observability/session-previews` — one trajectory-picker row:
 *  the first user input and last agent reply (clipped server-side), or
 *  `available: false` with a `reason` (`not_found` · `read_failed` ·
 *  `not_platform_session` · `memory_unavailable` · `no_turns`). */
export interface ObsSessionPreview {
  session_id: string;
  available: boolean;
  reason: string | null;
  input: string | null;
  output: string | null;
  user_turns: number;
}

export interface ObsSessionDetail {
  session_id: string;
  range: string;
  summary: {
    agent: string | null;
    traces: number;
    llm_calls: number;
    errors: number;
    tokens: ObsTokens;
    first: string | null;
    last: string | null;
  };
  traces: ObsTraceRow[];
  transcript: ObsTranscript;
  /** online evaluation results for this session (additive; absent on older backends) */
  online_scores?: OnlineSessionScores;
  cache: ObsCache;
}

/** SCORE NOW — one evaluator's result from the data-plane `Evaluate` call.
 *  `value`/`label`/`explanation` are null when `error_code` is set: the
 *  evaluator failed on this session and the row is an error row. */
export interface ObsSessionScoreResult {
  evaluator_id: string;
  evaluator_name: string | null;
  evaluator_arn: string | null;
  value: number | null;
  label: string | null;
  explanation: string | null;
  span_context: { sessionId?: string; traceId?: string; spanId?: string } | null;
  token_usage: { input: number | null; output: number | null; total: number | null } | null;
  error_code: string | null;
  error_message: string | null;
}

/** `POST /api/observability/sessions/{id}/evaluate` — synchronous, not
 *  persisted (re-run any time); 409 `observability.session_spans_missing`
 *  while the session's spans have not landed in CloudWatch yet. */
export interface ObsSessionScore {
  session_id: string;
  range: string;
  /** span documents sent to Evaluate (capped server-side) */
  span_count: number;
  results: ObsSessionScoreResult[];
  /** the session's extraction reconciliation against the chat ledger;
   *  null when the data could not be extracted, absent on older backends */
  extraction_check?: ExtractionCheck | null;
  /** Actual runtime sessions scored for a mapped chat; absent for native/older responses. */
  source_session_ids?: string[];
  /** Per-runtime reconciliation; null means no check was produced. */
  extraction_checks?: Record<string, ExtractionCheck | null>;
}

export interface ObsSessionScoreBody {
  /** 1..5 evaluator ids (`Builtin.*`, `ThirdParty.*` or a custom evaluator id) */
  evaluator_ids: string[];
  range?: "1h" | "6h" | "24h" | "7d";
}

/** One judged result record (online evaluation) for a session. */
export interface OnlineSessionScoreRecord {
  time: string | null;
  evaluator_id: string;
  level: string | null;
  score: number | null;
  label: string | null;
  explanation: string | null;
  trace_id: string | null;
}

export interface OnlineSessionScoreConfig {
  config_id: string;
  config_name: string | null;
  owner: OnlineEvalOwner;
  agent: { id: string; name: string } | null;
  records: OnlineSessionScoreRecord[];
}

export interface OnlineSessionScores {
  configs: OnlineSessionScoreConfig[];
  total: number;
  /** the results query failed — traces/transcript are still valid */
  unavailable: boolean;
  /** the workspace has at least one agent-owned online config */
  configs_exist: boolean;
}

/** Which evaluations a count or a mean covers, said by the server that computed it: `own` —
 *  the ones the caller may read (what they started, and what is on an agent they created)
 *  — or `environment`, an administrator's. */
export type EvalScope = "own" | "environment";

/** ONLINE QUALITY · 24h tile — polarity-normalised mean over agent-owned configs. */
export interface OnlineQuality {
  /** the configurations the figure is over; absent on a server older than the rule */
  scope?: EvalScope;
  range: string;
  mean: number | null;
  scores: number;
  sessions: number;
  agents: number;
  configs: number;
  evaluators: { evaluator_id: string; mean: number; count: number; polarity: number }[];
  cached: boolean;
}

function obsQuery(range: string, force: boolean): string {
  return `range=${encodeURIComponent(range)}${force ? "&force=true" : ""}`;
}

function governanceGatewayPath(gatewayId: string): string {
  return `/api/governance/gateways/${encodeURIComponent(gatewayId)}`;
}

function policyEnginePath(engineId: string): string {
  return `/api/policy-engines/${encodeURIComponent(engineId)}`;
}

function enginePolicyPath(engineId: string, policyId: string): string {
  return `${policyEnginePath(engineId)}/policies/${encodeURIComponent(policyId)}`;
}

function gatewayPolicyEnginePath(gatewayId: string): string {
  return `${governanceGatewayPath(gatewayId)}/policy-engine`;
}

/** Service-health rows the console renders: `gateway` / `memory` / `registry` /
 * `observability` (bootstrap) and `evaluation` (usage: `eval_runs > 0`). Runtime
 * is counted client-side from the agent list. `policy` (usage): true iff the
 * self-hosted Cedar engine is registered, the workspace mode is not `off` and ≥ 1 policy
 * is ACTIVE; `service_detail.policy` = "<mode> · <n> active". The row renders only when
 * the `policy` feature is on. */
export type OverviewServiceId = "gateway" | "memory" | "registry" | "evaluation" | "observability" | "policy";

/** `service_detail.evaluation` — structured so the console formats it in the viewer's
 * language (`lib/service-detail.ts`): "15 runs · 85 % pass" / "15 次运行 · 通过率 85 %".
 * `pass_rate` is null while the runs carry no scores; the whole detail is null until the
 * first run completes. */
export interface EvaluationServiceDetail {
  runs: number;
  pass_rate: number | null;
}

export type OverviewServiceDetail = Record<Exclude<OverviewServiceId, "evaluation" | "policy">, string> & {
  evaluation: EvaluationServiceDetail | null;
  /** absent on a server without the policy feature */
  policy?: string | null;
};

export interface OverviewInfo {
  registry_assets: { agents: number; tools: number; skills: number; total: number };
  active_sessions: number;
  /** whose conversations `active_sessions` counts: `own` — the caller's (a member) — or
   * `environment` (an administrator); absent on a server older than the rule */
  sessions_scope?: "own" | "environment";
  eval_pass_rate: number | null;
  eval_runs: number;
  /** the runs the two figures (and the evaluation service row) are over; absent on a server
   *  older than the rule */
  eval_scope?: EvalScope;
  /** `policy` is absent on a server without the feature — readers treat absent as false */
  services: Record<Exclude<OverviewServiceId, "policy">, boolean> & { policy?: boolean };
  service_detail: OverviewServiceDetail;
}

export type ConsoleRole = "admin" | "member";

/* ── AgentCore Identity: Connections, bound Gateway targets, agent identity ── */

export type ConnectionKind = "oauth2" | "api_key";
export type ActingMode = "as_agent" | "as_user" | "obo";

/** `ToolRef.auth` as posted (backend `ToolAuth`). */
export interface ToolAuthInput {
  connection: string;
  kind: ConnectionKind;
  mode?: string;
  scopes?: string[];
  audience?: string;
  api_key?: { in: "header" | "query"; name: string };
}

export interface ConnectionReference {
  type: "agent" | "gateway_target";
  id: string;
  name: string;
}

/** One credential provider in the workspace token vault. Never carries a secret. */
export interface ConnectionInfo {
  name: string;
  kind: ConnectionKind;
  vendor: string;
  arn: string;
  /** OAuth2 only: the redirect URI to register at the identity provider */
  callback_url: string | null;
  client_id: string | null;
  scopes: string[];
  template: string | null;
  description: string | null;
  created_at: string;
  /** `users.id` of the creating account; null for a system / external provider, the
   *  config admin and rows whose username had no account. */
  created_by: string | null;
  /** Creator's username at creation time (display only); null when unknown. */
  created_by_name?: string | null;
  system: boolean;
  source: "system" | "launchpad" | "external";
  status: "ready" | "missing";
  referenced_by: ConnectionReference[];
  /** create/Get echo only: the provider's on-behalf-of token-exchange config */
  obo?: OboConfig | null;
}

/** A CustomOauth2 provider's `onBehalfOfTokenExchangeConfig` (docs/identity.md §8.3). */
export interface OboConfig {
  /** RFC 8693 token-exchange or RFC 7523 jwt-bearer */
  grant_type: "TOKEN_EXCHANGE" | "JWT_AUTHORIZATION_GRANT";
  actor_token_content?: "NONE" | "M2M";
  /** M2M actor token only */
  actor_token_scopes?: string[];
}

export type ConnectionTemplateField =
  | "client_id"
  | "client_secret"
  | "discovery_url"
  | "issuer"
  | "authorization_endpoint"
  | "token_endpoint"
  | "scopes"
  | "api_key";

export interface ConnectionTemplate {
  id: string;
  kind: ConnectionKind;
  vendor: string;
  fields: ConnectionTemplateField[];
  discovery_hint?: string;
}

export interface CreateOauth2ConnectionInput {
  name: string;
  vendor: string;
  template?: string;
  description?: string;
  client_id: string;
  client_secret: string;
  discovery_url?: string;
  authorization_endpoint?: string;
  token_endpoint?: string;
  issuer?: string;
  scopes?: string[];
  /** CustomOauth2 only; refused (422) for IdPs without RFC 8693 / 7523 */
  obo?: OboConfig;
}

export interface CreateApiKeyConnectionInput {
  name: string;
  description?: string;
  api_key: string;
}

export interface IdentityGatewayTarget {
  target_id: string;
  name: string;
  description: string | null;
  status: string;
  status_reasons: string[];
  source: string;
  /** oauth2 | api_key | gateway_iam_role | none | … */
  auth: string;
  connection: string | null;
  mode: ActingMode | null;
  scopes: string[];
  /** create response only: non-blocking hints (e.g. `identity.obo_issuer_mismatch`) */
  warnings?: TargetWarning[];
}

export interface TargetWarning {
  code: string;
  message: string;
  detail: { connection?: string; connection_issuer?: string; gateway_issuer?: string };
}

export interface CreateIdentityGatewayTargetInput {
  name: string;
  description?: string;
  source: "openapi" | "mcp";
  openapi_schema?: string;
  mcp_endpoint?: string;
  connection: string;
  kind: ConnectionKind;
  mode?: ActingMode;
  scopes?: string[];
  api_key?: { location: "HEADER" | "QUERY_PARAMETER"; parameter_name: string; prefix?: string };
}

export interface AgentIdentityDownstream {
  type: "tool" | "gateway" | "gateway_target";
  name: string;
  tool_type: string;
  via: "agent" | "gateway";
  mode: string;
  connection: string | null;
  kind: ConnectionKind;
  scopes: string[];
  /** `n/a`: a Gateway reached over SigV4 as the agent itself — nothing for a Connection to bind. */
  connection_status: "ready" | "missing" | "unbound" | "n/a";
}

export interface AgentIdentityInfo {
  agent_id: string;
  name: string;
  method: string;
  workload_identity: {
    status: "ready" | "none" | "managed" | "not_deployed" | "missing";
    name: string | null;
    arn: string | null;
    allowed_return_urls: string[];
  };
  inbound: AgentInboundInfo;
  downstreams: AgentIdentityDownstream[];
}

/** An agent's inbound auth as read back from AWS (`source: "aws"`), or from the
 * ledger snapshot when the runtime cannot be read. AWS_IAM (SigV4) only in
 * this build — nothing to switch, so there is no pin/capability to report. */
export interface AgentInboundInfo {
  mode: InboundAuthMode;
  source: "aws" | "ledger" | "managed";
  /** the Runtime's HTTPS invocation URL (bearer callers); null before deploy */
  invoke_url: string | null;
}

/* ── inbound auth (how callers authenticate to an agent's Runtime) ─────── */

export type InboundAuthMode = "iam";

/** The only inbound-auth choice this build offers: IAM (SigV4). */
export interface InboundAuth {
  mode: InboundAuthMode;
}

/* ── as_user (3LO): consent completion, my grants, revoke ── */

/** The `auth_required` chat event: the user must consent at the IdP first. */
export interface AuthRequiredEvent {
  provider: string;
  tool: string;
  /** single-use authorization URL — never persisted, never reusable */
  url: string;
  scopes: string[];
  agent_id: string;
}

export type UserGrantStatus = "none" | "pending" | "authorized" | "revoked";

export interface UserGrantInfo {
  connection: string;
  agent_id: string;
  agent_name: string | null;
  tool: string;
  scopes: string[];
  status: Exclude<UserGrantStatus, "none">;
  /** a revocation is in force: the next call restarts consent */
  force_reauth: boolean;
  created_at: string | null;
  updated_at: string | null;
  authorized_at: string | null;
  revoked_at: string | null;
}

export interface UserGrantState {
  connection: string;
  agent_id: string;
  status: UserGrantStatus;
  force_reauth: boolean;
  authorized_at: string | null;
}

export interface CompleteOauthSessionResult {
  completed: boolean;
  provider: string;
  agent_id: string;
  agent_name: string | null;
  tool: string;
}

export interface ConsentPortalInfo {
  id: string;
  name: string;
  status: string;
  status_reason: string | null;
  portal_url: string | null;
  execution_role_arn: string | null;
  connection: string | null;
  scopes: string[];
  audience: string | null;
  callbacks: { idp_callback: string; target_return: string } | null;
}

export interface CreateConsentPortalInput {
  name: string;
  description?: string;
  connection: string;
  scopes?: string[];
  audience?: string;
  execution_role_arn: string;
}

/** Member-grantable capabilities. Off for a new member except `identity.grant`; an
 *  administrator grants them per user (the server's `PERMISSION_DEFAULTS`). */
export type AgentPermission =
  | "agents.deploy"
  | "agents.delete"
  | "agents.convert"
  | "eval.run"
  | "identity.manage"
  | "identity.grant"
  | "memory.manage"
  | "policy.manage";

export const AGENT_PERMISSIONS: AgentPermission[] = [
  "agents.deploy",
  "agents.delete",
  "agents.convert",
  "eval.run",
  "identity.manage",
  "identity.grant",
  "memory.manage",
  // engine and policy writes, publish, retire (a gateway's attachment is ADMIN-only);
  // the Users pages show this chip only when the `policy` feature is on
  "policy.manage",
];

export interface AuthStatus {
  auth_required: boolean;
  authenticated: boolean;
  /** where sign-in through the identity provider starts — the browser NAVIGATES there
   *  (`?next=<path>`), it is not a fetch target; null = no provider is configured and
   *  only the built-in administrator can sign in (with the local form) */
  sso_login_url: string | null;
  /** where somebody WITHOUT an account goes to apply for one: a navigation to the
   *  identity provider's own registration page (login name, password and a contact
   *  address are typed there, never here); null = accounts are not applied for through
   *  this console, or the provider last said that its page is closed */
  apply_url?: string | null;
  /** why the session this browser still carries was ended (`auth.account_disabled`,
   *  `auth.account_expired`, `auth.account_removed`, `auth.session_ended`), for the
   *  sign-in page to say first; null when the browser carries none of this console's */
  session_ended?: string | null;
  username: string | null;
  /** `users.id` of the signed-in account (the ownership key `created_by` holds);
   *  null for the row-less config admin and before authentication */
  user_id: string | null;
  role: ConsoleRole | null;
  email: string | null;
  /** account validity; null = built-in admin / never expires */
  account_expires_at: string | null;
  /** granted agent-management permissions ([] until authenticated) */
  permissions: AgentPermission[];
}

/** `POST /api/auth/login` — the built-in administrator's local sign-in */
export interface AuthLoginResult
  extends Omit<AuthStatus, "authenticated" | "sso_login_url" | "apply_url"> {
  ok: boolean;
  /** session-cookie expiry (epoch seconds) */
  expires_at: number | null;
}

/* ── evaluators (custom evaluator CRUD on `?view=evaluators`) ─────────────── */

/** The three custom-evaluator definitions `POST /api/eval/evaluators` builds:
 *  `judge` = llmAsAJudge (instructions + rating scale + model), `derived` =
 *  a managed base evaluator's prompt on a chosen model, `code` = a Lambda
 *  in the workspace Region (`codeBased.lambdaConfig`). */
export type EvaluatorDefinition = "judge" | "derived" | "code";

/** One row of `GET /api/eval/evaluators`. `definition` is set for custom rows
 *  only (a custom evaluator is a ledger row and `definition` is its column). */
export interface EvaluatorRow {
  id: string;
  name?: string | null;
  level: string;
  status?: string | null;
  source: "builtin" | "custom" | "third_party";
  /** the trajectory matchers; a custom / derived / managed code evaluator whose rubric or rules
   *  read ground truth — the no-ground-truth pickers disable it */
  requires_ground_truth?: boolean;
  /** which fields (`expected_response` · `expected_tool_trajectory` · `assertions`) */
  ground_truth_fields?: string[];
  evaluator_type?: string | null;
  provider?: string | null;
  definition?: EvaluatorDefinition | null;
  /** custom rows: a derived row's base built-in, null otherwise */
  base_evaluator_id?: string | null;
  /** custom rows: the labels of the row's own scale ([] for a derived row) */
  scale_labels?: string[];
  /** custom rows: the scoring definition's version (1 at create, +1 per scoring edit) */
  version?: number | null;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created rows and rows stored without it. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  rows stored without it and resources created outside the console. */
  created_by_name?: string | null;
}

export interface ScalePoint {
  value: number;
  label: string;
  definition: string;
}

/** `GET /api/eval/evaluators/{id}` — the evaluator's ledger row. Fields of
 *  the other definitions are empty/null: a code-based evaluator has no
 *  `instructions`, `rating_scale` or `model_id`; only it carries `lambda_arn`
 *  and `lambda_timeout_s`. */
export interface EvaluatorDetail {
  id: string;
  name: string | null;
  level: string | null;
  description: string | null;
  definition: EvaluatorDefinition;
  instructions: string | null;
  rating_scale: ScalePoint[];
  model_id: string | null;
  base_evaluator_id: string | null;
  lambda_arn: string | null;
  lambda_timeout_s: number | null;
  status: string | null;
  evaluator_type?: string | null;
  provider?: string | null;
  /** a custom row's scoring-definition version (1 at create, +1 only when a scoring
   *  field changes); a built-in answers the library release ("strands-agents-evals 1.5.0") */
  version?: number | string | null;
  definition_hash?: string | null;
  /** the evaluator reads ground truth, and which fields */
  requires_ground_truth?: boolean;
  ground_truth_fields?: string[];
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created rows and rows stored without it. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  rows stored without it and resources created outside the console. */
  created_by_name?: string | null;
}

/** Exactly one definition per body (`instructions` | `base_evaluator_id` |
 *  `lambda_arn`) — anything else is 400 `evaluator.definition_ambiguous`.
 *  `rating_scale` is judge-only; `lambda_timeout_s` (1–300, default 60) is
 *  code-only and the Lambda must be in the workspace Region
 *  (422 `evaluator.lambda_region_mismatch`). */
export interface EvaluatorJudgeBody {
  instructions: string;
  model_id: string;
  level: string;
  description: string;
  rating_scale: ScalePoint[];
}
export interface EvaluatorDerivedBody {
  base_evaluator_id: string;
  model_id: string;
  description: string;
}
export interface EvaluatorCodeBody {
  lambda_arn: string;
  lambda_timeout_s: number;
  level: string;
  description: string;
}
/** `PUT /api/eval/evaluators/{id}` full-replaces the config and must carry
 *  the evaluator's current kind (else 400 `evaluator.definition_mismatch`). */
export type EvaluatorUpdateBody = EvaluatorJudgeBody | EvaluatorDerivedBody | EvaluatorCodeBody;
/** `POST /api/eval/evaluators` → 201 `{evaluator_id, arn, model_fallback}`. */
export type EvaluatorCreateBody = EvaluatorUpdateBody & { name: string };
/** The shape of `model_fallback` in create/update replies. The back end always sends
 *  null: an evaluator is saved on the judge model it was asked for. */
export interface JudgeModelFallback {
  requested: string;
  used: string;
  reason: string;
}

/* ── online evaluation (continuous, sampled scoring of live sessions) ───── */

export type OnlineEvalOwner = "agent" | "experiment" | "external";

/** `scores` = evaluators judge each sampled session; `insights` = sampled
 *  sessions are clustered into recurring failure / intent / summary reports.
 *  Derived server-side (`insights` non-empty → insights); immutable after create. */
export type OnlineEvalMode = "scores" | "insights";
export type OnlineEvalFrequency = "DAILY" | "WEEKLY" | "MONTHLY";
export type OnlineEvalRange = "1h" | "6h" | "24h" | "7d";

export type OnlineEvalFilterOperator =
  | "Equals"
  | "NotEquals"
  | "GreaterThan"
  | "LessThan"
  | "GreaterThanOrEqual"
  | "LessThanOrEqual"
  | "Contains"
  | "NotContains";

/** Exactly one of the value branches is set (else 422 `online_eval.invalid_filter`). */
/** A canary's experiment design (`artifacts.design`) — the primary evaluator is
 *  tested once, when both arms hold `planned_n_per_arm` sessions */
export interface CanaryDesign {
  mde: number;
  sd: number;
  alpha: number;
  power: number;
  planned_n_per_arm: number;
  decision?: Record<string, unknown>;
}

export interface OnlineEvalFilter {
  key: string;
  operator: OnlineEvalFilterOperator;
  value: { stringValue?: string; doubleValue?: number; booleanValue?: boolean };
}

/**
 * One shape for list rows and Get details: both are the config's ledger row,
 * so both carry evaluators and rule, and `detailed` (kept in the shape) is
 * always true.
 */
export interface OnlineEvalConfigRow {
  config_id: string;
  arn: string | null;
  name: string | null;
  description: string;
  owner: OnlineEvalOwner;
  status: string | null;
  execution_status: string | null;
  failure_reason: string | null;
  agent_id: string | null;
  agent_name: string | null;
  matched_agent: { id: string; name: string } | null;
  detailed: boolean;
  mode: OnlineEvalMode;
  evaluators: string[];
  sampling_percentage: number | null;
  session_timeout_minutes: number | null;
  filter_count: number;
  filters: OnlineEvalFilter[];
  data_source: { log_groups: string[]; service_name: string | null };
  insights: string[];
  clustering_frequencies: string[];
  execution_role_arn: string | null;
  results_log_group: string;
  duplicate_enabled: boolean;
  created_at: string | null;
  updated_at: string | null;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created rows and rows stored without it. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  rows stored without it and resources created outside the console. */
  created_by_name?: string | null;
  /** Additive: an experiment-owned config's owning canary / experiment; null
   *  on agent-owned configs (absent on older servers). `terminal` ⇒ its arm may be paused. */
  owner_run?: {
    kind: "canary" | "experiment";
    id: string;
    status: string;
    terminal: boolean;
    created_by: string | null;
    created_by_name: string | null;
  } | null;
}

/** `POST /api/eval/online`. Exactly one kind per mode: `evaluators` for scores,
 *  `insights` (+ `clustering_frequencies`) for insights — mixing → 422
 *  `online_eval.mode_conflict`. Omitting `sampling_percentage` takes the back end's
 *  default (10 for scores, 100 for insights). Exactly one target: `agent_id`, or a
 *  CloudWatch `log_source` (1–10 groups + the agent's `service.name`) — a
 *  log-source config reads back with `agent_id: null`. */
export interface OnlineEvalConfigCreate {
  agent_id?: string;
  log_source?: { service_name: string; log_group_names: string[] };
  mode?: OnlineEvalMode;
  evaluators?: string[];
  insights?: string[];
  clustering_frequencies?: OnlineEvalFrequency[];
  sampling_percentage?: number;
  session_timeout_minutes: number;
  filters: OnlineEvalFilter[];
  description?: string | null;
  enable_on_create: boolean;
}

/** `PATCH /api/eval/online/{id}` — only changed fields travel; the rule is
 *  merged server-side. `insights` / `clustering_frequencies` are complete
 *  lists (insights mode only), `evaluators` is scores mode only. */
export interface OnlineEvalConfigPatch {
  description?: string;
  evaluators?: string[];
  insights?: string[];
  clustering_frequencies?: OnlineEvalFrequency[];
  sampling_percentage?: number;
  session_timeout_minutes?: number;
  filters?: OnlineEvalFilter[];
}

export interface OnlineEvalResultsEvaluator {
  evaluator_id: string;
  level: string | null;
  mean: number | null;
  count: number;
  sessions: number;
  labels: Record<string, number>;
}

export interface OnlineEvalResultsPoint {
  bucket: string;
  mean: number | null;
  count: number;
}

export interface OnlineEvalResultsRecord {
  time: string | null;
  session_id: string | null;
  trace_id: string | null;
  /** the call a TOOL_CALL row judged, and the turn's extraction reconciliation */
  span_id?: string | null;
  tool_name?: string | null;
  /** the judged turn's / session's tool calls `[{name, count}]`; null on a row stored without them */
  tool_calls?: { name: string; count: number }[] | null;
  extraction_status?: "ok" | "mismatch" | "unverifiable" | null;
  evaluator_id: string | null;
  level: string | null;
  score: number | null;
  label: string | null;
  /** null when `withheld` (another member's conversation: the score stays) */
  explanation: string | null;
  error: string | null;
  withheld?: "other_members_conversation" | null;
}

export interface OnlineEvalResults {
  range: string;
  log_group: string;
  evaluators: OnlineEvalResultsEvaluator[];
  series: Record<string, OnlineEvalResultsPoint[]>;
  recent: OnlineEvalResultsRecord[];
  errors: { count: number; first_message: string | null };
  /** extraction reconciliation summary of the sessions scored in the window;
   *  null when none was checked, absent on older backends */
  extraction_check?: ExtractionCheckSummary | null;
}

/** Session counters of one report (a batch evaluation). `total` is null until
 *  the batch exists. */
export interface OnlineEvalReportSessions {
  completed: number;
  failed: number;
  in_progress: number;
  total: number | null;
}

/**
 * One insights report of an online config. Every report is an on-demand run
 * started from the console, so `origin` is always `console` (the run is also
 * visible on the Runs page as an `online:<configId>` insights run).
 * `status` is the uppercased run status (e.g. "QUEUED"); `batch_id` is the
 * run's job id on the evaluation worker, null while the run has none.
 */
export interface OnlineEvalReportRow {
  batch_id: string | null;
  name: string | null;
  status: string | null;
  run_status: string | null;
  created_at: string | null;
  updated_at: string | null;
  insights: string[];
  sessions: OnlineEvalReportSessions;
  origin: "console" | "aws_scheduled";
  run_id: string | null;
  error: string | null;
}

export interface OnlineEvalReports {
  config_id: string;
  mode: OnlineEvalMode;
  /** newest first */
  reports: OnlineEvalReportRow[];
  /** kept in the shape; the back end never sends it (every report is a run of
   *  this config in the ledger) */
  unattributed?: OnlineEvalReportRow[];
  /** kept in the shape, always false: the list is the ledger, nothing remote is read */
  aws_unavailable?: boolean;
}

export interface OnlineEvalReportDetail {
  batch_id: string;
  name: string | null;
  status: string | null;
  created_at: string | null;
  updated_at: string | null;
  time_range: { startTime?: string | null; endTime?: string | null } | null;
  sessions: OnlineEvalReportSessions;
  /** same trees the Runs page renders for a batch insights run */
  insights: InsightTrees;
  error_details: string[];
}

export interface OnlineEvalRunReportAck {
  run_id: string;
  status: string;
  queue_position: number | null;
  range: OnlineEvalRange;
  config_id: string;
}

/* ── workspaces (the environment a request targets) ────────────────────── */

export type WorkspaceBootstrapStatus = "registered" | "bootstrapping" | "ready" | "failed";

/**
 * Who sees a workspace's member-created resources. `shared` (the default):
 * everyone sees everything. `isolated`: a member sees only what they created,
 * plus resources created by an admin or with no recorded creator; admins see all.
 */
export type ResourceVisibility = "shared" | "isolated";

export interface Workspace {
  id: string;
  name: string;
  account_id: string;
  region: string;
  /** reached through an assumed role in another account */
  cross_account: boolean;
  /** the assumed role, for admins only — absent from a member's list */
  role_arn?: string | null;
  bootstrap_status: WorkspaceBootstrapStatus;
  /** the hub's own environment: cannot be deleted or bootstrapped from here */
  is_default: boolean;
  /** absent on an older backend — read as `shared` */
  resource_visibility?: ResourceVisibility;
  created_at: string | null;
  updated_at: string | null;
}

export interface WorkspaceListResult {
  workspaces: Workspace[];
  /** true when the caller is an admin, i.e. the list is every workspace */
  all_workspaces: boolean;
}

export interface WorkspaceGrantUser {
  id: string;
  username: string;
  email: string;
  role: ConsoleRole;
  /** derived account state, as on the Users page */
  status: UserState;
  /** whether this account holds the workspace being listed */
  granted: boolean;
}

export type WorkspaceGrantFilter = "all" | "granted" | "ungranted";

/**
 * One page of the member accounts a workspace can be granted to.
 *
 * Admins are deliberately absent: they reach every workspace by role, so a row
 * offering to revoke would be a lie. `total` follows the search and filter (it
 * drives the pager); `granted_total` is a property of the workspace and does
 * not, so it stays put while the operator types.
 */
export interface WorkspaceGrants {
  workspace_id: string;
  users: WorkspaceGrantUser[];
  total: number;
  granted_total: number;
  limit: number;
  offset: number;
}

/** What a batch grant/revoke actually changed. */
export interface WorkspaceGrantsResult {
  workspace_id: string;
  added: number;
  removed: number;
  granted_total: number;
}

/** `full` provisions the environment; `validate-only` runs the `validate-access`
 * stage alone and hands the row back in the status it had. */
export type WorkspaceBootstrapMode = "full" | "validate-only";

export interface WorkspaceBootstrapAck {
  job_id: string;
  workspace_id: string;
  bootstrap_status: WorkspaceBootstrapStatus;
  mode: WorkspaceBootstrapMode;
  stages: StageInfo[];
}

/** The bootstrap job's per-stage records live on its payload, not on a
 * Deployment row (there is no agent involved). */
export interface WorkspaceBootstrapJob extends JobInfo {
  payload?: { workspace_id?: string; stages?: StageInfo[]; mode?: WorkspaceBootstrapMode } | null;
}

/**
 * The verdict of an access probe on a cross-account pair.
 *
 * `ok: false` arrives as a 200 — a refused AssumeRole is the answer to the
 * question, not a failure of the request — so the diagnostic renders inline
 * instead of as a thrown error.
 */
export interface WorkspacePreflightResult {
  ok: boolean;
  /** the account the assumed role actually reached, when ok */
  caller_account: string | null;
  /** operator-actionable text when the role could not be assumed */
  diagnostic: string | null;
}

/**
 * What a purge removed, or — with `dry_run` — would remove.
 *
 * `rows` is keyed by ledger table; `resource_keys` names the resource kinds a
 * failed bootstrap had already provisioned in AWS, which a purge does NOT
 * delete. Values are never disclosed, only which kinds exist.
 */
export interface WorkspacePurgeResult {
  purged: boolean;
  dry_run: boolean;
  workspace_id: string;
  rows: Record<string, number>;
  resource_keys: string[];
}

/* ── console accounts (admin user management) ──────────────────────────── */

export type UserState = "pending" | "active" | "expired" | "disabled";
export type UserStatusFilter = "all" | UserState;

export interface ConsoleUser {
  id: string;
  username: string;
  email: string;
  role: ConsoleRole;
  /** "idp_group": an administrator because of the account's group at the identity
   *  provider — the provider decides the role at every sign-in, so the console cannot
   *  change this account's role or validity (409 `users.role_from_provider`); null: the
   *  role was given in the console (or the account is a member) */
  role_source?: "idp_group" | null;
  status: "pending" | "active" | "disabled";
  state: UserState;
  expires_at: string | null;
  days_remaining: number | null;
  created_at: string;
  last_login_at: string | null;
  login_count: number;
  /** effective agent-management permission map (admins: all true) */
  permissions: Record<AgentPermission, boolean>;
  /** granted workspace ids; empty for an admin, who reaches every workspace */
  workspaces: string[];
}

export interface UserListResult {
  items: ConsoleUser[];
  total: number;
  limit: number;
  offset: number;
}

export interface UserStats {
  total: number;
  pending: number;
  active: number;
  expired: number;
  disabled: number;
  expiring_soon: number;
  registered_last_7d: number;
  active_last_7d: number;
  registrations: { date: string; count: number }[];
  top_domains: { domain: string; count: number }[];
  valid_days: number;
  /** whether deleting an account in Users deletes it at the identity provider as well;
   *  false: only the console account goes and the person can sign in again */
  deletes_identity?: boolean;
}

export interface UserPatchBody {
  /** "active" on a pending account approves it and starts its validity window */
  status?: "pending" | "active" | "disabled";
  role?: ConsoleRole;
  extend_days?: number;
  /** ISO timestamp, or null for "never expires" */
  expires_at?: string | null;
  /** partial map; an unsent key keeps its stored choice, null resets all to the defaults */
  permissions?: Partial<Record<AgentPermission, boolean>> | null;
  /** full replacement of the account's workspace grants */
  workspaces?: string[];
  /** the approval shape: `{status: "active", workspace_ids}`
   *  grants the environments in the same call — the same full replacement as `workspaces`
   *  (sending both is 422) */
  workspace_ids?: string[];
}

/** Somebody's application for an account: an account at the identity provider that may
 *  not sign in until an administrator approves it. Everything the applicant typed is
 *  text from the Internet — render it as text. */
export interface AccountApplication {
  /** the account's id at the identity provider */
  id: string;
  username: string;
  /** what the applicant typed as their address: a contact detail, not verified, and
   *  never the account's e-mail */
  contact_email: string;
  applied_at: string | null;
  /** the address the application came from; null when the provider no longer knows */
  source: string | null;
  /** false: the login name is reserved or outside the rule — it can only be rejected */
  approvable: boolean;
  problem: string | null;
}

export interface AccountApplicationList {
  /** one page, by login name */
  items: AccountApplication[];
  /** how many wait in all (with `q`: how many of those match) */
  total: number;
  offset: number;
  limit: number;
  /** groups at the identity provider an approval may add the account to */
  groups: string[];
  registration: { open: boolean; reason: string | null };
  /** Login names of accounts at the provider that cannot sign in and are **not**
   *  applications (an approval that stopped half-way, an account whose mark went missing):
   *  nothing in the console can act on them, an operator has to. At most 20 are named;
   *  `unclassified_total` is how many there are (the provider counts some it cannot name).
   *  Absent on an older server. */
  unclassified?: string[];
  unclassified_total?: number;
}

/** An application as a page listed it: rejecting several names each by id and login name. */
export interface NamedApplication {
  id: string;
  username: string;
}

/** `POST /api/users/applications/reject`: what became of each named application. `refused`:
 *  the provider kept it (it signed in before, it is not an application any more, …). */
export interface ApplicationRejections {
  rejected: NamedApplication[];
  not_found: NamedApplication[];
  refused: (NamedApplication & { why: string })[];
}

/** What an administrator decides when approving an application (`POST
 *  /api/users/applications/{id}/approve`): the approval choices of a pending account
 *  plus the provider's groups to join. */
export interface AccountApprovalBody {
  groups?: string[];
  workspace_ids?: string[];
  extend_days?: number;
  permissions?: Partial<Record<AgentPermission, boolean>>;
}

/** One recommendation generator (`GET /api/eval/recommendation-providers`). */
export interface RecommendProviderInfo {
  id: string;
  label: string;
  /** Needs a pinned evaluation run (scored evidence) — the rolling window has none. */
  requires_source: boolean;
  supports: string[];
  /** The catalog's enabled chat models; empty while no chat model is registered.
   *  `available` (CN additive): the model's provider is configured — a `false`
   *  row is rendered disabled; absent on an older server = available. */
  models: { model_id: string; label: string; available?: boolean }[];
  default_model_id: string | null;
  /** `false` when the workspace switched the provider off (`harness_optimizer` by
   *  default) — the pickers list enabled providers only (`enabledProviders`); the
   *  backend refuses a disabled one with 422. Absent on older servers = enabled. */
  enabled?: boolean;
  /** Additive: the provider optimises toward ONE target evaluator — the form
   *  shows the evaluator picker for it only; absent on older servers */
  target_evaluator?: boolean;
}

/** GET /api/registry/records/{id}/live-agent-card — the card the runtime serves
 *  now (GetAgentCard) vs. the card stored on the record. A data-plane read;
 *  the backend resolves record → ledger agent → ARN, never the browser. */
export interface LiveAgentCard {
  agent_id: string;
  runtime_arn: string | null;
  status_code: number | null;
  card: Record<string, unknown>;
  diff: {
    identical: boolean;
    fields: { field: string; record: unknown; live: unknown }[];
    skills_only_in_live: string[];
    skills_only_in_record: string[];
  };
}

/** One row of `GET /api/registry/records/discoverable` — the consumer view of the
 *  workspace registry (its `APPROVED` records, read from the ledger). A summary:
 *  identity, type, status, version — never `descriptors`; open the record
 *  (`GET /api/registry/records/{id}`) for the payload. Records of the publisher list
 *  absent from this one are the ones approval has not exposed (DRAFT /
 *  PENDING_APPROVAL / REJECTED / DEPRECATED). */
export interface DiscoverableRegistryRecord {
  record_id: string;
  name: string;
  display_name: string | null;
  description: string;
  type: "A2A" | "MCP" | "AGENT_SKILLS";
  /** GA descriptor kinds the record carries (e.g. `mcpServer`); may be empty. */
  descriptor_types: string[];
  status: string;
  status_reason?: string | null;
  version: string | null;
  created_at: string | null;
  updated_at: string | null;
}

// ---- V2 registry ----
/** One skill `POST /api/registry/skills/inspect` found (zip upload, url or git source). */
export interface RegistryInspectedSkill {
  index?: number;
  name: string;
  description: string;
  version: string;
  files: string[];
  skill_md_excerpt?: string;
  valid: boolean;
  errors: string[];
}

export interface RegistryInspectResponse {
  skills: RegistryInspectedSkill[];
  staging_id: string;
}

/** Acquisition source for a url / git inspect (`token` is used in memory only). */
export type RegistrySkillSource =
  | { kind: "url"; url: string }
  | { kind: "git"; url: string; ref?: string; subdir?: string; token?: string };

export interface RegistryImportSelection {
  index?: number;
  name: string;
  name_override?: string;
  description_override?: string;
}

/** `POST /api/registry/skills/import` — one row per selection, in selection order. */
export interface RegistryImportResponse {
  records: { name: string; ok: boolean; record?: RegistryRecordOut; error?: string }[];
}

/** `GET /api/registry/skills/capabilities` — members may be absent on older servers. */
export interface RegistrySkillCapabilities {
  git?: {
    available?: boolean;
    version?: string | null;
    /** false when the server's git is too old to clone an https repository (older than
     *  `min_version`): the import then takes the archive path, as without git */
    usable?: boolean;
    min_version?: string;
    fallback_hosts?: string[];
    install?: { auto_installable?: boolean; package_manager?: string | null; hint?: string };
  };
}

export interface RegistryGitInstallResult {
  ok: boolean;
  git_version?: string;
  error?: string;
  hint?: string;
}

/** `POST /api/registry/records` — MCP carries `url`, an inline skill `skill_md`. */
export interface RegistryCreateBody {
  type: "MCP" | "AGENT_SKILLS";
  name: string;
  description: string;
  url?: string;
  skill_md?: string;
}

/** `PUT /api/registry/records/{id}` — only the changed members; a zip replace sends
 *  `staging_id` + `index` from a prior inspect. */
export interface RegistryUpdateBody {
  description?: string;
  url?: string;
  skill_md?: string;
  staging_id?: string;
  index?: number;
}

/* ── console V2 evaluation module ─────────────────────────────────────────
 * Wrappers for the evaluation endpoints the V2 pages bind to: a page calls
 * them through here, not with a fetch of its own. */

/** A local dataset as `GET /api/eval/datasets` returns it (items included). */
export interface V2Dataset {
  id: string;
  name: string;
  kind: "legacy" | "predefined" | "simulated" | string;
  locale: string;
  description: string;
  item_count: number;
  items: Record<string, unknown>[];
  cloud: { dataset_id?: string; status?: string; draft_status?: string } | null;
  has_ground_truth: boolean;
  /** bumped on every change of the items — the version a run records it replayed */
  revision?: number;
  /** the agent whose runtime tool names gate every `expected_trajectory`;
   *  null when the dataset is not linked. */
  agent_id?: string | null;
  /** "upload" for a dataset made from a JSONL file; null when the server recorded none */
  origin?: "upload" | null;
  /** scenarios per split (a scenario's own `split`, else the deterministic
   *  default) and each item's split, in item order. */
  split_counts?: { tuning: number; held_out: number };
  item_splits?: ("tuning" | "held_out")[];
  /** Write responses only: trajectory names stored as the agent calls them. */
  tool_name_rewrites?: V2ToolNameRewrite[];
  created_at: string | null;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created rows and rows stored without it. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  rows stored without it and resources created outside the console. */
  created_by_name?: string | null;
}

/** one expected-trajectory name rewritten to the agent's own spelling. */
export interface V2ToolNameRewrite {
  scenario_id: string;
  from: string;
  to: string;
}

export interface V2DatasetCreate {
  name: string;
  description?: string;
  locale?: string;
  items: Record<string, unknown>[];
  agent_id?: string;
}

export interface V2DatasetUpdate {
  name?: string;
  description?: string;
  items?: Record<string, unknown>[];
  /** "" unlinks the agent. */
  agent_id?: string;
}

/** Observability time-range window shared across the V2 console (dashboard,
 *  traces, sessions). */
export type V2Range = "1h" | "6h" | "24h" | "7d";

/** `POST /api/eval/datasets/from-sessions` — exactly one of `dataset_id` / `name`. */
export interface V2FromSessionsBody {
  session_ids: string[];
  range?: V2Range;
  dataset_id?: string;
  name?: string;
  description?: string;
  first_turn_only?: boolean;
  dedupe?: boolean;
}

export interface V2SkippedSession {
  session_id: string;
  reason: "not_found" | "no_transcript" | "no_exchange" | "duplicate" | "dataset_full" | string;
}

export interface V2FromSessionsResult {
  dataset: V2Dataset;
  added: number;
  skipped: V2SkippedSession[];
  /** wall time of the span reads (`sessions` asked, `read` visible, `workers` used). */
  timing?: { elapsed_ms: number; sessions: number; read: number; workers: number };
}

/** 202 of `POST /api/eval/datasets/from-sessions` (> FROM_SESSIONS_SYNC_MAX sessions, or
 *  `?sync=false`): the dataset is written by a job polled on `GET /api/jobs/{job_id}`. */
export interface V2FromSessionsAccepted {
  job_id: string;
  status: "queued";
  sessions: number;
  poll: string;
}

/** What the from-sessions job leaves on its row. */
export interface V2FromSessionsOutcome {
  dataset: Pick<V2Dataset, "id" | "name" | "kind" | "item_count">;
  added: number;
  skipped: V2SkippedSession[];
  timing?: V2FromSessionsResult["timing"];
}

export interface V2FromSessionsJob extends JobInfo {
  payload: {
    session_ids?: string[];
    dataset_id?: string | null;
    name?: string | null;
    kind?: string;
    /** moves after every span read */
    progress?: { read: number; total: number };
    /** present once `status` is `succeeded` */
    result?: V2FromSessionsOutcome;
    /** present once `status` is `failed` — the AppError envelope */
    error?: { code: string; message: string; detail?: unknown };
  };
}

export interface V2PipelineConfig {
  source: { agent: string | null; range: V2Range; status: "all" | "ok" | "error"; max_sessions: number };
  processing: { first_turn_only: boolean; dedupe: boolean; min_input_chars: number };
  output: { dataset_id?: string | null; dataset_name?: string | null };
}

export interface V2PipelineRun {
  at: string;
  scanned: number;
  matched: number;
  added: number;
  skipped: V2SkippedSession[];
  dataset_id: string | null;
  error: string | null;
}

export interface V2Pipeline {
  id: string;
  name: string;
  description: string;
  config: V2PipelineConfig;
  status: "idle" | "running" | "succeeded" | "failed";
  last_run: V2PipelineRun | null;
  created_at: string | null;
  updated_at: string | null;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created rows and rows stored without it. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  rows stored without it and resources created outside the console. */
  created_by_name?: string | null;
}

export interface V2PipelineBody extends V2PipelineConfig {
  name: string;
  description?: string;
}

/** `GET /api/eval/replay-identity?agent_id=` — what the caller is told before starting a
 *  replay of the agent (a dataset run, canary traffic, an optimiser's rollouts): it is sent
 *  as THEM. `sendable: false` carries the refusal the start would get; `needs.coa` says the
 *  agent reads data through COA, which needs the caller's sign-in for as long as the replay
 *  sends turns — `sign_in_expires_at` (display zone) is when the latest usable one ends. */
export interface ReplayIdentity {
  agent_id: string;
  initiator: string | null;
  sendable: boolean;
  refusal: { code: string; message: string } | null;
  needs: { principal: boolean; coa: boolean };
  sign_in_expires_at: string | null;
  /** Whose questions a replay of the named dataset would send; `null`
   *  without a dataset. When `needs_confirmation`, the request that starts the replay
   *  must carry `confirm_questions: fingerprint` (else 409
   *  `evaluation.replay_questions_unconfirmed`). */
  questions?: ReplayQuestions | null;
}

export interface ReplayQuestions {
  dataset_id: string;
  fingerprint: string;
  count: number;
  author: string | null;
  author_known: boolean;
  mine: boolean;
  needs_confirmation: boolean;
}

/** The dataset scope a replay will send, for the pre-start notice. */
export interface ReplayDatasetScope {
  /** a re-run: the questions the dataset of this run holds NOW (the other fields unused) */
  runId?: string | null;
  datasetId?: string | null;
  cloudDatasetId?: string | null;
  version?: string | null;
  split?: "all" | "tuning" | "held_out" | null;
}

/** `POST /api/eval/runs` with every scope the backend accepts (exactly one of
 *  dataset_id / cloud_dataset_id / session_ids / lookback_hours). */
export interface V2RunCreate {
  /** exactly one target: a platform agent or a CloudWatch `log_source` */
  agent_id?: string;
  log_source?: LogSource;
  name?: string;
  description?: string;
  /** `insights` clusters the sessions (failure analysis / intent) instead of scoring them */
  mode?: "evaluators" | "insights";
  evaluators: string[];
  /** insight-type subset, insights mode only */
  insights?: string[];
  dataset_id?: string;
  cloud_dataset_id?: string;
  session_ids?: string[];
  /** where `session_ids` came from — `logs` = picked runtime log streams (display only) */
  session_source?: "logs";
  lookback_hours?: number;
  wait_seconds?: number;
  /** the catalog model that plays the user — required for a simulated-persona dataset */
  actor_model_id?: string;
  /** the judge of the built-in evaluators; omitted = the `judge` model role */
  judge_model_id?: string;
  /** which dataset scenarios to replay (dataset scopes only; default `all`) —
   *  `held_out` is the acceptance split */
  split?: "all" | "tuning" | "held_out";
  /** the fingerprint of somebody else's questions the caller confirmed */
  confirm_questions?: string;
}

/** One stream of an agent's runtime log group (`GET /api/eval/agents/{id}/log-streams`). */
export interface V2LogStream {
  stream: string;
  /** the runtime session the row belongs to; null for a shared / per-microVM stream */
  session_id: string | null;
  /** `session` = a per-session stream; `otel_session` = one session's slice of the shared
   *  `otel-rt-logs` (Harness runtimes name no stream after a session); `shared` = not selectable */
  kind: "session" | "otel_session" | "shared";
  first_event: string | null;
  last_event: string | null;
  /** how a keyword matched: the stream name or its log content; null without a keyword */
  match: "name" | "content" | null;
  matches: number | null;
  snippet: string | null;
  /** traces of the session (CloudWatch-source session listing only) */
  traces?: number;
}

export interface V2LogStreams {
  log_group: string;
  streams: V2LogStream[];
  /** a scan cap was hit — narrow the time window or the keyword */
  truncated: boolean;
  hours: number;
  q: string | null;
}

/** A service name seen in spans (`GET /api/eval/log-services`). */
export interface V2LogService {
  service_name: string;
  spans: number;
  sessions: number;
  last_seen: string | null;
  /** the input log groups a batch evaluation needs: aws/spans + the content log group */
  log_group_names: string[];
  /** the platform agent that owns this service, when one does */
  agent: { id: string; name: string } | null;
  /** instrumentation scopes of its spans */
  scopes: string[];
  /** whether AgentCore Evaluation reads any of those scopes as agent spans; null = unknown */
  evaluable: boolean | null;
}

export interface V2LogGroup {
  name: string;
  created_at: string | null;
  retention_days: number | null;
  stored_bytes: number | null;
}

/* ── Settings → Model Providers (`/api/settings/model-providers`) ── */
/* Typed against `backend/app/schemas/model_providers.py`. Credentials are REFERENCES
 * only (an SSM parameter name, an Identity provider name): no field here ever carries
 * key material, and the page never asks for one. */

export type { ModelProviderKind } from "./models";
export type ModelProviderProbeState = "never" | "ok" | "failed";
export type ModelRowKind = "chat" | "embedding";
/** `probed` = every probeable field came from a probe; `manual` = the admin saved at least
 *  one capability. Per field, `unknown` marks a probe that could not settle it (chip
 *  *unverified*). */
export type ModelCapabilitySource = "probed" | "manual" | "unknown";

/** `model_providers.probe` — the last connectivity probe of a provider. */
export interface ModelProviderProbe {
  state: ModelProviderProbeState;
  checked_at: string | null;
  latency_ms: number | null;
  /** `data[].id` of `GET /models` (≤ 200) */
  models_seen: string[];
  error: string | null;
}

/* ── evaluation scorecards: run versions, benchmarks, two-run compare ─────
 * `backend/app/evaluation/scorecard.py`. Ledger facts only: the composite score and
 * the regression math stay in the console (`v2/compare.ts`), which owns polarity. */

/** How a run's agent version is known: `stamped` at submit, `inferred` for an unstamped
 *  row from the snapshot timeline, `observed` for a passive scope (a time window,
 *  chosen sessions, log streams), whose sessions predate the run. */
export type RunSnapshotSource = "stamped" | "inferred" | "observed";

/** The agent version a run evaluated: `seq` = the spec snapshot number (`#N` on the
 *  Agent page). Null for a log-source run or an agent with no deployed snapshot. */
export interface RunSnapshotRef {
  seq: number;
  source: RunSnapshotSource;
}

/** What a run was measured on: one local dataset (`ds:<id>`), one cloud dataset
 *  (`cloud:<id>`), or the agent's live traffic (`live`, every passive run). */
export interface RunBenchmark {
  kind: "dataset" | "cloud" | "live";
  key: string;
  /** the local dataset's current name, else the name stored on the run; null for live
   *  — and null when `hidden` (render the placeholder, never the id) */
  label: string | null;
  /** the dataset is hidden from the viewer by workspace isolation (the id and
   *  key stay); absent on older backends — nothing masked */
  hidden?: boolean;
  dataset_id: string | null;
  /** fingerprint (local), `v<N>` / `draft:<fingerprint>` (cloud); null when unknown */
  revision: string | null;
  /** the replayed scenario count; null when unknown */
  size: number | null;
}

/** One run of `GET /api/eval/runs/compare`: the run payload plus its benchmark. */
export type RunCompareRun = EvaluationRunInfo & { benchmark: RunBenchmark };

/** One side of a compared case: the session that replayed it and its judge records
 *  (empty when that side's results stream could not be read). */
export interface RunCompareSide {
  session_id: string;
  results: EvaluationRunResultRow[];
}

/** One scenario of two aligned runs; a side is null when that run has no session for it. */
export interface RunCompareCase {
  scenario_id: string;
  /** the scenario's first user input, ≤ 200 chars */
  input: string;
  a: RunCompareSide | null;
  b: RunCompareSide | null;
}

export type RunCompareAlignment = "scenario" | "order" | "none";

/** Why two runs compare overall scores only (`alignment: "none"`). */
export type RunCompareAlignmentReason =
  | "live_traffic"
  | "different_benchmark"
  | "scenarios_skipped"
  | "session_count_mismatch"
  | "dataset_unavailable"
  | "no_dataset"
  | "unaligned";

/** Whether one side's per-session results could be read. */
export interface RunCompareResultsStatus {
  available: boolean;
  reason?: EvaluationRunResultsReason;
  detail?: string;
  truncated?: boolean;
}

/** A snapshot between the two compared versions (after the lower seq, up to the higher). */
export interface RunCompareBetween {
  seq: number;
  aws_version: string | null;
  note: string | null;
  created_at: string | null;
  created_by_name: string | null;
}

/** The agent's configuration change between the two runs' versions. Null when a version
 *  is unknown, the runs are of different agents, or the agent is hidden from the viewer. */
export type RunCompareConfig =
  | { agent_id: string; from_seq: number; to_seq: number; between: RunCompareBetween[]; same?: undefined }
  | { same: true; agent_id: string; seq: number }
  | null;

/** `GET /api/eval/runs/compare?a=&b=`. */
export interface RunCompare {
  runs: { a: RunCompareRun; b: RunCompareRun };
  alignment: RunCompareAlignment;
  alignment_reason: RunCompareAlignmentReason | null;
  /** B's scenario order, then the scenarios only A has; empty when not aligned */
  cases: RunCompareCase[];
  /** null when not aligned (no results are read) */
  results: { a: RunCompareResultsStatus; b: RunCompareResultsStatus } | null;
  config: RunCompareConfig;
  /** each side's built-in judge (null on a row stored without it); absent on older backends */
  judges?: { a: string | null; b: string | null };
  /** both judges known and different: the scores are not a like-for-like comparison */
  judge_mismatch?: boolean;
  /** per shared evaluator, whether B − A is a real difference (Welch p and
   *  95 % interval overlap on session means); absent on older backends */
  significance?: Record<string, { label: "significant" | "not_significant" | "insufficient"; p: number | null; ci_overlap: boolean | null }>;
}

/** One run of `GET /api/eval/scorecard` (evaluator-mode runs only). */
export interface ScorecardRun {
  id: string;
  name: string | null;
  /** the agent id, or `logs:<service_name>` for a log-source run */
  agent_key: string;
  status: EvaluationRunStatus;
  error: string | null;
  /** Additive: `error` as a stable reason (`run_failure.classify`) */
  error_code?: string | null;
  error_params?: Record<string, unknown> | null;
  created_at: string | null;
  updated_at: string | null;
  evaluators: string[];
  scores: EvaluationScore[];
  /** the run's session count */
  sessions: number;
  scope: "dataset" | "cloud" | "window" | "sessions" | "logs";
  /** the scope as stored (`window:24h`, `cloud:<name>`, …) */
  dataset_name: string | null;
  dataset_version: string | null;
  benchmark: RunBenchmark;
  snapshot: RunSnapshotRef | null;
  created_by_name: string | null;
}

/** One spec snapshot of a scorecard agent's timeline. */
export interface ScorecardVersion {
  seq: number;
  aws_version: string | null;
  created_at: string | null;
  created_by_name: string | null;
  note: string | null;
  /** with `agent_id` only: the diff groups against the deployed snapshot before it */
  changes?: SpecChangeGroup[];
}

export interface ScorecardAgent {
  key: string;
  /** null for a log-source run's service */
  agent_id: string | null;
  name: string;
  method: string | null;
  log_source: LogSource | null;
  deleted: boolean;
  /** the newest deployed snapshot */
  current_seq: number | null;
  versions: ScorecardVersion[];
}

/** `GET /api/eval/scorecard?agent_id=` — ledger-only, no AWS call. */
export interface EvaluationScorecard {
  /** the newest 1000, oldest first */
  runs: ScorecardRun[];
  /** newest evaluation first */
  agents: ScorecardAgent[];
  /** older runs were left out */
  truncated: boolean;
}

export interface ModelProviderOut {
  id: string;
  /** the provider's name (`litellm`, …) — `^[a-z][a-z0-9-]{1,31}$` */
  name: string;
  kind: ModelProviderKind;
  label: string;
  base_url: string | null;
  /** AgentCore Identity API-key provider name, derived `launchpad-<name>-<env>` */
  credential_provider: string;
  /** SSM SecureString NAME (`launchpad-<name>-<env>-api-key`), never its value */
  credential_ssm_parameter: string | null;
  credential_env?: string | null;
  enabled: boolean;
  id_prefix: string;
  probe: ModelProviderProbe;
  /** the hub holds the key (`ProviderRow.hub_holds_key()`): a registered / typed key
   *  on the row, or the exported host variable */
  configured: boolean;
  /** SSM `Version` / `LastModifiedDate` of the registered key — the only facts kept */
  key_version?: number | null;
  key_modified_at?: string | null;
  /** the last four characters of a key typed in the console (the "configured ·
   *  ****abcd" badge), null when the key came from SSM / the host — never the value.
   *  flat like every credential fact */
  key_last4?: string | null;
  /** the creating account's `users.id` (the ownership key; null = an administrator's) */
  created_by?: string | null;
  created_at?: string | null;
  updated_by?: string | null;
  updated_at?: string | null;
  /** owner-bound provider — the creator's display name, the visibility scope and
   *  whether the signed-in account created the row */
  created_by_name?: string | null;
  scope: ModelProviderScope;
  owned?: boolean;
}

/** `personal` = visible to its owner and administrators; `workspace` = every member
 *  (only an administrator may set or flip it). */
export type ModelProviderScope = "personal" | "workspace";

/** `POST /` body (`ProviderCreate`): the only request that carries `name` / `kind`. */
export interface ModelProviderBody {
  name: string;
  kind: ModelProviderKind;
  label: string;
  base_url?: string | null;
  credential_ssm_parameter?: string | null;
  enabled: boolean;
  /** omitted = the caller's default (member: personal; administrator: workspace) */
  scope?: ModelProviderScope;
  /** the provider's API key, WRITE-ONLY — probed, written to SSM by the
   *  console host, dropped; never read back from any response */
  api_key?: string;
}

/** `PUT /{id}` body (`ProviderUpdate`, every key optional). `name` and `kind` are the row's
 *  identity and are deliberately absent: the backend forbids unknown keys, so a body that
 *  carries them answers 422 `model_provider.invalid_update`. Keep this type
 *  distinct from `ModelProviderBody` so the compiler rejects passing a create body here. */
export interface ModelProviderUpdateIn {
  label?: string;
  base_url?: string | null;
  credential_ssm_parameter?: string | null;
  enabled?: boolean;
  /** administrators only: share a personal provider with the workspace, or the reverse */
  scope?: ModelProviderScope;
  /** replace the key (write-only) */
  api_key?: string;
}

/** `POST /{id}/credential` body: empty = read the SSM parameter; `api_key` = replace the key. */
export interface ModelProviderCredentialBody {
  api_key?: string;
}

export interface ModelInferenceParams {
  temperature: boolean;
  top_p: boolean;
}

/** The capability columns of `models` — the catalog row verbatim. */
export interface ModelCapabilityFields {
  tools: boolean;
  streaming: boolean;
  vision: boolean;
  /** takes a PDF as a document; separate from `vision`, a model that reads images may refuse documents */
  documents: boolean;
  inference_params: ModelInferenceParams;
  default_max_tokens: number;
  max_output_tokens: number | null;
  default_judge_max_tokens: number | null;
  embedding_dimension: number | null;
  embedding_max_chars: number | null;
}

/** Per-field provenance (`capability_sources`), keyed by capability name
 *  (`tools`, `streaming`, `vision`, `documents`, `temperature`, `top_p`, `default_max_tokens`, …). */
export type ModelCapabilitySources = Record<string, ModelCapabilitySource>;

/** `models.probe` — last probe result of a model. */
export interface ModelProbeRecord {
  checked_at: string | null;
  latency_ms: number | null;
  findings: Partial<{
    exists: boolean;
    tools: boolean;
    streaming: boolean;
    temperature: boolean;
    top_p: boolean;
    embedding_dimension: number;
  }>;
  /** field → sanitised vendor message (≤ 300 chars) */
  errors: Record<string, string>;
  raw_hint: { max_output_tokens?: number; context_length?: number };
}

export interface ModelRowOut extends ModelCapabilityFields {
  id: string;
  provider_id: string;
  /** Launchpad id = `id_prefix + api_model_name` */
  model_id: string;
  api_model_name: string;
  label: string;
  kind: ModelRowKind;
  enabled: boolean;
  is_default: boolean;
  source: ModelCapabilitySource;
  capability_sources: ModelCapabilitySources;
  probe: ModelProbeRecord | null;
  sort_order: number;
  created_by?: string | null;
  created_at?: string | null;
  updated_by?: string | null;
  updated_at?: string | null;
}

export interface ModelRowCreateBody {
  api_model_name: string;
  kind: ModelRowKind;
  label?: string;
  /** default on: the chat / embedding probes run before insert and fill the capabilities */
  probe: boolean;
  overrides?: Partial<ModelCapabilityFields>;
}

export type ModelRowPatchBody = Partial<ModelCapabilityFields> & {
  label?: string;
  enabled?: boolean;
  is_default?: boolean;
  sort_order?: number;
};

/** `POST /{id}/probe` → provider connectivity (synchronous, ≤ 15 s). */
export interface ModelProviderProbeOut {
  state: ModelProviderProbeState;
  latency_ms: number | null;
  models_seen: string[];
  error: string | null;
  checked_at?: string | null;
}

/** One entry of the re-probe diff: what is stored vs what the probe found. */
export interface ModelProbeDiffEntry {
  stored: unknown;
  probed: unknown;
  source: ModelCapabilitySource;
}

/** `POST /{id}/models/{model_id}/probe` — `apply: true` writes probed values only into
 *  fields whose source is not `manual`. */
export interface ModelProbeOut {
  findings: ModelProbeRecord["findings"];
  diff: Record<string, ModelProbeDiffEntry>;
  errors?: Record<string, string>;
  raw_hint?: ModelProbeRecord["raw_hint"];
  latency_ms?: number | null;
  applied?: boolean;
}

export interface ModelProviderCredentialOut {
  configured: true;
  created: boolean;
  /** false together with `created: false` = the key was already current (no Identity write) */
  rotated: boolean;
  workspaces_updated: number;
  /** SSM parameter version (never its value); null for a host-env key */
  key_version?: number | null;
  /** the typed key's last four characters when one was entered on this call */
  last4?: string | null;
}

export interface ModelWorkspaceFlags {
  id: string;
  name: string;
  disabled_models: string[];
}

/** `warnings[]` of the page read: a provider's failed probe, a preset snapshot behind. */
export interface ModelCatalogWarning {
  code: string;
  message: string;
  detail?: unknown;
}

export interface ModelProvidersPage {
  catalog_version: number;
  providers: ModelProviderOut[];
  models: ModelRowOut[];
  workspaces: ModelWorkspaceFlags[];
  warnings: ModelCatalogWarning[];
}

export type ModelCatalogOperation =
  | "provider.create" | "provider.update" | "provider.delete" | "provider.credential" | "provider.probe"
  | "model.create" | "model.update" | "model.delete" | "model.probe"
  | "workspace.flags" | "seed"
  | "model_role.set" | "model_role.reset" // a model-role override set / cleared
  | "provider.key"; // a key typed in the console reached SSM (audit-only)

/** One `model_catalog_changes` row — its `id` is the catalog version. */
export interface ModelCatalogChange {
  id: number;
  operation: ModelCatalogOperation | string;
  actor: string | null;
  target_id: string | null;
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
  created_at: string;
}

const MODEL_PROVIDERS_BASE = "/api/settings/model-providers";

function modelProviderPath(id: string, rest = ""): string {
  return `${MODEL_PROVIDERS_BASE}/${encodeURIComponent(id)}${rest}`;
}

function modelRowPath(providerId: string, modelId: string, rest = ""): string {
  return modelProviderPath(providerId, `/models/${encodeURIComponent(modelId)}${rest}`);
}

/** `api.modelProviders.*` — providers are owner-bound. Every signed-in member may
 *  register, read, change and delete their OWN providers (another member's personal provider is
 *  404 `model_provider.not_found`; a visible row the caller did not create is 403
 *  `model_provider.forbidden`); `changes` and `setWorkspaceFlags` stay administrator-only. A
 *  probe or credential route a server without the probe module answers with 501
 *  `model_providers.probe_unavailable`. */
export const modelProvidersApi = {
  list: () => request<ModelProvidersPage>(MODEL_PROVIDERS_BASE),
  create: (body: ModelProviderBody) =>
    request<ModelProviderOut>(MODEL_PROVIDERS_BASE, { method: "POST", body: JSON.stringify(body) }),
  get: (id: string) => request<ModelProviderOut>(modelProviderPath(id)),
  update: (id: string, body: ModelProviderUpdateIn) =>
    request<ModelProviderOut>(modelProviderPath(id), { method: "PUT", body: JSON.stringify(body) }),
  /** 204; 409 `model_provider.in_use` (detail lists the referrers) */
  remove: (id: string) => requestEmpty(modelProviderPath(id), { method: "DELETE" }),
  /** register or rotate: reads the SSM parameter server-side, never returns the value;
   *  with `{api_key}` the typed key is probed, written to SSM and registered */
  credential: (id: string, body: ModelProviderCredentialBody = {}) =>
    request<ModelProviderCredentialOut>(modelProviderPath(id, "/credential"), {
      method: "POST", body: JSON.stringify(body),
    }),
  probe: (id: string) =>
    request<ModelProviderProbeOut>(modelProviderPath(id, "/probe"), { method: "POST", body: JSON.stringify({}) }),
  addModel: (id: string, body: ModelRowCreateBody) =>
    request<ModelRowOut>(modelProviderPath(id, "/models"), { method: "POST", body: JSON.stringify(body) }),
  updateModel: (id: string, modelId: string, body: ModelRowPatchBody) =>
    request<ModelRowOut>(modelRowPath(id, modelId), { method: "PUT", body: JSON.stringify(body) }),
  /** 204; 409 `model.in_use` */
  removeModel: (id: string, modelId: string) =>
    requestEmpty(modelRowPath(id, modelId), { method: "DELETE" }),
  probeModel: (id: string, modelId: string, apply = false) =>
    request<ModelProbeOut>(modelRowPath(id, modelId, "/probe"), {
      method: "POST", body: JSON.stringify({ apply }),
    }),
  setWorkspaceFlags: (workspaceId: string, disabledModels: string[]) =>
    request<ModelWorkspaceFlags>(`${MODEL_PROVIDERS_BASE}/workspaces/${encodeURIComponent(workspaceId)}/models`, {
      method: "PUT", body: JSON.stringify({ disabled_models: disabledModels }),
    }),
  /** administrators only; `targetId` = one provider's audit trail */
  changes: (limit = 50, before?: number, targetId?: string) => {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (before !== undefined) qs.set("before", String(before));
    if (targetId) qs.set("target_id", targetId);
    return request<{ items: ModelCatalogChange[] }>(`${MODEL_PROVIDERS_BASE}/changes?${qs.toString()}`);
  },
};

// ── model roles — services/model_roles.py ─────────────────
/** The platform roles whose model an administrator may override (`services/model_roles.ROLES`,
 *  in that order). `agent_default` is the model of a spec without one AND the wizard's
 *  pre-selection; the `judge_fallback` role allows `""` (none). */
export type ModelRole =
  | "agent_default" | "judge" | "judge_fallback"
  // the insights FailureAnalysis detector's judge
  | "failure_detection"
  | "actor" | "prompt_opt"
  // the memory-extraction summariser, the registry's ACTIVE embedding row
  // (no Settings field — saved through the guarded default flip)
  | "memory_extract" | "embedding";

/** An evaluator whose agreement with the calibration labels stayed under the bar. */
export interface JudgeBelowBar {
  tier: "easy" | "hard" | string;
  evaluator: string;
  kappa: number | null;
  false_pass_rate: number | null;
  false_fail_rate: number | null;
  /** the accepted note: what it means for a user */
  note: string | null;
}

/** Whether this build's builtin judge prompts were calibrated with a role's model. */
export interface JudgeCalibration {
  state: "unset" | "calibrated" | "uncalibrated";
  /** the judge prompts of this build */
  fingerprint: string;
  model_id: string;
  recorded_at: string | null;
  below_bar: JudgeBelowBar[];
}

/** One row of `GET /api/model-defaults` (member) and the echo of the admin PUT / DELETE. */
/** One long-term extraction job (`GET /api/memory/extraction-jobs`), newest first. */
export interface MemoryExtractionJob {
  /** `COMPLETED` | `SKIPPED` | `IN_PROGRESS` | `FAILED` */
  status: string;
  /** `model_resolution` | `model_validation` | `input_too_long`; absent for other failures */
  failure_code?: string | null;
  created_at?: string | null;
  session_id?: string | null;
}

export interface ModelRoleSetting {
  role: ModelRole | string;
  /** the `Settings` field the role reads (= the `platform_settings` key) */
  field: string;
  /** effective: the override, else env / launchpad.yaml, else the followed role's model */
  model_id: string;
  /** "agent_default" while the role has no model of its own and uses that role's
   *  (`model_id` is then the followed model); null / absent when it has its own */
  follows?: string | null;
  /** what a reset returns to */
  default: string;
  /** who set the console override; null when the role is not overridden */
  overridden_by: string | null;
  updated_at: string | null;
  /** the role runs tools: only tool-capable catalog rows are accepted */
  needs_tools: boolean;
  /** Additive: `chat` (a Settings-backed role) or `embedding` (the registry's
   *  active embedding row; its picker lists embedding rows) — absent on older servers = chat */
  kind?: "chat" | "embedding";
  /** "" is a valid value (no model) */
  allow_empty: boolean;
  /** the `judge` role only (additive): calibrated with its model? null for the others */
  calibration?: JudgeCalibration | null;
}

export interface ModelDefaultsOut {
  roles: ModelRoleSetting[];
}

const MODEL_ROLES_BASE = "/api/settings/model-roles";

/** `api.modelRoles.*` — administrator-only writes. 404 `models.unknown_role`; 422
 *  `models.model_not_allowed {role, model_id, reason}` for a model outside the catalog,
 *  disabled, not a chat row, or without tool use where the role runs tools; 409
 *  `model_role.judge_uncalibrated {role, model_id, fingerprint, calibrated_models}` when the
 *  judge role is pointed at a model the judge prompts were never calibrated with — repeat
 *  with `acceptUncalibrated` once the administrator has confirmed. */
export const modelRolesApi = {
  set: (role: string, modelId: string, options: { acceptUncalibrated?: boolean } = {}) =>
    request<ModelRoleSetting>(`${MODEL_ROLES_BASE}/${encodeURIComponent(role)}`, {
      method: "PUT",
      body: JSON.stringify({ model_id: modelId, ...(options.acceptUncalibrated ? { accept_uncalibrated: true } : {}) }),
    }),
  reset: (role: string) =>
    request<ModelRoleSetting>(`${MODEL_ROLES_BASE}/${encodeURIComponent(role)}`, { method: "DELETE" }),
};

export const api = {
  /** Settings → Model Providers — see `modelProvidersApi`. */
  modelProviders: modelProvidersApi,
  /** Settings → Model Providers → Model roles — see `modelRolesApi`. */
  modelRoles: modelRolesApi,
  /** Every role's effective model — the pickers' pre-selection (any signed-in role). */
  modelDefaults: () => request<ModelDefaultsOut>("/api/model-defaults"),
  listAnnouncements: (limit = 3, offset = 0, signal?: AbortSignal) =>
    request<AnnouncementPage<PublicAnnouncement>>(
      `/api/announcements?limit=${limit}&offset=${offset}`, { signal },
    ),
  manageAnnouncements: (limit = 20, offset = 0, signal?: AbortSignal) =>
    request<AnnouncementPage<Announcement>>(
      `/api/announcements/manage?limit=${limit}&offset=${offset}`, { signal },
    ),
  getAnnouncement: (id: string, signal?: AbortSignal) =>
    request<Announcement>(`/api/announcements/${encodeURIComponent(id)}`, { signal }),
  createAnnouncement: (content: AnnouncementContent) =>
    request<Announcement>("/api/announcements", {
      method: "POST", body: JSON.stringify(content),
    }),
  saveAnnouncement: (id: string, content: AnnouncementContent, expectedRevision: number) =>
    request<Announcement>(`/api/announcements/${encodeURIComponent(id)}`, {
      method: "PUT", body: JSON.stringify({ ...content, expected_revision: expectedRevision }),
    }),
  publishAnnouncement: (id: string, expectedRevision: number) =>
    request<Announcement>(`/api/announcements/${encodeURIComponent(id)}/publish`, {
      method: "POST", body: JSON.stringify({ expected_revision: expectedRevision }),
    }),
  unpublishAnnouncement: (id: string, expectedRevision: number) =>
    request<Announcement>(`/api/announcements/${encodeURIComponent(id)}/unpublish`, {
      method: "POST", body: JSON.stringify({ expected_revision: expectedRevision }),
    }),
  deleteAnnouncement: (id: string, expectedRevision: number) =>
    request<{ deleted: true }>(
      `/api/announcements/${encodeURIComponent(id)}?expected_revision=${expectedRevision}`,
      { method: "DELETE" },
    ),
  // ---- hub-global video library (published catalog for members, drafts for admins) ----
  videoCatalog: () => request<VideoCatalog>("/api/videos"),
  manageVideos: () => request<ManagedVideoCatalog>("/api/videos/manage"),
  getManagedVideo: (id: string) =>
    request<ManagedVideo>(`/api/videos/manage/${encodeURIComponent(id)}`),
  createVideo: (content: VideoContent) =>
    request<ManagedVideo>("/api/videos/manage", {
      method: "POST", body: JSON.stringify(content),
    }),
  saveVideo: (id: string, content: VideoContent, expectedRevision: number) =>
    request<ManagedVideo>(`/api/videos/manage/${encodeURIComponent(id)}`, {
      method: "PUT", body: JSON.stringify({ ...content, expected_revision: expectedRevision }),
    }),
  publishVideo: (id: string, expectedRevision: number) =>
    request<ManagedVideo>(`/api/videos/manage/${encodeURIComponent(id)}/publish`, {
      method: "POST", body: JSON.stringify({ expected_revision: expectedRevision }),
    }),
  unpublishVideo: (id: string, expectedRevision: number) =>
    request<ManagedVideo>(`/api/videos/manage/${encodeURIComponent(id)}/unpublish`, {
      method: "POST", body: JSON.stringify({ expected_revision: expectedRevision }),
    }),
  deleteVideo: (id: string, expectedRevision: number) =>
    request<{ deleted: true }>(
      `/api/videos/manage/${encodeURIComponent(id)}?expected_revision=${expectedRevision}`,
      { method: "DELETE" },
    ),
  /** Consumer view of the registry; `type` is optional (`A2A` / `MCP` / `AGENT_SKILLS`). */
  registryDiscoverable: (type?: string) =>
    request<{ records: DiscoverableRegistryRecord[]; count: number }>(
      `/api/registry/records/discoverable${type ? `?type=${encodeURIComponent(type)}` : ""}`,
    ),
  registryLiveAgentCard: (recordId: string) =>
    request<LiveAgentCard>(
      `/api/registry/records/${encodeURIComponent(recordId)}/live-agent-card`,
    ),
  // ---- V2 registry ----
  registryRecords: () => request<{ records: RegistryRecordOut[] }>("/api/registry/records"),
  /** Per-status counts — the sidebar's pending-approval badge. */
  /** `signal` cancels the read (and its restart-window retries) when the shell goes */
  registryCounts: (signal?: AbortSignal) => request<RegistryCounts>("/api/registry/records/counts", { signal }),
  /** Search across every type: literal matches first, then the records nearest in meaning. */
  registrySearch: (q: string) =>
    request<RegistrySearchResult>(
      `/api/registry/records/search?q=${encodeURIComponent(q)}`,
    ),
  registryRecord: (recordId: string) =>
    request<RegistryRecordOut>(`/api/registry/records/${encodeURIComponent(recordId)}`),
  /** Lifecycle action: `submit` | `approve` | `reject` | `disable`. `version` is the
   *  record version the page shows: a record edited since is 409
   *  `registry.record_changed`, so a decision is on the content that was read. */
  registryAction: (recordId: string, action: string, version?: string) =>
    request<RegistryRecordOut>(`/api/registry/records/${encodeURIComponent(recordId)}/action`, {
      method: "POST",
      body: JSON.stringify(version ? { action, version } : { action }),
    }),
  registryCreate: (body: RegistryCreateBody) =>
    request<RegistryRecordOut>("/api/registry/records", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  registryUpdate: (recordId: string, body: RegistryUpdateBody) =>
    request<RegistryRecordOut>(`/api/registry/records/${encodeURIComponent(recordId)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  registryDelete: (recordId: string) =>
    request<unknown>(`/api/registry/records/${encodeURIComponent(recordId)}`, {
      method: "DELETE",
    }),
  /** Re-acquire a git/url skill from its stored source; bumps the record version. */
  registryReimport: (recordId: string) =>
    request<RegistryRecordOut>(
      `/api/registry/records/${encodeURIComponent(recordId)}/reimport`,
      { method: "POST" },
    ),
  registryInspectZip: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return requestForm<RegistryInspectResponse>("/api/registry/skills/inspect", form);
  },
  registryInspectSource: (source: RegistrySkillSource) =>
    request<RegistryInspectResponse>("/api/registry/skills/inspect", {
      method: "POST",
      body: JSON.stringify({ source }),
    }),
  registryImport: (stagingId: string, selections: RegistryImportSelection[]) =>
    request<RegistryImportResponse>("/api/registry/skills/import", {
      method: "POST",
      body: JSON.stringify({ staging_id: stagingId, selections }),
    }),
  registrySkillCapabilities: () =>
    request<RegistrySkillCapabilities>("/api/registry/skills/capabilities"),
  registryGitInstall: () =>
    request<RegistryGitInstallResult>("/api/registry/skills/capabilities/git-install", {
      method: "POST",
    }),
  /** `GET /api/registry/import-gateway/preview` — every onboarded Gateway with its
   *  targets and the record (if any) already holding each name. Read-only. */
  registryImportGatewayPreview: () =>
    request<GatewayImportPreview>("/api/registry/import-gateway/preview"),
  /** `POST /api/registry/import-gateway` — import the chosen targets of one Gateway as
   *  MCP records. `gateway_id` omitted = the platform gateway; `target_ids` omitted = all. */
  registryImportGateway: (body: { gateway_id?: string; target_ids?: string[] }) =>
    request<GatewayImportResponse>("/api/registry/import-gateway", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  authStatus: () => request<AuthStatus>("/api/auth/status"),
  /** `POST /api/eval/runs/{id}/stop` (202). With a batch on AWS: StopBatchEvaluation,
   *  the row follows STOPPING → STOPPED and comes back `stop_requested`; a queued run
   *  is cancelled locally and returns `stopped` at once. Terminal runs → 409
   *  `run.not_active`. */
  stopEvaluationRun: (runId: string) =>
    request<EvaluationRunInfo>(`/api/eval/runs/${encodeURIComponent(runId)}/stop`, {
      method: "POST",
    }),
  /** `POST /api/eval/runs/{id}/recheck` (202) — re-reads a `failed` run's batch from AWS:
   *  a terminal batch settles the row (e.g. `completed` with scores), one still running
   *  resumes polling (`evaluating`). Reads only; other runs → 409 `run.not_recheckable`. */
  recheckEvaluationRun: (runId: string) =>
    request<EvaluationRunInfo>(`/api/eval/runs/${encodeURIComponent(runId)}/recheck`, {
      method: "POST",
    }),
  /** `DELETE /api/eval/runs/{id}` — removes the ledger row of a `failed` or `stopped`
   *  run (no result to keep). Completed runs are history and answer 409
   *  `run.not_deletable`, as do active runs (stop first). An AWS batch that existed is
   *  left in place and named in the answer. Needs `eval.run`. */
  deleteEvaluationRun: (runId: string) =>
    request<{ deleted: boolean; run_id: string; status: string;
              aws_batch_left_in_place: string | null }>(
      `/api/eval/runs/${encodeURIComponent(runId)}`, { method: "DELETE" },
    ),
  /** `POST /api/eval/runs` — the same request the New Run form sends (dataset
   *  scope, evaluators mode). Needs `eval.run`; invokes the agent and starts a
   *  billable batch evaluation. */
  createEvaluationRun: (input: {
    agent_id: string;
    dataset_id: string;
    evaluators: string[];
    /** the task name the lists show (at most 64 characters) */
    name?: string;
    wait_seconds?: number;
    confirm_questions?: string;
  }) =>
    request<EvaluationRunInfo>("/api/eval/runs", {
      method: "POST",
      body: JSON.stringify({ mode: "evaluators", wait_seconds: 180, ...input }),
    }),
  replayIdentity: (agentId: string, dataset?: ReplayDatasetScope | null) => {
    const query = new URLSearchParams({ agent_id: agentId });
    if (dataset?.runId) query.set("run_id", dataset.runId);
    else if (dataset?.datasetId) query.set("dataset_id", dataset.datasetId);
    else if (dataset?.cloudDatasetId) {
      query.set("cloud_dataset_id", dataset.cloudDatasetId);
      if (dataset.version) query.set("dataset_version", dataset.version);
    }
    if ((dataset?.datasetId || dataset?.cloudDatasetId) && dataset.split && dataset.split !== "all") {
      query.set("split", dataset.split);
    }
    return request<ReplayIdentity>(`/api/eval/replay-identity?${query.toString()}`);
  },
  /** `GET /api/eval/runs/{id}` — one run's ledger row (status, scores, error). */
  getEvaluationRun: (runId: string) =>
    request<EvaluationRunInfo>(`/api/eval/runs/${encodeURIComponent(runId)}`),
  /** `GET /api/eval/runs` — newest-first page, optionally narrowed to one agent and/or
   *  one local Dataset (the NEXT STEPS run history). `scope`: `mine` (the server's default)
   *  — the runs the caller started — or `all` — every run they may open: also the ones
   *  on an agent they created; an administrator is listed the environment's either way. */
  listEvaluationRuns: (params: {
    agent_id?: string;
    dataset_id?: string;
    mode?: "evaluators" | "insights";
    limit?: number;
    scope?: "mine" | "all";
  }) => {
    const q = new URLSearchParams();
    if (params.scope) q.set("scope", params.scope);
    if (params.agent_id) q.set("agent_id", params.agent_id);
    if (params.dataset_id) q.set("dataset_id", params.dataset_id);
    if (params.mode) q.set("mode", params.mode);
    if (params.limit) q.set("limit", String(params.limit));
    return request<{ runs: EvaluationRunInfo[]; total: number }>(`/api/eval/runs?${q.toString()}`);
  },
  /** `GET /api/eval/runs/{id}/results` — per-session scores + judge explanations
   *  of a terminal evaluators run, read on demand from the batch's results log
   *  stream (never persisted). `available=false` + `reason` when there is
   *  nothing to read yet. */
  evaluationRunResults: (runId: string) =>
    request<EvaluationRunResults>(`/api/eval/runs/${encodeURIComponent(runId)}/results`),
  /** `GET /api/eval/runs/compare?a=&b=` — two finished evaluator runs side by side: how
   *  their sessions align, the per-case judge records when aligned (≤ 2 AWS reads, each
   *  side degrading alone) and the snapshots between their versions. 422
   *  `run.compare_unsupported` for an insights or still-active run. */
  compareEvaluationRuns: (a: string, b: string) => {
    const q = new URLSearchParams({ a, b });
    return request<RunCompare>(`/api/eval/runs/compare?${q.toString()}`);
  },
  /** `GET /api/eval/scorecard?agent_id=` — the workspace's scored runs the viewer may
   *  see, each with its benchmark and version, plus their agents' snapshot timelines.
   *  Ledger-only; `agent_id` narrows to one agent and adds each version's diff groups. */
  evaluationScorecard: (params: { agent_id?: string } = {}) => {
    const q = new URLSearchParams();
    if (params.agent_id) q.set("agent_id", params.agent_id);
    const qs = q.toString();
    return request<EvaluationScorecard>(`/api/eval/scorecard${qs ? `?${qs}` : ""}`);
  },
  /** `POST /api/eval/runs/{id}/rerun` (201) — evaluate the run's target again, as it is
   *  now, on the run's own scope: the same local dataset, the same cloud dataset and
   *  pinned version, or the same window length, with the same evaluators. Same checks
   *  and `budget_notice` as `POST /runs`. 422 `run.rerun_unsupported` for chosen
   *  sessions / log streams / insights; 400 `agent.not_active`; 404 `run.not_found` /
   *  `dataset.not_found`; 402 `budget.exceeded` / `budget.model_unpriced`. */
  rerunEvaluationRun: (runId: string, body: { name?: string; confirm_questions?: string } = {}) =>
    request<EvaluationRunInfo>(`/api/eval/runs/${encodeURIComponent(runId)}/rerun`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  /** `GET /api/eval/runs/{id}/recommendation-inputs` — the current system prompt +
   *  tool descriptions a recommendation from this run would revise, and where they
   *  came from (a Managed Harness is read live; other agents fall back to the spec,
   *  then to operator input). */
  runRecommendationInputs: (runId: string) =>
    request<RunRecommendationInputs>(
      `/api/eval/runs/${encodeURIComponent(runId)}/recommendation-inputs`,
    ),
  /** `GET /api/eval/runs/{id}/recommendations` — newest first; a non-terminal job is
   *  refreshed from GetRecommendation on every read. */
  runRecommendations: (runId: string) =>
    request<{ recommendations: RunRecommendation[] }>(
      `/api/eval/runs/${encodeURIComponent(runId)}/recommendations`,
    ),
  /** `POST /api/eval/runs/{id}/recommendations` (201) — one StartRecommendation per
   *  kind, traces pinned to the run's batch evaluation. Needs `eval.run`; 409 for a
   *  run that is not completed, 422 for missing inputs or a categorical judge. */
  createRunRecommendations: (
    runId: string,
    input: {
      kinds: RunRecommendationKind[];
      input_source: RunRecommendationSource;
      system_prompt?: string;
      evaluator?: string;
      tools?: { name: string; description: string }[];
      /** the system-prompt generator: the AgentCore job (default) or a 3rd-party provider */
      provider?: string;
      model_id?: string;
      /** `harness_optimizer` only: somebody else's tuning questions, confirmed */
      confirm_questions?: string;
    },
  ) =>
    request<{ recommendations: RunRecommendation[] }>(
      `/api/eval/runs/${encodeURIComponent(runId)}/recommendations`,
      { method: "POST", body: JSON.stringify(input) },
    ),
  /** `POST …/recommendations/{recId}/accept` (202) — re-publishes the run's Harness
   *  with the recommended system prompt (a NEW Harness version, DEFAULT follows it).
   *  Needs `agents.deploy`; accepted once (409 afterwards). */
  /** `systemPrompt` = the operator-reviewed text to publish (the recommendation as
   *  generated when omitted). */
  acceptRunRecommendation: (runId: string, recId: string, systemPrompt?: string) =>
    request<{ agent: AgentInfo; job_id: string; deployment_id: string; recommendation: RunRecommendation }>(
      `/api/eval/runs/${encodeURIComponent(runId)}/recommendations/${encodeURIComponent(recId)}/accept`,
      { method: "POST", body: JSON.stringify(systemPrompt === undefined ? {} : { system_prompt: systemPrompt }) },
    ),
  /** publish a manual edit of an ACCEPTED recommendation as a new version on top
   *  of `expectedVersion` (409 recommendation.version_moved when the agent moved since) */
  reviseRunRecommendation: (runId: string, recId: string, systemPrompt: string, expectedVersion: string) =>
    request<{ agent: AgentInfo; job_id: string; deployment_id: string; recommendation: RunRecommendation }>(
      `/api/eval/runs/${encodeURIComponent(runId)}/recommendations/${encodeURIComponent(recId)}/revise`,
      { method: "POST", body: JSON.stringify({ system_prompt: systemPrompt, expected_version: expectedVersion }) },
    ),
  recommendationProviders: () =>
    request<{ providers: RecommendProviderInfo[] }>("/api/eval/recommendation-providers"),
  login: (username: string, password: string) =>
    request<AuthLoginResult>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    }),
  /** `logout_url` (a session that came from the identity provider) is the provider's
   *  end-session page: navigate there, it comes back to `/` */
  logout: () =>
    request<{ ok: boolean; logout_url: string | null }>("/api/auth/logout", { method: "POST" }),
  listUsers: (params: {
    q?: string;
    status?: UserStatusFilter;
    limit?: number;
    offset?: number;
  } = {}) => {
    const query = new URLSearchParams();
    if (params.q) query.set("q", params.q);
    if (params.status && params.status !== "all") query.set("status", params.status);
    if (params.limit !== undefined) query.set("limit", String(params.limit));
    if (params.offset !== undefined) query.set("offset", String(params.offset));
    const suffix = query.toString();
    return request<UserListResult>(`/api/users${suffix ? `?${suffix}` : ""}`);
  },
  userStats: () => request<UserStats>("/api/users/stats"),
  /** The account's groups at the identity provider, by bare name, as its directory says
   *  them now (ADMIN; nothing is kept). `known: false` = the directory did not say, and
   *  `groups` is then empty — not "in no group". */
  userGroups: (id: string) =>
    request<{ known: boolean; groups: string[] }>(`/api/users/${encodeURIComponent(id)}/groups`),
  /** applications for an account that wait at the identity provider (admin) */
  listAccountApplications: (params: { offset?: number; limit?: number; q?: string } = {}) => {
    const sp = new URLSearchParams();
    if (params.offset) sp.set("offset", String(params.offset));
    if (params.limit) sp.set("limit", String(params.limit));
    if (params.q) sp.set("q", params.q);
    const qs = sp.toString();
    return request<AccountApplicationList>(`/api/users/applications${qs ? `?${qs}` : ""}`);
  },
  /** rejects up to 100 applications in one call (admin) */
  rejectAccountApplications: (applications: NamedApplication[]) =>
    request<ApplicationRejections>("/api/users/applications/reject", {
      method: "POST",
      body: JSON.stringify({ applications }),
    }),
  /** `data_grants_revoked`: how many grants the data service still had for the address the
   *  account gets — left by an earlier account of the same login name — taken back before
   *  the applicant was let in (absent where there is no data service to ask) */
  approveAccountApplication: (id: string, body: AccountApprovalBody) =>
    request<ConsoleUser & { data_grants_revoked?: number }>(`/api/users/applications/${encodeURIComponent(id)}/approve`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  rejectAccountApplication: (id: string) =>
    request<{ ok: boolean; rejected: boolean }>(
      `/api/users/applications/${encodeURIComponent(id)}/reject`,
      { method: "POST" },
    ),
  listWorkspaces: () => request<WorkspaceListResult>("/api/workspaces"),
  /** The hub's own account and role — what a spoke's trust policy must name. */
  getHubIdentity: () =>
    request<{ account_id: string; caller_arn: string; role_arn: string }>(
      "/api/workspaces/hub-identity",
    ),
  createWorkspace: (body: {
    id: string;
    name: string;
    account_id: string;
    region: string;
    /** both together, or neither: a cross-account workspace */
    role_arn?: string;
    external_id?: string;
  }) =>
    request<Workspace>("/api/workspaces", { method: "POST", body: JSON.stringify(body) }),
  /** Probe an AssumeRole before registering anything; writes nothing. */
  preflightWorkspace: (body: {
    account_id: string;
    region: string;
    role_arn: string;
    external_id: string;
  }) =>
    request<WorkspacePreflightResult>("/api/workspaces/preflight", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  patchWorkspace: (id: string, body: { name: string }) =>
    request<Workspace>(`/api/workspaces/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  deleteWorkspace: (id: string) =>
    request<{ deleted: boolean; workspace_id: string }>(`/api/workspaces/${id}`, {
      method: "DELETE",
    }),
  /**
   * Delete a failed or never-bootstrapped registration, ledger rows and all.
   *
   * `dryRun` runs the same guardrails and reports what would go without
   * deleting anything — the confirm dialog calls it on open, so a purge that
   * would be refused (the workspace turned READY, an agent appeared) says so
   * before the operator confirms rather than after.
   */
  purgeWorkspace: (id: string, opts: { dryRun?: boolean } = {}) =>
    request<WorkspacePurgeResult>(
      `/api/workspaces/${id}/purge${opts.dryRun ? "?dry_run=true" : ""}`,
      { method: "POST" },
    ),
  listWorkspaceGrants: (
    id: string,
    params: {
      q?: string;
      granted?: WorkspaceGrantFilter;
      limit?: number;
      offset?: number;
    } = {},
  ) => {
    const search = new URLSearchParams();
    if (params.q) search.set("q", params.q);
    if (params.granted && params.granted !== "all") search.set("granted", params.granted);
    if (params.limit != null) search.set("limit", String(params.limit));
    if (params.offset) search.set("offset", String(params.offset));
    const query = search.toString();
    return request<WorkspaceGrants>(
      `/api/workspaces/${id}/grants${query ? `?${query}` : ""}`,
    );
  },
  /**
   * Grant or revoke a workspace for several accounts at once.
   *
   * The workspace-side bulk shape; `updateUser({workspaces})` remains the
   * per-user full replacement. Both write only the grant table.
   */
  updateWorkspaceGrants: (id: string, body: { grant?: string[]; revoke?: string[] }) =>
    request<WorkspaceGrantsResult>(`/api/workspaces/${id}/grants`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  /** The workspace's member-visibility mode (admin only; hub-global route). */
  getWorkspaceVisibility: (id: string) =>
    request<{ resource_visibility: ResourceVisibility }>(
      `/api/workspaces/${id}/settings/visibility`,
    ),
  /** Switch member visibility; takes effect on the next request, moves no data. */
  putWorkspaceVisibility: (id: string, value: ResourceVisibility) =>
    request<{ resource_visibility: ResourceVisibility }>(
      `/api/workspaces/${id}/settings/visibility`,
      { method: "PUT", body: JSON.stringify({ resource_visibility: value }) },
    ),
  /** No options = the full run; `{ validateOnly: true }` runs `validate-access`
   *  alone — nothing provisioned, the row keeps its status, the job is the verdict. */
  bootstrapWorkspace: (id: string, opts?: { validateOnly?: boolean }) =>
    request<WorkspaceBootstrapAck>(
      `/api/workspaces/${id}/bootstrap`,
      opts?.validateOnly
        ? { method: "POST", body: JSON.stringify({ validate_only: true }) }
        : { method: "POST" },
    ),
  /** The latest bootstrap run, so a browser that did not start it can watch. */
  getWorkspaceBootstrap: (id: string) =>
    request<{
      workspace_id: string;
      bootstrap_status: string;
      job: { id: string; status: string; mode: WorkspaceBootstrapMode; stages: StageInfo[] } | null;
    }>(`/api/workspaces/${id}/bootstrap`),
  /**
   * A job of a workspace other than the current selection.
   *
   * `GET /api/jobs/{id}` is workspace-scoped and 404s across workspaces, so
   * watching a bootstrap has to name its target explicitly instead of letting
   * the global header stamp the selected one.
   */
  getWorkspaceJob: (jobId: string, workspaceId: string) =>
    request<WorkspaceBootstrapJob>(`/api/jobs/${jobId}`, {
      headers: { "X-Workspace": workspaceId },
    }),
  updateUser: (id: string, patch: UserPatchBody) =>
    request<ConsoleUser>(`/api/users/${id}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  /** Deletes the account on both sides or not at all. `identity` says what became of the
   *  account at the identity provider: `deleted`, `absent` (gone already) or `unmanaged`
   *  (not the console's to delete — only the console account went). */
  deleteUser: (id: string) =>
    request<{
      ok: boolean;
      identity?: "deleted" | "absent" | "unmanaged";
      /** how many of the person's grants in the data service were taken back with the
       *  account (the provider's function does it, before it deletes the account);
       *  absent where there is no data service for it to ask */
      data_grants_revoked?: number;
    }>(`/api/users/${id}`, { method: "DELETE" }),
  /** Stage a BYOC source zip; the returned upload_id goes into spec.byoc. */
  uploadByocArtifact: (file: File, pythonVersion?: ByocPythonVersion) => {
    const form = new FormData();
    form.append("file", file);
    const query = pythonVersion ? `?python_version=${pythonVersion}` : "";
    return requestForm<ByocUploadInfo>(`/api/agents/uploads${query}`, form);
  },
  getByocUpload: (uploadId: string) =>
    request<ByocUploadInfo>(`/api/agents/uploads/${encodeURIComponent(uploadId)}`),
  createAgent: (spec: AgentSpecInput) =>
    request<{ agent: AgentInfo; job_id: string; deployment_id: string }>("/api/agents", {
      method: "POST",
      body: JSON.stringify(spec),
    }),
  /** `GET /api/agents/name-check?name=` — is the name free for a new agent? What the
   *  create's refusal would say about the name alone: `exists` (a live agent of this
   *  workspace holds it; `agent_id` only when the caller may see the holder) or `reserved`
   *  (a system preset's name family). Asked by the wizard while the name is typed. */
  agentNameCheck: (name: string) =>
    request<{ name: string; available: boolean; reason: "exists" | "reserved" | null; agent_id: string | null }>(
      `/api/agents/name-check?name=${encodeURIComponent(name)}`,
    ),
  listAgents: () => request<{ agents: AgentInfo[] }>("/api/agents"),
  /**
   * System presets. Every call takes the workspace the caller is DISPLAYING and
   * pins it as the request's `X-Workspace` header, so a read or save from this
   * surface can never follow the shared localStorage selection into a workspace
   * another tab switched to meanwhile. Omitted ⇒ the global stamp (a caller that pins nothing).
   */
  listSystemPresets: (workspaceId?: string | null) =>
    request<{ workspace_id: string; presets: SystemPresetInfo[] }>("/api/system-agents", {
      headers: pinnedWorkspace(workspaceId),
    }),
  installSystemPreset: (
    key: string,
    input: SystemPresetInstallInput = {},
    workspaceId?: string | null,
  ) =>
    request<SystemPresetInstallResult>(
      `/api/system-agents/${encodeURIComponent(key)}/install`,
      { method: "POST", body: JSON.stringify(input), headers: pinnedWorkspace(workspaceId) },
    ),
  /** A preset's install / repair / uninstall job with its log, resolved
   * through the preset's own agent row (a preset job may be filed under a workspace id
   * `getJob` does not see). Administrator only. */
  getSystemPresetJob: (key: string, jobId: string, workspaceId?: string | null) =>
    request<JobInfo>(
      `/api/system-agents/${encodeURIComponent(key)}/jobs/${encodeURIComponent(jobId)}`,
      { headers: pinnedWorkspace(workspaceId) },
    ),
  /** 202: claims the row (`uninstalling`) and queues the teardown job; repeated calls
   * return the same live job, a failed teardown gets a new attempt. */
  uninstallSystemPreset: (key: string, workspaceId?: string | null) =>
    request<{
      agent: AgentInfo;
      job_id: string;
      operation: "uninstall";
      attempt: number;
      started: boolean;
      preset: SystemPresetInfo;
    }>(`/api/system-agents/${encodeURIComponent(key)}`, {
      method: "DELETE",
      headers: pinnedWorkspace(workspaceId),
    }),
  /** The managed KB catalog of ONE workspace (`GET /api/knowledge-bases`), typed and
   * pinned like the preset calls: a failure is an `ApiError` (401 raises the global
   * unauthorized event), never an empty list. */
  registryAttachables: () => request<RegistryAttachables>("/api/registry/attachables"),
  listAttachableKnowledgeBases: (workspaceId?: string | null) =>
    request<{ items: AttachableKnowledgeBase[] }>("/api/knowledge-bases", {
      headers: pinnedWorkspace(workspaceId),
    }),
  createKnowledgeBase: (
    input: { name: string; description: string; source: KBSourceBody }, workspaceId: string,
  ) => request<KnowledgeBaseDetail>("/api/knowledge-bases", {
    method: "POST", body: JSON.stringify(input), headers: pinnedWorkspace(workspaceId),
  }),
  getKnowledgeBase: (id: string, workspaceId: string) =>
    request<KnowledgeBaseDetail>(`/api/knowledge-bases/${encodeURIComponent(id)}`, {
      headers: pinnedWorkspace(workspaceId),
    }),
  uploadKnowledgeBaseFiles: (id: string, files: File[], workspaceId: string) => {
    const form = new FormData();
    for (const file of files) form.append("files", file);
    return requestForm<UploadFilesResult>(
      `/api/knowledge-bases/${encodeURIComponent(id)}/files`, form, workspaceId,
    );
  },
  syncKnowledgeBase: (id: string, sourceId: string, workspaceId: string) =>
    request<Record<string, unknown>>(
      `/api/knowledge-bases/${encodeURIComponent(id)}/data-sources/${encodeURIComponent(sourceId)}/sync`,
      { method: "POST", headers: pinnedWorkspace(workspaceId) },
    ),
  addKnowledgeBaseSource: (id: string, source: KBSourceBody, workspaceId: string) =>
    request<Record<string, unknown>>(
      `/api/knowledge-bases/${encodeURIComponent(id)}/data-sources`,
      { method: "POST", body: JSON.stringify(source), headers: pinnedWorkspace(workspaceId) },
    ),
  /* ── the "generate an evaluation plan" wizard (`/api/eval/plan-sources`) ──
     Every call pins the workspace the page is DISPLAYING (`X-Workspace`), so a workspace
     switch in another tab can never redirect a generation, an edit or a cleanup. */
  /** The caller's generations (an administrator: everyone's), newest first. */
  evalPlanSources: (workspaceId: string | null, agentId?: string) =>
    request<{ sources: EvalPlanSource[]; total: number }>(
      `/api/eval/plan-sources${agentId ? `?agent_id=${encodeURIComponent(agentId)}` : ""}`,
      { headers: pinnedWorkspace(workspaceId) },
    ),
  /** Start one generation: 202 with the queued source; poll `evalPlanSource`. */
  evalPlanSourceStart: (body: EvalPlanStartBody, workspaceId: string | null) =>
    request<{ source: EvalPlanSource }>("/api/eval/plan-sources", {
      method: "POST", body: JSON.stringify(body), headers: pinnedWorkspace(workspaceId),
    }),
  evalPlanSource: (id: string, workspaceId: string | null) =>
    request<{ source: EvalPlanSource }>(`/api/eval/plan-sources/${encodeURIComponent(id)}`, {
      headers: pinnedWorkspace(workspaceId),
    }),
  /** Start a FAILED generation again on the same row. */
  evalPlanSourceRestart: (id: string, workspaceId: string | null) =>
    request<{ source: EvalPlanSource }>(
      `/api/eval/plan-sources/${encodeURIComponent(id)}/generate`,
      { method: "POST", headers: pinnedWorkspace(workspaceId) },
    ),
  /** Discard a generation and its plan drafts (refused once assets exist). */
  evalPlanSourceDelete: (id: string, workspaceId: string | null) =>
    request<{ ok: boolean }>(`/api/eval/plan-sources/${encodeURIComponent(id)}`, {
      method: "DELETE", headers: pinnedWorkspace(workspaceId),
    }),
  evalPlan: (id: string, workspaceId: string | null) =>
    request<EvalPlanState>(`/api/eval/plan-sources/${encodeURIComponent(id)}/plan`, {
      headers: pinnedWorkspace(workspaceId),
    }),
  /** A fresh platform draft from the source — discards the edits of the current draft. */
  evalPlanPrepare: (id: string, workspaceId: string | null) =>
    request<{ plan: EvalPlan } & EvalPlanState>(
      `/api/eval/plan-sources/${encodeURIComponent(id)}/plan/prepare`,
      { method: "POST", headers: pinnedWorkspace(workspaceId) },
    ),
  /** An edit is a NEW plan revision (draft or invalid with its errors). */
  evalPlanEdit: (id: string, content: Record<string, unknown>, workspaceId: string | null) =>
    request<{ plan: EvalPlan } & EvalPlanState>(
      `/api/eval/plan-sources/${encodeURIComponent(id)}/plan`,
      { method: "PUT", body: JSON.stringify({ content }), headers: pinnedWorkspace(workspaceId) },
    ),
  /** Create the dataset and evaluators of exactly this plan revision/hash. */
  evalPlanMaterialize: (
    id: string,
    planRevision: number,
    planHash: string,
    workspaceId: string | null,
  ) =>
    request<{ operation: EvalPlanOperation; started: boolean }>(
      `/api/eval/plan-sources/${encodeURIComponent(id)}/plan/materialize`,
      {
        method: "POST",
        body: JSON.stringify({
          plan_revision: planRevision,
          plan_hash: planHash,
          acknowledge_disclosure: true,
        }),
        headers: pinnedWorkspace(workspaceId),
      },
    ),
  evalPlanOperation: (id: string, operationId: string, workspaceId: string | null) =>
    request<{ operation: EvalPlanOperation }>(
      `/api/eval/plan-sources/${encodeURIComponent(id)}/plan/operations/${encodeURIComponent(operationId)}`,
      { headers: pinnedWorkspace(workspaceId) },
    ),
  evalPlanOperationRetry: (id: string, operationId: string, workspaceId: string | null) =>
    request<{ operation: EvalPlanOperation; started: boolean }>(
      `/api/eval/plan-sources/${encodeURIComponent(id)}/plan/operations/${encodeURIComponent(operationId)}/retry`,
      { method: "POST", headers: pinnedWorkspace(workspaceId) },
    ),
  evalPlanOperationCleanup: (id: string, operationId: string, workspaceId: string | null) =>
    request<{ operation: EvalPlanOperation }>(
      `/api/eval/plan-sources/${encodeURIComponent(id)}/plan/operations/${encodeURIComponent(operationId)}/assets`,
      { method: "DELETE", headers: pinnedWorkspace(workspaceId) },
    ),
  listChatSessions: (agentId: string) =>
    request<{ sessions: ChatSessionInfo[] }>(`/api/chat/${encodeURIComponent(agentId)}/sessions`),
  stopChatSession: (agentId: string, sessionId: string) =>
    request<ChatSessionStopResult>(
      `/api/chat/${encodeURIComponent(agentId)}/sessions/${encodeURIComponent(sessionId)}/stop`,
      { method: "POST" },
    ),
  redeployAgent: (id: string, spec: AgentSpecInput) =>
    request<{ agent: AgentInfo; job_id: string; deployment_id: string }>(
      `/api/agents/${id}/redeploy`,
      { method: "POST", body: JSON.stringify(spec) },
    ),
  getOverview: () => request<OverviewInfo>("/api/overview"),
  overviewOnlineQuality: () => request<OnlineQuality>("/api/overview/online-quality"),
  /** `workspaceId` pins the read like the system-preset calls (the shared editor's
   * deploy poll for a preset must follow the workspace it saved into, not another
   * tab's later selection); omitted ⇒ the global stamp. */
  getAgent: (id: string, workspaceId?: string | null) =>
    request<AgentInfo>(`/api/agents/${id}`, { headers: pinnedWorkspace(workspaceId) }),
  agentVersions: (id: string) => request<AgentVersionsInfo>(`/api/agents/${id}/versions`),
  /** whether a container agent's traces reach CloudWatch (the console badge) */
  agentTraceStatus: (id: string) => request<AgentTraceStatus>(`/api/agents/${id}/trace-status`),
  /** the agent's spec snapshots, newest first, without `spec` */
  agentSnapshots: (id: string) =>
    request<{ snapshots: SpecSnapshotInfo[] }>(`/api/agents/${id}/snapshots`),
  agentSnapshot: (id: string, seq: number) =>
    request<SpecSnapshotInfo>(`/api/agents/${id}/snapshots/${seq}`),
  /** an omitted side is the current spec; omitting both is 422 */
  snapshotDiff: (id: string, from: number | null, to: number | null) => {
    const params = new URLSearchParams();
    if (from !== null) params.set("from_seq", String(from));
    if (to !== null) params.set("to_seq", String(to));
    return request<SnapshotDiff>(`/api/agents/${id}/snapshots/diff?${params.toString()}`);
  },
  agentIdentity: (id: string) => request<AgentIdentityInfo>(`/api/agents/${id}/identity`),
  listConnections: () =>
    request<{ connections: ConnectionInfo[] }>("/api/identity/connections"),
  connectionTemplates: () =>
    request<{ templates: ConnectionTemplate[] }>("/api/identity/connections/templates"),
  getConnection: (kind: ConnectionKind, name: string) =>
    request<ConnectionInfo>(
      `/api/identity/connections/${kind}/${encodeURIComponent(name)}`,
    ),
  createOauth2Connection: (input: CreateOauth2ConnectionInput) =>
    request<ConnectionInfo>("/api/identity/connections/oauth2", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  createApiKeyConnection: (input: CreateApiKeyConnectionInput) =>
    request<ConnectionInfo>("/api/identity/connections/api-key", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  deleteConnection: (kind: ConnectionKind, name: string) =>
    request<{ deleted: boolean }>(
      `/api/identity/connections/${kind}/${encodeURIComponent(name)}`,
      { method: "DELETE" },
    ),
  listIdentityGatewayTargets: () =>
    request<{ gateway_id: string | null; targets: IdentityGatewayTarget[] }>(
      "/api/identity/gateway-targets",
    ),
  createIdentityGatewayTarget: (input: CreateIdentityGatewayTargetInput) =>
    request<IdentityGatewayTarget>("/api/identity/gateway-targets", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  deleteIdentityGatewayTarget: (targetId: string) =>
    request<{ deleted: boolean }>(
      `/api/identity/gateway-targets/${encodeURIComponent(targetId)}`,
      { method: "DELETE" },
    ),
  completeOauthSession: (sessionId: string) =>
    request<CompleteOauthSessionResult>("/api/identity/oauth/complete", {
      method: "POST",
      body: JSON.stringify({ session_id: sessionId }),
    }),
  listMyGrants: () => request<{ grants: UserGrantInfo[] }>("/api/identity/grants"),
  userTokenStatus: (connection: string, agentId: string) =>
    request<UserGrantState>(
      `/api/identity/grants/${encodeURIComponent(connection)}/status?agent_id=${encodeURIComponent(agentId)}`,
    ),
  revokeUserToken: (connection: string) =>
    request<{ revoked: boolean; provider: string; agents: number }>(
      `/api/identity/grants/${encodeURIComponent(connection)}`,
      { method: "DELETE" },
    ),
  getConsentPortal: () =>
    request<{ gateway_id: string | null; portal: ConsentPortalInfo | null }>(
      "/api/identity/consent-portal",
    ),
  createConsentPortal: (input: CreateConsentPortalInput) =>
    request<{ gateway_id: string; portal: ConsentPortalInfo }>("/api/identity/consent-portal", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  deleteConsentPortal: () =>
    request<{ deleted: boolean }>("/api/identity/consent-portal", { method: "DELETE" }),
  getJob: (id: string, workspaceId?: string | null) =>
    request<JobInfo>(`/api/jobs/${id}`, { headers: pinnedWorkspace(workspaceId) }),
  listRuntimeCanaries: () =>
    request<{ canaries: RuntimeCanaryInfo[] }>("/api/runtime-canaries"),
  getRuntimeCanary: (id: string) =>
    request<RuntimeCanaryInfo>(`/api/runtime-canaries/${id}`),
  /** `candidate` is the edit to mint as the treatment version (the Global
   *  Harness `harness_versions` / `start_stage` fields do not exist in CN). The canary
   *  may choose its evaluators and a primary evaluator that decides the verdict. */
  createRuntimeCanary: (input: {
    agent_id: string;
    candidate?: {
      system_prompt?: string;
      tool_description_overrides?: Record<string, string>;
    };
    /** 1..10 ids scored on both arms; absent ⇒ the default pair */
    online_evaluators?: string[];
    /** must be one of `online_evaluators`; absent ⇒ the aggregate verdict */
    primary_evaluator?: string;
    /** the fixed-n experiment design (the server computes the planned n per arm) */
    design?: { mde: number; sd?: number; alpha?: number; power?: number };
  }) =>
    request<RuntimeCanaryInfo>("/api/runtime-canaries", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  runtimeCanaryAction: (
    id: string,
    input: {
      action: string;
      dataset_id?: string;
      /** traffic only: somebody else's questions, confirmed by fingerprint */
      confirm_questions?: string;
      allow_non_significant?: boolean;
      // traffic only: cycle the dataset until every arm has this many
      // sessions, capped at 3 × the dataset
      sessions_per_arm?: number;
    },
  ) =>
    request<{ canary: RuntimeCanaryInfo }>(`/api/runtime-canaries/${id}/action`, {
      method: "POST",
      body: JSON.stringify(input),
    }),
  invokeAgent: (id: string, prompt: string, sessionId?: string) =>
    request<{ text: string; session_id: string; latency_ms: number }>(
      `/api/agents/${id}/invoke`,
      { method: "POST", body: JSON.stringify({ prompt, session_id: sessionId }) },
    ),
  deleteAgent: (id: string) =>
    request<{
      deleted: boolean;
      agent_id: string;
      aws_resource_deleted: boolean;
      removed: string[];
      failed: string[];
      /** `{step: reason}` for every failed step (type + code, no bodies) */
      failed_detail: Record<string, string>;
    }>(
      `/api/agents/${id}`,
      { method: "DELETE" },
    ),
  inspectSkillZip: (file: File, workspaceId?: string | null) => {
    const form = new FormData();
    form.append("file", file);
    return requestForm<{ staging_id: string; skills: InspectedSkill[] }>(
      "/api/registry/skills/inspect",
      form,
      workspaceId,
    );
  },
  inspectSkillGit: (url: string, ref?: string, subdir?: string) =>
    request<{ staging_id: string; skills: InspectedSkill[] }>("/api/registry/skills/inspect", {
      method: "POST",
      body: JSON.stringify({ source: { kind: "git", url, ref, subdir } }),
    }),
  attachSkillSources: (stagingId: string, selections: { index: number }[]) =>
    request<{ skills: AttachedSkill[] }>("/api/agent-skills/import", {
      method: "POST",
      body: JSON.stringify({ staging_id: stagingId, selections }),
    }),
  listGovernanceGateways,
  getGovernanceGateway: (gatewayId: string) =>
    request<GovernanceGatewayDetail>(governanceGatewayPath(gatewayId)),
  manageGovernanceGateway: (gatewayId: string) =>
    request<GovernanceManageResult>(`${governanceGatewayPath(gatewayId)}/manage`, {
      method: "POST",
    }),
  unmanageGovernanceGateway: (gatewayId: string) =>
    request<GovernanceManageResult>(`${governanceGatewayPath(gatewayId)}/manage`, {
      method: "DELETE",
    }),
  listGovernanceRateLimits: (gatewayId: string) =>
    request<GovernanceRateLimitListResponse>(
      `${governanceGatewayPath(gatewayId)}/rate-limits`,
    ),
  createGovernanceRateLimit: (gatewayId: string, input: GovernanceRateLimitCreateRequest) =>
    request<GovernanceRateLimit>(`${governanceGatewayPath(gatewayId)}/rate-limits`, {
      method: "POST",
      body: JSON.stringify(input),
    }),
  updateGovernanceRateLimit: (
    gatewayId: string,
    rateLimitId: string,
    input: GovernanceRateLimitUpdateRequest,
  ) =>
    request<GovernanceRateLimit>(
      `${governanceGatewayPath(gatewayId)}/rate-limits/${encodeURIComponent(rateLimitId)}`,
      { method: "PUT", body: JSON.stringify(input) },
    ),
  deleteGovernanceRateLimit: (gatewayId: string, rateLimitId: string) =>
    request<GovernanceRateLimitDeleteResult>(
      `${governanceGatewayPath(gatewayId)}/rate-limits/${encodeURIComponent(rateLimitId)}`,
      { method: "DELETE" },
    ),
  synchronizeGovernanceTarget: (gatewayId: string, targetId: string) =>
    request<GovernanceGatewayTarget>(
      `${governanceGatewayPath(gatewayId)}/targets/${encodeURIComponent(targetId)}/synchronize`,
      { method: "POST" },
    ),
  governanceToolCatalog: () => request<GovernanceToolCatalog>("/api/tools"),
  /* ── policy (Global model: `/api/policy-engines`, `/api/gateways/{id}/policy-engine`) ── */
  listPolicyEngines: () => request<PolicyEngineListResponse>("/api/policy-engines"),
  createPolicyEngine: (input: PolicyEngineCreateRequest) =>
    request<PolicyEngine>("/api/policy-engines", { method: "POST", body: JSON.stringify(input) }),
  getPolicyEngine: (engineId: string) => request<PolicyEngine>(policyEnginePath(engineId)),
  updatePolicyEngine: (engineId: string, input: PolicyEngineUpdateRequest) =>
    request<PolicyEngine>(policyEnginePath(engineId), { method: "PUT", body: JSON.stringify(input) }),
  /** 409 `policy_engine.attached` while any gateway is attached; 409 `policy_engine.has_policies`
   *  unless `force` (retires the policies) */
  deletePolicyEngine: (engineId: string, force = false) =>
    request<{ deleted: true }>(`${policyEnginePath(engineId)}${force ? "?force=true" : ""}`, { method: "DELETE" }),
  listEnginePolicies: (engineId: string) => request<PolicyListResponse>(`${policyEnginePath(engineId)}/policies`),
  createPolicy: (engineId: string, input: PolicyCreateRequest) =>
    request<Policy>(`${policyEnginePath(engineId)}/policies`, { method: "POST", body: JSON.stringify(input) }),
  getPolicy: (engineId: string, policyId: string) => request<PolicyDetail>(enginePolicyPath(engineId, policyId)),
  updatePolicy: (engineId: string, policyId: string, input: PolicyUpdateRequest) =>
    request<Policy>(enginePolicyPath(engineId, policyId), { method: "PUT", body: JSON.stringify(input) }),
  /** promotes the draft to ACTIVE — no confirmation fields */
  publishPolicy: (engineId: string, policyId: string, input: PolicyPublishRequest = {}) =>
    request<Policy>(`${enginePolicyPath(engineId, policyId)}/publish`, {
      method: "POST",
      body: JSON.stringify(input),
    }),
  retirePolicy: (engineId: string, policyId: string, reason?: string | null) =>
    request<Policy>(`${enginePolicyPath(engineId, policyId)}/retire`, {
      method: "POST",
      body: JSON.stringify({ reason: reason ?? null }),
    }),
  /** draft / retired only — 409 `policy.active` otherwise */
  deletePolicy: (engineId: string, policyId: string) =>
    request<{ deleted: true }>(enginePolicyPath(engineId, policyId), { method: "DELETE" }),
  policyVersions: (engineId: string, policyId: string) =>
    request<{ versions: PolicyVersion[] }>(`${enginePolicyPath(engineId, policyId)}/versions`),
  /** administrator only; an ACTIVE policy is re-installed on the engine at once (409 rolls back) */
  setPolicyEnforcementMode: (engineId: string, policyId: string, enforcement_mode: PolicyEnforcementMode) =>
    request<Policy>(`${enginePolicyPath(engineId, policyId)}/enforcement-mode`, {
      method: "PUT",
      body: JSON.stringify({ enforcement_mode }),
    }),
  validatePolicy: (engineId: string, statement: string, policyId?: string) =>
    request<PolicyValidationReport>(`${policyEnginePath(engineId)}/validate`, {
      method: "POST",
      body: JSON.stringify({ statement, policy_id: policyId }),
    }),
  formatPolicy: (engineId: string, statement: string) =>
    request<{ statement: string }>(`${policyEnginePath(engineId)}/format`, {
      method: "POST",
      body: JSON.stringify({ statement }),
    }),
  simulatePolicy: (engineId: string, input: PolicySimulateRequest) =>
    request<PolicySimulateResult>(`${policyEnginePath(engineId)}/simulate`, {
      method: "POST",
      body: JSON.stringify(input),
    }),
  policyDecisions: (engineId: string, query: PolicyDecisionsQuery = {}) => {
    const qs = new URLSearchParams();
    if (query.gateway_id) qs.set("gateway_id", query.gateway_id);
    if (query.source) qs.set("source", query.source);
    if (query.decision) qs.set("decision", query.decision);
    if (query.agent_id) qs.set("agent_id", query.agent_id);
    if (query.principal) qs.set("principal", query.principal);
    if (query.since) qs.set("since", query.since);
    if (query.limit) qs.set("limit", String(query.limit));
    const q = qs.toString();
    return request<PolicyDecisionsResponse>(`${policyEnginePath(engineId)}/decisions${q ? `?${q}` : ""}`);
  },
  gatewayPolicyEngine: (gatewayId: string) => request<GatewayPolicyEngine>(gatewayPolicyEnginePath(gatewayId)),
  /** idempotent: changing the engine or the mode rewrites the bundle; the first attach also
   *  attaches the interceptor to that gateway */
  attachPolicyEngine: (gatewayId: string, input: GatewayPolicyEngineAttachRequest) =>
    request<GatewayPolicyEngine>(gatewayPolicyEnginePath(gatewayId), { method: "PUT", body: JSON.stringify(input) }),
  detachPolicyEngine: (gatewayId: string) =>
    request<GatewayPolicyEngine>(gatewayPolicyEnginePath(gatewayId), { method: "DELETE" }),
  policyChanges: (engineId: string) => request<PolicyChangesResponse>(`${policyEnginePath(engineId)}/changes`),
  policyEntities: (engineId: string, gatewayId?: string | null) =>
    request<PolicyEntities>(`${policyEnginePath(engineId)}/entities${gatewayId ? `?gateway_id=${encodeURIComponent(gatewayId)}` : ""}`),
  runCodeInterpreterDemo: (code: string) =>
    request<CodeInterpreterDemoResult>("/api/demos/code-interpreter", {
      method: "POST",
      body: JSON.stringify({ code }),
    }),
  browserDemoOptions: () =>
    request<BrowserDemoOptions>("/api/demos/browser/options"),
  runBrowserDemo: (input: BrowserDemoRequest) =>
    request<BrowserDemoResult>("/api/demos/browser", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  stopBrowserDemo: (sessionId: string) =>
    request<{
      session_id: string;
      stopped: boolean;
      profile_saved: boolean | null;
    }>(
      `/api/demos/browser/${encodeURIComponent(sessionId)}`,
      { method: "DELETE" },
    ),
  memoryOverview: () => request<MemoryOverview>("/api/memory/overview"),
  memoryActors: (nextToken?: string | null) =>
    request<MemoryPage<MemoryActor>>(
      `/api/memory/actors${memoryQuery({ next_token: nextToken })}`,
    ),
  memorySessions: (actorId: string, nextToken?: string | null) =>
    request<MemoryPage<MemorySessionRow>>(
      `/api/memory/sessions${memoryQuery({ actor_id: actorId, next_token: nextToken })}`,
    ),
  memoryEvents: (actorId: string, sessionId: string, nextToken?: string | null) =>
    request<MemoryPage<MemoryEvent>>(
      `/api/memory/events${memoryQuery({
        actor_id: actorId,
        session_id: sessionId,
        next_token: nextToken,
      })}`,
    ),
  memoryNamespaces: (actorId: string) =>
    request<{ items: MemoryNamespace[] }>(
      `/api/memory/namespaces${memoryQuery({ actor_id: actorId })}`,
    ),
  memoryRecords: (
    params: { namespace?: string; actor_id?: string; strategy_id?: string; include_superseded?: boolean },
    nextToken?: string | null,
  ) =>
    request<MemoryRecordPage>(
      `/api/memory/records${memoryQuery({
        ...params,
        // superseded / deleted / expired rows are hidden unless asked for
        include_superseded: params.include_superseded ? true : undefined,
        next_token: nextToken,
      })}`,
    ),
  memorySearchRecords: (input: MemorySearchInput) =>
    request<MemoryRecordPage>("/api/memory/records/search", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  /** `DELETE /api/memory/records/{id}?actor_id=` — the actor is mandatory:
   *  the backend confirms the record belongs to it (and to this workspace's store) before
   *  deleting. Admin, or the member whose own memory the actor is (`can_delete`). */
  memoryRecordDelete: (recordId: string, actorId: string) =>
    request<{
      record_id: string;
      actor_id: string;
      namespace: string | null;
      strategy_id: string | null;
      deleted: boolean;
    }>(
      `/api/memory/records/${encodeURIComponent(recordId)}${memoryQuery({ actor_id: actorId })}`,
      { method: "DELETE" },
    ),
  memoryResources: () => request<MemoryResourceList>("/api/memory/resources"),
  memoryResourceCreate: (input: MemoryResourceCreateInput) =>
    request<MemoryResourceDetail>("/api/memory/resources", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  memoryResource: (memoryId: string) =>
    request<MemoryResourceDetail>(
      `/api/memory/resources/${encodeURIComponent(memoryId)}`,
    ),
  memoryResourceUpdate: (memoryId: string, input: MemoryResourceUpdateInput) =>
    request<MemoryResourceDetail>(
      `/api/memory/resources/${encodeURIComponent(memoryId)}`,
      { method: "PUT", body: JSON.stringify(input) },
    ),
  memoryResourceDelete: (memoryId: string) =>
    request<{
      deleted: boolean;
      id: string;
      /** best-effort storage purges after the row is gone: `skipped` = re-run by hand */
      cleanup: { s3: "ok" | "skipped"; index: "ok" | "skipped" };
      cleanup_warnings: string[];
    }>(
      `/api/memory/resources/${encodeURIComponent(memoryId)}`,
      { method: "DELETE" },
    ),
  /** `POST /api/memory/resources/{id}/adopt` — administrator only: brings an
   *  existing account memory under this workspace's management. */
  memoryResourceAdopt: (memoryId: string) =>
    request<MemoryResourceDetail>(
      `/api/memory/resources/${encodeURIComponent(memoryId)}/adopt`,
      { method: "POST" },
    ),
  /** `GET /api/memory/extraction-jobs` — the newest long-term extraction jobs of one actor.
   *  Not listed as a page of its own; the long-term tab reads the newest ones to say why
   *  nothing was extracted when the latest attempt failed. */
  memoryExtractionJobs: (actorId: string, maxResults = 5) =>
    request<{ items: MemoryExtractionJob[]; next_token: string | null }>(
      `/api/memory/extraction-jobs?${new URLSearchParams({ actor_id: actorId, max_results: String(maxResults) })}`,
    ),
  onlineEvalReports: (configId: string) =>
    request<OnlineEvalReports>(`/api/eval/online/${encodeURIComponent(configId)}/reports`),
  onlineEvalReport: (configId: string, batchId: string) =>
    request<OnlineEvalReportDetail>(
      `/api/eval/online/${encodeURIComponent(configId)}/reports/${encodeURIComponent(batchId)}`,
    ),
  /** Starts an on-demand insights report over the config's sampled sessions
   *  in `range` (agent-owned insights configs only; queued like any run). */
  onlineEvalRunReport: (configId: string, range: OnlineEvalRange) =>
    request<OnlineEvalRunReportAck>(
      `/api/eval/online/${encodeURIComponent(configId)}/reports`,
      { method: "POST", body: JSON.stringify({ range }) },
    ),
  obsDashboard: (range: string, force = false) =>
    request<ObsDashboard>(`/api/observability/dashboard?${obsQuery(range, force)}`),
  obsTraces: (range: string, force = false) =>
    request<ObsTraces>(`/api/observability/traces?${obsQuery(range, force)}`),
  obsTrace: (traceId: string, range: string, force = false) =>
    request<ObsTraceDetail>(
      `/api/observability/traces/${encodeURIComponent(traceId)}?${obsQuery(range, force)}`,
    ),
  obsSessions: (range: string, force = false) =>
    request<ObsSessions>(`/api/observability/sessions?${obsQuery(range, force)}`),
  obsSession: (sessionId: string, range: string, force = false) =>
    request<ObsSessionDetail>(
      `/api/observability/sessions/${encodeURIComponent(sessionId)}?${obsQuery(range, force)}`,
    ),
  /** Conversation only, no span query — `agentId` attributes an unclaimed session,
   *  `since` (its first span) lets one with nothing in Memory read the agent's content logs. */
  obsSessionTranscript: (sessionId: string, agentId?: string | null, since?: string | null) => {
    const query = new URLSearchParams([...(agentId ? [["agent_id", agentId]] : []), ...(since ? [["since", since]] : [])]).toString();
    return request<ObsSessionTranscript>(
      `/api/observability/sessions/${encodeURIComponent(sessionId)}/transcript${query ? `?${query}` : ""}`,
    );
  },
  /** First input / last output of up to 20 sessions (`first` = the session list's
   *  first-span time) — one picker page per call; a read, POSTed for the body. */
  obsSessionPreviews: (sessions: { session_id: string; first: string | null }[], agentId?: string | null) =>
    request<{ previews: ObsSessionPreview[] }>("/api/observability/session-previews", {
      method: "POST",
      body: JSON.stringify({ sessions, ...(agentId ? { agent_id: agentId } : {}) }),
    }),
  obsEvaluateSession: (sessionId: string, body: ObsSessionScoreBody) =>
    request<ObsSessionScore>(
      `/api/observability/sessions/${encodeURIComponent(sessionId)}/evaluate`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  /* ── console V2 evaluation module ── */
  v2Datasets: () => request<{ datasets: V2Dataset[] }>("/api/eval/datasets"),
  v2CreateDataset: (body: V2DatasetCreate) =>
    request<V2Dataset>("/api/eval/datasets", { method: "POST", body: JSON.stringify(body) }),
  /** create from JSONL (one item per line; same caps as a create) */
  v2UploadDataset: (body: { name: string; description?: string; locale?: string; jsonl: string; agent_id?: string }) =>
    request<V2Dataset>("/api/eval/datasets/upload", { method: "POST", body: JSON.stringify(body) }),
  v2UpdateDataset: (id: string, body: V2DatasetUpdate) =>
    request<V2Dataset>(`/api/eval/datasets/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  v2DeleteDataset: (id: string) =>
    request<{ deleted: boolean }>(`/api/eval/datasets/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  /** Always the 202 job shape (`?sync=false`) — the console polls it to show progress. */
  v2DatasetFromSessionsJob: (body: V2FromSessionsBody) =>
    request<V2FromSessionsAccepted>("/api/eval/datasets/from-sessions?sync=false", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  v2FromSessionsJob: (jobId: string) => request<V2FromSessionsJob>(`/api/jobs/${encodeURIComponent(jobId)}`),
  /** The 201 shape: the server reads ≤ FROM_SESSIONS_SYNC_MAX sessions inside the request
   *  (above that it answers 202 — use `v2DatasetFromSessionsJob`). */
  v2DatasetFromSessions: (body: V2FromSessionsBody) =>
    request<V2FromSessionsResult>("/api/eval/datasets/from-sessions", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  v2Pipelines: () => request<{ pipelines: V2Pipeline[] }>("/api/eval/pipelines"),
  v2Pipeline: (id: string) =>
    request<V2Pipeline>(`/api/eval/pipelines/${encodeURIComponent(id)}`),
  v2CreatePipeline: (body: V2PipelineBody) =>
    request<V2Pipeline>("/api/eval/pipelines", { method: "POST", body: JSON.stringify(body) }),
  v2UpdatePipeline: (id: string, body: V2PipelineBody) =>
    request<V2Pipeline>(`/api/eval/pipelines/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  v2DeletePipeline: (id: string) =>
    request<{ deleted: boolean }>(`/api/eval/pipelines/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  v2RunPipeline: (id: string) =>
    request<V2Pipeline>(`/api/eval/pipelines/${encodeURIComponent(id)}/run`, { method: "POST" }),
  v2Evaluators: () =>
    request<{ evaluators: EvaluatorRow[]; builtin_count: number }>("/api/eval/evaluators"),
  v2Evaluator: (id: string) =>
    request<EvaluatorDetail>(`/api/eval/evaluators/${encodeURIComponent(id)}`),
  v2CreateEvaluator: (body: EvaluatorCreateBody) =>
    request<{ evaluator_id: string; arn: string; model_fallback?: JudgeModelFallback | null }>(
      "/api/eval/evaluators",
      {
        method: "POST",
        body: JSON.stringify(body),
      },
    ),
  v2UpdateEvaluator: (id: string, body: EvaluatorUpdateBody) =>
    request<EvaluatorDetail & { model_fallback?: JudgeModelFallback | null }>(`/api/eval/evaluators/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  v2DeleteEvaluator: (id: string) =>
    request<{ deleted: boolean }>(`/api/eval/evaluators/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  v2AgentLogStreams: (agentId: string, hours: number, q?: string) =>
    request<V2LogStreams>(
      `/api/eval/agents/${encodeURIComponent(agentId)}/log-streams?${new URLSearchParams({ hours: String(hours), ...(q ? { q } : {}) })}`,
    ),
  v2LogServices: (hours: number, logGroups: string[] = []) =>
    request<{ services: V2LogService[]; log_groups: string[]; hours: number }>(
      `/api/eval/log-services?${new URLSearchParams([["hours", String(hours)], ...logGroups.map((g) => ["log_group", g])])}`,
    ),
  v2LogGroups: (q?: string) =>
    request<{ log_groups: V2LogGroup[]; truncated: boolean }>(`/api/eval/log-groups${q ? `?${new URLSearchParams({ q })}` : ""}`),
  v2LogSessions: (serviceName: string, logGroups: string[], hours: number, q?: string) =>
    request<V2LogStreams>(
      `/api/eval/log-sessions?${new URLSearchParams([
        ["service_name", serviceName],
        ["hours", String(hours)],
        ...logGroups.map((g) => ["log_group", g]),
        ...(q ? [["q", q]] : []),
      ])}`,
    ),
  v2CreateRun: (body: V2RunCreate) =>
    request<EvaluationRunInfo>("/api/eval/runs", {
      method: "POST",
      body: JSON.stringify({ mode: "evaluators", wait_seconds: 180, ...body }),
    }),
  /** `scope` as for `listEvaluationRuns`: the configurations the caller created, or every
   *  one they may open. */
  v2OnlineConfigs: (scope?: "mine" | "all") =>
    request<{ configs: OnlineEvalConfigRow[]; total: number }>(
      `/api/eval/online${scope ? `?scope=${scope}` : ""}`,
    ),
  v2OnlineConfig: (id: string) =>
    request<OnlineEvalConfigRow>(`/api/eval/online/${encodeURIComponent(id)}`),
  v2CreateOnlineConfig: (body: OnlineEvalConfigCreate) =>
    request<OnlineEvalConfigRow>("/api/eval/online", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  v2OnlineAction: (id: string, action: "pause" | "resume") =>
    request<OnlineEvalConfigRow>(`/api/eval/online/${encodeURIComponent(id)}/${action}`, {
      method: "POST",
    }),
  v2DeleteOnlineConfig: (id: string) =>
    request<{ deleted: boolean }>(`/api/eval/online/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  /** Only changed fields travel; the backend merges them into the stored rule. */
  v2UpdateOnlineConfig: (id: string, body: OnlineEvalConfigPatch) =>
    request<OnlineEvalConfigRow>(`/api/eval/online/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  v2OnlineResults: (id: string, range: V2Range) =>
    request<OnlineEvalResults>(
      `/api/eval/online/${encodeURIComponent(id)}/results?range=${encodeURIComponent(range)}`,
    ),
};

// ---- V2 chat ----

/** `GET /api/chat/{agent_id}/memory?session_id=` — the session's memory rail. */
export interface ChatMemorySummary {
  event_count: number;
  records: { namespace: string; text: string }[];
  /** Compound `<agent_id>__<human>` partition the summary was read from — the
   *  id the Memory console keys on, so a deep link needs it verbatim. */
  actor_id?: string;
}

/** One normalized span of `GET /api/traces/{session_id}` (times relative to the
 *  earliest span, ms). */
export interface ChatTraceSpan {
  name: string;
  category: "model" | "tool" | "memory" | "policy" | "runtime" | "other";
  start_ms: number;
  duration_ms: number | null;
  trace_id?: string | null;
}

/** `GET /api/traces/{session_id}` — this chat session's spans, read through the same
 *  Logs Insights source as the Observability views. `cloudwatch_url` is a partition-aware
 *  Logs Insights deep link pre-filtered on the session; `unavailable_reason` is set
 *  (and the rail stays empty) when the query itself failed. */
export interface ChatTraceInfo {
  session_id?: string;
  span_count: number;
  spans: ChatTraceSpan[];
  cloudwatch_url: string;
  log_group?: string;
  log_groups?: string[];
  log_group_url?: string;
  lookback_hours?: number;
  unavailable_reason?: string | null;
}

/** One of the caller's `/v1` access credentials (`GET /api/auth/api-credentials`). Never the
 *  credential itself: what it is called, where it was asked from, when, and when it ends. */
export interface ApiCredentialInfo {
  id: string;
  /** what the person (console) or the program (pairing) called it */
  name: string;
  /** display only, e.g. `lpat_ab12…` */
  prefix: string;
  /** `console`: asked for on the API access page; `pairing`: a program asked and a person confirmed */
  origin: "console" | "pairing";
  /** the machine name the paired program REPORTED about itself (a claim) */
  client_host: string | null;
  /** the address the request came from, as the console saw it */
  workspace_id: string;
  user_id: string;
  /** the account's console name (the administrator's list of everyone's) */
  username: string | null;
  created_at: string;
  last_used_at: string | null;
  /** seven days after it was confirmed, or the account's own end */
  expires_at: string;
  /** when it ends unless it is used before then (three days after the last call) */
  idle_expires_at: string;
}

/** `POST /api/auth/api-credentials/collect` — the one answer that carries the credential. */
export interface IssuedApiCredential extends ApiCredentialInfo {
  token: string;
}

/** A credential of the caller's that an ADMINISTRATOR ended: what its owner reads. */
export interface ApiCredentialNotice {
  id: string;
  name: string;
  prefix: string;
  /** the administrator's user name */
  ended_by: string;
  ended_at: string;
}

export interface ApiCredentialList {
  credentials: ApiCredentialInfo[];
  /** the caller's own credentials an administrator ended in the last two weeks (never
   *  part of everybody's list) */
  ended_by_administrator?: ApiCredentialNotice[];
  /** false for the built-in administrator: it is nobody at the identity provider */
  available: boolean;
  reason: "no_identity" | null;
  policy: {
    ttl_seconds: number;
    idle_seconds: number;
    max_per_user: number;
    calls_per_minute: number;
  };
}

/** `GET /api/auth/pairings/{user_code}` — what a program that asks to be paired says about
 *  itself (`client_name`, `client_host`: claims) and what the console saw of its request. */
export interface ApiPairingInfo {
  user_code: string;
  client_name: string;
  client_host: string | null;
  requested_at: string;
  expires_at: string;
  /** how long the credential this confirmation hands over will last */
  credential_ttl_seconds: number;
}

/** A person's access credentials for `/v1` (`docs/cn/interfaces/api-access.md`). Asking for
 *  one and confirming a program's pairing both answer `{redirect}`: the identity provider's
 *  page where the person enters the password again — navigate there, do not fetch it. */
export const apiAccessApi = {
  list: (everyone = false) =>
    request<ApiCredentialList>(`/api/auth/api-credentials${everyone ? "?everyone=true" : ""}`),
  request: (name: string, workspaceId: string) =>
    request<{ redirect: string }>("/api/auth/api-credentials", {
      method: "POST",
      body: JSON.stringify({ name, workspace_id: workspaceId }),
    }),
  /** after the password page: the credential, once (409 when there is nothing to collect) */
  collect: () =>
    request<IssuedApiCredential>("/api/auth/api-credentials/collect", { method: "POST" }),
  remove: (id: string) =>
    request<{ deleted: boolean; credential_id: string }>(
      `/api/auth/api-credentials/${encodeURIComponent(id)}`, { method: "DELETE" },
    ),
  removeAll: () => request<{ deleted: number }>("/api/auth/api-credentials", { method: "DELETE" }),
  pairing: (userCode: string) =>
    request<ApiPairingInfo>(`/api/auth/pairings/${encodeURIComponent(userCode)}`),
  approve: (userCode: string, workspaceId: string) =>
    request<{ redirect: string }>(`/api/auth/pairings/${encodeURIComponent(userCode)}/approve`, {
      method: "POST",
      body: JSON.stringify({ workspace_id: workspaceId }),
    }),
  deny: (userCode: string) =>
    request<{ denied: boolean }>(`/api/auth/pairings/${encodeURIComponent(userCode)}/deny`, {
      method: "POST",
    }),
};

/** `GET /api/chat/{agent_id}/history?session_id=` — the rendered thread plus
 *  the console turn still running server-side (`live_turn`, additive).
 *  The answer carries the NEWEST 500 rows; `omitted` (additive) is how many
 *  earlier rows the conversation has before them. */
export interface ChatHistoryResponse {
  messages: ChatHistoryMessage[];
  omitted?: number;
  live_turn?: ChatLiveTurn | null;
  /** Additive: when the session was ended, else null — an ended session takes no
   *  further message (409 `chat.session_ended`), so the page offers a new one instead */
  ended_at?: string | null;
}

export const chatApi = {
  history: (agentId: string, sessionId: string) =>
    request<ChatHistoryResponse>(
      `/api/chat/${encodeURIComponent(agentId)}/history?session_id=${encodeURIComponent(sessionId)}`,
    ),
  memory: (agentId: string, sessionId: string) =>
    request<ChatMemorySummary>(
      `/api/chat/${encodeURIComponent(agentId)}/memory?session_id=${encodeURIComponent(sessionId)}`,
    ),
  /** `GET /api/traces/{session_id}` — the Inspector's trace rail (404 unless the
   *  session belongs to a chat session of this workspace). */
  trace: (sessionId: string) => request<ChatTraceInfo>(`/api/traces/${encodeURIComponent(sessionId)}`),
  /** `POST /api/chat/{agent_id}` — returns the raw SSE response (read it with
   *  `sseEvents`); a non-2xx answer throws with the localized envelope message. */
  stream: async (agentId: string, body: ChatRequest, signal?: AbortSignal): Promise<Response> => {
    const res = await fetch(`/api/chat/${encodeURIComponent(agentId)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal,
    });
    if (!res.ok) throw new Error(await responseMessage(res));
    return res;
  },
  /** `GET /api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stream?from=<seq>` —
   *  reattach to a console turn that runs (or ran) server-side: replays
   *  the events after `fromSeq`, tails the producer, ends with its terminal event. A
   *  non-2xx answer throws the envelope's `ApiError` (`chat.turn_not_found`,
   *  `chat.turn_not_yours`, `chat.session_not_found`, `chat.invalid_seq`). */
  reattach: async (
    agentId: string, sessionId: string, turn: number, fromSeq: number, signal: AbortSignal,
  ): Promise<Response> => {
    const path =
      `/api/chat/${encodeURIComponent(agentId)}/sessions/${encodeURIComponent(sessionId)}` +
      `/turns/${turn}/stream?from=${fromSeq}`;
    const res = await fetch(path, { method: "GET", signal });
    if (!res.ok) await parseResponse<unknown>(path, res); // throws the envelope's ApiError
    return res;
  },
  /** `POST /api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stop` — stop generating.
   *  The turn runs server-side whatever the browser does, so stopping is asked for:
   *  `stopping: true` when a running turn was told (its stream then ends with
   *  `done {stopped: true}`), `false` when it had already ended. Only the turn's sender. */
  stopTurn: (agentId: string, sessionId: string, turn: number) =>
    request<{ session_id: string; turn: number; stopping: boolean }>(
      `/api/chat/${encodeURIComponent(agentId)}/sessions/${encodeURIComponent(sessionId)}/turns/${turn}/stop`,
      { method: "POST" },
    ),
};

// ---- V2 knowledge bases ----
/* Typed wrappers for the managed-KB endpoints the V2 page binds to. A failure is an `ApiError`; a DELETE blocked by
 * mounted agents is `code === "kb.has_attached_agents"` with `detail.agents`. */
function kbPath(id: string, rest = ""): string {
  return `/api/knowledge-bases/${encodeURIComponent(id)}${rest}`;
}

export const v2KnowledgeApi = {
  list: () =>
    request<{ items: import("./knowledgeBases").KnowledgeBaseSummary[] }>("/api/knowledge-bases"),
  get: (id: string) => request<import("./knowledgeBases").KnowledgeBaseDetail>(kbPath(id)),
  /** 202 — the KB comes back while still CREATING; the backend finishes the data source. */
  create: (body: { name: string; description: string; source: import("./knowledgeBases").KBSourceBody }) =>
    request<import("./knowledgeBases").KnowledgeBaseDetail>("/api/knowledge-bases", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateDescription: (id: string, description: string) =>
    request<Record<string, unknown>>(kbPath(id), {
      method: "PATCH",
      body: JSON.stringify({ description }),
    }),
  remove: (id: string, force: boolean) =>
    request<import("./knowledgeBases").KnowledgeBaseDeleteResult>(
      `${kbPath(id)}?force=${force}`, { method: "DELETE" },
    ),
  uploadFiles: (id: string, files: File[]) => {
    const form = new FormData();
    for (const f of files) form.append("files", f);
    return requestForm<UploadFilesResult>(kbPath(id, "/files"), form);
  },
  /** Idempotent server-side for `upload` mode: a KB that already has an upload
   *  source answers it (200, `created: false`); a new one is 201 `created: true`. */
  addSource: (id: string, source: import("./knowledgeBases").KBSourceBody) =>
    request<Record<string, unknown>>(kbPath(id, "/data-sources"), {
      method: "POST",
      body: JSON.stringify(source),
    }),
  removeSource: (id: string, dsId: string) =>
    request<Record<string, unknown>>(kbPath(id, `/data-sources/${encodeURIComponent(dsId)}`), {
      method: "DELETE",
    }),
  /** `{full: true}` forces the full rebuild — every document re-chunked and
   *  re-embedded; without it the sync is incremental and sends no body. */
  sync: (id: string, dsId: string, opts?: { full?: boolean }) =>
    request<Record<string, unknown>>(kbPath(id, `/data-sources/${encodeURIComponent(dsId)}/sync`), {
      method: "POST",
      ...(opts?.full ? { body: JSON.stringify({ full: true }) } : {}),
    }),
  /** One token page of `ListKnowledgeBaseDocuments` (page_size 1–100). */
  documents: (id: string, dsId: string, pageSize: number, token: string | null) => {
    const qs = new URLSearchParams({ page_size: String(pageSize) });
    if (token) qs.set("token", token);
    return request<import("./knowledgeBases").KBDocumentPage>(
      kbPath(id, `/data-sources/${encodeURIComponent(dsId)}/documents?${qs.toString()}`),
    );
  },
  query: (id: string, text: string, numberOfResults: number) =>
    request<{ results: import("./knowledgeBases").QueryResultItem[] }>(kbPath(id, "/query"), {
      method: "POST",
      body: JSON.stringify({ text, number_of_results: numberOfResults }),
    }),
};
