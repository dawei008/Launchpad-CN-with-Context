// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The console's "open to agents": the function behind
 * `/namespaces/{namespaceId}/agent-access`, what its role may do, who else may
 * write the control item it writes, and when the route has a backend at all.
 *
 * Whole-app synthesis, three configurations: no service identity, one, two.
 */

import {
  CHINA_REGION,
  flat,
  policyStatements,
  resourcesOfType,
  synthAppByImageBuild,
  type Json,
} from "./utils/synth-app";
import {
  AGENT_ACCESS_API_PATH,
  AGENT_ACCESS_WRITABLE_ATTRIBUTES,
} from "../lib/stacks/services/mcp-stack";

const PRINCIPAL = "6f1c2a4e-0000-4000-8000-00000000abcd";
const OTHER_PRINCIPAL = "7a2d3b5f-0000-4000-8000-00000000dcba";
const CALLER =
  "arn:aws-cn:iam::123456789012:role/launchpad-gateway-role-cn-northwest-1";
const ONE = JSON.stringify([
  { name: "launchpad", principal: PRINCIPAL, callerRoleArn: CALLER },
]);
const TWO = JSON.stringify([
  { name: "launchpad", principal: PRINCIPAL, callerRoleArn: CALLER },
  { name: "second", principal: OTHER_PRINCIPAL, callerRoleArn: CALLER },
]);
const FUNCTION_NAME = "coa-dev-agent-access-api";
// The table whose control item holds the open set: its name, and what its logical id contains.
const CONTROL_TABLE = "coa-dev-mcp-service-calls";
const CONTROL_TABLE_ID = /ServiceCalls/;

/** IAM's own match: `*` is any run of characters, `?` is one. Action names are not case-sensitive. */
function iamMatch(pattern: string, value: string, fold = false): boolean {
  const source = pattern
    .replace(/[.+^${}()|[\]\\]/g, "\\$&")
    .replace(/\*/g, ".*")
    .replace(/\?/g, ".");
  return new RegExp(`^${source}$`, fold ? "i" : "").test(value);
}

/** The actions that write an item of a table. A statement is judged by whether it allows one of them. */
const ITEM_WRITES = [
  "PutItem",
  "UpdateItem",
  "DeleteItem",
  "BatchWriteItem",
  "TransactWriteItems",
  "PartiQLInsert",
  "PartiQLUpdate",
  "PartiQLDelete",
].map((name) => `dynamodb:${name}`);

type Statement = Record<string, unknown>;
const listed = (value: unknown): string[] =>
  [value].flat().map((entry) => String(entry));

/** Whether an Allow statement lets its principal write an item: by name, by a wildcard, or by `NotAction`. */
function allowsAnItemWrite(statement: Statement): boolean {
  if (statement.NotAction !== undefined) {
    const excepted = listed(statement.NotAction);
    return ITEM_WRITES.some(
      (write) => !excepted.some((pattern) => iamMatch(pattern, write, true)),
    );
  }
  return listed(statement.Action).some((pattern) =>
    ITEM_WRITES.some((write) => iamMatch(pattern, write, true)),
  );
}

/**
 * A resource of a synthesized template as the pattern IAM would be given: pseudo
 * parameters become `*`, a reference to the control table becomes its ARN, and any
 * other reference becomes a token that matches nothing.
 */
function asPattern(node: unknown): string {
  if (typeof node === "string") {
    return node
      .replace(/\$\{AWS::[A-Za-z]+\}/g, "*")
      .replace(/\$\{([^}]+)\}/g, (_, name: string) =>
        CONTROL_TABLE_ID.test(name)
          ? `arn:*:dynamodb:*:*:table/${CONTROL_TABLE}`
          : `{${name}}`,
      );
  }
  if (node === null || typeof node !== "object") return String(node);
  const [[key, value]] = Object.entries(node as Record<string, unknown>);
  if (key === "Fn::Join") {
    const [separator, parts] = value as [string, unknown[]];
    return parts.map(asPattern).join(separator);
  }
  if (key === "Fn::Sub") {
    return asPattern(Array.isArray(value) ? value[0] : value);
  }
  if (key === "Ref" && String(value).startsWith("AWS::")) return "*";
  return CONTROL_TABLE_ID.test(JSON.stringify(value))
    ? `arn:*:dynamodb:*:*:table/${CONTROL_TABLE}`
    : `{${key}}`;
}

/** Whether a statement's resources include the control table: named, referenced, or covered by a wildcard. */
function coversTheControlTable(statement: Statement): boolean {
  const covers = (entry: unknown): boolean => {
    const pattern = asPattern(entry);
    if (pattern === "*") return true;
    const fields = pattern.split(":");
    if (fields[0] !== "arn" || fields.length < 6) {
      return /ServiceCalls|mcp-service-calls/.test(JSON.stringify(entry));
    }
    return (
      iamMatch(fields[2], "dynamodb") &&
      iamMatch(fields.slice(5).join(":"), `table/${CONTROL_TABLE}`)
    );
  };
  if (statement.NotResource !== undefined) {
    return ![statement.NotResource].flat().some(covers);
  }
  return [statement.Resource].flat().some(covers);
}
const MCP = "coa-dev-mcp";
const API = "coa-dev-api";

describe("the agent-access function and its route", () => {
  let none: Record<string, Json>;
  let one: Record<string, Json>;
  let two: Record<string, Json>;

  beforeAll(() => {
    none = synthAppByImageBuild(CHINA_REGION);
    one = synthAppByImageBuild(CHINA_REGION, { mcp_service_identities: ONE });
    two = synthAppByImageBuild(CHINA_REGION, { mcp_service_identities: TWO });
  }, 1_800_000);

  const functionsNamed = (templates: Record<string, Json>): [string, Json][] =>
    Object.values(templates).flatMap((template) =>
      Object.entries<Json>(template.Resources ?? {}).filter(
        ([, r]) =>
          r.Type === "AWS::Lambda::Function" &&
          r.Properties.FunctionName === FUNCTION_NAME,
      ),
    );

  const theFunction = (): [string, Json] => {
    const found = Object.entries<Json>(one[MCP].Resources).filter(
      ([, r]) =>
        r.Type === "AWS::Lambda::Function" &&
        r.Properties.FunctionName === FUNCTION_NAME,
    );
    expect(found).toHaveLength(1);
    return found[0];
  };

  const roleStatements = (): Json[] => {
    const [, fn] = theFunction();
    const roleId = fn.Properties.Role["Fn::GetAtt"][0];
    return policyStatements({ [MCP]: one[MCP] })
      .filter((s) => s.roles.includes(roleId))
      .map((s) => s.statement);
  };

  /** The route's three methods in the API body: where each one's integration points. */
  const routeIntegrations = (templates: Record<string, Json>): string[] => {
    const [api] = resourcesOfType(templates[API], "AWS::ApiGateway::RestApi");
    const item = api.Properties.Body.paths[AGENT_ACCESS_API_PATH];
    return ["get", "put", "delete"].map((method) =>
      JSON.stringify(item[method]["x-amazon-apigateway-integration"].uri),
    );
  };

  describe("with exactly one service identity", () => {
    it("is one function, in the mcp stack, behind the API-authentication wrapper with direct invocation denied", () => {
      expect(functionsNamed(one)).toHaveLength(1);
      const [, fn] = theFunction();
      expect(fn.Properties.Handler).toBe("coa_common.api_auth_wrapper.handler");
      const env = fn.Properties.Environment.Variables;
      expect(env.COA_API_AUTH_MODE).toBe("entry-iam");
      expect(env.COA_API_AUTH_DIRECT_INVOKE).toBe("deny");
      expect(env.COA_API_AUTH_TARGET_HANDLER).toBe(
        "coa_control_plane.agent_access.handler.handler",
      );
      expect(env.COA_API_AUTH_ENTRY_ROLE_ARN).toBeDefined();
      expect(env.AGENT_ACCESS_PRINCIPAL).toBe(PRINCIPAL);
      expect(env.AGENT_ACCESS_IDENTITY).toBe("launchpad");
      expect(JSON.stringify(env.AGENT_ACCESS_TABLE)).toContain("ServiceCalls");
    });

    it("its role reads its own control partition and updates six attributes of it, nothing else on that table", () => {
      const table = roleStatements().filter((s) =>
        flat(s.Resource).includes("ServiceCalls"),
      );
      expect(table).toHaveLength(2);
      const read = table.find((s) => s.Action === "dynamodb:GetItem")!;
      const update = table.find((s) => s.Action === "dynamodb:UpdateItem")!;
      expect(read.Effect).toBe("Allow");
      expect(read.Condition).toEqual({
        "ForAllValues:StringEquals": {
          "dynamodb:LeadingKeys": [`SERVICE#${PRINCIPAL}`],
        },
      });
      expect(update.Effect).toBe("Allow");
      expect(update.Condition).toEqual({
        "ForAllValues:StringEquals": {
          "dynamodb:LeadingKeys": [`SERVICE#${PRINCIPAL}`],
          "dynamodb:Attributes": [
            "pk",
            "sk",
            "namespaces",
            "namespacesSetAt",
            "namespacesSetBy",
            "namespaceOpenings",
          ],
        },
        StringEqualsIfExists: { "dynamodb:ReturnValues": ["NONE"] },
      });
      expect([...AGENT_ACCESS_WRITABLE_ATTRIBUTES]).toEqual(
        update.Condition["ForAllValues:StringEquals"]["dynamodb:Attributes"],
      );
      // Not the switch, not the verification, not a limit, not a counter.
      for (const forbidden of [
        "enabled",
        "verifiedRuntimeArn",
        "verifiedAt",
        "callsPerMinute",
        "callsPerDay",
        "calls",
        "expiresAt",
      ]) {
        expect(AGENT_ACCESS_WRITABLE_ATTRIBUTES).not.toContain(forbidden);
      }
    });

    it("beyond that table its role may read one namespace record at a time, and nothing else of DynamoDB", () => {
      const dynamo = roleStatements().filter((s) =>
        [s.Action].flat().some((a) => String(a).startsWith("dynamodb:")),
      );
      expect(dynamo).toHaveLength(3);
      const namespaces = dynamo.filter(
        (s) => !flat(s.Resource).includes("ServiceCalls"),
      );
      expect(namespaces).toHaveLength(1);
      expect(namespaces[0].Action).toBe("dynamodb:GetItem");
      // The table the namespace stack published (resolved from its SSM parameter), by name.
      expect(JSON.stringify(namespaces[0].Resource)).toMatch(
        /:table\/","?\{"Ref":"SsmParameterValue[a-z]*namespacenamespacestablename/i,
      );
      // Nothing with a wildcard action or resource, no secret, no parameter, no function to invoke.
      for (const statement of roleStatements()) {
        for (const action of [statement.Action].flat()) {
          expect(String(action)).not.toMatch(/\*/);
          expect(String(action)).not.toMatch(
            /^(secretsmanager|ssm|lambda|iam|sts|bedrock)/,
          );
        }
      }
    });

    it("no role of any stack may write that table except the three writers, each held to its own attributes", () => {
      // Judged the way IAM would: an action or a resource written with a wildcard
      // (`dynamodb:Put*`, `dynamodb:*`, `*`, `table/coa-dev-*`) counts like the full name.
      const writes = policyStatements(one).filter(
        ({ statement }) =>
          statement.Effect === "Allow" &&
          allowsAnItemWrite(statement) &&
          coversTheControlTable(statement),
      );
      const byStack = writes.map(
        (w) =>
          `${w.stack}:${JSON.stringify(
            w.statement.Condition?.["ForAllValues:StringEquals"]?.[
              "dynamodb:Attributes"
            ] ?? "any attribute",
          )}`,
      );
      expect(byStack.sort()).toEqual(
        [
          // The identity provider's initializer: the switch, the limits, the open set.
          `coa-dev-identity:"any attribute"`,
          // The service runtime: its counters.
          `${MCP}:["pk","sk","calls","expiresAt"]`,
          // The agent-access function: the open set and its record.
          `${MCP}:["pk","sk","namespaces","namespacesSetAt","namespacesSetBy","namespaceOpenings"]`,
        ].sort(),
      );
    });

    it("nothing but API Gateway is permitted to invoke it, and API Gateway only from this API", () => {
      const [id] = theFunction();
      // No resource policy in its own stack.
      const own = resourcesOfType(one[MCP], "AWS::Lambda::Permission");
      expect(own).toHaveLength(0);
      // No identity policy anywhere names it.
      const invokers = policyStatements(one).filter(
        ({ statement }) =>
          [statement.Action]
            .flat()
            .some((a) => /^lambda:(\*|Invoke.*)$/.test(String(a))) &&
          JSON.stringify(statement.Resource).match(
            new RegExp(`${FUNCTION_NAME}|${id}|agent-access-fn-arn`),
          ),
      );
      expect(invokers).toHaveLength(0);
      // The API stack's permission for it: API Gateway, scoped to this API.
      const permissions = resourcesOfType(
        one[API],
        "AWS::Lambda::Permission",
      ).filter((p) =>
        JSON.stringify(p.Properties.FunctionName).includes(
          "mcp/agent-access-fn-arn",
        ),
      );
      expect(permissions).toHaveLength(1);
      expect(permissions[0].Properties.Principal).toBe(
        "apigateway.amazonaws.com",
      );
      expect(permissions[0].Properties.Action).toBe("lambda:InvokeFunction");
      expect(JSON.stringify(permissions[0].Properties.SourceArn)).toMatch(
        /execute-api/,
      );
    });

    it("publishes its ARN where the API stack looks for it, and the API's three methods point there", () => {
      const parameters = resourcesOfType(
        one[MCP],
        "AWS::SSM::Parameter",
      ).filter((p) =>
        String(p.Properties.Name).endsWith("/mcp/agent-access-fn-arn"),
      );
      expect(parameters).toHaveLength(1);
      for (const uri of routeIntegrations(one)) {
        expect(uri).toContain(
          `${parameters[0].Properties.Name}`.replace(/^\//, ""),
        );
      }
    });

    it("the route's methods are IAM-authenticated like every other method of the API", () => {
      const [api] = resourcesOfType(one[API], "AWS::ApiGateway::RestApi");
      const item = api.Properties.Body.paths[AGENT_ACCESS_API_PATH];
      const reference = api.Properties.Body.paths["/namespaces/{namespaceId}"];
      for (const method of ["get", "put", "delete"]) {
        expect(item[method].security).toEqual(reference.get.security);
        expect(item[method].security).toBeDefined();
      }
    });
  });

  describe("how a statement is judged to write the control table", () => {
    const table = `arn:aws-cn:dynamodb:cn-northwest-1:111122223333:table/${CONTROL_TABLE}`;

    it.each([
      "dynamodb:PutItem",
      "dynamodb:Put*",
      "dynamodb:*Item",
      "dynamodb:Update*",
      "dynamodb:BatchWrite*",
      "dynamodb:Transact*",
      "dynamodb:PartiQL*",
      "dynamodb:*",
      "DynamoDB:putitem",
      "dynamodb:P?tItem",
      "*",
    ])("the action %s writes an item", (action) => {
      expect(allowsAnItemWrite({ Action: action })).toBe(true);
      expect(allowsAnItemWrite({ Action: ["dynamodb:GetItem", action] })).toBe(
        true,
      );
    });

    it.each([
      "dynamodb:GetItem",
      "dynamodb:Get*",
      "dynamodb:Query",
      "dynamodb:Describe*",
      "dynamodb:BatchGetItem",
      "dynamodb:PartiQLSelect",
      "s3:PutObject",
      "s3:*",
    ])("the action %s does not", (action) => {
      expect(allowsAnItemWrite({ Action: action })).toBe(false);
    });

    it("NotAction allows what it does not except", () => {
      expect(allowsAnItemWrite({ NotAction: "dynamodb:GetItem" })).toBe(true);
      expect(allowsAnItemWrite({ NotAction: ["dynamodb:*"] })).toBe(false);
      expect(
        allowsAnItemWrite({ NotAction: ["dynamodb:Put*", "dynamodb:Update*"] }),
      ).toBe(true);
    });

    it.each<[string, unknown]>([
      ["its ARN", table],
      ["everything", "*"],
      ["every table", "arn:aws-cn:dynamodb:*:*:table/*"],
      ["every table of the prefix", "arn:aws-cn:dynamodb:*:*:table/coa-dev-*"],
      ["a suffix wildcard", "arn:aws-cn:dynamodb:*:*:table/*-calls"],
      ["every resource of the service", "arn:aws-cn:dynamodb:*:*:*"],
      ["every service", "arn:*:*:*:*:*"],
      [
        "a reference to the table",
        { "Fn::GetAtt": ["ServiceCalls1A2B3C", "Arn"] },
      ],
      [
        "an import of the table",
        {
          "Fn::ImportValue":
            "coa-dev-mcp:ExportsOutputFnGetAttServiceCalls1A2BArn",
        },
      ],
      [
        "a joined ARN with a wildcard",
        {
          "Fn::Join": [
            "",
            [
              "arn:",
              { Ref: "AWS::Partition" },
              ":dynamodb:",
              { Ref: "AWS::Region" },
              ":",
              { Ref: "AWS::AccountId" },
              ":table/coa-dev-mcp-*",
            ],
          ],
        },
      ],
      [
        "a substituted ARN",
        {
          "Fn::Sub":
            "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/coa-dev-mcp-service-calls",
        },
      ],
    ])("a resource that is %s covers the table", (_what, resource) => {
      expect(coversTheControlTable({ Resource: resource })).toBe(true);
      expect(
        coversTheControlTable({
          Resource: ["arn:aws-cn:s3:::bucket", resource],
        }),
      ).toBe(true);
    });

    it.each<[string, unknown]>([
      [
        "another table",
        "arn:aws-cn:dynamodb:cn-northwest-1:111122223333:table/coa-dev-namespaces",
      ],
      [
        "another table by a wildcard",
        "arn:aws-cn:dynamodb:*:*:table/coa-dev-name*",
      ],
      [
        "a reference to another table",
        { "Fn::GetAtt": ["NamespacesTable9F8E", "Arn"] },
      ],
      ["another service", "arn:aws-cn:s3:::*"],
      ["an index of the table only", `${table}/index/*`],
    ])("a resource that is %s does not", (_what, resource) => {
      expect(coversTheControlTable({ Resource: resource })).toBe(false);
    });

    it("NotResource covers what it does not name", () => {
      expect(
        coversTheControlTable({ NotResource: "arn:aws-cn:s3:::bucket" }),
      ).toBe(true);
      expect(coversTheControlTable({ NotResource: table })).toBe(false);
    });
  });

  describe("without a service identity, and with more than one", () => {
    it.each([
      ["none", () => none],
      ["two", () => two],
    ])(
      "%s: there is no such function and the route answers from the 501 stub",
      (_label, templates) => {
        expect(functionsNamed(templates())).toHaveLength(0);
        const stubs = routeIntegrations(templates());
        for (const uri of stubs) {
          expect(uri).not.toContain("agent-access-fn-arn");
        }
        // The same integration as the one path that is stubbed by design.
        const [api] = resourcesOfType(
          templates()[API],
          "AWS::ApiGateway::RestApi",
        );
        const parameters = Object.values(templates()).flatMap((template) =>
          resourcesOfType(template, "AWS::SSM::Parameter").filter((p) =>
            String(p.Properties.Name).endsWith("/mcp/agent-access-fn-arn"),
          ),
        );
        expect(parameters).toHaveLength(0);
        expect(api.Properties.Body.paths[AGENT_ACCESS_API_PATH]).toBeDefined();
      },
    );

    it("two identities: both service runtimes are there, so it is the function that is withheld, not the identities", () => {
      const runtimes = resourcesOfType(
        two[MCP],
        "AWS::BedrockAgentCore::Runtime",
      ).filter((r) => r.Properties.EnvironmentVariables.MCP_SERVICE_PRINCIPAL);
      expect(runtimes).toHaveLength(2);
    });
  });
});
