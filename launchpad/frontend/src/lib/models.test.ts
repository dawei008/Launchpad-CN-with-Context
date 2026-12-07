import { afterEach, describe, expect, it } from "vitest";
import * as models from "./models";
import { resetModelDefaultsForTests } from "./model-defaults";

afterEach(() => {
  models._resetModelCatalog();
  resetModelDefaultsForTests();
});

describe("nothing is built in", () => {
  it("starts with an empty catalog: no model, no provider, no default", () => {
    models._resetModelCatalog();
    expect(models.MODEL_CATALOG).toEqual([]);
    expect(models.ALLOWED_MODEL_IDS).toEqual([]);
    expect(models.MODEL_PROVIDERS).toEqual({});
    expect(models.modelOptionsFor()).toEqual([]);
    expect(models.judgeModelOptions()).toEqual([]);
    // the picker seed is "unset", never an id that does not exist
    expect(models.defaultModelFor()).toBe("");
  });

  it("treats an id that is not registered as custom and exports no source / region helpers", () => {
    expect(models.isCustomModelId("global.anthropic.claude-sonnet-5")).toBe(true);
    for (const gone of ["DEFAULT_MODEL_SOURCE", "SPEC_DEFAULT_MODEL_ID", "SPEC_DEFAULT_MODEL_REGION",
      "REASONING_EFFORTS", "supportsReasoningEffort", "providerBadgeKey"]) {
      expect(gone in models).toBe(false);
    }
    expect(Object.keys(models).some((k) => /mantle|converse/i.test(k))).toBe(false);
  });
});

describe("live catalog from /api/capabilities", () => {
  const rows = [
    { model_id: "litellm.zai-org/GLM-5.3", label: "GLM-5.3 (LiteLLM)", provider: "litellm",
      provider_kind: "openai_compatible" as const, provider_label: "LiteLLM", tools: true, default: true },
    { model_id: "litellm.Qwen/Qwen3-8B", label: "Qwen3-8B (LiteLLM)", provider: "litellm",
      provider_kind: "openai_compatible" as const, provider_label: "LiteLLM", tools: false },
  ];

  it("merges the server rows once, in the server's order", () => {
    models.applyModelCatalog(rows);
    models.applyModelCatalog(rows); // idempotent
    expect(models.ALLOWED_MODEL_IDS).toEqual(["litellm.zai-org/GLM-5.3", "litellm.Qwen/Qwen3-8B"]);
    const row = models.modelOption("litellm.zai-org/GLM-5.3");
    expect(row?.provider_kind).toBe("openai_compatible");
    expect(row?.provider_label).toBe("LiteLLM");
    // agents get only tool-capable rows; judges the whole catalog
    expect(models.modelOptionsFor().map((o) => o.model_id)).toEqual(["litellm.zai-org/GLM-5.3"]);
    expect(models.judgeModelOptions().map((o) => o.model_id)).toContain("litellm.Qwen/Qwen3-8B");
    expect(models.isCustomModelId("litellm.Qwen/Qwen3-8B")).toBe(false);
    expect(models.defaultModelFor()).toBe("litellm.zai-org/GLM-5.3");
    models._resetModelCatalog();
    expect(models.ALLOWED_MODEL_IDS).toEqual([]);
  });

  it("seeds the configured agent default when it is offered and available", () => {
    models.applyModelCatalog([
      rows[0],
      { model_id: "litellm.kimi-k3", label: "Kimi K3", provider: "litellm",
        provider_kind: "openai_compatible" as const, provider_label: "LiteLLM", tools: true },
    ]);
    resetModelDefaultsForTests({ agent_default: "litellm.kimi-k3" });
    expect(models.defaultModelFor()).toBe("litellm.kimi-k3");
    // a configured id the catalog does not offer is never seeded
    resetModelDefaultsForTests({ agent_default: "gone.model" });
    expect(models.defaultModelFor()).toBe("litellm.zai-org/GLM-5.3");
  });
});

describe("unconfigured provider models", () => {
  const providers = {
    litellm: { kind: "openai_compatible" as const, label: "LiteLLM", configured: false,
      ssm_parameter: "launchpad-litellm-api-key", api_key_env: "LAUNCHPAD_LITELLM_API_KEY" },
    modelgw: { kind: "openai_compatible" as const, label: "Model Gateway", configured: true,
      ssm_parameter: "launchpad-modelgw-api-key" },
  };
  const rows = [
    { model_id: "litellm.zai-org/GLM-5.3", label: "GLM-5.3 (LiteLLM)", provider: "litellm",
      provider_kind: "openai_compatible" as const, provider_label: "LiteLLM", tools: true, available: false },
    { model_id: "modelgw.glm-5.3", label: "GLM 5.3", provider: "modelgw",
      provider_kind: "openai_compatible" as const, provider_label: "Model Gateway", tools: true, available: true },
  ];

  it("carries the flag, names the SSM parameter and never defaults to an unavailable row", () => {
    models.applyModelCatalog(rows, providers);
    expect(models.modelOption("litellm.zai-org/GLM-5.3")?.available).toBe(false);
    expect(models.isModelAvailable("litellm.zai-org/GLM-5.3")).toBe(false);
    expect(models.isModelAvailable("modelgw.glm-5.3")).toBe(true);
    expect(models.isModelAvailable("legacy.custom")).toBe(true); // the backend's catalog check refuses it
    expect(models.MODEL_PROVIDERS.litellm).toEqual({
      kind: "openai_compatible", label: "LiteLLM", configured: false,
      ssm_parameter: "launchpad-litellm-api-key",
    });
    expect(models.modelUnavailableReason("litellm.zai-org/GLM-5.3")).toEqual({
      provider: "LiteLLM", parameter: "launchpad-litellm-api-key",
    });
    expect(models.modelUnavailableReason("modelgw.glm-5.3")).toBeNull();
    expect(models.modelUnavailableReason("legacy.custom")).toBeNull();
    // the unavailable row stays listed (disabled by the pickers), the default skips it
    expect(models.modelOptionsFor().map((o) => o.model_id)).toContain("litellm.zai-org/GLM-5.3");
    expect(models.defaultModelFor()).toBe("modelgw.glm-5.3");
    const row = models.modelOption("litellm.zai-org/GLM-5.3")!;
    expect(models.modelOptionLabel(row, "not configured")).toBe("GLM-5.3 (LiteLLM) · not configured");
    expect(models.modelOptionLabel(row, "not configured", true)).toBe("GLM-5.3 (LiteLLM) · litellm.zai-org/GLM-5.3 · not configured");
    expect(models.modelOptionLabel(models.modelOption("modelgw.glm-5.3")!, "not configured")).toBe("GLM 5.3");
    models._resetModelCatalog();
    expect(models.MODEL_PROVIDERS).toEqual({});
  });

  it("falls back to the first row when none is available and treats an older server as available", () => {
    models.applyModelCatalog([rows[0], { ...rows[1], available: false }], providers);
    expect(models.defaultModelFor()).toBe("litellm.zai-org/GLM-5.3");
    models._resetModelCatalog();
    // an older server: no `available`, no `model_providers` → nothing is disabled
    models.applyModelCatalog([{ ...rows[0], available: undefined }]);
    expect(models.isModelAvailable("litellm.zai-org/GLM-5.3")).toBe(true);
    expect(models.modelUnavailableReason("litellm.zai-org/GLM-5.3")).toBeNull();
    // the provider row without the flag is configured
    models.applyModelCatalog([], { litellm: { kind: "openai_compatible", label: "LiteLLM" } });
    expect(models.MODEL_PROVIDERS.litellm.configured).toBe(true);
    expect(models.MODEL_PROVIDERS.litellm.ssm_parameter).toBe("launchpad-litellm-<env>-api-key");
  });
});

describe("additive catalog keys", () => {
  it("carries source / kind onto the merged option and leaves older servers alone", () => {
    models.applyModelCatalog(
      [
        { model_id: "litellm.glm-5.3", label: "GLM 5.3", provider: "litellm", provider_kind: "openai_compatible",
          provider_label: "LiteLLM", tools: true, source: "manual", kind: "chat", enabled: true },
        { model_id: "litellm.Qwen/Qwen3-8B", label: "Qwen3-8B", provider: "litellm",
          provider_kind: "openai_compatible", provider_label: "LiteLLM", tools: true, source: "probed", kind: "chat" },
        { model_id: "litellm.kimi-k3", label: "Kimi K3", provider: "litellm", provider_kind: "openai_compatible",
          provider_label: "LiteLLM", tools: true },
      ],
      { litellm: { kind: "openai_compatible", label: "LiteLLM", configured: true, id: "mp_sf", enabled: true, probe_state: "ok" } },
    );
    expect(models.modelOption("litellm.glm-5.3")?.source).toBe("manual");
    expect(models.modelOption("litellm.Qwen/Qwen3-8B")?.source).toBe("probed");
    expect(models.modelOption("litellm.Qwen/Qwen3-8B")?.kind).toBe("chat");
    expect(models.modelOption("litellm.kimi-k3")?.source).toBeUndefined();
    expect(models.modelOptionsFor().map((o) => o.model_id)).toEqual([
      "litellm.glm-5.3", "litellm.Qwen/Qwen3-8B", "litellm.kimi-k3",
    ]);
    expect(models.isModelAvailable("litellm.Qwen/Qwen3-8B")).toBe(true);
  });
});
