// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The `query_trace_history` switch (docs/cn/interfaces/query-trace-history.md):
 * what the whole app contains with it on, and that with it off (the default in
 * every partition) nothing of it is in any template.
 */

import * as fs from "fs";
import * as path from "path";
import {
  QUERY_TRACE_WRITE_FAILED_ALARM_THRESHOLD,
  QUERY_TRACE_WRITE_FAILED_EVENTS,
  QUERY_TRACE_WRITE_TIMEOUT_ALARM_THRESHOLD,
  QUERY_TRACE_WRITE_TIMEOUT_EVENT,
  QUERY_TRACE_WRITTEN_EVENT,
} from "../lib/stacks/services/serve-stack";
import { buildRuntimeConfig } from "../lib/stacks/foundation/entry-files-stack";
import {
  CHINA_REGION,
  COMMERCIAL_REGION,
  actionsOf,
  computeUnits,
  flat,
  policyStatements,
  resourcesOfType,
  synthApp,
  type Json,
} from "./utils/synth-app";

const ON = { query_trace_history: "true" };

/** Any trace of the feature in a template's text. */
const MARKERS =
  /query-trace|query_trace|QUERY_TRACE|queryTrace|QueryTrace|requestId-index/;

/**
 * A template's text without the two values the app stamps with the time of
 * the synth (the seeded role items' createdAt/updatedAt in authnz, the id of
 * the API redeploy resource in web), so that two synths can be compared.
 */
const stable = (value: unknown): string =>
  JSON.stringify(value).replace(
    /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z|api-redeploy-\d+/g,
    "<synth-time>",
  );

const SERVE = "coa-dev-serve";
const NAMESPACE = "coa-dev-namespace";
const WEB = "coa-dev-web";

let off: Record<string, Record<string, Json>>;
let on: Record<string, Record<string, Json>>;

beforeAll(() => {
  off = {
    china: synthApp(CHINA_REGION),
    commercial: synthApp(COMMERCIAL_REGION),
  };
  on = {
    china: synthApp(CHINA_REGION, ON),
    commercial: synthApp(COMMERCIAL_REGION, ON),
  };
}, 900_000);

const PARTITIONS = ["china", "commercial"] as const;

function serveRuntime(templates: Record<string, Json>) {
  const [runtime] = computeUnits(templates).filter(
    (u) => u.kind === "runtime" && u.stack === SERVE,
  );
  return runtime;
}

function deletePlatform(templates: Record<string, Json>) {
  const [id] = Object.entries<Json>(templates[NAMESPACE].Resources)
    .filter(
      ([, r]) =>
        r.Type === "AWS::Lambda::Function" &&
        r.Properties.Handler ===
          "coa_control_plane.namespace.deletion_pipeline.delete_platform.handler",
    )
    .map(([logicalId]) => logicalId);
  const [fn] = computeUnits({ [NAMESPACE]: templates[NAMESPACE] }).filter(
    (u) => u.id === id,
  );
  return fn;
}

const sorted = (values: string[]): string[] => [...values].sort();

/** Statements that name the trace table, with the roles they are attached to. */
function traceStatements(templates: Record<string, Json>) {
  return policyStatements(templates).filter((s) =>
    MARKERS.test(JSON.stringify(s.statement)),
  );
}

describe.each(PARTITIONS)("query_trace_history off (%s, the default)", (p) => {
  it("no template mentions the table, a variable, a statement or the web flag", () => {
    for (const [stack, template] of Object.entries(off[p])) {
      const hits = JSON.stringify(template).match(new RegExp(MARKERS, "g"));
      expect({ stack, hits }).toEqual({ stack, hits: null });
    }
  });

  it("the same set of stacks is synthesized on and off", () => {
    expect(Object.keys(on[p]).sort()).toEqual(Object.keys(off[p]).sort());
  });

  it("turning it on changes the serve, namespace and web templates only", () => {
    const changed = Object.keys(on[p]).filter(
      (stack) => stable(on[p][stack]) !== stable(off[p][stack]),
    );
    expect(changed.sort()).toEqual([NAMESPACE, SERVE, WEB].sort());
  });

  it("an explicit false is the default", () => {
    // One partition is enough for the spelling; the resolution is shared.
    if (p !== "china") return;
    const explicit = synthApp(CHINA_REGION, { query_trace_history: "false" });
    expect(stable(explicit)).toEqual(stable(off.china));
  });
});

describe.each(PARTITIONS)("query_trace_history on (%s)", (p) => {
  it("one table in the serve stack: keys, the keys-only index, TTL, and the project's table settings", () => {
    const added = resourcesOfType(on[p][SERVE], "AWS::DynamoDB::Table").filter(
      (t) => MARKERS.test(JSON.stringify(t)),
    );
    expect(added).toHaveLength(1);
    const [table] = added;
    expect(table.Properties).toEqual({
      TableName: "coa-dev-query-traces",
      KeySchema: [
        { AttributeName: "pk", KeyType: "HASH" },
        { AttributeName: "sk", KeyType: "RANGE" },
      ],
      AttributeDefinitions: [
        { AttributeName: "pk", AttributeType: "S" },
        { AttributeName: "sk", AttributeType: "S" },
        { AttributeName: "requestId", AttributeType: "S" },
        { AttributeName: "principal", AttributeType: "S" },
      ],
      GlobalSecondaryIndexes: [
        {
          IndexName: "requestId-index",
          KeySchema: [{ AttributeName: "requestId", KeyType: "HASH" }],
          Projection: { ProjectionType: "KEYS_ONLY" },
        },
        // A person's own records, newest first: what the list of somebody who
        // may not see the whole namespace reads. It projects a list row and
        // what a listing filters on, never the steps, the answer or a statement.
        {
          IndexName: "principal-index",
          KeySchema: [
            { AttributeName: "principal", KeyType: "HASH" },
            { AttributeName: "sk", KeyType: "RANGE" },
          ],
          Projection: {
            ProjectionType: "INCLUDE",
            NonKeyAttributes: [
              "requestId",
              "namespaceId",
              "ts",
              "entry",
              "principalLabel",
              "mode",
              "answeredBy",
              "status",
              "errorType",
              "totalMs",
              "stepCount",
              "truncated",
              "partial",
              "sessionId",
              "callerRef",
              "question",
              "ttl",
              "questionLower",
            ],
          },
        },
      ],
      BillingMode: "PAY_PER_REQUEST",
      SSESpecification: { SSEEnabled: true },
      PointInTimeRecoverySpecification: { PointInTimeRecoveryEnabled: true },
      TimeToLiveSpecification: { AttributeName: "ttl", Enabled: true },
      DeletionProtectionEnabled: true,
      Tags: expect.any(Array),
    });
    // Kept unconditionally, also in a deployment declared ephemeral: a
    // deployment that forgets the switch must not delete the records. The
    // session table of the same stack follows the deployment's data retention
    // (kept and protected by default, lib/utils/environment-policy.ts).
    expect(table.DeletionPolicy).toBe("Retain");
    expect(table.UpdateReplacePolicy).toBe("Retain");
    const [sessions] = resourcesOfType(
      on[p][SERVE],
      "AWS::DynamoDB::Table",
    ).filter((t) => t.Properties.TableName === "coa-dev-session-metadata");
    for (const key of [
      "BillingMode",
      "SSESpecification",
      "PointInTimeRecoverySpecification",
    ]) {
      expect(table.Properties[key]).toEqual(sessions.Properties[key]);
    }
    expect(sessions.DeletionPolicy).toBe("RetainExceptOnCreate");
    // Its deletion protection is turned on after the stack is created.
    expect(sessions.Properties).not.toHaveProperty("DeletionProtectionEnabled");
    // No other stack gets a table.
    for (const [stack, template] of Object.entries(on[p])) {
      if (stack === SERVE) continue;
      expect(
        resourcesOfType(template, "AWS::DynamoDB::Table").filter((t) =>
          MARKERS.test(JSON.stringify(t)),
        ),
      ).toEqual([]);
    }
  });

  it("the serve runtime gets the table's name and nothing else new; no retention variable at 30 days", () => {
    const before = serveRuntime(off[p]).env;
    const after = serveRuntime(on[p]).env;
    const added = Object.keys(after).filter((name) => !(name in before));
    expect(added).toEqual(["QUERY_TRACES_TABLE"]);
    expect(flat(after.QUERY_TRACES_TABLE)).toMatch(/^\$\{QueryTracesTable/);
    // No other unit anywhere is told about the table, but the deletion step.
    const told = computeUnits(on[p])
      .filter((u) =>
        Object.keys(u.env).some((name) => name.startsWith("QUERY_TRACE")),
      )
      .map((u) => `${u.stack}:${u.kind}`);
    expect(told.sort()).toEqual(
      [`${SERVE}:runtime`, `${NAMESPACE}:lambda`].sort(),
    );
  });

  it("the serve role may put, get and query the table and query its two indexes: no delete, update or scan", () => {
    const runtime = serveRuntime(on[p]);
    const statements = traceStatements({ [SERVE]: on[p][SERVE] });
    expect(statements).toHaveLength(2);
    for (const { roles, statement } of statements) {
      expect(roles).toEqual([runtime.roleId]);
      expect(statement.Effect).toBe("Allow");
    }
    const [tableId] = Object.entries<Json>(on[p][SERVE].Resources)
      .filter(
        ([, r]) =>
          r.Type === "AWS::DynamoDB::Table" &&
          r.Properties.TableName === "coa-dev-query-traces",
      )
      .map(([logicalId]) => logicalId);
    const arn = { "Fn::GetAtt": [tableId, "Arn"] };
    const onTable = statements.find(
      (s) => JSON.stringify(s.statement.Resource) === JSON.stringify(arn),
    );
    const onIndex = statements.find((s) => s !== onTable);
    expect(sorted(actionsOf(onTable!.statement))).toEqual([
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:Query",
    ]);
    // The indexes: Query only (put and get do not apply to an index).
    expect(actionsOf(onIndex!.statement)).toEqual(["dynamodb:Query"]);
    expect(onIndex!.statement.Resource).toEqual([
      { "Fn::Join": ["", [arn, "/index/requestId-index"]] },
      { "Fn::Join": ["", [arn, "/index/principal-index"]] },
    ]);
  });

  it("the namespace deletion step gets the table's name and may list and delete its items, by name", () => {
    const before = deletePlatform(off[p]);
    const after = deletePlatform(on[p]);
    expect(before.id).toBe(after.id);
    expect(
      Object.keys(after.env).filter((name) => !(name in before.env)),
    ).toEqual(["QUERY_TRACES_TABLE"]);
    expect(after.env.QUERY_TRACES_TABLE).toBe("coa-dev-query-traces");

    const statements = traceStatements({ [NAMESPACE]: on[p][NAMESPACE] });
    expect(statements).toHaveLength(1);
    const [{ statement, roles }] = statements;
    expect(roles).toEqual([after.roleId]);
    expect(sorted(actionsOf(statement))).toEqual([
      "dynamodb:BatchWriteItem",
      "dynamodb:Query",
    ]);
    expect(flat(statement.Resource)).toBe(
      "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/coa-dev-query-traces",
    );
    // The name the serve stack gives the table is the one the step is told.
    const [table] = resourcesOfType(
      on[p][SERVE],
      "AWS::DynamoDB::Table",
    ).filter((t) => MARKERS.test(JSON.stringify(t)));
    expect(table.Properties.TableName).toBe(after.env.QUERY_TRACES_TABLE);
  });

  it("counts the records the serve runtime did not write, from AgentCore's own log group, after the runtime", () => {
    const template = on[p][SERVE];
    const runtime = serveRuntime(on[p]);
    const filters = resourcesOfType(template, "AWS::Logs::MetricFilter").filter(
      (f) => MARKERS.test(JSON.stringify(f)),
    );
    // One filter an event. Terms, as the service runtime's filters are: a
    // JSON pattern would depend on how the platform frames the line.
    expect(
      filters
        .map((f) => [
          f.Properties.MetricTransformations[0].MetricName,
          f.Properties.FilterPattern,
        ])
        .sort(),
    ).toEqual(
      [
        ...QUERY_TRACE_WRITE_FAILED_EVENTS.map((e) => [
          "WriteFailed",
          `"${e}"`,
        ]),
        ["WriteTimeout", `"${QUERY_TRACE_WRITE_TIMEOUT_EVENT}"`],
        ["Written", `"${QUERY_TRACE_WRITTEN_EVENT}"`],
      ].sort(),
    );
    for (const filter of filters) {
      // The group is created by AgentCore with the runtime: referred to by
      // name, never created here, and the filter waits for the runtime.
      expect(flat(filter.Properties.LogGroupName)).toMatch(
        new RegExp(
          `^/aws/bedrock-agentcore/runtimes/.*${runtime.id}.*-DEFAULT$`,
        ),
      );
      expect(filter.DependsOn).toEqual(expect.arrayContaining([runtime.id]));
      expect(filter.Properties.MetricTransformations).toEqual([
        expect.objectContaining({
          MetricNamespace: "coa-dev-query-traces",
          MetricValue: "1",
          Unit: "Count",
        }),
      ]);
    }
    expect(
      resourcesOfType(template, "AWS::Logs::LogGroup").filter((g) =>
        flat(g.Properties?.LogGroupName ?? "").includes(
          "/aws/bedrock-agentcore/runtimes/",
        ),
      ),
    ).toEqual([]);
    // No other stack counts anything of the history.
    for (const [stack, other] of Object.entries(on[p])) {
      if (stack === SERVE) continue;
      expect(
        resourcesOfType(other, "AWS::Logs::MetricFilter").filter((f) =>
          MARKERS.test(JSON.stringify(f)),
        ),
      ).toEqual([]);
    }
  });

  it("two alarms on those counts: one lost record, or ten slow writes, in five minutes; no action", () => {
    const template = on[p][SERVE];
    const alarms = resourcesOfType(template, "AWS::CloudWatch::Alarm").filter(
      (a) => MARKERS.test(JSON.stringify(a)),
    );
    expect(
      alarms
        .map((a) => [
          a.Properties.AlarmName,
          a.Properties.MetricName,
          a.Properties.Threshold,
        ])
        .sort(),
    ).toEqual([
      [
        "coa-dev-query-trace-write-failed",
        "WriteFailed",
        QUERY_TRACE_WRITE_FAILED_ALARM_THRESHOLD,
      ],
      [
        "coa-dev-query-trace-write-timeout",
        "WriteTimeout",
        QUERY_TRACE_WRITE_TIMEOUT_ALARM_THRESHOLD,
      ],
    ]);
    expect([
      QUERY_TRACE_WRITE_FAILED_ALARM_THRESHOLD,
      QUERY_TRACE_WRITE_TIMEOUT_ALARM_THRESHOLD,
    ]).toEqual([1, 10]);
    const filters = resourcesOfType(template, "AWS::Logs::MetricFilter");
    for (const alarm of alarms) {
      expect(alarm.Properties).toMatchObject({
        Namespace: "coa-dev-query-traces",
        Statistic: "Sum",
        Period: 300,
        EvaluationPeriods: 1,
        ComparisonOperator: "GreaterThanOrEqualToThreshold",
        // No query, or no failure: no data, and that is not an alarm.
        TreatMissingData: "notBreaching",
      });
      // The metric the alarm reads is one a filter of this stack writes.
      expect(
        filters.filter(
          (f) =>
            f.Properties.MetricTransformations[0].MetricName ===
              alarm.Properties.MetricName &&
            f.Properties.MetricTransformations[0].MetricNamespace ===
              alarm.Properties.Namespace,
        ).length,
      ).toBeGreaterThan(0);
      // This deployment has no notification channel.
      for (const key of [
        "AlarmActions",
        "OKActions",
        "InsufficientDataActions",
      ]) {
        expect(alarm.Properties[key] ?? []).toEqual([]);
      }
      // CloudWatch's limit for a description; plain text, no id of any kind.
      const text: string = alarm.Properties.AlarmDescription;
      expect(typeof text).toBe("string");
      expect(text.length).toBeLessThanOrEqual(1024);
      expect(text).not.toMatch(/\d{12}|arn:/);
      expect(text).toContain("query-trace-history.md, section 9.7");
    }
    const failed = alarms.find(
      (a) => a.Properties.MetricName === "WriteFailed",
    )!;
    for (const event of QUERY_TRACE_WRITE_FAILED_EVENTS) {
      expect(failed.Properties.AlarmDescription).toContain(event);
    }
    const slow = alarms.find(
      (a) => a.Properties.MetricName === "WriteTimeout",
    )!;
    expect(slow.Properties.AlarmDescription).toContain(
      QUERY_TRACE_WRITE_TIMEOUT_EVENT,
    );
  });

  it("no other role anywhere is given anything on the table", () => {
    expect(
      [...new Set(traceStatements(on[p]).map((s) => s.stack))].sort(),
    ).toEqual([NAMESPACE, SERVE].sort());
  });

  it("the entry files stack deploys a different runtime-config.json", () => {
    // The file is an asset of the site deployment; the template names it by
    // its hash. Its content is pinned by the runtime-config tests below.
    expect(stable(on[p][WEB])).not.toEqual(stable(off[p][WEB]));
  });
});

describe("query_trace_history: retention", () => {
  it("a retention other than 30 days reaches the serve runtime; the table is unchanged", () => {
    const templates = synthApp(CHINA_REGION, {
      ...ON,
      query_trace_retention_days: "14",
    });
    expect(serveRuntime(templates).env.QUERY_TRACE_RETENTION_DAYS).toBe("14");
    expect(deletePlatform(templates).env).not.toHaveProperty(
      "QUERY_TRACE_RETENTION_DAYS",
    );
    expect(
      synthApp(CHINA_REGION, { ...ON, query_trace_retention_days: "30" })[
        SERVE
      ],
    ).toEqual(on.china[SERVE]);
  }, 600_000);

  it("the retention alone, with the switch off, changes nothing", () => {
    const templates = synthApp(CHINA_REGION, {
      query_trace_retention_days: "14",
    });
    expect(stable(templates)).toEqual(stable(off.china));
  }, 600_000);

  it("an invalid retention stops the synth, on or off", () => {
    for (const context of [
      { query_trace_retention_days: "0" },
      { ...ON, query_trace_retention_days: "365" },
    ]) {
      expect(() => synthApp(CHINA_REGION, context)).toThrow(
        /query_trace_retention_days/,
      );
    }
  }, 600_000);
});

describe("query_trace_history with a service identity", () => {
  const PRINCIPAL = "6f1c2a4e-0000-4000-8000-00000000abcd";
  const IDENTITY = JSON.stringify([
    {
      name: "launchpad",
      principal: PRINCIPAL,
      callerRoleArn: "arn:aws-cn:iam::123456789012:role/launchpad-gateway-role",
    },
  ]);

  it("the serve runtime is told the identity's name, only with both configured", () => {
    const both = synthApp(CHINA_REGION, {
      ...ON,
      mcp_service_identities: IDENTITY,
    });
    expect(serveRuntime(both).env.QUERY_TRACE_SERVICE_LABELS).toBe(
      JSON.stringify({ [PRINCIPAL]: "launchpad" }),
    );
    // No other unit gets it.
    expect(
      computeUnits(both).filter((u) => "QUERY_TRACE_SERVICE_LABELS" in u.env),
    ).toHaveLength(1);

    const identityOnly = synthApp(CHINA_REGION, {
      mcp_service_identities: IDENTITY,
    });
    for (const [stack, template] of Object.entries(identityOnly)) {
      const hits = JSON.stringify(template).match(new RegExp(MARKERS, "g"));
      expect({ stack, hits }).toEqual({ stack, hits: null });
    }
    expect(serveRuntime(on.china).env).not.toHaveProperty(
      "QUERY_TRACE_SERVICE_LABELS",
    );
  }, 600_000);
});

describe("the events the alarms count are the ones serve logs", () => {
  // A filter on a name nobody logs counts nothing and says nothing. The
  // names are read from the serve code, so renaming an event there fails here.
  const serveSource = ["query_trace_store.py", "main.py"]
    .map((file) =>
      fs.readFileSync(
        path.join(
          __dirname,
          "../../packages/context-manager/src/coa_serve",
          file,
        ),
        "utf8",
      ),
    )
    .join("\n");

  it.each([
    ...QUERY_TRACE_WRITE_FAILED_EVENTS,
    QUERY_TRACE_WRITE_TIMEOUT_EVENT,
    QUERY_TRACE_WRITTEN_EVENT,
  ])("%s is the event of a log call", (event) => {
    expect(serveSource).toMatch(
      new RegExp(`logger\\.(info|warning|error)\\(\\s*"${event}"`),
    );
  });

  it("no counted name is part of another event's name (a term filter matches inside a line)", () => {
    const logged = [
      ...serveSource.matchAll(
        /logger\.(?:info|warning|error)\(\s*"(query_trace[a-z_]*)"/g,
      ),
    ].map((m) => m[1]);
    expect(logged.length).toBeGreaterThan(5);
    for (const counted of [
      ...QUERY_TRACE_WRITE_FAILED_EVENTS,
      QUERY_TRACE_WRITE_TIMEOUT_EVENT,
      QUERY_TRACE_WRITTEN_EVENT,
    ]) {
      expect(
        [...new Set(logged)].filter(
          (name) => name !== counted && name.includes(counted),
        ),
      ).toEqual([]);
    }
  });
});

describe("runtime-config.json", () => {
  const base = {
    region: "cn-northwest-1",
    stage: "dev",
    authority: "https://idp.example.com/realms/coa",
    clientId: "web",
  };

  it("has no key when the feature is off or unspecified", () => {
    expect(buildRuntimeConfig(base)).toEqual(base);
    expect(
      buildRuntimeConfig({ ...base, queryTraceHistoryEnabled: false }),
    ).toEqual(base);
  });

  it("has queryTraceHistoryEnabled: true when it is on", () => {
    expect(
      buildRuntimeConfig({ ...base, queryTraceHistoryEnabled: true }),
    ).toEqual({ ...base, queryTraceHistoryEnabled: true });
  });
});
