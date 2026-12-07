// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as fs from "fs";
import * as path from "path";
import * as shared from "@coa/shared";
import { MODEL_NAME_NOT_CONFIGURED } from "../lib/constants";

/**
 * There is no built-in model name anywhere: the deployment configuration
 * names every model, and a stack synthesized without it carries a placeholder
 * that is not a model name (and is not deployed, see bin/app.ts). These tests
 * keep a built-in default out of the places that name a model.
 */

const REPO = path.join(__dirname, "..", "..");
const read = (...p: string[]) => fs.readFileSync(path.join(REPO, ...p), "utf8");

describe("no built-in model name", () => {
  it("the shared TypeScript package exports no default model id", () => {
    expect(Object.keys(shared).filter((name) => /MODEL_ID/.test(name))).toEqual(
      [],
    );
  });

  it("the placeholder a stack carries without configuration is not a model name", () => {
    expect(MODEL_NAME_NOT_CONFIGURED).toBe("model-name-not-configured");
  });

  it.each([
    ["libs/common/src/coa_common/constants.py", /DEFAULT_EMBED_MODEL_ID/],
    [
      "libs/common/src/coa_common/bedrock.py",
      /FALLBACK_CHAT_MODEL_ID|DEFAULT_MODEL_ID/,
    ],
    [
      "packages/context-manager/src/coa_serve/config.py",
      /os\.environ\.get\("BEDROCK_MODEL_ID",\s*"[^"]+"\)/,
    ],
    [
      "packages/ontology-engine/src/coa_ontology/main.py",
      /os\.getenv\("(LLM_MODEL_ID|DESCRIPTION_LLM_MODEL_ID|BEDROCK_EMBED_MODEL_ID)",\s*"[^"]+"\)/,
    ],
  ])("%s holds no fallback model name", (file, pattern) => {
    expect(read(...file.split("/"))).not.toMatch(pattern);
  });
});
