// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Wiring of the stacks: what the whole app must contain when synthesized for
 * cn-northwest-1 with its defaults (no context at all).
 *
 * The app is synthesized once, in a child process without credentials (see
 * utils/synth-app.ts). Units are found by resource type, not by a list of
 * names, so a function added later is covered.
 */

import * as fs from "fs";
import * as path from "path";
import { Template } from "aws-cdk-lib/assertions";
import { assertRuntimeInboundAuthConsistent } from "../lib/constructs/cn/entry";
import {
  ADDRESS_CONTEXT,
  CHINA_REGION,
  actionsOf,
  computeUnits,
  flat,
  policyStatements,
  resourcesOfType,
  synthApp,
  synthAppWithConfig,
  synthAppWithManifest,
  transitiveDependencies,
  type ComputeUnit,
  type Json,
} from "./utils/synth-app";

let china: Record<string, Json>;
let chinaDependencies: Record<string, string[]>;

beforeAll(() => {
  ({ templates: china, dependencies: chinaDependencies } =
    synthAppWithManifest(CHINA_REGION));
}, 600_000);

const all = (templates: Record<string, Json>, type: string): Json[] =>
  Object.values(templates).flatMap((t) => resourcesOfType(t, type));

const typesStartingWith = (
  templates: Record<string, Json>,
  prefix: string,
): string[] =>
  Object.entries(templates).flatMap(([stack, template]) =>
    Object.values<Json>(template.Resources ?? {})
      .filter((r) => String(r.Type).startsWith(prefix))
      .map((r) => `${stack}: ${r.Type}`),
  );

const label = (unit: ComputeUnit): string => `${unit.stack}/${unit.id}`;

/** Statements attached to the role with this logical id, in one stack. */
function statementsOfRole(
  templates: Record<string, Json>,
  stack: string,
  roleId: string | undefined,
): Json[] {
  return policyStatements({ [stack]: templates[stack] })
    .filter((s) => roleId !== undefined && s.roles.includes(roleId))
    .map((s) => s.statement);
}

function unit(
  templates: Record<string, Json>,
  stack: string,
  idPattern: RegExp,
): ComputeUnit {
  const found = computeUnits({ [stack]: templates[stack] }).filter((u) =>
    idPattern.test(u.id),
  );
  if (found.length !== 1) {
    throw new Error(
      `expected one unit matching ${idPattern} in ${stack}, found ${found.map((u) => u.id).join(", ") || "none"}`,
    );
  }
  return found[0];
}

// ── vector store ───────────────────────────────────────────────────────────

describe("vector store wiring", () => {
  const VECTOR_ENDPOINT_VARIABLES = ["OPENSEARCH_ENDPOINT", "OSS_ENDPOINT"];
  const withEndpoint = (templates: Record<string, Json>): ComputeUnit[] =>
    computeUnits(templates).filter((u) =>
      VECTOR_ENDPOINT_VARIABLES.some((name) => name in u.env),
    );

  it("China: no OpenSearch Serverless resource in any stack, one VPC domain", () => {
    expect(typesStartingWith(china, "AWS::OpenSearchServerless::")).toEqual([]);
    expect(all(china, "AWS::OpenSearchService::Domain")).toHaveLength(1);
  });

  it("China: no role is granted an OpenSearch Serverless action", () => {
    const aoss = policyStatements(china).filter((s) =>
      actionsOf(s.statement).some((a) => a.startsWith("aoss:")),
    );
    expect(aoss.map((s) => `${s.stack}/${s.id}`)).toEqual([]);
  });

  it("China: eight units receive the vector endpoint; no unit and no state machine names a backend", () => {
    // The ninth consumer (graph cleanup) is a container override of the
    // kg-build task definition.
    expect(withEndpoint(china).map(label).sort()).toHaveLength(8);
    expect(JSON.stringify(china)).not.toContain("VECTOR_STORE_BACKEND");
  });

  it("China: writers, readers, the index deleter and the health check get the grants of vector-store.md §4", () => {
    const grants = (stack: string, idPattern: RegExp) => {
      const u = unit(china, stack, idPattern);
      const statements = statementsOfRole(china, stack, u.roleId).filter((s) =>
        actionsOf(s).some((a) => a.startsWith("es:")),
      );
      return {
        allowed: [
          ...new Set(
            statements.filter((s) => s.Effect === "Allow").flatMap(actionsOf),
          ),
        ].sort(),
        text: JSON.stringify(statements),
      };
    };
    const WRITE = [
      "es:ESHttpDelete",
      "es:ESHttpGet",
      "es:ESHttpHead",
      "es:ESHttpPost",
      "es:ESHttpPut",
    ];
    const READ = ["es:ESHttpGet", "es:ESHttpHead", "es:ESHttpPost"];

    const ontology = grants("coa-dev-ontology", /ontology-engine$/);
    expect(ontology.allowed).toEqual(WRITE);
    expect(ontology.text).toContain("/chunk_*/_search");
    expect(ontology.text).not.toContain("/topic_*");

    for (const id of [/^MetricApiFn/, /^ImportWorkerFn/]) {
      const metric = grants("coa-dev-metric-service", id);
      expect(metric.allowed).toEqual(WRITE);
      expect(metric.text).not.toContain("chunk_");
    }

    const kgBuild = grants("coa-dev-sources", /kg-build$/);
    expect(kgBuild.allowed).toEqual(WRITE);
    expect(kgBuild.text).toContain("/chunk_*");
    expect(kgBuild.text).toContain("/topic_*");
    expect(kgBuild.text).toContain("/statement_*");

    for (const [stack, id] of [
      ["coa-dev-serve", /^AossSearchProxyFn/],
      ["coa-dev-serve", /^AgentRuntime|Runtime/],
    ] as const) {
      const reader = grants(stack, id);
      expect(reader.allowed).toEqual(READ);
      expect(reader.text).toContain("/chunk_*/_search");
    }

    const deleter = grants("coa-dev-namespace", /DeleteSourcesFn/);
    expect(deleter.allowed).toEqual(["es:ESHttpDelete", "es:ESHttpHead"]);

    const health = grants("coa-dev-ontology", /ApiProxyFn/);
    expect(health.allowed).toEqual(["es:ESHttpGet"]);
    expect(health.text).toContain("/_cluster/health");
  });
});

// ── physical names that must not repeat for one target ────────────────────

/**
 * Two stacks that each attach an inline policy to one role from the same
 * construct id give both policies one name: CDK derives an inline policy's
 * name from its construct path inside the stack, so an `EntryInvokeRuntime`
 * in the serve stack and one in the MCP stack would both be
 * `EntryInvokeRuntimeBFD6D077`. IAM has one inline policy per name per role,
 * so CloudFormation refuses the second stack. No synth and no lint sees this:
 * the two templates are each valid.
 */
describe("names that CloudFormation or the service keys on one target are unique across the app", () => {
  /** The resource (a role, a bucket, a security group) a template value names, as `<owning stack>/<logical id>`, or the literal. */
  const roleIdentity = (
    templates: Record<string, Json>,
    stack: string,
    value: unknown,
  ): string => {
    if (typeof value === "string") return value;
    const v = value as Json;
    if (v === null || typeof v !== "object") return String(value);
    if (typeof v.Ref === "string") return `${stack}/${v.Ref}`;
    if (Array.isArray(v["Fn::GetAtt"])) {
      return `${stack}/${String(v["Fn::GetAtt"][0])}`;
    }
    if (v["Fn::ImportValue"] !== undefined) {
      const exportName = flat(v["Fn::ImportValue"]);
      for (const [owner, template] of Object.entries(templates)) {
        for (const output of Object.values<Json>(template.Outputs ?? {})) {
          if (flat(output.Export?.Name ?? "") === exportName) {
            return roleIdentity(templates, owner, output.Value);
          }
        }
      }
    }
    return `${stack}/${JSON.stringify(value)}`;
  };

  /** role identity → [inline policy name, where it is defined] for every inline policy of the app. */
  const inlinePolicies = (
    templates: Record<string, Json>,
  ): Record<string, string[]> => {
    const byRole: Record<string, string[]> = {};
    const add = (role: string, name: unknown): void => {
      (byRole[role] ??= []).push(flat(name));
    };
    for (const [stack, template] of Object.entries(templates)) {
      for (const [id, resource] of Object.entries<Json>(
        template.Resources ?? {},
      )) {
        if (resource.Type === "AWS::IAM::Policy") {
          for (const role of resource.Properties.Roles ?? []) {
            add(
              roleIdentity(templates, stack, role),
              resource.Properties.PolicyName,
            );
          }
        } else if (resource.Type === "AWS::IAM::Role") {
          for (const inline of resource.Properties.Policies ?? []) {
            add(`${stack}/${id}`, inline.PolicyName);
          }
        }
      }
    }
    return byRole;
  };

  const duplicates = (names: string[]): string[] => [
    ...new Set(names.filter((name, i) => names.indexOf(name) !== i)),
  ];

  it.each([["China", () => china]] as const)(
    "%s: no role has two inline policies of one name, whichever stacks define them",
    (_name, templates) => {
      const byRole = inlinePolicies(templates());
      expect(Object.keys(byRole).length).toBeGreaterThan(50);
      const repeated = Object.entries(byRole)
        .map(([role, names]) => [role, duplicates(names)] as const)
        .filter(([, names]) => names.length > 0);
      expect(repeated).toEqual([]);
    },
  );

  // The same class of defect, looked for wherever a second definition for
  // one target is refused or silently replaces the first at deploy.
  describe.each([["China", () => china]] as const)("%s", (_name, templates) => {
    const resources = (): { stack: string; id: string; resource: Json }[] =>
      Object.entries(templates()).flatMap(([stack, template]) =>
        Object.entries<Json>(template.Resources ?? {}).map(
          ([id, resource]) => ({ stack, id, resource }),
        ),
      );
    const repeated = (keys: string[]): string[] => duplicates(keys).sort();

    it("no physical name is given to two resources of one type (SSM parameters, log groups, roles, functions, tables, buckets, queues, rules, alarms, …)", () => {
      // Properties that ARE the resource's own name, per type; a property of
      // the same spelling that refers to another resource is left out.
      const refers: Record<string, string[]> = {
        "AWS::Lambda::Permission": ["FunctionName"],
        "AWS::Lambda::EventSourceMapping": ["FunctionName"],
        "AWS::Lambda::EventInvokeConfig": ["FunctionName"],
        "AWS::Lambda::Version": ["FunctionName"],
        "AWS::Lambda::Alias": ["FunctionName"],
        "AWS::Logs::MetricFilter": ["LogGroupName"],
        "AWS::Logs::SubscriptionFilter": ["LogGroupName"],
        "AWS::Logs::LogStream": ["LogGroupName"],
        "AWS::IAM::Policy": ["PolicyName"], // per role: the test above
        "AWS::EC2::VPCEndpoint": ["ServiceName"],
        "AWS::ApplicationAutoScaling::ScalingPolicy": ["PolicyName"],
      };
      const NAMES = [
        "Name",
        "RoleName",
        "FunctionName",
        "TableName",
        "BucketName",
        "LogGroupName",
        "QueueName",
        "TopicName",
        "StateMachineName",
        "ManagedPolicyName",
        "PolicyName",
        "RuleName",
        "AlarmName",
        "DashboardName",
        "DBInstanceIdentifier",
        "DBClusterIdentifier",
        "DomainName",
        "RepositoryName",
        "ClusterName",
        "ServiceName",
        "AgentRuntimeName",
        "SecretName",
        "GroupName",
        "Family",
      ];
      const keys = resources().flatMap(({ resource }) =>
        NAMES.filter(
          (name) =>
            resource.Properties?.[name] !== undefined &&
            !(refers[resource.Type] ?? []).includes(name),
        ).map(
          (name) =>
            `${resource.Type} ${name}=${flat(resource.Properties[name])}`,
        ),
      );
      expect(keys.length).toBeGreaterThan(150);
      expect(repeated(keys)).toEqual([]);
    });

    it("no bucket, queue or topic gets a resource policy from two places, and no log resource policy name repeats", () => {
      const keys = resources().flatMap(({ stack, resource }) => {
        const p = resource.Properties ?? {};
        const target = (value: unknown) =>
          roleIdentity(templates(), stack, value);
        switch (resource.Type) {
          case "AWS::S3::BucketPolicy":
            return [`bucket ${target(p.Bucket)}`];
          case "AWS::SQS::QueuePolicy":
            return (p.Queues as unknown[]).map((q) => `queue ${target(q)}`);
          case "AWS::SNS::TopicPolicy":
            return (p.Topics as unknown[]).map((t) => `topic ${target(t)}`);
          case "AWS::Logs::ResourcePolicy":
            return [`logs ${flat(p.PolicyName)}`];
          case "AWS::WAFv2::WebACLAssociation":
            return [`web-acl ${flat(p.ResourceArn)}`];
          case "AWS::ApiGateway::Account":
          case "AWS::LakeFormation::DataLakeSettings":
            return [resource.Type];
          default:
            return [];
        }
      });
      expect(keys.length).toBeGreaterThan(5);
      expect(repeated(keys)).toEqual([]);
    });

    it("no security-group rule is defined twice (same group, peer, protocol and ports), in one stack or across stacks", () => {
      const peer = (stack: string, rule: Json): string => {
        const value =
          rule.SourceSecurityGroupId ??
          rule.DestinationSecurityGroupId ??
          rule.CidrIp ??
          rule.CidrIpv6 ??
          rule.SourcePrefixListId ??
          rule.DestinationPrefixListId;
        return roleIdentity(templates(), stack, value);
      };
      const key = (
        direction: string,
        group: string,
        stack: string,
        rule: Json,
      ): string =>
        [
          direction,
          group,
          peer(stack, rule),
          rule.IpProtocol,
          rule.FromPort,
          rule.ToPort,
        ].join(" ");
      const keys = resources().flatMap(({ stack, id, resource }) => {
        const p = resource.Properties ?? {};
        if (resource.Type === "AWS::EC2::SecurityGroupIngress") {
          return [
            key("in", roleIdentity(templates(), stack, p.GroupId), stack, p),
          ];
        }
        if (resource.Type === "AWS::EC2::SecurityGroupEgress") {
          return [
            key("out", roleIdentity(templates(), stack, p.GroupId), stack, p),
          ];
        }
        if (resource.Type === "AWS::EC2::SecurityGroup") {
          return [
            ...(p.SecurityGroupIngress ?? []).map((rule: Json) =>
              key("in", `${stack}/${id}`, stack, rule),
            ),
            ...(p.SecurityGroupEgress ?? []).map((rule: Json) =>
              key("out", `${stack}/${id}`, stack, rule),
            ),
          ];
        }
        return [];
      });
      expect(keys.length).toBeGreaterThan(60);
      expect(repeated(keys)).toEqual([]);
    });
  });

  it("China: the entry's role carries one policy from each of the five stacks that grant to it, each with its own name", () => {
    const byRole = inlinePolicies(china);
    const entry = Object.keys(byRole).filter((role) =>
      /^coa-dev-identity\/EntryTaskDefTaskRole/.test(role),
    );
    expect(entry).toHaveLength(1);
    const names = byRole[entry[0]];
    // Its own default policy, and one per granting stack.
    expect(
      names.filter((n) => /^Entry(Invoke|Api|Ontology|Metric)/.test(n)).sort(),
    ).toEqual(
      [
        expect.stringMatching(/^EntryApiAccess/),
        expect.stringMatching(/^EntryInvokeMcpRuntime/),
        expect.stringMatching(/^EntryInvokeRuntime[0-9A-F]{8}$/),
        expect.stringMatching(/^EntryMetricDownloads/),
        expect.stringMatching(/^EntryOntologyDownloads/),
      ].sort(),
    );
    expect(new Set(names).size).toBe(names.length);
  });
});

// ── AgentCore's limit on environment variables ────────────────────────────

describe("AgentCore runtimes: at most 50 environment variables", () => {
  /** Variables of the China serve runtime with no option set. */
  const SERVE_BASE_VARIABLES = 35;

  // The service refuses a runtime with more.
  it.each([["China", () => china]] as const)(
    "%s: every runtime is within the limit",
    (_name, templates) => {
      const runtimes = computeUnits(templates()).filter(
        (u) => u.kind === "runtime",
      );
      expect(runtimes.length).toBeGreaterThanOrEqual(2);
      for (const runtime of runtimes) {
        expect(Object.keys(runtime.env).length).toBeLessThanOrEqual(50);
      }
    },
  );

  // A runtime at 50 has no room for graph_sources=on or
  // allowedOverrideModels. The stack leaves out the variables whose value is
  // the fallback the serve code already has (SERVE_CODE_DEFAULTS).
  it("China: the serve runtime leaves out what the code defaults to, and keeps 16 slots free", () => {
    const [serve] = computeUnits(china).filter(
      (u) => u.kind === "runtime" && u.stack === "coa-dev-serve",
    );
    const names = Object.keys(serve.env);
    // 33 of its own, and the metric namespace prefix (lib/utils/metric-namespace.ts).
    expect(names).toHaveLength(SERVE_BASE_VARIABLES);
    expect(serve.env.COA_METRIC_NAMESPACE_PREFIX).toBe("coa-dev");
    for (const omitted of [
      "LOG_LEVEL",
      "TIER3_STRATEGY",
      "LEXICAL_RETRIEVER_STRATEGY",
      "REDSHIFT_SERVE_DATABASE",
      "NEPTUNE_TIMEOUT",
      "TIER1_METRIC_TIMEOUT_S",
      "SCL_CEDAR_FAIL_OPEN_NO_ROLES",
      "DEEP_REASONING_ONTOLOGY_TIMEOUT_S",
      "DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE",
      "DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD",
      "DEEP_REASONING_STABILITY_STEPS",
      "DEEP_REASONING_STOP_TELEMETRY",
    ]) {
      expect(names).not.toContain(omitted);
    }
    // Values that differ from the code's fallback stay.
    expect(serve.env.DEEP_REASONING_TIME_BUDGET_S).toBe("110");
    expect(serve.env.RESOLVE_TIMEOUT_S).toBe("170");
  });

  // Every context option that adds a variable to the serve runtime (the MCP
  // runtime has none: its 19 variables do not depend on any option). Options
  // only ever add one variable each, so a set that fits covers its subsets.
  const FEATURE_OPTIONS: Record<string, [string, string]> = {
    // context key: [value, the variable it adds]
    graph_sources: ["on", "GRAPH_SOURCES_ENABLED"],
    serve_nl2sql_graph_expand: ["false", "SERVE_NL2SQL_GRAPH_EXPAND"],
    serve_nl2sql_graph_expand_max_tables: [
      "12",
      "SERVE_NL2SQL_GRAPH_EXPAND_MAX_TABLES",
    ],
    serve_deep_reasoning_default_options: [
      "off",
      "DEEP_REASONING_DEFAULT_OPTIONS",
    ],
    serve_vkg_translation_timeout_s: ["20", "SERVE_VKG_TRANSLATION_TIMEOUT_S"],
    // The query trace history: the table's name, and the retention when it is
    // not the code's own 30 days (the second only together with the first).
    query_trace_history: ["true", "QUERY_TRACES_TABLE"],
    query_trace_retention_days: ["14", "QUERY_TRACE_RETENTION_DAYS"],
  };
  // Options that bring back a variable left out at its fallback value.
  const TUNING_OPTIONS: Record<string, [string, string]> = {
    tier3_strategy: ["hand-rolled", "TIER3_STRATEGY"],
    lexical_retriever_strategy: ["entity_beam", "LEXICAL_RETRIEVER_STRATEGY"],
    redshift_serve_database: ["analytics", "REDSHIFT_SERVE_DATABASE"],
    neptune_timeout_s: ["5", "NEPTUNE_TIMEOUT"],
    tier1_metric_timeout_s: ["60", "TIER1_METRIC_TIMEOUT_S"],
    cedar_fail_open_no_roles: ["true", "SCL_CEDAR_FAIL_OPEN_NO_ROLES"],
    deep_reasoning_ontology_timeout_s: [
      "7",
      "DEEP_REASONING_ONTOLOGY_TIMEOUT_S",
    ],
    deep_reasoning_sufficiency_min_confidence: [
      "0.5",
      "DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE",
    ],
    deep_reasoning_progress_similarity_threshold: [
      "0.9",
      "DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD",
    ],
    deep_reasoning_stability_steps: ["3", "DEEP_REASONING_STABILITY_STEPS"],
    deep_reasoning_stop_telemetry: ["true", "DEEP_REASONING_STOP_TELEMETRY"],
  };
  const serveWith = (options: Record<string, [string, string]>) => {
    const context = {
      // cedar_fail_open_no_roles is a lab switch, accepted only in a deployment
      // declared ephemeral. The declaration adds no variable of its own.
      data_retention: "ephemeral",
      ...Object.fromEntries(
        Object.entries(options).map(([key, [value]]) => [key, value]),
      ),
    };
    const [serve] = computeUnits(synthApp(CHINA_REGION, context)).filter(
      (u) => u.kind === "runtime" && u.stack === "coa-dev-serve",
    );
    return serve.env;
  };

  it("China: every feature option at once fits, with room for allowedOverrideModels from the config", () => {
    const env = serveWith(FEATURE_OPTIONS);
    for (const [, variable] of Object.values(FEATURE_OPTIONS)) {
      expect(Object.keys(env)).toContain(variable);
    }
    expect(Object.keys(env)).toHaveLength(SERVE_BASE_VARIABLES + 7);
    // ALLOWED_OVERRIDE_MODELS comes from the deployment config, which a
    // credentialless synth cannot read: one more variable, 43 of 50.
    expect(Object.keys(env).length + 1).toBeLessThanOrEqual(50);
  });

  it("China: every tuning option set away from the code's fallback at once fits", () => {
    const env = serveWith(TUNING_OPTIONS);
    for (const [, variable] of Object.values(TUNING_OPTIONS)) {
      expect(Object.keys(env)).toContain(variable);
    }
    // 46 of 50 with all eleven set at once.
    expect(Object.keys(env)).toHaveLength(SERVE_BASE_VARIABLES + 11);
    expect(Object.keys(env).length).toBeLessThanOrEqual(50);
  });
});

// ── third-party telemetry ──────────────────────────────────────────────────

describe("document preprocessing: the bundled library's usage telemetry", () => {
  // The `unstructured` library in the preprocessing image posts to its
  // vendor's host at import (synchronous, 10 s timeout) unless DO_NOT_TRACK is
  // set. The deployment depends on nothing outside but the model gateway.
  it("China: the preprocessing function opts out, and only it carries the variable", () => {
    expect(
      computeUnits(china)
        .filter((u) => "DO_NOT_TRACK" in u.env)
        .map((u) => [u.stack, u.env.DO_NOT_TRACK]),
    ).toEqual([["coa-dev-sources", "1"]]);
    expect(
      unit(china, "coa-dev-sources", /^SourcesPreProcessingFn/).env
        .DO_NOT_TRACK,
    ).toBe("1");
  });
});

// ── values the partition cannot provide ───────────────────────────────────

// The "no forbidden resource type" tests hold for the defaults; they hold for
// every configuration because no context key selects such a resource: keys
// with those names are not read.
describe("China: no context key selects something the partition lacks", () => {
  it("keys named for such choices change no resource of the app", () => {
    const withKeys = synthApp(CHINA_REGION, {
      vector_store: "aoss",
      metadata_store_backend: "datazone",
      agentcore_memory_enabled: "true",
      guardrails_enabled: "true",
      llm_provider: "bedrock",
      batch_inference_enabled: "true",
      web_exposure: "cloudfront",
      self_hosted_idp: "false",
      edge_waf: "true",
      api_endpoint_type: "EDGE",
      neptune_analytics_endpoints: "true",
      ecr_public_login: "true",
      agentcore_inbound_auth: "jwt",
      agentcore_platform_version: "V1",
      api_gateway_cloudwatch_role: "true",
      event_source_mapping_tags: "true",
      custom_resource_install_latest_sdk: "true",
    });
    const shape = (templates: Record<string, Json>): Record<string, string[]> =>
      Object.fromEntries(
        Object.entries(templates).map(([stack, template]) => [
          stack,
          Object.entries<Json>(template.Resources ?? {})
            .map(([id, resource]) => `${id} ${resource.Type}`)
            .sort(),
        ]),
      );
    expect(shape(withKeys)).toEqual(shape(china));
  });

  it("an IP-literal graph_base_uri stops the whole app", () => {
    expect(() =>
      synthApp(CHINA_REGION, { graph_base_uri: "https://203.0.113.10:8443" }),
    ).toThrow(/graph_base_uri .* is refused: its host is an IP address/);
  });
});

// ── REST API ───────────────────────────────────────────────────────────────

describe("REST API wiring", () => {
  it("China: no template sets the account-level API Gateway CloudWatch role", () => {
    // The role is one per account and region: it is the account's, not one
    // deployment's to set.
    expect(all(china, "AWS::ApiGateway::Account")).toEqual([]);
    const api = all(china, "AWS::ApiGateway::RestApi");
    expect(api).toHaveLength(1);
  });
});

// ── metadata store ─────────────────────────────────────────────────────────

describe("metadata store wiring", () => {
  const withMetadataTable = (templates: Record<string, Json>): ComputeUnit[] =>
    computeUnits(templates).filter((u) => "METADATA_STORE_TABLE_NAME" in u.env);
  const dynamodbActions = (stack: string, idPattern: RegExp): string[] => {
    const u = unit(china, stack, idPattern);
    const text = (s: Json) => JSON.stringify(s.Resource);
    return [
      ...new Set(
        statementsOfRole(china, stack, u.roleId)
          .filter(
            (s) =>
              text(s).includes("MetadataStore") ||
              text(s).includes("metadatastore"),
          )
          .flatMap(actionsOf),
      ),
    ].sort();
  };
  const READ = ["dynamodb:BatchGetItem", "dynamodb:GetItem", "dynamodb:Query"];
  const READ_WRITE = [
    ...READ,
    "dynamodb:DeleteItem",
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
  ].sort();

  it("China: no DataZone resource, action, role or SSM parameter; no asset-type custom resource", () => {
    expect(typesStartingWith(china, "AWS::DataZone::")).toEqual([]);
    const datazone = policyStatements(china).filter((s) =>
      actionsOf(s.statement).some((a) => a.startsWith("datazone:")),
    );
    expect(datazone.map((s) => `${s.stack}/${s.id}`)).toEqual([]);
    const text = JSON.stringify(china);
    for (const gone of [
      "smus-exec",
      "dz-project-access",
      "smus-login",
      "/smus/",
      "CoaRelationalTable",
      "AssetTypeCrFn",
    ]) {
      expect(text).not.toContain(gone);
    }
    expect(china["coa-dev-namespace"].Outputs?.DomainId).toBeUndefined();
  });

  it("China: exactly one metadata-store table, in the namespace stack, with its two SSM parameters", () => {
    const tables = Object.entries(china).flatMap(([stack, template]) =>
      resourcesOfType(template, "AWS::DynamoDB::Table")
        .filter((t) =>
          String(t.Properties.TableName).endsWith("-metadata-store"),
        )
        .map(() => stack),
    );
    expect(tables).toEqual(["coa-dev-namespace"]);
    const names = resourcesOfType(
      china["coa-dev-namespace"],
      "AWS::SSM::Parameter",
    ).map((p) => p.Properties.Name);
    expect(names).toEqual(
      expect.arrayContaining([
        "/coa/metadata-store/table-name",
        "/coa/metadata-store/table-arn",
      ]),
    );
  });

  it("China: the eleven catalog users get the table name; no unit gets a backend selector, a domain id or a project-access role", () => {
    const units = withMetadataTable(china);
    // The eleventh is the serve runtime: it reads which relations a data domain
    // registered, for a caller with a table or column restriction.
    expect(units.map(label).sort()).toHaveLength(11);
    expect(units.filter((u) => u.kind === "runtime").map((u) => u.stack)).toEqual(
      ["coa-dev-serve"],
    );
    const forbidden = computeUnits(china).filter(
      (u) =>
        "METADATA_STORE_BACKEND" in u.env ||
        "SMUS_DOMAIN_ID" in u.env ||
        "DATAZONE_DOMAIN_ID" in u.env ||
        "PROJECT_ACCESS_ROLE_ARN" in u.env ||
        "PROJECT_ACCESS_ROLE_ARN_SSM" in u.env ||
        "DATAZONE_PROJECT_PROFILE_ID" in u.env,
    );
    expect(forbidden.map(label)).toEqual([]);
  });

  it("China: writers get read-write on the table, the metric service and the ontology engine read only", () => {
    for (const [stack, id] of [
      ["coa-dev-namespace", /^NamespaceApiFn/],
      ["coa-dev-namespace", /DeletePlatformFn/],
      ["coa-dev-sources", /^SourcesDbConnectorFn|^DbConnectorFn/],
      ["coa-dev-sources", /db-enrichment-agent$/],
      ["coa-dev-sources", /BulkReviewWorkerFn/],
      ["coa-dev-sources", /SourceDeleteWorkerFn/],
      ["coa-dev-sources", /^SourcesApiFn/],
    ] as const) {
      expect([id.source, dynamodbActions(stack, id)]).toEqual([
        id.source,
        READ_WRITE,
      ]);
    }
    for (const [stack, id] of [
      ["coa-dev-metric-service", /^MetricApiFn/],
      ["coa-dev-metric-service", /^ImportWorkerFn/],
      ["coa-dev-ontology", /ontology-engine$/],
    ] as const) {
      expect([id.source, dynamodbActions(stack, id)]).toEqual([
        id.source,
        READ,
      ]);
    }
  });

  it("China: nothing assumes the namespace API's role, and that role trusts only Lambda", () => {
    const assume = policyStatements(china).filter(
      (s) =>
        actionsOf(s.statement).includes("sts:AssumeRole") &&
        ["coa-dev-namespace", "coa-dev-sources", "coa-dev-ontology"].includes(
          s.stack,
        ) &&
        JSON.stringify(s.statement.Resource).match(
          /NamespaceApiFn|dz-project-access/,
        ),
    );
    expect(assume.map((s) => `${s.stack}/${s.id}`)).toEqual([]);
    const api = unit(china, "coa-dev-namespace", /^NamespaceApiFn/);
    const role = china["coa-dev-namespace"].Resources[api.roleId!];
    expect(role.Properties.AssumeRolePolicyDocument.Statement).toHaveLength(1);
  });
});

// ── model provider, guardrails, batch inference, memory ────────────────────

describe("model provider wiring", () => {
  const GATEWAY_URL = "https://gateway.example.com/v1";
  const GATEWAY_SECRET =
    "arn:aws-cn:secretsmanager:cn-northwest-1:123456789012:secret:coa/llm-gateway-key-AbCdEf";
  /** China again, with the gateway named as an operator would. */
  let chinaWithGateway: Record<string, Json>;
  beforeAll(() => {
    chinaWithGateway = synthApp(CHINA_REGION, {
      llm_base_url: GATEWAY_URL,
      llm_api_key_secret_arn: GATEWAY_SECRET,
    });
  }, 600_000);

  const MODEL_VARIABLES = [
    "BEDROCK_MODEL_ID",
    "BEDROCK_CHAT_MODEL_ID",
    "BEDROCK_EMBED_MODEL_ID",
    "LLM_MODEL_ID",
  ];
  const callsAModel = (templates: Record<string, Json>): ComputeUnit[] =>
    computeUnits(templates).filter((u) =>
      MODEL_VARIABLES.some((name) => name in u.env),
    );

  it("China: the six model-calling units name the gateway and nothing that selects a provider or screening", () => {
    const units = callsAModel(chinaWithGateway);
    expect(units.map(label).sort()).toEqual(
      [
        unit(chinaWithGateway, "coa-dev-serve", /Runtime/),
        unit(chinaWithGateway, "coa-dev-ontology", /ontology-engine$/),
        unit(chinaWithGateway, "coa-dev-sources", /db-enrichment-agent$/),
        unit(chinaWithGateway, "coa-dev-sources", /doc-kg-build$/),
        unit(chinaWithGateway, "coa-dev-metric-service", /^MetricApiFn/),
        unit(chinaWithGateway, "coa-dev-metric-service", /^ImportWorkerFn/),
      ]
        .map(label)
        .sort(),
    );
    for (const u of units) {
      expect([
        label(u),
        u.env.COA_LLM_BASE_URL,
        u.env.COA_LLM_API_KEY_SECRET_ARN,
      ]).toEqual([label(u), GATEWAY_URL, GATEWAY_SECRET]);
      expect(Object.keys(u.env)).not.toContain("COA_LLM_PROVIDER");
      expect(Object.keys(u.env)).not.toContain("COA_GUARDRAILS_ENABLED");
    }
    const blank = computeUnits(chinaWithGateway).flatMap((u) =>
      Object.entries(u.env)
        .filter(([name, value]) => name.startsWith("COA_") && value === "")
        .map(([name]) => `${label(u)}:${name}`),
    );
    expect(blank).toEqual([]);
  });

  it("China: each of their roles may read the gateway secret, and nothing else may", () => {
    const readers = policyStatements(chinaWithGateway).filter((s) =>
      JSON.stringify(s.statement.Resource).includes(GATEWAY_SECRET),
    );
    for (const reader of readers) {
      expect(reader.statement).toEqual({
        Effect: "Allow",
        Action: "secretsmanager:GetSecretValue",
        Resource: [GATEWAY_SECRET, `${GATEWAY_SECRET}-??????`],
      });
    }
    const roles = new Set(readers.flatMap((r) => r.roles));
    const expected = callsAModel(chinaWithGateway).map((u) => u.roleId);
    expect([...roles].sort()).toEqual([...new Set(expected)].sort());
  });

  it("China: the secret is referenced by ARN only; no template resolves or holds a secret value", () => {
    const text = JSON.stringify(chinaWithGateway);
    expect(text).toContain(GATEWAY_SECRET);
    // Only the identity provider's own, stack-created secrets are resolved at
    // deploy time (its database credentials); the gateway's key never is.
    for (const [stack, template] of Object.entries(chinaWithGateway)) {
      const resolved = JSON.stringify(template).includes(
        "{{resolve:secretsmanager",
      );
      expect([stack, resolved]).toEqual([stack, stack === "coa-dev-identity"]);
    }
    expect(JSON.stringify(chinaWithGateway["coa-dev-identity"])).not.toContain(
      GATEWAY_SECRET,
    );
    // The ARN occurs only as the variable's value and as an IAM resource.
    const occurrences = text.split(GATEWAY_SECRET).length - 1;
    const asVariable = computeUnits(chinaWithGateway).filter(
      (u) => u.env.COA_LLM_API_KEY_SECRET_ARN === GATEWAY_SECRET,
    ).length;
    const asResource = policyStatements(chinaWithGateway).filter((s) =>
      JSON.stringify(s.statement.Resource).includes(GATEWAY_SECRET),
    ).length;
    expect(occurrences).toBe(asVariable + 2 * asResource);
    // No stack creates a secret for it either.
    for (const secret of all(chinaWithGateway, "AWS::SecretsManager::Secret")) {
      expect(JSON.stringify(secret)).not.toMatch(/llm|gateway/i);
    }
  });

  it("China, credentialless and without the keys: placeholders, and the stacks that render them are blocked", () => {
    const blocked = Object.entries(china)
      .filter(([, template]) =>
        Object.keys(template.Rules ?? {}).includes("DeployBlockerLlmGateway"),
      )
      .map(([stack]) => stack)
      .sort();
    expect(blocked).toEqual([
      "coa-dev-metric-service",
      "coa-dev-ontology",
      "coa-dev-serve",
      "coa-dev-sources",
    ]);
    for (const template of Object.values(chinaWithGateway)) {
      expect(Object.keys(template.Rules ?? {})).not.toContain(
        "DeployBlockerLlmGateway",
      );
    }
  });

  it("China: no Bedrock, Marketplace or guardrail permission, no guardrail stack, parameter or variable", () => {
    const bedrock = policyStatements(china).filter((s) =>
      actionsOf(s.statement).some(
        (a) => a.startsWith("bedrock:") || a.startsWith("aws-marketplace:"),
      ),
    );
    expect(bedrock.map((s) => `${s.stack}/${s.id}`)).toEqual([]);
    expect(Object.keys(china)).not.toContain("coa-dev-guardrail");
    expect(typesStartingWith(china, "AWS::Bedrock::")).toEqual([]);
    const text = JSON.stringify(china);
    for (const gone of [
      "GUARDRAIL_SSM_PARAM",
      "RETRIEVAL_GUARDRAIL_ID",
      "RETRIEVAL_GUARDRAIL_VERSION",
      "/bedrock/",
      "bedrockretrievalguardrail",
      "COA_GUARDRAILS_ENABLED",
      "COA_CONTENT_SCREENER",
      "SERVE_GUARDRAILS_DISABLED",
      "ALLOW_NO_GUARDRAIL",
      "/Guardrails",
    ]) {
      expect(text).not.toContain(gone);
    }
  });

  it("China: no batch-inference role or variable, and no model ARN anywhere", () => {
    const text = JSON.stringify(china["coa-dev-sources"]);
    expect(text).not.toContain("BATCH_INFERENCE_ROLE_ARN");
    // Neither the deployment switch nor the per-run variable of the kg-build task.
    expect(JSON.stringify(china)).not.toContain("BATCH_INFERENCE");
    expect(text).not.toContain("bedrock-batch-inference");
    expect(text).not.toContain("model-invocation-job");
    expect(JSON.stringify(china)).not.toContain("BEDROCK_MODEL_ARN");
    expect(JSON.stringify(china)).not.toContain("bedrock_model_arn");
  });

  it("China: no AgentCore Memory resource, variable or permission", () => {
    expect(all(china, "AWS::BedrockAgentCore::Memory")).toEqual([]);
    expect(JSON.stringify(china)).not.toContain("MEMORY_ID");
    const memory = policyStatements(china).filter((s) =>
      actionsOf(s.statement).some(
        (a) => /Memory|Event/.test(a) && a.startsWith("bedrock-agentcore:"),
      ),
    );
    expect(memory.map((s) => `${s.stack}/${s.id}`)).toEqual([]);
  });

  it("China: every unit that embeds or uses a vector index gets the same dimension", () => {
    const needsDimension = computeUnits(china).filter(
      (u) =>
        "BEDROCK_EMBED_MODEL_ID" in u.env ||
        ("BEDROCK_MODEL_ID" in u.env && u.stack === "coa-dev-metric-service") ||
        "OSS_INDEX" in u.env ||
        "OSS_INDEX_PREFIX" in u.env ||
        "OSS_ONTOLOGY_INDEX" in u.env ||
        /AossSearchProxyFn/.test(u.id),
    );
    // serve runtime, search proxy, ontology engine, kg-build, metric API, import worker
    expect(needsDimension.map(label).sort()).toHaveLength(6);
    const values = needsDimension.map((u) => [
      label(u),
      u.env.BEDROCK_EMBED_DIMENSIONS,
    ]);
    expect(values).toEqual(needsDimension.map((u) => [label(u), "1024"]));
    // The older alias, where a stack still sets it, agrees.
    for (const u of computeUnits(china)) {
      if ("OSS_DIMENSIONS" in u.env) {
        expect(u.env.OSS_DIMENSIONS).toBe(u.env.BEDROCK_EMBED_DIMENSIONS);
      }
    }
  });

  it("China: BEDROCK_REGION on serve is still the deploy region", () => {
    const serve = unit(china, "coa-dev-serve", /Runtime/);
    expect(serve.env.BEDROCK_REGION ?? serve.env.AWS_REGION).toEqual({
      Ref: "AWS::Region",
    });
  });
});

// ── identity provider, token verifiers, web exposure ───────────────────────

describe("identity and web exposure wiring", () => {
  const JWKS_URI =
    "http://idp.coa-dev-services.local:8081/idp/realms/platform/protocol/openid-connect/certs";
  const JWKS_DOMAIN = "coa-dev-services.local";

  it("China: no Cognito and no CloudFront resource in any stack; the entry files stack only fills the entry's site bucket", () => {
    expect(typesStartingWith(china, "AWS::Cognito::")).toEqual([]);
    expect(typesStartingWith(china, "AWS::CloudFront::")).toEqual([]);
    expect(JSON.stringify(china)).not.toContain("cognito-idp");
    const web = china["coa-dev-web"];
    const deployments = resourcesOfType(web, "Custom::CDKBucketDeployment");
    expect(deployments).toHaveLength(1);
    expect(
      JSON.stringify(deployments[0].Properties.DestinationBucketName),
    ).toMatch(/coa-dev-identity:.*EntrySiteBucket/);
    // runtime-config.json is one of the sources; its deploy-time values (the
    // issuer, the two runtime ARNs) are substituted at deployment. Its fixed
    // keys ("/api", "/agentcore/…") are in the asset file, covered by the
    // entry constructs' own test of entryRuntimeConfig().
    const markers = JSON.stringify(deployments[0].Properties.SourceMarkers);
    expect(markers).toMatch(/coaissuer/);
    expect(markers).toMatch(/coamcpruntimearn/);
    // The bucket is pruned only when the public files (the MCP proxy's source
    // bundle) are one of the sources: a synth from an unbuilt checkout deploys
    // the runtime config alone and must not empty the bucket.
    // Holds whether or not packages/mcp-proxy/bundle exists when
    // this test runs. An operator's sample questions are never pruned.
    const sources = deployments[0].Properties.SourceBucketNames as unknown[];
    expect(deployments[0].Properties.Prune).toBe(sources.length > 1);
    expect(deployments[0].Properties.Exclude).toEqual(["questions/*"]);
    expect(resourcesOfType(web, "AWS::S3::Bucket")).toEqual([]);
    // It reads no Cognito parameter: none exists, and a template parameter
    // that names a missing SSM parameter fails the deployment.
    expect(JSON.stringify(web.Parameters)).not.toMatch(/userpool-id|cognito/);
  });

  it("China: the stack set is the stock one without guardrail, plus identity", () => {
    expect(Object.keys(china).sort()).toEqual(
      [
        "api",
        "auth",
        "authnz",
        "data-layer",
        "eni-warm",
        "identity",
        "mcp",
        "metric-service",
        "namespace",
        "network",
        "ontology",
        "serve",
        "sources",
        "storage",
        "vkg",
        "web",
      ].map((name) => `coa-dev-${name}`),
    );
  });

  it("China: phase 1 (network, eni-warm, identity) depends on nothing outside phase 1", () => {
    const PHASE_ONE = [
      "coa-dev-eni-warm",
      "coa-dev-identity",
      "coa-dev-network",
    ];
    for (const stack of PHASE_ONE) {
      const outside = transitiveDependencies(chinaDependencies, stack).filter(
        (dependency) => !PHASE_ONE.includes(dependency),
      );
      expect([stack, outside]).toEqual([stack, []]);
    }
    // And the verifiers of phase 2 depend on the identity stack, not the reverse.
    for (const stack of ["coa-dev-api", "coa-dev-serve", "coa-dev-mcp"]) {
      expect(transitiveDependencies(chinaDependencies, stack)).toContain(
        "coa-dev-identity",
      );
    }
  });

  it("China: the auth stack takes the stock OIDC path and publishes the issuer parameters", () => {
    const auth = china["coa-dev-auth"];
    const parameters = Object.fromEntries(
      resourcesOfType(auth, "AWS::SSM::Parameter").map((p) => [
        p.Properties.Name,
        p.Properties.Value,
      ]),
    );
    // What the API's authorizer and the serve runtime accept: the token the console's back end
    // forwards. What the MCP endpoint accepts: the MCP proxy's own client. Never one name for both.
    expect(parameters["/coa/userpool-client-id"]).toBe("coa-console");
    expect(parameters["/coa/mcp-client-id"]).toBe("coa-mcp-cli");
    expect(parameters["/coa/authentication-group-token-name"]).toBe("groups");
    expect(parameters["/coa/jwks-uri"]).toBe(JWKS_URI);
    // The public issuer, never the internal address.
    expect(String(parameters["/coa/issuer"])).toMatch(
      /^https:\/\/.+:8443\/idp\/realms\/platform$/,
    );
    expect(String(parameters["/coa/issuer"])).not.toContain("services.local");
    expect(auth.Outputs.IdpType.Value).toBe("OIDC");
  });

  it("China: without oidcSettings in the deployment config the auth stack carries placeholders and is blocked", () => {
    expect(Object.keys(china["coa-dev-auth"].Rules ?? {})).toContain(
      "DeployBlockerOidcSettings",
    );
    expect(
      JSON.stringify(china["coa-dev-auth"].Rules.DeployBlockerOidcSettings),
    ).toContain("oidcSettings");
  });

  it("China: the API authorizer and the MCP server fetch keys from the JWKS-only listener", () => {
    const authorizer = unit(china, "coa-dev-api", /^AuthorizerFn/);
    expect(authorizer.env.JWKS_URI).toBe(JWKS_URI);
    expect(authorizer.env.COA_OIDC_INTERNAL_JWKS_DOMAINS).toBe(JWKS_DOMAIN);
    const mcp = unit(china, "coa-dev-mcp", /Runtime/);
    expect(mcp.env.JWT_JWKS_URI).toBe(JWKS_URI);
    expect(mcp.env.COA_OIDC_INTERNAL_JWKS_DOMAINS).toBe(JWKS_DOMAIN);
    // No verifier is given a CA: the internal address needs none.
    expect(JSON.stringify(china)).not.toContain("COA_OIDC_CA_BUNDLE");
  });

  it("China: both runtimes attach the JwksClient group next to their own", () => {
    for (const stack of ["coa-dev-serve", "coa-dev-mcp"]) {
      const runtime = resourcesOfType(
        china[stack],
        "AWS::BedrockAgentCore::Runtime",
      )[0];
      const groups =
        runtime.Properties.NetworkConfiguration.NetworkModeConfig
          .SecurityGroups;
      expect(groups).toHaveLength(2);
      expect(JSON.stringify(groups[1])).toMatch(
        /coa-dev-identity:.*JwksClientSG/,
      );
    }
  });

  it("China: no verifier is admitted to the identity provider's main port", () => {
    const identity = china["coa-dev-identity"];
    const on8080 = resourcesOfType(
      identity,
      "AWS::EC2::SecurityGroupIngress",
    ).filter((r) => r.Properties.FromPort === 8080);
    // The initializer, and the entry service, which forwards two path prefixes.
    expect(
      on8080
        .map((r) => JSON.stringify(r.Properties.SourceSecurityGroupId))
        .map((source) => /InitializerSG|EntryServiceSG/.exec(source)?.[0])
        .sort(),
    ).toEqual(["EntryServiceSG", "InitializerSG"]);
    // No other stack adds a rule on the identity provider's group.
    for (const [stack, template] of Object.entries(china)) {
      if (stack === "coa-dev-identity") continue;
      for (const rule of resourcesOfType(
        template,
        "AWS::EC2::SecurityGroupIngress",
      )) {
        expect(JSON.stringify(rule.Properties.GroupId)).not.toMatch(
          /coa-dev-identity/,
        );
      }
    }
  });
});

// ── services that do not exist in the China partition ──────────────────────

describe("services absent from the China partition", () => {
  /** Resource-type prefixes (or whole types) of services Ningxia does not offer. */
  const ABSENT = [
    "AWS::Cognito::",
    "AWS::DataZone::",
    "AWS::OpenSearchServerless::",
    "AWS::Bedrock::Guardrail",
    "AWS::CloudFront::",
    "AWS::BedrockAgentCore::Memory",
  ];

  it("China: no template of the app contains a resource of any of them", () => {
    for (const prefix of ABSENT) {
      expect([prefix, typesStartingWith(china, prefix)]).toEqual([prefix, []]);
    }
  });
});

describe("API method integrations", () => {
  /** `METHOD path` → integration, for every method of the deployed OpenAPI document. */
  function integrations(templates: Record<string, Json>): Record<string, Json> {
    const api = all(templates, "AWS::ApiGateway::RestApi")[0];
    const found: Record<string, Json> = {};
    for (const [path, methods] of Object.entries<Json>(
      api.Properties.Body.paths,
    )) {
      for (const [method, operation] of Object.entries<Json>(methods)) {
        const integration = operation?.["x-amazon-apigateway-integration"];
        if (integration) found[`${method.toUpperCase()} ${path}`] = integration;
      }
    }
    return found;
  }

  it.each(["China"])(
    "%s: every Lambda-backed method is a proxy integration",
    () => {
      const found = integrations(china);
      expect(Object.keys(found).length).toBeGreaterThan(80);
      const lambdaBacked = Object.entries(found).filter(([, integration]) =>
        JSON.stringify(integration.uri ?? "").includes(":lambda:path"),
      );
      expect(lambdaBacked.length).toBeGreaterThan(80);
      // The API-auth wrapper tells a gateway call from a direct invoke by the
      // proxy event; a non-proxy integration would hand it a mapped payload.
      const notProxy = lambdaBacked
        .filter(([, integration]) => integration.type !== "aws_proxy")
        .map(([name]) => name);
      expect(notProxy).toEqual([]);
      // Everything else is answered by API Gateway itself.
      const others = Object.entries(found)
        .filter(
          ([, integration]) =>
            !JSON.stringify(integration.uri ?? "").includes(":lambda:path"),
        )
        .map(([name, integration]) => `${name}: ${integration.type}`);
      expect(others.filter((entry) => !entry.endsWith(": mock"))).toEqual([]);
      expect(others).toContain("GET /health: mock");
    },
  );
});

// ── nothing public ─────────────────────────────────────────────────────────

describe("China: everything is private", () => {
  it("every bucket blocks public access four ways", () => {
    const buckets = Object.entries(china).flatMap(([stack, template]) =>
      Object.entries<Json>(template.Resources ?? {})
        .filter(([, r]) => r.Type === "AWS::S3::Bucket")
        .map(([id, r]) => ({ name: `${stack}/${id}`, bucket: r })),
    );
    expect(buckets.length).toBeGreaterThanOrEqual(5);
    for (const { name, bucket } of buckets) {
      expect([name, bucket.Properties.PublicAccessBlockConfiguration]).toEqual([
        name,
        {
          BlockPublicAcls: true,
          BlockPublicPolicy: true,
          IgnorePublicAcls: true,
          RestrictPublicBuckets: true,
        },
      ]);
    }
  });

  it("the vector domain, the graph database and the identity provider's database are inside the VPC only", () => {
    const [domain] = all(china, "AWS::OpenSearchService::Domain");
    expect(domain.Properties.VPCOptions.SubnetIds.length).toBeGreaterThan(0);
    expect(domain.Properties.VPCOptions.SecurityGroupIds).toHaveLength(1);
    for (const instance of [
      ...all(china, "AWS::Neptune::DBInstance"),
      ...all(china, "AWS::RDS::DBInstance"),
    ]) {
      expect(instance.Properties.PubliclyAccessible ?? false).toBe(false);
    }
    expect(all(china, "AWS::RDS::DBInstance")).toHaveLength(1);
  });

  it("the identity provider's database names a full PostgreSQL version (cfn-lint W3691)", () => {
    const [database] = all(china, "AWS::RDS::DBInstance");
    expect(database.Properties.EngineVersion).toBe("16.13");
  });

  it("exactly one security-group rule admits the internet: the entry's port on its load balancer", () => {
    const WORLD = ["0.0.0.0/0", "::/0"];
    const open: string[] = [];
    for (const [stack, template] of Object.entries(china)) {
      for (const [id, resource] of Object.entries<Json>(
        template.Resources ?? {},
      )) {
        const rules: Json[] =
          resource.Type === "AWS::EC2::SecurityGroup"
            ? (resource.Properties.SecurityGroupIngress ?? [])
            : resource.Type === "AWS::EC2::SecurityGroupIngress"
              ? [resource.Properties]
              : [];
        for (const rule of rules) {
          if (WORLD.includes(rule.CidrIp) || WORLD.includes(rule.CidrIpv6)) {
            open.push(`${stack}/${id}:${rule.FromPort}`);
          }
        }
      }
    }
    expect(open).toEqual([
      expect.stringMatching(/^coa-dev-identity\/EntryLoadBalancerSG.*:8443$/),
    ]);
  });

  it("one internet-facing load balancer (the entry's, one listener), no task with a public address, no function URL, no public API", () => {
    const facing = Object.entries(china).flatMap(([stack, template]) =>
      resourcesOfType(template, "AWS::ElasticLoadBalancingV2::LoadBalancer")
        .filter((lb) => lb.Properties.Scheme !== "internal")
        .map((lb) => `${stack}:${lb.Properties.Type}`),
    );
    expect(facing).toEqual(["coa-dev-identity:network"]);
    expect(
      all(china, "AWS::ElasticLoadBalancingV2::Listener").map(
        (listener) => listener.Properties.Port,
      ),
    ).toEqual([8443]);
    for (const service of all(china, "AWS::ECS::Service")) {
      expect(
        service.Properties.NetworkConfiguration?.AwsvpcConfiguration
          ?.AssignPublicIp ?? "DISABLED",
      ).toBe("DISABLED");
    }
    expect(JSON.stringify(china)).not.toContain('"AssignPublicIp":"ENABLED"');
    expect(all(china, "AWS::Lambda::Url")).toEqual([]);
    const apis = [
      ...all(china, "AWS::ApiGateway::RestApi"),
      ...all(china, "AWS::ApiGatewayV2::Api"),
    ];
    expect(apis).toHaveLength(1);
    expect(apis[0].Properties.EndpointConfiguration.Types).toEqual(["PRIVATE"]);
    expect(all(china, "AWS::EC2::Instance")).toEqual([]);
  });
});

// ── region variables ───────────────────────────────────────────────────────

describe("China: no unit can fall back to another region", () => {
  it("every region variable a stack sets is the deploy region, never a literal", () => {
    const literal: string[] = [];
    let seen = 0;
    for (const u of computeUnits(china)) {
      for (const [name, value] of Object.entries(u.env)) {
        if (!/REGION/.test(name)) continue;
        seen += 1;
        if (JSON.stringify(value) !== '{"Ref":"AWS::Region"}') {
          literal.push(`${label(u)}:${name}=${JSON.stringify(value)}`);
        }
      }
    }
    expect(seen).toBeGreaterThanOrEqual(13);
    expect(literal).toEqual([]);
  });

  it("both AgentCore runtimes are told their region (the service sets none)", () => {
    for (const stack of ["coa-dev-serve", "coa-dev-mcp"]) {
      expect(unit(china, stack, /Runtime/).env.AWS_REGION).toEqual({
        Ref: "AWS::Region",
      });
    }
  });

  it("no template names a commercial region outside the API's example payloads", () => {
    for (const [stack, template] of Object.entries(china)) {
      const text = JSON.stringify(
        stack === "coa-dev-api"
          ? {
              ...template,
              Resources: Object.fromEntries(
                Object.entries<Json>(template.Resources).filter(
                  ([, r]) => r.Type !== "AWS::ApiGateway::RestApi",
                ),
              ),
            }
          : template,
      );
      expect([stack, text.match(/\b(us|eu|ap)-[a-z]+-\d\b/g) ?? []]).toEqual([
        stack,
        [],
      ]);
    }
  });
});

// ── deploy blockers ────────────────────────────────────────────────────────

describe("deploy blockers", () => {
  /** Stack → sorted blocker ids, for every stack that carries at least one. */
  const blockers = (
    templates: Record<string, Json>,
  ): Record<string, string[]> =>
    Object.fromEntries(
      Object.entries(templates)
        .map(([stack, template]): [string, string[]] => [
          stack.replace(/^coa-dev-/, ""),
          Object.keys(template.Rules ?? {})
            .filter((rule) => rule.startsWith("DeployBlocker"))
            .map((rule) => rule.slice("DeployBlocker".length))
            .sort(),
        ])
        .filter(([, ids]) => ids.length > 0),
    );

  /** Stacks whose units call a model: blocked while the gateway or a model name is a stand-in. */
  const MODEL_STACKS = ["metric-service", "ontology", "serve", "sources"];

  it("China, no input at all: only stand-ins of the deployment's inputs, no unfinished work", () => {
    const expected: Record<string, string[]> = {
      // Stand-ins of a synth without the deployment's inputs.
      auth: ["OidcSettings"],
      identity: ["IdpAdminEmail"],
    };
    for (const stack of MODEL_STACKS) {
      expected[stack] = ["LlmGateway", "ModelMap"];
    }
    expect(blockers(china)).toEqual(expected);
  });

  // The inputs of a real deployment, each with what it clears:
  //   idp_admin_username (or idp_admin_email) identity: IdpAdminEmail
  //   llm_base_url + llm_api_key_secret_arn   the four model stacks: LlmGateway
  //   /coa/config with the model names        the four model stacks: ModelMap
  //   /coa/config with oidcSettings           auth: OidcSettings
  // The issuer is checked against the entry's address, which every synth is
  // handed (entry_eip_allocation_id + entry_ip_address, from the addresses
  // stack; this is the address the test syntheses use, named again here).
  const DEPLOYMENT_CONTEXT = {
    // The first administrator named by a login name, without an e-mail.
    idp_admin_username: "admin",
    llm_base_url: "https://gateway.example.com/v1",
    llm_api_key_secret_arn:
      "arn:aws-cn:secretsmanager:cn-northwest-1:123456789012:secret:coa/gateway-AbCdEf",
    entry_eip_allocation_id: "eipalloc-0123456789abcdef0",
    entry_ip_address: "203.0.113.10",
  };
  const DEPLOYMENT_CONFIG = {
    idpType: "OIDC",
    oidcSettings: {
      issuerUrl: "https://203.0.113.10:8443/idp/realms/platform",
      clientId: "coa-console",
      mcpClientId: "coa-mcp-cli",
      groupClaim: "groups",
      jwksUri:
        "http://idp.coa-dev-services.local:8081/idp/realms/platform/protocol/openid-connect/certs",
    },
    claimsMappings: [{ groupValue: "Admin", mappedRoles: ["platform-admin"] }],
    bedrockLlmModelId: "query-model",
    bedrockInductionLlmModelId: "induction-model",
    bedrockChatModelId: "chat-model",
    bedrockGroundingLlmModelId: "grounding-model",
    bedrockEmbedModelId: "embed-model",
    bedrockEmbedDimensions: 1024,
    allowedOverrideModels: ["override-a", "override-b"],
  };

  it("China, the context inputs without the config: phase 1 is clear; the config's stand-ins remain", () => {
    const withContext = blockers(synthApp(CHINA_REGION, DEPLOYMENT_CONTEXT));
    const expected: Record<string, string[]> = { auth: ["OidcSettings"] };
    for (const stack of MODEL_STACKS) expected[stack] = ["ModelMap"];
    expect(withContext).toEqual(expected);
  });

  it("China, a complete set of inputs: no stack carries a blocker", () => {
    const complete = synthAppWithConfig(
      CHINA_REGION,
      DEPLOYMENT_CONTEXT,
      DEPLOYMENT_CONFIG,
    );
    expect(Object.keys(complete)).toHaveLength(16);
    expect(blockers(complete)).toEqual({});
    for (const template of Object.values(complete)) {
      expect(Object.keys(template.Parameters ?? {})).not.toContain(
        "DeployBlockerState",
      );
    }
    // The config reached the stacks: the model names, and the override list
    // as the serve runtime's 40th variable.
    const [serve] = computeUnits(complete).filter(
      (u) => u.kind === "runtime" && u.stack === "coa-dev-serve",
    );
    expect(serve.env.BEDROCK_MODEL_ID).toBe("query-model");
    expect(serve.env.ALLOWED_OVERRIDE_MODELS).toBe("override-a,override-b");
    expect(Object.keys(serve.env)).toHaveLength(36);
  });

  it("China: the network and eni-warm stacks (phase 1) and the stacks with nothing pending carry none", () => {
    const blocked = Object.keys(blockers(china));
    for (const stack of [
      "network",
      "eni-warm",
      "api",
      "authnz",
      "vkg",
      "storage",
      "namespace",
      "data-layer",
      "mcp",
      "web",
    ]) {
      expect(blocked).not.toContain(stack);
    }
  });

  it("each blocker is a rule without condition whose assertion no parameter value can satisfy, with its reason", () => {
    for (const [stack, template] of Object.entries(china)) {
      const rules = Object.entries<Json>(template.Rules ?? {}).filter(([id]) =>
        id.startsWith("DeployBlocker"),
      );
      if (rules.length === 0) continue;
      expect(template.Parameters.DeployBlockerState).toMatchObject({
        Default: "blocked",
        AllowedValues: ["blocked"],
      });
      for (const [id, rule] of rules) {
        expect([stack, id, rule.RuleCondition]).toEqual([stack, id, undefined]);
        expect(rule.Assertions).toHaveLength(1);
        expect(rule.Assertions[0].Assert).toEqual({
          "Fn::Equals": [{ Ref: "DeployBlockerState" }, "deployable"],
        });
        expect(rule.Assertions[0].AssertDescription).toMatch(
          /^NOT DEPLOYABLE \([A-Za-z0-9]+\): .{40,}/,
        );
      }
    }
  });
});

// ── network assumptions of the wired pieces ────────────────────────────────

describe("China: network paths the wiring relies on", () => {
  /** Egress rules of a security group, inline ones and separate resources alike. */
  function egressOf(template: Json, groupIdPattern: RegExp): Json[] {
    const [groupId, group] = Object.entries<Json>(template.Resources).find(
      ([id, r]) =>
        r.Type === "AWS::EC2::SecurityGroup" && groupIdPattern.test(id),
    )!;
    return [
      ...(group.Properties.SecurityGroupEgress ?? []),
      ...resourcesOfType(template, "AWS::EC2::SecurityGroupEgress")
        .filter((r) => JSON.stringify(r.Properties.GroupId).includes(groupId))
        .map((r) => r.Properties),
    ];
  }
  const allows443ToAnywhere = (rules: Json[]): boolean =>
    rules.some(
      (r) =>
        r.CidrIp === "0.0.0.0/0" &&
        (r.IpProtocol === "-1" || (r.FromPort <= 443 && r.ToPort >= 443)),
    );

  it("a created VPC has a NAT gateway and the S3 gateway endpoint", () => {
    // NAT: the model gateway (public HTTPS), the Glue connection's subnet (Secrets
    // Manager and KMS for the Athena managed connector), image pulls for the
    // identity provider. S3 gateway: the initializer's CloudFormation response.
    const network = china["coa-dev-network"];
    expect(
      resourcesOfType(network, "AWS::EC2::NatGateway").length,
    ).toBeGreaterThanOrEqual(1);
    const gateways = resourcesOfType(network, "AWS::EC2::VPCEndpoint")
      .filter((e) => e.Properties.VpcEndpointType !== "Interface")
      .map((e) => JSON.stringify(e.Properties.ServiceName));
    expect(gateways.some((name) => name.includes(".s3"))).toBe(true);
  });

  it("tasks, functions and the serve runtime can reach HTTPS outside the VPC (the model gateway, through NAT)", () => {
    const network = china["coa-dev-network"];
    expect(allows443ToAnywhere(egressOf(network, /^EcsSG/))).toBe(true);
    expect(allows443ToAnywhere(egressOf(network, /^LambdaSG/))).toBe(true);
    expect(
      allows443ToAnywhere(egressOf(china["coa-dev-serve"], /^AgentCoreSG/)),
    ).toBe(true);
  });

  it("the identity provider's initializer can answer CloudFormation (HTTPS out), and the verifier group cannot leave for anything but the key listener", () => {
    const identity = china["coa-dev-identity"];
    expect(allows443ToAnywhere(egressOf(identity, /InitializerSG/))).toBe(true);
    const jwksClient = egressOf(identity, /JwksClientSG/).filter(
      (r) => r.IpProtocol !== "icmp",
    );
    expect(jwksClient.map((r) => [r.FromPort, r.ToPort])).toEqual([
      [8081, 8081],
    ]);
  });

  it("the Glue connection for JDBC sources sits in a private subnet with egress", () => {
    const sources = JSON.stringify(china["coa-dev-sources"]);
    // The federation provisioner is told the first private subnet of the VPC.
    expect(sources).toMatch(
      /coa-dev-network:ExportsOutputRefVpcPrivateSubnet1Subnet/,
    );
  });

  it("the data-lake administrator is registered by the stock custom resource, which installs nothing at run time", () => {
    const sources = china["coa-dev-sources"];
    const admins = Object.entries<Json>(sources.Resources).filter(
      ([id, r]) =>
        /LfAdmin/.test(id) && r.Type === "AWS::CloudFormation::CustomResource",
    );
    expect(admins).toHaveLength(1);
    expect(admins[0][1].Properties).not.toHaveProperty("InstallLatestAwsSdk");
    expect(admins[0][1].Properties.RoleArn).toBeDefined();
  });
});

// ── API authentication through the entry, downloads by ticket ──────────────

describe("API authentication through the entry (docs/cn/interfaces/api-auth.md §6)", () => {
  const WRAPPER = "coa_common.api_auth_wrapper.handler";
  const ENTRY_ROLE_ARN = {
    "Fn::ImportValue": expect.stringMatching(
      /^coa-dev-identity:.*EntryTaskDefTaskRole.*Arn/,
    ),
  };
  const restApi = (templates: Record<string, Json>): Json =>
    all(templates, "AWS::ApiGateway::RestApi")[0].Properties;
  const operations = (templates: Record<string, Json>): Json[] =>
    Object.values<Json>(restApi(templates).Body.paths).flatMap((methods) =>
      Object.values<Json>(methods).filter(
        (operation) => operation && typeof operation === "object",
      ),
    );
  /** Statements of policies attached, in any stack, to the entry's role. */
  const entryStatements = (): { stack: string; statement: Json }[] =>
    Object.entries(china).flatMap(([stack, template]) =>
      Object.values<Json>(template.Resources)
        .filter(
          (r) =>
            r.Type === "AWS::IAM::Policy" &&
            JSON.stringify(r.Properties.Roles).includes("EntryTaskDefTaskRole"),
        )
        .flatMap((r) =>
          r.Properties.PolicyDocument.Statement.map((statement: Json) => ({
            stack,
            statement,
          })),
        ),
    );

  it("China: every method is AWS_IAM and none carries an authorizer", () => {
    const body = restApi(china).Body;
    expect(body.components.securitySchemes).toEqual({
      sigv4: {
        type: "apiKey",
        name: "Authorization",
        in: "header",
        "x-amazon-apigateway-authtype": "awsSigv4",
      },
    });
    const all = operations(china);
    expect(all.length).toBeGreaterThan(100);
    expect(
      all.filter((o) => JSON.stringify(o.security) !== '[{"sigv4":[]}]'),
    ).toEqual([]);
    expect(JSON.stringify(body)).not.toContain(
      "x-amazon-apigateway-authorizer",
    );
    // No binary media type: a request body must reach the Lambda as text.
    expect(restApi(china).BinaryMediaTypes).toBeUndefined();
  });

  it("China: the resource policy allows the entry's role and denies everything else explicitly", () => {
    const statements = restApi(china).Policy.Statement;
    expect(statements).toEqual([
      {
        Effect: "Allow",
        Principal: { AWS: ENTRY_ROLE_ARN },
        Action: "execute-api:Invoke",
        Resource: "execute-api:/*",
      },
      {
        Sid: "DenyCallsOutsideTheVpcEndpoint",
        Effect: "Deny",
        Principal: { AWS: "*" },
        Action: "execute-api:Invoke",
        Resource: "execute-api:/*",
        Condition: {
          StringNotEquals: {
            "aws:SourceVpce": {
              "Fn::ImportValue": expect.stringMatching(
                /^coa-dev-network:.*ExecuteApiEndpoint/,
              ),
            },
          },
        },
      },
      {
        Sid: "DenyEveryPrincipalButTheEntry",
        Effect: "Deny",
        Principal: { AWS: "*" },
        Action: "execute-api:Invoke",
        Resource: "execute-api:/*",
        Condition: { ArnNotEquals: { "aws:PrincipalArn": ENTRY_ROLE_ARN } },
      },
    ]);
  });

  it("China: exactly the eight integration Lambdas run behind the wrapper, and only three accept a direct invocation", () => {
    const wrapped = computeUnits(china).filter(
      (u) =>
        u.kind === "lambda" &&
        china[u.stack].Resources[u.id].Properties.Handler === WRAPPER,
    );
    const table = Object.fromEntries(
      wrapped.map((u) => [
        JSON.stringify(
          china[u.stack].Resources[u.id].Properties.FunctionName,
        ).replace(/"/g, ""),
        [
          u.env.COA_API_AUTH_MODE,
          u.env.COA_API_AUTH_TARGET_HANDLER,
          u.env.COA_API_AUTH_DIRECT_INVOKE,
        ],
      ]),
    );
    expect(table).toEqual({
      "coa-dev-namespace-api": [
        "entry-iam",
        "coa_control_plane.namespace.namespace_api_handler.handler",
        "deny",
      ],
      "coa-dev-roles-api": [
        "entry-iam",
        "coa_control_plane.roles.namespace_roles_handler.handler",
        "deny",
      ],
      "coa-dev-platform-roles-api": [
        "entry-iam",
        "coa_control_plane.roles.list_platform_roles_handler.handler",
        "deny",
      ],
      "coa-dev-grants-api": [
        "entry-iam",
        "coa_control_plane.grants.grants_handler.handler",
        "deny",
      ],
      "coa-dev-sources-api": [
        "entry-iam",
        "coa_sources.api.sources_handler.handler",
        "allow",
      ],
      "coa-dev-metric-api": [
        "entry-iam",
        "coa_metrics.api.metric_api_handler.handler",
        "allow",
      ],
      "coa-dev-ontology-api-proxy": [
        "entry-iam",
        "coa_ontology.api_proxy_handler.handler",
        "allow",
      ],
      "coa-dev-data-layer-api": [
        "entry-iam",
        "coa_data_layer.handler.handler",
        "deny",
      ],
    });
    for (const u of wrapped) {
      expect(u.env.COA_API_AUTH_ENTRY_ROLE_ARN).toEqual(ENTRY_ROLE_ARN);
      expect(JSON.stringify(u.env.COA_API_AUTH_ENTRY_ROLE_ID)).toMatch(
        /coa-dev-identity:.*EntryTaskDefTaskRole.*RoleId/,
      );
    }
    // No other function knows the wrapper's variables (the 501 stub, the
    // authorizer and the workers are not wrapped).
    const strays = computeUnits(china).filter(
      (u) =>
        !wrapped.some((w) => label(w) === label(u)) &&
        Object.keys(u.env).some((name) => name.startsWith("COA_API_AUTH_")),
    );
    expect(strays.map(label)).toEqual([]);
  });

  it("the web ACL has the size rule, the managed rule group and a rate rule that keys on the forwarded address", () => {
    const rules = (templates: Record<string, Json>): Json[] =>
      all(templates, "AWS::WAFv2::WebACL")[0].Properties.Rules;
    const rate = (templates: Record<string, Json>): Json =>
      rules(templates).find((r) => r.Name === "RateLimitPerIp")!.Statement
        .RateBasedStatement;
    // The entry is the API's only caller, so the client's address is the one
    // it forwards.
    expect(rate(china)).toEqual({
      Limit: 2000,
      AggregateKeyType: "FORWARDED_IP",
      ForwardedIPConfig: {
        HeaderName: "X-Forwarded-For",
        FallbackBehavior: "MATCH",
      },
    });
    const others = (templates: Record<string, Json>): Json[] =>
      rules(templates).filter((r) => r.Name !== "RateLimitPerIp");
    expect(others(china).map((r) => r.Name)).toEqual([
      "SizeRestrictions-QueryString-ExceptPaginatedTables",
      "AWS-AWSManagedRulesCommonRuleSet",
    ]);
    // The managed rule group with its one exclusion (so its 8 KB body rule
    // stays).
    const managed = others(china).find(
      (r) => r.Name === "AWS-AWSManagedRulesCommonRuleSet",
    )!.Statement.ManagedRuleGroupStatement;
    expect(managed.ExcludedRules).toEqual([
      { Name: "SizeRestrictions_QUERYSTRING" },
    ]);
  });

  it("China: the entry finds its back ends in SSM, the API by its own host name", () => {
    const parameters = Object.fromEntries(
      Object.entries(china).flatMap(([stack, template]) =>
        resourcesOfType(template, "AWS::SSM::Parameter")
          .filter((p) =>
            String(p.Properties.Name).startsWith("/coa/dev/entry/"),
          )
          .map((p) => [p.Properties.Name, [stack, p.Properties.Value]]),
      ),
    );
    expect(Object.keys(parameters).sort()).toEqual([
      "/coa/dev/entry/api-invoke-url",
      "/coa/dev/entry/authorizer-function-arn",
      "/coa/dev/entry/ca-certificate",
      "/coa/dev/entry/download-bucket-metric",
      "/coa/dev/entry/download-bucket-ontology",
      "/coa/dev/entry/mcp-runtime-arn",
      "/coa/dev/entry/serve-runtime-arn",
    ]);
    // https://<api-id>.execute-api.<region>.<suffix>/<stage>/ — resolved by the
    // execute-api endpoint's private DNS.
    const [, url] = parameters["/coa/dev/entry/api-invoke-url"];
    const parts = url["Fn::Join"][1];
    expect(parts[0]).toBe("https://");
    expect(parts[1]).toEqual({ Ref: expect.stringMatching(/^RestApi/) });
    expect(parts[2]).toBe(".execute-api.");
    expect(JSON.stringify(parts)).toContain('{"Ref":"AWS::URLSuffix"}');
    const endpoint = resourcesOfType(
      china["coa-dev-network"],
      "AWS::EC2::VPCEndpoint",
    ).find((e) =>
      JSON.stringify(e.Properties.ServiceName).includes("execute-api"),
    )!;
    expect(endpoint.Properties.PrivateDnsEnabled).toBe(true);
  });

  // The entry answers 404 for a route its shipped table
  // does not have, and asks the authorizer for one it has; a route the API
  // stack adds or filters must show up here.
  describe("the entry's shipped route table equals the API's methods", () => {
    const HTTP = ["get", "post", "put", "delete", "patch", "options", "head"];
    const shipped = (
      JSON.parse(
        fs.readFileSync(
          path.resolve(
            __dirname,
            "../../entry/src/coa_entry/api_routes_table.json",
          ),
          "utf8",
        ),
      ).routes as [string, string][]
    )
      .map(([method, route]) => `${method} ${route}`)
      .sort();

    it.each([["China", () => china]] as const)("%s", (_name, templates) => {
      const [api] = all(templates(), "AWS::ApiGateway::RestApi");
      const paths = api.Properties.Body.paths as Record<string, Json>;
      const operations = Object.entries(paths).flatMap(([route, item]) =>
        Object.entries<Json>(item)
          .filter(([method]) => HTTP.includes(method))
          .map(([method, operation]) => ({
            key: `${method.toUpperCase()} ${route}`,
            type: operation["x-amazon-apigateway-integration"]?.type,
          })),
      );
      expect(operations.map((o) => o.key).sort()).toEqual(shipped);
      expect(operations).toHaveLength(156);
      const byType = (type: string) =>
        operations.filter((o) => o.type === type).length;
      expect([byType("aws_proxy"), byType("mock")]).toEqual([86, 70]);
    });
  });

  it("China: the entry is told entry-iam by the switches module, and the log metric filters add no log resource policy", () => {
    const entry = computeUnits({
      "coa-dev-identity": china["coa-dev-identity"],
    }).filter((u) => u.kind === "container" && /Entry/.test(u.id));
    expect(entry).toHaveLength(1);
    expect(entry[0].env.ENTRY_API_AUTH).toBe("entry-iam");
    // No idle timeout is set from the stacks (the entry's default is below
    // the limit it refuses).
    expect(Object.keys(entry[0].env).filter((n) => /IDLE/.test(n))).toEqual([]);
    expect(
      all({ i: china["coa-dev-identity"] }, "AWS::Logs::MetricFilter"),
    ).toHaveLength(4);
    // CloudWatch Logs allows 10 resource policies per region, and an account
    // may hold some already: the stock one stays the only one this deployment
    // adds.
    const policies = Object.entries(china).flatMap(([stack, template]) =>
      Object.values<Json>(template.Resources ?? {})
        .filter(
          (r) =>
            r.Type === "AWS::Logs::ResourcePolicy" ||
            r.Type === "Custom::CloudwatchLogResourcePolicy",
        )
        .map(() => stack),
    );
    expect(policies.sort()).toEqual(["coa-dev-ontology"]);
  });

  it("China: the entry's role gets exactly what it calls, each from the stack that owns the target", () => {
    // (The identity stack's own grants are the entry construct's: its
    // parameters, its certificate secret, its site bucket.)
    const granted = entryStatements()
      .filter(({ stack }) => stack !== "coa-dev-identity")
      .map(
        ({ stack, statement }) =>
          `${stack}: ${actionsOf(statement).sort().join(",")}`,
      );
    expect(granted.sort()).toEqual(
      [
        "coa-dev-api: execute-api:Invoke",
        "coa-dev-api: lambda:InvokeFunction",
        "coa-dev-mcp: bedrock-agentcore:InvokeAgentRuntime",
        "coa-dev-metric-service: s3:GetObject",
        "coa-dev-metric-service: s3:ListBucket",
        "coa-dev-metric-service: s3:PutObject",
        "coa-dev-serve: bedrock-agentcore:InvokeAgentRuntime",
        "coa-dev-storage: s3:GetObject",
        "coa-dev-storage: s3:ListBucket",
        "coa-dev-storage: s3:PutObject",
      ].sort(),
    );
    const of = (stack: string, action: string): Json =>
      entryStatements().find(
        (s) => s.stack === stack && actionsOf(s.statement).includes(action),
      )!.statement;
    expect(
      JSON.stringify(of("coa-dev-api", "lambda:InvokeFunction").Resource),
    ).toMatch(/AuthorizerFn/);
    const objects = JSON.stringify(
      of("coa-dev-storage", "s3:GetObject").Resource,
    );
    for (const prefix of [
      "/proposals/*",
      "/downloads/*",
      "/download-tickets/*",
    ]) {
      expect(objects).toContain(prefix);
    }
    expect(
      JSON.stringify(of("coa-dev-metric-service", "s3:GetObject").Resource),
    ).toContain("/*/exports/*");
    for (const stack of ["coa-dev-storage", "coa-dev-metric-service"]) {
      expect(JSON.stringify(of(stack, "s3:PutObject").Resource)).toMatch(
        /\/download-tickets\/\*"\]\]\}$/,
      );
      expect(of(stack, "s3:ListBucket").Condition).toEqual({
        StringLike: { "s3:prefix": ["download-tickets/*"] },
      });
    }
    // The identity stack itself grants the entry no runtime and no API.
    const own = JSON.stringify(china["coa-dev-identity"]);
    expect(own).not.toContain("InvokeAgentRuntime");
    expect(own).not.toContain("execute-api:Invoke");
  });

  it("China: only the entry, the data-layer function and the MCP runtime may invoke a runtime, each by exact ARN", () => {
    const invokers = policyStatements(china).filter((s) =>
      actionsOf(s.statement).some((a) => a.includes("InvokeAgentRuntime")),
    );
    expect(
      invokers
        .map((s) => `${s.stack}/${s.id.replace(/[0-9A-F]{8}$/, "")}`)
        .sort(),
    ).toEqual([
      "coa-dev-data-layer/DataLayerApiFnServiceRoleDefaultPolicy",
      "coa-dev-mcp/EntryInvokeMcpRuntime",
      "coa-dev-mcp/McpRuntimeExecutionRoleDefaultPolicy",
      "coa-dev-serve/EntryInvokeRuntime",
    ]);
    for (const invoker of invokers) {
      expect(JSON.stringify(invoker.statement.Resource)).not.toContain(
        "runtime/*",
      );
    }
  });

  it("China: both runtimes use IAM inbound authentication, wired by the one helper; the data-layer function is told", () => {
    for (const [stack, audience] of [
      ["coa-dev-serve", 2],
      ["coa-dev-mcp", 1],
    ] as const) {
      const template = Template.fromJSON(china[stack]);
      assertRuntimeInboundAuthConsistent(template, { partition: "aws-cn" });
      const runtime = unit(china, stack, /Runtime/);
      expect(runtime.env.AGENTCORE_INBOUND_AUTH).toBe("iam");
      expect(runtime.env.JWT_JWKS_URI).toBe(
        "http://idp.coa-dev-services.local:8081/idp/realms/platform/protocol/openid-connect/certs",
      );
      expect(
        JSON.stringify(runtime.env.JWT_CLIENT_ID).split("Ref").length - 1,
      ).toBe(audience);
    }
    expect(
      unit(china, "coa-dev-data-layer", /^DataLayerApiFn/).env
        .AGENTCORE_INBOUND_AUTH,
    ).toBe("iam");
  });
});

describe("downloads by one-time ticket (docs/cn/interfaces/api-auth.md §6.4, §7)", () => {
  const ticketRules = (bucket: Json): Json[] =>
    (bucket.Properties.LifecycleConfiguration?.Rules ?? []).filter(
      (rule: Json) => rule.Prefix === "download-tickets/",
    );
  const ticketBuckets = (): Json[] => [
    Object.values<Json>(china["coa-dev-storage"].Resources).find(
      (r) =>
        r.Type === "AWS::S3::Bucket" &&
        JSON.stringify(r.Properties.BucketName).includes("ontology-artifacts"),
    )!,
    Object.values<Json>(china["coa-dev-metric-service"].Resources).find(
      (r) =>
        r.Type === "AWS::S3::Bucket" &&
        JSON.stringify(r.Properties.BucketName).includes("metric-osi"),
    )!,
  ];

  it("China: both ticket buckets expire tickets after a day, their old versions too, and remove the delete markers", () => {
    for (const bucket of ticketBuckets()) {
      expect(bucket.Properties.VersioningConfiguration.Status).toBe("Enabled");
      expect(ticketRules(bucket)).toEqual([
        {
          Id: "ExpireDownloadTickets",
          Prefix: "download-tickets/",
          Status: "Enabled",
          ExpirationInDays: 1,
          NoncurrentVersionExpiration: { NoncurrentDays: 1 },
        },
        {
          Id: "RemoveExpiredDownloadTicketDeleteMarkers",
          Prefix: "download-tickets/",
          Status: "Enabled",
          ExpiredObjectDeleteMarker: true,
        },
      ]);
    }
  });

  it("China: the two minters are told to hand out tickets, and nothing else is", () => {
    const told = computeUnits(china).filter(
      (u) => "COA_DOWNLOAD_DELIVERY" in u.env,
    );
    expect(told.map((u) => [u.stack, u.env.COA_DOWNLOAD_DELIVERY])).toEqual(
      expect.arrayContaining([
        ["coa-dev-ontology", "entry-ticket"],
        ["coa-dev-metric-service", "entry-ticket"],
      ]),
    );
    expect(told).toHaveLength(2);
    expect(told.map((u) => u.id).sort()).toEqual([
      expect.stringMatching(/^MetricApiFn/),
      expect.stringMatching(/ontology-engine$/),
    ]);
  });

  it("China: only the minters and the entry can write under download-tickets/", () => {
    // Every Allow of s3:PutObject that reaches the ticket prefix of one of the
    // two buckets, minus the roles that carry an explicit Deny on that prefix.
    const reaches = (statement: Json): boolean => {
      const resource = JSON.stringify(statement.Resource);
      const bucket = /OntologyArtifactsBucket|OsiBucket/.test(resource);
      // The whole bucket, the prefix itself, or a key pattern whose first
      // segment is a wildcard (`/*/imports/...` also matches
      // `download-tickets/imports/...`).
      const prefix =
        /"\/\*"\]/.test(resource) ||
        /"\/\*\//.test(resource) ||
        resource.includes("/download-tickets/");
      return bucket && prefix;
    };
    const writes = (statement: Json): boolean =>
      actionsOf(statement).some(
        (a) => a === "s3:PutObject" || a === "s3:*" || a === "s3:Put*",
      );
    const key = (s: { stack: string; roles: string[] }): string =>
      // A role of another stack (the entry's) is named by an import, not a Ref.
      `${s.stack}/${s.roles
        .join("+")
        .replace(/[0-9A-F]{8}$/, "")
        .replace("undefined", "(the entry's role)")}`;
    const statements = policyStatements(china).filter(
      (s) => writes(s.statement) && reaches(s.statement),
    );
    const denied = new Set(
      statements.filter((s) => s.statement.Effect === "Deny").map(key),
    );
    const allowed = [
      ...new Set(
        statements.filter((s) => s.statement.Effect === "Allow").map(key),
      ),
    ].filter((holder) => !denied.has(holder));
    expect(allowed.sort()).toEqual([
      "coa-dev-metric-service/(the entry's role)",
      "coa-dev-metric-service/MetricApiFnServiceRole",
      "coa-dev-ontology/OntologyTaskDefTaskRole",
      "coa-dev-storage/(the entry's role)",
    ]);
    // The serve runtime's stock grant covers the whole artifacts bucket: the
    // ticket prefix is taken out of it.
    // So is the import worker's: its checkpoint pattern starts with a
    // wildcard segment.
    expect([...denied].sort()).toEqual([
      "coa-dev-metric-service/ImportWorkerFnServiceRole",
      "coa-dev-serve/AgentCoreRuntimeExecutionRole",
    ]);
  });

  it("China: the three buckets a browser uploads to admit the Launchpad console's origin, with its port, and no other", () => {
    const origins = Object.entries(china).flatMap(([stack, template]) =>
      resourcesOfType(template, "AWS::S3::Bucket")
        .filter((b) => b.Properties.CorsConfiguration)
        .map((b) => [
          stack,
          JSON.stringify(
            b.Properties.CorsConfiguration.CorsRules[0].AllowedOrigins,
          ),
        ]),
    );
    expect(origins.map(([stack]) => stack).sort()).toEqual([
      "coa-dev-metric-service",
      "coa-dev-sources",
      "coa-dev-storage",
    ]);
    // COA's pages load from the console's address, so that is the origin a
    // presigned upload comes from. One origin: not a wildcard, and not the
    // entry's as well - no page is served from the entry. It is
    // handed in, so it is a literal in every stack: no stack imports an
    // address from the identity stack.
    expect(ADDRESS_CONTEXT.launchpad_origin).toBe("https://203.0.113.20:8443");
    for (const [, origin] of origins) {
      expect(origin).toBe(JSON.stringify([ADDRESS_CONTEXT.launchpad_origin]));
    }
    const everyRule = Object.values(china).flatMap((template) =>
      resourcesOfType(template, "AWS::S3::Bucket").flatMap(
        (b) => (b.Properties.CorsConfiguration?.CorsRules ?? []) as Json[],
      ),
    );
    expect(everyRule).toHaveLength(3);
    expect(JSON.stringify(everyRule)).not.toContain(
      ADDRESS_CONTEXT.entry_ip_address,
    );
    expect(
      everyRule.flatMap((rule) => rule.AllowedOrigins as string[]),
    ).toEqual(Array(3).fill(ADDRESS_CONTEXT.launchpad_origin));
    // What each bucket lets that origin do: the upload, and the read where a
    // page reads back.
    expect(
      everyRule.map((rule) => [...rule.AllowedMethods].sort().join(",")).sort(),
    ).toEqual(["GET,HEAD,PUT", "GET,PUT", "PUT"]);
    expect(JSON.stringify(china)).not.toMatch(
      /"Fn::ImportValue":"coa-dev-identity:[^"]*ElasticIp/,
    );
    expect(
      resourcesOfType(china["coa-dev-identity"], "AWS::EC2::EIP"),
    ).toHaveLength(0);
    // And no function is told that any origin will do: every one that names
    // an origin in its answers names the console's, the only origin a page
    // of this deployment has.
    const named = computeUnits(china).filter(
      (u) => u.env.ALLOWED_ORIGIN !== undefined,
    );
    expect(named.length).toBeGreaterThan(0);
    expect(
      named
        .filter(
          (u) => u.env.ALLOWED_ORIGIN !== ADDRESS_CONTEXT.launchpad_origin,
        )
        .map(label),
    ).toEqual([]);
  });
});

// ── every SSM parameter a stack reads is written by a stack ────────────────

describe("SSM parameters read at deployment", () => {
  /** Names read through template parameters and dynamic references. */
  function read(templates: Record<string, Json>): Map<string, string[]> {
    const found = new Map<string, string[]>();
    const add = (name: string, stack: string) =>
      found.set(name, [...(found.get(name) ?? []), stack]);
    for (const [stack, template] of Object.entries(templates)) {
      for (const parameter of Object.values<Json>(template.Parameters ?? {})) {
        if (String(parameter.Type).startsWith("AWS::SSM::Parameter::Value")) {
          add(String(parameter.Default), stack);
        }
      }
      for (const match of JSON.stringify(template).matchAll(
        /\{\{resolve:ssm:([^}]+)\}\}/g,
      )) {
        add(match[1], stack);
      }
    }
    return found;
  }
  const written = (templates: Record<string, Json>): Set<string> =>
    new Set(
      all(templates, "AWS::SSM::Parameter")
        .map((p) => p.Properties.Name)
        .filter((name): name is string => typeof name === "string"),
    );

  it.each(["China"])(
    "%s: no stack reads a parameter that no stack of the app writes",
    () => {
      const templates = china;
      const names = written(templates);
      const dangling = [...read(templates)]
        // The CDK bootstrap version belongs to the bootstrap stack.
        .filter(([name]) => !name.startsWith("/cdk-bootstrap/"))
        .filter(([name]) => !names.has(name))
        .map(([name, stacks]) => `${name} (read by ${stacks.join(", ")})`);
      expect(dangling).toEqual([]);
      expect(read(templates).size).toBeGreaterThan(20);
    },
  );
});
