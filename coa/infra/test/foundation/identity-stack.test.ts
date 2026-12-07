// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The identity stack (phase 1 of a deployment): the entry on the Elastic IP
 * handed in, the self-hosted identity provider that the Launchpad console
 * shares, and the security group token verifiers attach to reach its
 * JWKS-only listener.
 */

import * as cdk from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";
import {
  IdentityStack,
  selfHostedIdpAuthProps,
} from "../../lib/stacks/foundation/identity-stack";
import { IdpType, SsmConfig } from "../../lib/types";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";

const CHINA_ENV = { account: "123456789012", region: "cn-northwest-1" };

type Json = Record<string, any>;

/**
 * What the addresses stack hands in: the entry's Elastic IP and the Launchpad
 * console's origin. A test that leaves one out passes it as an empty string.
 */
const ADDRESSES = {
  entry_eip_allocation_id: "eipalloc-0123456789abcdef0",
  entry_ip_address: "203.0.113.10",
  launchpad_origin: "https://203.0.113.20:8443",
};

function build(context: Record<string, string> = {}) {
  const app = new cdk.App({ context: { ...ADDRESSES, ...context } });
  const network = new NetworkStack(app, "coa-dev-network", { env: CHINA_ENV });
  const identity = new IdentityStack(app, "coa-dev-identity", {
    env: CHINA_ENV,
    network,
    initialAdminEmail: "admin@example.com",
  });
  return {
    app,
    network,
    identity,
    template: Template.fromStack(identity).toJSON() as Json,
    networkTemplate: Template.fromStack(network).toJSON() as Json,
  };
}

const ofType = (template: Json, type: string): [string, Json][] =>
  Object.entries<Json>(template.Resources).filter(([, r]) => r.Type === type);

/** Ingress rules whose target is the identity provider task's group, by port. */
function idpIngress(template: Json): { port: number; source: string }[] {
  const [serviceGroupId] = ofType(template, "AWS::EC2::SecurityGroup").find(
    ([, r]) => /identity provider task/.test(r.Properties.GroupDescription),
  )!;
  const rules: { port: number; source: string }[] = [];
  for (const [, rule] of ofType(template, "AWS::EC2::SecurityGroupIngress")) {
    const target = JSON.stringify(rule.Properties.GroupId);
    if (!target.includes(serviceGroupId)) continue;
    rules.push({
      port: rule.Properties.FromPort,
      source: JSON.stringify(
        rule.Properties.SourceSecurityGroupId ?? rule.Properties.CidrIp,
      ),
    });
  }
  // Inline rules on the group itself count too.
  const inline =
    template.Resources[serviceGroupId].Properties.SecurityGroupIngress ?? [];
  for (const rule of inline) {
    rules.push({
      port: rule.FromPort,
      source: JSON.stringify(rule.SourceSecurityGroupId ?? rule.CidrIp),
    });
  }
  return rules.sort((a, b) => a.port - b.port);
}

describe("IdentityStack", () => {
  it("allocates no Elastic IP: the origin and issuer are built from the address handed in", () => {
    const { template, identity } = build();
    expect(ofType(template, "AWS::EC2::EIP")).toHaveLength(0);
    expect(identity.entryOrigin).toBe("https://203.0.113.10:8443");
    expect(identity.entryAllocationId).toBe("eipalloc-0123456789abcdef0");
    expect(template.Outputs.IssuerUrl.Value).toBe(
      "https://203.0.113.10:8443/idp/realms/platform",
    );
    expect(template.Outputs.EntryIpAddress.Value).toBe("203.0.113.10");
    expect(template.Outputs.EntryAllocationId.Value).toBe(
      "eipalloc-0123456789abcdef0",
    );
    const [[, balancer]] = ofType(
      template,
      "AWS::ElasticLoadBalancingV2::LoadBalancer",
    );
    expect(balancer.Properties.SubnetMappings).toEqual([
      expect.objectContaining({ AllocationId: "eipalloc-0123456789abcdef0" }),
    ]);
  });

  it("refuses to synthesize without the entry's address: nothing here allocates one", () => {
    const missing =
      /entry's address is not set: entry_eip_allocation_id .* and entry_ip_address .* are both required/;
    expect(() =>
      build({ entry_eip_allocation_id: "", entry_ip_address: "" }),
    ).toThrow(missing);
    expect(() => build({ entry_ip_address: "  " })).toThrow(missing);
    expect(() => build({ entry_eip_allocation_id: "" })).toThrow(missing);
    expect(() =>
      build({ entry_eip_allocation_id: "", entry_ip_address: "" }),
    ).toThrow(/platform\/addresses/);
  });

  it("refuses values that are not an allocation id or an IPv4 address", () => {
    expect(() => build({ entry_eip_allocation_id: "eip-123" })).toThrow(
      /must be an Elastic IP allocation id/,
    );
    expect(() => build({ entry_ip_address: "entry.example.com" })).toThrow(
      /must be an IPv4 address/,
    );
  });

  it("refuses to synthesize without the Launchpad origin, or with one that is not https://<IPv4>:<port>", () => {
    expect(() => build({ launchpad_origin: "" })).toThrow(
      /launchpad_origin \(SCL_LAUNCHPAD_ORIGIN\) is required/,
    );
    for (const bad of [
      "http://203.0.113.20:8443",
      "https://203.0.113.20",
      "https://203.0.113.20:8443/",
      "https://203.0.113.20:8443/api/auth/oidc/callback",
      "https://console.example.com:8443",
      "https://203.0.113.256:8443",
      "https://203.0.113.20:443",
      "https://203.0.113.20:70000",
      "203.0.113.20",
    ]) {
      expect(() => build({ launchpad_origin: bad })).toThrow(
        /launchpad_origin must be https:\/\/<IPv4 address>:<port>/,
      );
    }
    // The entry's own address is a mix-up of the two addresses: the same origin
    // given twice, or another port on it (a hand-copied address).
    for (const onTheEntry of [
      "https://203.0.113.10:8443",
      "https://203.0.113.10:9443",
      "https://203.0.113.10:8444",
    ]) {
      expect(() => build({ launchpad_origin: onTheEntry })).toThrow(
        /launchpad_origin \(https:\/\/203\.0\.113\.10:\d+\) is on the entry's own address \(203\.0\.113\.10\)/,
      );
    }
    // Another address on the entry's port is what the addresses stack hands out.
    expect(
      build({ launchpad_origin: "https://203.0.113.11:8443" }).identity
        .launchpadOrigin,
    ).toBe("https://203.0.113.11:8443");
  });

  it("the first deployment already registers the Launchpad callback: the initializer is given the origin", () => {
    const { template, identity } = build();
    expect(identity.launchpadOrigin).toBe("https://203.0.113.20:8443");
    expect(identity.idp.launchpadRedirectUri).toBe(
      "https://203.0.113.20:8443/api/auth/oidc/callback",
    );
    const [[, initialization]] = ofType(
      template,
      "Custom::CoaIdpInitialization",
    );
    expect(initialization.Properties.LaunchpadOrigin).toBe(
      "https://203.0.113.20:8443",
    );
    const [[, initializer]] = ofType(template, "AWS::Lambda::Function").filter(
      ([, r]) => r.Properties.Handler === "handler.handler",
    );
    expect(initializer.Properties.Environment.Variables).toMatchObject({
      IDP_LAUNCHPAD_ORIGIN: "https://203.0.113.20:8443",
      IDP_LAUNCHPAD_CLIENT_ID: "launchpad-web",
    });
    expect(template.Outputs.LaunchpadOrigin.Value).toBe(
      "https://203.0.113.20:8443",
    );
    expect(template.Outputs.LaunchpadRedirectUri.Value).toBe(
      "https://203.0.113.20:8443/api/auth/oidc/callback",
    );
    // The issuer stays on the entry's address.
    expect(template.Outputs.IssuerUrl.Value).not.toContain("203.0.113.20");
  });

  it("Keycloak can tell the Launchpad console that a session ended: one egress rule to the console's address, and trust in the entry's authority", () => {
    const { template } = build();
    const [, serviceGroup] = ofType(template, "AWS::EC2::SecurityGroup").find(
      ([, r]) => /identity provider task/.test(r.Properties.GroupDescription),
    )!;
    const toAddresses = (serviceGroup.Properties.SecurityGroupEgress as Json[])
      .map((rule) => `${rule.CidrIp}:${rule.FromPort}-${rule.ToPort}`)
      .sort();
    // AWS endpoints, and the console's own address and port: no other address.
    expect(toAddresses).toEqual([
      "0.0.0.0/0:443-443",
      "203.0.113.20/32:8443-8443",
    ]);

    const [, task] = ofType(template, "AWS::ECS::TaskDefinition").find(
      ([, t]) =>
        t.Properties.ContainerDefinitions.some(
          (c: Json) => c.Name === "keycloak",
        ),
    )!;
    const keycloak = task.Properties.ContainerDefinitions.find(
      (c: Json) => c.Name === "keycloak",
    );
    // The CA certificate that also signs the console's certificate: read from
    // the entry contract's parameter when the task starts, never copied.
    const [caParameterId] = ofType(template, "AWS::SSM::Parameter").find(
      ([, r]) => r.Properties.Name === "/coa/dev/entry/ca-certificate",
    )!;
    const trusted = keycloak.Secrets.find(
      (s: Json) => s.Name === "KC_TRUSTED_CA_PEM",
    );
    expect(JSON.stringify(trusted.ValueFrom)).toContain(caParameterId);
    const [[certificatesId]] = ofType(template, "Custom::CoaEntryCertificates");
    expect(keycloak.Environment).toEqual(
      expect.arrayContaining([
        {
          Name: "KC_TRUSTED_CA_FINGERPRINT",
          Value: { "Fn::GetAtt": [certificatesId, "CaFingerprintSha256"] },
        },
      ]),
    );
  });

  it("the first deployment already issues the Launchpad console's certificate, from the entry's authority, into a secret of its own", () => {
    const { template, identity } = build();
    const [[, certificates]] = ofType(template, "Custom::CoaEntryCertificates");
    const secrets = ofType(template, "AWS::SecretsManager::Secret");
    const [[launchpadSecretId, launchpadSecret]] = secrets.filter(
      ([, r]) => r.Properties.Name === "coa-dev-entry/launchpad-tls",
    );
    expect(launchpadSecret.Properties.SecretString).toBeUndefined();
    expect(launchpadSecret.Properties.GenerateSecretString).toEqual({});
    // One resource, one authority: the entry's certificate for the entry's
    // address, the console's for the console's address, in separate secrets.
    expect(certificates.Properties.IpAddresses).toEqual(["203.0.113.10"]);
    expect(certificates.Properties.AdditionalCertificates).toEqual([
      {
        Name: "Launchpad",
        SecretArn: { Ref: launchpadSecretId },
        IpAddresses: ["203.0.113.20"],
        DnsNames: [],
      },
    ]);
    expect(certificates.Properties.TlsSecretArn).not.toEqual({
      Ref: launchpadSecretId,
    });
    expect(
      identity.resolve(identity.launchpadCertificate.tlsSecret.secretArn),
    ).toEqual({ Ref: launchpadSecretId });
    expect(template.Outputs.LaunchpadTlsSecretArn.Value).toEqual({
      Ref: launchpadSecretId,
    });
    expect(template.Outputs.LaunchpadCertificateNotAfter.Value).toEqual({
      "Fn::GetAtt": [
        expect.stringMatching(/^EntryCertificate[0-9A-F]{8}$/),
        "LaunchpadCertificateNotAfter",
      ],
    });
    // Nothing in this stack reads the console's private key: the entry task
    // reads its own secret, and only the issuing function writes this one.
    const readers = ofType(template, "AWS::IAM::Policy").filter(([, policy]) =>
      (
        policy.Properties.PolicyDocument.Statement as {
          Action: string | string[];
          Resource: unknown;
        }[]
      ).some(
        (statement) =>
          JSON.stringify(statement.Resource).includes(launchpadSecretId) &&
          [statement.Action].flat().includes("secretsmanager:GetSecretValue"),
      ),
    );
    expect(readers).toEqual([]);
  });

  it("registers the identity provider in the network stack's Cloud Map namespace, under its full name", () => {
    const { template, identity } = build();
    expect(identity.idp.internalJwksDomain).toBe("coa-dev-services.local");
    expect(identity.idp.internalJwksUri).toBe(
      "http://idp.coa-dev-services.local:8081/idp/realms/platform/protocol/openid-connect/certs",
    );
    expect(identity.idp.internalOrigin).toBe(
      "http://idp.coa-dev-services.local:8080",
    );
    // No second namespace.
    expect(
      ofType(template, "AWS::ServiceDiscovery::PrivateDnsNamespace"),
    ).toHaveLength(0);
    expect(ofType(template, "AWS::ServiceDiscovery::Service")).toHaveLength(1);
  });

  it("admits only the initializer and the entry to port 8080, and only verifiers to port 8081", () => {
    const { template } = build();
    const rules = idpIngress(template);
    const on = (port: number) => rules.filter((r) => r.port === port);
    expect(
      on(8080)
        .map((r) => r.source)
        .sort(),
    ).toEqual([
      expect.stringMatching(/EntryServiceSG/),
      expect.stringMatching(/IdpInitializerSG/),
    ]);
    const verifiers = on(8081).map((r) => r.source);
    expect(verifiers).toHaveLength(3);
    expect(verifiers.filter((v) => /JwksClientSG/.test(v))).toHaveLength(1);
    expect(verifiers.filter((v) => /EntryServiceSG/.test(v))).toHaveLength(1);
    // The API authorizer's group, imported from the network stack.
    expect(
      verifiers.filter((v) => /coa-dev-network:.*AuthorizerSG/.test(v)),
    ).toHaveLength(1);
    // Nothing else reaches the task, and no rule names a CIDR.
    expect(rules).toHaveLength(5);
    expect(
      rules.filter((r) => /\d+\.\d+\.\d+\.\d+\/\d+/.test(r.source)),
    ).toEqual([]);
  });

  it("the verifier group can only talk to the JWKS-only listener", () => {
    const { template, identity } = build();
    const [groupId, group] = ofType(template, "AWS::EC2::SecurityGroup").find(
      ([id]) => /JwksClientSG/.test(id),
    )!;
    expect(
      identity.resolve(identity.jwksClientSecurityGroup.securityGroupId),
    ).toEqual({
      "Fn::GetAtt": [groupId, "GroupId"],
    });
    expect(group.Properties.SecurityGroupIngress).toBeUndefined();
    const egress = [
      ...(group.Properties.SecurityGroupEgress ?? []),
      ...ofType(template, "AWS::EC2::SecurityGroupEgress")
        .filter(([, r]) =>
          JSON.stringify(r.Properties.GroupId).includes(groupId),
        )
        .map(([, r]) => r.Properties),
    ].filter((r) => r.IpProtocol !== "icmp"); // CDK's "no outbound" placeholder
    expect(egress).toHaveLength(1);
    expect(egress[0].FromPort).toBe(8081);
    expect(egress[0].ToPort).toBe(8081);
    expect(egress[0].CidrIp).toBeUndefined();
  });

  it("uses only characters EC2 accepts in security group and rule descriptions", () => {
    // EC2 refuses, for example, an apostrophe; a synth does not notice.
    const allowed = /^[a-zA-Z0-9. _\-:/()#,@[\]+=&;{}!$*]*$/;
    const { template } = build();
    const descriptions: string[] = [];
    for (const [, group] of ofType(template, "AWS::EC2::SecurityGroup")) {
      descriptions.push(group.Properties.GroupDescription);
      for (const rule of [
        ...(group.Properties.SecurityGroupIngress ?? []),
        ...(group.Properties.SecurityGroupEgress ?? []),
      ]) {
        if (rule.Description) descriptions.push(rule.Description);
      }
    }
    for (const type of [
      "AWS::EC2::SecurityGroupIngress",
      "AWS::EC2::SecurityGroupEgress",
    ]) {
      for (const [, rule] of ofType(template, type)) {
        if (rule.Properties.Description) {
          descriptions.push(rule.Properties.Description);
        }
      }
    }
    expect(descriptions.length).toBeGreaterThan(6);
    expect(descriptions.filter((d) => !allowed.test(d))).toEqual([]);
  });

  it("takes the PostgreSQL version of the identity provider's database from context", () => {
    const versionOf = (context: Record<string, string> = {}) =>
      ofType(build(context).template, "AWS::RDS::DBInstance")[0][1].Properties
        .EngineVersion;
    // The China default is a full version that the Ningxia region offers: a bare
    // major cannot create an instance.
    expect(versionOf()).toBe("16.13");
    expect(versionOf({ idp_postgres_version: "16.9" })).toBe("16.9");
    expect(versionOf({ idp_postgres_version: "17.5" })).toBe("17.5");
    expect(() => versionOf({ idp_postgres_version: "latest" })).toThrow(
      /idp_postgres_version/,
    );
  });

  it("depends on the network stack and the network stack does not depend on it", () => {
    const { identity, network } = build();
    expect(identity.dependencies.map((s) => s.stackName)).toEqual([
      "coa-dev-network",
    ]);
    expect(network.dependencies).toEqual([]);
  });

  it("publishes what the next deployment step needs", () => {
    const { template } = build();
    expect(Object.keys(template.Outputs).sort()).toEqual(
      expect.arrayContaining([
        "AdminPasswordSecretName",
        "LaunchpadCertificateNotAfter",
        "LaunchpadOrigin",
        "LaunchpadRedirectUri",
        "LaunchpadTlsSecretArn",
        "LaunchpadCertificateAddresses",
        "EntryAllocationId",
        "EntryIpAddress",
        "EntryOrigin",
        "InitializerFunctionName",
        "DirectoryFunctionName",
        "ApplicationsFunctionName",
        "EntryCaFingerprintSha256",
        "EntryRoleArn",
        "EntryServerCertificateNotAfter",
        "EntryCaNotAfter",
        "EntryCertificateGeneration",
        "EntryCaGeneration",
        "EntrySiteBucketName",
        "InternalJwksDomain",
        "InternalJwksUri",
        "IssuerUrl",
        "LoginClientSecretPrefix",
      ]),
    );
    // The realm is fixed: it is in the issuer, and no output repeats it.
    expect(template.Outputs).not.toHaveProperty("IdpRealm");
    expect(template.Outputs.IssuerUrl.Value).toBe(
      "https://203.0.113.10:8443/idp/realms/platform",
    );
    expect(template.Outputs.LoginClientSecretPrefix.Value).toBe(
      "coa-dev-idp/login/",
    );
    // The function an application may invoke is the read-only one, by its own output:
    // the administration function is named by another.
    const nameOf = (output: string) => {
      const [, fn] = Object.entries<Json>(template.Resources).find(
        ([id]) => id === template.Outputs[output].Value.Ref,
      )!;
      return [fn.Properties.FunctionName, fn.Properties.Handler];
    };
    expect(nameOf("DirectoryFunctionName")).toEqual([
      "coa-dev-idp-directory",
      "handler.directory_handler",
    ]);
    expect(nameOf("InitializerFunctionName")).toEqual([
      "coa-dev-idp-init",
      "handler.handler",
    ]);
    // The second function an application may invoke: the one that decides applications for an account.
    expect(nameOf("ApplicationsFunctionName")).toEqual([
      "coa-dev-idp-applications",
      "handler.applications_handler",
    ]);
    expect(template.Outputs.InternalJwksUri.Value).toBe(
      "http://idp.coa-dev-services.local:8081/idp/realms/platform/protocol/openid-connect/certs",
    );
  });

  it("names the first administrator by login name alone, and publishes what it signs in with", () => {
    const app = new cdk.App({ context: ADDRESSES });
    const network = new NetworkStack(app, "coa-dev-network", {
      env: CHINA_ENV,
    });
    const identity = new IdentityStack(app, "coa-dev-identity", {
      env: CHINA_ENV,
      network,
      initialAdminUsername: "admin",
    });
    const template = Template.fromStack(identity).toJSON() as Json;
    expect(template.Outputs.AdminLoginName.Value).toBe("admin");
    const [, initializer] = ofType(template, "AWS::Lambda::Function").find(
      ([, r]) => r.Properties.Handler === "handler.handler",
    )!;
    const environment = initializer.Properties.Environment.Variables;
    expect(environment.IDP_ADMIN_USERNAME).toBe("admin");
    expect(environment).not.toHaveProperty("IDP_ADMIN_EMAIL");
    // With an e-mail only, as the other tests of this file build it, the e-mail signs in.
    expect(build().template.Outputs.AdminLoginName.Value).toBe(
      "admin@example.com",
    );
  });

  describe("the realm's name", () => {
    const initializerEnvironment = (template: Json) =>
      ofType(template, "AWS::Lambda::Function").find(
        ([, r]) => r.Properties.Handler === "handler.handler",
      )![1].Properties.Environment.Variables as Record<string, unknown>;
    const entryEnvironment = (template: Json) => {
      const [, entryTask] = ofType(template, "AWS::ECS::TaskDefinition").find(
        ([, t]) =>
          t.Properties.ContainerDefinitions.some(
            (c: Json) => c.Name === "entry",
          ),
      )!;
      return entryTask.Properties.ContainerDefinitions[0].Environment.map(
        (item: { Name: string }) => item.Name,
      ) as string[];
    };

    it("is `platform`, and nothing hands a realm name to the initializer or the entry", () => {
      const { identity, template } = build();
      expect(identity.idp.issuerUrl).toBe(
        "https://203.0.113.10:8443/idp/realms/platform",
      );
      const environment = initializerEnvironment(template);
      expect(environment).not.toHaveProperty("IDP_REALM");
      expect(environment).not.toHaveProperty("IDP_REALM_DISPLAY_NAME");
      expect(entryEnvironment(template)).not.toContain("ENTRY_IDP_REALM");
    });

    it.each([
      ["idp_realm", "lab"],
      ["idp_realm", "master"],
      ["idp_realm_display_name", "Lab sign-in"],
    ])(
      "is not a setting: the context key %s=%j changes nothing",
      (key, value) => {
        const reference = build().template;
        const { identity, template } = build({ [key]: value });
        expect(identity.idp.issuerUrl).toBe(
          "https://203.0.113.10:8443/idp/realms/platform",
        );
        expect(template.Outputs.InternalJwksUri.Value).toBe(
          "http://idp.coa-dev-services.local:8081/idp/realms/platform/protocol/openid-connect/certs",
        );
        expect(JSON.stringify(template)).not.toMatch(/realms\/(lab|master)/);
        expect(initializerEnvironment(template)).toEqual(
          initializerEnvironment(reference),
        );
        expect(entryEnvironment(template)).toEqual(entryEnvironment(reference));
      },
    );
  });

  it("opens exactly one port to the internet: the entry's listener on its one load balancer", () => {
    const { template } = build();
    const balancers = ofType(
      template,
      "AWS::ElasticLoadBalancingV2::LoadBalancer",
    );
    expect(balancers).toHaveLength(1);
    expect(balancers[0][1].Properties.Scheme).toBe("internet-facing");
    expect(balancers[0][1].Properties.Type).toBe("network");
    const listeners = ofType(template, "AWS::ElasticLoadBalancingV2::Listener");
    expect(listeners.map(([, l]) => l.Properties.Port)).toEqual([8443]);
    const open: string[] = [];
    for (const [id, group] of ofType(template, "AWS::EC2::SecurityGroup")) {
      for (const rule of group.Properties.SecurityGroupIngress ?? []) {
        if (rule.CidrIp) open.push(`${id}:${rule.CidrIp}:${rule.FromPort}`);
      }
    }
    for (const [id, rule] of ofType(
      template,
      "AWS::EC2::SecurityGroupIngress",
    )) {
      if (rule.Properties.CidrIp) {
        open.push(
          `${id}:${rule.Properties.CidrIp}:${rule.Properties.FromPort}`,
        );
      }
    }
    expect(open).toEqual([
      expect.stringMatching(/^EntryLoadBalancerSG.*:0\.0\.0\.0\/0:8443$/),
    ]);
  });

  describe("renewing the certificates", () => {
    const issued = (template: Json) => {
      const [[, resource]] = ofType(template, "Custom::CoaEntryCertificates");
      return resource.Properties as Json;
    };
    /** The template without the places a generation is written to. */
    const without = (template: Json) => {
      const copy = JSON.parse(JSON.stringify(template)) as Json;
      const [[id]] = ofType(copy, "Custom::CoaEntryCertificates");
      delete copy.Resources[id].Properties.CertificateGeneration;
      delete copy.Resources[id].Properties.CaGeneration;
      delete copy.Outputs.EntryCertificateGeneration;
      delete copy.Outputs.EntryCaGeneration;
      return copy;
    };

    it("without either key both generations are 1, and the stack says which are deployed and when each certificate ends", () => {
      const { template } = build();
      expect(issued(template).CertificateGeneration).toBe("1");
      expect(issued(template).CaGeneration).toBe("1");
      expect(template.Outputs.EntryCertificateGeneration.Value).toBe("1");
      expect(template.Outputs.EntryCaGeneration.Value).toBe("1");
      // The three dates an operator keeps: read back from what was issued, not computed here.
      const [[id]] = ofType(template, "Custom::CoaEntryCertificates");
      expect(
        [
          "EntryServerCertificateNotAfter",
          "LaunchpadCertificateNotAfter",
          "EntryCaNotAfter",
        ].map((name) => template.Outputs[name].Value),
      ).toEqual([
        { "Fn::GetAtt": [id, "ServerCertificateNotAfter"] },
        { "Fn::GetAtt": [id, "LaunchpadCertificateNotAfter"] },
        { "Fn::GetAtt": [id, "CaNotAfter"] },
      ]);
    });

    it("entry_certificate_generation asks for new server certificates and leaves the authority's generation alone", () => {
      const reference = build().template;
      const { template } = build({ entry_certificate_generation: " 2027-11 " });
      expect(issued(template).CertificateGeneration).toBe("2027-11");
      expect(issued(template).CaGeneration).toBe("1");
      expect(template.Outputs.EntryCertificateGeneration.Value).toBe("2027-11");
      expect(template.Outputs.EntryCaGeneration.Value).toBe("1");
      // Nothing else in the stack changes: one property of one resource (which makes CloudFormation
      // call the issuing function again) and the output that repeats it.
      expect(without(template)).toEqual(without(reference));
    });

    it("entry_ca_generation is the authority's own, apart from the certificates'", () => {
      const reference = build().template;
      const { template } = build({ entry_ca_generation: "2" });
      expect(issued(template).CaGeneration).toBe("2");
      expect(issued(template).CertificateGeneration).toBe("1");
      expect(template.Outputs.EntryCaGeneration.Value).toBe("2");
      expect(template.Outputs.EntryCertificateGeneration.Value).toBe("1");
      expect(without(template)).toEqual(without(reference));
    });

    it.each([
      ["entry_certificate_generation", "two words"],
      ["entry_certificate_generation", "-2"],
      ["entry_certificate_generation", "x".repeat(33)],
      ["entry_ca_generation", "2;rm"],
      ["entry_ca_generation", "二"],
    ])("%s that is not a short label is refused at synth: %s", (key, value) => {
      expect(() => build({ [key]: value })).toThrow(/must be a short label/);
    });

    it("a blank value is the default, not a generation of its own", () => {
      const { template } = build({
        entry_certificate_generation: "  ",
        entry_ca_generation: "",
      });
      expect(issued(template).CertificateGeneration).toBe("1");
      expect(issued(template).CaGeneration).toBe("1");
    });
  });

  describe("the Launchpad console's certificate", () => {
    const certificate = (template: Json) => {
      const [[, resource]] = ofType(template, "Custom::CoaEntryCertificates");
      return resource.Properties.AdditionalCertificates as Json[];
    };

    it("names the console's address and nothing else unless the host's own address is handed in", () => {
      const { template, identity } = build();
      expect(certificate(template)).toHaveLength(1);
      expect(certificate(template)[0].IpAddresses).toEqual(["203.0.113.20"]);
      expect(identity.launchpadCertificateAddresses).toEqual(["203.0.113.20"]);
      expect(template.Outputs.LaunchpadCertificateAddresses.Value).toBe(
        "203.0.113.20",
      );
    });

    it("names the host's own address too when launchpad_host_address gives it, and changes nothing else", () => {
      const reference = build().template;
      const { template, identity } = build({
        launchpad_host_address: " 203.0.113.30 ",
      });
      expect(certificate(template)[0].IpAddresses).toEqual([
        "203.0.113.20",
        "203.0.113.30",
      ]);
      expect(template.Outputs.LaunchpadCertificateAddresses.Value).toBe(
        "203.0.113.20,203.0.113.30",
      );
      // The console's origin, its redirect URI and the entry's own certificate stay as they were.
      expect(identity.launchpadOrigin).toBe("https://203.0.113.20:8443");
      expect(template.Outputs.LaunchpadRedirectUri.Value).toBe(
        reference.Outputs.LaunchpadRedirectUri.Value,
      );
      const [[, issued]] = ofType(template, "Custom::CoaEntryCertificates");
      const [[, before]] = ofType(reference, "Custom::CoaEntryCertificates");
      expect(issued.Properties.IpAddresses).toEqual(
        before.Properties.IpAddresses,
      );
      // The only differences in the whole template are that property, that output and one variable of the entry: no rule
      // opens for the address (the identity provider still calls the console's address only).
      const without = (t: Json) => {
        const copy = JSON.parse(JSON.stringify(t)) as Json;
        const [[id]] = ofType(copy, "Custom::CoaEntryCertificates");
        delete copy.Resources[id].Properties.AdditionalCertificates[0]
          .IpAddresses;
        delete copy.Outputs.LaunchpadCertificateAddresses;
        // … and the entry being told that this address carries the console's users.
        for (const [, task] of ofType(copy, "AWS::ECS::TaskDefinition")) {
          for (const container of task.Properties.ContainerDefinitions) {
            container.Environment = (container.Environment ?? []).filter(
              (e: Json) =>
                e.Name !== "ENTRY_SHARED_ADDRESSES" &&
                // … and that the console's tokens come from it.
                e.Name !== "ENTRY_OIDC_CONSOLE_ADDRESSES",
            );
          }
        }
        return copy;
      };
      expect(without(template)).toEqual(without(reference));
      expect(JSON.stringify(without(template))).not.toContain("203.0.113.30");
    });

    it("the host's own address is also the one address the entry is told is shared", () => {
      const entryEnvironment = (template: Json) => {
        const [, task] = ofType(template, "AWS::ECS::TaskDefinition").find(
          ([, t]) =>
            t.Properties.ContainerDefinitions.some(
              (c: Json) => c.Name === "entry",
            ),
        )!;
        return Object.fromEntries(
          task.Properties.ContainerDefinitions[0].Environment.map((e: Json) => [
            e.Name,
            e.Value,
          ]),
        ) as Record<string, string>;
      };
      // Not handed in: every console user shares one ordinary address's allowance.
      expect(entryEnvironment(build().template)).not.toHaveProperty(
        "ENTRY_SHARED_ADDRESSES",
      );
      const { template } = build({ launchpad_host_address: "203.0.113.30" });
      // The host's address, not the console's: requests leave the host from its own address.
      expect(entryEnvironment(template).ENTRY_SHARED_ADDRESSES).toBe(
        "203.0.113.30",
      );
      expect(entryEnvironment(template).ENTRY_SHARED_ADDRESSES).not.toContain(
        "203.0.113.20",
      );
    });

    it("the entry takes the console's tokens from that address only, and from nowhere before it is handed in", () => {
      const entryEnvironment = (template: Json) => {
        const [, task] = ofType(template, "AWS::ECS::TaskDefinition").find(
          ([, t]) =>
            t.Properties.ContainerDefinitions.some(
              (c: Json) => c.Name === "entry",
            ),
        )!;
        return Object.fromEntries(
          task.Properties.ContainerDefinitions[0].Environment.map((e: Json) => [
            e.Name,
            e.Value,
          ]),
        ) as Record<string, string>;
      };
      const before = entryEnvironment(build().template);
      // The two rules are there from the first deployment: a person's own MCP client on the MCP
      // endpoint, the token the console's back end forwards on everything else …
      expect(before).toMatchObject({
        ENTRY_OIDC_MCP_AUDIENCES: "coa-mcp-cli",
        ENTRY_OIDC_CONSOLE_AUDIENCE: "coa-console",
        ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES: "launchpad-web",
      });
      // … but no address is named yet, so the entry accepts no console token at all.
      expect(before).not.toHaveProperty("ENTRY_OIDC_CONSOLE_ADDRESSES");
      // No browser client (`coa-web`) is accepted anywhere.
      expect(before).not.toHaveProperty("ENTRY_OIDC_AUDIENCES");
      expect(JSON.stringify(before)).not.toContain("coa-web");

      const after = entryEnvironment(
        build({ launchpad_host_address: "203.0.113.30" }).template,
      );
      expect(after.ENTRY_OIDC_CONSOLE_ADDRESSES).toBe("203.0.113.30");
      expect(after.ENTRY_OIDC_CONSOLE_ADDRESSES).toBe(
        after.ENTRY_SHARED_ADDRESSES,
      );
    });

    it("the initializer keeps one public client, the MCP proxy's, and is told no browser client", () => {
      const { template } = build();
      const variables = ofType(template, "AWS::Lambda::Function")
        .map(([, fn]) => fn.Properties.Environment?.Variables ?? {})
        .filter((v: Json) => "IDP_CLIENT_ID" in v);
      expect(variables.length).toBeGreaterThan(0);
      for (const v of variables) {
        expect(v.IDP_CLIENT_ID).toBe("coa-mcp-cli");
      }
      expect(JSON.stringify(template)).not.toContain("coa-web");
    });

    it.each([
      ["a host name", "console.example.com", /must be an IPv4 address/],
      ["an origin", "https://203.0.113.30:8443", /must be an IPv4 address/],
      ["a range", "203.0.113.30/32", /must be an IPv4 address/],
      ["the entry's address", "203.0.113.10", /is the entry's own address/],
      ["the console's address", "203.0.113.20", /names\s+already/],
    ])("refuses %s as launchpad_host_address", (_what, value, message) => {
      expect(() => build({ launchpad_host_address: value })).toThrow(message);
    });
  });

  describe("what the stack keeps when it is deleted", () => {
    // What is kept can be imported into a new identity stack. The steps of such
    // an import rest on what is asserted here: change one of these and the
    // steps must be looked at again.
    const KEEP = ["Retain", "RetainExceptOnCreate"];
    const references = (node: unknown, found = new Set<string>()) => {
      if (Array.isArray(node)) node.forEach((item) => references(item, found));
      else if (node && typeof node === "object") {
        for (const [key, value] of Object.entries(node)) {
          if (key === "Ref" && typeof value === "string") found.add(value);
          else if (key === "Fn::GetAtt" && Array.isArray(value))
            found.add(String(value[0]));
          else references(value, found);
        }
      }
      return found;
    };
    const inStack = (template: Json, node: unknown) =>
      [...references(node)].filter((id) => id in template.Resources);

    it("keeps nine resources: the database, its subnet group, six secrets and the site bucket", () => {
      const { template } = build();
      const kept = Object.entries<Json>(template.Resources).filter(([, r]) =>
        KEEP.includes(r.DeletionPolicy),
      );
      expect(kept.map(([, r]) => r.Type).sort()).toEqual([
        "AWS::RDS::DBInstance",
        "AWS::RDS::DBSubnetGroup",
        "AWS::S3::Bucket",
        ...Array<string>(6).fill("AWS::SecretsManager::Secret"),
      ]);
      expect(
        kept
          .filter(([, r]) => r.Type === "AWS::SecretsManager::Secret")
          .map(([, r]) => r.Properties.Name)
          .sort(),
      ).toEqual([
        "coa-dev-entry/ca",
        "coa-dev-entry/launchpad-tls",
        "coa-dev-entry/tls",
        "coa-dev-idp/bootstrap-admin",
        "coa-dev-idp/database",
        "coa-dev-idp/initial-admin-password",
      ]);
      const [[, bucket]] = kept.filter(([, r]) => r.Type === "AWS::S3::Bucket");
      expect(bucket.Properties.BucketName).toBe(
        "coa-dev-entry-site-123456789012-cn-northwest-1",
      );
      // Nothing a kept resource is defined with is a template parameter or a condition.
      for (const [id, resource] of kept) {
        expect({ id, condition: resource.Condition }).toEqual({ id });
        expect(
          [...references(resource)].filter(
            (name) => name in (template.Parameters ?? {}),
          ),
        ).toEqual([]);
      }
    });

    it("only the database is defined in terms of something not kept: its own security group, which stands alone", () => {
      const { template } = build();
      const keptIds = Object.entries<Json>(template.Resources)
        .filter(([, r]) => KEEP.includes(r.DeletionPolicy))
        .map(([id]) => id);
      const outside: Record<string, string[]> = {};
      for (const id of keptIds) {
        const others = inStack(template, template.Resources[id]).filter(
          (other) => !keptIds.includes(other),
        );
        if (others.length) outside[id] = others;
      }
      const [[databaseId]] = ofType(template, "AWS::RDS::DBInstance");
      expect(Object.keys(outside)).toEqual([databaseId]);
      const [groupId] = outside[databaseId];
      expect(outside[databaseId]).toHaveLength(1);
      expect(groupId).toMatch(/^IdpDatabaseSG/);
      const group = template.Resources[groupId];
      expect(group.Type).toBe("AWS::EC2::SecurityGroup");
      // A stack that holds this group and nothing else can be created: the group
      // names the VPC through the network stack's export and nothing in this stack.
      expect(inStack(template, group)).toEqual([]);
      expect(group.Condition).toBeUndefined();
      expect(group.DependsOn).toBeUndefined();
      expect(JSON.stringify(group.Properties.VpcId)).toContain(
        "Fn::ImportValue",
      );
      // No other security group of the stack has this prefix: a filter on the
      // prefix picks this group alone.
      expect(
        ofType(template, "AWS::EC2::SecurityGroup")
          .map(([id]) => id)
          .filter((id) => id.startsWith("IdpDatabaseSG")),
      ).toEqual([groupId]);
    });
  });

  describe("the entry task's size and body budgets", () => {
    const entryTask = (context: Record<string, string> = {}): Json => {
      const [, task] = ofType(
        build(context).template,
        "AWS::ECS::TaskDefinition",
      ).find(([, t]) =>
        t.Properties.ContainerDefinitions.some((c: Json) => c.Name === "entry"),
      )!;
      return task.Properties;
    };
    const variables = (task: Json): Record<string, string> =>
      Object.fromEntries(
        task.ContainerDefinitions[0].Environment.map((e: Json) => [
          e.Name,
          e.Value,
        ]),
      );

    it("default: the construct's 4096 MiB, and no body-budget variable (the entry's own defaults)", () => {
      const task = entryTask();
      expect(task.Memory).toBe("4096");
      expect(
        Object.keys(variables(task)).filter((n) => n.includes("_BODY_")),
      ).toEqual([]);
    });

    it("entry_memory_mib sets the memory; a size the task cannot have is refused", () => {
      expect(entryTask({ entry_memory_mib: "3072" }).Memory).toBe("3072");
      expect(entryTask({ entry_memory_mib: " 1024 " }).Memory).toBe("1024");
      for (const value of ["512", "2000", "8192", "big"]) {
        expect(() => entryTask({ entry_memory_mib: value })).toThrow(
          /entry_memory_mib must be 1024, 2048, 3072 or 4096/,
        );
      }
    });

    it("each body budget is set only from its context key, as whole bytes", () => {
      const env = variables(
        entryTask({
          entry_api_body_budget_bytes: "134217728",
          entry_api_body_user_share_bytes: "20971520",
        }),
      );
      expect(env.ENTRY_API_BODY_BUDGET_BYTES).toBe("134217728");
      expect(env.ENTRY_API_BODY_USER_SHARE_BYTES).toBe("20971520");
      expect(env.ENTRY_API_BODY_ADDRESS_SHARE_BYTES).toBeUndefined();
      for (const value of ["0", "-1", "64MiB", "1.5"]) {
        expect(() =>
          entryTask({ entry_api_body_address_share_bytes: value }),
        ).toThrow(/entry_api_body_address_share_bytes must be a whole number/);
      }
    });
  });

  it("the entry role reads all seven of its parameters from this stack's own policy", () => {
    // With `apiAuth: "entry-iam"` the construct grants the three
    // API-authentication parameters too: no later stack adds a parameter grant.
    const text = JSON.stringify(build().template);
    for (const name of [
      "api-invoke-url",
      "serve-runtime-arn",
      "mcp-runtime-arn",
      "ca-certificate",
      "authorizer-function-arn",
      "download-bucket-ontology",
      "download-bucket-metric",
    ]) {
      expect(text).toContain(`parameter/coa/dev/entry/${name}`);
    }
  });

  it("gives the entry no runtime to invoke and tells it how the API is authenticated", () => {
    const { template, identity } = build();
    const text = JSON.stringify(template);
    expect(text).not.toContain("bedrock-agentcore:InvokeAgentRuntime");
    const [, task] = ofType(template, "AWS::ECS::TaskDefinition").find(
      ([, t]) =>
        t.Properties.ContainerDefinitions.some((c: Json) => c.Name === "entry"),
    )!;
    const env = Object.fromEntries(
      task.Properties.ContainerDefinitions[0].Environment.map((e: Json) => [
        e.Name,
        e.Value,
      ]),
    );
    expect(env.ENTRY_API_AUTH).toBe("entry-iam");
    expect(env.ENTRY_IDP_ORIGIN).toBe("http://idp.coa-dev-services.local:8080");
    // The realm of the issuer it verifies tokens of is the one fixed realm it forwards.
    expect(env).not.toHaveProperty("ENTRY_IDP_REALM");
    expect(env.ENTRY_OIDC_ISSUER).toBe(
      `${identity.entryOrigin}/idp/realms/platform`,
    );
    expect(env.ENTRY_OIDC_JWKS_URI).toBe(identity.idp.internalJwksUri);
    // Whether a console token is still good is asked inside the VPC, on the provider's own port.
    expect(env.ENTRY_OIDC_USERINFO_URL).toBe(
      "http://idp.coa-dev-services.local:8080/idp/realms/platform/protocol/openid-connect/userinfo",
    );
    expect(env).not.toHaveProperty("ENTRY_OIDC_ONLINE_CHECK");
    expect(env.ENTRY_OIDC_INTERNAL_JWKS_DOMAINS).toBe("coa-dev-services.local");
    // The role every other stack is handed.
    expect(identity.resolve(identity.entryRole.roleArn)).toEqual({
      "Fn::GetAtt": [expect.stringMatching(/^EntryTaskDef.*TaskRole/), "Arn"],
    });
    expect(identity.resolve(identity.entryRole.roleId)).toEqual({
      "Fn::GetAtt": [
        expect.stringMatching(/^EntryTaskDef.*TaskRole/),
        "RoleId",
      ],
    });
  });
});

describe("selfHostedIdpAuthProps — the deployment config against the identity stack", () => {
  const JWKS_URI =
    "http://idp.coa-dev-services.local:8081/idp/realms/platform/protocol/openid-connect/certs";
  const good: SsmConfig = {
    idpType: IdpType.OIDC,
    oidcSettings: {
      issuerUrl: "https://203.0.113.10:8443/idp/realms/platform",
      clientId: "coa-console",
      mcpClientId: "coa-mcp-cli",
      groupClaim: "groups",
      jwksUri: JWKS_URI,
    },
    claimsMappings: [{ groupValue: "Admin", mappedRoles: ["platform-admin"] }],
  };
  const resolve = (config: SsmConfig, context: Record<string, string> = {}) =>
    selfHostedIdpAuthProps(config, build(context).identity, "/coa/config");

  it("without oidcSettings: a stand-in issuer, the real client, claim and JWKS address, flagged as placeholders", () => {
    const { props, placeholder } = resolve({});
    expect(placeholder).toBe(true);
    expect(props.idpType).toBe(IdpType.OIDC);
    expect(props.oidcSettings).toEqual({
      issuerUrl:
        "https://entry-address-not-configured.invalid:8443/idp/realms/platform",
      clientId: "coa-console",
      mcpClientId: "coa-mcp-cli",
      groupClaim: "groups",
      jwksUri: JWKS_URI,
    });
    expect(props.claimsMappings).toEqual([
      { groupValue: "Admin", mappedRoles: ["platform-admin"] },
    ]);
  });

  it("with the config the identity stack's outputs produce: taken as it is", () => {
    const { props, placeholder } = resolve(good);
    expect(placeholder).toBe(false);
    expect(props.oidcSettings).toEqual(good.oidcSettings);
    expect(props.claimsMappings).toEqual(good.claimsMappings);
  });

  it.each([
    [
      "a Cognito idpType",
      { ...good, idpType: IdpType.COGNITO },
      /idpType must be "OIDC"/,
    ],
    [
      "no groupClaim",
      {
        ...good,
        oidcSettings: { ...good.oidcSettings!, groupClaim: undefined },
      },
      /groupClaim is missing/,
    ],
    [
      "the public JWKS address",
      {
        ...good,
        oidcSettings: {
          ...good.oidcSettings!,
          jwksUri:
            "https://203.0.113.10:8443/idp/realms/platform/protocol/openid-connect/certs",
        },
      },
      /jwksUri must be the identity provider's JWKS-only listener/,
    ],
    [
      "no jwksUri",
      { ...good, oidcSettings: { ...good.oidcSettings!, jwksUri: undefined } },
      /jwksUri must be/,
    ],
    [
      "another client",
      { ...good, oidcSettings: { ...good.oidcSettings!, clientId: "other" } },
      /clientId must be "coa-console"/,
    ],
    [
      "the browser client of earlier versions",
      { ...good, oidcSettings: { ...good.oidcSettings!, clientId: "coa-web" } },
      /clientId must be "coa-console"/,
    ],
    [
      "no client of its own for the MCP proxy (the MCP endpoint would take the console's audience)",
      {
        ...good,
        oidcSettings: { ...good.oidcSettings!, mcpClientId: undefined },
      },
      /mcpClientId must be "coa-mcp-cli"/,
    ],
    [
      "one name for both",
      {
        ...good,
        oidcSettings: { ...good.oidcSettings!, mcpClientId: "coa-console" },
      },
      /mcpClientId must be "coa-mcp-cli"/,
    ],
    [
      "the internal address as issuer",
      {
        ...good,
        oidcSettings: {
          ...good.oidcSettings!,
          issuerUrl:
            "http://idp.coa-dev-services.local:8080/idp/realms/platform",
        },
      },
      /issuerUrl must be https/,
    ],
    [
      "no claimsMappings",
      { ...good, claimsMappings: [] },
      /claimsMappings is missing/,
    ],
  ])("refuses a config with %s", (_what, config, message) => {
    expect(() => resolve(config as SsmConfig)).toThrow(message);
    expect(() => resolve(config as SsmConfig)).toThrow(/\/coa\/config/);
  });

  it("refuses a Cognito idpType even before oidcSettings exist", () => {
    expect(() => resolve({ idpType: IdpType.COGNITO })).toThrow(
      /\/coa\/config must have idpType OIDC, got COGNITO/,
    );
  });

  it("the issuer must be exactly the one built from the address handed in", () => {
    const reuse = {
      entry_eip_allocation_id: "eipalloc-0fedcba987654321f",
      entry_ip_address: "203.0.113.10",
    };
    expect(resolve(good, reuse).placeholder).toBe(false);
    expect(() =>
      resolve(
        {
          ...good,
          oidcSettings: {
            ...good.oidcSettings!,
            issuerUrl: "https://203.0.113.99:8443/idp/realms/platform",
          },
        },
        reuse,
      ),
    ).toThrow(
      /issuerUrl must be https:\/\/203\.0\.113\.10:8443\/idp\/realms\/platform/,
    );
  });

  it.each([
    ["another realm's issuer", "https://203.0.113.10:8443/idp/realms/coa"],
    [
      "the realm path twice",
      "https://203.0.113.10:8443/idp/realms/platform/idp/realms/platform",
    ],
    ["a trailing slash", "https://203.0.113.10:8443/idp/realms/platform/"],
    ["a longer realm name", "https://203.0.113.10:8443/idp/realms/platform2"],
  ])("refuses %s", (_what, issuerUrl) => {
    expect(() =>
      resolve({
        ...good,
        oidcSettings: { ...good.oidcSettings!, issuerUrl },
      }),
    ).toThrow(
      /issuerUrl must be https:\/\/203\.0\.113\.10:8443\/idp\/realms\/platform \(got/,
    );
  });

  it("a config written for another realm is refused whatever the context says, and the stand-in is the fixed realm's", () => {
    const named = { idp_realm: "lab" };
    const config: SsmConfig = {
      ...good,
      oidcSettings: {
        ...good.oidcSettings!,
        issuerUrl: "https://203.0.113.10:8443/idp/realms/lab",
        jwksUri:
          "http://idp.coa-dev-services.local:8081/idp/realms/lab/protocol/openid-connect/certs",
      },
    };
    expect(() => resolve(config, named)).toThrow(/idp\/realms\/platform/);
    expect(resolve(good, named).placeholder).toBe(false);
    expect(resolve({}, named).props.oidcSettings!.issuerUrl).toBe(
      "https://entry-address-not-configured.invalid:8443/idp/realms/platform",
    );
  });
});
