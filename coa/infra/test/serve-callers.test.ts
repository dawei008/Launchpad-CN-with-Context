// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The callers of the serve runtime (lib/utils/serve-callers.ts): the roles the
 * stacks record are the roles the stacks let invoke it - no more, no fewer.
 *
 * The serve runtime's resource policy (scripts/cn_serve_runtime_policy.py)
 * admits the recorded roles and denies everybody else. A role that is granted
 * the invocation and not recorded would have its every data query refused once
 * the policy is on; a recorded role without the grant would be admitted for
 * nothing. Both are found here, in the synthesized templates.
 */

import {
  CHINA_REGION,
  actionsOf,
  resourcesOfType,
  synthAppByImageBuild,
  type Json,
} from "./utils/synth-app";

const IDENTITY = {
  name: "launchpad",
  principal: "6f1c2a4e-0000-4000-8000-00000000abcd",
  callerRoleArn:
    "arn:aws-cn:iam::123456789012:role/launchpad-gateway-role-cn-northwest-1",
};
const SERVE_RUNTIME_PARAMETER = "/coa/serve/runtime-arn";
const CALLERS = "/coa/dev/serve/callers/";
const INVOKES = /^(\*|bedrock-agentcore:(\*|InvokeAgentRuntime.*))$/;

interface Grant {
  stack: string;
  id: string;
  /** The roles the statement is attached to, as the template names them. */
  roles: Json[];
  statement: Json;
}

/** Every Allow statement of the app that lets a role invoke a runtime. */
function invokeGrants(templates: Record<string, Json>): Grant[] {
  const found: Grant[] = [];
  for (const [stack, template] of Object.entries(templates)) {
    for (const [id, resource] of Object.entries<Json>(
      template.Resources ?? {},
    )) {
      const properties: Json = resource.Properties ?? {};
      const documents: { roles: Json[]; document: Json }[] = [];
      if (
        resource.Type === "AWS::IAM::Policy" ||
        resource.Type === "AWS::IAM::ManagedPolicy"
      ) {
        documents.push({
          roles: properties.Roles ?? [],
          document: properties.PolicyDocument ?? {},
        });
      } else if (resource.Type === "AWS::IAM::Role") {
        for (const inline of properties.Policies ?? []) {
          documents.push({
            roles: [{ Ref: id }],
            document: inline.PolicyDocument ?? {},
          });
        }
      }
      for (const { roles, document } of documents) {
        for (const statement of document.Statement ?? []) {
          if (
            statement.Effect === "Allow" &&
            actionsOf(statement).some((action) => INVOKES.test(action))
          ) {
            found.push({ stack, id, roles, statement });
          }
        }
      }
    }
  }
  return found;
}

/**
 * What a statement's resources name: `serve` (the serve runtime: its own
 * attribute in the serve stack, or the parameter the other stacks read its ARN
 * from), `other` (another runtime of the app, by its attribute), or `wide` -
 * anything else, which may cover the serve runtime and must be looked at.
 */
function reach(grant: Grant, templates: Record<string, Json>): string {
  const template = templates[grant.stack];
  const resources: unknown[] = Array.isArray(grant.statement.Resource)
    ? grant.statement.Resource
    : [grant.statement.Resource];
  const kinds = resources.map((resource) => {
    const text = JSON.stringify(resource);
    const attribute = /"Fn::GetAtt":\["(\w+)","AgentRuntimeArn"\]/.exec(text);
    if (attribute) {
      const runtime = template.Resources[attribute[1]];
      return runtime?.Properties?.AgentRuntimeName === "coa_dev_context_manager"
        ? "serve"
        : "other";
    }
    const reference = /"Ref":"(\w+)"/.exec(text);
    if (
      reference &&
      template.Parameters?.[reference[1]]?.Default === SERVE_RUNTIME_PARAMETER
    ) {
      return "serve";
    }
    return "wide";
  });
  return [...new Set(kinds)].sort().join("+");
}

/** The logical id of a role as a statement names it: its own stack's, or an imported one's. */
function roleId(role: Json): string {
  if (typeof role.Ref === "string") return role.Ref;
  const imported = /:ExportsOutputRef(\w+?)[0-9A-F]{8}$/.exec(
    String(role["Fn::ImportValue"]),
  );
  if (!imported) throw new Error(`a role named ${JSON.stringify(role)}`);
  return imported[1];
}

describe("the callers of the serve runtime", () => {
  let templates: Record<string, Json>;
  let recorded: Record<string, { stack: string; value: string }>;

  beforeAll(() => {
    templates = synthAppByImageBuild(CHINA_REGION, {
      mcp_service_identities: JSON.stringify([IDENTITY]),
    });
    recorded = {};
    for (const [stack, template] of Object.entries(templates)) {
      for (const parameter of resourcesOfType(
        template,
        "AWS::SSM::Parameter",
      )) {
        const name = String(parameter.Properties.Name);
        if (name.startsWith(CALLERS)) {
          recorded[name.slice(CALLERS.length)] = {
            stack,
            value: JSON.stringify(parameter.Properties.Value),
          };
        }
      }
    }
  }, 1_200_000);

  it("are recorded in four groups, each by the stack that grants the invocation", () => {
    expect(
      Object.fromEntries(
        Object.entries(recorded).map(([group, { stack }]) => [group, stack]),
      ),
    ).toEqual({
      entry: "coa-dev-serve",
      "data-layer": "coa-dev-data-layer",
      mcp: "coa-dev-mcp",
      "mcp-service": "coa-dev-mcp",
    });
    for (const { value } of Object.values(recorded)) {
      // role ARNs and nothing else: an attribute of a role, or the entry's
      expect(value).toMatch(/Arn|:role\//);
      expect(value).not.toContain("*");
    }
  });

  it("no statement of the app lets a role invoke runtimes it does not name", () => {
    const wide = invokeGrants(templates)
      .filter((grant) => reach(grant, templates).includes("wide"))
      .map((grant) => `${grant.stack}/${grant.id}`);
    // A statement on `*`, on `runtime/*` or on a name pattern covers the serve
    // runtime: record its role as a caller, or name the runtime it is for.
    expect(wide).toEqual([]);
  });

  it("every role that may invoke the serve runtime is recorded, in its own stack's group", () => {
    const grants = invokeGrants(templates).filter(
      (grant) => reach(grant, templates) === "serve",
    );
    const granted = grants.flatMap((grant) =>
      grant.roles.map((role) => `${grant.stack} ${roleId(role)}`),
    );
    expect(granted.sort()).toHaveLength(4);
    for (const grant of grants) {
      const values = Object.values(recorded)
        .filter(({ stack }) => stack === grant.stack)
        .map(({ value }) => value)
        .join(" ");
      for (const role of grant.roles) {
        expect(`${grant.stack}: ${values}`).toContain(roleId(role));
      }
    }
  });

  it("and nothing is recorded that has no grant: one role per group here", () => {
    const granted = new Set(
      invokeGrants(templates)
        .filter((grant) => reach(grant, templates) === "serve")
        .flatMap((grant) => grant.roles.map(roleId)),
    );
    const named = (value: string): string[] =>
      [...value.matchAll(/"Fn::GetAtt":\["(\w+)","Arn"\]/g)].map((m) => m[1]);
    const inMcp = [...granted].filter(
      (id) => id in templates["coa-dev-mcp"].Resources,
    );
    expect(inMcp).toHaveLength(2);
    expect(
      [
        ...named(recorded.mcp.value),
        ...named(recorded["mcp-service"].value),
      ].sort(),
    ).toEqual(inMcp.sort());
    // the MCP runtime's own role in `mcp`, the service runtime's in `mcp-service`
    expect(named(recorded.mcp.value)).toHaveLength(1);
    expect(named(recorded["mcp-service"].value)).toHaveLength(1);
    expect(named(recorded.mcp.value)).not.toEqual(
      named(recorded["mcp-service"].value),
    );
    expect(named(recorded["data-layer"].value)).toEqual(
      [...granted].filter(
        (id) => id in templates["coa-dev-data-layer"].Resources,
      ),
    );
    expect(named(recorded["data-layer"].value)).toHaveLength(1);
  });

  it("the statements grant the plain invocation of the serve runtime and its endpoints only", () => {
    for (const grant of invokeGrants(templates).filter(
      (g) => reach(g, templates) === "serve",
    )) {
      for (const action of actionsOf(grant.statement)) {
        expect(action).toMatch(
          /^bedrock-agentcore:InvokeAgentRuntime(ForUser)?$/,
        );
      }
    }
  });

  it("without a service identity there is no fourth group, and the other three are word for word the same", () => {
    const plain = synthAppByImageBuild(CHINA_REGION, {});
    const callers = (all: Record<string, Json>): Record<string, string> =>
      Object.fromEntries(
        Object.values(all)
          .flatMap((template) =>
            resourcesOfType(template, "AWS::SSM::Parameter"),
          )
          .filter((p) => String(p.Properties.Name).startsWith(CALLERS))
          .map((p) => [
            String(p.Properties.Name).slice(CALLERS.length),
            JSON.stringify(p.Properties.Value),
          ]),
      );
    const without = callers(plain);
    expect(Object.keys(without).sort()).toEqual(["data-layer", "entry", "mcp"]);
    const { "mcp-service": _service, ...rest } = callers(templates);
    expect(without).toEqual(rest);
  }, 1_200_000);
});
