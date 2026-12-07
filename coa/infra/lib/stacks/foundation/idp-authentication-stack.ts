// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";
import { SCLStack } from "../../constructs/scl-stack";
import { resolveContext } from "../../context";
import {
  IdpAuthenticationStackProps,
  SsmConfig,
  ClaimMapping,
} from "../../types";

/**
 * Foundation stack: the identity provider's settings for the other stacks.
 *
 * Creates no identity provider. It stores the issuer, client id, group claim
 * and JWKS URI of an OIDC provider in SSM.
 */
export class IdpAuthenticationStack extends SCLStack {
  public readonly clientId: string;
  public readonly mcpClientId: string;
  public readonly issuerUrl: string;
  public readonly initialClaimsMappings: ClaimMapping[];

  /**
   * Take the stack props from the deployment config.
   *
   * Call from app.ts:
   * ```ts
   * const authProps = IdpAuthenticationStack.fromSsmConfig(ssmConfig);
   * new IdpAuthenticationStack(app, id, authProps);
   * ```
   */
  static fromSsmConfig(cfg: SsmConfig): IdpAuthenticationStackProps {
    return {
      ...(cfg.idpType && { idpType: cfg.idpType }),
      ...(cfg.oidcSettings && { oidcSettings: cfg.oidcSettings }),
      ...(cfg.claimsMappings && { claimsMappings: cfg.claimsMappings }),
    };
  }

  constructor(
    scope: Construct,
    id: string,
    props?: IdpAuthenticationStackProps,
  ) {
    super(scope, id, props);
    this.addComponentTag("foundation");

    const { ssmPrefix } = resolveContext(this.node);

    this.initialClaimsMappings = [...(props?.claimsMappings ?? [])];

    const oidc = props?.oidcSettings;
    if (!oidc) throw new Error("oidcSettings is required");
    if (!oidc.clientId?.trim() || !oidc.issuerUrl?.trim()) {
      throw new Error("OIDC clientId and issuerUrl must be non-empty strings");
    }
    if (!oidc.groupClaim?.trim()) {
      // No default: a wrong claim name matches no group, and every role
      // resolution fails without a trace.
      throw new Error("OIDC groupClaim must be a non-empty string");
    }
    this.clientId = oidc.clientId;
    // The MCP proxy's own client when the deployment has one; else the one client.
    this.mcpClientId = oidc.mcpClientId?.trim() || oidc.clientId;
    this.issuerUrl = oidc.issuerUrl;

    new ssm.StringParameter(this, "SsmUserPoolClientId", {
      parameterName: `${ssmPrefix}/userpool-client-id`,
      stringValue: oidc.clientId,
    });
    new ssm.StringParameter(this, "SsmMcpClientId", {
      parameterName: `${ssmPrefix}/mcp-client-id`,
      stringValue: this.mcpClientId,
    });
    new ssm.StringParameter(this, "SsmAuthIssuer", {
      parameterName: `${ssmPrefix}/issuer`,
      stringValue: oidc.issuerUrl,
    });
    new ssm.StringParameter(this, "SsmGroupTokenName", {
      parameterName: `${ssmPrefix}/authentication-group-token-name`,
      stringValue: oidc.groupClaim,
    });
    if (oidc.jwksUri) {
      new ssm.StringParameter(this, "SsmJwksUri", {
        parameterName: `${ssmPrefix}/jwks-uri`,
        stringValue: oidc.jwksUri,
      });
    }

    new cdk.CfnOutput(this, "IdpType", { value: "OIDC" });
    new cdk.CfnOutput(this, "Issuer", { value: oidc.issuerUrl });
  }
}
