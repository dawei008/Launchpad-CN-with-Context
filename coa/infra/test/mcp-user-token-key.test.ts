// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The key a user's access token is sealed under for a service runtime
 * (docs/cn/interfaces/mcp-service-identity.md §3a, "A token sealed for this
 * runtime"): the configuration, and who the synthesized key policy lets do
 * what. The policy is the whole of it - the runtime's role has no KMS
 * statement of its own - so it is read here statement by statement.
 */

import * as cdk from "aws-cdk-lib";
import { AGENT_ACCESS_WRITABLE_ATTRIBUTES } from "../lib/stacks/services/mcp-stack";
import { DeploymentSwitches } from "../lib/utils/deployment-switches";
import { resolveMcpServiceIdentities } from "../lib/utils/mcp-service-identity";
import {
  CHINA_REGION,
  actionsOf,
  flat,
  policyStatements,
  resourcesOfType,
  synthAppByImageBuild,
  type Json,
} from "./utils/synth-app";

const PRINCIPAL = "6f1c2a4e-0000-4000-8000-00000000abcd";
const CALLER =
  "arn:aws-cn:iam::123456789012:role/launchpad-gateway-role-cn-northwest-1";
const SEALER =
  "arn:aws-cn:iam::123456789012:role/launchpad-cn-ops-cn-northwest-1-dev";
const ALIAS = "alias/launchpad-coa-user-token-dev";
const IDENTITY = {
  name: "launchpad",
  principal: PRINCIPAL,
  callerRoleArn: CALLER,
};
const WITH_KEY = {
  ...IDENTITY,
  userTokenSealerRoleArn: SEALER,
  userTokenKeyAlias: ALIAS,
};
const CHINA = { partition: "aws-cn" } as unknown as DeploymentSwitches;
// Every way of USING a key, as opposed to administering it.
const USES =
  /^kms:(Encrypt|Decrypt|ReEncrypt.*|GenerateDataKey.*|GenerateMac|VerifyMac|Sign|Verify|DeriveSharedSecret|CreateGrant|RetireGrant|\*)$/;

function resolve(value: unknown) {
  const app = new cdk.App({ context: { mcp_service_identities: value } });
  return resolveMcpServiceIdentities(app, CHINA);
}

describe("the user-token key of a service identity: the configuration", () => {
  it("is absent unless the identity names who seals", () => {
    expect(resolve([IDENTITY])[0].userTokenKey).toBeUndefined();
    expect("userTokenKey" in resolve([IDENTITY])[0]).toBe(false);
  });

  it("takes the sealer's role and the alias together", () => {
    expect(resolve([WITH_KEY])[0].userTokenKey).toEqual({
      sealerRoleArn: SEALER,
      alias: ALIAS,
    });
  });

  it.each([
    ["the role alone", { userTokenSealerRoleArn: SEALER }, /userTokenKeyAlias/],
    ["the alias alone", { userTokenKeyAlias: ALIAS }, /userTokenSealerRoleArn/],
    [
      "a session, not a role",
      {
        userTokenKeyAlias: ALIAS,
        userTokenSealerRoleArn:
          "arn:aws-cn:sts::123456789012:assumed-role/launchpad-cn-ops/i-0123",
      },
      /userTokenSealerRoleArn/,
    ],
    [
      "a pattern",
      {
        userTokenKeyAlias: ALIAS,
        userTokenSealerRoleArn: "arn:aws-cn:iam::123456789012:role/*",
      },
      /userTokenSealerRoleArn/,
    ],
    [
      "the account",
      {
        userTokenKeyAlias: ALIAS,
        userTokenSealerRoleArn: "arn:aws-cn:iam::123456789012:root",
      },
      /userTokenSealerRoleArn/,
    ],
    [
      "a role of another partition",
      {
        userTokenKeyAlias: ALIAS,
        userTokenSealerRoleArn: SEALER.replace("aws-cn", "aws"),
      },
      /partition "aws"/,
    ],
    [
      "an alias of AWS's own",
      { userTokenSealerRoleArn: SEALER, userTokenKeyAlias: "alias/aws/ssm" },
      /userTokenKeyAlias/,
    ],
    [
      "a key id for an alias",
      {
        userTokenSealerRoleArn: SEALER,
        userTokenKeyAlias: "11111111-2222-4333-8444-555555555555",
      },
      /userTokenKeyAlias/,
    ],
    [
      "an alias with a space",
      { userTokenSealerRoleArn: SEALER, userTokenKeyAlias: "alias/a b" },
      /userTokenKeyAlias/,
    ],
  ])("refuses %s", (_what, extra, message) => {
    expect(() => resolve([{ ...IDENTITY, ...extra }])).toThrow(message);
  });

  it("refuses two identities under one alias: a key is one identity's", () => {
    expect(() =>
      resolve([
        WITH_KEY,
        {
          ...WITH_KEY,
          name: "second",
          principal: PRINCIPAL.replace("abcd", "abce"),
        },
      ]),
    ).toThrow(/share a userTokenKeyAlias/);
  });
});

describe("the user-token key of a service identity: the stack", () => {
  let without: Record<string, Json>;
  let withKey: Record<string, Json>;

  beforeAll(() => {
    without = synthAppByImageBuild(CHINA_REGION, {
      mcp_service_identities: JSON.stringify([IDENTITY]),
    });
    withKey = synthAppByImageBuild(CHINA_REGION, {
      mcp_service_identities: JSON.stringify([WITH_KEY]),
    });
  }, 1_200_000);

  const mcp = (templates: Record<string, Json>): Json =>
    templates["coa-dev-mcp"];
  const serviceRuntime = (templates: Record<string, Json>): [string, Json] => {
    const found = Object.entries<Json>(mcp(templates).Resources).filter(
      ([, r]) =>
        r.Type === "AWS::BedrockAgentCore::Runtime" &&
        r.Properties.EnvironmentVariables.MCP_SERVICE_PRINCIPAL,
    );
    expect(found).toHaveLength(1);
    return found[0];
  };
  const theKey = (): [string, Json] => {
    const found = Object.entries<Json>(mcp(withKey).Resources).filter(
      ([, r]) => r.Type === "AWS::KMS::Key",
    );
    expect(found).toHaveLength(1);
    return found[0];
  };

  it("an identity that names no sealer gets no key, no alias and no variable", () => {
    expect(resourcesOfType(mcp(without), "AWS::KMS::Key")).toHaveLength(0);
    expect(resourcesOfType(mcp(without), "AWS::KMS::Alias")).toHaveLength(0);
    const [, runtime] = serviceRuntime(without);
    expect(
      runtime.Properties.EnvironmentVariables.MCP_SERVICE_USER_TOKEN_KEYS,
    ).toBeUndefined();
  });

  it("naming one changes the mcp stack only: a key, its alias, a parameter, one variable of the service runtime", () => {
    // (the authnz stack's seed records carry the moment of their synthesis:
    // any two syntheses differ there)
    const changed = Object.keys(withKey).filter(
      (stack) =>
        stack !== "coa-dev-authnz" &&
        JSON.stringify(withKey[stack]) !== JSON.stringify(without[stack]),
    );
    expect(changed).toEqual(["coa-dev-mcp"]);
    const before = mcp(without).Resources;
    const after = mcp(withKey).Resources;
    const added = Object.keys(after).filter((id) => !(id in before));
    expect(added.map((id) => after[id].Type).sort()).toEqual([
      "AWS::KMS::Alias",
      "AWS::KMS::Key",
      "AWS::SSM::Parameter",
    ]);
    const [runtimeId] = serviceRuntime(withKey);
    const different = Object.keys(before).filter(
      (id) => JSON.stringify(before[id]) !== JSON.stringify(after[id]),
    );
    expect(different).toEqual([runtimeId]);
    const { MCP_SERVICE_USER_TOKEN_KEYS: _key, ...rest } =
      after[runtimeId].Properties.EnvironmentVariables;
    expect(rest).toEqual(before[runtimeId].Properties.EnvironmentVariables);
  });

  it("the runtime is told its key by ARN, and so is whoever reads the parameter", () => {
    const [keyId] = theKey();
    const [, runtime] = serviceRuntime(withKey);
    const arn = { "Fn::GetAtt": [keyId, "Arn"] };
    expect(
      runtime.Properties.EnvironmentVariables.MCP_SERVICE_USER_TOKEN_KEYS,
    ).toEqual(arn);
    const parameter = resourcesOfType(mcp(withKey), "AWS::SSM::Parameter").find(
      (p) => String(p.Properties.Name).endsWith("/user-token-key-arn"),
    )!;
    expect(parameter.Properties.Name).toBe(
      "/coa/mcp/service/launchpad/user-token-key-arn",
    );
    expect(parameter.Properties.Value).toEqual(arn);
    expect(parameter.Properties.Type).toBe("String");
  });

  it("is a symmetric key that rotates and goes with the stack", () => {
    const [keyId, key] = theKey();
    expect(key.Properties).toMatchObject({
      KeySpec: "SYMMETRIC_DEFAULT",
      KeyUsage: "ENCRYPT_DECRYPT",
      EnableKeyRotation: true,
      PendingWindowInDays: 7,
    });
    expect(key.DeletionPolicy).toBeUndefined();
    expect(key.UpdateReplacePolicy).toBeUndefined();
    const alias = resourcesOfType(mcp(withKey), "AWS::KMS::Alias")[0];
    expect(alias.Properties).toEqual({
      AliasName: ALIAS,
      TargetKeyId: { "Fn::GetAtt": [keyId, "KeyId"] },
    });
  });

  describe("the key policy", () => {
    const statements = (): Json[] => theKey()[1].Properties.KeyPolicy.Statement;
    const bySid = (sid: string): Json =>
      statements().find((s) => s.Sid === sid)!;
    const account = {
      AWS: "arn:${AWS::Partition}:iam::${AWS::AccountId}:root",
    };
    const principal = (statement: Json) => ({
      AWS: flat(statement.Principal.AWS),
    });

    it("has three statements, all Allow, none with a wildcard action or NotAction / NotPrincipal", () => {
      expect(statements().map((s) => s.Sid)).toEqual([
        "AccountAdministersTheKey",
        "TheServiceRuntimeDecrypts",
        "TheConsoleHostEncrypts",
      ]);
      for (const statement of statements()) {
        expect(statement.Effect).toBe("Allow");
        expect(statement.NotAction).toBeUndefined();
        expect(statement.NotPrincipal).toBeUndefined();
        for (const action of actionsOf(statement)) {
          expect(action).not.toContain("*");
          expect(action).toMatch(/^kms:[A-Za-z]+$/);
        }
      }
    });

    it("gives the account the administration of the key and no use of it", () => {
      const admin = bySid("AccountAdministersTheKey");
      expect(principal(admin)).toEqual(account);
      expect(admin.Condition).toBeUndefined();
      const actions = actionsOf(admin);
      expect(actions.filter((action) => USES.test(action))).toEqual([]);
      // the policy can be rewritten (or the key would be unmanageable), the key
      // disabled at once, and - a symmetric key - rotated
      for (const needed of [
        "kms:PutKeyPolicy",
        "kms:DisableKey",
        "kms:EnableKeyRotation",
        "kms:RotateKeyOnDemand",
        "kms:ListKeyRotations",
        "kms:ScheduleKeyDeletion",
        "kms:CreateAlias",
        "kms:DeleteAlias",
        "kms:TagResource",
      ]) {
        expect(actions).toContain(needed);
      }
      expect(new Set(actions).size).toBe(actions.length);
    });

    it("lets the service runtime's own role, named, decrypt for the one use", () => {
      const decrypt = bySid("TheServiceRuntimeDecrypts");
      const [, runtime] = serviceRuntime(withKey);
      expect(decrypt.Principal).toEqual({ AWS: runtime.Properties.RoleArn });
      expect(decrypt.Principal.AWS["Fn::GetAtt"]).toBeDefined();
      expect(decrypt.Action).toBe("kms:Decrypt");
      expect(decrypt.Condition).toEqual({
        StringEquals: { "kms:EncryptionContext:lp:use": "coa-user-token/1" },
      });
    });

    it("lets the account's IAM policies give encryption to the console host's role and nobody else", () => {
      const encrypt = bySid("TheConsoleHostEncrypts");
      expect(principal(encrypt)).toEqual(account);
      expect(encrypt.Action).toBe("kms:Encrypt");
      expect(encrypt.Condition).toEqual({
        ArnEquals: { "aws:PrincipalArn": SEALER },
        StringEquals: { "kms:EncryptionContext:lp:use": "coa-user-token/1" },
      });
    });

    it("so decryption is in no statement the account's IAM policies could use", () => {
      const delegated = statements().filter((s) =>
        flat(s.Principal.AWS).endsWith(":root"),
      );
      expect(delegated.flatMap(actionsOf).filter((a) => USES.test(a))).toEqual([
        "kms:Encrypt",
      ]);
    });
  });

  it("no role of the app has a KMS statement for it: the key policy is the whole of who may use the key", () => {
    const granted = policyStatements(withKey).filter(({ statement }) =>
      actionsOf(statement).some((action) =>
        /^kms:(Decrypt|Encrypt)$/.test(action),
      ),
    );
    const before = policyStatements(without).filter(({ statement }) =>
      actionsOf(statement).some((action) =>
        /^kms:(Decrypt|Encrypt)$/.test(action),
      ),
    );
    expect(granted.map((g) => `${g.stack} ${g.id}`)).toEqual(
      before.map((g) => `${g.stack} ${g.id}`),
    );
    const [, runtime] = serviceRuntime(withKey);
    const roleId = runtime.Properties.RoleArn["Fn::GetAtt"][0];
    const own = policyStatements({ "coa-dev-mcp": mcp(withKey) }).filter(
      ({ roles }) => roles.includes(roleId),
    );
    expect(
      own
        .flatMap(({ statement }) => actionsOf(statement))
        .filter((a) => a.startsWith("kms:")),
    ).toEqual([]);
  });

  it("neither the service runtime nor the function that opens data domains can write which form of token is taken", () => {
    // `userTokenForm` of the control item is an operator's to write: a runtime
    // that could write it could go back to taking clear tokens.
    const [, runtime] = serviceRuntime(withKey);
    const roleId = runtime.Properties.RoleArn["Fn::GetAtt"][0];
    const writes = policyStatements({ "coa-dev-mcp": mcp(withKey) }).filter(
      ({ roles, statement }) =>
        roles.includes(roleId) &&
        actionsOf(statement).some((action) =>
          /^dynamodb:(?!GetItem|Query|BatchGetItem)/.test(action),
        ),
    );
    expect(writes).toHaveLength(1);
    expect(actionsOf(writes[0].statement)).toEqual(["dynamodb:UpdateItem"]);
    expect(
      writes[0].statement.Condition["ForAllValues:StringEquals"][
        "dynamodb:Attributes"
      ],
    ).toEqual(["pk", "sk", "calls", "expiresAt"]);
    expect(AGENT_ACCESS_WRITABLE_ATTRIBUTES).not.toContain("userTokenForm");
  });
});
