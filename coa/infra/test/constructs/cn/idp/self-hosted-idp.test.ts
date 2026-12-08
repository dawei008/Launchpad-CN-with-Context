// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as fs from "fs";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as servicediscovery from "aws-cdk-lib/aws-servicediscovery";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Match, Template } from "aws-cdk-lib/assertions";
import {
  DEFAULT_ENV,
  DEFAULT_RESOURCE_PREFIX,
} from "../../../../lib/constants";
import {
  IDP_REALM,
  SelfHostedIdp,
  SelfHostedIdpProps,
} from "../../../../lib/constructs/cn/idp";
import {
  CONSOLE_ADMIN_GROUP,
  idpDatabaseIdentifier,
} from "../../../../lib/constructs/cn/idp/self-hosted-idp";

const ENTRY_ORIGIN = "https://198.51.100.7:8443";
const LAUNCHPAD_ORIGIN = "https://198.51.100.8:8443";
const NAME = `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-idp`;

type Resource = { Type: string; Properties: Record<string, any> } & Record<
  string,
  any
>;

const mk = (
  overrides: Partial<SelfHostedIdpProps> = {},
  region = "cn-northwest-1",
  after?: (idp: SelfHostedIdp, stack: cdk.Stack, vpc: ec2.Vpc) => void,
) => {
  const app = new cdk.App({
    context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: DEFAULT_ENV },
  });
  const stack = new cdk.Stack(app, "IdpTestStack", {
    env: { account: "123456789012", region },
  });
  const vpc = new ec2.Vpc(stack, "Vpc", { maxAzs: 2, natGateways: 1 });
  const namespace = new servicediscovery.PrivateDnsNamespace(stack, "Ns", {
    name: "coa.local",
    vpc,
  });
  const idp = new SelfHostedIdp(stack, "Idp", {
    vpc,
    entryOrigin: ENTRY_ORIGIN,
    launchpadOrigin: LAUNCHPAD_ORIGIN,
    initialAdminEmail: "admin@example.com",
    cloudMapNamespace: namespace,
    ...overrides,
  });
  after?.(idp, stack, vpc);
  const template = Template.fromStack(stack);
  const resources = template.toJSON().Resources as Record<string, Resource>;
  const ofType = (type: string) =>
    Object.entries(resources).filter(([, r]) => r.Type === type);
  return { idp, stack, template, resources, ofType };
};

const containerOf = (
  resources: Record<string, Resource>,
  name = "keycloak",
) => {
  const taskDef = Object.values(resources).find(
    (r) => r.Type === "AWS::ECS::TaskDefinition",
  )!;
  return (taskDef.Properties.ContainerDefinitions as { Name: string }[]).find(
    (c) => c.Name === name,
  ) as unknown as {
    Environment: { Name: string; Value: unknown }[];
    Secrets: { Name: string; ValueFrom: unknown }[];
    HealthCheck: { Command: string[] };
    PortMappings: { ContainerPort: number }[];
  };
};

describe("SelfHostedIdp", () => {
  describe("no public exposure", () => {
    it("has no security-group ingress from the internet", () => {
      const { ofType } = mk();
      const groups = ofType("AWS::EC2::SecurityGroup");
      expect(groups.length).toBeGreaterThanOrEqual(3);
      for (const [, group] of groups) {
        for (const rule of group.Properties.SecurityGroupIngress ?? []) {
          expect(rule.CidrIp).toBeUndefined();
          expect(rule.CidrIpv6).toBeUndefined();
        }
      }
      for (const [, rule] of ofType("AWS::EC2::SecurityGroupIngress")) {
        expect(rule.Properties.CidrIp).toBeUndefined();
        expect(rule.Properties.CidrIpv6).toBeUndefined();
        expect(rule.Properties.SourceSecurityGroupId).toBeDefined();
      }
    });

    it("admits only the initializer to the service until allowFrom is called", () => {
      const { ofType, stack, idp } = mk();
      const serviceGroup = stack.resolve(idp.securityGroup.securityGroupId);
      const toService = ofType("AWS::EC2::SecurityGroupIngress").filter(
        ([, r]) =>
          JSON.stringify(r.Properties.GroupId) === JSON.stringify(serviceGroup),
      );
      expect(toService).toHaveLength(1);
      expect(toService[0][1].Properties).toMatchObject({
        IpProtocol: "tcp",
        FromPort: 8080,
        ToPort: 8080,
        Description: "Initializer to the identity provider admin API",
      });
    });

    it("allowFrom admits a caller on the HTTP port only", () => {
      const { ofType, stack, idp } = mk({}, "cn-northwest-1", (i, s, vpc) => {
        const entry = new ec2.SecurityGroup(s, "EntrySG", { vpc });
        i.allowFrom(entry);
      });
      const serviceGroup = stack.resolve(idp.securityGroup.securityGroupId);
      const fromEntry = ofType("AWS::EC2::SecurityGroupIngress").filter(
        ([, r]) =>
          JSON.stringify(r.Properties.GroupId) ===
            JSON.stringify(serviceGroup) &&
          r.Properties.Description === "Entry service to the identity provider",
      );
      expect(fromEntry).toHaveLength(1);
      expect(fromEntry[0][1].Properties).toMatchObject({
        FromPort: 8080,
        ToPort: 8080,
      });
    });

    it("admits token verifiers to the JWKS-only port and never to the main port", () => {
      const { ofType, stack, idp } = mk({}, "cn-northwest-1", (i, s, vpc) => {
        i.allowFrom(new ec2.SecurityGroup(s, "EntrySG", { vpc }));
        i.allowJwksFrom(new ec2.SecurityGroup(s, "AuthorizerSG", { vpc }));
        i.allowJwksFrom(new ec2.SecurityGroup(s, "McpSG", { vpc }));
      });
      const serviceGroup = JSON.stringify(
        stack.resolve(idp.securityGroup.securityGroupId),
      );
      const source = (r: Resource) =>
        JSON.stringify(r.Properties.SourceSecurityGroupId);
      const toService = ofType("AWS::EC2::SecurityGroupIngress")
        .map(([, r]) => r)
        .filter((r) => JSON.stringify(r.Properties.GroupId) === serviceGroup);
      const mainPort = toService.filter((r) => r.Properties.FromPort === 8080);
      const jwksPort = toService.filter((r) => r.Properties.FromPort === 8081);
      // Two distinct sets of rules: {initializer, entry} on 8080, the verifiers on 8081.
      expect(mainPort).toHaveLength(2);
      expect(jwksPort).toHaveLength(2);
      expect(toService).toHaveLength(4);
      for (const rule of jwksPort) {
        expect(rule.Properties.ToPort).toBe(8081);
        expect(rule.Properties.Description).toBe(
          "Token verifier to the JWKS-only listener",
        );
        expect(source(rule)).toMatch(/AuthorizerSG|McpSG/);
      }
      for (const rule of mainPort) {
        expect(rule.Properties.ToPort).toBe(8080);
        expect(source(rule)).not.toMatch(/AuthorizerSG|McpSG/);
      }
    });

    it("runs a JWKS-only listener beside Keycloak, pointed at it on localhost", () => {
      const { resources } = mk();
      const listener = containerOf(resources, "jwks") as unknown as {
        Essential: boolean;
        PortMappings: { ContainerPort: number }[];
        Environment: { Name: string; Value: string }[];
        Secrets?: unknown[];
      };
      expect(listener.Essential).toBe(true);
      expect(listener.PortMappings).toEqual([
        expect.objectContaining({ ContainerPort: 8081 }),
      ]);
      expect(
        Object.fromEntries(listener.Environment.map((e) => [e.Name, e.Value])),
      ).toEqual({
        JWKS_LISTEN_PORT: "8081",
        JWKS_UPSTREAM: "127.0.0.1:8080",
      });
      expect(listener.Secrets).toBeUndefined();
    });

    it("runs the task without a public IP in private subnets", () => {
      const { template } = mk();
      template.hasResourceProperties("AWS::ECS::Service", {
        DesiredCount: 1,
        NetworkConfiguration: {
          AwsvpcConfiguration: { AssignPublicIp: "DISABLED" },
        },
        DeploymentConfiguration: Match.objectLike({
          MinimumHealthyPercent: 0,
          MaximumPercent: 100,
        }),
      });
    });

    it("creates no load balancer, no public database and no Elastic IP of its own", () => {
      const { template, ofType } = mk();
      template.resourceCountIs("AWS::ElasticLoadBalancingV2::LoadBalancer", 0);
      template.hasResourceProperties("AWS::RDS::DBInstance", {
        PubliclyAccessible: false,
      });
      // The only Elastic IP in the test stack is the VPC's NAT gateway.
      expect(ofType("AWS::EC2::EIP")).toHaveLength(1);
    });

    it("exposes only the application port from the container, not the management port", () => {
      const { resources } = mk();
      expect(containerOf(resources).PortMappings).toEqual([
        expect.objectContaining({ ContainerPort: 8080 }),
      ]);
    });
  });

  describe("storage", () => {
    it("encrypts the database and keeps backups", () => {
      const { template } = mk();
      template.hasResourceProperties("AWS::RDS::DBInstance", {
        Engine: "postgres",
        EngineVersion: "16",
        StorageEncrypted: true,
        DBInstanceClass: "db.t4g.micro",
        BackupRetentionPeriod: 7,
        MultiAZ: false,
        DBName: "keycloak",
      });
    });

    it("admits only the identity provider task to the database", () => {
      const { ofType, stack, idp } = mk();
      const dbIngress = ofType("AWS::EC2::SecurityGroupIngress").filter(
        ([, r]) =>
          r.Properties.Description === "Identity provider to its database",
      );
      expect(dbIngress).toHaveLength(1);
      expect(
        JSON.stringify(dbIngress[0][1].Properties.SourceSecurityGroupId),
      ).toEqual(
        JSON.stringify(stack.resolve(idp.securityGroup.securityGroupId)),
      );
    });

    it("keeps the database by default, with its subnet group, its password and its backups", () => {
      const { template } = mk();
      template.hasResource("AWS::RDS::DBInstance", {
        DeletionPolicy: "RetainExceptOnCreate",
        UpdateReplacePolicy: "Retain",
        Properties: {
          // Not in the template: a protected instance cannot be deleted by the
          // rollback of a failed first creation, which would leave the stack in
          // ROLLBACK_FAILED with a database whose password the rollback deleted.
          // scripts/cn_data_protection.py turns it on once the stack exists.
          DeletionProtection: Match.absent(),
          DeleteAutomatedBackups: false,
          BackupRetentionPeriod: 7,
        },
      });
      // A kept instance still uses its subnet group, and the generated
      // password is the only way into it.
      template.hasResource("AWS::RDS::DBSubnetGroup", {
        DeletionPolicy: "RetainExceptOnCreate",
      });
      const secrets = Object.values(
        template.findResources("AWS::SecretsManager::Secret"),
      );
      expect(secrets).toHaveLength(3);
      for (const secret of secrets) {
        expect(secret.DeletionPolicy).toBe("RetainExceptOnCreate");
        expect(secret.UpdateReplacePolicy).toBe("Retain");
      }
    });

    it("deletes the database and its secrets with the stack when the caller says so", () => {
      const { template } = mk({ removalPolicy: cdk.RemovalPolicy.DESTROY });
      template.hasResource("AWS::RDS::DBInstance", {
        DeletionPolicy: "Delete",
        Properties: { DeletionProtection: false, DeleteAutomatedBackups: true },
      });
      for (const secret of Object.values(
        template.findResources("AWS::SecretsManager::Secret"),
      )) {
        expect(secret.DeletionPolicy).toBe("Delete");
      }
    });

    it("a plain RETAIN from the caller leaves deletion protection out of the template as well", () => {
      // The instance construct would turn it on by itself for RETAIN.
      const { template } = mk({ removalPolicy: cdk.RemovalPolicy.RETAIN });
      template.hasResource("AWS::RDS::DBInstance", {
        DeletionPolicy: "Retain",
        Properties: { DeletionProtection: Match.absent() },
      });
    });

    it("names the instance after the deployment, so a second one cannot be created next to a kept one", () => {
      const { template } = mk();
      template.hasResourceProperties("AWS::RDS::DBInstance", {
        DBInstanceIdentifier: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-idp`,
      });
    });

    it("refuses at synth a deployment name Amazon RDS would not take as an identifier", () => {
      const node = (prefix: string, env: string) =>
        new cdk.Stack(
          new cdk.App({ context: { resource_prefix: prefix, env } }),
          "S",
        );
      expect(idpDatabaseIdentifier(node("coa3", "v3"))).toBe("coa3-v3-idp");
      for (const [prefix, env] of [
        ["9coa", "v3"], // starts with a digit
        ["coa", "a-"], // two hyphens in a row
        ["coa_2", "v3"], // an underscore
        ["c".repeat(40), "e".repeat(30)], // longer than 63
      ]) {
        expect(() => idpDatabaseIdentifier(node(prefix, env))).toThrow(
          /which Amazon RDS refuses/,
        );
      }
    });
  });

  describe("secrets", () => {
    it("passes credentials to the container as secrets, never as environment values", () => {
      const { resources } = mk();
      const container = containerOf(resources);
      expect(container.Secrets.map((s) => s.Name).sort()).toEqual([
        "KC_BOOTSTRAP_ADMIN_CLIENT_SECRET",
        "KC_DB_PASSWORD",
        "KC_DB_USERNAME",
      ]);
      for (const variable of container.Environment) {
        expect(variable.Name).not.toMatch(/PASSWORD|SECRET|TOKEN/);
        expect(JSON.stringify(variable.Value)).not.toContain(
          "resolve:secretsmanager",
        );
      }
    });

    it("gives the initializer secret ARNs, not secret values", () => {
      const { ofType } = mk();
      const [, fn] = ofType("AWS::Lambda::Function").find(
        ([, r]) => r.Properties.FunctionName === `${NAME}-init`,
      )!;
      const variables = fn.Properties.Environment.Variables as Record<
        string,
        unknown
      >;
      expect(JSON.stringify(variables)).not.toContain("resolve:secretsmanager");
      for (const [name, value] of Object.entries(variables)) {
        // The three prefixes are names under which the function stores what it
        // generates; every other secret-related variable is an ARN.
        if (
          /PASSWORD|SECRET/.test(name) &&
          name !== "IDP_USER_SECRET_PREFIX" &&
          name !== "IDP_LOGIN_SECRET_PREFIX" &&
          name !== "IDP_SERVICE_SECRET_PREFIX"
        ) {
          expect(name).toMatch(/_ARN$/);
          expect(value).toEqual({ Ref: expect.any(String) });
        }
      }
      expect(variables.IDP_USER_SECRET_PREFIX).toBe(`${NAME}/users/`);
      expect(variables.IDP_LOGIN_SECRET_PREFIX).toBe(`${NAME}/login/`);
      expect(variables.IDP_SERVICE_SECRET_PREFIX).toBe(`${NAME}/service/`);
      expect(variables.IDP_ADMIN_PASSWORD_SECRET_ARN).toBeDefined();
      expect(variables.IDP_BOOTSTRAP_SECRET_ARN).toBeDefined();
    });

    it("generates the bootstrap secret and the first admin's password", () => {
      const { template } = mk();
      template.hasResourceProperties("AWS::SecretsManager::Secret", {
        Name: `${NAME}/bootstrap-admin`,
        GenerateSecretString: Match.objectLike({ PasswordLength: 48 }),
      });
      template.hasResourceProperties("AWS::SecretsManager::Secret", {
        Name: `${NAME}/initial-admin-password`,
        GenerateSecretString: Match.objectLike({
          PasswordLength: 24,
          ExcludePunctuation: true,
        }),
      });
    });

    it("lets the initializer write only under its own three prefixes: users' passwords, login clients' and service identities' credentials", () => {
      const { ofType } = mk();
      const statements = ofType("AWS::IAM::Policy").flatMap(
        ([, p]) => p.Properties.PolicyDocument.Statement as any[],
      );
      const write = statements.filter((s) =>
        ([] as string[])
          .concat(s.Action)
          .includes("secretsmanager:CreateSecret"),
      );
      expect(write).toHaveLength(3);
      for (const [statement, prefix] of [
        [write[0], "users"],
        [write[1], "login"],
        [write[2], "service"],
      ] as const) {
        expect(statement.Action).toEqual([
          "secretsmanager:CreateSecret",
          "secretsmanager:PutSecretValue",
          "secretsmanager:DeleteSecret",
        ]);
        expect(statement.Resource).toEqual({
          "Fn::Join": [
            "",
            [
              "arn:",
              { Ref: "AWS::Partition" },
              `:secretsmanager:cn-northwest-1:123456789012:secret:${NAME}/${prefix}/*`,
            ],
          ],
        });
      }
    });

    it("lets the initializer read and update the control item of a service identity, and nothing else in that table", () => {
      const { ofType } = mk();
      const statements = ofType("AWS::IAM::Policy").flatMap(
        ([, p]) => p.Properties.PolicyDocument.Statement as any[],
      );
      const table = statements.filter((s) =>
        ([] as string[])
          .concat(s.Action)
          .some((action) => action.startsWith("dynamodb:")),
      );
      expect(table).toHaveLength(1);
      expect(table[0].Action).toEqual([
        "dynamodb:GetItem",
        "dynamodb:UpdateItem",
      ]);
      expect(table[0].Resource).toEqual({
        "Fn::Join": [
          "",
          [
            "arn:",
            { Ref: "AWS::Partition" },
            ":dynamodb:cn-northwest-1:123456789012:table/coa-dev-mcp-service-calls",
          ],
        ],
      });
      expect(table[0].Condition).toEqual({
        "ForAllValues:StringLike": { "dynamodb:LeadingKeys": ["SERVICE#*"] },
      });
      const [, fn] = ofType("AWS::Lambda::Function").find(
        ([, r]) => r.Properties.FunctionName === `${NAME}-init`,
      )!;
      expect(fn.Properties.Environment.Variables.IDP_SERVICE_RATE_TABLE).toBe(
        "coa-dev-mcp-service-calls",
      );
    });
  });

  describe("configuration", () => {
    it("derives the issuer and the config values from the entry origin", () => {
      const { idp } = mk();
      expect(idp.issuerUrl).toBe(
        "https://198.51.100.7:8443/idp/realms/platform",
      );
      expect(idp.oidcSettings).toEqual({
        issuerUrl: "https://198.51.100.7:8443/idp/realms/platform",
        clientId: "coa-console",
        mcpClientId: "coa-mcp-cli",
        groupClaim: "groups",
        jwksUri:
          "http://idp.coa.local:8081/idp/realms/platform/protocol/openid-connect/certs",
      });
      expect(idp.internalJwksUri).toBe(idp.oidcSettings.jwksUri);
      expect(idp.internalJwksDomain).toBe("coa.local");
      expect(idp.claimsMappings).toEqual([
        { groupValue: "Admin", mappedRoles: ["platform-admin"] },
      ]);
      expect(idp.internalOrigin).toBe("http://idp.coa.local:8080");
      expect(idp.userSecretPrefix).toBe(`${NAME}/users/`);
    });

    it("fixes Keycloak's public base URL and trusts forwarded headers from the VPC only", () => {
      const { resources, stack } = mk();
      const env = Object.fromEntries(
        containerOf(resources).Environment.map((e) => [e.Name, e.Value]),
      );
      expect(env.KC_HOSTNAME).toBe("https://198.51.100.7:8443/idp");
      expect(env.KC_HTTP_ENABLED).toBe("true");
      expect(env.KC_HTTP_PORT).toBe("8080");
      expect(env.KC_HTTP_MANAGEMENT_PORT).toBe("9000");
      expect(env.KC_PROXY_HEADERS).toBe("xforwarded");
      expect(env.KC_PROXY_TRUSTED_ADDRESSES).toEqual(
        stack.resolve((stack.node.findChild("Vpc") as ec2.Vpc).vpcCidrBlock),
      );
      expect(env.KC_DB_URL_PROPERTIES).toBe("?sslmode=require");
      expect(env.KC_BOOTSTRAP_ADMIN_CLIENT_ID).toBe("coa-idp-bootstrap");
    });

    it("accepts a deploy-time entry origin (Elastic IP reference)", () => {
      const { resources } = mk({}, "cn-northwest-1");
      expect(containerOf(resources)).toBeDefined();
      const app = new cdk.App({
        context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: DEFAULT_ENV },
      });
      const stack = new cdk.Stack(app, "TokenStack", {
        env: { account: "123456789012", region: "cn-northwest-1" },
      });
      const vpc = new ec2.Vpc(stack, "Vpc", { maxAzs: 2 });
      const eip = new ec2.CfnEIP(stack, "EntryIp", { domain: "vpc" });
      const idp = new SelfHostedIdp(stack, "Idp", {
        vpc,
        entryOrigin: `https://${eip.attrPublicIp}:8443`,
        launchpadOrigin: LAUNCHPAD_ORIGIN,
        initialAdminEmail: "admin@example.com",
        cloudMapNamespace: new servicediscovery.PrivateDnsNamespace(
          stack,
          "Ns",
          {
            name: "coa.local",
            vpc,
          },
        ),
      });
      expect(stack.resolve(idp.issuerUrl)).toEqual({
        "Fn::Join": [
          "",
          [
            "https://",
            { "Fn::GetAtt": ["EntryIp", "PublicIp"] },
            ":8443/idp/realms/platform",
          ],
        ],
      });
    });

    it("hands the Launchpad origin to the initializer: environment, custom-resource property and redirect URI", () => {
      const { idp, resources, ofType } = mk();
      expect(idp.launchpadRedirectUri).toBe(
        "https://198.51.100.8:8443/api/auth/oidc/callback",
      );
      const [[, initializer]] = ofType("AWS::Lambda::Function").filter(
        ([, r]) => r.Properties.Handler === "handler.handler",
      );
      expect(initializer.Properties.Environment.Variables).toMatchObject({
        IDP_ENTRY_ORIGIN: ENTRY_ORIGIN,
        IDP_LAUNCHPAD_ORIGIN: LAUNCHPAD_ORIGIN,
        IDP_LAUNCHPAD_CLIENT_ID: "launchpad-web",
      });
      // A changed origin re-runs the initializer, like a changed entry origin.
      const [[, initialization]] = ofType("Custom::CoaIdpInitialization");
      expect(initialization.Properties).toMatchObject({
        EntryOrigin: ENTRY_ORIGIN,
        LaunchpadOrigin: LAUNCHPAD_ORIGIN,
      });
      // Keycloak's own public base stays the entry's: the Launchpad origin is a client's, not the issuer's.
      const hostname = containerOf(resources).Environment.find(
        (e) => e.Name === "KC_HOSTNAME",
      );
      expect(hostname?.Value).toBe(`${ENTRY_ORIGIN}/idp`);
      expect(idp.issuerUrl).toBe(`${ENTRY_ORIGIN}/idp/realms/platform`);
    });

    it("rejects a Launchpad origin with a path, a trailing slash or plain HTTP", () => {
      for (const bad of [
        "https://198.51.100.8:8443/",
        "https://198.51.100.8:8443/api/auth/oidc/callback",
        "http://198.51.100.8:8443",
      ]) {
        expect(() => mk({ launchpadOrigin: bad })).toThrow(
          /launchpadOrigin must be/,
        );
      }
    });

    it("rejects an entry origin with a path, a trailing slash or plain HTTP", () => {
      for (const bad of [
        "https://198.51.100.7:8443/",
        "https://198.51.100.7:8443/idp",
        "http://198.51.100.7:8443",
      ]) {
        expect(() => mk({ entryOrigin: bad })).toThrow(/entryOrigin must be/);
      }
    });

    it("checks health on the management port under the path prefix", () => {
      const { resources } = mk();
      const command = containerOf(resources).HealthCheck.Command;
      expect(command.slice(0, 3)).toEqual(["CMD", "bash", "-c"]);
      expect(command[3]).toContain("/dev/tcp/127.0.0.1/9000");
      expect(command[3]).toContain("GET /idp/health/ready HTTP/1.1");
    });

    it("registers the service in Cloud Map as idp.<namespace>", () => {
      const { template } = mk();
      template.hasResourceProperties("AWS::ServiceDiscovery::Service", {
        Name: "idp",
        DnsConfig: Match.objectLike({
          DnsRecords: [{ Type: "A", TTL: 10 }],
        }),
      });
    });

    it("keeps the task and initializer logs for one month", () => {
      const { template } = mk();
      template.hasResourceProperties("AWS::Logs::LogGroup", {
        LogGroupName: `/ecs/${NAME}`,
        RetentionInDays: 30,
      });
      template.hasResourceProperties("AWS::Logs::LogGroup", {
        LogGroupName: `/aws/lambda/${NAME}-init`,
        RetentionInDays: 30,
      });
    });
  });

  describe("the read-only function", () => {
    const functions = (ofType: (type: string) => [string, Resource][]) => {
      const all = ofType("AWS::Lambda::Function");
      const find = (handler: string) =>
        all.find(([, f]) => f.Properties.Handler === handler)!;
      return {
        initializer: find("handler.handler"),
        directory: find("handler.directory_handler"),
      };
    };
    /** Statements of the policies attached to the role a function runs as. */
    const statementsOf = (
      ofType: (type: string) => [string, Resource][],
      fn: Resource,
    ) => {
      const roleId = fn.Properties.Role["Fn::GetAtt"][0] as string;
      return {
        roleId,
        statements: ofType("AWS::IAM::Policy")
          .filter(([, p]) =>
            (p.Properties.Roles as { Ref: string }[]).some(
              (r) => r.Ref === roleId,
            ),
          )
          .flatMap(([, p]) => p.Properties.PolicyDocument.Statement as any[]),
      };
    };

    it("is the initializer's code behind another entry point, with only what get-user takes", () => {
      const { ofType, idp, stack } = mk();
      const { initializer, directory } = functions(ofType);
      expect(directory[1].Properties).toMatchObject({
        FunctionName: `${NAME}-directory`,
        Runtime: "python3.12",
        Handler: "handler.directory_handler",
        Timeout: 30,
      });
      expect(stack.resolve(idp.directoryFunction.functionName)).toEqual({
        Ref: directory[0],
      });
      expect(directory[1].Properties.Code).toEqual(
        initializer[1].Properties.Code,
      );
      expect(directory[1].Properties.VpcConfig).toEqual(
        initializer[1].Properties.VpcConfig,
      );
      // No password secret, no prefix it could write under, nothing of the administrator's.
      expect(
        Object.keys(directory[1].Properties.Environment.Variables).sort(),
      ).toEqual([
        "IDP_BOOTSTRAP_CLIENT_ID",
        "IDP_BOOTSTRAP_SECRET_ARN",
        "IDP_ENTRY_ORIGIN",
        "IDP_INTERNAL_URL",
      ]);
      expect(directory[1].Properties.Environment.Variables).toMatchObject({
        IDP_INTERNAL_URL: "http://idp.coa.local:8080/idp",
        IDP_ENTRY_ORIGIN: ENTRY_ORIGIN,
      });
    });

    it("runs as a role of its own that reads the bootstrap credential and can write nothing", () => {
      const { ofType } = mk();
      const { initializer, directory } = functions(ofType);
      const own = statementsOf(ofType, directory[1]);
      const admin = statementsOf(ofType, initializer[1]);
      expect(own.roleId).not.toBe(admin.roleId);
      const actions = own.statements.flatMap((s) =>
        ([] as string[]).concat(s.Action),
      );
      expect(actions.sort()).toEqual([
        "secretsmanager:DescribeSecret",
        "secretsmanager:GetSecretValue",
      ]);
      // One secret, by reference: the bootstrap credential the initializer reads too.
      const [bootstrapId] = ofType("AWS::SecretsManager::Secret").find(
        ([, s]) => s.Properties.Name === `${NAME}/bootstrap-admin`,
      )!;
      expect(own.statements.map((s) => s.Resource)).toEqual([
        { Ref: bootstrapId },
      ]);
      // What the administration function may do and this one may not.
      const adminActions = admin.statements.flatMap((s) =>
        ([] as string[]).concat(s.Action),
      );
      for (const action of [
        "secretsmanager:CreateSecret",
        "secretsmanager:PutSecretValue",
        "secretsmanager:DeleteSecret",
        "dynamodb:UpdateItem",
      ]) {
        expect(adminActions).toContain(action);
        expect(actions).not.toContain(action);
      }
      // Its role's managed policies: the two every function in a VPC gets (its
      // log and its network interfaces), exactly what the initializer's role has.
      const managed = (roleId: string) =>
        JSON.stringify(
          ofType("AWS::IAM::Role").find(([id]) => id === roleId)![1].Properties
            .ManagedPolicyArns,
        ).match(/service-role\/[A-Za-z]+/g);
      expect(managed(own.roleId)).toEqual([
        "service-role/AWSLambdaBasicExecutionRole",
        "service-role/AWSLambdaVPCAccessExecutionRole",
      ]);
      expect(managed(own.roleId)).toEqual(managed(admin.roleId));
      const [, role] = ofType("AWS::IAM::Role").find(
        ([id]) => id === own.roleId,
      )!;
      expect(role.Properties.Policies).toBeUndefined();
    });

    it("is no custom resource's service token and nothing in the stack invokes it", () => {
      const { ofType, resources } = mk();
      const { directory } = functions(ofType);
      const others = Object.entries(resources).filter(
        ([id, r]) =>
          id !== directory[0] &&
          JSON.stringify(r).includes(`"${directory[0]}"`),
      );
      expect(others.map(([, r]) => r.Type)).toEqual([]);
      // The one permission in the stack is the schedule's, on the applications function.
      expect(
        ofType("AWS::Lambda::Permission").filter(([, p]) =>
          JSON.stringify(p).includes(`"${directory[0]}"`),
        ),
      ).toEqual([]);
    });

    it("keeps its log for one month", () => {
      const { template } = mk();
      template.hasResourceProperties("AWS::Logs::LogGroup", {
        LogGroupName: `/aws/lambda/${NAME}-directory`,
        RetentionInDays: 30,
      });
    });
  });

  describe("the applications function", () => {
    // The data service's account-grants function, addressed by its fixed name:
    // it is in a stack deployed after this one, so nothing here refers to it.
    const GRANTS_FUNCTION = `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-account-grants`;
    const grantsFunctionArn = {
      "Fn::Join": [
        "",
        [
          "arn:",
          { Ref: "AWS::Partition" },
          `:lambda:cn-northwest-1:123456789012:function:${GRANTS_FUNCTION}`,
        ],
      ],
    };
    const built = (overrides: Partial<SelfHostedIdpProps> = {}) => {
      const { stack, idp, resources, ofType } = mk(overrides);
      const find = (handler: string) =>
        ofType("AWS::Lambda::Function").find(
          ([, f]) => f.Properties.Handler === handler,
        )!;
      return {
        stack,
        idp,
        resources,
        ofType,
        initializer: find("handler.handler"),
        applications: find("handler.applications_handler"),
      };
    };
    const statementsOf = (
      ofType: (type: string) => [string, Resource][],
      fn: Resource,
    ) => {
      const roleId = fn.Properties.Role["Fn::GetAtt"][0] as string;
      return {
        roleId,
        statements: ofType("AWS::IAM::Policy")
          .filter(([, p]) =>
            (p.Properties.Roles as { Ref: string }[]).some(
              (r) => r.Ref === roleId,
            ),
          )
          .flatMap(([, p]) => p.Properties.PolicyDocument.Statement as any[]),
      };
    };

    it("is the initializer's code behind its own entry point, with the provider's address and the limits", () => {
      const { stack, idp, initializer, applications } = built();
      expect(applications[1].Properties).toMatchObject({
        FunctionName: `${NAME}-applications`,
        Runtime: "python3.12",
        Handler: "handler.applications_handler",
        Timeout: 60,
      });
      expect(stack.resolve(idp.applicationsFunction.functionName)).toEqual({
        Ref: applications[0],
      });
      expect(applications[1].Properties.Code).toEqual(
        initializer[1].Properties.Code,
      );
      expect(applications[1].Properties.VpcConfig).toEqual(
        initializer[1].Properties.VpcConfig,
      );
      // No password secret, no prefix it could write under, no console origin.
      // The first administrator's login name only, so that the function can
      // refuse to delete that account whatever it looks like at the provider.
      expect(
        Object.keys(applications[1].Properties.Environment.Variables).sort(),
      ).toEqual([
        "IDP_ADMIN_GROUP",
        "IDP_ADMIN_USERNAME",
        "IDP_APPLICATION_GROUPS",
        "IDP_BOOTSTRAP_CLIENT_ID",
        "IDP_BOOTSTRAP_SECRET_ARN",
        "IDP_ENTRY_ORIGIN",
        "IDP_GRANTS_FUNCTION",
        "IDP_INTERNAL_URL",
      ]);
      expect(applications[1].Properties.Environment.Variables).toMatchObject({
        IDP_ADMIN_GROUP: "Admin",
        IDP_ADMIN_USERNAME:
          initializer[1].Properties.Environment.Variables.IDP_ADMIN_USERNAME ??
          initializer[1].Properties.Environment.Variables.IDP_ADMIN_EMAIL,
        IDP_APPLICATION_GROUPS: "launchpad-users",
      });
      expect(initializer[1].Properties.Environment.Variables).toMatchObject({
        IDP_APPLICATION_GROUPS: "launchpad-users",
      });
    });

    it("is given no number of applications that may wait and no age at which one is deleted", () => {
      // That an administrator approves is the only rule: nothing in the stack
      // names a limit, and neither function is told one.
      const { ofType } = built();
      for (const [, fn] of ofType("AWS::Lambda::Function")) {
        const names = Object.keys(fn.Properties.Environment?.Variables ?? {});
        expect(
          names.filter((name) => /APPLICATION_(LIMIT|TTL|SWEEP)/.test(name)),
        ).toEqual([]);
      }
    });

    it("runs as a role of its own that reads the bootstrap credential, may ask the data service's grants function, and can write nothing in AWS", () => {
      const { ofType, initializer, applications } = built();
      const own = statementsOf(ofType, applications[1]);
      const admin = statementsOf(ofType, initializer[1]);
      expect(own.roleId).not.toBe(admin.roleId);
      const actions = own.statements.flatMap((s) =>
        ([] as string[]).concat(s.Action),
      );
      expect(actions.sort()).toEqual([
        "lambda:InvokeFunction",
        "secretsmanager:DescribeSecret",
        "secretsmanager:GetSecretValue",
      ]);
      const [bootstrapId] = ofType("AWS::SecretsManager::Secret").find(
        ([, s]) => s.Properties.Name === `${NAME}/bootstrap-admin`,
      )!;
      // The one function of the data service it invokes, by its fixed name:
      // no table, no key, no other function.
      expect(own.statements.map((s) => s.Resource)).toEqual([
        { Ref: bootstrapId },
        grantsFunctionArn,
      ]);
      const [, role] = ofType("AWS::IAM::Role").find(
        ([id]) => id === own.roleId,
      )!;
      expect(role.Properties.Policies).toBeUndefined();
      expect(
        JSON.stringify(role.Properties.ManagedPolicyArns).match(
          /service-role\/[A-Za-z]+/g,
        ),
      ).toEqual([
        "service-role/AWSLambdaBasicExecutionRole",
        "service-role/AWSLambdaVPCAccessExecutionRole",
      ]);
    });

    it("is told the grants function's name, and so is the initializer, with the same single permission", () => {
      const { ofType, initializer, applications } = built();
      for (const fn of [applications[1], initializer[1]]) {
        expect(fn.Properties.Environment.Variables.IDP_GRANTS_FUNCTION).toBe(
          GRANTS_FUNCTION,
        );
        const invokes = statementsOf(ofType, fn).statements.filter((s) =>
          ([] as string[])
            .concat(s.Action)
            .some((a) => a.startsWith("lambda:")),
        );
        expect(invokes).toEqual([
          {
            Action: "lambda:InvokeFunction",
            Effect: "Allow",
            Resource: grantsFunctionArn,
          },
        ]);
      }
      // The read-only function ends no account: it is told nothing and may invoke nothing.
      const [, directory] = ofType("AWS::Lambda::Function").find(
        ([, f]) => f.Properties.FunctionName === `${NAME}-directory`,
      )!;
      expect(
        directory.Properties.Environment.Variables.IDP_GRANTS_FUNCTION,
      ).toBeUndefined();
      expect(
        statementsOf(ofType, directory)
          .statements.flatMap((s) => ([] as string[]).concat(s.Action))
          .filter((a) => a.startsWith("lambda:")),
      ).toEqual([]);
    });

    it("is invoked by a schedule with the one action that takes no argument and deletes nothing, and by nothing else in the stack", () => {
      const { ofType, applications } = built();
      const rules = ofType("AWS::Events::Rule");
      expect(rules).toHaveLength(1);
      expect(rules[0][1].Properties).toMatchObject({
        Name: `${NAME}-applications-check`,
        ScheduleExpression: "rate(15 minutes)",
        State: "ENABLED",
      });
      const [target] = rules[0][1].Properties.Targets;
      expect(target.Arn).toEqual({ "Fn::GetAtt": [applications[0], "Arn"] });
      expect(JSON.parse(target.Input)).toEqual({
        action: "check-applications",
      });
      // Nothing in the stack clears applications out: no rule is named for it.
      expect(JSON.stringify(rules)).not.toMatch(/sweep|[Dd]eletes/);
      expect(target.RetryPolicy).toEqual({ MaximumRetryAttempts: 0 });
      const permissions = ofType("AWS::Lambda::Permission");
      expect(permissions).toHaveLength(1);
      expect(permissions[0][1].Properties).toMatchObject({
        Action: "lambda:InvokeFunction",
        FunctionName: { "Fn::GetAtt": [applications[0], "Arn"] },
        Principal: "events.amazonaws.com",
        SourceArn: { "Fn::GetAtt": [rules[0][0], "Arn"] },
      });
    });

    it("names the console administrators' group as the initializer does", () => {
      const initializer = fs.readFileSync(
        path.join(__dirname, "../../../../../idp/init/idp_init.py"),
        "utf8",
      );
      expect(initializer).toContain(
        `CONSOLE_ADMIN_GROUP = "${CONSOLE_ADMIN_GROUP}"`,
      );
    });

    it("takes the deployment's own groups", () => {
      const { applications } = built({
        applicationGroups: ["launchpad-users", "trial"],
      });
      const variables = applications[1].Properties.Environment.Variables;
      expect(variables).toMatchObject({
        IDP_APPLICATION_GROUPS: "launchpad-users,trial",
      });
    });

    it.each([
      [{ applicationGroups: ["Admin"] }],
      [{ applicationGroups: ["launchpad-users", "Admin"] }],
      [{ applicationGroups: ["launchpad-admins"] }],
      [{ applicationGroups: ["two words"] }],
    ])("refuses %j at synth", (props) => {
      expect(() => mk(props)).toThrow(/applicationGroups/);
    });
  });

  describe("initializer", () => {
    it("runs in the VPC with the values the realm is built from", () => {
      const { template } = mk({
        extraRedirectUris: ["http://localhost:5173/authenticate/"],
      });
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: `${NAME}-init`,
        Runtime: "python3.12",
        Handler: "handler.handler",
        Timeout: 600,
        VpcConfig: Match.objectLike({ SubnetIds: Match.anyValue() }),
        Environment: {
          Variables: Match.objectLike({
            IDP_INTERNAL_URL: "http://idp.coa.local:8080/idp",
            IDP_ENTRY_ORIGIN: ENTRY_ORIGIN,
            IDP_CLIENT_ID: "coa-mcp-cli",
            IDP_ADMIN_GROUP: "Admin",
            IDP_ADMIN_EMAIL: "admin@example.com",
            IDP_USER_SECRET_PREFIX: `${NAME}/users/`,
            IDP_LOGIN_SECRET_PREFIX: `${NAME}/login/`,
            IDP_EXTRA_REDIRECT_URIS: "http://localhost:5173/authenticate/",
          }),
        },
      });
    });

    it("cannot read back what it wrote for a login client: every read in the stack names one secret of the stack", () => {
      const { ofType, idp } = mk();
      expect(idp.loginSecretPrefix).toBe(`${NAME}/login/`);
      const statements = ofType("AWS::IAM::Policy").flatMap(
        ([, p]) => p.Properties.PolicyDocument.Statement as any[],
      );
      const reads = statements.filter((s) =>
        ([] as string[])
          .concat(s.Action)
          .some((action) => action === "secretsmanager:GetSecretValue"),
      );
      // The task reads its database and bootstrap secrets, the initializer the
      // bootstrap secret and the first administrator's password: by reference,
      // never by a name prefix.
      expect(reads.length).toBeGreaterThan(0);
      for (const statement of reads) {
        expect(statement.Resource).toEqual({ Ref: expect.any(String) });
      }
      const onLoginSecrets = statements.filter((s) =>
        JSON.stringify(s.Resource).includes(`${NAME}/login/`),
      );
      expect(onLoginSecrets).toHaveLength(1);
      expect(onLoginSecrets[0].Action).toEqual([
        "secretsmanager:CreateSecret",
        "secretsmanager:PutSecretValue",
        "secretsmanager:DeleteSecret",
      ]);
    });

    it("uses no provider framework: the python function is the service token, with a bounded wait", () => {
      const { ofType, stack, idp } = mk();
      const [[, initialization]] = ofType("Custom::CoaIdpInitialization");
      expect(initialization.Properties.ServiceToken).toEqual(
        stack.resolve(idp.initializerFunction.functionArn),
      );
      expect(initialization.Properties.ServiceTimeout).toBe("900");
      const runtimes = ofType("AWS::Lambda::Function").map(
        ([, f]) => f.Properties.Runtime,
      );
      // The initializer, the read-only function and the applications function: the same code, the same runtime.
      expect(runtimes).toEqual(["python3.12", "python3.12", "python3.12"]);
    });

    it("is a custom resource that waits for the service and re-runs when its inputs change", () => {
      const { ofType, stack, idp } = mk();
      const [[, initialization]] = ofType("Custom::CoaIdpInitialization");
      expect(initialization.Properties).toMatchObject({
        EntryOrigin: ENTRY_ORIGIN,
        AdminEmail: "admin@example.com",
        AdminGroup: "Admin",
        ExtraRedirectUris: [],
        InitializerCode: expect.stringMatching(/^[0-9a-f]{64}$/),
      });
      const serviceId = stack.getLogicalId(
        idp.service.node.defaultChild as cdk.CfnElement,
      );
      expect(initialization.DependsOn).toContain(serviceId);

      const other = mk({ initialAdminEmail: "owner@example.com" });
      const [[, changed]] = other.ofType("Custom::CoaIdpInitialization");
      expect(changed.Properties.AdminEmail).toBe("owner@example.com");
    });
  });

  describe("back-channel logout to the Launchpad console", () => {
    const serviceGroup = (resources: Record<string, Resource>) =>
      Object.values(resources).find(
        (r) =>
          r.Type === "AWS::EC2::SecurityGroup" &&
          /identity provider task/.test(r.Properties.GroupDescription),
      )!;

    it("lets the task out to AWS endpoints on 443 and to the console's one address and port, nowhere else", () => {
      const { resources, ofType } = mk();
      const group = serviceGroup(resources);
      const egress = (
        group.Properties.SecurityGroupEgress as {
          CidrIp: string;
          FromPort: number;
          ToPort: number;
          IpProtocol: string;
        }[]
      ).map((rule) => ({
        to: rule.CidrIp,
        ports: [rule.FromPort, rule.ToPort],
        protocol: rule.IpProtocol,
      }));
      expect(egress).toEqual([
        { to: "0.0.0.0/0", ports: [443, 443], protocol: "tcp" },
        { to: "198.51.100.8/32", ports: [8443, 8443], protocol: "tcp" },
      ]);
      // The database rule is the only egress that is a resource of its own, and it names a group, not an address.
      for (const [, rule] of ofType("AWS::EC2::SecurityGroupEgress")) {
        expect(rule.Properties.CidrIp).toBeUndefined();
      }
    });

    it("follows the console's address and port", () => {
      const { resources } = mk({
        launchpadOrigin: "https://203.0.113.77:9443",
      });
      expect(serviceGroup(resources).Properties.SecurityGroupEgress).toEqual(
        expect.arrayContaining([
          expect.objectContaining({
            CidrIp: "203.0.113.77/32",
            FromPort: 9443,
            ToPort: 9443,
          }),
        ]),
      );
      expect(
        JSON.stringify(serviceGroup(resources).Properties.SecurityGroupEgress),
      ).not.toContain("198.51.100.8");
    });

    it.each([
      "https://console.example.com:8443",
      "https://198.51.100.8",
      "https://198.51.100.256:8443",
      "https://198.51.100.8:70000",
      "https://198.51.100.8:8443/",
      "http://198.51.100.8:8443",
    ])(
      "refuses %s: the rule needs one IPv4 address and a port",
      (launchpadOrigin) => {
        expect(() => mk({ launchpadOrigin })).toThrow(
          /launchpadOrigin must be/,
        );
      },
    );

    it("refuses an origin that is only known at deploy time", () => {
      expect(() =>
        mk({ launchpadOrigin: cdk.Lazy.string({ produce: () => "x" }) }),
      ).toThrow(/launchpadOrigin must be/);
    });

    it("trusts no extra authority until one is named", () => {
      const { resources } = mk();
      const keycloak = containerOf(resources);
      expect(keycloak.Secrets.map((s) => s.Name)).not.toContain(
        "KC_TRUSTED_CA_PEM",
      );
      expect(keycloak.Environment.map((e) => e.Name)).not.toContain(
        "KC_TRUSTED_CA_FINGERPRINT",
      );
    });

    it("hands the named authority's certificate to Keycloak as a value read at start, and rolls the task when the authority changes", () => {
      const { resources, ofType, stack } = mk(
        {},
        "cn-northwest-1",
        (idp, s) => {
          const parameter = new ssm.StringParameter(s, "Ca", {
            parameterName: "/coa/dev/entry/ca-certificate",
            stringValue: "-----BEGIN CERTIFICATE-----",
          });
          idp.trustCertificateAuthority(parameter, "AA:BB:CC");
          expect(() =>
            idp.trustCertificateAuthority(parameter, "AA:BB:CC"),
          ).toThrow(/set once/);
        },
      );
      const keycloak = containerOf(resources);
      const secret = keycloak.Secrets.find(
        (s) => s.Name === "KC_TRUSTED_CA_PEM",
      )!;
      const [[parameterId]] = ofType("AWS::SSM::Parameter");
      expect(JSON.stringify(secret.ValueFrom)).toContain(parameterId);
      expect(keycloak.Environment).toEqual(
        expect.arrayContaining([
          { Name: "KC_TRUSTED_CA_FINGERPRINT", Value: "AA:BB:CC" },
        ]),
      );
      // The certificate is not copied into the template: the task definition names the parameter.
      expect(JSON.stringify(keycloak)).not.toContain("BEGIN CERTIFICATE");
      // The role that starts the task may read that one parameter: a single
      // statement names it, and only to read it.
      const statements = ofType("AWS::IAM::Policy").flatMap(
        ([, p]) => p.Properties.PolicyDocument.Statement as any[],
      );
      const onTheCa = statements.filter((statement) =>
        JSON.stringify(statement.Resource).includes(parameterId),
      );
      expect(onTheCa).toHaveLength(1);
      for (const action of ([] as string[]).concat(onTheCa[0].Action)) {
        expect(action).toMatch(/^ssm:(DescribeParameters|GetParameter.*)$/);
      }
      const readsParameters = (statement: any) =>
        ([] as string[])
          .concat(statement.Action)
          .some((action) => action.startsWith("ssm:GetParameter"));
      const without = mk()
        .ofType("AWS::IAM::Policy")
        .flatMap(([, p]) => p.Properties.PolicyDocument.Statement as any[])
        .filter(readsParameters);
      expect(statements.filter(readsParameters)).toHaveLength(
        without.length + 1,
      );
      expect(stack.node.tryFindChild("Ca")).toBeDefined();
    });
  });

  describe("the first administrator", () => {
    const initializer = (resources: Record<string, Resource>) =>
      Object.values(resources).find(
        (r) =>
          r.Type === "AWS::Lambda::Function" &&
          r.Properties.Handler === "handler.handler",
      )!.Properties.Environment.Variables as Record<string, unknown>;

    it("named by login name only: the initializer gets the name and no e-mail, and re-runs when it changes", () => {
      const { idp, resources, ofType } = mk({
        initialAdminUsername: "admin",
        initialAdminEmail: undefined,
      });
      expect(idp.adminLoginName).toBe("admin");
      const environment = initializer(resources);
      expect(environment.IDP_ADMIN_USERNAME).toBe("admin");
      expect(environment).not.toHaveProperty("IDP_ADMIN_EMAIL");
      const [[, initialization]] = ofType("Custom::CoaIdpInitialization");
      expect(initialization.Properties).toMatchObject({
        AdminUsername: "admin",
        AdminEmail: "",
      });
    });

    it("named by e-mail only: the e-mail is what signs in", () => {
      const { idp, resources, ofType } = mk();
      expect(idp.adminLoginName).toBe("admin@example.com");
      const environment = initializer(resources);
      expect(environment.IDP_ADMIN_EMAIL).toBe("admin@example.com");
      expect(environment).not.toHaveProperty("IDP_ADMIN_USERNAME");
      const [[, initialization]] = ofType("Custom::CoaIdpInitialization");
      expect(initialization.Properties).toMatchObject({
        AdminUsername: "",
        AdminEmail: "admin@example.com",
      });
    });

    it("named by both: both reach the initializer, lower-cased", () => {
      const { idp, resources } = mk({
        initialAdminUsername: "Admin",
        initialAdminEmail: "Owner@Example.com",
      });
      expect(idp.adminLoginName).toBe("admin");
      expect(initializer(resources)).toMatchObject({
        IDP_ADMIN_USERNAME: "admin",
        IDP_ADMIN_EMAIL: "owner@example.com",
      });
    });

    it("refuses at synth what the initializer would refuse during the deployment", () => {
      expect(() =>
        mk({ initialAdminUsername: undefined, initialAdminEmail: undefined }),
      ).toThrow(/needs a login name/);
      expect(() => mk({ initialAdminEmail: "admin" })).toThrow(
        /must be an e-mail address, got "admin"/,
      );
      expect(() =>
        mk({ initialAdminUsername: "ad", initialAdminEmail: undefined }),
      ).toThrow(/idp_admin_username/);
    });
  });

  describe("the realm", () => {
    it("is `platform`, fixed: no prop names it and nothing hands a name to the listener or the initializer", () => {
      const { idp, resources, ofType } = mk();
      expect(idp.issuerUrl).toBe(`${ENTRY_ORIGIN}/idp/realms/platform`);
      expect(idp.oidcSettings.issuerUrl).toBe(idp.issuerUrl);
      expect(idp.internalJwksUri).toBe(
        "http://idp.coa.local:8081/idp/realms/platform/protocol/openid-connect/certs",
      );
      expect(idp.oidcSettings.jwksUri).toBe(idp.internalJwksUri);
      const environment = Object.values(resources).find(
        (r) =>
          r.Type === "AWS::Lambda::Function" &&
          r.Properties.Handler === "handler.handler",
      )!.Properties.Environment.Variables as Record<string, unknown>;
      expect(environment).not.toHaveProperty("IDP_REALM");
      expect(environment).not.toHaveProperty("IDP_REALM_DISPLAY_NAME");
      expect(JSON.stringify(containerOf(resources, "jwks"))).not.toContain(
        "JWKS_REALM",
      );
      const [[, initialization]] = ofType("Custom::CoaIdpInitialization");
      expect(initialization.Properties).not.toHaveProperty("Realm");
      expect(initialization.Properties).not.toHaveProperty("RealmDisplayName");
    });

    it("the JWKS listener's image serves that realm's key document and no other path", () => {
      const template = fs.readFileSync(
        path.join(
          __dirname,
          "../../../../../idp/jwks-proxy/default.conf.template",
        ),
        "utf8",
      );
      const locations = [
        ...template.matchAll(/location\s+(=\s+)?(\S+)\s*\{/g),
      ].map((m) => `${m[1] ? "= " : ""}${m[2]}`);
      expect(locations).toEqual([
        `= /idp/realms/${IDP_REALM}/protocol/openid-connect/certs`,
        "= /healthz",
        "/",
      ]);
      expect(template).not.toContain("JWKS_REALM");
    });
  });

  describe("partitions", () => {
    it.each(["cn-northwest-1", "us-east-1"])(
      "writes no partition literal and no service host in %s",
      (region) => {
        const { template } = mk({}, region);
        const text = JSON.stringify(template.toJSON());
        expect(text).not.toMatch(/arn:aws(-cn)?:/);
        // The only hosts under the AWS DNS suffix are IAM service principals,
        // which are spelled the same in every partition.
        const hosts = new Set(text.match(/[a-z0-9.-]*amazonaws\.com[a-z.]*/g));
        expect([...hosts].sort()).toEqual([
          "ecs-tasks.amazonaws.com",
          // The schedule that invokes the applications function.
          "events.amazonaws.com",
          "lambda.amazonaws.com",
        ]);
      },
    );
  });
});
