// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";
import { IdpAuthenticationStack } from "../../lib/stacks/foundation";
import { DEFAULT_RESOURCE_PREFIX, DEFAULT_ENV } from "../../lib/constants";

const TEST_CONTEXT = {
  resource_prefix: DEFAULT_RESOURCE_PREFIX,
  env: DEFAULT_ENV,
};

describe("IdpAuthenticationStack (OIDC)", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    template = Template.fromStack(
      new IdpAuthenticationStack(app, "TestAuthOidc", {
        oidcSettings: {
          issuerUrl: "https://dev-123.okta.com/oauth2/default",
          clientId: "0oa1bcdef",
          groupClaim: "groups",
        },
      }),
    );
  });

  test("does NOT create Cognito User Pool", () => {
    template.resourceCountIs("AWS::Cognito::UserPool", 0);
    template.resourceCountIs("AWS::Cognito::UserPoolClient", 0);
  });

  test("stores external issuer in SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/issuer`,
      Value: "https://dev-123.okta.com/oauth2/default",
    });
  });

  test("stores external clientId in SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/userpool-client-id`,
      Value: "0oa1bcdef",
    });
  });

  test("stores external clientId as the MCP client ID in SSM", () => {
    // One client ID serves both the web and the MCP flows (see
    // idp-authentication-stack.ts). serve-stack.ts and mcp-stack.ts both
    // read /mcp-client-id: without this parameter their SSM lookup 404s at
    // deploy time (`Unable to fetch parameters [/mcp-client-id] ...`).
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/mcp-client-id`,
      Value: "0oa1bcdef",
    });
  });

  test("stores group claim in SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/authentication-group-token-name`,
      Value: "groups",
    });
  });

  test("creates no custom resource and no Secrets Manager secret", () => {
    template.resourceCountIs("AWS::SecretsManager::Secret", 0);
    template.resourceCountIs("AWS::CloudFormation::CustomResource", 0);
  });
});

describe("IdpAuthenticationStack (OIDC with jwksUri)", () => {
  test("stores jwksUri in SSM when provided", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const template = Template.fromStack(
      new IdpAuthenticationStack(app, "OidcJwks", {
        oidcSettings: {
          issuerUrl: "https://idp.example.com",
          clientId: "abc123",
          groupClaim: "groups",
          jwksUri: "https://idp.example.com/.well-known/jwks.json",
        },
      }),
    );

    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/jwks-uri`,
      Value: "https://idp.example.com/.well-known/jwks.json",
    });
  });

  test("does NOT create jwks-uri SSM param when jwksUri not provided", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const template = Template.fromStack(
      new IdpAuthenticationStack(app, "OidcNoJwks", {
        oidcSettings: {
          issuerUrl: "https://idp.example.com",
          clientId: "abc123",
          groupClaim: "groups",
        },
      }),
    );

    // Should have 4 SSM params (client-id, mcp-client-id, issuer,
    // group-token-name) but NOT jwks-uri
    template.resourceCountIs("AWS::SSM::Parameter", 4);
  });
});

describe("IdpAuthenticationStack (OIDC missing settings)", () => {
  test("throws when oidcSettings not provided", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    expect(() => new IdpAuthenticationStack(app, "Bad")).toThrow(
      "oidcSettings is required",
    );
  });

  test("throws when OIDC clientId is empty", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    expect(
      () =>
        new IdpAuthenticationStack(app, "EmptyClient", {
          oidcSettings: {
            clientId: "  ",
            issuerUrl: "https://idp.example.com",
          },
        }),
    ).toThrow("OIDC clientId and issuerUrl must be non-empty strings");
  });

  test("throws when OIDC issuerUrl is empty", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    expect(
      () =>
        new IdpAuthenticationStack(app, "EmptyIssuer", {
          oidcSettings: { clientId: "abc123", issuerUrl: "" },
        }),
    ).toThrow("OIDC clientId and issuerUrl must be non-empty strings");
  });

  test.each([undefined, "", "  "])(
    "throws when the group claim is %p: there is no default claim name",
    (groupClaim) => {
      const app = new cdk.App({ context: TEST_CONTEXT });
      expect(
        () =>
          new IdpAuthenticationStack(app, "NoGroupClaim", {
            oidcSettings: {
              clientId: "abc123",
              issuerUrl: "https://idp.example.com",
              groupClaim,
            },
          }),
      ).toThrow("OIDC groupClaim must be a non-empty string");
    },
  );
});

describe("IdpAuthenticationStack (deployment config)", () => {
  const config = {
    oidcSettings: {
      issuerUrl: "https://idp.example.com",
      clientId: "abc123",
      groupClaim: "groups",
    },
    claimsMappings: [{ groupValue: "Admin", mappedRoles: ["platform-admin"] }],
    initialAdminEmail: "admin@example.com",
    bedrockEmbedDimensions: 1024,
  };

  test("fromSsmConfig takes the OIDC settings and the claim mappings, and no other key of the config", () => {
    expect(IdpAuthenticationStack.fromSsmConfig(config)).toEqual({
      oidcSettings: config.oidcSettings,
      claimsMappings: config.claimsMappings,
    });
    expect(IdpAuthenticationStack.fromSsmConfig({})).toEqual({});
  });

  test("the stack exposes the given claim mappings and adds none", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const stack = new IdpAuthenticationStack(
      app,
      "ConfigAuth",
      IdpAuthenticationStack.fromSsmConfig(config),
    );
    expect(stack.initialClaimsMappings).toEqual(config.claimsMappings);
    expect(stack.clientId).toBe("abc123");
    expect(stack.mcpClientId).toBe("abc123");
    expect(stack.issuerUrl).toBe("https://idp.example.com");
  });
});
