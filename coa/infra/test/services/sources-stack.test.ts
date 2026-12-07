// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as fs from "fs";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Annotations, Template, Match } from "aws-cdk-lib/assertions";
import { Construct } from "constructs";
import { expectIdempotencyWiring } from "../utils/idempotency-assertions";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { StorageStack } from "../../lib/stacks/foundation/storage-stack";
import { SourcesStack } from "../../lib/stacks/services/sources-stack";
import { expectEveryTaskCanPullGuardDutyAgent } from "../utils/guardduty-agent-assertions";
import {
  expectNoVendoredPipSbom,
  expectPipUninstalledLast,
} from "../utils/pip-sbom-assertions";

// Mock bundlePython to avoid fingerprinting the entire repo root during tests.
jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_ENV = { account: "123456789012", region: "cn-northwest-1" };

// Provide fake ECR context so CDK uses fromEcr() instead of fromImageAsset()
// (which would trigger a real Docker build and hang the test).
// Mirrors the approach used in unstructured-stack.test.ts.
const TEST_CONTEXT = {
  ecr_repository_arn:
    "arn:aws-cn:ecr:cn-northwest-1:123456789012:repository/coa-test",
  ecr_repository_name: "coa-test",
  sources_db_enrichment_image_uri:
    "123456789012.dkr.ecr.cn-northwest-1.amazonaws.com.cn/coa-test:db-enrichment-test",
  sources_preprocessing_image_uri:
    "123456789012.dkr.ecr.cn-northwest-1.amazonaws.com.cn/coa-test:preprocessing-test",
  sources_kg_build_image_uri:
    "123456789012.dkr.ecr.cn-northwest-1.amazonaws.com.cn/coa-test:kg-build-test",
  "aws:cdk:bundling-stacks": [],
};

/**
 * The entry's task role, as the identity stack hands it to the service
 * stacks: the one caller the integration Lambdas accept through API Gateway.
 */
function entryRoleIn(scope: cdk.Stack) {
  const roleArn = "arn:aws-cn:iam::123456789012:role/coa-dev-entry-task";
  return {
    role: iam.Role.fromRoleArn(scope, "EntryTaskRole", roleArn),
    roleArn,
    roleId: "AROAEXAMPLEENTRYTASK",
  };
}

function synthSources(extraContext: Record<string, unknown> = {}): Template {
  const app = new cdk.App({ context: { ...TEST_CONTEXT, ...extraContext } });
  const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
  const storage = new StorageStack(app, "TestStorage", {
    allowedOrigin: "https://console.example.test",
    network,
    env: TEST_ENV,
  });
  return Template.fromStack(
    new SourcesStack(app, "TestSources", {
      entryRole: entryRoleIn(network),
      network,
      storage,
      allowedOrigin: "https://test.example.com",
      env: TEST_ENV,
    }),
  );
}

describe("SourcesStack", () => {
  let template: Template;

  beforeAll(() => {
    template = synthSources();
  });

  it("lets every task execution role pull the GuardDuty Fargate agent", () => {
    expectEveryTaskCanPullGuardDutyAgent(template, 2, TEST_ENV.region);
  });

  it("wires only the create-operation Lambda(s) to the idempotency table", () => {
    expectIdempotencyWiring(template, ["-sources-api"]);
  });

  describe("DynamoDB Tables", () => {
    it("creates sources-table with PK and SK string keys", () => {
      template.hasResourceProperties("AWS::DynamoDB::Table", {
        KeySchema: Match.arrayWith([
          { AttributeName: "PK", KeyType: "HASH" },
          { AttributeName: "SK", KeyType: "RANGE" },
        ]),
        BillingMode: "PAY_PER_REQUEST",
      });
    });

    it("sources-table has ByNamespace GSI on namespaceId + createdAt", () => {
      template.hasResourceProperties("AWS::DynamoDB::Table", {
        GlobalSecondaryIndexes: Match.arrayWith([
          Match.objectLike({
            IndexName: "ByNamespace",
            KeySchema: Match.arrayWith([
              { AttributeName: "namespaceId", KeyType: "HASH" },
              { AttributeName: "createdAt", KeyType: "RANGE" },
            ]),
          }),
        ]),
      });
    });

    it("sources-table has BySourceType GSI on namespaceId + sourceTypeCreatedAt", () => {
      template.hasResourceProperties("AWS::DynamoDB::Table", {
        GlobalSecondaryIndexes: Match.arrayWith([
          Match.objectLike({
            IndexName: "BySourceType",
            KeySchema: Match.arrayWith([
              { AttributeName: "namespaceId", KeyType: "HASH" },
              { AttributeName: "sourceTypeCreatedAt", KeyType: "RANGE" },
            ]),
          }),
        ]),
      });
    });

    it("sources-table has ByName GSI on namespaceId + name for O(1) uniqueness checks", () => {
      template.hasResourceProperties("AWS::DynamoDB::Table", {
        GlobalSecondaryIndexes: Match.arrayWith([
          Match.objectLike({
            IndexName: "ByName",
            KeySchema: Match.arrayWith([
              { AttributeName: "namespaceId", KeyType: "HASH" },
              { AttributeName: "name", KeyType: "RANGE" },
            ]),
          }),
        ]),
      });
    });
  });

  describe("Sources API Lambda", () => {
    it("creates a Python 3.12 ARM64 Lambda function", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        Runtime: "python3.12",
        Architectures: ["arm64"],
        Timeout: 30,
        MemorySize: 256,
      });
    });

    it("Lambda has SOURCES_TABLE environment variable", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        Environment: {
          Variables: Match.objectLike({
            SOURCES_TABLE: Match.anyValue(),
          }),
        },
      });
    });

    it("Lambda has SOURCE_SCAN_JOBS_TABLE environment variable", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        Environment: {
          Variables: Match.objectLike({
            SOURCE_SCAN_JOBS_TABLE: Match.anyValue(),
          }),
        },
      });
    });

    it("Lambda has ALLOWED_ORIGIN environment variable", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        Environment: {
          Variables: Match.objectLike({
            ALLOWED_ORIGIN: "https://test.example.com",
          }),
        },
      });
    });

    it("Lambda has REVIEW_QUEUE_URL environment variable for bulk approve/reject dispatch", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        Environment: {
          Variables: Match.objectLike({
            REVIEW_QUEUE_URL: Match.anyValue(),
          }),
        },
      });
    });

    it("Lambda has RESOURCE_PREFIX so derived Athena catalog names match the deployment", () => {
      // `_build_catalog_name` falls back to a hard-coded `coa-dev-` when this is
      // unset, which would collapse every environment onto one catalog prefix.
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-api$"),
        Environment: {
          Variables: Match.objectLike({
            RESOURCE_PREFIX: "coa-dev-",
          }),
        },
      });
    });

    it("grants the sources-api role in-account DescribeSecret for the namespace-binding check, and NOT GetSecretValue", () => {
      // At source registration the API verifies a JDBC credential secret carries
      // a `{prefix}:namespace` tag LISTING the registering namespace. That check
      // reads TAGS only (DescribeSecret) — it must never be able to read secret
      // VALUES on this role, and must be scoped to this account (cross-account
      // secrets are gated by their own resource policy, not by this grant).
      const apiFn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((fn: any) =>
        String(fn.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      expect(apiFn).toBeDefined();
      const apiRoleId = (apiFn as any).Properties.Role["Fn::GetAtt"][0];

      const statements = Object.values(
        template.findResources("AWS::IAM::Policy"),
      )
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === apiRoleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);

      expect(
        statements.find(
          (s: any) => s.Sid === "DescribeSecretForNamespaceBinding",
        ),
      ).toEqual({
        Sid: "DescribeSecretForNamespaceBinding",
        Effect: "Allow",
        Action: "secretsmanager:DescribeSecret",
        Resource: "arn:aws-cn:secretsmanager:*:123456789012:secret:*",
      });

      // Least privilege: the registration path reads tags, never values.
      const grantsGetSecretValue = statements.some((s: any) => {
        const actions = Array.isArray(s.Action) ? s.Action : [s.Action];
        return actions.includes("secretsmanager:GetSecretValue");
      });
      expect(grantsGetSecretValue).toBe(false);
    });

    it("grants the sources-api role Glue GetTags AND GetDatabase for the namespace-ownership check", () => {
      // Source-create refuses a Glue database whose owner has not tagged it for
      // the caller's namespace. The check fails closed, so without this grant every
      // native Glue source create would 403.
      const apiFn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((fn: any) =>
        String(fn.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      expect(apiFn).toBeDefined();
      const apiRoleId = (apiFn as any).Properties.Role["Fn::GetAtt"][0];

      const statements = Object.values(
        template.findResources("AWS::IAM::Policy"),
      )
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === apiRoleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);

      const stmt = statements.find(
        (s: any) => s.Sid === "GlueOwnershipTagRead",
      );
      expect(stmt).toBeDefined();
      // GetDatabase is REQUIRED, not incidental: Glue authorizes GetTags on a
      // database ARN against glue:GetDatabase on the catalog, so GetTags alone
      // yields AccessDenied and the fail-closed check then refuses every
      // legitimate Glue source. An earlier revision asserted `["glue:GetTags"]`
      // exactly and shipped that 403 to a live account — this assertion exists to
      // stop the narrower policy coming back.
      expect(stmt.Action).toEqual(["glue:GetTags", "glue:GetDatabase"]);
      // Still metadata only: no GetTable(s), no Lake Formation, no data path.
      expect(stmt.Action).not.toContain("glue:GetTables");
    });
  });

  describe("credential-secret namespace binding (secret-read conditions)", () => {
    /** Every IAM policy statement in the stack, flattened. */
    function allStatements(): any[] {
      return Object.values(template.findResources("AWS::IAM::Policy")).flatMap(
        (p: any) => p.Properties.PolicyDocument.Statement,
      );
    }
    const bySid = (sid: string) =>
      allStatements().find((s: any) => s.Sid === sid);

    it("grants nested-catalog Glue access to the discovery and enrichment roles", () => {
      interface PolicyStmt {
        Sid?: string;
        Action: string | string[];
        Resource: string | string[];
      }
      const toArr = (x: string | string[]): string[] =>
        Array.isArray(x) ? x : [x];
      const glue = (suffix: string) =>
        `arn:aws-cn:glue:cn-northwest-1:123456789012:${suffix}`;

      // Both roles' Glue metadata-read statements, targeted by Sid rather than by
      // filtering on catalog/* (which would pass even if one role lost the grant,
      // as long as some other role kept it).
      const discovery: PolicyStmt = bySid("GlueCatalogAccess");
      const enrichment: PolicyStmt = bySid("EnrichmentGlueCatalogAccess");

      // Federated catalogs (catalogId "account:catalogName") authorize
      // GetDatabase/GetTables against the nested-catalog resource itself, so the
      // root `:catalog` alone yields AccessDenied on `catalog/<name>`. Both roles
      // need GetCatalog(s) AND the full resource set (a refactor dropping any one
      // resource must fail here, not just a missing catalog/*).
      for (const stmt of [discovery, enrichment]) {
        const actions = toArr(stmt.Action);
        const resources = toArr(stmt.Resource);
        expect(actions).toEqual(
          expect.arrayContaining(["glue:GetCatalog", "glue:GetCatalogs"]),
        );
        expect(resources).toEqual(
          expect.arrayContaining([
            glue("catalog"),
            glue("catalog/*"),
            glue("database/*"),
            glue("table/*/*"),
            glue("connection/*"),
          ]),
        );
      }
    });

    // Discovery role: an in-account customer secret must carry a
    // `{prefix}:namespace` tag (Null:false = key must be present), so a bypassed write path can't
    // read an arbitrary untagged account secret. Still ANDs the account guard.
    it("conditions the discovery role's in-account secret read on the namespace tag", () => {
      const s = bySid("SecretsManagerCustomerProvided");
      expect(s.Condition).toEqual({
        StringEquals: { "aws:ResourceAccount": "123456789012" },
        Null: { "secretsmanager:ResourceTag/coa:namespace": "false" },
      });
    });

    // Federated-catalog role: in-account read is tag-gated; cross-account read
    // is split into its own statement (customer secret, gated by the customer's
    // resource policy, no tag we control).
    it("splits the federated-catalog secret read into tag-gated in-account and unconditioned cross-account", () => {
      expect(bySid("ReadCredentialSecretInAccount").Condition).toEqual({
        StringEquals: { "aws:ResourceAccount": "123456789012" },
        Null: { "secretsmanager:ResourceTag/coa:namespace": "false" },
      });
      // The cross-account statement also requires aws:ResourceAccount to be
      // PRESENT. A negated condition is satisfied when its key is absent, so
      // StringNotEquals on its own would leave this statement unconditioned in
      // any request context that does not populate the key.
      expect(bySid("ReadCredentialSecretCrossAccount").Condition).toEqual({
        StringNotEquals: { "aws:ResourceAccount": "123456789012" },
        Null: { "aws:ResourceAccount": "false" },
      });
    });

    // The provisioner's PutResourcePolicy write primitive is scoped to
    // onboarded (tagged) in-account secrets, not every account secret.
    it("scopes the federation provisioner's resource-policy write to tagged in-account secrets", () => {
      const s = bySid("SecretResourcePolicyForConsumer");
      expect(s.Action).toEqual([
        "secretsmanager:GetResourcePolicy",
        "secretsmanager:PutResourcePolicy",
      ]);
      expect(s.Condition).toEqual({
        StringEquals: { "aws:ResourceAccount": "123456789012" },
        Null: { "secretsmanager:ResourceTag/coa:namespace": "false" },
      });
    });

    /** IAM statements attached to the role of the Lambda whose name ends `suffix`. */
    function statementsForFunction(suffix: string): any[] {
      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((f: any) =>
        String(f.Properties?.FunctionName ?? "").endsWith(suffix),
      );
      expect(fn).toBeDefined();
      const roleId = (fn as any).Properties.Role["Fn::GetAtt"][0];
      return Object.values(template.findResources("AWS::IAM::Policy"))
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === roleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);
    }

    // IAM statements are additive: an unconditioned statement covering
    // `{prefix}datasource-*` would exempt the platform's own credential secrets
    // from the tag requirement above.
    it("leaves the discovery role no untagged in-account read path", () => {
      const reads = statementsForFunction("sources-db-connector").filter(
        (s: any) => {
          const actions = Array.isArray(s.Action) ? s.Action : [s.Action];
          return actions.includes("secretsmanager:GetSecretValue");
        },
      );
      expect(reads).toHaveLength(1);
      expect(reads[0].Sid).toBe("SecretsManagerCustomerProvided");
      expect(
        allStatements().some((s: any) => s.Sid === "SecretsManagerCoaManaged"),
      ).toBe(false);
    });

    // Both scan-pipeline handlers re-verify the binding against the STORED row
    // before reading the secret, which needs DescribeSecret (tags), never
    // GetSecretValue.
    it.each([["sources-db-connector"], ["sources-federation-provisioner"]])(
      "grants %s in-account DescribeSecret for the scan-time re-check",
      (suffix: string) => {
        expect(
          statementsForFunction(suffix).find(
            (s: any) => s.Sid === "DescribeSecretForNamespaceBinding",
          ),
        ).toEqual({
          Sid: "DescribeSecretForNamespaceBinding",
          Effect: "Allow",
          Action: "secretsmanager:DescribeSecret",
          Resource: "arn:aws-cn:secretsmanager:*:123456789012:secret:*",
        });
      },
    );

    // The discovery Lambda derives the tag key at runtime, so it needs the same
    // BARE prefix the IAM conditions were written against. Without it the key
    // falls back to the brand default and a non-`coa` deployment's re-check would
    // read a tag nobody writes.
    it("gives the discovery Lambda the RESOURCE_TAG_PREFIX its re-check derives the key from", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-db-connector$"),
        Environment: {
          Variables: Match.objectLike({ RESOURCE_TAG_PREFIX: "coa" }),
        },
      });
    });

    // The enrichment task reaches source credentials through the same JDBC
    // connector code, so its read carries the same tag requirement. Its grant was
    // the other untagged in-account read path.
    it("conditions the enrichment task role's credential-secret read on the namespace tag", () => {
      const s = bySid("ReadNamespaceBoundCredentialSecret");
      expect(s.Action).toBe("secretsmanager:GetSecretValue");
      expect(s.Condition).toEqual({
        Null: { "secretsmanager:ResourceTag/coa:namespace": "false" },
      });
    });
  });

  // The tag KEY carries the deployment prefix, so two deployments co-located in
  // one AWS account bind independently — a secret onboarded to `scl` is not
  // readable by a `coa` deployment. The assertions above run under the default
  // prefix (`coa`), where a hardcoded key is indistinguishable from a derived
  // one; this block synthesizes under a different prefix so a regression to a
  // literal `coa:namespace` fails here.
  describe("credential-secret namespace binding (prefix-derived tag key)", () => {
    let scl: Template;

    beforeAll(() => {
      const app = new cdk.App({
        context: { ...TEST_CONTEXT, resource_prefix: "scl", env: "dev" },
      });
      const network = new NetworkStack(app, "SclNetwork", { env: TEST_ENV });
      const storage = new StorageStack(app, "SclStorage", {
        allowedOrigin: "https://console.example.test",
        network,
        env: TEST_ENV,
      });
      scl = Template.fromStack(
        new SourcesStack(app, "SclSources", {
          entryRole: entryRoleIn(network),
          network,
          storage,
          allowedOrigin: "https://test.example.com",
          env: TEST_ENV,
        }),
      );
    });

    const sclBySid = (sid: string) =>
      Object.values(scl.findResources("AWS::IAM::Policy"))
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement)
        .find((st: any) => st.Sid === sid);

    it.each([
      "SecretsManagerCustomerProvided",
      "ReadCredentialSecretInAccount",
      "SecretResourcePolicyForConsumer",
    ])("keys %s's tag condition on the deployment prefix", (sid) => {
      expect(sclBySid(sid).Condition.Null).toEqual({
        "secretsmanager:ResourceTag/scl:namespace": "false",
      });
    });

    // The runtime derives the same key from RESOURCE_TAG_PREFIX. If this var is
    // missing or carries the `{prefix}-{env}-` form, registration writes/checks a
    // key the IAM conditions above cannot match and every JDBC source breaks.
    it.each(["sources-api", "sources-federation-provisioner"])(
      "passes the BARE prefix to %s as RESOURCE_TAG_PREFIX",
      (fnSuffix) => {
        const fn = Object.values(
          scl.findResources("AWS::Lambda::Function"),
        ).find((f: any) =>
          String(f.Properties?.FunctionName ?? "").endsWith(fnSuffix),
        );
        expect(fn).toBeDefined();
        expect(
          (fn as any).Properties.Environment.Variables.RESOURCE_TAG_PREFIX,
        ).toBe("scl");
      },
    );

    it("grants the sources-api role s3:ListBucket on the sources bucket", () => {
      // S3 returns NoSuchKey for a missing key only to a caller that also holds
      // ListBucket; otherwise GetObject on an absent key answers AccessDenied.
      // A re-scan that finds no drift writes no backup blob yet still leaves the
      // source in RESCAN_REVIEW, so the tables API reads a key that is legitimately
      // absent. Without this grant the read helper's absent-key branch cannot fire
      // and every no-drift re-scan 500s the tables page. Unit tests mock S3 and
      // cannot catch a missing grant — only this template assertion does.
      const apiFn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((fn: any) =>
        String(fn.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      expect(apiFn).toBeDefined();
      const apiRoleId = (apiFn as any).Properties.Role["Fn::GetAtt"][0];

      const statements = Object.values(
        template.findResources("AWS::IAM::Policy"),
      )
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === apiRoleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);

      // Bucket-level resource, not a /*/rescan-backup/* prefix: the 403-vs-404
      // choice on GetObject is not governed by an s3:prefix condition, so a
      // narrower grant would leave the 500 in place.
      const listStatements = statements.filter((s: any) =>
        [s.Action].flat().includes("s3:ListBucket"),
      );
      expect(listStatements.length).toBeGreaterThan(0);
    });
  });

  describe("Discovery role", () => {
    /** IAM statements attached to the db-connector (discovery) Lambda's role. */
    function discoveryStatements(): any[] {
      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((f: any) =>
        String(f.Properties?.FunctionName ?? "").endsWith(
          "sources-db-connector",
        ),
      );
      expect(fn).toBeDefined();
      const roleId = (fn as any).Properties.Role["Fn::GetAtt"][0];
      return Object.values(template.findResources("AWS::IAM::Policy"))
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === roleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);
    }

    // The discovery role reads Glue across the whole account (`database/*`,
    // `table/*/*`), which would otherwise allow cross-namespace access.
    // The tag is the authorization that read is now checked against, so it has to
    // be readable on the same resources.
    it("grants the discovery role Glue GetTags alongside its account-wide reads", () => {
      const stmt = discoveryStatements().find(
        (s: any) => s.Sid === "GlueCatalogAccess",
      );
      expect(stmt.Action).toContain("glue:GetTags");
      expect(stmt.Resource).toEqual(
        expect.arrayContaining([
          "arn:aws-cn:glue:cn-northwest-1:123456789012:database/*",
        ]),
      );
    });

    // The check recognises this deployment's own federated catalogs by the
    // `{sanitizedPrefix}ds_` shape derived from RESOURCE_PREFIX. Unset, the runtime
    // default (`coa-dev-`) disagrees with `fedResourcePrefix` and our own catalogs
    // read as third-party databases.
    it("gives the discovery Lambda RESOURCE_PREFIX for the ownership check", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-db-connector$"),
        Environment: {
          Variables: Match.objectLike({ RESOURCE_PREFIX: "coa-dev-" }),
        },
      });
    });

    // RESOURCE_TAG_PREFIX is the BARE prefix, deliberately not `prefixed("")`. The
    // `{prefix}:namespace` tag key is applied by a data owner and must not carry the
    // environment: `coa-prod:namespace` would make a database tagged in dev
    // invisible to prod. It cannot be inferred at runtime either — stripping
    // `-{env}` needs a value that is not on these Lambdas — so CDK passes it.
    it.each(["sources-db-connector$", "sources-api$"])(
      "gives %s the bare RESOURCE_TAG_PREFIX, without the environment suffix",
      (fnName) => {
        template.hasResourceProperties("AWS::Lambda::Function", {
          FunctionName: Match.stringLikeRegexp(fnName),
          Environment: {
            Variables: Match.objectLike({ RESOURCE_TAG_PREFIX: "coa" }),
          },
        });
      },
    );

    // No source type is discovered through a Lambda, so the discovery role can
    // invoke none — directly or through Athena — and reads no data catalog.
    it("holds no Lambda invoke and no Athena data-catalog action", () => {
      const actions = discoveryStatements().flatMap((s: any) =>
        ([] as string[]).concat(s.Action),
      );
      expect(actions.filter((a) => a.startsWith("lambda:"))).toEqual([]);
      expect(actions.filter((a) => /DataCatalog/.test(a))).toEqual([]);
      expect(JSON.stringify(discoveryStatements())).not.toContain(
        "aws:ResourceTag/coa:connector",
      );
    });
  });

  describe("Federation Provisioner (dedicated Lambda)", () => {
    it("creates a dedicated JDBC federation provisioner Lambda in VPC", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(
          ".*sources-federation-provisioner$",
        ),
        Handler: "coa_sources.database.pipeline.federation_handler.handler",
        VpcConfig: Match.objectLike({ SubnetIds: Match.anyValue() }),
        Environment: {
          Variables: Match.objectLike({
            FEDERATED_CATALOG_ROLE_ARN: Match.anyValue(),
            ATHENA_SPILL_BUCKET: Match.anyValue(),
          }),
        },
      });
    });

    it("publishes the federation provisioner role ARN for central LF-admin registration", () => {
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Type: "String",
        Description: Match.stringLikeRegexp(
          ".*Lake Formation data-lake admin.*",
        ),
      });
    });

    it("passes the consumer query role SSM param to the federation provisioner", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(
          ".*sources-federation-provisioner$",
        ),
        Environment: {
          Variables: Match.objectLike({
            // The env segment is part of the path: the runtime read, the policy naming
            // the parameter ARN and the deploy-time reference all have to resolve the
            // same parameter, and only this environment's.
            CONSUMER_QUERY_ROLE_SSM_PARAM: Match.stringLikeRegexp(
              ".*/dev/serve/runtime-role-arn$",
            ),
          }),
        },
      });
    });

    it("grants the federation provisioner Glue read on federated databases/tables (for GrantPermissions)", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "GlueFederatedCatalogRead",
              Action: [
                "glue:GetDatabase",
                "glue:GetDatabases",
                "glue:GetTable",
                "glue:GetTables",
              ],
              Resource: Match.arrayWith([
                Match.stringLikeRegexp(".*:database/.*"),
                Match.stringLikeRegexp(".*:table/.*"),
              ]),
            }),
          ]),
        },
      });
    });

    it("grants the federation provisioner Glue read on ALL native databases (for native LF grant)", () => {
      // Required so lakeformation:GrantPermissions can validate the grantor has
      // access to the target native Glue database (GLUE_DATABASE sources, strict-LF accounts).
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "GlueNativeDatabaseRead",
              Action: [
                "glue:GetDatabase",
                "glue:GetDatabases",
                "glue:GetTable",
                "glue:GetTables",
                // Namespace-ownership tag, re-checked before this LF-admin role
                // grants the shared serve role SELECT on a native database.
                "glue:GetTags",
              ],
              // Wildcard suffixes cover ALL native databases, not just scldevds_* federated ones.
              Resource: Match.arrayWith([
                Match.stringLikeRegexp(":catalog$"),
                Match.stringLikeRegexp(":database/\\*$"),
                Match.stringLikeRegexp(":table/\\*/\\*$"),
              ]),
            }),
          ]),
        },
      });
    });

    it("grants the federation provisioner lakeformation:GrantPermissions", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "LakeFormationFederation",
              Action: Match.arrayWith(["lakeformation:GrantPermissions"]),
            }),
          ]),
        },
      });
    });

    it("grants the federation provisioner lakeformation:RevokePermissions", () => {
      // The native LF grant on a GLUE_DATABASE source is keyed on (serve runtime
      // role, database), not on the source, so deleting the last source that
      // justified it revokes it, through this data-lake-admin role.
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "LakeFormationFederation",
              Action: Match.arrayWith(["lakeformation:RevokePermissions"]),
            }),
          ]),
        },
      });
    });

    it("lets the federation provisioner read back the grants the teardown has it revoke", () => {
      // scripts/destroy.sh has this function, a data lake admin, take back every
      // grant it made the serve runtime role on Glue databases before its stack
      // is deleted; "none is left" is a ListPermissions answer.
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "LakeFormationFederation",
              Action: Match.arrayWith(["lakeformation:ListPermissions"]),
            }),
          ]),
        },
      });
    });

    it("lets the LF admin custom resource ask only whether a provisioner role still exists", () => {
      // It drops the list entries of provisioner roles that are gone; the lookup
      // is scoped to the name CloudFormation gives that function's role.
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: "iam:GetRole",
              Resource: {
                "Fn::Join": [
                  "",
                  Match.arrayWith([
                    Match.stringLikeRegexp(
                      ":role/\\*-FederationProvisionerFn\\*$",
                    ),
                  ]),
                ],
              },
            }),
          ]),
        },
      });
    });

    it("names the provisioner's role the way the custom resource recognises it", () => {
      // index.py tells this product's entries on the administrators list by the
      // logical id CloudFormation builds the role's name from.
      const roles = Object.keys(template.findResources("AWS::IAM::Role"));
      expect(
        roles.filter((id) =>
          id.startsWith("FederationProvisionerFnServiceRole"),
        ),
      ).toHaveLength(1);
    });

    it("passes the consumer query role SSM param to the sources API for the revoke", () => {
      // The API names the principal whose grant it revokes, but holds no
      // ssm:GetParameter on that path: it reads the parameter through the
      // federation provisioner session it already assumes for teardown.
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-api$"),
        Environment: {
          Variables: Match.objectLike({
            CONSUMER_QUERY_ROLE_SSM_PARAM: Match.stringLikeRegexp(
              ".*/dev/serve/runtime-role-arn$",
            ),
          }),
        },
      });
    });

    it("registers the provisioner role as an LF admin via a custom resource (non-destructive)", () => {
      // onEvent Lambda role can read/write LF settings + read the role-ARN SSM param.
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: Match.arrayWith([
                "lakeformation:GetDataLakeSettings",
                "lakeformation:PutDataLakeSettings",
              ]),
            }),
          ]),
        },
      });
    });

    it("lets the federated-catalog role decrypt CMK-encrypted secrets via Secrets Manager only", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "DecryptCredentialSecret",
              Action: "kms:Decrypt",
              Condition: {
                StringLike: {
                  "kms:ViaService": "secretsmanager.*.amazonaws.com.cn",
                },
              },
            }),
          ]),
        },
      });
    });

    it("grants the federated-catalog role ENI actions on * (Glue dry-runs them against a wildcard)", () => {
      // Regression cover for a failure that presents as a networking problem:
      // Glue's managed connector pre-flight authorizes DeleteNetworkInterface
      // against `arn:aws:ec2:<region>:<account>:*/*`, so any resource-scoped
      // statement is denied and the connection reports "Unable to access VPC
      // provided in the connection" — naming the subnet and SG, never the denied
      // action. Scoping this statement breaks every federated catalog in a fresh
      // environment. AWS's own AWSGlueServiceRole uses `*` for the same actions.
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "Ec2NetworkInterfaceManagement",
              Action: Match.arrayWith([
                "ec2:CreateNetworkInterface",
                "ec2:DeleteNetworkInterface",
              ]),
              Resource: "*",
            }),
          ]),
        },
      });
    });

    it("lets the provisioner assume the federated-catalog role for the secret precheck", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: "sts:AssumeRole",
              Resource: Match.anyValue(),
            }),
          ]),
        },
      });
    });
  });

  describe("Cross-account datasource assume (confused-deputy guard)", () => {
    // The role ARN assumed here comes from the CreateSource caller, so the
    // ExternalId — derived from the requesting namespace, never from the request
    // — is what binds an assume to the namespace entitled to it. Without it, a
    // caller with manageSource on any namespace could point a source at another
    // tenant's *-datasource-access-* role and read it.
    const assumeStatements = () => {
      const policies = template.findResources("AWS::IAM::Policy");
      return Object.values(policies)
        .flatMap(
          (p) =>
            p.Properties.PolicyDocument.Statement as Record<string, unknown>[],
        )
        .filter((st) => {
          const resource = JSON.stringify(st.Resource ?? "");
          return (
            st.Action === "sts:AssumeRole" &&
            resource.includes("datasource-access-")
          );
        });
    };

    it("grants assume on customer datasource-access roles in both consumers", () => {
      // The discovery Lambda and the enrichment task each get their own grant. The
      // sources API holds none: nothing at source-create assumes a customer's role.
      expect(assumeStatements().length).toBe(2);
    });

    it("requires an ExternalId on every datasource assume grant", () => {
      const statements = assumeStatements();
      expect(statements.length).toBeGreaterThan(0);
      for (const st of statements) {
        expect(st.Condition).toEqual({
          Null: { "sts:ExternalId": "false" },
        });
      }
    });

    // Both are produced by one helper precisely so they cannot drift; this is
    // what asserts the helper did not quietly stop being one shape. Account
    // wildcard included: the customer's credential-access role may live in any
    // account, this deployment's own included, so the reserved NAME prefix plus
    // the target's trust policy is the whole bound.
    it("gives both the identical account-agnostic reserved-prefix scope", () => {
      const resources = assumeStatements().map((st) => st.Resource);
      expect(resources).toEqual([
        "arn:aws-cn:iam::*:role/coa-dev-datasource-access-*",
        "arn:aws-cn:iam::*:role/coa-dev-datasource-access-*",
      ]);
    });

    it("keeps the Sids the deployed policies shipped with", () => {
      expect(
        assumeStatements()
          .map((st) => st.Sid)
          .sort(),
      ).toEqual(["AssumeRoleCoaManaged", "AssumeRoleCustomerProvided"]);
    });

    it("gives the discovery Lambda the prefix it derives the ExternalId from", () => {
      // discovery_handler._external_id presents `{prefix}{namespaceId}`; an unset
      // prefix would make two deployments present the same value for a namespace.
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-db-connector$"),
        Environment: {
          Variables: Match.objectLike({
            RESOURCE_PREFIX: "coa-dev-",
          }),
        },
      });
    });
  });

  describe("Sources API role — no connector-configuration grants", () => {
    /** IAM statements attached to the sources-API Lambda's role. */
    const sourcesApiStatements = (): Record<string, unknown>[] => {
      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((f) =>
        String(f.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      expect(fn).toBeDefined();
      const roleId: string = fn!.Properties.Role["Fn::GetAtt"][0];
      return Object.values(template.findResources("AWS::IAM::Policy"))
        .filter((p) =>
          p.Properties.Roles?.some((r: { Ref?: string }) => r.Ref === roleId),
        )
        .flatMap(
          (p) =>
            p.Properties.PolicyDocument.Statement as Record<string, unknown>[],
        );
    };

    const statementWithSid = (sid: string): Record<string, unknown> => {
      const found = sourcesApiStatements().find((st) => st.Sid === sid);
      expect(found).toBeDefined();
      return found!;
    };

    const actionsOf = (st: Record<string, unknown>): string[] =>
      ([] as string[]).concat(st.Action as string | string[]);

    // In-account, region-wildcard, DescribeSecret only (never GetSecretValue).
    // Asserted here so a narrowing does not silently break the secret-binding
    // check, which calls DescribeSecret in the secret's own region.
    it("keeps the shipped secret-binding read, in-account and region-wildcard", () => {
      const stmt = statementWithSid("DescribeSecretForNamespaceBinding");
      expect(stmt.Action).toBe("secretsmanager:DescribeSecret");
      expect(stmt.Resource).toBe(
        "arn:aws-cn:secretsmanager:*:123456789012:secret:*",
      );
    });

    // No source sub-type keeps per-source configuration in Parameter Store, so the
    // API has nothing to write there.
    it("cannot write or delete any SSM parameter", () => {
      const writes = sourcesApiStatements()
        .flatMap(actionsOf)
        .filter((action) => /^ssm:(Put|Delete)/.test(action));
      expect(writes).toEqual([]);
    });

    // The API registers no Athena data catalog: a JDBC source's federated catalog is a
    // Glue object the federation provisioner creates.
    it("holds no Athena data-catalog or tagging action", () => {
      const catalogActions = sourcesApiStatements()
        .flatMap(actionsOf)
        .filter((action) => /^athena:.*(DataCatalog|Tag)/.test(action));
      expect(catalogActions).toEqual([]);
    });

    it("passes the sources API no connector parameter path", () => {
      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((f) =>
        String(f.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      const variables = Object.keys(fn!.Properties.Environment.Variables);
      expect(
        variables.filter((name) => /CONNECTOR|SSM_PREFIX/.test(name)),
      ).toEqual([]);
    });

    it("creates no connector parameter, parameter-write rule, audit log group or alarm", () => {
      const params = Object.values(
        template.findResources("AWS::SSM::Parameter"),
      ).map((p) => String(p.Properties?.Name ?? ""));
      expect(params.filter((name) => name.includes("/connectors/"))).toEqual(
        [],
      );

      // No EventBridge rule watches Parameter Store: a write audit of connector
      // configuration would be one.
      const ssmRules = Object.values(
        template.findResources("AWS::Events::Rule"),
      ).filter((r) =>
        JSON.stringify(r.Properties?.EventPattern ?? {}).includes("aws.ssm"),
      );
      expect(ssmRules).toEqual([]);

      const eventLogGroups = Object.values(
        template.findResources("AWS::Logs::LogGroup"),
      ).filter((g) =>
        JSON.stringify(g.Properties?.LogGroupName ?? "").includes(
          "/aws/events/",
        ),
      );
      expect(eventLogGroups).toEqual([]);

      const alarms = Object.values(
        template.findResources("AWS::CloudWatch::Alarm"),
      ).filter(
        (a) => a.Properties?.MetricName === "UnexpectedConnectorParameterWrite",
      );
      expect(alarms).toEqual([]);
    });
  });

  describe("Discovery Athena workgroup", () => {
    // Both Athena clients omit `WorkGroup` when the variable is empty, which lands
    // every SHOW/DESCRIBE in the account's `primary` workgroup — shared, so
    // neither attributable nor independently limitable.
    it("creates one deployment-scoped workgroup, not one per namespace", () => {
      const workgroups = Object.values(
        template.findResources("AWS::Athena::WorkGroup"),
      );
      expect(workgroups).toHaveLength(1);
      expect(workgroups[0].Properties.Name).toBe("coa-dev-sources-discovery");
      expect(
        workgroups[0].Properties.WorkGroupConfiguration
          .PublishCloudWatchMetricsEnabled,
      ).toBe(true);
      // Not enforced: both clients pass `ResultConfiguration` explicitly, and
      // enforcing would override a location the caller chose per statement.
      expect(
        workgroups[0].Properties.WorkGroupConfiguration
          .EnforceWorkGroupConfiguration,
      ).toBe(false);
    });

    it("pins the discovery Lambda to it", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-db-connector$"),
        Environment: {
          Variables: Match.objectLike({
            ATHENA_WORKGROUP: "coa-dev-sources-discovery",
          }),
        },
      });
    });

    // ATHENA_WORKGROUP is the workgroup's NAME, not a CloudFormation reference, so
    // nothing orders the two without this.
    it("orders the workgroup before the function that names it", () => {
      const fnId = Object.entries(
        template.findResources("AWS::Lambda::Function"),
      ).find(([, f]) =>
        String(f.Properties?.FunctionName ?? "").endsWith(
          "sources-db-connector",
        ),
      )![0];
      const wgId = Object.keys(
        template.findResources("AWS::Athena::WorkGroup"),
      )[0];
      expect(template.toJSON().Resources[fnId].DependsOn as string[]).toContain(
        wgId,
      );
    });

    // The discovery role's shipped Athena statement is already `workgroup/*`, so
    // pinning a workgroup needs no policy change. Asserted so a later narrowing to
    // a named workgroup does not silently lose enum sampling.
    it("needs no policy change — the Athena scope is already workgroup/*", () => {
      const fn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((f) =>
        String(f.Properties?.FunctionName ?? "").endsWith(
          "sources-db-connector",
        ),
      );
      const roleId: string = fn!.Properties.Role["Fn::GetAtt"][0];
      const stmt = Object.values(template.findResources("AWS::IAM::Policy"))
        .filter((p) =>
          p.Properties.Roles?.some((r: { Ref?: string }) => r.Ref === roleId),
        )
        .flatMap(
          (p) =>
            p.Properties.PolicyDocument.Statement as Record<string, unknown>[],
        )
        .find((st) => st.Sid === "AthenaEnumSampling");
      expect(stmt!.Resource).toBe(
        "arn:aws-cn:athena:cn-northwest-1:123456789012:workgroup/*",
      );
    });
  });

  describe("graph sources off (the default): main's template", () => {
    const functionsEnv = () =>
      Object.values(template.findResources("AWS::Lambda::Function")).map(
        (f: any) => [
          f.Properties.FunctionName,
          f.Properties.Environment?.Variables ?? {},
        ],
      ) as [unknown, Record<string, unknown>][];

    it("has no graph-verify function or queues", () => {
      const names = JSON.stringify([
        ...Object.values(template.findResources("AWS::Lambda::Function")).map(
          (f: any) => f.Properties.FunctionName,
        ),
        ...Object.values(template.findResources("AWS::SQS::Queue")).map(
          (q: any) => q.Properties.QueueName,
        ),
      ]);
      expect(names).not.toContain("graph-verify");
      expect(JSON.stringify(template.toJSON())).not.toContain(
        "SparqlSourceEgressSG",
      );
    });

    it("has no graph-verify IAM statements", () => {
      const statements = JSON.stringify(
        Object.values(template.findResources("AWS::IAM::Policy")).map(
          (p: any) => p.Properties.PolicyDocument.Statement,
        ),
      );
      expect(statements).not.toContain("GraphVerify");
      expect(statements).not.toContain("neptune-db:GetEngineStatus");
    });

    it("has no cluster-claim release metric filters or alarm", () => {
      expect(JSON.stringify(template.toJSON())).not.toContain(
        "GraphClusterClaimReleaseFailed",
      );
      expect(
        JSON.stringify(template.findResources("AWS::Logs::MetricFilter")),
      ).not.toContain("graph_cluster_claim_release_failed");
    });

    it("sets neither GRAPH_VERIFY_QUEUE_URL nor GRAPH_SOURCES_ENABLED on any function", () => {
      for (const [, env] of functionsEnv()) {
        expect(env).not.toHaveProperty("GRAPH_VERIFY_QUEUE_URL");
        expect(env).not.toHaveProperty("GRAPH_SOURCES_ENABLED");
      }
    });
  });

  describe("Graph-verify pipeline (RDF_SPARQL reachability)", () => {
    // Synthesized with the switch on; the outer template is the default (off).
    let template: Template;
    beforeAll(() => {
      template = synthSources({ graph_sources: "on" });
    });

    const resourceNamed = (type: string, prop: string, pattern: RegExp) => {
      const found = Object.entries(template.findResources(type)).find(
        ([, r]: [string, any]) => pattern.test(r.Properties[prop] ?? ""),
      );
      expect(found).toBeDefined();
      return found! as [string, any];
    };
    const verifyFn = () =>
      resourceNamed(
        "AWS::Lambda::Function",
        "FunctionName",
        /sources-graph-verify$/,
      );
    const verifyQueue = () =>
      resourceNamed(
        "AWS::SQS::Queue",
        "QueueName",
        /sources-graph-verify-queue$/,
      );
    const verifyDlq = () =>
      resourceNamed(
        "AWS::SQS::Queue",
        "QueueName",
        /sources-graph-verify-dlq$/,
      );
    const statementsOfRole = (roleId: string) =>
      Object.values(template.findResources("AWS::IAM::Policy"))
        .filter((p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === roleId),
        )
        .flatMap((p: any) => p.Properties.PolicyDocument.Statement);

    it("has an encrypted queue redriving to a 14-day DLQ after 3 receives", () => {
      const [, queue] = verifyQueue();
      const [dlqId, dlq] = verifyDlq();
      expect(queue.Properties.SqsManagedSseEnabled).toBe(true);
      expect(queue.Properties.RedrivePolicy.maxReceiveCount).toBe(3);
      expect(JSON.stringify(queue.Properties.RedrivePolicy)).toContain(dlqId);
      expect(dlq.Properties.MessageRetentionPeriod).toBe(14 * 24 * 60 * 60);
    });

    it("rejects non-TLS access to both queues", () => {
      const [queueId] = verifyQueue();
      const [dlqId] = verifyDlq();
      for (const id of [queueId, dlqId]) {
        const policy = Object.values(
          template.findResources("AWS::SQS::QueuePolicy"),
        ).find((p: any) =>
          JSON.stringify(p.Properties.Queues).includes(id),
        ) as any;
        expect(policy).toBeDefined();
        expect(JSON.stringify(policy.Properties.PolicyDocument)).toContain(
          "aws:SecureTransport",
        );
      }
    });

    it("runs the packaged handler in the VPC with the SPARQL egress SG", () => {
      const [, fn] = verifyFn();
      expect(fn.Properties.Handler).toBe(
        "coa_sources.database.graph_verify.handler.handler",
      );
      expect(fn.Properties.Architectures).toEqual(["arm64"]);
      expect(fn.Properties.Timeout).toBe(30);
      expect(fn.Properties.VpcConfig.SecurityGroupIds).toHaveLength(2);
      expect(
        JSON.stringify(fn.Properties.VpcConfig.SecurityGroupIds),
      ).toContain("SparqlSourceEgressSG");
      expect(Object.keys(fn.Properties.Environment.Variables)).toEqual(
        expect.arrayContaining(["SOURCES_TABLE", "SOURCE_SCAN_JOBS_TABLE"]),
      );
    });

    it("consumes its own queue one message at a time", () => {
      const [queueId] = verifyQueue();
      const [fnId] = verifyFn();
      const mapping = Object.values(
        template.findResources("AWS::Lambda::EventSourceMapping"),
      ).find((m: any) =>
        JSON.stringify(m.Properties.EventSourceArn).includes(queueId),
      ) as any;
      expect(mapping).toBeDefined();
      expect(mapping.Properties.BatchSize).toBe(1);
      expect(JSON.stringify(mapping.Properties.FunctionName)).toContain(fnId);
    });

    it("may only call GetEngineStatus, on this account's clusters in this region", () => {
      const [, fn] = verifyFn();
      const neptune = statementsOfRole(
        fn.Properties.Role["Fn::GetAtt"][0],
      ).filter((s: any) => JSON.stringify(s.Action).includes("neptune-db:"));
      expect(neptune).toHaveLength(1);
      expect(neptune[0].Action).toBe("neptune-db:GetEngineStatus");
      const resource = JSON.stringify(neptune[0].Resource);
      expect(resource).not.toBe('"*"');
      // The verify refuses a source that signs for another region, so the grant does not reach one.
      expect(resource).not.toContain("neptune-db:*:");
      expect(resource).toContain("AWS::Region");
      expect(resource).toContain("AWS::AccountId");
    });

    it("may list this account's Neptune clusters and their endpoints in its own region, to confine the probe", () => {
      const [, fn] = verifyFn();
      const describe = statementsOfRole(
        fn.Properties.Role["Fn::GetAtt"][0],
      ).filter((s: any) => JSON.stringify(s.Action).includes("rds:"));
      expect(describe).toHaveLength(1);
      expect(describe[0].Action).toEqual([
        "rds:DescribeDBClusterEndpoints",
        "rds:DescribeDBClusters",
      ]);
      const resource = JSON.stringify(describe[0].Resource);
      expect(resource).toContain(":rds:");
      expect(resource).toContain("AWS::Region");
      expect(resource).toContain("AWS::AccountId");
      expect(resource).toContain(":cluster:*");
      // Custom endpoints are listed by DescribeDBClusterEndpoints, whose resource is the endpoint.
      expect(resource).toContain(":cluster-endpoint:*");
    });

    it("tells verify the queue's receive limit, so its last attempt records a failure", () => {
      const [, fn] = verifyFn();
      const [, queue] = verifyQueue();
      expect(
        fn.Properties.Environment.Variables.GRAPH_VERIFY_MAX_RECEIVES,
      ).toBe(String(queue.Properties.RedrivePolicy.maxReceiveCount));
    });

    it("names the platform catalog cluster, so verify refuses its endpoints", () => {
      const [, fn] = verifyFn();
      const id =
        fn.Properties.Environment.Variables.PLATFORM_NEPTUNE_CLUSTER_ID;
      // The storage stack's fixed dbClusterIdentifier, not an import (see
      // graph-sources-switch-exports.test.ts).
      expect(id).toBe("coa-dev-neptune");
    });

    it("turns graph sources on in the Sources API and graph-verify runtimes", () => {
      const [, fn] = verifyFn();
      const [, api] = resourceNamed(
        "AWS::Lambda::Function",
        "FunctionName",
        /-sources-api$/,
      );
      expect(fn.Properties.Environment.Variables.GRAPH_SOURCES_ENABLED).toBe(
        "true",
      );
      expect(api.Properties.Environment.Variables.GRAPH_SOURCES_ENABLED).toBe(
        "true",
      );
    });

    it("lets the Sources API enqueue verifies (env + SendMessage)", () => {
      const [queueId] = verifyQueue();
      const [, api] = resourceNamed(
        "AWS::Lambda::Function",
        "FunctionName",
        /sources-api$/,
      );
      expect(
        api.Properties.Environment.Variables.GRAPH_VERIFY_QUEUE_URL,
      ).toEqual({ Ref: queueId });
      const canSend = statementsOfRole(
        api.Properties.Role["Fn::GetAtt"][0],
      ).some(
        (s: any) =>
          [s.Action].flat().includes("sqs:SendMessage") &&
          JSON.stringify(s.Resource).includes(queueId),
      );
      expect(canSend).toBe(true);
    });

    it("alarms on the DLQ and on the Lambda", () => {
      const [dlqId] = verifyDlq();
      const [fnId] = verifyFn();
      const alarms = JSON.stringify(
        template.findResources("AWS::CloudWatch::Alarm"),
      );
      expect(alarms).toContain(dlqId);
      expect(alarms).toContain(fnId);
    });

    it("alarms on a failed cluster claim release from verify or delete", () => {
      const filters = Object.values(
        template.findResources("AWS::Logs::MetricFilter"),
      ).filter((f: any) =>
        JSON.stringify(f.Properties.FilterPattern).includes(
          "graph_cluster_claim_release_failed",
        ),
      ) as any[];
      // Each filter reads the log group CDK pre-creates for the function (a LogRetention resource naming it).
      const resources = template.toJSON().Resources;
      const groups = JSON.stringify(
        filters.map((f) => {
          const name = f.Properties.LogGroupName;
          const owner = name["Fn::GetAtt"]?.[0];
          return owner ? resources[owner].Properties.LogGroupName : name;
        }),
      );
      const [verifyId] = verifyFn();
      const [apiId] = resourceNamed(
        "AWS::Lambda::Function",
        "FunctionName",
        /-sources-api$/,
      );
      // A deployed stack runs source deletes in the delete worker, which releases the claim too.
      const [deleteWorkerId] = resourceNamed(
        "AWS::Lambda::Function",
        "FunctionName",
        /-sources-delete-worker$/,
      );
      expect(groups).toContain(verifyId);
      expect(groups).toContain(apiId);
      expect(groups).toContain(deleteWorkerId);
      const metricNames = new Set(
        filters.map((f) => f.Properties.MetricTransformations[0].MetricName),
      );
      expect(metricNames).toEqual(new Set(["GraphClusterClaimReleaseFailed"]));
      template.hasResourceProperties("AWS::CloudWatch::Alarm", {
        MetricName: "GraphClusterClaimReleaseFailed",
        Threshold: 1,
        TreatMissingData: "notBreaching",
      });
    });
  });

  describe("Bulk Review Pipeline", () => {
    it("creates a SQS queue with SQS-managed encryption and 6-minute visibility timeout", () => {
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-bulk-review-queue$"),
        VisibilityTimeout: 360,
        SqsManagedSseEnabled: true,
      });
    });

    it("creates a DLQ with SQS-managed encryption and 14-day retention", () => {
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-bulk-review-dlq$"),
        MessageRetentionPeriod: 14 * 24 * 60 * 60,
        SqsManagedSseEnabled: true,
      });
    });

    it("queue has a redrive policy pointing to the DLQ with maxReceiveCount=3", () => {
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-bulk-review-queue$"),
        RedrivePolicy: Match.objectLike({
          maxReceiveCount: 3,
        }),
      });
    });

    it("creates a worker Lambda with 5-minute timeout, ARM64, in VPC", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-bulk-review-worker$"),
        Runtime: "python3.12",
        Architectures: ["arm64"],
        Timeout: 300,
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
      });
    });

    it("worker has a SQS event source mapping to the bulk review queue", () => {
      // batchSize=1 means SQS feeds one message per worker invocation,
      // matching the worker's per-message idempotency check.
      template.hasResourceProperties("AWS::Lambda::EventSourceMapping", {
        BatchSize: 1,
        EventSourceArn: Match.anyValue(),
        FunctionName: Match.anyValue(),
      });
    });

    it("worker can re-enqueue to its own queue: REVIEW_QUEUE_URL env + sqs:SendMessage grant", () => {
      // Self-continuation: a source too large for one invocation pages
      // itself by re-enqueuing with a nextToken, so the worker needs both the
      // queue URL and SendMessage on it. The grant is checked against the
      // worker's own role — the API Lambda also holds SendMessage on this
      // queue, so an unscoped assertion would still pass with the worker's
      // grant removed.
      const queue = Object.entries(
        template.findResources("AWS::SQS::Queue"),
      ).find(([, q]) =>
        /sources-bulk-review-queue$/.test(q.Properties.QueueName),
      );
      const worker = Object.entries(
        template.findResources("AWS::Lambda::Function"),
      ).find(([, f]) =>
        /sources-bulk-review-worker$/.test(f.Properties.FunctionName),
      );
      expect(queue).toBeDefined();
      expect(worker).toBeDefined();
      const [queueId] = queue!;
      const [, workerFn] = worker!;

      // Ref on an AWS::SQS::Queue resolves to the queue URL.
      expect(
        workerFn.Properties.Environment.Variables.REVIEW_QUEUE_URL,
      ).toEqual({ Ref: queueId });

      const workerRoleId = workerFn.Properties.Role["Fn::GetAtt"][0];
      const workerCanSend = Object.values(
        template.findResources("AWS::IAM::Policy"),
      ).some(
        (p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === workerRoleId) &&
          p.Properties.PolicyDocument.Statement.some(
            (s: any) =>
              [s.Action].flat().includes("sqs:SendMessage") &&
              JSON.stringify(s.Resource).includes(queueId),
          ),
      );
      expect(workerCanSend).toBe(true);
    });

    it("worker can write the scan-history store: SOURCE_SCAN_JOBS_TABLE env + DynamoDB write grant", () => {
      // The worker appends a REVIEW audit row to the scan-jobs table on each
      // terminal approve/reject so the console's Scan History tab shows real
      // events. It therefore needs the table name in env AND write access.
      const worker = Object.entries(
        template.findResources("AWS::Lambda::Function"),
      ).find(([, f]) =>
        /sources-bulk-review-worker$/.test(f.Properties.FunctionName),
      );
      expect(worker).toBeDefined();
      const [, workerFn] = worker!;

      expect(
        workerFn.Properties.Environment.Variables.SOURCE_SCAN_JOBS_TABLE,
      ).toBeDefined();

      const workerRoleId = workerFn.Properties.Role["Fn::GetAtt"][0];
      const workerCanWriteDdb = Object.values(
        template.findResources("AWS::IAM::Policy"),
      ).some(
        (p: any) =>
          p.Properties.Roles?.some((r: any) => r.Ref === workerRoleId) &&
          p.Properties.PolicyDocument.Statement.some((s: any) =>
            [s.Action].flat().includes("dynamodb:PutItem"),
          ),
      );
      expect(workerCanWriteDdb).toBe(true);
    });
  });

  describe("Federated Catalog Role — Glue VPC connection", () => {
    // Regression guard: Glue managed/VPC federated connections require
    // ec2:CreateNetworkInterfacePermission (in addition to CreateNetworkInterface)
    // to attach the ENI to the managed service account. Without it MySQL/SQLServer
    // (Athena-federation) sources FAILED at query time with Athena
    // HIVE_METASTORE_ERROR / Glue "Unable to access VPC ... check the policies on
    // the IAM role" — confirmed live with valid networking + SG.
    it("grants the federated catalog role ec2:CreateNetworkInterfacePermission scoped to Glue", () => {
      // The grant lives in its own statement, scoped to network-interface/* AND
      // conditioned on ec2:AuthorizedService=glue.amazonaws.com so the role cannot
      // hand ENI-attach permission to an arbitrary service/account (least-privilege).
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "Ec2CreateNetworkInterfacePermissionForGlue",
              Action: "ec2:CreateNetworkInterfacePermission",
              Condition: {
                StringEquals: { "ec2:AuthorizedService": "glue.amazonaws.com" },
              },
            }),
          ]),
        },
      });
    });
  });

  describe("SSM Parameters", () => {
    it("publishes Lambda ARN to SSM", () => {
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Type: "String",
        Description: "Sources API Lambda ARN",
      });
    });

    it("publishes sources table name to SSM", () => {
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Type: "String",
        Description: "Sources DynamoDB table name",
      });
    });

    it("publishes source scan jobs table name to SSM", () => {
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Type: "String",
        Description: "Source scan jobs DynamoDB table name",
      });
    });

    // No customer trust policy names the sources-API role, so its ARN is not published
    // and its name is left to CloudFormation.
    it("neither publishes the sources-API role ARN nor pins its name", () => {
      const names = Object.values(
        template.findResources("AWS::SSM::Parameter"),
      ).map((p) => String(p.Properties?.Name ?? ""));
      expect(names.filter((name) => name.endsWith("/api-role-arn"))).toEqual(
        [],
      );

      const apiFn = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ).find((fn) =>
        String(fn.Properties?.FunctionName ?? "").endsWith("sources-api"),
      );
      const apiRoleId: string = apiFn!.Properties.Role["Fn::GetAtt"][0];
      const role = template.findResources("AWS::IAM::Role")[apiRoleId];
      expect(role).toBeDefined();
      expect(role.Properties.RoleName).toBeUndefined();
    });

    // Env-LESS for `db-enrichment-role-arn` and `federation-provisioner-role-arn` —
    // pinned here so the choice is a decision on record rather than an accident. The
    // discovery role's ARN is not published: nothing outside the stack reads it. A
    // future change env-scoping the rest of the platform's parameters starts by moving
    // the two names below.
    it("keeps the remaining role parameters on one env-less convention", () => {
      const names = Object.values(template.findResources("AWS::SSM::Parameter"))
        .map((p) => String(p.Properties?.Name ?? ""))
        .filter((name) => name.endsWith("-role-arn"))
        .sort();
      expect(names).toEqual([
        "/coa/sources/db-enrichment-role-arn",
        "/coa/sources/federation-provisioner-role-arn",
      ]);
      for (const name of names) {
        expect(name).not.toContain("/dev/");
      }
    });
  });

  describe("CfnOutputs", () => {
    it("exports SourcesTableName", () => {
      expect(Object.keys(template.findOutputs("SourcesTableName")).length).toBe(
        1,
      );
    });

    it("exports SourceScanJobsTableName", () => {
      expect(
        Object.keys(template.findOutputs("SourceScanJobsTableName")).length,
      ).toBe(1);
    });

    it("exports SourcesApiFnArn", () => {
      expect(Object.keys(template.findOutputs("SourcesApiFnArn")).length).toBe(
        1,
      );
    });
  });

  describe("Telemetry — CloudWatch Dashboard and Alarms", () => {
    it("emits the facade OE dashboard plus the structured-scan dashboard, and no legacy SourcesScanDashboard", () => {
      // One facade dashboard + the structured-scan dashboard.
      template.resourceCountIs("AWS::CloudWatch::Dashboard", 2);
      // Legacy dashboard name must be gone.
      const dashboards = template.findResources("AWS::CloudWatch::Dashboard", {
        Properties: { DashboardName: Match.stringLikeRegexp("sources-scan$") },
      });
      expect(Object.keys(dashboards)).toHaveLength(0);
    });

    it("still emits alarms for the sources pipeline (migrated to facade)", () => {
      // At least the pre-migration alarm count (8) survives the migration.
      const alarms = template.findResources("AWS::CloudWatch::Alarm");
      expect(Object.keys(alarms).length).toBeGreaterThanOrEqual(8);
    });
  });

  describe("Structured Scan Dashboard", () => {
    // The dashboard body is a JSON string, so charted metric names are asserted
    // by substring. Each name is emitted by packages/sources — a rename on
    // either side silently darkens a widget, which is what this guards.
    const scanDashboardBody = (): string => {
      const dashboards = template.findResources("AWS::CloudWatch::Dashboard", {
        Properties: {
          DashboardName: Match.stringLikeRegexp("sources-structured-scan$"),
        },
      });
      const found = Object.values(dashboards);
      expect(found).toHaveLength(1);
      return JSON.stringify(found[0].Properties.DashboardBody);
    };

    it("SEARCHes this deployment's Sources namespace, the one the Python emitter publishes to", () => {
      // The namespace is a contract between coa_sources.database.metrics and
      // every SEARCH() here: `<COA_METRIC_NAMESPACE_PREFIX>/Sources`. Renaming
      // one side darkens every custom-metric widget silently, so pin the exact
      // string. It is quoted inside the schema because it has a hyphen. (The
      // backslashes removed are JSON escapes.)
      const body = scanDashboardBody().replace(/\\/g, "");
      expect(body).toContain(
        `SEARCH('{"coa-dev/Sources",SourceType} MetricName=`,
      );
      expect(body).toContain(
        `SEARCH('{"coa-dev/Sources",ReviewScope} MetricName=`,
      );
      // Not a fixed namespace, which every deployment in the account would share.
      expect(body).not.toContain("COA/Sources");
    });

    it.each([
      "ScanDuration",
      "TablesDiscovered",
      "ConnectionValidation",
      "CatalogAssetWrites",
      "TablesApprovedByReview",
      "TablesRejectedByReview",
      "GlueApiThrottles",
    ])("charts the %s custom metric", (metricName) => {
      expect(scanDashboardBody()).toContain(metricName);
    });

    it("charts the acceptance-rate formula, not just the metric names", () => {
      // A typo in the MathExpression (e.g. dropped parens) would still pass the
      // metric-name substring checks above but render a broken widget. Pin the
      // exact formula and its label.
      const body = scanDashboardBody();
      expect(body).toContain("approved / (approved + rejected)");
      expect(body).toContain("Acceptance rate");
    });

    it("charts AWS/Bedrock latency and token metrics for the enrichment model", () => {
      const body = scanDashboardBody();
      expect(body).toContain("AWS/Bedrock");
      expect(body).toContain("InvocationLatency");
      expect(body).toContain("InputTokenCount");
      expect(body).toContain("OutputTokenCount");
    });

    it("charts Step Functions execution outcomes", () => {
      const body = scanDashboardBody();
      expect(body).toContain("AWS/States");
      expect(body).toContain("ExecutionsFailed");
      expect(body).toContain("ExecutionTime");
    });

    it("declares overlay match rate as pending #114 instead of charting a metric", () => {
      // Honest placeholder: no overlay code exists yet, so there is nothing to
      // chart. If this ever becomes a real metric, this assertion should fail.
      const body = scanDashboardBody();
      expect(body).toContain("pending #114");
      expect(body).not.toContain("OverlayMatch");
    });
  });

  describe("Database Connector Lambda (DbConnectorFn)", () => {
    it("attaches the shared Lambda SG and the dedicated Snowflake OCSP SG", () => {
      const functions = Object.values(
        template.findResources("AWS::Lambda::Function"),
      ) as any[];
      const fn = functions.find((candidate: any) =>
        String(candidate.Properties?.FunctionName ?? "").endsWith(
          "sources-db-connector",
        ),
      );

      expect(fn).toBeDefined();
      expect(fn.Properties.VpcConfig.SecurityGroupIds).toHaveLength(2);
      expect(
        JSON.stringify(fn.Properties.VpcConfig.SecurityGroupIds),
      ).toContain("DiscoveryOcspSG");
      for (const candidate of functions.filter(
        (item) => item !== fn && item.Properties?.VpcConfig,
      )) {
        expect(
          JSON.stringify(candidate.Properties.VpcConfig.SecurityGroupIds),
        ).not.toContain("DiscoveryOcspSG");
      }
    });

    it("resolves the serve runtime role ARN from SSM at runtime, not deploy time", () => {
      // A deploy-time SSM read would make SourcesStack wait for ServeStack.
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-db-connector$"),
        Environment: {
          Variables: Match.objectLike({
            CONSUMER_QUERY_ROLE_SSM_PARAM: Match.stringLikeRegexp(
              "/serve/runtime-role-arn$",
            ),
            CONSUMER_QUERY_ROLE_ARN: Match.absent(),
          }),
        },
      });
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "ReadConsumerQueryRoleArn",
              Action: "ssm:GetParameter",
              Resource: Match.stringLikeRegexp(
                ":parameter/.*/serve/runtime-role-arn$",
              ),
            }),
          ]),
        },
      });
    });

    it("has LF_GRANTOR_ROLE_ARN environment variable", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-db-connector$"),
        Environment: {
          Variables: Match.objectLike({
            LF_GRANTOR_ROLE_ARN: Match.anyValue(),
          }),
        },
      });
    });
  });

  describe("Database Scan State Machine — SCAN_FAILED source update", () => {
    // The scan-failed branch writes three fields (status, updatedAt,
    // lastScanJobId) to the sources table instead of two. These assertions
    // pin the UpdateItem expression and the scanJobSK → lastScanJobId mapping
    // so a regression in the state machine definition fails the build.
    const stateMachineDefinition = (): string => {
      const machines = template.findResources(
        "AWS::StepFunctions::StateMachine",
      );
      // Serialize every state machine definition (incl. Fn::Join fragments)
      // so we can assert on the rendered Amazon States Language.
      return JSON.stringify(Object.values(machines));
    };

    it("writes lastScanJobId in the SCAN_FAILED source UpdateItem expression", () => {
      const definition = stateMachineDefinition();
      // The update expression sets status (#s), updatedAt (#u) and the new
      // lastScanJobId (#l) attribute.
      expect(definition).toContain("SET #s = :s, #u = :u, #l = :l");
      expect(definition).toContain("lastScanJobId");
      expect(definition).toContain("SCAN_FAILED");
    });

    it("maps scanJobSK from the state input into lastScanJobId", () => {
      const definition = stateMachineDefinition();
      // The lastScanJobId value (:l) is sourced from $.scanJobSK in the
      // execution input, not a literal.
      expect(definition).toContain("$.scanJobSK");
    });

    // The rendered States Language of the db-scan state machine. Its
    // DefinitionString is a Fn::Join of JSON fragments and tokens that sit inside
    // JSON strings, so a placeholder per token leaves parseable JSON.
    interface DbScanState {
      readonly Parameters?: Record<string, unknown>;
      readonly Catch?: { ErrorEquals: string[]; Next: string }[];
    }
    const dbScanStates = (): Record<string, DbScanState> => {
      const machine = Object.values(
        template.findResources("AWS::StepFunctions::StateMachine"),
      ).find((m) =>
        String(m.Properties?.StateMachineName ?? "").endsWith(
          "sources-db-scan-pipeline",
        ),
      );
      expect(machine).toBeDefined();
      const parts: unknown[] =
        machine!.Properties.DefinitionString["Fn::Join"][1];
      const json = parts
        .map((part) => (typeof part === "string" ? part : "TOKEN"))
        .join("");
      const parsed: { States: Record<string, DbScanState> } = JSON.parse(json);
      return parsed.States;
    };

    it("writes SCAN_FAILED only while the source exists and no newer run has taken it", () => {
      const params = dbScanStates().DbUpdateSourceStatusScanFailed.Parameters;
      // Same expression as SCAN_RUN_FENCE in coa_sources/database/scan_run.py.
      expect(params?.ConditionExpression).toBe(
        "attribute_exists(PK) AND (attribute_not_exists(#run) OR #run <= :run)",
      );
      expect(params?.ExpressionAttributeNames).toMatchObject({
        "#run": "currentScanJobId",
      });
      expect(params?.ExpressionAttributeValues).toMatchObject({
        ":run": { "S.$": "$.scanJobSK" },
      });
    });

    it("ends a run whose source is gone or taken in DbScanFailed, without writing it", () => {
      expect(dbScanStates().DbUpdateSourceStatusScanFailed.Catch).toEqual([
        {
          ErrorEquals: ["DynamoDB.ConditionalCheckFailedException"],
          ResultPath: "$.sourceStatusSkipped",
          Next: "DbScanFailed",
        },
      ]);
    });

    it("carries only the bounded issues fields out of preprocessing, never the full array", () => {
      const definition = stateMachineDefinition();
      // The preprocess resultSelector and the DDB write must reference the
      // bounded fields the handler now returns, not the unbounded issues array
      // that blew the 256 KB state-payload limit.
      expect(definition).toContain("issues_preview");
      expect(definition).toContain("issues_s3_key");
      expect(definition).toContain("preprocessingIssuesS3Key");
      expect(definition).toContain("preprocessingIssuesTruncated");
      // The raw unbounded array must not be persisted whole.
      expect(definition).not.toContain(
        "States.JsonToString($.preprocessResult.issues)",
      );
      // issues_truncated must persist as a SUBSTITUTED boolean ("BOOL.$"), not a
      // literal path. booleanFromJsonPath given a raw string emits {"BOOL":"$.x"}
      // in aws-cdk-lib 2.260.0, which CreateStateMachine rejects; the stringAt()
      // wrapper makes it "BOOL.$". Normalize escaped quotes before matching since
      // the definition is a JSON-stringified Fn::Join.
      const flat = definition.replace(/\\+"/g, '"');
      expect(flat).toContain('"BOOL.$":"$.preprocessResult.issues_truncated"');
      expect(flat).not.toMatch(/"BOOL":"\$\./);
    });
  });

  describe("Document Ingestion State Machine — failure reason", () => {
    // The rendered States Language of the document-ingestion state machine. Its
    // DefinitionString is a Fn::Join of JSON fragments and tokens that sit inside
    // JSON strings, so a placeholder per token leaves parseable JSON.
    interface DocIngestionState {
      readonly Type?: string;
      readonly Next?: string;
      readonly Parameters?: Record<string, unknown>;
      readonly Retry?: Record<string, unknown>[];
      readonly Catch?: {
        ErrorEquals: string[];
        ResultPath?: string;
        Next: string;
      }[];
    }
    const docIngestionStates = (): Record<string, DocIngestionState> => {
      const machine = Object.values(
        template.findResources("AWS::StepFunctions::StateMachine"),
      ).find((m) =>
        String(m.Properties?.StateMachineName ?? "").endsWith(
          "sources-doc-ingestion-pipeline",
        ),
      );
      expect(machine).toBeDefined();
      const parts: unknown[] =
        machine!.Properties.DefinitionString["Fn::Join"][1];
      const json = parts
        .map((part) => (typeof part === "string" ? part : "TOKEN"))
        .join("");
      const parsed: { States: Record<string, DocIngestionState> } =
        JSON.parse(json);
      return parsed.States;
    };

    it("routes every task failure to DocUpdateStatusFailed", () => {
      const states = docIngestionStates();
      for (const name of [
        "SourcesPreProcessing",
        "SourcesSavePreprocessingResults",
        "SourcesKGBuild",
      ]) {
        expect(states[name].Catch).toEqual([
          {
            ErrorEquals: ["States.ALL"],
            ResultPath: "$.error",
            Next: "DocUpdateStatusFailed",
          },
        ]);
      }
    });

    it("writes the generic failure only while the source exists and is not SCAN_FAILED yet", () => {
      const params = docIngestionStates().DocUpdateStatusFailed.Parameters;
      expect(params?.ConditionExpression).toBe(
        "attribute_exists(PK) AND #s <> :s",
      );
      expect(params?.UpdateExpression).toBe("SET #s = :s, #u = :u, #e = :e");
      expect(params?.ExpressionAttributeNames).toEqual({
        "#s": "status",
        "#u": "updatedAt",
        "#e": "errorMessage",
      });
      expect(params?.ExpressionAttributeValues).toMatchObject({
        ":s": { S: "SCAN_FAILED" },
        ":e": { "S.$": "$.error.Cause" },
      });
    });

    it("ends in DocIngestionFailed whether or not the generic failure was written", () => {
      const states = docIngestionStates();
      const failed = states.DocUpdateStatusFailed;
      expect(failed.Next).toBe("DocIngestionFailed");
      expect(failed.Catch).toEqual([
        {
          ErrorEquals: ["DynamoDB.ConditionalCheckFailedException"],
          ResultPath: "$.failureReasonKept",
          Next: "DocIngestionFailed",
        },
      ]);
      expect(states.DocIngestionFailed.Type).toBe("Fail");
    });

    it("retries every failed write except a refused condition", () => {
      expect(docIngestionStates().DocUpdateStatusFailed.Retry).toEqual([
        {
          ErrorEquals: ["DynamoDB.ConditionalCheckFailedException"],
          MaxAttempts: 0,
        },
        {
          ErrorEquals: ["States.ALL"],
          IntervalSeconds: 2,
          MaxAttempts: 3,
          BackoffRate: 2,
        },
      ]);
    });

    it("leaves the other status writes unconditional", () => {
      const states = docIngestionStates();
      // A new run must always take the source to SCANNING, which is what lets
      // DocUpdateStatusFailed read a SCAN_FAILED as this run's own write.
      expect(
        states.DocUpdateStatusIngesting.Parameters?.ConditionExpression,
      ).toBeUndefined();
      expect(
        states.DocUpdateStatusCompleted.Parameters?.ConditionExpression,
      ).toBeUndefined();
    });
  });

  describe("Database Scan State Machine — re-scan marker", () => {
    it("passes IS_RESCAN from the execution input to the enrichment task", () => {
      const machines = template.findResources(
        "AWS::StepFunctions::StateMachine",
      );
      const definition = JSON.stringify(Object.values(machines));
      // The enrichment ECS container override reads the re-scan marker from the
      // execution input ($.isRescan) as the IS_RESCAN env var; on a re-scan of
      // an approved source this routes the terminal status to RESCAN_REVIEW.
      expect(definition).toContain("IS_RESCAN");
      expect(definition).toContain("$.isRescan");
    });
  });

  describe("Namespace-language snapshot", () => {
    // Workers take the namespace language from the job input the Sources API
    // built when it triggered the job; they never re-read the namespace.
    const flatDefinitions = (): string =>
      JSON.stringify(
        Object.values(
          template.findResources("AWS::StepFunctions::StateMachine"),
        ),
      ).replace(/\\+"/g, '"');

    it("passes NAMESPACE_LANGUAGE from $.namespaceLanguage to the enrichment task", () => {
      expect(flatDefinitions()).toMatch(
        /"Name":"NAMESPACE_LANGUAGE","Value.\$":"\$\.namespaceLanguage"/,
      );
    });

    it("lets the document trigger resolve a pre-snapshot message with GetItem only", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-doc-ingestion-trigger"),
        Environment: {
          Variables: Match.objectLike({ NAMESPACES_TABLE: Match.anyValue() }),
        },
      });
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "ReadNamespaceLanguage",
              Action: "dynamodb:GetItem",
              Effect: "Allow",
            }),
          ]),
        },
      });
    });

    it("passes NAMESPACE_LANGUAGE from $.namespace_language to the KG-build task", () => {
      expect(flatDefinitions()).toMatch(
        /"Name":"NAMESPACE_LANGUAGE","Value.\$":"\$\.namespace_language"/,
      );
    });
  });

  describe("Scan timeout terminal state", () => {
    // The DbEnrichment EcsRunTask carries a CATCHABLE per-task timeout
    // (States.Timeout) so an over-long enrichment routes through the error
    // chain to SCAN_FAILED, instead of the un-catchable execution-level
    // ExecutionTimedOut that stranded the source in ENRICHING.
    it("DbEnrichment task has a catchable per-task TimeoutSeconds and the state machine caps 2 min higher", () => {
      const machines = template.findResources(
        "AWS::StepFunctions::StateMachine",
      );
      // The ASL is embedded as an escaped JSON string inside a Fn::Join; strip the backslash
      // escaping so the rendered States Language can be matched directly.
      const definition = JSON.stringify(Object.values(machines)).replace(
        /\\/g,
        "",
      );
      // DbEnrichment task timeout 7200 s (default 120 min); the state-machine execution
      // ceiling is task + 2 min = 7320 s, so the catchable States.Timeout fires first.
      expect(definition).toContain('"TimeoutSeconds":7200');
      expect(definition).toContain('"TimeoutSeconds":7320');
    });

    // The reaper is the out-of-band backstop for execution-level aborts
    // that are not catchable in-machine.
    it("creates the db-scan reaper Lambda in VPC with SOURCES_TABLE", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-db-scan-reaper$"),
        Handler: "coa_sources.database.pipeline.reaper_handler.handler",
        Runtime: "python3.12",
        Architectures: ["arm64"],
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
        Environment: {
          Variables: Match.objectLike({
            SOURCES_TABLE: Match.anyValue(),
          }),
        },
      });
    });

    it("has an EventBridge rule on aws.states execution status change filtering TIMED_OUT/ABORTED/FAILED with a Lambda target", () => {
      template.hasResourceProperties("AWS::Events::Rule", {
        EventPattern: Match.objectLike({
          source: ["aws.states"],
          "detail-type": ["Step Functions Execution Status Change"],
          detail: Match.objectLike({
            status: ["TIMED_OUT", "ABORTED", "FAILED"],
          }),
        }),
        Targets: Match.arrayWith([Match.objectLike({ Arn: Match.anyValue() })]),
      });
    });

    it("scopes the reaper rule to the db-scan state machine ARN", () => {
      // The rule must fire only for the db-scan pipeline, not any state machine.
      const rules = template.findResources("AWS::Events::Rule");
      const reaperRule = Object.values(rules).find(
        (r: any) =>
          r.Properties?.EventPattern?.detail?.stateMachineArn !== undefined,
      ) as any;
      expect(reaperRule).toBeDefined();
      expect(
        JSON.stringify(
          reaperRule.Properties.EventPattern.detail.stateMachineArn,
        ),
      ).toContain("DbScanStateMachine");
    });

    // Build a fresh SourcesStack with an extra context override, so the
    // configurable enrichment timeout can be exercised without disturbing the
    // shared `template` from beforeAll.
    const synthWithContext = (extra: Record<string, unknown>): Template => {
      const app = new cdk.App({ context: { ...TEST_CONTEXT, ...extra } });
      const network = new NetworkStack(app, "CtxNetwork", { env: TEST_ENV });
      const storage = new StorageStack(app, "CtxStorage", {
        allowedOrigin: "https://console.example.test",
        network,
        env: TEST_ENV,
      });
      return Template.fromStack(
        new SourcesStack(app, "CtxSources", {
          allowedOrigin: "https://console.example.test",
          entryRole: entryRoleIn(network),
          network,
          storage,
          env: TEST_ENV,
        }),
      );
    };

    it("honors a custom dbScanEnrichmentTimeoutMinutes (task value + 2 min ceiling)", () => {
      const t = synthWithContext({ dbScanEnrichmentTimeoutMinutes: 30 });
      const machines = t.findResources("AWS::StepFunctions::StateMachine");
      const definition = JSON.stringify(Object.values(machines)).replace(
        /\\/g,
        "",
      );
      // 30 min → task 1800 s, state-machine ceiling 32 min → 1920 s.
      expect(definition).toContain('"TimeoutSeconds":1800');
      expect(definition).toContain('"TimeoutSeconds":1920');
    });

    it("rejects a non-positive / non-numeric dbScanEnrichmentTimeoutMinutes at synth", () => {
      expect(() =>
        synthWithContext({ dbScanEnrichmentTimeoutMinutes: 0 }),
      ).toThrow(/dbScanEnrichmentTimeoutMinutes must be a positive number/);
      expect(() =>
        synthWithContext({ dbScanEnrichmentTimeoutMinutes: "abc" }),
      ).toThrow(/dbScanEnrichmentTimeoutMinutes must be a positive number/);
    });
  });

  describe("VPC Configuration — All Lambdas in VPC (security baseline)", () => {
    it("DbScanTriggerFn is deployed in VPC", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-db-scan-trigger$"),
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
      });
    });

    it("SourcesDocDeletionCleanupFn is deployed in VPC", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-doc-deletion-cleanup$"),
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
      });
    });

    it("SourcesDocIngestionTriggerFn is deployed in VPC", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(
          ".*sources-doc-ingestion-trigger$",
        ),
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
      });
    });
  });

  describe("KG Build Observability", () => {
    it("enables Container Insights on the kg-build cluster so task memory is measurable", () => {
      // Without this, a task killed with no exit code leaves no memory data and
      // an OOM cannot be confirmed or ruled out.
      const clusters = template.findResources("AWS::ECS::Cluster");
      const kgBuildCluster = Object.values(clusters).find((c: any) =>
        String(c.Properties?.ClusterName ?? "").includes(
          "sources-doc-kg-build-cluster",
        ),
      ) as any;

      expect(kgBuildCluster).toBeDefined();
      expect(kgBuildCluster.Properties.ClusterSettings).toEqual(
        expect.arrayContaining([
          { Name: "containerInsights", Value: "enabled" },
        ]),
      );
    });

    it("sets DEPENDENCY_LOG_LEVEL on the kg-build container so graphrag INFO logs are retained", () => {
      // graphrag-toolkit logs via stdlib logging; its per-batch pipeline line
      // (num_workers, job_sizes) is INFO and is the only report of effective
      // write parallelism.
      const taskDefs = template.findResources("AWS::ECS::TaskDefinition");
      const kgBuildTaskDef = Object.values(taskDefs).find((t: any) =>
        t.Properties?.ContainerDefinitions?.some((c: any) =>
          String(c.Name ?? "").includes("sources-doc-kg-build"),
        ),
      ) as any;

      expect(kgBuildTaskDef).toBeDefined();
      const container = kgBuildTaskDef.Properties.ContainerDefinitions.find(
        (c: any) => String(c.Name ?? "").includes("sources-doc-kg-build"),
      );
      expect(container.Environment).toEqual(
        expect.arrayContaining([
          { Name: "DEPENDENCY_LOG_LEVEL", Value: "INFO" },
        ]),
      );
    });
  });

  describe("KG Build Task Role IAM Permissions", () => {
    it("no role is granted a Guardrails metric namespace: nothing publishes one", () => {
      expect(JSON.stringify(template.toJSON().Resources)).not.toContain(
        "/Guardrails",
      );
    });
  });

  describe("ECS task defs carry the deployment region", () => {
    // ECS injects no region into a task container; without these variables
    // resolve_region() falls back to us-east-1.
    const containerFor = (family: string): { Environment?: unknown[] } => {
      const taskDefs = template.findResources("AWS::ECS::TaskDefinition");
      const taskDef = Object.values(taskDefs).find((t) =>
        JSON.stringify(
          (t as { Properties?: { Family?: unknown } }).Properties?.Family ?? "",
        ).includes(family),
      ) as {
        Properties: { ContainerDefinitions: { Environment?: unknown[] }[] };
      };
      expect(taskDef).toBeDefined();
      return taskDef.Properties.ContainerDefinitions[0];
    };

    for (const family of [
      "sources-db-enrichment-agent",
      "sources-doc-kg-build",
    ]) {
      it(`${family} sets AWS_DEFAULT_REGION and BEDROCK_REGION to the stack region`, () => {
        const env = (containerFor(family).Environment ?? []) as {
          Name: string;
          Value: unknown;
        }[];
        for (const name of ["AWS_DEFAULT_REGION", "BEDROCK_REGION"]) {
          const entry = env.find((e) => e.Name === name);
          expect(entry).toBeDefined();
          expect(entry!.Value).toEqual({ Ref: "AWS::Region" });
        }
      });
    }
  });

  describe("Bedrock model IDs from deploy config", () => {
    const renderWithModels = (models: {
      bedrockChatModelId?: string;
      bedrockEmbedModelId?: string;
      bedrockEmbedDimensions?: number;
    }) => {
      const app = new cdk.App({ context: TEST_CONTEXT });
      const network = new NetworkStack(app, "MdlNetwork", { env: TEST_ENV });
      const storage = new StorageStack(app, "MdlStorage", {
        allowedOrigin: "https://console.example.test",
        network,
        env: TEST_ENV,
      });
      return Template.fromStack(
        new SourcesStack(app, "MdlSources", {
          entryRole: entryRoleIn(network),
          network,
          storage,
          allowedOrigin: "https://test.example.com",
          env: TEST_ENV,
          ...models,
        }),
      );
    };

    const envOf = (t: Template, fnNamePattern: RegExp) => {
      const fn = Object.values(t.findResources("AWS::Lambda::Function")).find(
        (f) => fnNamePattern.test(String(f.Properties?.FunctionName ?? "")),
      );
      return (fn?.Properties?.Environment?.Variables ?? {}) as Record<
        string,
        string
      >;
    };

    /** BEDROCK_CHAT_MODEL_ID of every container that carries one, by container name. */
    const chatModelByContainer = (t: Template): Record<string, unknown> =>
      Object.fromEntries(
        Object.values(t.findResources("AWS::ECS::TaskDefinition"))
          .flatMap(
            (d) =>
              (d.Properties?.ContainerDefinitions ?? []) as Array<{
                Name: string;
                Environment?: Array<{ Name: string; Value: unknown }>;
              }>,
          )
          .map((c): [string, unknown] => [
            c.Name,
            c.Environment?.find((v) => v.Name === "BEDROCK_CHAT_MODEL_ID")
              ?.Value,
          ])
          .filter(([, value]) => value !== undefined),
      );

    it("passes the configured chat model to the enrichment and KG-build containers", () => {
      const t = renderWithModels({
        bedrockChatModelId: "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
      });
      expect(chatModelByContainer(t)).toEqual({
        "coa-dev-sources-db-enrichment-agent":
          "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
        "coa-dev-sources-doc-kg-build":
          "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
      });
      // No model ARN exists: neither the trigger nor the state machine carries one.
      const env = envOf(
        t,
        /sources-doc-trigger|documents-trigger|doc.*trigger/i,
      );
      expect(env).not.toHaveProperty("BEDROCK_MODEL_ARN");
      expect(JSON.stringify(t.toJSON().Resources)).not.toContain(
        "bedrock_model_arn",
      );
    });

    it("sets the embedding model on the KG-build container so it stops using the Python default", () => {
      const t = renderWithModels({
        bedrockEmbedModelId: "cohere.embed-v4:0",
        bedrockEmbedDimensions: 512,
      });
      const taskDefs = Object.values(
        t.findResources("AWS::ECS::TaskDefinition"),
      );
      const envs = taskDefs.flatMap((d) =>
        (d.Properties?.ContainerDefinitions ?? []).map(
          (c: { Environment?: Array<{ Name: string; Value: unknown }> }) =>
            c.Environment ?? [],
        ),
      );
      const kgEnv = envs.find((e) =>
        e.some((v: { Name: string }) => v.Name === "BEDROCK_EMBED_MODEL_ID"),
      );
      expect(kgEnv).toBeDefined();
      const byName = Object.fromEntries(
        kgEnv!.map((v: { Name: string; Value: unknown }) => [v.Name, v.Value]),
      );
      expect(byName.BEDROCK_EMBED_MODEL_ID).toBe("cohere.embed-v4:0");
      expect(byName.BEDROCK_EMBED_DIMENSIONS).toBe("512");
    });

    it("carries a placeholder, never a built-in model name, when no config is supplied", () => {
      const t = renderWithModels({});
      expect(chatModelByContainer(t)).toEqual({
        "coa-dev-sources-db-enrichment-agent": "model-name-not-configured",
        "coa-dev-sources-doc-kg-build": "model-name-not-configured",
      });
    });
  });

  describe("Preprocessing Lambda reserved concurrency", () => {
    it("reserves the default concurrency (5) when unset", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-doc-preprocessing$"),
        ReservedConcurrentExecutions: 5,
      });
    });

    it("omits the reservation when lambda_reserved_concurrency=0", () => {
      const app = new cdk.App({
        context: { ...TEST_CONTEXT, lambda_reserved_concurrency: 0 },
      });
      const network = new NetworkStack(app, "NoResNetwork", { env: TEST_ENV });
      const storage = new StorageStack(app, "NoResStorage", {
        allowedOrigin: "https://console.example.test",
        network,
        env: TEST_ENV,
      });
      const t = Template.fromStack(
        new SourcesStack(app, "NoResSources", {
          entryRole: entryRoleIn(network),
          network,
          storage,
          allowedOrigin: "https://test.example.com",
          env: TEST_ENV,
        }),
      );
      t.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-doc-preprocessing$"),
        ReservedConcurrentExecutions: Match.absent(),
      });
    });
  });

  describe("Preprocessing bucket authorization IAM", () => {
    // A caller-named bucket is authorized by its owner-set `{prefix}.namespace`
    // tag, checked in application code. IAM carries the part code cannot: an
    // explicit Deny on the platform's own buckets, which are knowable at synth.
    const preprocessingStatements = (): any[] => {
      const policies = template.findResources("AWS::IAM::Policy");
      const out: any[] = [];
      for (const [id, res] of Object.entries(policies)) {
        if (!id.includes("PreProcessing")) continue;
        out.push(...((res as any).Properties?.PolicyDocument?.Statement ?? []));
      }
      return out;
    };

    it("grants s3:GetBucketTagging so the authorizing tag can be read", () => {
      const acts = preprocessingStatements()
        .filter((st) => st.Effect === "Allow")
        .flatMap((st) => (Array.isArray(st.Action) ? st.Action : [st.Action]));
      expect(acts).toContain("s3:GetBucketTagging");
    });

    it("denies the platform's own buckets outright", () => {
      const deny = preprocessingStatements().find(
        (st) => st.Effect === "Deny" && st.Sid === "DenyPlatformOwnedBuckets",
      );
      expect(deny).toBeDefined();
      const acts = Array.isArray(deny.Action) ? deny.Action : [deny.Action];
      expect(acts).toContain("s3:GetObject");
      expect(acts).toContain("s3:ListBucket");
      // Three buckets, each as bucket ARN plus /* for its objects.
      expect(deny.Resource).toHaveLength(6);
    });

    it("grants sources-api s3:GetBucketTagging for the registration check", () => {
      // Registration verifies the tag up front so the customer is told at create
      // time rather than by a failed scan. sources-api reads no customer object
      // data: its only s3:GetObject is the narrowly-scoped re-scan backup metadata
      // read (`rescan-backup/*`, system-written table/column forms) that the
      // tables API needs for the diff panel. Any GetObject NOT scoped to
      // rescan-backup, such as a broad grant or one over `raw/*`, must fail.
      const policies = template.findResources("AWS::IAM::Policy");
      let sawTagRead = false;
      let sawCustomerObjectRead = false;
      for (const [id, res] of Object.entries(policies)) {
        if (!id.includes("SourcesApi")) continue;
        for (const st of (res as any).Properties?.PolicyDocument?.Statement ??
          []) {
          if (st.Effect !== "Allow") continue;
          const acts = Array.isArray(st.Action) ? st.Action : [st.Action];
          if (acts.includes("s3:GetBucketTagging")) sawTagRead = true;
          if (acts.includes("s3:GetObject")) {
            // Allow only the system-written re-scan backup blob; anything else is
            // a customer-object read this role must not have.
            const resStr = JSON.stringify(st.Resource ?? "");
            if (!resStr.includes("rescan-backup")) sawCustomerObjectRead = true;
          }
        }
      }
      expect(sawTagRead).toBe(true);
      expect(sawCustomerObjectRead).toBe(false);
    });

    it("denies the same actions it allows, GetBucketTagging included", () => {
      const policies = template.findResources("AWS::IAM::Policy");
      let deny: any;
      for (const [id, res] of Object.entries(policies)) {
        if (!id.includes("PreProcessing")) continue;
        for (const st of (res as any).Properties?.PolicyDocument?.Statement ??
          []) {
          if (st.Sid === "DenyPlatformOwnedBuckets") deny = st;
        }
      }
      expect(deny).toBeDefined();
      const acts = Array.isArray(deny.Action) ? deny.Action : [deny.Action];
      // A Deny narrower than the Allow it guards lets a future action escape it.
      expect(acts).toEqual(
        expect.arrayContaining([
          "s3:GetObject",
          "s3:GetObjectTagging",
          "s3:ListBucket",
          "s3:GetBucketTagging",
        ]),
      );
    });

    it("does NOT deny the sources data bucket, which uploads depend on", () => {
      const deny = preprocessingStatements().find(
        (st) => st.Effect === "Deny" && st.Sid === "DenyPlatformOwnedBuckets",
      );
      const rendered = JSON.stringify(deny.Resource);
      expect(rendered).not.toContain("SourcesDataBucket");
    });
  });

  describe("Preprocessing Textract IAM", () => {
    // The table-extraction path (enable_table_extraction) calls
    // textract:AnalyzeDocument; the scanned-PDF path calls DetectDocumentText.
    // The preprocessing role must grant BOTH or the tables path fails at runtime
    // with AccessDeniedException (unit tests mock the Textract client and cannot
    // catch a missing IAM grant — only this template assertion does).
    it("grants the preprocessing role textract:AnalyzeDocument and DetectDocumentText", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Effect: "Allow",
              Action: Match.arrayWith([
                "textract:DetectDocumentText",
                "textract:AnalyzeDocument",
              ]),
            }),
          ]),
        },
      });
    });
  });

  describe("Recurring rescan scheduling", () => {
    it("creates a dedicated EventBridge schedule group", () => {
      template.hasResourceProperties("AWS::Scheduler::ScheduleGroup", {
        Name: Match.stringLikeRegexp("sources-rescan"),
      });
    });

    it("creates a scheduler execution role assumed by scheduler.amazonaws.com", () => {
      template.hasResourceProperties("AWS::IAM::Role", {
        AssumeRolePolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: "sts:AssumeRole",
              Principal: { Service: "scheduler.amazonaws.com" },
            }),
          ]),
        },
      });
    });
  });

  describe("Scan pipeline (Step Functions)", () => {
    it("passes the no-drift reviewNeeded signal into the enrichment task env", () => {
      // The enrichment ECS task reads RESCAN_REVIEW_NEEDED to choose the terminal
      // status: a re-scan with no drift (and no carried-forward orphaned tables)
      // returns to APPROVED instead of RESCAN_REVIEW. It is wired from discovery's
      // result. DbDiscovery is a LambdaInvoke without payloadResponseOnly, so the
      // signal is under the Lambda envelope at $.discoveryResult.Payload.reviewNeeded;
      // reading it off $.discoveryResult directly fails the scan at runtime. The
      // container override lives inside the state machine DefinitionString, so
      // assert against that.
      const stateMachines = template.findResources(
        "AWS::StepFunctions::StateMachine",
      );
      const definitions = JSON.stringify(stateMachines);
      expect(definitions).toContain("RESCAN_REVIEW_NEEDED");
      expect(definitions).toContain("$.discoveryResult.Payload.reviewNeeded");
    });
  });

  describe("Recurring rescan scheduling IAM", () => {
    it("grants the API Lambda scoped schedule-management + PassRole permissions", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "ManageRescanSchedules",
              Action: Match.arrayWith([
                "scheduler:CreateSchedule",
                "scheduler:UpdateSchedule",
                "scheduler:DeleteSchedule",
                "scheduler:GetSchedule",
              ]),
            }),
            Match.objectLike({
              Sid: "PassRescanSchedulerRole",
              Action: "iam:PassRole",
              Condition: {
                StringEquals: {
                  "iam:PassedToService": "scheduler.amazonaws.com",
                },
              },
            }),
          ]),
        },
      });
    });

    it("wires the schedule env vars onto the Sources API Lambda", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-api$"),
        Environment: {
          Variables: Match.objectLike({
            RESCAN_SCHEDULE_GROUP: Match.anyValue(),
            RESCAN_TARGET_ARN: Match.anyValue(),
            RESCAN_SCHEDULE_ROLE_ARN: Match.anyValue(),
          }),
        },
      });
    });
  });

  describe("Event-driven rescan (Glue changes)", () => {
    it("creates the Glue-event queue and DLQ, both encrypted at rest", () => {
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp("sources-glue-event-queue"),
        SqsManagedSseEnabled: true,
      });
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp("sources-glue-event-dlq"),
        SqsManagedSseEnabled: true,
      });
    });

    it("allows EventBridge to send to the queue, scoped to this account", () => {
      template.hasResourceProperties("AWS::SQS::QueuePolicy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "AllowEventBridgeSend",
              Action: "sqs:SendMessage",
              Principal: { Service: "events.amazonaws.com" },
              Condition: {
                StringEquals: { "aws:SourceAccount": Match.anyValue() },
              },
            }),
          ]),
        },
      });
    });

    // The account check alone admitted any EventBridge rule anyone in the
    // account created, and the consumer takes the source ids from the message.
    // Bound to this deployment's re-scan rules on the default bus, the same
    // pattern the API Lambda is allowed to create rules under.
    it("accepts sends only from this deployment's Glue re-scan rules", () => {
      const statements = Object.values(
        template.findResources("AWS::SQS::QueuePolicy"),
      ).flatMap(
        (p) =>
          (p as { Properties: { PolicyDocument: { Statement: any[] } } })
            .Properties.PolicyDocument.Statement,
      );
      const send = statements.filter((s) => s.Sid === "AllowEventBridgeSend");
      expect(send).toHaveLength(1);
      const condition = send[0].Condition;
      expect(condition.StringEquals).toEqual({
        "aws:SourceAccount": "123456789012",
      });
      const sourceArn = JSON.stringify(condition.ArnLike?.["aws:SourceArn"]);
      expect(sourceArn).toContain(":events:cn-northwest-1:123456789012:rule/");
      expect(sourceArn).toMatch(/glue-rescan-\*/);
      // Default bus: `rule/<name>`, never `rule/<bus>/<name>`.
      expect(sourceArn).not.toMatch(/rule\/[^"]*\/[^"]*glue-rescan/);
    });

    it("binds the queue policy to the same rule ARNs the API Lambda may create", () => {
      const queueStatements = Object.values(
        template.findResources("AWS::SQS::QueuePolicy"),
      ).flatMap(
        (p) =>
          (p as { Properties: { PolicyDocument: { Statement: any[] } } })
            .Properties.PolicyDocument.Statement,
      );
      const iamStatements = Object.values(
        template.findResources("AWS::IAM::Policy"),
      ).flatMap(
        (p) =>
          (p as { Properties: { PolicyDocument: { Statement: any[] } } })
            .Properties.PolicyDocument.Statement,
      );
      const send = queueStatements.find(
        (s) => s.Sid === "AllowEventBridgeSend",
      );
      const manage = iamStatements.find(
        (s) => s.Sid === "ManageGlueEventRules",
      );
      expect(send.Condition.ArnLike["aws:SourceArn"]).toEqual(manage.Resource);
    });

    it("creates the consumer Lambda with an SQS event source", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-glue-event-rescan$"),
        Handler: "coa_sources.database.glue_event_rescan_handler.handler",
      });
    });

    // The handler returns per-message failures. Without this the whole batch is
    // treated as succeeded, so one bad message is deleted along with the nine
    // good ones and the DLQ never sees it.
    it("reports partial batch failures so a single bad message is retried alone", () => {
      template.hasResourceProperties("AWS::Lambda::EventSourceMapping", {
        FunctionResponseTypes: ["ReportBatchItemFailures"],
        BatchSize: 10,
      });
    });

    // Each message can start a scan, so unbounded fan-out races the status lock.
    it("caps consumer concurrency like the other scan-triggering queues", () => {
      template.hasResourceProperties("AWS::Lambda::EventSourceMapping", {
        FunctionResponseTypes: ["ReportBatchItemFailures"],
        ScalingConfig: { MaximumConcurrency: 5 },
      });
    });

    // Every other queue and Lambda in the stack is monitored; these were not.
    it("alarms on the consumer and its DLQ", () => {
      const names = Object.values(
        template.findResources("AWS::CloudWatch::Alarm"),
      ).map((a) =>
        String(
          (a as { Properties?: { AlarmName?: string } }).Properties
            ?.AlarmName ?? "",
        ),
      );
      for (const needle of [
        "glue-event-rescan-Fault-Count",
        "glue-event-rescan-Throttled-Count",
        "glue-event-dlq-DLQ-Queue-Message-Count",
      ]) {
        expect(names.some((n) => n.includes(needle))).toBe(true);
      }
    });

    // 6x the consumer's 30s timeout, so a redrive cannot race a still-running
    // invocation.
    it("sets the queue visibility timeout to 6x the consumer timeout", () => {
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp("sources-glue-event-queue"),
        VisibilityTimeout: 180,
      });
    });

    // Without it the scan ran and then api_response raised, so every event
    // re-scan logged a failure while having succeeded. Found on a live deploy.
    it("gives the consumer Lambda ALLOWED_ORIGIN so api_response can build a response", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-glue-event-rescan$"),
        Environment: {
          Variables: Match.objectLike({ ALLOWED_ORIGIN: Match.anyValue() }),
        },
      });
    });

    // The shared re-scan path snapshots the namespace language before taking
    // the lock. Without the table name and a read grant every EVENT re-scan
    // fails before it starts.
    it("lets the consumer Lambda read the namespace language with GetItem only", () => {
      const fns = template.findResources("AWS::Lambda::Function", {
        Properties: {
          FunctionName: Match.stringLikeRegexp("sources-glue-event-rescan$"),
        },
      });
      const [fn] = Object.values(fns) as Array<{
        Properties: {
          Role: { "Fn::GetAtt": [string, string] };
          Environment: { Variables: Record<string, unknown> };
        };
      }>;
      expect(
        fn.Properties.Environment.Variables.NAMESPACES_TABLE,
      ).toBeDefined();
      const roleId = fn.Properties.Role["Fn::GetAtt"][0];
      const statements = Object.values(
        template.findResources("AWS::IAM::Policy"),
      )
        .filter((p) =>
          JSON.stringify(
            (p as { Properties: { Roles: unknown } }).Properties.Roles,
          ).includes(roleId),
        )
        .flatMap(
          (p) =>
            (
              p as {
                Properties: {
                  PolicyDocument: { Statement: Array<Record<string, unknown>> };
                };
              }
            ).Properties.PolicyDocument.Statement,
        );
      const read = statements.find((st) => st.Sid === "ReadNamespaceLanguage");
      expect(read).toBeDefined();
      expect(read?.Action).toBe("dynamodb:GetItem");
    });

    it("grants the API Lambda scoped Glue-event rule management", () => {
      template.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Sid: "ManageGlueEventRules",
              Action: Match.arrayWith([
                "events:PutRule",
                "events:PutTargets",
                "events:DeleteRule",
                "events:RemoveTargets",
                "events:DescribeRule",
              ]),
            }),
          ]),
        },
      });
    });

    it("wires the Glue-event env vars onto the Sources API Lambda", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("sources-api$"),
        Environment: {
          Variables: Match.objectLike({
            GLUE_EVENT_QUEUE_ARN: Match.anyValue(),
            GLUE_EVENT_RULE_PREFIX: Match.anyValue(),
          }),
        },
      });
    });
  });

  describe("Source Deletion Worker (async database-source delete)", () => {
    it("gives the delete queue a visibility timeout above the worker timeout", () => {
      // 16 min > the worker's 15 min. Lower would let SQS redeliver a message
      // whose cleanup is still running, duplicating the teardown mid-flight.
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-delete-queue$"),
        VisibilityTimeout: 960,
        SqsManagedSseEnabled: true,
      });
    });

    it("creates a DLQ with 14-day retention and a 3-attempt redrive policy", () => {
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-delete-dlq$"),
        MessageRetentionPeriod: 14 * 24 * 60 * 60,
        SqsManagedSseEnabled: true,
      });
      template.hasResourceProperties("AWS::SQS::Queue", {
        QueueName: Match.stringLikeRegexp(".*sources-delete-queue$"),
        RedrivePolicy: Match.objectLike({ maxReceiveCount: 3 }),
      });
    });

    it("creates the worker with the 15-minute timeout the API cannot give it, ARM64, in VPC", () => {
      // The reason the worker exists: sources-api is capped at 30s and catalog
      // asset teardown scales with table count.
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-delete-worker$"),
        Runtime: "python3.12",
        Architectures: ["arm64"],
        Timeout: 900,
        Handler: "coa_sources.api.source_deletion_worker.handler",
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
      });
    });

    it("reports partial batch failures so one stuck source does not redrive its siblings", () => {
      template.hasResourceProperties("AWS::Lambda::EventSourceMapping", {
        FunctionResponseTypes: ["ReportBatchItemFailures"],
        BatchSize: 1,
      });
    });

    it("gives the API the queue URL so it hands off instead of deleting inline", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-api$"),
        Environment: Match.objectLike({
          Variables: Match.objectLike({
            SOURCE_DELETE_QUEUE_URL: Match.anyValue(),
          }),
        }),
      });
    });

    it("gives the worker every table its cleanup touches", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-delete-worker$"),
        Environment: Match.objectLike({
          Variables: Match.objectLike({
            SOURCES_TABLE: Match.anyValue(),
            SOURCE_SCAN_JOBS_TABLE: Match.anyValue(),
            NAMESPACES_TABLE: Match.anyValue(),
            METADATA_STORE_TABLE_NAME: Match.anyValue(),
          }),
        }),
      });
    });

    it("gives the worker RESOURCE_PREFIX so it derives catalog names itself instead of trusting the message", () => {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp(".*sources-delete-worker$"),
        Environment: Match.objectLike({
          Variables: Match.objectLike({ RESOURCE_PREFIX: "coa-dev-" }),
        }),
      });
    });

    it("alarms the delete queue + DLQ so an orphaned teardown pages, not accumulates silently", () => {
      // monitorQueueWithDlq adds a DLQ max-size alarm dimensioned by the DLQ
      // QueueName. Assert at least one CloudWatch alarm references the
      // sources-delete-dlq — without it a failed async delete piles into the DLQ
      // for 14 days with no signal.
      const alarms = template.findResources("AWS::CloudWatch::Alarm");
      const referencesDeleteDlq = Object.values(alarms).some((alarm) =>
        JSON.stringify(alarm).includes("sources-delete-dlq"),
      );
      expect(referencesDeleteDlq).toBe(true);
    });
  });
  /**
   * The reserved `{prefix}-{env}-datasource-access-*` name is the WHOLE bound on
   * which roles COA will assume — the grants above carry no account restriction
   * on purpose — so a COA-internal role named under it would be assumable by the
   * discovery role and the enrichment task alike.
   *
   * The mechanism that enforces it app-wide lives in
   * `infra/test/aspects/reserved-role-prefix.test.ts`; this is the same property
   * read off the real synthesised template, which is where a regression appears.
   */
  describe("No COA-internal role falls under the reserved prefix", () => {
    it("names no role in this template under coa-dev-datasource-access-", () => {
      const roles = Object.values(template.findResources("AWS::IAM::Role")).map(
        (r) =>
          `${String(r.Properties?.Path ?? "/")}${String(r.Properties?.RoleName ?? "")}`.replace(
            /^\//,
            "",
          ),
      );
      expect(roles.length).toBeGreaterThan(0);
      for (const role of roles) {
        expect(role.startsWith("coa-dev-datasource-access-")).toBe(false);
      }
    });
  });
});

/**
 * Two sources whose derived catalog names alias cannot both be registered, so the
 * digest is the deployment's collision margin.
 *
 * `build_catalog_name` truncates to 41 characters AFTER concatenation, so the digest
 * is what gets cut — only 2 hex digits survive at a 36-character sanitised prefix
 * and none at 38. Its own unit tests cannot catch this, because the prefix is a
 * DEPLOYMENT parameter rather than an input, which is why the check is at synth.
 */
describe("Athena catalog-name prefix budget", () => {
  /**
   * Synthesise the sources stack under a given prefix/env, returning its warnings.
   * `sourcesOnly` gives the prefix/env to the sources stack alone, for a prefix
   * the foundation stacks refuse.
   */
  const synth = (
    context: Record<string, unknown>,
    sourcesOnly = false,
  ): string[] => {
    const app = new cdk.App({
      context: { ...TEST_CONTEXT, ...(sourcesOnly ? {} : context) },
    });
    const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
    const storage = new StorageStack(app, "TestStorage", {
      allowedOrigin: "https://console.example.test",
      network,
      env: TEST_ENV,
    });
    let scope: Construct = app;
    if (sourcesOnly) {
      scope = new Construct(app, "Prefixed");
      for (const [key, value] of Object.entries(context)) {
        scope.node.setContext(key, value);
      }
    }
    const stack = new SourcesStack(scope, "TestSources", {
      allowedOrigin: "https://console.example.test",
      entryRole: entryRoleIn(network),
      network,
      storage,
      env: TEST_ENV,
    });
    // Annotations land as construct metadata; `Annotations.fromStack` is the
    // assertion-library view of them and is what distinguishes "warned" from
    // "threw" — the whole point of the two thresholds below.
    return Annotations.fromStack(stack)
      .findWarning("*", Match.anyValue())
      .map((w) => String(w.entry.data));
  };

  const digestWarnings = (
    context: Record<string, unknown>,
    sourcesOnly = false,
  ): string[] =>
    synth(context, sourcesOnly).filter((message) =>
      message.includes("Sanitised resource prefix"),
    );

  it("is silent for the default prefix", () => {
    // `coa` + `dev` sanitises to `coadev` — 6 characters, whole digest intact.
    expect(digestWarnings({})).toEqual([]);
  });

  // 22, not 19. `build_catalog_name` prepends its second `ds_` only when the name would
  // not start with a letter, and `safe_prefix` is `[a-z0-9]*`, so the 6-character
  // overhead applies only to a DIGIT-leading prefix. For a letter-leading one the
  // overhead is 3 and the whole digest survives to 22.
  it("is silent at 22 sanitised characters when the prefix starts with a letter", () => {
    // 19 + len("dev") = 22 → 41 - 3 - 22 = 16.
    expect(
      digestWarnings({ resource_prefix: "abcdefghijklmnopqrs", env: "dev" }),
    ).toEqual([]);
  });

  it("warns at 23 when the prefix starts with a letter", () => {
    const warnings = digestWarnings({
      resource_prefix: "abcdefghijklmnopqrst",
      env: "dev",
    });
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain("15 of 16 characters survive");
    expect(warnings[0]).toContain("starts with a letter");
  });

  // The digit-leading branch, where the second `ds_` really is prepended:
  // `safe_prefix` keeps digits. The storage stack refuses a digit-leading prefix
  // (an OpenSearch Service domain name starts with a letter), so these cases give
  // the prefix to the sources stack alone.
  it("is silent at 19 but warns at 20 when the prefix starts with a digit", () => {
    // 16 + len("dev") = 19 → 41 - 6 - 19 = 16.
    expect(
      digestWarnings({ resource_prefix: "9bcdefghijklmnop", env: "dev" }, true),
    ).toEqual([]);

    // 17 + len("dev") = 20 → 41 - 6 - 20 = 15.
    const warnings = digestWarnings(
      { resource_prefix: "9bcdefghijklmnopq", env: "dev" },
      true,
    );
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain('"9bcdefghijklmnopqdev" is 20 characters');
    expect(warnings[0]).toContain(
      'starts with a digit, so build_catalog_name prepends a second "ds_"',
    );
    expect(warnings[0]).toContain(
      "at most 19 keep the whole 16-character digest",
    );
    expect(warnings[0]).toContain("15 of 16 characters survive");
    expect(warnings[0]).toContain("less collision margin");
    expect(warnings[0]).toContain(
      'RESOURCE_PREFIX is "9bcdefghijklmnopq-dev-"',
    );
  });

  /**
   * There is no hard failure: the warning is the only signal that the digest is
   * cut. No name of this stack bounds the prefix inside the range where it is: the
   * longest prefixed `iam.Role` name is 24 characters and IAM caps a role name at
   * 64, which only bounds `len(prefix) + len(env)` at 38, where no digest
   * character is left. These cases pin what the check reports on the way there.
   */
  it("keeps 11 digest characters at 27 sanitised characters, letter-leading", () => {
    // 24 + len("dev") = 27 → 41 - 3 - 27 = 11.
    const warnings = digestWarnings({
      resource_prefix: "a".repeat(24),
      env: "dev",
    });
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain("11 of 16 characters survive");
  });

  it("keeps 8 digest characters at 27 sanitised characters, digit-leading", () => {
    // 24 + len("dev") = 27 → 41 - 6 - 27 = 8.
    const warnings = digestWarnings(
      { resource_prefix: `9${"a".repeat(23)}`, env: "dev" },
      true,
    );
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain("8 of 16 characters survive");
  });

  it("still synthesises one character longer, and reports 10 digest characters", () => {
    // 25 + len("dev") = 28 → 41 - 3 - 28 = 10. No role name of this stack is
    // long enough for IAM's limit to refuse this prefix.
    const warnings = digestWarnings({
      resource_prefix: "a".repeat(25),
      env: "dev",
    });
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain("10 of 16 characters survive");
  });

  it("counts the sanitised length, not the raw prefix", () => {
    // `[^a-z0-9]` goes before the budget applies, exactly as `build_catalog_name`
    // does. RESOURCE_PREFIX here is `a-b-c-d-e-f-g-h-i-j-prod-`, 25 raw characters
    // but only 14 sanitised — so a check written against the raw string would warn
    // about a prefix that is entirely fine. (Case folding is not exercised: an
    // uppercase prefix never reaches this check, because S3 rejects the bucket name
    // first.)
    expect(
      digestWarnings({ resource_prefix: "a-b-c-d-e-f-g-h-i-j", env: "prod" }),
    ).toEqual([]);
  });
});

// The Dockerfile pins the base digest and runs `dnf upgrade --releasever=latest`,
// the only mechanism that pulls AL2023 security updates in past the pinned snapshot.
describe("kg-build Dockerfile CVE hygiene", () => {
  const dockerfile = fs.readFileSync(
    path.join(
      __dirname,
      "..",
      "..",
      "..",
      "packages",
      "sources",
      "documents",
      "kg-build",
      "Dockerfile",
    ),
    "utf8",
  );

  test("pins the base image to a digest, not a mutable tag", () => {
    const from = dockerfile.match(
      /^FROM .*amazonlinux:2023-minimal(@sha256:[a-f0-9]{64})?/m,
    );
    expect(from).not.toBeNull();
    expect(from?.[1]).toMatch(/@sha256:[a-f0-9]{64}/);
    expect(dockerfile).not.toMatch(/amazonlinux:2023-minimal\s*$/m);
  });

  test("runs dnf upgrade against the latest AL2023 release so OS security updates are applied", () => {
    // AL2023 locks dnf to the base image's repo snapshot; without
    // --releasever=latest a stale digest pin freezes the OS patch level.
    expect(dockerfile).toMatch(/dnf upgrade -y --releasever=latest/);
  });

  test("never ships a pip with a vendored SBOM", () => {
    expectNoVendoredPipSbom(dockerfile);
  });
});

// The preprocessing image builds on the Lambda Python base, whose only pip is
// removed after the last install: nothing runs it at runtime.
describe("preprocessing Dockerfile CVE hygiene", () => {
  const dockerfile = fs.readFileSync(
    path.join(
      __dirname,
      "..",
      "..",
      "..",
      "packages",
      "sources",
      "documents",
      "preprocessing",
      "Dockerfile",
    ),
    "utf8",
  );

  test("uninstalls pip after its last use and checks it is gone", () => {
    expectPipUninstalledLast(dockerfile);
  });
});

// The database enrichment image shares the AL2023 base and pip handling of the
// kg-build image above.
describe("database enrichment Dockerfile CVE hygiene", () => {
  const dockerfile = fs.readFileSync(
    path.join(
      __dirname,
      "..",
      "..",
      "..",
      "packages",
      "sources",
      "database",
      "enrichment",
      "Dockerfile",
    ),
    "utf8",
  );

  test("never ships a pip with a vendored SBOM", () => {
    expectNoVendoredPipSbom(dockerfile);
  });
});
