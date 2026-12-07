// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The whole app, synthesized for the China partition as a new deployment would
 * be (`resource_prefix=coa3`, `env=v3`), read for three things:
 *
 *   1. every resource that holds data stays when its stack is deleted, unless
 *      the deployment is declared ephemeral (lib/utils/environment-policy.ts);
 *      deletion protection is in no template and is turned on after the deploy
 *      (scripts/cn_data_protection.py); the stacks that hold a table or a
 *      database state termination protection, so that a deploy sets it
 *      instead of undoing it;
 *   2. the environment's name is a name: a deployment called `prod` or `dev`
 *      has the same resources, deletion settings, request logging and
 *      environment variables as one called `v3`;
 *   3. the custom metrics are in the deployment's own CloudWatch namespaces
 *      (lib/utils/metric-namespace.ts).
 *
 * The list of data-bearing types is closed over the templates: a type that
 * holds data and is added later fails here until it is classified.
 */

import * as fs from "fs";
import * as path from "path";

import { DATA_STACKS } from "../lib/utils/environment-policy";
import {
  CHINA_REGION,
  computeUnits,
  resourcesOfType,
  synthApp,
  synthAppWithManifest,
  type Json,
} from "./utils/synth-app";

const NAMES = { resource_prefix: "coa3", env: "v3" };

const retainedApp = synthAppWithManifest(CHINA_REGION, NAMES);
const retained = retainedApp.templates;
const ephemeralApp = synthAppWithManifest(CHINA_REGION, {
  ...NAMES,
  data_retention: "ephemeral",
});
const ephemeral = ephemeralApp.templates;

/**
 * Resource types that hold data, and the property that is the type's deletion
 * protection (`undefined`: the service has none, the retain policy is all
 * there is).
 */
const DATA_TYPES: Record<string, string | undefined> = {
  "AWS::DynamoDB::Table": "DeletionProtectionEnabled",
  "AWS::RDS::DBInstance": "DeletionProtection",
  "AWS::Neptune::DBCluster": "DeletionProtection",
  // The cluster's storage is the data; the instance is kept with it so that a
  // retained graph is still reachable.
  "AWS::Neptune::DBInstance": undefined,
  "AWS::OpenSearchService::Domain": undefined,
  "AWS::S3::Bucket": undefined,
  // Signing keys, the CA, the database password, the first administrator's password.
  "AWS::SecretsManager::Secret": undefined,
};

/** Types that would hold data if the app had them; none may appear unclassified. */
const OTHER_STATEFUL_TYPES = [
  "AWS::RDS::DBCluster",
  "AWS::EFS::FileSystem",
  "AWS::EC2::Volume",
  "AWS::KMS::Key",
  "AWS::ECR::Repository",
  "AWS::DocDB::DBCluster",
  "AWS::ElastiCache::ReplicationGroup",
  "AWS::Kinesis::Stream",
  "AWS::Backup::BackupVault",
  "AWS::OpenSearchServerless::Collection",
  "AWS::BedrockAgentCore::Memory",
];

interface DataResource {
  readonly stack: string;
  readonly id: string;
  readonly type: string;
  readonly resource: Json;
}

function dataResources(templates: Record<string, Json>): DataResource[] {
  const found: DataResource[] = [];
  for (const [stack, template] of Object.entries(templates)) {
    for (const [id, resource] of Object.entries<Json>(
      template.Resources ?? {},
    )) {
      if (resource.Type in DATA_TYPES) {
        found.push({ stack, id, type: resource.Type, resource });
      }
    }
  }
  return found;
}

const label = (r: DataResource) => `${r.stack}/${r.id} (${r.type})`;

/** `DeletionPolicy` of a resource the deployment keeps. */
const RETAINED = "RetainExceptOnCreate";

describe("a new deployment (coa3, v3) in the China partition", () => {
  it("has the 16 stacks, all named after the prefix and the environment", () => {
    const names = Object.keys(retained).sort();
    expect(names).toHaveLength(16);
    for (const name of names) {
      expect(name).toMatch(/^coa3-v3-/);
    }
  });

  it("has no stateful type this test does not classify", () => {
    for (const type of OTHER_STATEFUL_TYPES) {
      const found = Object.entries(retained).flatMap(([stack, template]) =>
        resourcesOfType(template, type).map(() => `${stack}: ${type}`),
      );
      expect(found).toEqual([]);
    }
  });
});

describe("data retention: the default", () => {
  const resources = dataResources(retained);

  it("covers the tables, buckets, graph, search domain, identity database and secrets", () => {
    const count = (type: string) =>
      resources.filter((r) => r.type === type).length;
    expect(count("AWS::DynamoDB::Table")).toBe(11);
    expect(count("AWS::S3::Bucket")).toBe(9);
    expect(count("AWS::Neptune::DBCluster")).toBe(1);
    expect(count("AWS::Neptune::DBInstance")).toBe(1);
    expect(count("AWS::OpenSearchService::Domain")).toBe(1);
    expect(count("AWS::RDS::DBInstance")).toBe(1);
    // The identity database's password, the bootstrap admin, the first
    // administrator's password, the entry's CA, its server certificate, and
    // the certificate the entry's CA issues for the Launchpad console.
    expect(count("AWS::SecretsManager::Secret")).toBe(6);
  });

  // RetainExceptOnCreate: kept on stack deletion; deleted only by the rollback
  // of the very operation that created it, when it is still empty.
  it("retains every one of them when its stack is deleted or the resource is replaced", () => {
    const notRetained = resources
      .filter(
        (r) =>
          r.resource.DeletionPolicy !== RETAINED ||
          r.resource.UpdateReplacePolicy !== "Retain",
      )
      .map(label);
    expect(notRetained).toEqual([]);
  });

  // A protected table or database cannot be deleted by anyone, the rollback
  // of a failed first creation included: the stack would stop in
  // ROLLBACK_FAILED. So no template states it; scripts/cn_data_protection.py
  // turns it on once the stacks exist and reads it back.
  it("states deletion protection in no template: the step after the deploy turns it on", () => {
    const stated = resources
      .filter((r) => {
        const property = DATA_TYPES[r.type];
        return (
          property !== undefined && property in (r.resource.Properties ?? {})
        );
      })
      .map(label);
    expect(stated).toEqual([]);
  });

  it("that step looks at exactly the stacks that hold a table or a database", () => {
    const script = fs.readFileSync(
      path.resolve(__dirname, "../../scripts/cn_data_protection.py"),
      "utf8",
    );
    const listed = (name: string): string[] =>
      [
        ...(
          new RegExp(`^${name} = \\(([^)]*)\\)`, "m").exec(script)?.[1] ?? ""
        ).matchAll(/"([a-z-]+)"/g),
      ].map((match) => match[1]);
    const protectedTypes = Object.keys(DATA_TYPES).filter(
      (type) => DATA_TYPES[type] !== undefined,
    );
    const holding = [
      ...new Set(
        resources
          .filter((r) => protectedTypes.includes(r.type))
          .map((r) => r.stack.replace("coa3-v3-", "")),
      ),
    ].sort();
    // `mcp` holds a table only with a service identity configured.
    expect(
      listed("DATA_STACKS")
        .filter((s) => s !== "mcp")
        .sort(),
    ).toEqual(holding);
    expect(listed("DATA_STACKS")).toContain("mcp");
    // Phase 1 deploys the network, eni-warm and identity stacks: one database.
    expect(listed("PHASE_1_STACKS")).toEqual(["identity"]);
    // And the three kinds it protects are the three that have the property.
    for (const type of protectedTypes) {
      expect(script).toContain(`"${type}"`);
    }
  });

  // The CDK CLI sets a stack's termination protection to what its definition
  // says on every deploy, and a definition that says nothing means "off": left
  // unstated, a redeploy turns off the protection an operator had turned on.
  it("protects the stacks that hold a table or a database against deletion, and only those", () => {
    const protectedTypes = Object.keys(DATA_TYPES).filter(
      (type) => DATA_TYPES[type] !== undefined,
    );
    const holding = [
      ...new Set(
        resources
          .filter((r) => protectedTypes.includes(r.type))
          .map((r) => r.stack),
      ),
    ].sort();
    const stated = Object.entries(retainedApp.terminationProtection)
      .filter(([, on]) => on)
      .map(([stack]) => stack)
      .sort();
    expect(stated).toEqual(holding);
    expect(stated).toEqual(DATA_STACKS.map((name) => `coa3-v3-${name}`).sort());
    expect(stated).toHaveLength(8);
  });

  // It is a property of the stack, not of its template: stating it adds no
  // resource, property or metadata, so it updates nothing a stack contains.
  it("states termination protection outside the templates", () => {
    for (const [stack, template] of Object.entries(retained)) {
      expect({
        stack,
        mentions: /terminationprotection/i.test(JSON.stringify(template)),
      }).toEqual({ stack, mentions: false });
    }
  });

  it("names the identity provider's database after the deployment", () => {
    const [database] = resourcesOfType(
      retained["coa3-v3-identity"],
      "AWS::RDS::DBInstance",
    );
    expect(database.Properties.DBInstanceIdentifier).toBe("coa3-v3-idp");
  });

  it("empties no bucket on stack deletion", () => {
    for (const [stack, template] of Object.entries(retained)) {
      expect({
        stack,
        autoDelete: resourcesOfType(template, "Custom::S3AutoDeleteObjects")
          .length,
      }).toEqual({ stack, autoDelete: 0 });
    }
  });

  it("keeps the identity database's automated backups if the instance is ever deleted", () => {
    const [database] = resourcesOfType(
      retained["coa3-v3-identity"],
      "AWS::RDS::DBInstance",
    );
    expect(database.Properties.DeleteAutomatedBackups).toBe(false);
    expect(database.Properties.BackupRetentionPeriod).toBe(7);
  });

  it("keeps the subnet groups the retained databases are in", () => {
    const [neptuneSubnets] = resourcesOfType(
      retained["coa3-v3-storage"],
      "AWS::Neptune::DBSubnetGroup",
    );
    expect(neptuneSubnets.DeletionPolicy).toBe(RETAINED);
    const [idpSubnets] = resourcesOfType(
      retained["coa3-v3-identity"],
      "AWS::RDS::DBSubnetGroup",
    );
    expect(idpSubnets.DeletionPolicy).toBe(RETAINED);
  });

  it("has point-in-time recovery on every table", () => {
    const without = resources
      .filter((r) => r.type === "AWS::DynamoDB::Table")
      .filter(
        (r) =>
          r.resource.Properties.PointInTimeRecoverySpecification
            ?.PointInTimeRecoveryEnabled !== true,
      )
      .map(label);
    expect(without).toEqual([]);
  });
});

describe("data retention: a deployment declared ephemeral", () => {
  const resources = dataResources(ephemeral);

  it("has the same data resources", () => {
    expect(resources.map(label).sort()).toEqual(
      dataResources(retained).map(label).sort(),
    );
  });

  it("deletes every one of them with its stack", () => {
    const kept = resources
      .filter((r) => r.resource.DeletionPolicy !== "Delete")
      .map(label);
    expect(kept).toEqual([]);
  });

  // Stated, as off: redeploying a kept deployment as ephemeral turns the
  // protection off again, which is how such a deployment is removed for good.
  it("states deletion protection as off wherever the service has it", () => {
    const notOff = resources
      .filter((r) => {
        const property = DATA_TYPES[r.type];
        return (
          property !== undefined && r.resource.Properties?.[property] !== false
        );
      })
      .map(label);
    expect(notOff).toEqual([]);
  });

  // Such a deployment has to be removable as it is. Stated as off, not left
  // out, which reads the same to the CLI: redeploying a kept deployment as
  // ephemeral turns the stacks' protection off, which is how one is removed.
  it("protects no stack against deletion", () => {
    expect(Object.keys(ephemeralApp.terminationProtection)).toHaveLength(16);
    expect(
      Object.entries(ephemeralApp.terminationProtection)
        .filter(([, on]) => on)
        .map(([stack]) => stack),
    ).toEqual([]);
  });

  it("empties each of the nine buckets on stack deletion", () => {
    const autoDelete = Object.values(ephemeral).flatMap((template) =>
      resourcesOfType(template, "Custom::S3AutoDeleteObjects"),
    );
    expect(autoDelete).toHaveLength(9);
  });

  // The entry's address is not among them: the addresses stack allocates it
  // before anything else (platform/addresses) and no stack here holds it.
  it("allocates no Elastic IP for the entry", () => {
    expect(
      resourcesOfType(ephemeral["coa3-v3-identity"], "AWS::EC2::EIP"),
    ).toEqual([]);
  });
});

// ── the environment's name is a name ───────────────────────────────────────

/**
 * What a deployment is, with its names taken out: per stack, how many
 * resources of each type it has and how each is treated on deletion and
 * replacement. Logical ids are left out on purpose: some carry a hash of the
 * stack's name.
 */
function shape(templates: Record<string, Json>, env: string): string[] {
  const lines: string[] = [];
  for (const [stack, template] of Object.entries(templates)) {
    const name = stack.replace(`coa3-${env}-`, "");
    const counts: Record<string, number> = {};
    for (const resource of Object.values<Json>(template.Resources ?? {})) {
      const protection = DATA_TYPES[resource.Type];
      const key = [
        resource.Type,
        resource.DeletionPolicy ?? "-",
        resource.UpdateReplacePolicy ?? "-",
        protection ? String(resource.Properties?.[protection]) : "-",
      ].join(" ");
      counts[key] = (counts[key] ?? 0) + 1;
    }
    for (const [key, count] of Object.entries(counts)) {
      lines.push(`${name}: ${count} x ${key}`);
    }
  }
  return lines.sort();
}

/** The environment variables of every function, container and runtime, with the names taken out of the values. */
function environments(templates: Record<string, Json>, env: string): string[] {
  const unnamed = (value: unknown) =>
    JSON.stringify(value)
      .split(`coa3-${env}`)
      .join("coa3-ENV")
      .split(`coa3_${env}`)
      .join("coa3_ENV")
      .split(`/coa3/${env}/`)
      .join("/coa3/ENV/")
      // A logical id that starts with the stack's name, and CDK's hash of a
      // construct path that contains it.
      .split(`coa3${env}`)
      .join("coa3ENV")
      .replace(/[0-9A-F]{8}/g, "HASH");
  return computeUnits(templates)
    .map((unit) => {
      const variables = Object.entries(unit.env)
        // ENVIRONMENT is the name itself.
        .filter(([name]) => name !== "ENVIRONMENT")
        .map(([name, value]) => `${name}=${unnamed(value)}`)
        .sort();
      return `${unit.stack.replace(`coa3-${env}-`, "")} ${unit.kind}: ${variables.join(" ")}`;
    })
    .sort();
}

// A name that decided anything would show here: `prod` demanding guardrails,
// which the partition lacks, or `dev` logging every request and response body
// of the REST API.
describe.each(["prod", "dev"])("an environment called %s", (env: string) => {
  const other = synthApp(CHINA_REGION, { resource_prefix: "coa3", env });

  it("synthesizes: no name is refused", () => {
    const names = Object.keys(other).sort();
    expect(names).toHaveLength(16);
    for (const name of names) {
      expect(name.startsWith(`coa3-${env}-`)).toBe(true);
    }
  });

  it("has the same resources, kept and protected the same way, as one called v3", () => {
    expect(shape(other, env)).toEqual(shape(retained, "v3"));
  });

  it("gives its functions, containers and runtimes the same environment as one called v3", () => {
    expect(environments(other, env)).toEqual(environments(retained, "v3"));
  });

  it("logs no request or response bodies of the REST API", () => {
    const settings = Object.values(other).flatMap((template) =>
      resourcesOfType(template, "AWS::ApiGateway::Stage").flatMap(
        (stage) => stage.Properties.MethodSettings ?? [],
      ),
    );
    expect(settings.length).toBeGreaterThan(0);
    expect(settings.map((s: Json) => s.DataTraceEnabled)).toEqual(
      settings.map(() => false),
    );
  });

  it("gives the serve runtime the environment's own name, as one called v3 gets", () => {
    const [serve] = computeUnits(other).filter(
      (u) => u.kind === "runtime" && u.stack === `coa3-${env}-serve`,
    );
    expect(serve.env.ENVIRONMENT).toBe(env);
  });

  it("tells every unit the environment's own name, never a default one", () => {
    const told = computeUnits(other).filter((u) => "ENVIRONMENT" in u.env);
    // The serve runtime and the MCP stack's runtimes.
    expect(told.length).toBeGreaterThanOrEqual(2);
    expect(
      told
        .filter((u) => u.env.ENVIRONMENT !== env)
        .map((u) => `${u.stack}/${u.id}`),
    ).toEqual([]);
  });
});

// ── explicit settings ──────────────────────────────────────────────────────

describe("api_data_trace", () => {
  const stages = (templates: Record<string, Json>) =>
    Object.values(templates).flatMap((template) =>
      resourcesOfType(template, "AWS::ApiGateway::Stage"),
    );

  it("is off unless asked for", () => {
    const settings = stages(retained).flatMap(
      (stage) => stage.Properties.MethodSettings ?? [],
    );
    expect(settings.length).toBeGreaterThan(0);
    expect(settings.map((s: Json) => s.DataTraceEnabled)).toEqual(
      settings.map(() => false),
    );
  });
});

// ── metric namespaces ──────────────────────────────────────────────────────

describe("custom metric namespaces", () => {
  const text = (templates: Record<string, Json>) =>
    Object.entries(templates).map(
      ([stack, template]) => [stack, JSON.stringify(template)] as const,
    );

  it("no template names a fixed COA/ namespace", () => {
    for (const [stack, body] of text(retained)) {
      expect({
        stack,
        fixed: body.match(/COA\/(Ontology|Sources|Guardrails|VKG)/g) ?? [],
      }).toEqual({ stack, fixed: [] });
    }
  });

  it("the alarms, metric filters, dashboards and IAM conditions use the deployment's own", () => {
    const all = text(retained)
      .map(([, body]) => body)
      .join("\n");
    for (const namespace of [
      "coa3-v3/Ontology",
      "coa3-v3/Sources",
      "coa3-v3/VKG",
    ]) {
      expect(all).toContain(namespace);
    }
  });

  it("every custom-metric alarm and metric filter is in a namespace of this deployment", () => {
    const foreign: string[] = [];
    for (const [stack, template] of Object.entries(retained)) {
      for (const alarm of resourcesOfType(template, "AWS::CloudWatch::Alarm")) {
        const namespaces: string[] = [
          alarm.Properties.Namespace,
          ...(alarm.Properties.Metrics ?? []).map(
            (m: Json) => m.MetricStat?.Metric?.Namespace,
          ),
        ].filter((n): n is string => typeof n === "string");
        for (const namespace of namespaces) {
          if (
            !namespace.startsWith("AWS/") &&
            !namespace.startsWith("coa3-v3")
          ) {
            foreign.push(`${stack}: alarm in ${namespace}`);
          }
        }
      }
      for (const filter of resourcesOfType(
        template,
        "AWS::Logs::MetricFilter",
      )) {
        for (const t of filter.Properties.MetricTransformations ?? []) {
          if (!String(t.MetricNamespace).startsWith("coa3-v3")) {
            foreign.push(`${stack}: metric filter in ${t.MetricNamespace}`);
          }
        }
      }
    }
    expect(foreign).toEqual([]);
  });

  it("every cloudwatch:namespace condition names a namespace of this deployment", () => {
    const conditions: string[] = [];
    JSON.stringify(retained, (key, value) => {
      if (key === "cloudwatch:namespace") {
        conditions.push(...(Array.isArray(value) ? value : [value]));
      }
      return value;
    });
    expect(conditions.length).toBeGreaterThan(0);
    // `bedrock-agentcore` is the service's own namespace for a runtime's
    // metrics, not one of ours.
    expect(
      conditions.filter(
        (n) => !n.startsWith("coa3-v3/") && n !== "bedrock-agentcore",
      ),
    ).toEqual([]);
    expect(conditions.filter((n) => n.startsWith("coa3-v3/")).sort()).toEqual([
      "coa3-v3/Ontology",
      "coa3-v3/VKG",
    ]);
  });

  it("every Lambda function and container is told the prefix", () => {
    // Every unit that runs the platform's code: the ones the brand aspect
    // reaches (bin/app.ts). CDK's own log-retention functions are not among them.
    const units = computeUnits(retained).filter(
      (u) => u.kind !== "runtime" && "GRAPH_BASE_URI" in u.env,
    );
    expect(units.length).toBeGreaterThan(40);
    const without = units
      .filter((u) => u.env.COA_METRIC_NAMESPACE_PREFIX !== "coa3-v3")
      .map((u) => `${u.stack}/${u.id}`);
    expect(without).toEqual([]);
    // And no other unit carries code that publishes: only CDK's helpers are left.
    const others = computeUnits(retained)
      .filter((u) => u.kind !== "runtime" && !("GRAPH_BASE_URI" in u.env))
      .map((u) => u.id.replace(/[0-9a-fA-F]{8,}.*$/, ""));
    expect([...new Set(others)]).toEqual(["LogRetention"]);
  });

  it("the serve runtime, which publishes embedding and authorization metrics, is told it too", () => {
    const [serve] = computeUnits(retained).filter(
      (u) => u.kind === "runtime" && u.stack === "coa3-v3-serve",
    );
    expect(serve.env.COA_METRIC_NAMESPACE_PREFIX).toBe("coa3-v3");
  });
});
