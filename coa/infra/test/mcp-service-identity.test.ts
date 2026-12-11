// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Service identities of the MCP endpoint (docs/cn/interfaces/mcp-service-identity.md):
 * the configuration, and what the whole app contains with and without one.
 */

import { readFileSync } from "fs";
import { join } from "path";
import * as cdk from "aws-cdk-lib";
import { assertRuntimeInboundAuthConsistent } from "../lib/constructs/cn/entry";
import { DeploymentSwitches } from "../lib/utils/deployment-switches";
import { resolveMcpServiceIdentities } from "../lib/utils/mcp-service-identity";
import {
  CHINA_REGION,
  computeUnits,
  flat,
  policyStatements,
  resourcesOfType,
  synthAppByImageBuild,
  type Json,
} from "./utils/synth-app";

const PRINCIPAL = "6f1c2a4e-0000-4000-8000-00000000abcd";
const NAMESPACE = "1111aaaa-2222-4333-8444-555555555555";
const CALLER =
  "arn:aws-cn:iam::123456789012:role/launchpad-gateway-role-cn-northwest-1";
const IDENTITY = {
  name: "launchpad",
  principal: PRINCIPAL,
  callerRoleArn: CALLER,
};
// A context key the app does not read (an e-mail address for alarms), and a
// placeholder value on a reserved domain: what a caller who passes it sends.
const UNREAD_ALARM_EMAIL_KEY = "mcp_service_alarm_email";
const ALARM_EMAIL = "alarms@example.com";
// The configuration reads the partition only (a caller role must be in it).
const CHINA = { partition: "aws-cn" } as unknown as DeploymentSwitches;

function resolve(
  value: unknown,
  switches: DeploymentSwitches = CHINA,
): ReturnType<typeof resolveMcpServiceIdentities> {
  const app = new cdk.App({
    context: value === undefined ? {} : { mcp_service_identities: value },
  });
  return resolveMcpServiceIdentities(app, switches);
}

describe("mcp_service_identities: the configuration", () => {
  it("is empty when the key is absent, blank or an empty list", () => {
    for (const value of [undefined, "", "  ", "[]", []]) {
      expect(resolve(value)).toEqual([]);
    }
  });

  it("reads an object list and a JSON string alike", () => {
    const expected = [
      {
        ...IDENTITY,
        limits: {},
        idleSessionTimeoutSeconds: 60,
        maxLifetimeSeconds: 3600,
        dailyCallsAlarmThreshold: 1000,
      },
    ];
    expect(resolve([IDENTITY])).toEqual(expected);
    expect(resolve(JSON.stringify([IDENTITY]))).toEqual(expected);
  });

  it("turns the optional limits into the server's variables", () => {
    const [identity] = resolve([
      {
        ...IDENTITY,
        callsPerMinute: 60,
        callsPerDay: 2000,
        maxResults: 100,
        maxTimeoutMs: 20000,
        maxConcurrentCalls: 2,
        cmSessions: 2,
        allowedModes: ["standard", "deep-reasoning"],
        idleSessionTimeoutSeconds: 120,
        maxLifetimeSeconds: 7200,
      },
    ]);
    expect(
      resolve([{ ...IDENTITY, dailyCallsAlarmThreshold: 5000 }])[0]
        .dailyCallsAlarmThreshold,
    ).toBe(5000);
    expect(() =>
      resolve([{ ...IDENTITY, dailyCallsAlarmThreshold: 0 }]),
    ).toThrow(/"dailyCallsAlarmThreshold"/);
    expect(() =>
      resolve([{ ...IDENTITY, dailyCallsAlarmThreshold: "5000" }]),
    ).toThrow(/"dailyCallsAlarmThreshold"/);
    expect(identity.idleSessionTimeoutSeconds).toBe(120);
    expect(identity.maxLifetimeSeconds).toBe(7200);
    expect(identity.limits).toEqual({
      MCP_SERVICE_CALLS_PER_MINUTE: "60",
      MCP_SERVICE_CALLS_PER_DAY: "2000",
      MCP_SERVICE_MAX_RESULTS: "100",
      MCP_SERVICE_MAX_TIMEOUT_MS: "20000",
      MCP_SERVICE_MAX_CONCURRENT_CALLS: "2",
      MCP_SERVICE_CM_SESSIONS: "2",
      MCP_SERVICE_ALLOWED_MODES: "standard,deep-reasoning",
    });
  });

  it("defaultMaxResults: a positive integer up to the identity's maxResults cap", () => {
    const limits = (entry: object) =>
      resolve([{ ...IDENTITY, ...entry }])[0].limits;
    // Absent: no variable, so the server's own default (25, never above the cap) applies.
    expect(limits({})).toEqual({});
    expect(limits({ maxResults: 10 })).toEqual({
      MCP_SERVICE_MAX_RESULTS: "10",
    });
    expect(limits({ defaultMaxResults: 40 })).toEqual({
      MCP_SERVICE_DEFAULT_MAX_RESULTS: "40",
    });
    // The cap is the server's 200 when the identity names none.
    expect(limits({ defaultMaxResults: 200 })).toEqual({
      MCP_SERVICE_DEFAULT_MAX_RESULTS: "200",
    });
    expect(() => limits({ defaultMaxResults: 201 })).toThrow(
      /"defaultMaxResults" must not exceed "maxResults" \(200\)/,
    );
    expect(limits({ maxResults: 50, defaultMaxResults: 50 })).toEqual({
      MCP_SERVICE_MAX_RESULTS: "50",
      MCP_SERVICE_DEFAULT_MAX_RESULTS: "50",
    });
    expect(() => limits({ maxResults: 50, defaultMaxResults: 51 })).toThrow(
      /"defaultMaxResults" must not exceed "maxResults" \(50\)/,
    );
    expect(
      limits({ maxResults: 1000, defaultMaxResults: 500 })
        .MCP_SERVICE_DEFAULT_MAX_RESULTS,
    ).toBe("500");
    for (const bad of [0, -1, 2.5, "25", null]) {
      expect(() => limits({ defaultMaxResults: bad })).toThrow(
        /"defaultMaxResults"/,
      );
    }
  });

  it("defaultIncludeProperties: true or false; absent, no variable and so the server's own default", () => {
    const limits = (entry: object) =>
      resolve([{ ...IDENTITY, ...entry }])[0].limits;
    expect(limits({})).toEqual({});
    expect(limits({ defaultIncludeProperties: false })).toEqual({
      MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES: "false",
    });
    expect(limits({ defaultIncludeProperties: true })).toEqual({
      MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES: "true",
    });
    expect(
      limits({ defaultMaxResults: 40, defaultIncludeProperties: false }),
    ).toEqual({
      MCP_SERVICE_DEFAULT_MAX_RESULTS: "40",
      MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES: "false",
    });
    for (const bad of ["false", "true", 0, 1, null, [], "no"]) {
      expect(() => limits({ defaultIncludeProperties: bad })).toThrow(
        /"defaultIncludeProperties" must be true or false/,
      );
    }
  });

  it.each([
    ["not JSON", "[{", /not valid JSON/],
    ["not a list", '{"name":"x"}', /must be a JSON array/],
    ["an entry that is not an object", ["launchpad"], /must be an object/],
    ["an unknown key", [{ ...IDENTITY, callsPerMinut: 5 }], /unknown key/],
    [
      // Which namespaces a runtime serves is in its control item, never here.
      "namespaces, a key it does not know",
      [{ ...IDENTITY, namespaces: [NAMESPACE] }],
      /^mcp_service_identities\[0\]: unknown key "namespaces"$/,
    ],
    ["a missing key", [{ ...IDENTITY, principal: undefined }], /principal/],
    ["a name with a hyphen", [{ ...IDENTITY, name: "launch-pad" }], /"name"/],
    ["a name in upper case", [{ ...IDENTITY, name: "Launchpad" }], /"name"/],
    [
      "a name of 17 characters",
      [{ ...IDENTITY, name: "a".repeat(17) }],
      /"name"/,
    ],
    [
      "an e-mail as principal",
      [{ ...IDENTITY, principal: "a@example.com" }],
      /"principal"/,
    ],
    [
      "a group as principal",
      [{ ...IDENTITY, principal: "Admin" }],
      /"principal"/,
    ],
    [
      "a role pattern",
      [
        {
          ...IDENTITY,
          callerRoleArn: "arn:aws-cn:iam::123456789012:role/launchpad-*",
        },
      ],
      /"callerRoleArn"/,
    ],
    [
      "every role of the account",
      [{ ...IDENTITY, callerRoleArn: "arn:aws-cn:iam::123456789012:role/*" }],
      /"callerRoleArn"/,
    ],
    [
      "the account root",
      [{ ...IDENTITY, callerRoleArn: "arn:aws-cn:iam::123456789012:root" }],
      /"callerRoleArn"/,
    ],
    [
      "a session ARN",
      [
        {
          ...IDENTITY,
          callerRoleArn:
            "arn:aws-cn:sts::123456789012:assumed-role/launchpad-gateway-role/session",
        },
      ],
      /"callerRoleArn"/,
    ],
    [
      "a user",
      [
        {
          ...IDENTITY,
          callerRoleArn: "arn:aws-cn:iam::123456789012:user/someone",
        },
      ],
      /"callerRoleArn"/,
    ],
    ["a star", [{ ...IDENTITY, callerRoleArn: "*" }], /"callerRoleArn"/],
    [
      "a role of another partition",
      [{ ...IDENTITY, callerRoleArn: CALLER.replace("aws-cn", "aws") }],
      /partition "aws"/,
    ],
    [
      "a limit of zero",
      [{ ...IDENTITY, callsPerMinute: 0 }],
      /"callsPerMinute"/,
    ],
    [
      "a limit as a string",
      [{ ...IDENTITY, callsPerDay: "5000" }],
      /"callsPerDay"/,
    ],
    [
      "more than four serve sessions",
      [{ ...IDENTITY, cmSessions: 5 }],
      /"cmSessions"/,
    ],
    [
      "a time limit above the transport's",
      [{ ...IDENTITY, maxTimeoutMs: 120001 }],
      /"maxTimeoutMs"/,
    ],
    [
      "an idle timeout below the minimum",
      [{ ...IDENTITY, idleSessionTimeoutSeconds: 59 }],
      /"idleSessionTimeoutSeconds"/,
    ],
    [
      "a lifetime above the maximum",
      [{ ...IDENTITY, maxLifetimeSeconds: 28801 }],
      /"maxLifetimeSeconds"/,
    ],
    [
      "a lifetime below the idle timeout",
      [
        {
          ...IDENTITY,
          idleSessionTimeoutSeconds: 600,
          maxLifetimeSeconds: 300,
        },
      ],
      /must not be below/,
    ],
    [
      "modes as a string",
      [{ ...IDENTITY, allowedModes: "standard" }],
      /"allowedModes"/,
    ],
    [
      "two identities with one name",
      [IDENTITY, { ...IDENTITY, principal: PRINCIPAL.replace("6f", "7f") }],
      /share a name/,
    ],
    [
      "two identities with one principal",
      [IDENTITY, { ...IDENTITY, name: "other" }],
      /share a principal/,
    ],
  ])("refuses %s", (_what, value, message) => {
    expect(() => resolve(value)).toThrow(message);
  });

  it("accepts a role with a path", () => {
    const arn = "arn:aws-cn:iam::123456789012:role/service/gateway/launchpad";
    expect(
      resolve([{ ...IDENTITY, callerRoleArn: arn }])[0].callerRoleArn,
    ).toBe(arn);
  });
});

// ── The whole app ───────────────────────────────────────────────────────────

const MARKS =
  /mcp-service|mcp_svc|MCP_SERVICE|coa-mcp-service|McpServiceSG|mcp\/service/;

describe("the app with and without a service identity", () => {
  let china: Record<string, Json>;
  let configured: Record<string, Json>;
  // With an identity and a context key the app does not read.
  let chinaWithUnreadKey: Record<string, Json>;
  const IDENTITIES = JSON.stringify([
    {
      ...IDENTITY,
      callsPerMinute: 300,
      callsPerDay: 50000,
      dailyCallsAlarmThreshold: 5000,
    },
  ]);

  // Every synthesis below is compared with another one, so each image is named
  // by its build instead of its tag: the tag hashes the files of the build
  // context, which a test run of another project changes while this one runs.
  beforeAll(() => {
    china = synthAppByImageBuild(CHINA_REGION);
    configured = synthAppByImageBuild(CHINA_REGION, {
      mcp_service_identities: IDENTITIES,
    });
    chinaWithUnreadKey = synthAppByImageBuild(CHINA_REGION, {
      mcp_service_identities: IDENTITIES,
      [UNREAD_ALARM_EMAIL_KEY]: ALARM_EMAIL,
    });
  }, 1_200_000);

  const runtimes = (templates: Record<string, Json>) =>
    Object.entries<Json>(templates["coa-dev-mcp"].Resources).filter(
      ([, r]) => r.Type === "AWS::BedrockAgentCore::Runtime",
    );
  const serviceRuntime = (): [string, Json] => {
    const found = runtimes(configured).filter(
      ([, r]) => r.Properties.EnvironmentVariables.MCP_SERVICE_PRINCIPAL,
    );
    expect(found).toHaveLength(1);
    return found[0];
  };

  describe("without the key", () => {
    it("China: only the identity provider's initializer knows of service identities", () => {
      for (const [stack, template] of Object.entries(china)) {
        const expected = stack === "coa-dev-identity";
        expect(`${stack}: ${MARKS.test(JSON.stringify(template))}`).toBe(
          `${stack}: ${expected}`,
        );
      }
      expect(JSON.stringify(china)).not.toContain("mcp-service-reader");
      expect(runtimes(china)).toHaveLength(1);
      expect(
        resourcesOfType(
          china["coa-dev-mcp"],
          "AWS::BedrockAgentCore::ResourcePolicy",
        ),
      ).toEqual([]);
    });

    it("China: the initializer may write service credentials under their prefix and the flag item, nothing wider", () => {
      const initializer = computeUnits({
        "coa-dev-identity": china["coa-dev-identity"],
      }).find((u) => "IDP_SERVICE_SECRET_PREFIX" in u.env);
      expect(initializer).toBeDefined();
      expect(initializer!.env.IDP_SERVICE_SECRET_PREFIX).toBe(
        "coa-dev-idp/service/",
      );
      expect(initializer!.env.IDP_SERVICE_RATE_TABLE).toBe(
        "coa-dev-mcp-service-calls",
      );
      const statements = policyStatements({
        "coa-dev-identity": china["coa-dev-identity"],
      })
        .filter((s) => s.roles.includes(initializer!.roleId!))
        .map((s) => s.statement);
      const table = statements.filter((s) =>
        flat(s.Resource).includes("mcp-service-calls"),
      );
      expect(table).toHaveLength(1);
      expect(table[0].Action).toEqual([
        "dynamodb:GetItem",
        "dynamodb:UpdateItem",
      ]);
      expect(table[0].Condition).toEqual({
        "ForAllValues:StringLike": { "dynamodb:LeadingKeys": ["SERVICE#*"] },
      });
      expect(initializer!.env.IDP_SERVICE_RUNTIME_PARAMETER_PREFIX).toBe(
        "/coa/mcp/service/",
      );
      const parameters = statements.filter(
        (s) => s.Action === "ssm:GetParameter",
      );
      expect(parameters).toHaveLength(1);
      expect(flat(parameters[0].Resource)).toMatch(
        /:parameter\/coa\/mcp\/service\/\*$/,
      );
      const secrets = statements.filter((s) =>
        flat(s.Resource).includes("coa-dev-idp/service/"),
      );
      expect(secrets).toHaveLength(1);
      expect([secrets[0].Action].flat().sort()).toEqual([
        "secretsmanager:CreateSecret",
        "secretsmanager:DeleteSecret",
        "secretsmanager:PutSecretValue",
      ]);
      expect(flat(secrets[0].Resource)).toMatch(
        /secret:coa-dev-idp\/service\/\*$/,
      );
    });
  });

  describe("with one identity configured (China)", () => {
    it("changes the mcp, serve, authnz and api stacks and no other", () => {
      const changed = Object.keys(configured).filter(
        (stack) =>
          JSON.stringify(configured[stack]) !== JSON.stringify(china[stack]),
      );
      // api: with exactly one identity the agent-access route points at the
      // function the mcp stack adds, instead of the 501 stub (agent-access.test.ts).
      expect(changed.sort()).toEqual([
        "coa-dev-api",
        "coa-dev-authnz",
        "coa-dev-mcp",
        "coa-dev-serve",
      ]);
      expect(Object.keys(configured).sort()).toEqual(Object.keys(china).sort());
    });

    it("leaves the existing MCP runtime, its role and its policies exactly as they were", () => {
      const before = china["coa-dev-mcp"].Resources;
      const after = configured["coa-dev-mcp"].Resources;
      for (const [id, resource] of Object.entries<Json>(before)) {
        expect(
          `${id}: ${JSON.stringify(after[id]) === JSON.stringify(resource)}`,
        ).toBe(`${id}: true`);
      }
      const [, existing] = runtimes(configured).filter(
        ([, r]) => !r.Properties.EnvironmentVariables.MCP_SERVICE_PRINCIPAL,
      )[0];
      expect(
        flat(existing.Properties.EnvironmentVariables.JWT_CLIENT_ID),
      ).not.toContain("coa-mcp-service");
      expect(existing.Properties.AgentRuntimeName).toBe("coa_dev_mcp_server");
    });

    it("adds one runtime in service mode: IAM inbound, no header allow-list, the pin and the names", () => {
      const [, runtime] = serviceRuntime();
      const properties = runtime.Properties;
      expect(properties.AgentRuntimeName).toBe("coa_dev_mcp_svc_launchpad");
      expect(properties.ProtocolConfiguration).toBe("MCP");
      expect(properties.AuthorizerConfiguration).toBeUndefined();
      expect(properties.RequestHeaderConfiguration).toBeUndefined();
      const env = properties.EnvironmentVariables;
      expect(env).toMatchObject({
        MCP_SERVICE_PRINCIPAL: PRINCIPAL,
        // This identity's limits are configuration, not code defaults.
        MCP_SERVICE_CALLS_PER_MINUTE: "300",
        MCP_SERVICE_CALLS_PER_DAY: "50000",
        AGENTCORE_INBOUND_AUTH: "iam",
        SCL_MCP_MODE: "true",
        SCL_AUTH_ENABLED: "true",
      });
      // The pin is not a variable: no namespace is fixed at deployment, under
      // any name. It is in the control item, read at every tool call.
      expect(
        Object.keys(env).filter((name) => /NAMESPACE/i.test(name)),
      ).toEqual([]);
      // The table read for the names in the list of data domains (not a namespace).
      expect(env.MCP_SERVICE_DATA_DOMAIN_NAMES_TABLE).toEqual({
        Ref: expect.stringMatching(
          /^SsmParameterValuecoanamespacenamespacestablename/,
        ),
      });
      expect(env.AWS_REGION).toEqual({ Ref: "AWS::Region" });
      // The runtime requests no token of its own: it is given neither the
      // name of the service client's secret nor the token endpoint.
      expect(env.MCP_SERVICE_SECRET_NAME).toBeUndefined();
      expect(env.MCP_SERVICE_TOKEN_URL).toBeUndefined();
      expect(flat(env.MCP_SERVICE_RATE_TABLE)).toContain("ServiceCalls");
      // The entry's CA is NOT a variable (AgentCore refuses a value with a
      // line break): the runtime gets the parameter's name and reads it.
      expect(env.MCP_SERVICE_CA_PARAMETER).toBe(
        "/coa/dev/entry/ca-certificate",
      );
      expect(env.COA_OIDC_CA_BUNDLE_PEM).toBeUndefined();
      // One parameter more than without an identity, and it is not a verifier's:
      // the namespaces table's name, for the agent-access function (agent-access.test.ts).
      const added = Object.keys(configured["coa-dev-mcp"].Parameters).filter(
        (name) => !(name in china["coa-dev-mcp"].Parameters),
      );
      expect(added).toHaveLength(1);
      expect(configured["coa-dev-mcp"].Parameters[added[0]].Default).toBe(
        "/coa/namespace/namespaces-table-name",
      );
      const { [added[0]]: _tableName, ...kept } =
        configured["coa-dev-mcp"].Parameters;
      expect(kept).toEqual(china["coa-dev-mcp"].Parameters);
      // The other runtimes' verifier variables are not this one's: no
      // forwarded-token header reaches it.
      for (const name of ["JWT_ISSUER_URL", "JWT_CLIENT_ID", "JWT_JWKS_URI"]) {
        expect(env[name]).toBeUndefined();
      }
      // The same image as the existing runtime.
      const [, existing] = runtimes(china)[0];
      expect(properties.AgentRuntimeArtifact).toEqual(
        existing.Properties.AgentRuntimeArtifact,
      );
    });

    it("defaultIncludeProperties: absent, no template knows of it; set, one more variable on the service runtime and nothing else", () => {
      const VARIABLE = "MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES";
      for (const templates of [china, configured, chinaWithUnreadKey]) {
        for (const [stack, template] of Object.entries(templates)) {
          expect(
            `${stack}: ${JSON.stringify(template).includes("INCLUDE_PROPERTIES")}`,
          ).toBe(`${stack}: false`);
        }
      }
      const [identity] = JSON.parse(IDENTITIES) as Json[];
      const withDefault = synthAppByImageBuild(CHINA_REGION, {
        mcp_service_identities: JSON.stringify([
          { ...identity, defaultIncludeProperties: false },
        ]),
      });
      // The authnz stack stamps its seed items with the time of the synth.
      const timeless = (template: Json) =>
        JSON.stringify(template).replace(
          /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z/g,
          "<synth time>",
        );
      expect(Object.keys(withDefault).sort()).toEqual(
        Object.keys(configured).sort(),
      );
      for (const stack of Object.keys(configured)) {
        if (stack === "coa-dev-mcp") continue;
        expect(
          `${stack}: ${timeless(withDefault[stack]) === timeless(configured[stack])}`,
        ).toBe(`${stack}: true`);
      }
      const [id] = serviceRuntime();
      const changed: Json = JSON.parse(
        JSON.stringify(withDefault["coa-dev-mcp"]),
      );
      const variables = changed.Resources[id].Properties.EnvironmentVariables;
      expect(variables[VARIABLE]).toBe("false");
      delete variables[VARIABLE];
      expect(changed).toEqual(configured["coa-dev-mcp"]);
    }, 600_000);

    it("passes the template check for inbound authentication, and the check knows a service runtime", () => {
      expect(
        assertRuntimeInboundAuthConsistent(configured["coa-dev-mcp"], {
          partition: "aws-cn",
        }),
      ).toBe(2);
      const [id] = serviceRuntime();
      const broken = JSON.parse(
        JSON.stringify(configured["coa-dev-mcp"]),
      ) as Json;
      broken.Resources[id].Properties.RequestHeaderConfiguration = {
        RequestHeaderAllowlist: ["Authorization"],
      };
      broken.Resources[id].Properties.EnvironmentVariables.JWT_CLIENT_ID =
        "coa-mcp-cli";
      expect(() =>
        assertRuntimeInboundAuthConsistent(broken, { partition: "aws-cn" }),
      ).toThrow(/no header allow-list[\s\S]*JWT_CLIENT_ID must not be set/);
      const jwt = JSON.parse(JSON.stringify(configured["coa-dev-mcp"])) as Json;
      jwt.Resources[id].Properties.AuthorizerConfiguration = {
        CustomJWTAuthorizer: {},
      };
      expect(() =>
        assertRuntimeInboundAuthConsistent(jwt, { partition: "aws-cn" }),
      ).toThrow(/a service runtime must use the IAM authorizer/);
    });

    it("contains no resource policy: that CloudFormation type does not exist in aws-cn, an operator script puts it", () => {
      for (const [stack, template] of Object.entries(configured)) {
        expect(
          `${stack}: ${resourcesOfType(template, "AWS::BedrockAgentCore::ResourcePolicy").length}`,
        ).toBe(`${stack}: 0`);
      }
      expect(JSON.stringify(configured["coa-dev-mcp"])).not.toContain(
        "PutResourcePolicy",
      );
      // Nobody is granted the service runtime by an identity policy either: not the entry, not the web role.
      const [id] = serviceRuntime();
      const granted = policyStatements(configured)
        .filter((s) => flat(s.statement.Resource).includes(id))
        .map((s) => s.stack);
      expect(granted).toEqual([]);
      expect(flat(configured["coa-dev-identity"])).not.toContain("mcp_svc");
    });

    it("records the deployed runtime, the caller role and the principal for the operator script, and tells the runtime where to look", () => {
      const [id, runtime] = serviceRuntime();
      const parameters = resourcesOfType(
        configured["coa-dev-mcp"],
        "AWS::SSM::Parameter",
      ).filter((p) => String(p.Properties.Name).includes("/mcp/service/"));
      const byName = Object.fromEntries(
        parameters.map((p) => [p.Properties.Name, p.Properties.Value]),
      );
      expect(Object.keys(byName).sort()).toEqual([
        "/coa/mcp/service/launchpad/caller-role-arn",
        "/coa/mcp/service/launchpad/principal",
        "/coa/mcp/service/launchpad/runtime-arn",
      ]);
      expect(byName["/coa/mcp/service/launchpad/caller-role-arn"]).toBe(CALLER);
      expect(byName["/coa/mcp/service/launchpad/principal"]).toBe(PRINCIPAL);
      expect(byName["/coa/mcp/service/launchpad/runtime-arn"]).toEqual({
        "Fn::GetAtt": [id, "AgentRuntimeArn"],
      });
      expect(
        runtime.Properties.EnvironmentVariables
          .MCP_SERVICE_RUNTIME_ARN_PARAMETER,
      ).toBe("/coa/mcp/service/launchpad/runtime-arn");
      // The runtime is told its own name, and that is the name CloudFormation
      // creates it under - so it is the name inside its own ARN
      // (`...:runtime/<name>-<suffix>`), and a replacement, which needs another
      // name, cannot take the old runtime's ARN for its own.
      expect(
        runtime.Properties.EnvironmentVariables.MCP_SERVICE_RUNTIME_NAME,
      ).toBe(runtime.Properties.AgentRuntimeName);
      expect(runtime.Properties.AgentRuntimeName).toBe(
        "coa_dev_mcp_svc_launchpad",
      );
      const outputs = configured["coa-dev-mcp"].Outputs;
      expect(outputs.ServiceLaunchpadRuntimeId.Value).toEqual({
        "Fn::GetAtt": [id, "AgentRuntimeId"],
      });
      expect(outputs.ServiceLaunchpadRuntimeArn.Value).toEqual({
        "Fn::GetAtt": [id, "AgentRuntimeArn"],
      });
      // Nothing of the kind without an identity.
      expect(
        Object.keys(china["coa-dev-mcp"].Outputs).filter((key) =>
          key.startsWith("Service"),
        ),
      ).toEqual([]);
    });

    it("ends idle sessions after 60 s and any session after an hour; the existing runtime keeps the service defaults", () => {
      const [, runtime] = serviceRuntime();
      expect(runtime.Properties.LifecycleConfiguration).toEqual({
        IdleRuntimeSessionTimeout: 60,
        MaxLifetime: 3600,
      });
      const [, existing] = runtimes(configured).filter(
        ([, r]) => !r.Properties.EnvironmentVariables.MCP_SERVICE_PRINCIPAL,
      )[0];
      expect(existing.Properties.LifecycleConfiguration).toEqual({});
    });

    it("gives the runtime's role its own counters and no secret, and no way to clear the flag", () => {
      const [id, runtime] = serviceRuntime();
      const roleId = runtime.Properties.RoleArn["Fn::GetAtt"][0];
      const statements = policyStatements({
        "coa-dev-mcp": configured["coa-dev-mcp"],
      })
        .filter((s) => s.roles.includes(roleId))
        .map((s) => s.statement);
      expect(id).toMatch(/^ServiceLaunchpadRuntime/);
      // One parameter, its own; not the deployment's whole prefix as the
      // existing runtime has.
      const parameters = statements.filter((s) =>
        [s.Action].flat().some((a) => String(a).startsWith("ssm:")),
      );
      expect(parameters).toHaveLength(1);
      expect(parameters[0].Action).toBe("ssm:GetParameter");
      expect(parameters[0].Resource).toHaveLength(2);
      expect(flat(parameters[0].Resource[0])).toMatch(
        /:parameter\/coa\/mcp\/service\/launchpad\/runtime-arn$/,
      );
      expect(flat(parameters[0].Resource[1])).toMatch(
        /:parameter\/coa\/dev\/entry\/ca-certificate$/,
      );
      const secret = statements.filter((s) =>
        [s.Action].flat().some((a) => String(a).startsWith("secretsmanager:")),
      );
      // The runtime reads nothing in Secrets Manager.
      expect(secret).toHaveLength(0);
      const table = statements.filter((s) =>
        flat(s.Resource).includes("ServiceCalls"),
      );
      expect(table).toHaveLength(2);
      const read = table.find((s) => s.Action === "dynamodb:GetItem")!;
      const update = table.find((s) => s.Action === "dynamodb:UpdateItem")!;
      expect(read.Condition).toEqual({
        "ForAllValues:StringEquals": {
          "dynamodb:LeadingKeys": [`SERVICE#${PRINCIPAL}`],
        },
      });
      // Counter attributes only: the runtime cannot write `enabled`,
      // `verifiedRuntimeArn`, a limit or the pin (`namespaces`) on its own
      // control item. The pin is what decides which namespaces it serves, so
      // a runtime that could write it could open any of them.
      expect(update.Condition).toEqual({
        "ForAllValues:StringEquals": {
          "dynamodb:LeadingKeys": [`SERVICE#${PRINCIPAL}`],
          "dynamodb:Attributes": ["pk", "sk", "calls", "expiresAt"],
        },
        StringEqualsIfExists: { "dynamodb:ReturnValues": ["NONE"] },
      });
      // And no other way to write the table: these two statements are all the
      // role has on it, and neither is PutItem, DeleteItem, a batch or a
      // transaction.
      const tableActions = statements
        .filter((s) =>
          [s.Action].flat().some((a) => String(a).startsWith("dynamodb:")),
        )
        .filter((s) => flat(s.Resource).includes("ServiceCalls"))
        .flatMap((s) => [s.Action].flat());
      expect(tableActions.sort()).toEqual([
        "dynamodb:GetItem",
        "dynamodb:UpdateItem",
      ]);
      const invoke = statements.filter((s) =>
        [s.Action]
          .flat()
          .some((a) => String(a).startsWith("bedrock-agentcore:Invoke")),
      );
      expect(invoke).toHaveLength(1);
      expect(flat(invoke[0].Resource)).not.toContain("runtime/*");
      // The namespaces table: one GetItem, of a namespace's record, and of its
      // three names only (the list of data domains). Nothing else on it.
      const names = statements.filter((s) =>
        flat(s.Resource).includes(
          "SsmParameterValuecoanamespacenamespacestablename",
        ),
      );
      expect(names).toEqual([
        {
          Action: "dynamodb:GetItem",
          Effect: "Allow",
          Resource: expect.anything(),
          Condition: {
            "ForAllValues:StringLike": { "dynamodb:LeadingKeys": ["NS#*"] },
            "ForAllValues:StringEquals": {
              "dynamodb:Attributes": [
                "PK",
                "SK",
                "name",
                "displayName",
                "description",
              ],
            },
            StringEqualsIfExists: { "dynamodb:Select": "SPECIFIC_ATTRIBUTES" },
          },
        },
      ]);
    });

    it("creates the counter table with a TTL, and one egress rule to the entry for the token", () => {
      const tables = resourcesOfType(
        configured["coa-dev-mcp"],
        "AWS::DynamoDB::Table",
      );
      expect(tables).toHaveLength(1);
      expect(tables[0].Properties).toMatchObject({
        TableName: "coa-dev-mcp-service-calls",
        KeySchema: [
          { AttributeName: "pk", KeyType: "HASH" },
          { AttributeName: "sk", KeyType: "RANGE" },
        ],
        TimeToLiveSpecification: { AttributeName: "expiresAt", Enabled: true },
        BillingMode: "PAY_PER_REQUEST",
      });
      const group = Object.entries<Json>(
        configured["coa-dev-mcp"].Resources,
      ).find(([id]) => id.startsWith("McpServiceSG"))![1];
      expect(group.Properties.SecurityGroupEgress).toHaveLength(1);
      expect(group.Properties.SecurityGroupEgress[0]).toMatchObject({
        FromPort: 8443,
        ToPort: 8443,
        IpProtocol: "tcp",
      });
      expect(flat(group.Properties.SecurityGroupEgress[0].CidrIp)).toMatch(
        /\/32$/,
      );
      // The runtime's groups: the MCP group, the one above, and the admission
      // to the identity provider's key-only listener (it verifies user tokens).
      const [, runtime] = serviceRuntime();
      const [, existing] = runtimes(china)[0];
      const groupsOf = (r: Json): string[] =>
        r.Properties.NetworkConfiguration.NetworkModeConfig.SecurityGroups.map(
          flat,
        );
      expect(groupsOf(runtime)).toHaveLength(3);
      const keyListener = groupsOf(existing).filter((g) => /jwks/i.test(g));
      expect(keyListener).toHaveLength(1);
      expect(groupsOf(runtime)).toContain(keyListener[0]);
    });

    it("tells the service runtime how to verify a user's token: this realm, the delegated audience alone, the console's client", () => {
      const [, runtime] = serviceRuntime();
      const env = runtime.Properties.EnvironmentVariables;
      const [, existing] = runtimes(china)[0];
      const stock = existing.Properties.EnvironmentVariables;
      // The same issuer and the same key address as the stock runtime verifies with.
      expect(env.MCP_SERVICE_USER_ISSUER).toEqual(stock.JWT_ISSUER_URL);
      expect(env.MCP_SERVICE_USER_JWKS_URI).toEqual(stock.JWT_JWKS_URI);
      // Where the provider answers for a token is given to the runtime, which builds no address
      // of its own: the bundled provider's, at its public address behind the entry.
      expect(flat(env.MCP_SERVICE_USER_USERINFO_URL)).toBe(
        `${flat(env.MCP_SERVICE_USER_ISSUER)}/protocol/openid-connect/userinfo`,
      );
      expect(env.COA_OIDC_INTERNAL_JWKS_DOMAINS).toEqual(
        stock.COA_OIDC_INTERNAL_JWKS_DOMAINS,
      );
      expect(env.GROUP_CLAIM_NAME).toEqual(stock.GROUP_CLAIM_NAME);
      expect(env.MCP_SERVICE_USER_AUDIENCE).toBe("coa-mcp-delegated");
      expect(env.MCP_SERVICE_USER_AUTHORIZED_PARTIES).toBe("launchpad-web");
      // The literals are the initializer's.
      const initializer = readFileSync(
        join(__dirname, "..", "..", "idp", "init", "idp_init.py"),
        "utf8",
      );
      expect(initializer).toContain('DELEGATED_AUDIENCE = "coa-mcp-delegated"');
      expect(initializer).toContain('LAUNCHPAD_CLIENT_ID = "launchpad-web"');
      // The stock runtime knows nothing of it.
      for (const name of Object.keys(stock)) {
        expect(name).not.toMatch(/^MCP_SERVICE_/);
      }
      expect(flat(stock.JWT_CLIENT_ID)).not.toContain("coa-mcp-delegated");
    });

    it("the template check requires those settings on a service runtime", () => {
      const [id] = serviceRuntime();
      for (const name of [
        "MCP_SERVICE_USER_ISSUER",
        "MCP_SERVICE_USER_JWKS_URI",
        "MCP_SERVICE_USER_USERINFO_URL",
        "MCP_SERVICE_USER_AUDIENCE",
        "MCP_SERVICE_USER_AUTHORIZED_PARTIES",
      ]) {
        const broken = JSON.parse(
          JSON.stringify(configured["coa-dev-mcp"]),
        ) as Json;
        delete broken.Resources[id].Properties.EnvironmentVariables[name];
        expect(() =>
          assertRuntimeInboundAuthConsistent(broken, { partition: "aws-cn" }),
        ).toThrow(new RegExp(`${name} must be set on a service runtime`));
      }
    });

    it("the refusals alarm names every reason a line can be refused with, and which of them are outages", () => {
      const [alarm] = resourcesOfType(
        configured["coa-dev-mcp"],
        "AWS::CloudWatch::Alarm",
      ).filter(
        (a) => a.Properties.AlarmName === "coa-dev-mcp-svc-launchpad-refusals",
      );
      const text: string = alarm.Properties.AlarmDescription;
      expect(text).toMatch(
        /^Service identity launchpad: 20 or more tool calls were refused in five minutes\. /,
      );
      // Every reason packages/mcp-server writes with outcome "refused", read
      // from its sources. The metric counts them all, so the text names every
      // one of them and no reason the server does not write.
      const source = (...file: string[]) =>
        readFileSync(
          join(
            __dirname,
            "..",
            "..",
            "packages",
            "mcp-server",
            "src",
            "coa_mcp",
            ...file,
          ),
          "utf8",
        );
      const found = (text: string, pattern: RegExp) =>
        [...text.matchAll(pattern)].map((match) => match[1]);
      const REASONS = [
        ...new Set([
          ...found(
            source("service_mode.py"),
            /ServiceRefusal\(\s*"([a-z_]+)"/g,
          ),
          ...found(source("service_mode.py"), /"(rate_[a-z]+)"/g),
          ...found(source("end_user.py"), /identity_refusal\(\s*"([a-z_]+)"/g),
          ...found(source("end_user.py"), /"(user_token_[a-z]+)"/g),
          // a token sealed for the runtime: the reasons its module names
          ...found(source("sealed_token.py"), /"(user_token_[a-z_]+)"/g),
          ...found(
            source("service_tools.py"),
            /outcome="refused",\s*reason="([a-z_]+)"/g,
          ),
          ...found(source("service_tools.py"), /return "([a-z_]+)"/g),
          ...found(
            source("auth", "grant_resolver.py"),
            /GrantDeniedError\(\s*"([a-z_]+)"/g,
          ),
          ...found(
            source("clients", "context_manager.py"),
            /^\s+reason = "([a-z_]+)"/gm,
          ),
        ]),
      ].sort();
      expect(REASONS).toEqual([
        "action_denied",
        "bad_namespace_pin",
        "busy",
        "caller_ref_mismatch",
        "cm_denied",
        "disabled",
        "invalid_argument",
        "limiter_unavailable",
        "namespace_not_pinned",
        "namespace_required",
        "no_grant",
        "no_namespace_pin",
        "option_not_allowed",
        "policy_unverified",
        "rate_day",
        "rate_minute",
        "undeclared_argument",
        "user_check_unavailable",
        "user_inactive",
        "user_token_audience",
        "user_token_claims",
        "user_token_expired",
        "user_token_invalid",
        "user_token_malformed",
        "user_token_missing",
        "user_token_not_sealed",
        "user_token_sealed_binding",
        "user_token_sealed_expired",
        "user_token_sealed_invalid",
        "user_token_sealed_malformed",
        "user_token_sealed_unavailable",
      ]);
      for (const reason of REASONS) {
        expect(text).toMatch(new RegExp(`\\b${reason}\\b`));
      }
      // The other way round: a word of this shape in the text is a reason the
      // server writes, or one of the two names the text explains itself with.
      const named = (text.match(/\b[a-z]+(?:_[a-z]+)+\b/g) ?? []).filter(
        (word) => !["mcp_service_call", "list_metrics"].includes(word),
      );
      expect(named.filter((word) => !REASONS.includes(word))).toEqual([]);
      // The three that refuse every call without the caller's doing come after
      // "Outages": serve unable to decide, the counter table, the identity provider.
      const outages = text.slice(
        text.indexOf("Outages, not the caller's doing"),
      );
      expect(outages).toContain("cm_denied on every call");
      expect(outages).toContain("cannot evaluate its authorization policies");
      expect(outages).toContain("limiter_unavailable (the counter table");
      expect(outages).toContain(
        "user_check_unavailable (it cannot confirm a user)",
      );
      expect(outages).toContain(
        "user_token_sealed_unavailable (it cannot have a sealed token decrypted",
      );
      for (const reason of REASONS.filter(
        (r) =>
          ![
            "cm_denied",
            "limiter_unavailable",
            "user_check_unavailable",
            "user_token_sealed_unavailable",
          ].includes(r),
      )) {
        expect(outages).not.toContain(reason);
      }
      // Where the rest is: the log line and the interface document.
      expect(text).toContain("mcp_service_call");
      expect(text).toContain("interface document, section 4");
      // It does not say "the service runtime refused": not every counted refusal is the runtime's own.
      expect(text).not.toContain("the service runtime refused");
      // CloudWatch's limit for an alarm description, also with the longest
      // name an identity may have (16 characters); a plain string without ids.
      expect(text.length + (16 - "launchpad".length)).toBeLessThanOrEqual(1024);
      expect(text).not.toMatch(/\d{12}|arn:/);
    });

    it("puts two metric filters on AgentCore's own log group, after the runtime, and two alarms; it creates no log group", () => {
      const template = configured["coa-dev-mcp"];
      const [id] = serviceRuntime();
      // The group is created by AgentCore with the runtime; a LogGroup
      // resource of that name fails the stack ("already exists").
      expect(resourcesOfType(template, "AWS::Logs::LogGroup")).toEqual([]);
      // The third filter and alarm, on the initializer's log group, have a
      // test of their own below.
      const onInitializer = (name: unknown) => flat(name).includes("idp-init");
      const filters = resourcesOfType(
        template,
        "AWS::Logs::MetricFilter",
      ).filter((f) => !onInitializer(f.Properties.LogGroupName));
      for (const filter of filters) {
        expect(flat(filter.Properties.LogGroupName)).toMatch(
          new RegExp(`^/aws/bedrock-agentcore/runtimes/.*${id}.*-DEFAULT$`),
        );
        expect(filter.DependsOn).toEqual(expect.arrayContaining([id]));
      }
      expect(filters.map((f) => f.Properties.FilterPattern).sort()).toEqual([
        '"mcp_service_call"',
        '"mcp_service_call" "refused"',
      ]);
      const alarms = resourcesOfType(template, "AWS::CloudWatch::Alarm").filter(
        (a) => !a.Properties.AlarmName.endsWith("namespaces-changed"),
      );
      expect(alarms.map((a) => a.Properties.AlarmName).sort()).toEqual([
        "coa-dev-mcp-svc-launchpad-refusals",
        "coa-dev-mcp-svc-launchpad-volume",
      ]);
      const volume = alarms.find((a) =>
        a.Properties.AlarmName.endsWith("volume"),
      )!;
      expect(volume.Properties).toMatchObject({
        Period: 86400,
        Threshold: 5000,
        Statistic: "Sum",
      });
      const refusals = alarms.find((a) =>
        a.Properties.AlarmName.endsWith("refusals"),
      )!;
      expect(refusals.Properties).toMatchObject({
        Period: 300,
        Threshold: 20,
        Statistic: "Sum",
      });
      for (const alarm of alarms) {
        const filter = filters.find(
          (f) =>
            f.Properties.MetricTransformations[0].MetricName ===
            alarm.Properties.MetricName,
        );
        expect(filter).toBeDefined();
        expect(
          filter!.Properties.MetricTransformations[0].MetricNamespace,
        ).toBe(alarm.Properties.Namespace);
      }
    });

    it("raises an alarm when the namespace pin is changed through the initializer: a filter on the initializer's own log group", () => {
      // The pin is changed after the deployment; no deployment, stack event
      // or CloudTrail management event records it. The initializer's line
      // is the record, and this is what makes somebody look at it.
      const template = configured["coa-dev-mcp"];
      const [filter] = resourcesOfType(
        template,
        "AWS::Logs::MetricFilter",
      ).filter((f) => flat(f.Properties.LogGroupName).includes("idp-init"));
      // The group the identity stack creates for the function, by name.
      expect(filter.Properties.LogGroupName).toBe(
        "/aws/lambda/coa-dev-idp-init",
      );
      const initializerGroups = resourcesOfType(
        configured["coa-dev-identity"],
        "AWS::Logs::LogGroup",
      ).map((g) => g.Properties.LogGroupName);
      expect(initializerGroups).toContain(filter.Properties.LogGroupName);
      // The event the handler logs for a change (and, with a suffix, for a
      // refused attempt) and the identity's name.
      expect(filter.Properties.FilterPattern).toBe(
        '"idp_set-service-identity-namespaces" "launchpad"',
      );
      const handler = readFileSync(
        join(__dirname, "..", "..", "idp", "init", "handler.py"),
        "utf-8",
      );
      expect(handler).toContain(
        'elif action == "set-service-identity-namespaces":',
      );
      expect(handler).toContain(
        'logger.info(json.dumps({"event": f"idp_{action}", **result}))',
      );
      expect(handler).toContain(
        '"event": "idp_set-service-identity-namespaces_refused"',
      );
      const [alarm] = resourcesOfType(
        template,
        "AWS::CloudWatch::Alarm",
      ).filter((a) => a.Properties.AlarmName.endsWith("namespaces-changed"));
      expect(alarm.Properties).toMatchObject({
        AlarmName: "coa-dev-mcp-svc-launchpad-namespaces-changed",
        Period: 300,
        Threshold: 1,
        Statistic: "Sum",
        EvaluationPeriods: 1,
        ComparisonOperator: "GreaterThanOrEqualToThreshold",
        TreatMissingData: "notBreaching",
      });
      const transformation = filter.Properties.MetricTransformations[0];
      expect(transformation.MetricName).toBe(alarm.Properties.MetricName);
      expect(transformation.MetricNamespace).toBe(alarm.Properties.Namespace);
      expect(alarm.Properties.AlarmDescription).toContain(
        "set-service-identity-namespaces",
      );
      expect(alarm.Properties.AlarmDescription).toContain(
        "as the invoker stated it",
      );
      expect(alarm.Properties.AlarmDescription.length).toBeLessThanOrEqual(
        1024,
      );
      // Like the other two: no action of any kind.
      for (const key of [
        "AlarmActions",
        "OKActions",
        "InsufficientDataActions",
      ]) {
        expect(alarm.Properties[key]).toBeUndefined();
      }
      // And only with a service identity.
      expect(JSON.stringify(china["coa-dev-mcp"])).not.toContain("idp-init");
    });

    it("accepts the service audience on the serve runtime and on no other verifier", () => {
      const serve = computeUnits({
        "coa-dev-serve": configured["coa-dev-serve"],
      }).find((u) => u.kind === "runtime")!;
      // ... and, after it, the audience of a user's token such a runtime hands on.
      expect(flat(serve.env.JWT_CLIENT_ID)).toMatch(
        /,coa-mcp-service,coa-mcp-delegated$/,
      );
      expect(serve.env.COA_DELEGATED_AUDIENCE).toBe("coa-mcp-delegated");
      const delegatedHolders = computeUnits(configured)
        .filter((u) =>
          Object.entries(u.env).some(([, value]) =>
            flat(value).includes("coa-mcp-delegated"),
          ),
        )
        .map((u) => `${u.stack}:${u.kind}`)
        .sort();
      // Serve, the service runtime, and the initializer that creates the audience.
      expect(delegatedHolders.filter((h) => h.endsWith(":runtime"))).toEqual([
        "coa-dev-mcp:runtime",
        "coa-dev-serve:runtime",
      ]);
      const before = computeUnits({
        "coa-dev-serve": china["coa-dev-serve"],
      }).find((u) => u.kind === "runtime")!;
      expect(flat(before.env.JWT_CLIENT_ID)).not.toContain("coa-mcp-service");
      expect(flat(before.env.JWT_CLIENT_ID)).not.toContain("coa-mcp-delegated");
      expect(before.env.COA_DELEGATED_AUDIENCE).toBeUndefined();
      const holders = computeUnits(configured)
        .filter((u) =>
          Object.entries(u.env).some(
            ([name, value]) =>
              !name.startsWith("MCP_SERVICE_") &&
              flat(value).includes("coa-mcp-service"),
          ),
        )
        .map((u) => u.stack);
      expect(holders).toEqual(["coa-dev-serve"]);
    });

    it("seeds the reader role, and only then", () => {
      const seeds = (templates: Record<string, Json>) =>
        resourcesOfType(templates["coa-dev-authnz"], "Custom::AWS").filter(
          (r) =>
            flat(r.Properties.Create).includes("ROLE#mcp-service-reader") &&
            flat(r.Properties.Create).includes("NAMESPACE_TEMPLATE"),
        );
      expect(seeds(china)).toHaveLength(0);
      expect(seeds(configured)).toHaveLength(1);
      const create = flat(seeds(configured)[0].Properties.Create);
      expect(create).toContain("NAMESPACE_TEMPLATE");
      expect(create).toContain("traverseGraph");
      expect(create).not.toContain('SCL::Action::\\\\\\"viewSource');
      // The template and nothing else: no copy is written into any namespace.
      // Which namespaces the runtime serves is not known at deployment; a
      // namespace created after the template has its own copy, and an older
      // one is offered the template (control-plane, roles/late_templates.py).
      for (const templates of [china, configured]) {
        const text = JSON.stringify(templates["coa-dev-authnz"]);
        expect(text).not.toContain("SeedServiceReader");
        expect(
          resourcesOfType(templates["coa-dev-authnz"], "Custom::AWS").filter(
            (r) =>
              flat(r.Properties.Create).includes("ROLE#mcp-service-reader") &&
              !flat(r.Properties.Create).includes("NAMESPACE_TEMPLATE"),
          ),
        ).toHaveLength(0);
      }
    });
  });

  describe("no alarm notification", () => {
    const SNS = /^AWS::SNS::/;
    const ACTIONS = ["AlarmActions", "OKActions", "InsufficientDataActions"];
    const sns = (template: Json) =>
      Object.entries<Json>(template.Resources).filter(([, r]) =>
        SNS.test(r.Type),
      );
    const alarms = (templates: Record<string, Json>) =>
      resourcesOfType(templates["coa-dev-mcp"], "AWS::CloudWatch::Alarm");
    const everyConfiguration = (): [string, Record<string, Json>][] => [
      ["China", china],
      ["China with an identity", configured],
      ["China with an identity and the unread key", chinaWithUnreadKey],
    ];

    it("no SNS resource in any template of any configuration", () => {
      for (const [what, templates] of everyConfiguration()) {
        for (const [stack, template] of Object.entries(templates)) {
          expect(`${what}, ${stack}: ${sns(template).length}`).toBe(
            `${what}, ${stack}: 0`,
          );
        }
      }
    });

    it("the alarms of an identity stay, with no action of any kind", () => {
      for (const templates of [configured, chinaWithUnreadKey]) {
        expect(
          alarms(templates)
            .map((a) => a.Properties.AlarmName)
            .sort(),
        ).toEqual([
          "coa-dev-mcp-svc-launchpad-namespaces-changed",
          "coa-dev-mcp-svc-launchpad-refusals",
          "coa-dev-mcp-svc-launchpad-volume",
        ]);
        for (const alarm of alarms(templates)) {
          for (const key of ACTIONS) {
            expect(alarm.Properties[key]).toBeUndefined();
          }
        }
      }
      expect(alarms(china)).toHaveLength(0);
    });

    it("a context key the app does not read is ignored: same templates, and its value in none", () => {
      // The one stamp that differs between any two syntheses: the authnz
      // seed items' time.
      const timeless = (template: Json) =>
        JSON.stringify(template).replace(
          /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z/g,
          "<synth time>",
        );
      for (const [without, withKey] of [[configured, chinaWithUnreadKey]]) {
        expect(Object.keys(withKey).sort()).toEqual(
          Object.keys(without).sort(),
        );
        for (const stack of Object.keys(without)) {
          expect(
            `${stack}: ${timeless(withKey[stack]) === timeless(without[stack])}`,
          ).toBe(`${stack}: true`);
          expect(
            `${stack}: ${JSON.stringify(withKey[stack]).includes(ALARM_EMAIL)}`,
          ).toBe(`${stack}: false`);
        }
      }
    });
  });

  it("no AgentCore runtime in any template has a variable value with a control character, or one filled from the CA parameter", () => {
    // AgentCore refuses such a value when the runtime is created
    // (measured: "Environment variable value contains invalid control
    // characters (0x00-0x1F, 0x7F)"), which fails the stack at deployment.
    // A literal is checked as it stands. A value resolved at deployment
    // cannot be read here, so the one known multi-line parameter - the
    // entry's CA certificate - must not feed any runtime variable.
    // eslint-disable-next-line no-control-regex
    const CONTROL = /[\u0000-\u001f\u007f]/;
    const literals = (value: unknown): string[] =>
      typeof value === "string"
        ? [value]
        : Array.isArray(value)
          ? value.flatMap(literals)
          : value && typeof value === "object"
            ? Object.values(value).flatMap(literals)
            : [];
    let checked = 0;
    for (const [label, templates] of Object.entries({
      china,
      configured,
    })) {
      for (const [stack, template] of Object.entries(templates)) {
        const multiLineParameters = Object.entries<Json>(
          template.Parameters ?? {},
        )
          .filter(([, p]) => String(p.Default ?? "").endsWith("ca-certificate"))
          .map(([name]) => name);
        for (const unit of computeUnits({ [stack]: template }).filter(
          (u) => u.kind === "runtime",
        )) {
          for (const [name, value] of Object.entries(unit.env)) {
            const where = `${label}/${stack}/${unit.id}/${name}`;
            for (const text of literals(value)) {
              expect(`${where}: ${CONTROL.test(text)}`).toBe(`${where}: false`);
            }
            for (const parameter of multiLineParameters) {
              expect(
                `${where}: ${JSON.stringify(value).includes(`"${parameter}"`)}`,
              ).toBe(`${where}: false`);
            }
            checked += 1;
          }
        }
      }
    }
    // serve and MCP in two synths, plus the service runtime.
    expect(checked).toBeGreaterThan(100);
  });

  it("no template creates a log group under /aws/bedrock-agentcore/runtimes/: those are AgentCore's", () => {
    let seen = 0;
    for (const [label, templates] of Object.entries({
      china,
      configured,
    })) {
      for (const [stack, template] of Object.entries(templates)) {
        for (const group of resourcesOfType(template, "AWS::Logs::LogGroup")) {
          seen += 1;
          const name = flat(group.Properties?.LogGroupName ?? "");
          expect(
            `${label}/${stack}: ${name.includes("/aws/bedrock-agentcore/runtimes/")}`,
          ).toBe(`${label}/${stack}: false`);
        }
      }
    }
    expect(seen).toBeGreaterThan(10);
  });
});
