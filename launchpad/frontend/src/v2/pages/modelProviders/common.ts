import {
  ApiError,
  type ModelCapabilitySource,
  type ModelProviderOut,
  type ModelRowKind,
  type ModelRowOut,
} from "../../../lib/api";
import type { TagTone } from "../../ui";

/** `?view=` sub-surfaces of the page (repo convention: query param, not nested routes). */
export type View = "providers" | "roles" | "workspaces" | "changes";
export const VIEWS: View[] = ["providers", "roles", "workspaces", "changes"];
/** a member reaches the providers view only — the platform roles, the per-workspace
 *  flag matrix and the journal are administrators' surfaces (the backend answers 403). */
// members see the Model roles tab read-only
export const MEMBER_VIEWS: View[] = ["providers", "roles"];

export function isView(value: string | null): value is View {
  return value !== null && (VIEWS as string[]).includes(value);
}

/** The `data-testid`-free scope badge tone: personal = outline, workspace = blue. */
export function scopeTone(scope: ModelProviderOut["scope"]): TagTone {
  return scope === "workspace" ? "blue" : "outline";
}

export const MODEL_KINDS: ModelRowKind[] = ["chat", "embedding"];

/** Mirrors the backend validators (the naming invariants). */
export const PROVIDER_NAME_RE = /^[a-z][a-z0-9-]{1,31}$/;
/** A parameter NAME: no path, no ARN. Which names this environment may read is the
 *  server's to say — its own `launchpad-<name>-<env>-api-key`, or the one parameter the
 *  deployment named for the model gateway's key; the console knows neither the
 *  environment's name nor that parameter. */
export const SSM_PARAMETER_RE = /^[A-Za-z0-9_.-]{1,128}$/;

/** The names the backend derives (`app/core/model_credential_names.py`): every model
 *  credential carries the environment's name, which the console does not know — `<env>`
 *  stands for it in hints and placeholders. The server decides: a name this environment
 *  may not read is 422 `model_provider.invalid_ssm_parameter`. */
export function defaultSsmParameter(name: string): string {
  return `launchpad-${name || "<name>"}-<env>-api-key`;
}

export function defaultCredentialProvider(name: string): string {
  return `launchpad-${name || "<name>"}-<env>`;
}

export function defaultIdPrefix(name: string): string {
  return `${name || "<name>"}.`;
}

/** `https://` + a hostname (no IP literal): the client-side half of the egress guard.
 *  There is no operator allowlist precondition: the server resolves the
 *  host before every request and refuses private / loopback / link-local / internal names; an
 *  operator lock-mode allowlist or denylist (config/launchpad.yaml) is a server setting the page
 *  cannot see and surfaces as 422 `model_provider.host_not_allowed`. */
export function baseUrlProblem(raw: string): "required" | "https" | "host" | null {
  const value = raw.trim();
  if (!value) return "required";
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    return "https";
  }
  if (url.protocol !== "https:") return "https";
  const host = url.hostname;
  if (!host || /^\d{1,3}(\.\d{1,3}){3}$/.test(host) || host.startsWith("[") || host === "localhost") return "host";
  return null;
}

export function endpointHost(url: string | null | undefined): string {
  if (!url) return "—";
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

export const SOURCE_TONE: Record<ModelCapabilitySource, TagTone> = {
  probed: "green",
  manual: "blue",
  unknown: "orange",
};

/** The capability chips of a model row, in display order. `key` is also the
 *  `capability_sources` key (`temperature` / `top_p` live under `inference_params`). */
export const CAPABILITY_KEYS = [
  "tools",
  "streaming",
  "vision",
  "documents",
  "temperature",
  "top_p",
  "default_max_tokens",
  "max_output_tokens",
  "default_judge_max_tokens",
  "embedding_dimension",
] as const;
export type CapabilityKey = (typeof CAPABILITY_KEYS)[number];

export function capabilityValue(model: ModelRowOut, key: CapabilityKey): boolean | number | null {
  switch (key) {
    case "temperature":
      return model.inference_params?.temperature ?? null;
    case "top_p":
      return model.inference_params?.top_p ?? null;
    default:
      return model[key] ?? null;
  }
}

/** Chips that make sense for a row kind: an embedding row has no tools / params / budgets. */
export function capabilityKeysFor(kind: ModelRowKind): CapabilityKey[] {
  return kind === "embedding"
    ? ["embedding_dimension"]
    : CAPABILITY_KEYS.filter((key) => key !== "embedding_dimension");
}

/** Per-field provenance; a missing entry inherits the row's `source`. */
export function fieldSource(model: ModelRowOut, key: CapabilityKey): ModelCapabilitySource {
  return model.capability_sources?.[key] ?? model.source ?? "manual";
}

export interface Referrer {
  kind: string;
  id: string;
  name?: string | null;
}

/** The referrers a 409 `model.in_use` / `model_provider.in_use` lists in `detail`
 *  (`{referrers: [{kind, id, name}]}`; a bare list and `{agents: [...]}` are tolerated). */
export function referrersFromError(err: unknown): Referrer[] {
  if (!(err instanceof ApiError)) return [];
  const detail = err.detail as unknown;
  const raw: unknown = Array.isArray(detail)
    ? detail
    : detail && typeof detail === "object"
      ? ((detail as { referrers?: unknown }).referrers ??
        Object.entries(detail as Record<string, unknown>)
          .filter(([, v]) => Array.isArray(v))
          .flatMap(([k, v]) => (v as unknown[]).map((item) => ({ kind: k.replace(/s$/, ""), item }))))
      : null;
  if (!Array.isArray(raw)) return [];
  return raw
    .map((entry): Referrer | null => {
      if (typeof entry === "string") return { kind: "agent", id: entry };
      if (!entry || typeof entry !== "object") return null;
      const wrapped = entry as { kind?: string; item?: unknown; id?: string; name?: string | null };
      const item = (wrapped.item ?? entry) as { kind?: string; id?: string; name?: string | null };
      if (typeof item === "string") return { kind: wrapped.kind ?? "agent", id: item };
      if (!item.id) return null;
      return { kind: item.kind ?? wrapped.kind ?? "agent", id: item.id, name: item.name ?? null };
    })
    .filter((r): r is Referrer => r !== null);
}

/** `detail.roles[].role` of a 409 `model_provider.in_use` — the platform roles holding it. */
export function rolesFromError(err: unknown): string[] {
  if (!(err instanceof ApiError)) return [];
  const roles = (err.detail as { roles?: unknown } | null)?.roles;
  return Array.isArray(roles) ? roles.map((r) => (r as { role?: string }).role ?? "").filter(Boolean) : [];
}

/** the system presets (agents with a `system_key`) among `detail.agents`. */
export function presetsFromError(err: unknown): string[] {
  if (!(err instanceof ApiError)) return [];
  const agents = (err.detail as { agents?: unknown } | null)?.agents;
  return Array.isArray(agents)
    ? agents.filter((a) => (a as { system_key?: string | null }).system_key).map((a) => (a as { name?: string; system_key?: string }).name ?? (a as { system_key?: string }).system_key ?? "")
    : [];
}

export function isInUse(err: unknown): boolean {
  return err instanceof ApiError && (err.code === "model.in_use" || err.code === "model_provider.in_use");
}

/** A server without the probe / credential handlers answers 501 on those routes. */
export function isProbeUnavailable(err: unknown): boolean {
  return (
    err instanceof ApiError &&
    (err.code === "model_providers.probe_unavailable" ||
      err.code === "model_providers.credential_unavailable" ||
      err.code === "http.501")
  );
}

export function isProbeFailed(err: unknown): boolean {
  return err instanceof ApiError && err.code === "model.probe_failed";
}

/** Console link to the surface a referrer lives on. */
export function referrerLink(ref: Referrer): string {
  switch (ref.kind) {
    case "evaluator":
      return `/v2/eval/evaluators?view=detail&id=${encodeURIComponent(ref.id)}`;
    case "setting":
      return "/v2/eval/evaluators";
    default:
      return `/v2/agents?view=detail&id=${encodeURIComponent(ref.id)}`;
  }
}

export function providerOf(providers: ModelProviderOut[], id: string | null): ModelProviderOut | undefined {
  return providers.find((p) => p.id === id);
}

/** Journal summary: keys whose value differs between `before` and `after` (either side may be null). */
export function changedKeys(before: Record<string, unknown> | null, after: Record<string, unknown> | null): string[] {
  const keys = new Set([...Object.keys(before ?? {}), ...Object.keys(after ?? {})]);
  return [...keys].filter((k) => JSON.stringify(before?.[k] ?? null) !== JSON.stringify(after?.[k] ?? null)).sort();
}

/** Numeric form input → integer or null (blank). */
export function intOrNull(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const n = Math.round(Number(trimmed));
  return Number.isFinite(n) && n > 0 ? n : null;
}

/** Credential status of a provider card: configured · missing. */
export type CredentialStatus = "configured" | "missing";

export function credentialStatus(p: ModelProviderOut): CredentialStatus {
  return p.configured || !!p.key_last4 ? "configured" : "missing";
}

/** the last four characters of a key typed in the console, if any. */
export function keyLast4(p: ModelProviderOut): string | null {
  return p.key_last4 ?? null;
}

/** The kinds of probe failure the console has copy for (`modelProviders.probe.error.*`). */
const PROBE_ERROR_KINDS = ["credential_unavailable", "auth_failed"] as const;
export type ProbeErrorKind = (typeof PROBE_ERROR_KINDS)[number];

/**
 * A probe's `error` begins with what kind of failure it is (`credential_unavailable: …`,
 * `auth_failed: …`, `services/model_probe.py`), followed by a sentence written for the
 * backend's log. For the kinds a person can act on in the console the page words the
 * failure itself; `detail` is what the provider answered, where that helps.
 */
export function probeErrorParts(error: string): { kind: ProbeErrorKind | null; detail: string } {
  for (const kind of PROBE_ERROR_KINDS) {
    if (error === kind) return { kind, detail: "" };
    if (error.startsWith(`${kind}: `)) return { kind, detail: error.slice(kind.length + 2) };
  }
  return { kind: null, detail: error };
}

/** What a failed probe reads as. The log sentence of a missing key is not shown: it names
 *  a page and a parameter where the card has "enter key". */
export function probeErrorText(t: (key: string) => string, error: string): string {
  const { kind, detail } = probeErrorParts(error);
  if (kind === "credential_unavailable") return t("modelProviders.probe.error.credential_unavailable");
  if (kind === "auth_failed") return `${t("modelProviders.probe.error.auth_failed")} ${detail}`.trim();
  return detail;
}
