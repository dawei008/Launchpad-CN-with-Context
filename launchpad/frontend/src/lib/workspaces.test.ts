import { describe, expect, it } from "vitest";
import { BOOTSTRAP_STAGES } from "./workspaces";

// Copied verbatim from backend `app/services/workspace_bootstrap.py::STAGE_ORDER`
// (`model-credential`, `memory` (the self-hosted Memory/KB substrate),
// `policy`; no cognito stage). The differential that
// reads the backend file is `backend/tests/consistency/test_surface_consistency.py`;
// this pin only guards the frontend constant against an accidental edit.
const BACKEND_STAGE_ORDER = [
  "validate-access",
  "iam",
  "model-credential",
  "storage",
  "codebuild",
  "gateway",
  "registry",
  "memory",
  "observability",
  "policy",
  "finalize",
];

describe("workspace bootstrap stages", () => {
  it("mirrors the backend STAGE_ORDER exactly", () => {
    expect(BOOTSTRAP_STAGES).toEqual(BACKEND_STAGE_ORDER);
  });
});
