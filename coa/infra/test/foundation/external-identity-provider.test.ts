// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * A deployment that signs its users in at an OpenID Connect provider somebody
 * else runs (`identity_provider=external`): the identity stack holds the entry
 * and nothing of an identity provider, and every verifier is told the other
 * provider's issuer, key address and names from the deployment's configuration.
 * The default (the provider deployed with the product) is the subject of
 * identity-stack.test.ts and cn-wiring.test.ts.
 */

import * as cdk from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";
import {
  ExternalIdentityProvider,
  IdentityStack,
  externalIdpAuthProps,
  resolveIdentityProviderKind,
} from "../../lib/stacks/foundation/identity-stack";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { IdpType, SsmConfig } from "../../lib/types";
import {
  CHINA_REGION,
  Json,
  computeUnits,
  flat,
  synthApp,
  synthAppWithConfig,
} from "../utils/synth-app";

const CHINA_ENV = { account: "123456789012", region: "cn-northwest-1" };
const ADDRESSES = {
  entry_eip_allocation_id: "eipalloc-0123456789abcdef0",
  entry_ip_address: "203.0.113.10",
  launchpad_origin: "https://203.0.113.20:8443",
};
const PARAMETER = "/coa/config";

// Another provider's names throughout: nothing here is the bundled provider's.
const ISSUER = "https://login.example.com/tenant-a";
const JWKS = "https://login.example.com/tenant-a/keys";
const USERINFO = "https://login.example.com/connect/userinfo";
const PROVIDER: ExternalIdentityProvider = {
  issuerUrl: ISSUER,
  jwksUri: JWKS,
  mcpClientId: "mcp-cli-7",
  consoleAudience: "urn:coa:console",
  consoleAuthorizedParty: "console-backend",
  userinfoUrl: USERINFO,
};
const CONFIG: SsmConfig = {
  idpType: IdpType.OIDC,
  oidcSettings: {
    issuerUrl: ISSUER,
    clientId: "urn:coa:console",
    mcpClientId: "mcp-cli-7",
    groupClaim: "roles",
    jwksUri: JWKS,
    userinfoUrl: USERINFO,
    consoleAuthorizedParty: "console-backend",
  },
  claimsMappings: [
    { groupValue: "coa-admins", mappedRoles: ["platform-admin"] },
  ],
};

const ofType = (template: Json, type: string): [string, Json][] =>
  Object.entries<Json>(template.Resources).filter(([, r]) => r.Type === type);

function build(
  provider: ExternalIdentityProvider | undefined,
  context: Record<string, string> = {},
) {
  const app = new cdk.App({ context: { ...ADDRESSES, ...context } });
  const network = new NetworkStack(app, "coa-dev-network", { env: CHINA_ENV });
  const identity = new IdentityStack(app, "coa-dev-identity", {
    env: CHINA_ENV,
    network,
    ...(provider
      ? { externalProvider: provider }
      : { initialAdminEmail: "admin@example.com" }),
  });
  return { identity, template: Template.fromStack(identity).toJSON() as Json };
}

function entryEnvironment(template: Json): Record<string, unknown> {
  const tasks = ofType(template, "AWS::ECS::TaskDefinition");
  const [, task] = tasks.find(([, t]) =>
    t.Properties.ContainerDefinitions.some((c: Json) => c.Name === "entry"),
  )!;
  return Object.fromEntries(
    task.Properties.ContainerDefinitions[0].Environment.map((e: Json) => [
      e.Name,
      e.Value,
    ]),
  );
}

describe("IdentityStack with an external identity provider", () => {
  const external = build(PROVIDER, { launchpad_host_address: "203.0.113.30" });
  const bundled = build(undefined, { launchpad_host_address: "203.0.113.30" });

  it("deploys the entry and nothing of an identity provider", () => {
    const count = (template: Json, type: string) =>
      ofType(template, type).length;
    // The bundled deployment has what an identity provider is made of …
    expect(count(bundled.template, "AWS::RDS::DBInstance")).toBe(1);
    expect(count(bundled.template, "AWS::ECS::Service")).toBe(2);
    expect(
      count(bundled.template, "AWS::Lambda::Function"),
    ).toBeGreaterThanOrEqual(3);
    // … and the external one has the entry's service alone: no database, no
    // identity provider task, no initializer or directory function, none of their secrets.
    for (const type of [
      "AWS::RDS::DBInstance",
      "AWS::RDS::DBSubnetGroup",
      "AWS::ServiceDiscovery::Service",
    ]) {
      expect(count(external.template, type)).toBe(0);
    }
    const services = ofType(external.template, "AWS::ECS::Service");
    expect(services).toHaveLength(1);
    const containers = ofType(
      external.template,
      "AWS::ECS::TaskDefinition",
    ).flatMap(([, t]) =>
      t.Properties.ContainerDefinitions.map((c: Json) => c.Name),
    );
    expect(containers).toEqual(["entry"]);
    const text = JSON.stringify(external.template);
    for (const word of [
      "realm",
      "keycloak",
      "Keycloak",
      "/idp",
      "openid-connect",
      "initializer",
      "KC_",
    ]) {
      expect(text).not.toContain(word);
    }
    // Asking the stack for the provider it does not have says why.
    expect(() => external.identity.idp).toThrow(
      /signs in at an external identity provider/,
    );
    expect(bundled.identity.idp.issuerUrl).toBe(bundled.identity.issuerUrl);
  });

  it("tells the entry the other provider's issuer, key address and names, and no address to forward to", () => {
    const env = entryEnvironment(external.template);
    expect(env).toMatchObject({
      ENTRY_OIDC_ISSUER: ISSUER,
      ENTRY_OIDC_JWKS_URI: JWKS,
      ENTRY_OIDC_MCP_AUDIENCES: "mcp-cli-7",
      ENTRY_OIDC_CONSOLE_AUDIENCE: "urn:coa:console",
      ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES: "console-backend",
      ENTRY_OIDC_CONSOLE_ADDRESSES: "203.0.113.30",
      ENTRY_OIDC_USERINFO_URL: USERINFO,
    });
    for (const name of [
      "ENTRY_IDP_ORIGIN",
      "ENTRY_OIDC_INTERNAL_JWKS_DOMAINS",
      "ENTRY_OIDC_ONLINE_CHECK",
    ]) {
      expect(env).not.toHaveProperty(name);
    }
    expect(external.identity.issuerUrl).toBe(ISSUER);
    // Everything of the entry that is not about the identity provider is the same as with the bundled one.
    const differing = new Set([
      "ENTRY_IDP_ORIGIN",
      "ENTRY_OIDC_ISSUER",
      "ENTRY_OIDC_JWKS_URI",
      "ENTRY_OIDC_INTERNAL_JWKS_DOMAINS",
      "ENTRY_OIDC_MCP_AUDIENCES",
      "ENTRY_OIDC_CONSOLE_AUDIENCE",
      "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES",
      "ENTRY_OIDC_USERINFO_URL",
    ]);
    const rest = (environment: Record<string, unknown>) =>
      Object.fromEntries(
        Object.entries(environment).filter(([name]) => !differing.has(name)),
      );
    expect(rest(env)).toEqual(rest(entryEnvironment(bundled.template)));
  });

  it("what the provider cannot give is left out, and the entry is told so in so many words", () => {
    // No userinfo address: the console's token is not confirmed online, stated, not implied.
    const unasked = entryEnvironment(
      build({ ...PROVIDER, userinfoUrl: undefined }).template,
    );
    expect(unasked.ENTRY_OIDC_ONLINE_CHECK).toBe("off");
    expect(unasked).not.toHaveProperty("ENTRY_OIDC_USERINFO_URL");
    expect(unasked.ENTRY_OIDC_CONSOLE_AUDIENCE).toBe("urn:coa:console");
    // No client for the console's token: no console token is accepted at all.
    const noConsole = entryEnvironment(
      build({ ...PROVIDER, consoleAuthorizedParty: undefined }).template,
    );
    for (const name of Object.keys(noConsole)) {
      expect(name).not.toMatch(
        /^ENTRY_OIDC_(CONSOLE_|USERINFO_URL|ONLINE_CHECK)/,
      );
    }
    expect(noConsole.ENTRY_OIDC_MCP_AUDIENCES).toBe("mcp-cli-7");
  });

  it("token verifiers get a way out to the provider's keys over HTTPS and nothing else", () => {
    const group = (template: Json) =>
      ofType(template, "AWS::EC2::SecurityGroup").find(([, r]) =>
        /Token verifiers/.test(r.Properties.GroupDescription),
      )![1].Properties;
    expect(group(external.template).SecurityGroupEgress).toEqual([
      expect.objectContaining({
        CidrIp: "0.0.0.0/0",
        IpProtocol: "tcp",
        FromPort: 443,
        ToPort: 443,
      }),
    ]);
    expect(group(external.template).GroupDescription).toMatch(/HTTPS/);
    // Only the characters EC2 takes in a group description (no apostrophe).
    expect(group(external.template).GroupDescription).toMatch(
      /^[a-zA-Z0-9. _\-:/()#,@[\]+=&;{}!$*]+$/,
    );
    // The bundled deployment's group still reaches the key-only listener alone.
    expect(JSON.stringify(group(bundled.template))).not.toContain("0.0.0.0/0");
    expect(group(bundled.template).GroupDescription).toMatch(
      /JWKS-only listener/,
    );
  });

  it("says which provider it is, and names no function, account or secret of one", () => {
    const outputs = external.template.Outputs;
    expect(outputs.IdentityProvider.Value).toBe("external");
    expect(outputs.IssuerUrl.Value).toBe(ISSUER);
    // The callback the provider's administrator registers for the console's client.
    expect(outputs.LaunchpadRedirectUri.Value).toBe(
      "https://203.0.113.20:8443/api/auth/oidc/callback",
    );
    const onlyBundled = [
      "InternalJwksUri",
      "InternalJwksDomain",
      "InitializerFunctionName",
      "DirectoryFunctionName",
      "ApplicationsFunctionName",
      "AdminPasswordSecretName",
      "AdminLoginName",
      "LoginClientSecretPrefix",
    ];
    for (const name of onlyBundled) {
      expect(outputs).not.toHaveProperty(name);
      expect(bundled.template.Outputs).toHaveProperty(name);
    }
    expect(bundled.template.Outputs).not.toHaveProperty("IdentityProvider");
    // The entry, its certificate and the console's certificate are the same in both.
    const shared = Object.keys(bundled.template.Outputs).filter(
      (name) => !onlyBundled.includes(name),
    );
    expect(Object.keys(outputs).sort()).toEqual(
      [...shared, "IdentityProvider"].sort(),
    );
  });
});

describe("identity_provider: which provider a deployment signs in at", () => {
  const kind = (value?: string) =>
    resolveIdentityProviderKind(
      new cdk.App({
        context: value === undefined ? {} : { identity_provider: value },
      }).node,
    );

  it("is the bundled provider unless the deployment says external", () => {
    expect(kind()).toBe("bundled");
    expect(kind("")).toBe("bundled");
    expect(kind("  ")).toBe("bundled");
    expect(kind("bundled")).toBe("bundled");
    expect(kind(" external ")).toBe("external");
  });

  it.each(["External", "keycloak", "none", "true", "generic"])(
    "refuses %s: a misspelt value must not deploy the default",
    (value) => {
      expect(() => kind(value)).toThrow(
        /identity_provider \(SCL_IDENTITY_PROVIDER\) must be "bundled" or "external"/,
      );
    },
  );
});

describe("externalIdpAuthProps — the deployment config as an external provider's settings", () => {
  const withOidc = (change: Record<string, unknown>): SsmConfig => ({
    ...CONFIG,
    oidcSettings: { ...CONFIG.oidcSettings!, ...change },
  });

  it("takes the config as written: the auth stack's props, and the entry's settings", () => {
    const { props, provider } = externalIdpAuthProps(CONFIG, PARAMETER);
    expect(provider).toEqual(PROVIDER);
    expect(props.oidcSettings).toEqual(CONFIG.oidcSettings);
    expect(props.claimsMappings).toEqual(CONFIG.claimsMappings);
  });

  it("the two optional settings are optional: absent, not replaced by a guess", () => {
    const { provider } = externalIdpAuthProps(
      withOidc({ userinfoUrl: undefined, consoleAuthorizedParty: " " }),
      PARAMETER,
    );
    expect(provider).toEqual({
      issuerUrl: ISSUER,
      jwksUri: JWKS,
      mcpClientId: "mcp-cli-7",
      consoleAudience: "urn:coa:console",
    });
  });

  it("without oidcSettings there is nothing to stand in: the provider's values are not ours to derive", () => {
    expect(() => externalIdpAuthProps({}, PARAMETER)).toThrow(
      /\/coa\/config has no oidcSettings, and identity_provider is "external".*cn_deploy_config\.py --external-provider/,
    );
  });

  const refused: [string, SsmConfig, RegExp][] = [
    [
      "a Cognito idpType",
      { ...CONFIG, idpType: IdpType.COGNITO },
      /idpType must be "OIDC"/,
    ],
    [
      "an issuer in clear text",
      withOidc({ issuerUrl: "http://login.example.com/tenant-a" }),
      /issuerUrl must be the provider's issuer/,
    ],
    [
      "an issuer with a trailing slash",
      withOidc({ issuerUrl: `${ISSUER}/` }),
      /issuerUrl must be the provider's issuer/,
    ],
    [
      "an issuer on another port",
      withOidc({ issuerUrl: "https://login.example.com:8443/tenant-a" }),
      /issuerUrl must be the provider's issuer, https on port 443/,
    ],
    [
      "no key address",
      withOidc({ jwksUri: undefined }),
      /jwksUri must be the provider's key address/,
    ],
    [
      "a key address in clear text",
      withOidc({ jwksUri: "http://idp.internal:8081/keys" }),
      /jwksUri must be the provider's key address/,
    ],
    ["no audience", withOidc({ clientId: " " }), /clientId must be/],
    [
      "no client for the MCP proxy",
      withOidc({ mcpClientId: undefined }),
      /mcpClientId must be the MCP proxy's own client/,
    ],
    [
      "one name for both",
      withOidc({ mcpClientId: "urn:coa:console" }),
      /mcpClientId must be the MCP proxy's own client/,
    ],
    ["no group claim", withOidc({ groupClaim: "" }), /groupClaim is missing/],
    [
      "two clients for the console's token",
      withOidc({ consoleAuthorizedParty: "a, b" }),
      /consoleAuthorizedParty must be one client id/,
    ],
    [
      "a userinfo address in clear text",
      withOidc({ userinfoUrl: "http://login.example.com/userinfo" }),
      /userinfoUrl must be https on port 443/,
    ],
    [
      "no group mapped to a role",
      { ...CONFIG, claimsMappings: [] },
      /claimsMappings is missing/,
    ],
  ];
  it.each(refused)("refuses %s", (_name, config, message) => {
    expect(() => externalIdpAuthProps(config, PARAMETER)).toThrow(message);
    expect(() => externalIdpAuthProps(config, PARAMETER)).toThrow(
      /\/coa\/config does not describe an external identity provider/,
    );
  });
});

describe("the whole app with an external identity provider", () => {
  const CONTEXT = { identity_provider: "external" };
  let templates: Record<string, Json>;
  let bundled: Record<string, Json>;

  beforeAll(() => {
    templates = synthAppWithConfig(
      CHINA_REGION,
      CONTEXT,
      CONFIG as unknown as Json,
    );
    bundled = synthApp(CHINA_REGION);
  }, 1_200_000);

  it("has the same stacks, and no word of the bundled provider in any of them", () => {
    expect(Object.keys(templates).sort()).toEqual(Object.keys(bundled).sort());
    for (const [stack, template] of Object.entries(templates)) {
      const text = JSON.stringify(template);
      for (const word of ["/idp/realms", "openid-connect", "idp.coa-dev"]) {
        expect([stack, text.includes(word)]).toEqual([stack, false]);
      }
    }
    expect(JSON.stringify(bundled["coa-dev-identity"])).toContain(
      "/idp/realms/platform",
    );
  });

  /** What the auth stack publishes for the stacks that read their settings from a parameter. */
  const published = (name: string): unknown =>
    Object.values<Json>(templates["coa-dev-auth"].Resources).find(
      (r) =>
        r.Type === "AWS::SSM::Parameter" &&
        r.Properties.Name === `/coa/${name}`,
    )?.Properties.Value;
  /** A value a unit reads from one of those parameters at deploy time. */
  const fromParameter = (value: string) =>
    value.startsWith("${SsmParameterValue");

  it("every verifier compares the issuer and fetches the keys the configuration names", () => {
    const issuers = new Set<string>();
    const keyAddresses = new Set<string>();
    for (const unit of computeUnits(templates)) {
      for (const [name, value] of Object.entries(unit.env)) {
        if (/ISSUER/.test(name)) issuers.add(flat(value));
        if (/JWKS_URI/.test(name)) keyAddresses.add(flat(value));
        // No verifier is told of a domain inside the VPC to fetch keys from in clear text.
        expect([unit.id, name]).not.toEqual([
          unit.id,
          "COA_OIDC_INTERNAL_JWKS_DOMAINS",
        ]);
      }
    }
    // Written into the unit, or read from the auth stack's parameter: the configuration's either way.
    expect([...issuers].filter((v) => !fromParameter(v))).toEqual([ISSUER]);
    expect([...keyAddresses].filter((v) => !fromParameter(v))).toEqual([JWKS]);
    expect(published("issuer")).toBe(ISSUER);
    expect(published("jwks-uri")).toBe(JWKS);
    expect(published("userpool-client-id")).toBe("urn:coa:console");
    expect(published("mcp-client-id")).toBe("mcp-cli-7");
    // The same verifiers exist as with the bundled provider.
    const verifiers = (all: Record<string, Json>) =>
      computeUnits(all)
        .filter((unit) =>
          Object.keys(unit.env).some((name) => /ISSUER/.test(name)),
        )
        .map((unit) => `${unit.stack}/${unit.kind}`)
        .sort();
    expect(verifiers(templates)).toEqual(verifiers(bundled));
    expect(verifiers(templates).length).toBeGreaterThanOrEqual(3);
  });

  it("the group claim and the group mapped to the administrators' role are the configuration's", () => {
    const claims = new Set<string>();
    for (const unit of computeUnits(templates)) {
      if (unit.env.GROUP_CLAIM_NAME !== undefined) {
        claims.add(flat(unit.env.GROUP_CLAIM_NAME));
      }
    }
    expect(claims.size).toBeGreaterThanOrEqual(1);
    expect([...claims].filter((v) => !fromParameter(v))).toEqual(
      [...claims].some((v) => !fromParameter(v)) ? ["roles"] : [],
    );
    expect(published("authentication-group-token-name")).toBe("roles");
    const text = JSON.stringify(templates["coa-dev-authnz"]);
    expect(text).toContain("coa-admins");
    expect(text).not.toContain('"Admin"');
    expect(JSON.stringify(bundled["coa-dev-authnz"])).not.toContain(
      "coa-admins",
    );
  });

  it("without the configuration the synthesis stops, naming what to write and how", () => {
    let message = "";
    try {
      synthApp(CHINA_REGION, CONTEXT);
    } catch (error) {
      message = String((error as { stderr?: Buffer }).stderr ?? error);
    }
    expect(message).toMatch(
      /\/coa\/config has no oidcSettings, and identity_provider is "external"/,
    );
  });

  it("dedicated MCP services are the bundled provider's: asked for here, the synthesis says so", () => {
    let message = "";
    try {
      synthAppWithConfig(
        CHINA_REGION,
        {
          ...CONTEXT,
          mcp_service_identities: JSON.stringify([
            {
              name: "launchpad",
              principal: "6f1c2a4e-0000-4000-8000-00000000abcd",
              callerRoleArn:
                "arn:aws-cn:iam::123456789012:role/launchpad-gateway-role-cn-northwest-1",
            },
          ]),
        },
        CONFIG as unknown as Json,
      );
    } catch (error) {
      message = String((error as { stderr?: Buffer }).stderr ?? error);
    }
    expect(message).toMatch(
      /mcp_service_identities needs the identity provider that is deployed with the product/,
    );
  });
});
