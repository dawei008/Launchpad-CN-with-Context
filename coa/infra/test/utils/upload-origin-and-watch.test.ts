// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The buckets pages upload into directly: which origin's pages may, and what
 * bounds what they leave there.
 */

import * as cdk from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as fs from "fs";
import * as path from "path";
import { requireUploadOrigin } from "../../lib/utils/upload-origin";
import { watchUploads } from "../../lib/utils/upload-watch";

const LIB = path.resolve(__dirname, "../../lib");
const UPLOAD_STACKS = [
  "stacks/foundation/storage-stack.ts",
  "stacks/services/metric-service-stack.ts",
  "stacks/services/sources-stack.ts",
];

describe("requireUploadOrigin", () => {
  it.each([
    "https://203.0.113.20:8443",
    "https://console.example.com",
    "https://console.example.com:8443",
    "http://localhost:5173",
    "http://localhost",
  ])("takes one origin: %s", (origin) => {
    expect(requireUploadOrigin(origin, "T")).toBe(origin);
  });

  it("passes a deploy-time value through: it cannot be inspected at synth", () => {
    const token = cdk.Fn.importValue("ConsoleOrigin");
    expect(requireUploadOrigin(token, "T")).toBe(token);
  });

  it.each([
    [undefined, /is required/],
    ["", /is required/],
    ["*", /must be one origin/],
    ["https://*", /must be one origin/],
    ["https://*.example.com", /must be one origin/],
    ["https://a.example.com https://b.example.com", /must be one origin/],
    ["https://a.example.com,https://b.example.com", /must be one origin/],
    ["https://console.example.com/", /must be one origin/],
    ["https://console.example.com/pages", /must be one origin/],
    ["http://console.example.com", /must be one origin/],
    ["http://127.0.0.1:8443", /must be one origin/],
    ["console.example.com", /must be one origin/],
    ["null", /must be one origin/],
  ])("refuses %s", (origin, message) => {
    expect(() =>
      requireUploadOrigin(origin as string | undefined, "T"),
    ).toThrow(message);
  });

  it("names the stack that was not told", () => {
    expect(() => requireUploadOrigin(undefined, "SourcesStack")).toThrow(
      /^SourcesStack: allowedOrigin is required/,
    );
  });

  it.each(UPLOAD_STACKS)(
    "%s requires the property, checks it, and has no fallback",
    (file) => {
      const source = fs.readFileSync(path.join(LIB, file), "utf8");
      expect(source).toMatch(/allowedOrigin: string;/);
      expect(source).not.toMatch(/allowedOrigin\?:/);
      expect(source).toContain("requireUploadOrigin(");
      expect(source).not.toMatch(/allowedOrigin\s*\?\?/);
      // No CORS rule of these stacks is written with a literal wildcard origin.
      expect(source).not.toMatch(/allowedOrigins:\s*\[\s*"\*"/);
      expect(source).toContain("watchUploads(");
    },
  );
});

describe("watchUploads", () => {
  function build(
    props: Partial<Parameters<typeof watchUploads>[2]> = {},
  ): Record<string, any> {
    const stack = new cdk.Stack(new cdk.App(), "S");
    const bucket = new s3.Bucket(stack, "Uploads", {
      lifecycleRules: [
        { id: "already-there", expiration: cdk.Duration.days(30) },
      ],
    });
    watchUploads(stack, "Stored", {
      bucket,
      alarmName: "coa-dev-uploads-stored-size",
      storedGibThreshold: 50,
      ...props,
    });
    return Template.fromStack(stack).toJSON();
  }
  const rules = (template: Record<string, any>) =>
    Object.values<any>(template.Resources).find(
      (r) => r.Type === "AWS::S3::Bucket",
    ).Properties.LifecycleConfiguration.Rules as Record<string, any>[];

  it("alarms on the stored size, from the storage metric every region has", () => {
    const template = build();
    const [alarm] = Object.values<any>(template.Resources).filter(
      (r) => r.Type === "AWS::CloudWatch::Alarm",
    );
    expect(alarm.Properties).toMatchObject({
      AlarmName: "coa-dev-uploads-stored-size",
      Namespace: "AWS/S3",
      MetricName: "BucketSizeBytes",
      Statistic: "Maximum",
      Period: 86400,
      EvaluationPeriods: 1,
      Threshold: 50 * 1024 ** 3,
      ComparisonOperator: "GreaterThanThreshold",
      TreatMissingData: "notBreaching",
    });
    expect(alarm.Properties.Dimensions).toEqual(
      expect.arrayContaining([
        { Name: "StorageType", Value: "StandardStorage" },
        {
          Name: "BucketName",
          Value: { Ref: expect.stringMatching(/^Uploads/) },
        },
      ]),
    );
  });

  it("adds no bucket property a region might lack: lifecycle rules only, next to the ones that were there", () => {
    const template = build();
    const bucket = Object.values<any>(template.Resources).find(
      (r) => r.Type === "AWS::S3::Bucket",
    );
    expect(Object.keys(bucket.Properties)).toEqual(["LifecycleConfiguration"]);
    expect(rules(template)).toEqual([
      { ExpirationInDays: 30, Id: "already-there", Status: "Enabled" },
      {
        AbortIncompleteMultipartUpload: { DaysAfterInitiation: 1 },
        Id: "abort-unfinished-uploads",
        Status: "Enabled",
      },
    ]);
  });

  it("expires what is under the staging prefix, and nothing else", () => {
    const template = build({
      staging: { prefix: "ontology-uploads/", days: 7 },
    });
    const staged = rules(template).find(
      (r) => r.Id === "expire-staged-uploads",
    );
    expect(staged).toEqual({
      ExpirationInDays: 7,
      Id: "expire-staged-uploads",
      NoncurrentVersionExpiration: { NoncurrentDays: 7 },
      Prefix: "ontology-uploads/",
      Status: "Enabled",
    });
  });

  it.each([
    [{ storedGibThreshold: 0 }, /positive number/],
    [{ storedGibThreshold: -1 }, /positive number/],
    [{ storedGibThreshold: Number.NaN }, /positive number/],
    [{ staging: { prefix: "", days: 7 } }, /one-level prefix/],
    [{ staging: { prefix: "ontology-uploads", days: 7 } }, /one-level prefix/],
    [{ staging: { prefix: "a/b/", days: 7 } }, /one-level prefix/],
    [{ staging: { prefix: "ontology-uploads/", days: 0 } }, /one-level prefix/],
    [
      { staging: { prefix: "ontology-uploads/", days: 1.5 } },
      /one-level prefix/,
    ],
  ])("refuses %j", (props, message) => {
    expect(() => build(props)).toThrow(message);
  });
});
