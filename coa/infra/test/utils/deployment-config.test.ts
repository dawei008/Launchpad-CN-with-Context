// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import {
  normalizeModelIdConfig,
  parseDeploymentConfig,
} from "../../lib/utils/deployment-config";

describe("deployment config parsing", () => {
  const PARAM = "/coa/config";

  it("removes empty model IDs before the config reaches the stacks", () => {
    expect(
      normalizeModelIdConfig({
        bedrockLlmModelId: "",
        bedrockEmbedModelId: " ",
        bedrockChatModelId: "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
      }),
    ).toEqual({
      bedrockChatModelId: "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
    });
  });

  it.each([
    ["not JSON", "{"],
    ["a non-object root", "[]"],
    ["a non-string model id", '{"bedrockLlmModelId":42}'],
    [
      "whitespace in a model id",
      '{"bedrockLlmModelId":"us.anthropic. claude-sonnet-5"}',
    ],
  ])("rejects %s", (_case, raw) => {
    expect(() => parseDeploymentConfig(raw, PARAM)).toThrow(PARAM);
  });

  it("preserves unrelated deployment settings", () => {
    expect(
      parseDeploymentConfig(
        '{"bedrockLlmModelId":"","customDomain":"example.com"}',
        PARAM,
      ),
    ).toEqual({ customDomain: "example.com" });
  });
});
