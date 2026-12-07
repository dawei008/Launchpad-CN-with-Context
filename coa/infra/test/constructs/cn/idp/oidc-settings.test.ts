// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import {
  IDP_REALM,
  LAUNCHPAD_CLIENT_ID,
  LAUNCHPAD_OIDC_CALLBACK_PATH,
  apiAuthorizerOidcEnvironment,
  assertJwksUri,
  firstAdministrator,
  caCertificatePemFromSsm,
  idpDiscoveryUrl,
  idpInternalJwksUrl,
  idpIssuerUrl,
  idpJwksUrl,
  idpPublicBaseUrl,
  launchpadEndpoint,
  launchpadRedirectUri,
  mcpServerOidcEnvironment,
  oidcCaEnvironment,
  selfHostedClaimsMappings,
  selfHostedOidcSettings,
} from "../../../../lib/constructs/cn/idp";

const ORIGIN = "https://198.51.100.7:8443";
const PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n";

describe("self-hosted identity provider addresses", () => {
  it("builds every URL from the entry origin", () => {
    expect(idpPublicBaseUrl(ORIGIN)).toBe(`${ORIGIN}/idp`);
    expect(idpIssuerUrl(ORIGIN)).toBe(`${ORIGIN}/idp/realms/platform`);
    expect(idpDiscoveryUrl(ORIGIN)).toBe(
      `${ORIGIN}/idp/realms/platform/.well-known/openid-configuration`,
    );
    expect(idpJwksUrl(ORIGIN)).toBe(
      `${ORIGIN}/idp/realms/platform/protocol/openid-connect/certs`,
    );
  });

  it("starts the issuer with the entry contract's prefix and never ends it with a slash", () => {
    expect(idpIssuerUrl(ORIGIN).startsWith(`${ORIGIN}/idp`)).toBe(true);
    expect(idpIssuerUrl(ORIGIN).endsWith("/")).toBe(false);
  });

  it.each([
    `${ORIGIN}/`,
    `${ORIGIN}/idp`,
    "http://198.51.100.7:8443",
    "198.51.100.7:8443",
  ])("rejects %s as an entry origin", (bad) => {
    expect(() => idpIssuerUrl(bad)).toThrow(/entryOrigin must be/);
  });
});

describe("the first administrator: a login name, an e-mail, or both", () => {
  it("a login name alone is enough; an e-mail alone stays what it was", () => {
    expect(firstAdministrator("admin", undefined)).toEqual({
      username: "admin",
    });
    expect(firstAdministrator(" Admin ", "")).toEqual({ username: "admin" });
    expect(firstAdministrator(undefined, "Owner@Example.com")).toEqual({
      email: "owner@example.com",
    });
    expect(firstAdministrator("admin", "owner@example.com")).toEqual({
      username: "admin",
      email: "owner@example.com",
    });
    expect(firstAdministrator("ops.lead-1_a", undefined).username).toBe(
      "ops.lead-1_a",
    );
  });

  it("neither is refused, naming both settings", () => {
    for (const [username, email] of [
      [undefined, undefined],
      ["", "  "],
    ] as const) {
      expect(() => firstAdministrator(username, email)).toThrow(
        /idp_admin_username, SCL_IDP_ADMIN_USERNAME[\s\S]*idp_admin_email, SCL_IDP_ADMIN_EMAIL/,
      );
    }
  });

  it("a login name in the e-mail setting is refused at synth, with where it belongs", () => {
    expect(() => firstAdministrator(undefined, "admin")).toThrow(
      /idp_admin_email \(SCL_IDP_ADMIN_EMAIL\) must be an e-mail address, got "admin"[\s\S]*idp_admin_username/,
    );
  });

  it.each([
    "ad",
    "-admin",
    "admin!",
    "ad min",
    "a".repeat(33),
    "admin/x",
    "管理员",
  ])("refuses %j as a login name", (bad) => {
    expect(() => firstAdministrator(bad, undefined)).toThrow(
      /idp_admin_username \(SCL_IDP_ADMIN_USERNAME\) must be/,
    );
  });
});

describe("the realm is the environment's, not one product's", () => {
  it("has one fixed name that names no product and is not the administration realm", () => {
    expect(IDP_REALM).toBe("platform");
    expect(IDP_REALM).not.toMatch(/coa|launchpad/);
    expect(IDP_REALM).not.toBe("master");
  });

  it("is in every URL, and no function takes another name", () => {
    expect(idpIssuerUrl(ORIGIN)).toBe(`${ORIGIN}/idp/realms/platform`);
    expect(idpDiscoveryUrl(ORIGIN)).toBe(
      `${ORIGIN}/idp/realms/platform/.well-known/openid-configuration`,
    );
    expect(idpJwksUrl(ORIGIN)).toBe(
      `${ORIGIN}/idp/realms/platform/protocol/openid-connect/certs`,
    );
    expect(idpInternalJwksUrl("http://idp.coa.local:8081")).toBe(
      "http://idp.coa.local:8081/idp/realms/platform/protocol/openid-connect/certs",
    );
    for (const build of [
      idpIssuerUrl,
      idpDiscoveryUrl,
      idpJwksUrl,
      idpInternalJwksUrl,
    ]) {
      expect(build).toHaveLength(1);
    }
    // A caller that passes a realm (plain JavaScript, a cast) gets the fixed one.
    const settings = selfHostedOidcSettings(ORIGIN, {
      realm: "lab",
    } as Parameters<typeof selfHostedOidcSettings>[1]);
    expect(settings.issuerUrl).toBe(`${ORIGIN}/idp/realms/platform`);
  });
});

describe("the Launchpad client of the shared realm", () => {
  const LAUNCHPAD = "https://198.51.100.8:8443";

  it("has one redirect URI: the Launchpad back end's callback under the Launchpad origin", () => {
    expect(LAUNCHPAD_CLIENT_ID).toBe("launchpad-web");
    expect(LAUNCHPAD_OIDC_CALLBACK_PATH).toBe("/api/auth/oidc/callback");
    expect(launchpadRedirectUri(LAUNCHPAD)).toBe(
      "https://198.51.100.8:8443/api/auth/oidc/callback",
    );
    // Not under the entry: the two products have an address each.
    expect(launchpadRedirectUri(LAUNCHPAD).startsWith(ORIGIN)).toBe(false);
  });

  it("its address and port are read from its origin, for the identity provider's egress rule", () => {
    expect(launchpadEndpoint(LAUNCHPAD)).toEqual({
      ipAddress: "198.51.100.8",
      port: 8443,
    });
    expect(launchpadEndpoint("https://203.0.113.7:443")).toEqual({
      ipAddress: "203.0.113.7",
      port: 443,
    });
    for (const bad of [
      "https://console.example.com:8443",
      "https://198.51.100.8",
      "https://198.51.100.8:0",
      "https://198.51.100.8:65536",
      "https://198.51.100.999:8443",
      "https://198.51.100.8:8443/x",
      "http://198.51.100.8:8443",
      "",
    ]) {
      expect(() => launchpadEndpoint(bad)).toThrow(/launchpadOrigin must be/);
    }
  });

  it.each([
    `${LAUNCHPAD}/`,
    `${LAUNCHPAD}/api/auth/oidc/callback`,
    "http://198.51.100.8:8443",
    "198.51.100.8:8443",
  ])("rejects %s as a Launchpad origin", (bad) => {
    expect(() => launchpadRedirectUri(bad)).toThrow(/launchpadOrigin must be/);
  });
});

describe("config values for SSM /{prefix}/config", () => {
  it("always sets groupClaim, because the authentication stack refuses a config without one", () => {
    expect(selfHostedOidcSettings(ORIGIN)).toEqual({
      issuerUrl: `${ORIGIN}/idp/realms/platform`,
      // Not a client: the audience of the token the Launchpad console's back end forwards.
      clientId: "coa-console",
      // The one public client: the MCP proxy's.
      mcpClientId: "coa-mcp-cli",
      groupClaim: "groups",
    });
  });

  it("includes jwksUri only when one is given", () => {
    expect(selfHostedOidcSettings(ORIGIN)).not.toHaveProperty("jwksUri");
    expect(
      selfHostedOidcSettings(ORIGIN, { jwksUri: idpJwksUrl(ORIGIN) }).jwksUri,
    ).toBe(`${ORIGIN}/idp/realms/platform/protocol/openid-connect/certs`);
  });

  it("maps the admin group to platform-admin", () => {
    expect(selfHostedClaimsMappings()).toEqual([
      { groupValue: "Admin", mappedRoles: ["platform-admin"] },
    ]);
    expect(selfHostedClaimsMappings("Owners")[0].groupValue).toBe("Owners");
  });
});

describe("verifier environment", () => {
  it("is empty when nothing is configured, so a commercial deployment is unchanged", () => {
    expect(apiAuthorizerOidcEnvironment({})).toEqual({});
    expect(mcpServerOidcEnvironment({})).toEqual({});
    expect(oidcCaEnvironment({})).toEqual({});
  });

  it("hands jwksUri to each verifier under the name it reads", () => {
    const jwksUri = idpJwksUrl(ORIGIN);
    expect(apiAuthorizerOidcEnvironment({ jwksUri })).toEqual({
      JWKS_URI: jwksUri,
    });
    expect(mcpServerOidcEnvironment({ jwksUri })).toEqual({
      JWT_JWKS_URI: jwksUri,
    });
    expect(oidcCaEnvironment({ jwksUri })).toEqual({});
  });

  it("accepts the internal JWKS address only together with its private namespace", () => {
    const jwksUri =
      "http://idp.coa.local:8081/idp/realms/platform/protocol/openid-connect/certs";
    expect(
      apiAuthorizerOidcEnvironment({
        jwksUri,
        internalJwksDomain: "coa.local",
      }),
    ).toEqual({
      JWKS_URI: jwksUri,
      COA_OIDC_INTERNAL_JWKS_DOMAINS: "coa.local",
    });
    expect(
      mcpServerOidcEnvironment({ jwksUri, internalJwksDomain: "coa.local" }),
    ).toEqual({
      JWT_JWKS_URI: jwksUri,
      COA_OIDC_INTERNAL_JWKS_DOMAINS: "coa.local",
    });
    expect(() => apiAuthorizerOidcEnvironment({ jwksUri })).toThrow(
      /plain http/,
    );
  });

  it.each([
    "https://login.example.com/keys",
    "http://localhost:8081/certs",
    "http://10.0.3.4:8081/certs",
    "http://172.31.0.9/certs",
    "http://192.168.1.1/certs",
  ])("accepts %s without a namespace", (uri) => {
    expect(() => assertJwksUri(uri)).not.toThrow();
  });

  it.each([
    "http://login.example.com/keys",
    "http://198.51.100.7:8443/certs",
    "http://172.32.0.1/certs",
    "http://idp.coa.local.evil.test/certs",
    "http://evilcoa.local/certs",
    "ftp://10.0.0.1/certs",
    "not a url",
  ])("rejects %s", (uri) => {
    expect(() => assertJwksUri(uri, "coa.local")).toThrow(/jwksUri/);
  });

  it("leaves a deploy-time jwksUri to the runtime check", () => {
    const stack = new cdk.Stack(new cdk.App(), "T");
    const token = cdk.Fn.join("", [
      "http://",
      cdk.Fn.ref("AWS::Region"),
      "/certs",
    ]);
    expect(cdk.Token.isUnresolved(token)).toBe(true);
    expect(() => assertJwksUri(token)).not.toThrow();
    expect(stack).toBeDefined();
  });

  it("hands the CA certificate to every verifier", () => {
    const trust = { jwksUri: idpJwksUrl(ORIGIN), caCertificatePem: PEM };
    expect(apiAuthorizerOidcEnvironment(trust).COA_OIDC_CA_BUNDLE_PEM).toBe(
      PEM,
    );
    expect(mcpServerOidcEnvironment(trust).COA_OIDC_CA_BUNDLE_PEM).toBe(PEM);
    expect(oidcCaEnvironment(trust)).toEqual({ COA_OIDC_CA_BUNDLE_PEM: PEM });
  });

  it("reads the CA certificate from SSM at deploy time", () => {
    const stack = new cdk.Stack(new cdk.App(), "S");
    const value = caCertificatePemFromSsm(stack, "/coa/entry/ca-certificate");
    expect(cdk.Token.isUnresolved(value)).toBe(true);
    const parameters = stack.node
      .findAll()
      .filter((c): c is cdk.CfnParameter => c instanceof cdk.CfnParameter);
    expect(parameters).toHaveLength(1);
    expect(parameters[0].type).toBe("AWS::SSM::Parameter::Value<String>");
    expect(parameters[0].default).toBe("/coa/entry/ca-certificate");
  });
});
