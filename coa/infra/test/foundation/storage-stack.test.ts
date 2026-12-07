// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import { Template, Match } from "aws-cdk-lib/assertions";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { StorageStack } from "../../lib/stacks/foundation/storage-stack";

const TEST_ENV = { account: "123456789012", region: "cn-northwest-1" };

function buildStacks(context: Record<string, string> = {}): {
  network: NetworkStack;
  template: Template;
} {
  const app = new cdk.App({ context });
  const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
  const storage = new StorageStack(app, "TestStorage", {
    allowedOrigin: "https://console.example.test",
    network,
    env: TEST_ENV,
  });
  return { network, template: Template.fromStack(storage) };
}

describe("StorageStack", () => {
  describe("Neptune", () => {
    it("creates a Neptune subnet group in private subnets", () => {
      const { template } = buildStacks();
      template.resourceCountIs("AWS::Neptune::DBSubnetGroup", 1);
    });

    it("creates a Neptune cluster with IAM auth and encryption enabled", () => {
      const { template } = buildStacks();
      template.hasResourceProperties("AWS::Neptune::DBCluster", {
        IamAuthEnabled: true,
        StorageEncrypted: true,
      });
    });

    it("sets backup retention to 7 days", () => {
      const { template } = buildStacks();
      template.hasResourceProperties("AWS::Neptune::DBCluster", {
        BackupRetentionPeriod: 7,
      });
    });

    /** The storage stack of an app with the given context. */
    const storageWith = (context: Record<string, string>): Template => {
      const app = new cdk.App({ context });
      const network = new NetworkStack(app, "TestNetworkCtx", {
        env: TEST_ENV,
      });
      return Template.fromStack(
        new StorageStack(app, "TestStorageCtx", {
          allowedOrigin: "https://console.example.test",
          network,
          env: TEST_ENV,
        }),
      );
    };

    // The environment's name does not decide this: `prod` is treated as any other.
    it.each([undefined, "dev", "prod", "v3"])(
      "the graph is kept by default, its deletion protection left to the step after creation (env=%s)",
      (env) => {
        const template = storageWith(env ? { env } : {});
        // Not in the template: a protected cluster cannot be deleted by the
        // rollback of a failed first creation (ROLLBACK_FAILED).
        const [cluster] = Object.values(
          template.findResources("AWS::Neptune::DBCluster"),
        );
        expect(cluster.Properties).not.toHaveProperty("DeletionProtection");
        for (const type of [
          "AWS::Neptune::DBCluster",
          "AWS::Neptune::DBInstance",
          // The cluster uses it, so it cannot be deleted while the cluster stays.
          "AWS::Neptune::DBSubnetGroup",
        ]) {
          template.hasResource(type, {
            DeletionPolicy: "RetainExceptOnCreate",
            UpdateReplacePolicy: "Retain",
          });
        }
      },
    );

    it.each(["dev", "prod"])(
      "the graph goes with the stack in a deployment declared ephemeral (env=%s)",
      (env) => {
        const template = storageWith({ env, data_retention: "ephemeral" });
        template.hasResourceProperties("AWS::Neptune::DBCluster", {
          DeletionProtection: false,
        });
        template.hasResource("AWS::Neptune::DBCluster", {
          DeletionPolicy: "Delete",
        });
        template.hasResource("AWS::Neptune::DBInstance", {
          DeletionPolicy: "Delete",
        });
      },
    );

    it("the buckets are kept, and not emptied, by default", () => {
      const template = storageWith({});
      const buckets = Object.values(template.findResources("AWS::S3::Bucket"));
      expect(buckets).toHaveLength(4);
      for (const bucket of buckets) {
        expect(bucket.DeletionPolicy).toBe("RetainExceptOnCreate");
        expect(bucket.UpdateReplacePolicy).toBe("Retain");
      }
      template.resourceCountIs("Custom::S3AutoDeleteObjects", 0);
    });

    it("the buckets are emptied and deleted with an ephemeral deployment", () => {
      const template = storageWith({ data_retention: "ephemeral" });
      const buckets = Object.values(template.findResources("AWS::S3::Bucket"));
      expect(buckets).toHaveLength(4);
      for (const bucket of buckets) {
        expect(bucket.DeletionPolicy).toBe("Delete");
      }
      template.resourceCountIs("Custom::S3AutoDeleteObjects", 4);
    });

    it("creates a Neptune instance with r7g.large by default", () => {
      const { template } = buildStacks();
      template.hasResourceProperties("AWS::Neptune::DBInstance", {
        DBInstanceClass: "db.r7g.large",
      });
    });

    it("honours the neptune_instance_class context override", () => {
      const app = new cdk.App();
      app.node.setContext("neptune_instance_class", "db.r7g.2xlarge");
      const network = new NetworkStack(app, "TestNetworkNeptune", {
        env: TEST_ENV,
      });
      const storage = new StorageStack(app, "TestStorageNeptune", {
        allowedOrigin: "https://console.example.test",
        network,
        env: TEST_ENV,
      });
      Template.fromStack(storage).hasResourceProperties(
        "AWS::Neptune::DBInstance",
        {
          DBInstanceClass: "db.r7g.2xlarge",
        },
      );
    });
  });

  describe("Vector store domain", () => {
    it.each(["dev", "tst", "demo", "pentest", "beta", "prod", undefined])(
      "the vector domain is VPC-only for env=%s",
      (envName) => {
        const app = new cdk.App();
        if (envName) app.node.setContext("env", envName);
        const network = new NetworkStack(app, "N", { env: TEST_ENV });
        const storage = new StorageStack(app, "S", {
          allowedOrigin: "https://console.example.test",
          network,
          env: TEST_ENV,
        });
        const template = Template.fromStack(storage);
        const domains = Object.values(
          template.findResources("AWS::OpenSearchService::Domain"),
        );
        expect(domains).toHaveLength(1);
        // A domain with VPCOptions has no public endpoint.
        const { VPCOptions } = domains[0].Properties;
        expect(VPCOptions.SubnetIds.length).toBeGreaterThanOrEqual(1);
        expect(VPCOptions.SecurityGroupIds).toEqual([
          { "Fn::ImportValue": expect.stringMatching(/AossSG/) },
        ]);
        template.resourceCountIs(
          "AWS::OpenSearchServerless::SecurityPolicy",
          0,
        );
      },
    );

    it("places the databases in the named private subnets of an imported VPC", () => {
      // As app.ts does it: no stack env, and here no credentials either.
      const saved = { ...process.env };
      delete process.env.CDK_DEFAULT_ACCOUNT;
      delete process.env.CDK_DEFAULT_REGION;
      const privateSubnets = [
        "subnet-0a00000000000002a",
        "subnet-0b00000000000002b",
      ];
      try {
        const app = new cdk.App({
          context: {
            env: "tst",
            vpc_id: "vpc-0abc123",
            vpc_cidr_block: "10.60.0.0/16",
            vpc_azs: "cn-northwest-1a,cn-northwest-1b",
            vpc_public_subnet_ids:
              "subnet-0a00000000000001a,subnet-0b00000000000001b",
            vpc_private_subnet_ids: privateSubnets.join(","),
            execute_api_vpc_endpoint_id: "vpce-0abc123def4567890",
          },
        });
        const network = new NetworkStack(app, "TestNetwork");
        const storage = new StorageStack(app, "TestStorage", {
          allowedOrigin: "https://console.example.test",
          network,
        });
        const template = Template.fromStack(storage);

        expect(cdk.Token.isUnresolved(storage.account)).toBe(true);
        // The graph database's subnet group spans both zones.
        template.hasResourceProperties("AWS::Neptune::DBSubnetGroup", {
          SubnetIds: privateSubnets,
        });
        const [domain] = Object.values(
          template.findResources("AWS::OpenSearchService::Domain"),
        );
        expect(domain.Properties.VPCOptions.SubnetIds).toEqual([
          privateSubnets[0],
        ]);
        expect(domain.Properties.DomainName).toBe("coa-tst-vector-store");
        app.synth();
      } finally {
        process.env = { ...saved };
      }
    });

    it("does NOT create a broad admin/data-access policy on the domain", () => {
      const { template } = buildStacks();
      // Data-plane access is granted to specific workload roles in their own
      // service stacks — the storage stack must not seed a standing admin grant.
      const [domain] = Object.values(
        template.findResources("AWS::OpenSearchService::Domain"),
      );
      const policy = domain.Properties.AccessPolicies;
      expect(JSON.stringify(policy)).not.toContain(":role/Admin");
      // Without listed operators, only the deployment's own roles pass the Deny.
      const deny = policy.Statement.find(
        (s: { Effect: string }) => s.Effect === "Deny",
      );
      expect(deny.Condition.ArnNotLike["aws:PrincipalArn"]).toEqual([
        "arn:aws-cn:iam::123456789012:role/coa-dev-*",
      ]);
    });

    it("gives the domain a valid name with a long resource_prefix", () => {
      const { template } = buildStacks({
        resource_prefix: "coa-demo-long-prefix",
        env: "staging",
      });
      const [domain] = Object.values(
        template.findResources("AWS::OpenSearchService::Domain"),
      );
      // OpenSearch Service domain names: 3-28 characters, lowercase letters,
      // digits and hyphens, starting with a letter.
      expect(domain.Properties.DomainName).toMatch(/^[a-z][a-z0-9-]{2,27}$/);
      expect(domain.Properties.DomainName).toMatch(/^coa-demo-long-prefix-/);
    });
  });

  describe("Ontology artifacts bucket", () => {
    it("has a CORS rule allowing browser GET/HEAD/PUT (presigned upload + large-Turtle download)", () => {
      const { template } = buildStacks();
      // Without this rule the browser blocks the presigned request with a
      // NetworkError, even though server-side access succeeds. GET/HEAD are
      // needed to fetch large proposal Turtle directly from S3 (too big to
      // inline through the 6 MB API Gateway / Lambda response limit).
      template.hasResourceProperties("AWS::S3::Bucket", {
        BucketName: Match.stringLikeRegexp("ontology-artifacts-"),
        CorsConfiguration: {
          CorsRules: Match.arrayWith([
            Match.objectLike({
              AllowedMethods: ["GET", "HEAD", "PUT"],
              AllowedHeaders: ["*"],
              ExposedHeaders: ["ETag", "Content-Length", "Content-Type"],
              // The one origin the stack was told: never a wildcard.
              AllowedOrigins: ["https://console.example.test"],
            }),
          ]),
        },
      });
    });

    it.each([
      ["no origin at all", undefined, /allowedOrigin is required/],
      ["an empty origin", "", /allowedOrigin is required/],
      ["the wildcard the stack used to fall back to", "*", /must be one origin/],
      ["a wildcard host", "https://*.example.com", /must be one origin/],
      ["two origins", "https://a.example.com,https://b.example.com", /must be one origin/],
      ["an origin with a path", "https://console.example.test/app", /must be one origin/],
      ["an origin with a trailing slash", "https://console.example.test/", /must be one origin/],
      ["plain http to a host", "http://console.example.test", /must be one origin/],
    ])("refuses %s: there is no default", (_what, origin, message) => {
      const app = new cdk.App();
      const network = new NetworkStack(app, "N", { env: TEST_ENV });
      expect(
        () =>
          new StorageStack(app, "S", {
            network,
            env: TEST_ENV,
            allowedOrigin: origin as string,
          }),
      ).toThrow(message);
    });

    it("no bucket of the stack answers every origin", () => {
      const { template } = buildStacks();
      const buckets = Object.values(template.findResources("AWS::S3::Bucket"));
      const origins = buckets.flatMap((bucket) =>
        (bucket.Properties.CorsConfiguration?.CorsRules ?? []).flatMap(
          (rule: { AllowedOrigins: string[] }) => rule.AllowedOrigins,
        ),
      );
      expect(origins.length).toBeGreaterThan(0);
      expect(origins.filter((origin: string) => origin.includes("*"))).toEqual(
        [],
      );
    });

    it("uses the provided allowedOrigin in the CORS rule when set", () => {
      const app = new cdk.App();
      const network = new NetworkStack(app, "TestNetwork2", { env: TEST_ENV });
      const storage = new StorageStack(app, "TestStorage2", {
        network,
        env: TEST_ENV,
        allowedOrigin: "https://example.cloudfront.net",
      });
      Template.fromStack(storage).hasResourceProperties("AWS::S3::Bucket", {
        BucketName: Match.stringLikeRegexp("ontology-artifacts-"),
        CorsConfiguration: {
          CorsRules: Match.arrayWith([
            Match.objectLike({
              AllowedOrigins: ["https://example.cloudfront.net"],
            }),
          ]),
        },
      });
    });
  });

  describe("S3 access logging", () => {
    it("provisions a dedicated access-logs target bucket", () => {
      const { template } = buildStacks();
      template.hasResourceProperties("AWS::S3::Bucket", {
        BucketName: Match.stringLikeRegexp("storage-logs-"),
        PublicAccessBlockConfiguration: {
          BlockPublicAcls: true,
          BlockPublicPolicy: true,
          IgnorePublicAcls: true,
          RestrictPublicBuckets: true,
        },
        LifecycleConfiguration: {
          Rules: Match.arrayWith([
            Match.objectLike({ ExpirationInDays: 90, Status: "Enabled" }),
          ]),
        },
      });
    });

    it("enables server access logging on each data bucket with a distinct prefix", () => {
      const { template } = buildStacks();
      for (const [namePattern, prefix] of [
        ["athena-results-", "athena-results/"],
        ["athena-spill-", "athena-spill/"],
        ["ontology-artifacts-", "ontology-artifacts/"],
      ] as const) {
        template.hasResourceProperties("AWS::S3::Bucket", {
          BucketName: Match.stringLikeRegexp(namePattern),
          LoggingConfiguration: Match.objectLike({
            LogFilePrefix: prefix,
          }),
        });
      }
    });

    it("does not make the access-logs bucket self-log (avoids a delivery loop)", () => {
      const { template } = buildStacks();
      const buckets = template.findResources("AWS::S3::Bucket");
      const logBucket = Object.values(buckets).find((b: any) =>
        JSON.stringify(b.Properties?.BucketName ?? "").includes("storage-logs"),
      ) as any;
      expect(logBucket).toBeDefined();
      expect(logBucket.Properties.LoggingConfiguration).toBeUndefined();
    });
  });

  describe("Outputs", () => {
    it("exports Neptune endpoint, port, OpenSearch endpoint and collection name", () => {
      const { template } = buildStacks();
      expect(
        Object.keys(template.findOutputs("NeptuneClusterEndpointOutput"))
          .length,
      ).toBe(1);
      expect(
        Object.keys(template.findOutputs("NeptunePortOutput")).length,
      ).toBe(1);
      expect(
        Object.keys(template.findOutputs("OpenSearchEndpointOutput")).length,
      ).toBe(1);
      expect(
        Object.keys(template.findOutputs("OpenSearchCollectionNameOutput"))
          .length,
      ).toBe(1);
    });
  });
});

describe("StorageStack — vector store (managed OpenSearch Service domain)", () => {
  function build(context: Record<string, string> = {}) {
    const app = new cdk.App({ context });
    const network = new NetworkStack(app, "CnNetwork", { env: TEST_ENV });
    const storage = new StorageStack(app, "CnStorage", {
      allowedOrigin: "https://console.example.test",
      network,
      env: TEST_ENV,
    });
    return {
      network,
      storage,
      template: Template.fromStack(storage),
      networkTemplate: Template.fromStack(network),
    };
  }

  it("creates no OpenSearch Serverless resource", () => {
    const { template } = build();
    for (const type of [
      "AWS::OpenSearchServerless::Collection",
      "AWS::OpenSearchServerless::CollectionGroup",
      "AWS::OpenSearchServerless::SecurityPolicy",
      "AWS::OpenSearchServerless::AccessPolicy",
    ]) {
      template.resourceCountIs(type, 0);
    }
  });

  it("creates one VPC-only domain behind the network stack's existing vector-store group", () => {
    const { template, network } = build();
    template.resourceCountIs("AWS::OpenSearchService::Domain", 1);
    const domain = Object.values(
      template.findResources("AWS::OpenSearchService::Domain"),
    )[0].Properties;
    expect(domain.DomainName).toBe("coa-dev-vector-store");
    expect(domain.VPCOptions.SubnetIds).toHaveLength(1);
    expect(domain.VPCOptions.SecurityGroupIds).toEqual([
      {
        "Fn::ImportValue": expect.stringMatching(/CnNetwork.*AossSG/),
      },
    ]);
    expect(domain.EncryptionAtRestOptions.Enabled).toBe(true);
    expect(domain.NodeToNodeEncryptionOptions.Enabled).toBe(true);
    expect(domain.DomainEndpointOptions.EnforceHTTPS).toBe(true);
    // No second security group: the three consumer rules already exist on it.
    template.resourceCountIs("AWS::EC2::SecurityGroup", 0);
    expect(network.aossSecurityGroup).toBeDefined();
  });

  it("denies principals outside the deployment, and admits listed operators", () => {
    const denyOf = (template: Template) => {
      const domain = Object.values(
        template.findResources("AWS::OpenSearchService::Domain"),
      )[0].Properties;
      return domain.AccessPolicies.Statement.find(
        (s: { Effect: string }) => s.Effect === "Deny",
      );
    };
    const plain = denyOf(build().template);
    expect(plain.Condition.ArnNotLike["aws:PrincipalArn"]).toEqual([
      "arn:aws-cn:iam::123456789012:role/coa-dev-*",
    ]);
    const withOperators = denyOf(
      build({
        opensearch_operator_principal_arns:
          "arn:aws-cn:iam::123456789012:role/ops-a, arn:aws-cn:iam::123456789012:user/ops-b",
      }).template,
    );
    expect(withOperators.Condition.ArnNotLike["aws:PrincipalArn"]).toEqual([
      "arn:aws-cn:iam::123456789012:role/coa-dev-*",
      "arn:aws-cn:iam::123456789012:role/ops-a",
      "arn:aws-cn:iam::123456789012:user/ops-b",
    ]);
  });

  it("refuses an operator value that is not an IAM ARN", () => {
    expect(() =>
      build({ opensearch_operator_principal_arns: "ops-role" }),
    ).toThrow(/opensearch_operator_principal_arns/);
  });

  // The list goes into the domain's ArnNotLike condition; an entry that
  // matches every principal would make the Deny exclude nobody.
  it.each([
    "arn:aws-cn:iam::*:*",
    "arn:aws-cn:iam::123456789012:*",
    "arn:aws-cn:iam::123456789012:role/*",
    "arn:aws-cn:iam::123456789012:role/?ps",
    "arn:aws-cn:iam::123456789012:user/*",
    "arn:aws-cn:iam::*:role/ops",
    "arn:aws-cn:iam::123456789012:root",
    "arn:aws-cn:sts::123456789012:assumed-role/ops/session",
    "arn:aws:iam::123456789012:role/ops", // another partition
    "arn:aws-cn:iam::12345678901:role/ops",
    "arn:aws-cn:iam::123456789012:role/",
  ])("refuses the operator principal %s", (arn) => {
    expect(() => build({ opensearch_operator_principal_arns: arn })).toThrow(
      /opensearch_operator_principal_arns/,
    );
    expect(() =>
      build({
        opensearch_operator_principal_arns: `arn:aws-cn:iam::123456789012:role/ops, ${arn}`,
      }),
    ).toThrow(/opensearch_operator_principal_arns/);
  });

  it("accepts roles and users of the stack's partition, a path and a trailing wildcard included", () => {
    for (const arn of [
      "arn:aws-cn:iam::123456789012:role/ops",
      "arn:aws-cn:iam::123456789012:role/team/ops-*",
      "arn:aws-cn:iam::123456789012:user/alice",
    ]) {
      expect(() =>
        build({ opensearch_operator_principal_arns: arn }),
      ).not.toThrow();
    }
  });

  it("keeps the three /opensearch/* parameter names, holding the domain's values", () => {
    const { template } = build();
    const byName = (suffix: string) =>
      Object.values(template.findResources("AWS::SSM::Parameter")).find(
        (p) => p.Properties.Name === `/coa/opensearch/${suffix}`,
      )!.Properties.Value;
    expect(JSON.stringify(byName("endpoint"))).toMatch(
      /https:\/\/.*DomainEndpoint/,
    );
    expect(byName("collection-name")).toBe("coa-dev-vector-store");
    expect(JSON.stringify(byName("collection-arn"))).toMatch(
      /:es:.*domain\/coa-dev-vector-store/,
    );
  });

  it("says which backend the three parameters and the outputs describe", () => {
    const { template } = build();
    const descriptions = Object.values(
      template.findResources("AWS::SSM::Parameter"),
    )
      .filter((p) => String(p.Properties.Name).includes("/opensearch/"))
      .map((p) => p.Properties.Description as string);
    expect(descriptions).toHaveLength(3);
    for (const description of descriptions) {
      expect(description).toMatch(/OpenSearch Service domain/);
      expect(description).not.toMatch(/Serverless/);
    }
    const outputs = template.toJSON().Outputs;
    // The logical ids are upstream's, so whatever reads them by name finds them.
    expect(outputs.OpenSearchEndpointOutput.Description).toMatch(
      /OpenSearch Service domain/,
    );
    expect(outputs.OpenSearchCollectionNameOutput.Description).toMatch(
      /index prefix/,
    );
  });

  it("takes the TLS policy and the engine version from context, with the construct's defaults otherwise", () => {
    const domainOf = (context: Record<string, string> = {}) =>
      Object.values(
        build(context).template.findResources("AWS::OpenSearchService::Domain"),
      )[0].Properties;
    expect(domainOf().DomainEndpointOptions.TLSSecurityPolicy).toBe(
      "Policy-Min-TLS-1-2-PFS-2023-10",
    );
    expect(domainOf().EngineVersion).toBe("OpenSearch_3.9");
    const fallback = domainOf({
      opensearch_tls_security_policy: "Policy-Min-TLS-1-2-2019-07",
      opensearch_engine_version: "OpenSearch_2.19",
    });
    expect(fallback.DomainEndpointOptions.TLSSecurityPolicy).toBe(
      "Policy-Min-TLS-1-2-2019-07",
    );
    expect(fallback.EngineVersion).toBe("OpenSearch_2.19");
  });

  it("refuses a TLS policy or engine version that is not of the documented shape", () => {
    expect(() => build({ opensearch_tls_security_policy: "TLSv1.0" })).toThrow(
      /opensearch_tls_security_policy/,
    );
    expect(() =>
      build({ opensearch_tls_security_policy: "Policy-Min-TLS-1-0-2019-07" }),
    ).toThrow(/TLS 1.2/);
    expect(() => build({ opensearch_engine_version: "7.10" })).toThrow(
      /opensearch_engine_version/,
    );
  });
});
