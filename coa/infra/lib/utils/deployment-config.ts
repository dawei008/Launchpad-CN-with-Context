// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The deployment config (`/{prefix}/config` in SSM Parameter Store): parsing,
 * and the shape of its model-name fields.
 *
 * The model names are the names the model gateway serves. A field left out or
 * empty is unset, and the stack that reads it falls back to its built-in
 * default; `bin/app.ts` blocks the deployment of such a stack, because the
 * gateway does not have the built-in names.
 */

import type { SsmConfig } from "../types";

/** The SSM config keys that name a model. */
const MODEL_ID_CONFIG_KEYS = [
  "bedrockLlmModelId",
  "bedrockEmbedModelId",
  "bedrockInductionLlmModelId",
  "bedrockChatModelId",
  "bedrockGroundingLlmModelId",
] as const;

/**
 * Normalize the model-name fields before they reach the stacks. Empty values
 * are treated as unset, matching the runtime fallback used by Serve; non-empty
 * values containing whitespace are rejected rather than deployed as a name
 * the gateway cannot resolve.
 */
export function normalizeModelIdConfig(config: SsmConfig): SsmConfig {
  const normalized = { ...config };
  const values = normalized as Record<string, unknown>;
  for (const key of MODEL_ID_CONFIG_KEYS) {
    const value = values[key];
    if (value == null || value === "") {
      delete values[key];
      continue;
    }
    if (typeof value !== "string") {
      throw new Error(`${key} must be a string`);
    }
    if (value.trim() === "") {
      delete values[key];
      continue;
    }
    if (/\s/.test(value)) {
      throw new Error(`${key} must not contain whitespace`);
    }
  }
  return normalized;
}

/** Parse the SSM deployment config and validate the model-id field shapes. */
export function parseDeploymentConfig(
  raw: string,
  configParameterName: string,
): SsmConfig {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new Error(`SSM ${configParameterName} is not valid JSON (${msg})`);
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error(`SSM ${configParameterName} must contain a JSON object`);
  }
  try {
    return normalizeModelIdConfig(parsed as SsmConfig);
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new Error(
      `SSM ${configParameterName} contains invalid model configuration (${msg})`,
    );
  }
}
