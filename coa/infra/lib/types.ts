// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";

/**
 * Identity provider types a deployment config can name (`idpType`). Only OIDC
 * can be deployed.
 */
export enum IdpType {
  /** Standalone Cognito User Pool. */
  COGNITO = "COGNITO",
  /** Cognito User Pool federated with a SAML 2.0 enterprise IdP. */
  SAML = "SAML",
  /** Direct integration with an external OIDC IdP — no Cognito. */
  OIDC = "OIDC",
}

/** Configuration for direct OIDC IdP integration (no Cognito). */
export interface OidcSettings {
  /** OIDC issuer URL (e.g. https://dev-123.okta.com/oauth2/default). */
  readonly issuerUrl: string;
  /**
   * OIDC client ID registered with the external IdP: the audience the API's
   * authorizer and the serve runtime accept in a user's token. With the
   * self-hosted identity provider this is not a client's id but the audience of
   * the token the Launchpad console's back end puts on the requests it forwards
   * (`coa-console`; no browser signs in to COA through a client of its own).
   */
  readonly clientId: string;
  /**
   * Client ID of the MCP command-line proxy when it has a client of its own: the
   * audience the MCP endpoint accepts. Default: `clientId` (one client for both).
   */
  readonly mcpClientId?: string;
  /** JWKS URI for token signature verification. */
  readonly jwksUri?: string;
  /** JWT claim name that carries group membership (e.g. "groups"). */
  readonly groupClaim?: string;
  /**
   * Only with an identity provider that is not deployed with the product
   * (`identity_provider=external`): its `userinfo` endpoint, where the entry
   * confirms the console's token. Absent: the provider is not asked.
   */
  readonly userinfoUrl?: string;
  /**
   * Only with `identity_provider=external`: the client the console's token is
   * issued to (`azp`). Absent: the entry accepts no console token, and COA's
   * pages in the console have no user.
   */
  readonly consoleAuthorizedParty?: string;
}

/** Maps an IdP group claim value to one or more application roles. */
export interface ClaimMapping {
  readonly groupValue: string;
  readonly mappedRoles: string[];
}

export interface IdpAuthenticationStackProps extends cdk.StackProps {
  /** The IdP type of the deployment config. The stack does not read it. */
  readonly idpType?: IdpType;
  /** The OIDC provider's settings. Required. */
  readonly oidcSettings?: OidcSettings;
  /** Seed group→role claim mappings. */
  readonly claimsMappings?: ClaimMapping[];
}

/**
 * Deployment configuration loaded from SSM Parameter Store.
 *
 * `IdpAuthenticationStack.fromSsmConfig` takes the auth stack's props from it.
 */
export interface SsmConfig {
  readonly idpType?: IdpType;
  readonly oidcSettings?: OidcSettings;
  readonly claimsMappings?: ClaimMapping[];
  /** Initial admin email — receives a temporary password on first deploy. */
  readonly initialAdminEmail?: string;
  /** Custom domain for the web app. */
  readonly customDomain?: string;

  /** Model name (on the model gateway) for query resolution (NL-to-SPARQL,
   *  synthesis). There is no built-in name: a stack without it is not deployed. */
  readonly bedrockLlmModelId?: string;

  /** Embedding model name used by every embedding producer and consumer
   *  (induction, doc-kg-build, metric matching, serve retrieval). All must use
   *  the SAME model — vectors from different models are not comparable — so
   *  this single key feeds them all. Changing it after data exists is a data
   *  migration; set it at initial deploy. No built-in name. */
  readonly bedrockEmbedModelId?: string;

  /** Embedding vector dimension for the model above. Baked into the OpenSearch
   *  index at creation (not changeable afterwards), so it must be settable at
   *  initial deploy alongside the model ID. Defaults to 1024. */
  readonly bedrockEmbedDimensions?: number;

  /** Model name for ontology induction and description generation
   *  (ontology-engine LLM_MODEL_ID / DESCRIPTION_LLM_MODEL_ID). No built-in name. */
  readonly bedrockInductionLlmModelId?: string;

  /** Chat/completion model name for source enrichment, constraint
   *  inference, and document KG extraction. No built-in name. */
  readonly bedrockChatModelId?: string;

  /** Model name used by the ontology-engine grounding reranker
   *  (GROUNDING_LLM_MODEL_ID). Grounding reranks concept candidates, a cheap
   *  high-volume call, so a lighter model than the induction one suits it.
   *  No built-in name. */
  readonly bedrockGroundingLlmModelId?: string;

  /** Model IDs allowed for per-request override via options.modelId.
   *  When omitted or empty, any valid model ID is accepted. */
  readonly allowedOverrideModels?: string[];
}
