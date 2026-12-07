/**
 * The console a run drives — named explicitly, never defaulted.
 *
 * One account can hold several environments, a frozen one among them, so no config falls
 * back to an address. Every config, the smoke script and
 * the combination suites go through `requireBaseUrl`: no `LAUNCHPAD_E2E_BASE_URL` → the
 * run stops before a browser or a request exists.
 *
 * A frozen environment's address is not in the repository. Record it
 * once on the machine that runs the suites as `LAUNCHPAD_E2E_FROZEN_HOSTS` (comma or space
 * separated hosts): a base URL on one of them is refused as well.
 *
 * Dependency-free so `cn/target.unit.test.ts` (node:test) can exercise it hermetically.
 */

/** A documentation address: a placeholder for a host, never a console. */
export const PLACEHOLDER_HOSTS: readonly string[] = ["198.51.100.10"];

export const BASE_URL_VAR = "LAUNCHPAD_E2E_BASE_URL";
export const FROZEN_HOSTS_VAR = "LAUNCHPAD_E2E_FROZEN_HOSTS";

export function frozenHosts(env: Record<string, string | undefined> = process.env): string[] {
  return (env[FROZEN_HOSTS_VAR] ?? "").split(/[\s,]+/).map((h) => h.trim().toLowerCase()).filter(Boolean);
}

/** `LAUNCHPAD_E2E_BASE_URL` without a trailing slash, or an Error naming what to set. */
export function requireBaseUrl(env: Record<string, string | undefined> = process.env): string {
  const raw = (env[BASE_URL_VAR] ?? "").trim();
  if (!raw) {
    throw new Error(`${BASE_URL_VAR} is not set: name the console under test explicitly (https://<host>:8443). There is no default target.`);
  }
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    throw new Error(`${BASE_URL_VAR} is not a URL: ${raw}`);
  }
  if (url.protocol !== "https:" && url.protocol !== "http:") {
    throw new Error(`${BASE_URL_VAR} must be an http(s) origin: ${raw}`);
  }
  const host = url.hostname.toLowerCase();
  if (PLACEHOLDER_HOSTS.includes(host)) {
    throw new Error(`${BASE_URL_VAR} is the placeholder address ${host}: name the real console under test.`);
  }
  if (frozenHosts(env).includes(host)) {
    throw new Error(`${BASE_URL_VAR} points at ${host}, which ${FROZEN_HOSTS_VAR} lists as a frozen environment: these suites create and delete real resources and must not run against it.`);
  }
  return raw.replace(/\/+$/, "");
}

export const OUT_DIR_VAR = "E2E_COMBO_OUT";

/** `E2E_COMBO_OUT` — the directory the combination suites write their evidence to. REQUIRED: there is no default. */
export function requireOutDir(env: Record<string, string | undefined> = process.env): string {
  const dir = (env[OUT_DIR_VAR] ?? "").trim();
  if (!dir) {
    throw new Error(`${OUT_DIR_VAR} is not set: name the directory the combination suites write their evidence to. There is no default.`);
  }
  return dir;
}

// ── the environment's credential names ───────────────────────────────────────────────
// The console lists what is in the account's ONE Identity vault, and an environment whose
// names carry no suffix keeps its credentials there too. A suite that looks for
// an unsuffixed `launchpad-<provider>` (or matches it loosely) finds — or binds a target to —
// that environment's credential. Every credential name a suite uses is therefore derived
// from the environment under test, with the same rules as the backend
// (`backend/app/core/model_credential_names.py`, `connection_names.py`), and matched exactly.

/**
 * The console's built-in (break-glass) administrator — `core/config.BUILTIN_ADMIN_USERNAME`
 * in the backend. Not `admin`: that is a person, the identity provider's first
 * administrator, who signs in through unified sign-in.
 */
export const BUILTIN_ADMIN_USERNAME = "local-admin";

/** The built-in administrator's name the suites sign in with (`LAUNCHPAD_E2E_USERNAME` overrides). */
export function builtinAdminUsername(env: Record<string, string | undefined> = process.env): string {
  return env.LAUNCHPAD_E2E_USERNAME || BUILTIN_ADMIN_USERNAME;
}

export const ENV_NAME_VAR = "LAUNCHPAD_E2E_ENV_NAME";
/** The names of an environment without a name: refused. */
export const FROZEN_ENV_NAMES: readonly string[] = ["", "default"];

/** `LAUNCHPAD_E2E_ENV_NAME` — the name of the environment under test (its `EnvName`). */
export function requireEnvName(env: Record<string, string | undefined> = process.env): string {
  const name = (env[ENV_NAME_VAR] ?? "").trim();
  if (FROZEN_ENV_NAMES.includes(name)) {
    throw new Error(`${ENV_NAME_VAR} is ${name ? `"${name}"` : "not set"}: name the environment under test (its EnvName, e.g. v3). Credential names carry it; there is no default and the frozen environments are refused.`);
  }
  if (!/^[a-z][a-z0-9]{0,2}$/.test(name)) {
    throw new Error(`${ENV_NAME_VAR} must be 1-3 lowercase letters or digits: ${name}`);
  }
  return name;
}

/** Identity API-key provider of a model provider: `launchpad-<provider>-<env>`. */
export function modelCredential(provider: string, envName: string = requireEnvName()): string {
  return `launchpad-${provider}-${envName}`;
}

/** SSM parameter holding a model provider's key: `launchpad-<provider>-<env>-api-key`. */
export function modelKeyParameter(provider: string, envName: string = requireEnvName()): string {
  return `${modelCredential(provider, envName)}-api-key`;
}

export const MODEL_PROVIDER_VAR = "LAUNCHPAD_E2E_MODEL_PROVIDER";
export const MODEL_VAR = "LAUNCHPAD_E2E_MODEL";
export const MODEL_ALT_VAR = "LAUNCHPAD_E2E_MODEL_ALT";

/**
 * `LAUNCHPAD_E2E_MODEL_PROVIDER` — the name of the model provider (the model gateway an
 * administrator registered, e.g. `litellm`) the environment under test runs on. Nothing is
 * built in, so there is no default.
 */
export function gatewayProvider(env: Record<string, string | undefined> = process.env): string {
  const name = (env[MODEL_PROVIDER_VAR] ?? "").trim();
  if (!name) {
    throw new Error(`${MODEL_PROVIDER_VAR} is not set: name the model provider registered in the environment under test (e.g. litellm). No provider is built in, so there is no default.`);
  }
  if (!/^[a-z][a-z0-9-]{0,31}$/.test(name)) {
    throw new Error(`${MODEL_PROVIDER_VAR} must be a provider name (lowercase letters, digits, dashes): ${name}`);
  }
  return name;
}

/** The Identity credential of that provider in the environment under test. */
export function gatewayCredential(envName: string = requireEnvName(), env: Record<string, string | undefined> = process.env): string {
  return modelCredential(gatewayProvider(env), envName);
}

/**
 * A chat model id of the environment's catalog (`<provider>.<model name>`), named by the run:
 * `LAUNCHPAD_E2E_MODEL` (the one the suites judge and deploy with) or `LAUNCHPAD_E2E_MODEL_ALT`
 * (a second registered model). No model is built in, so there is no default.
 */
export function catalogModel(variable: string = MODEL_VAR, env: Record<string, string | undefined> = process.env): string {
  const id = (env[variable] ?? "").trim();
  if (!id) {
    throw new Error(`${variable} is not set: name a chat model registered in the environment under test (its id on Settings → Model Providers). No model is built in, so there is no default.`);
  }
  return id;
}

export const GATEWAY_TARGET_VAR = "LAUNCHPAD_E2E_GATEWAY_TARGET";
export const TOOL_QUESTION_VAR = "LAUNCHPAD_E2E_TOOL_QUESTION";
export const TOOL_EXPECT_VAR = "LAUNCHPAD_E2E_TOOL_EXPECT";

/**
 * `LAUNCHPAD_E2E_GATEWAY_TARGET` — the target on the environment's gateway the suites attach
 * as "a tool an agent can call" (for example the COA target). The platform ships no tool of
 * its own, so there is no default; its tools are listed and called as `<target>___<tool>`.
 */
export function gatewayTarget(env: Record<string, string | undefined> = process.env): string {
  const name = (env[GATEWAY_TARGET_VAR] ?? "").trim();
  if (!name) {
    throw new Error(`${GATEWAY_TARGET_VAR} is not set: name a target that is on the gateway of the environment under test and APPROVED in its Registry (e.g. the COA target). No tool is built in, so there is no default.`);
  }
  if (!/^([0-9a-zA-Z][-]?){1,100}$/.test(name)) {
    throw new Error(`${GATEWAY_TARGET_VAR} must be a gateway target name (letters, digits, single dashes): ${name}`);
  }
  return name;
}

/**
 * What the suites ask that target and what the answer must contain: `LAUNCHPAD_E2E_TOOL_QUESTION`
 * (a question only the target's tools can answer, for the account the suite signs in as) and
 * `LAUNCHPAD_E2E_TOOL_EXPECT` (text of the tool's result that a right answer repeats). Both
 * are the environment's own data, so there is no default.
 */
export function toolQuestion(env: Record<string, string | undefined> = process.env): string {
  return named(TOOL_QUESTION_VAR, "a question only the tools of the gateway target can answer", env);
}

export function toolExpect(env: Record<string, string | undefined> = process.env): string {
  return named(TOOL_EXPECT_VAR, "text from the tool's result that the answer to the tool question must contain", env);
}

function named(variable: string, what: string, env: Record<string, string | undefined>): string {
  const value = (env[variable] ?? "").trim();
  if (!value) {
    throw new Error(`${variable} is not set: give ${what}. It is the data of the environment under test, so there is no default.`);
  }
  return value;
}

/** The provider name the console gives a Connection typed as `name`: `lpconn-<env>-<name>`. */
export function connectionName(name: string, envName: string = requireEnvName()): string {
  const prefix = `lpconn-${envName}-`;
  return name.startsWith(prefix) ? name : `${prefix}${name}`;
}

/** `text` as a RegExp that matches it exactly (for `getByRole(..., { name })`). */
export function exactly(text: string): RegExp {
  return new RegExp(`^${text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}$`);
}
