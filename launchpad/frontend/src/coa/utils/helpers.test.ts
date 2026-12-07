// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { S3_ARN_RE } from "./helpers";

describe("S3_ARN_RE", () => {
  it("accepts a commercial-partition bucket ARN", () => {
    expect(S3_ARN_RE.test("arn:aws:s3:::my-bucket")).toBe(true);
  });

  it("accepts a China-partition bucket ARN", () => {
    expect(S3_ARN_RE.test("arn:aws-cn:s3:::my-bucket")).toBe(true);
  });

  it("rejects an unknown partition, a key suffix and a non-ARN", () => {
    expect(S3_ARN_RE.test("arn:aws-xx:s3:::my-bucket")).toBe(false);
    expect(S3_ARN_RE.test("arn:aws:s3:::my-bucket/key")).toBe(false);
    expect(S3_ARN_RE.test("my-bucket")).toBe(false);
  });
});
