#!/usr/bin/env node
// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as fs from "fs";
import * as cdk from "aws-cdk-lib";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { SSMClient, GetParameterCommand } from "@aws-sdk/client-ssm";
import type { IAlarmActionStrategy } from "cdk-monitoring-constructs/lib/common/alarm/action";
import { DEFAULT_ADMIN_EMAIL } from "../lib/constants";
import { requireDeploymentName } from "../lib/utils/deployment-name";
import { Paths } from "../lib/paths";
import { SsmConfig } from "../lib/types";
import { resolveAgentCoreAzNames } from "../lib/utils/agentcore-az";
import { BrandEnvAspect } from "../lib/utils/brand-env";
import { applyStackTerminationProtection } from "../lib/utils/environment-policy";
import { MetricNamespaceEnvAspect } from "../lib/utils/metric-namespace";
import { SCLStack } from "../lib/constructs/scl-stack";
import {
  resolveDeployRegion,
  resolveDeploymentSwitches,
} from "../lib/utils/deployment-switches";
import { resolveMcpServiceIdentities } from "../lib/utils/mcp-service-identity";
import {
  AGENT_ACCESS_API_PATH,
  AGENT_ACCESS_FN_ARN_PARAMETER,
  hasAgentAccessFunction,
} from "../lib/stacks/services/mcp-stack";
import { parseDeploymentConfig } from "../lib/utils/deployment-config";

// Foundation stacks
import {
  AuthnzStack,
  EniWarmStack,
  IdentityStack,
  IdpAuthenticationStack,
  NetworkStack,
  externalIdpAuthProps,
  resolveIdentityProviderKind,
  selfHostedIdpAuthProps,
  StorageStack,
  EntryFilesStack,
} from "../lib/stacks/foundation";

// Service stacks
import {
  ApiStack,
  DataLayerStack,
  McpStack,
  MetricServiceStack,
  NamespaceStack,
  OntologyStack,
  ServeStack,
  SourcesStack,
  VkgStack,
} from "../lib/stacks/services";

const app = new cdk.App();

// No default deployment: without both names in the context this throws, and
// with an account in reach so does a frozen environment's name.
const { prefix, envName } = requireDeploymentName(app.node);
const stackPrefix = `${prefix}-${envName}`;

/** SSM parameter holding the deploy config; named in synth-time error messages. */
const configParameterName =
  (app.node.tryGetContext("configParameterName") as string | undefined) ??
  `/${prefix}/config`;

/**
 * Read deployment configuration from SSM Parameter Store.
 * Falls back to empty config (all defaults) if the parameter doesn't exist.
 */
async function getConfigFromSSM(): Promise<SsmConfig> {
  const region = resolveDeployRegion();
  let raw: string;

  try {
    const ssm = new SSMClient({ region });
    const res = await ssm.send(
      new GetParameterCommand({
        Name: configParameterName,
        WithDecryption: true,
      }),
    );
    if (res.Parameter?.Value == null) {
      throw new Error("GetParameter returned no Parameter.Value");
    }
    raw = res.Parameter.Value;
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err);
    if (err instanceof Error && err.name === "ParameterNotFound") {
      console.warn(`SSM ${configParameterName} not found, using defaults`);
      return {};
    }
    // Credentialless CI synths deliberately compile with defaults. During a
    // real account-bound deploy, however, ignoring AccessDenied/network errors
    // would silently replace the operator's config with the built-in defaults.
    if (!process.env.CDK_DEFAULT_ACCOUNT) {
      console.warn(
        `Could not read SSM ${configParameterName} during credentialless synth (${msg}), using defaults`,
      );
      return {};
    }
    throw new Error(`Could not read SSM ${configParameterName} (${msg})`);
  }
  return parseDeploymentConfig(raw, configParameterName);
}

async function deploy(): Promise<void> {
  const config = await getConfigFromSSM();

  // Resolve AgentCore-supported AZ names for the deploying account, so the VPC
  // the network stack creates is placed where the AgentCore Runtime ENIs can
  // land. Skipped when CDK_DEFAULT_ACCOUNT is not set (credentialless CI synth),
  // and for an imported VPC (`vpc_id`): its zones and subnets are named in the
  // context, and the app looks nothing up for it, with or without credentials.
  const deployRegion = resolveDeployRegion();
  const hasCredentials = !!process.env.CDK_DEFAULT_ACCOUNT;
  const importingVpc = !!(
    app.node.tryGetContext("vpc_id") as string | undefined
  )?.trim();
  let agentCoreAzNames: string[] | undefined;
  if (!importingVpc && hasCredentials) {
    agentCoreAzNames = await resolveAgentCoreAzNames(deployRegion, 2);
  }
  // The ONE vector dimension of the deployment: every stack that
  // has a unit embedding text or creating or querying a vector index gets this
  // value, so an index and the embedder that writes to it cannot differ.
  const embedDimensions = config.bedrockEmbedDimensions ?? 1024;
  // Optionally bring your own REGIONAL-scope WebACL ARN for the REST API. When
  // it is omitted, a WebACL with AWSManagedRulesCommonRuleSet is created for it.
  const apiWebAclId = app.node.tryGetContext("api_web_acl_id") as
    | string
    | undefined;

  // Monitoring alarm action seam. Undefined: alarms are action-ready but route nowhere
  // until a strategy (SNS/chatbot) is wired here; it propagates to every stack.
  const alarmAction: IAlarmActionStrategy | undefined = undefined;

  // ── Foundation stacks ──────────────────────────────────────────────
  const network = new NetworkStack(app, `${stackPrefix}-network`, {
    agentCoreAzNames,
  });
  // Pre-warms the Lambda Hyperplane ENIs off the critical path (see EniWarmStack).
  const eniWarm = new EniWarmStack(app, `${stackPrefix}-eni-warm`, {
    vpc: network.vpc,
    lambdaSecurityGroup: network.lambdaSecurityGroup,
    discoveryOcspSecurityGroup: network.discoveryOcspSecurityGroup,
    ecsSecurityGroup: network.ecsSecurityGroup,
    authorizerSecurityGroup: network.authorizerSecurityGroup,
    sparqlSourceEgressSecurityGroup: network.sparqlSourceEgressSecurityGroup,
  });
  // COA's own OIDC provider and the unified entry, in the identity stack
  // (deployment phase 1, with network and eni-warm). The auth stack takes its
  // OIDC path with that provider's settings.
  // The first administrator: a login name that is not an e-mail address
  // (idp_admin_username), an e-mail (idp_admin_email, else the deployment
  // config's), or both. One of them is required.
  const adminUsername = (
    app.node.tryGetContext("idp_admin_username") as string | undefined
  )?.trim();
  const adminEmail =
    (app.node.tryGetContext("idp_admin_email") as string | undefined)?.trim() ||
    config.initialAdminEmail;
  const adminIsNamed = Boolean(adminUsername || adminEmail);
  // identity_provider=external: the users sign in at an OpenID Connect provider
  // somebody else runs. The identity stack then holds the entry alone, and the
  // provider's settings come from the deployment's configuration, written
  // before anything is deployed (docs/cn/interfaces/external-idp.md).
  const externalIdp =
    resolveIdentityProviderKind(app.node) === "external"
      ? externalIdpAuthProps(config, configParameterName)
      : undefined;
  const identity = new IdentityStack(app, `${stackPrefix}-identity`, {
    network,
    ...(externalIdp
      ? { externalProvider: externalIdp.provider }
      : {
          ...(adminUsername && { initialAdminUsername: adminUsername }),
          initialAdminEmail: adminIsNamed ? adminEmail : DEFAULT_ADMIN_EMAIL,
        }),
  });
  if (!externalIdp && !adminIsNamed) {
    identity.blockDeployment(
      "IdpAdminEmail",
      "the first administrator is not named, so the identity provider would be initialized " +
        `with the stand-in ${DEFAULT_ADMIN_EMAIL}. Set idp_admin_username (SCL_IDP_ADMIN_USERNAME), ` +
        "the login name, or idp_admin_email (SCL_IDP_ADMIN_EMAIL).",
    );
  }
  const { props: authProps, placeholder: oidcSettingsArePlaceholders } =
    externalIdp
      ? { props: externalIdp.props, placeholder: false }
      : selfHostedIdpAuthProps(config, identity, configParameterName);
  // The entry's task role, for every stack of the second phase that the entry
  // calls, reads from or is admitted by.
  const entryRole = identity.entryRole;
  // The browser's origin (with its port): the Launchpad console's. COA's pages
  // are routes of that console and load from its address; the entry's own root
  // is only a notice. So the buckets a page uploads to directly allow that one
  // origin, and the API names it in its CORS headers (which no page evaluates:
  // the console's host forwards the API on the console's own origin).
  // Not the entry's origin as well: no page is served from it.
  const allowedOrigin = identity.launchpadOrigin;
  const auth = new IdpAuthenticationStack(
    app,
    `${stackPrefix}-auth`,
    authProps,
  );
  if (oidcSettingsArePlaceholders) {
    auth.blockDeployment(
      "OidcSettings",
      `${configParameterName} has no oidcSettings, so this stack carries a stand-in issuer. ` +
        "Deploy phase 1 (network, eni-warm, identity), write the config from the identity " +
        "stack's outputs (scripts/cn_deploy_config.py), then deploy again.",
    );
  }
  // Token verifiers fetch the bundled identity provider's keys inside the VPC,
  // from the JWKS-only listener (docs/cn/interfaces/idp.md §6); an external
  // provider's at its public https address, which needs no internal domain.
  const verifierTrust = {
    jwksUri: authProps.oidcSettings?.jwksUri,
    ...(!externalIdp && {
      internalJwksDomain: identity.idp.internalJwksDomain,
    }),
  };
  const storage = new StorageStack(app, `${stackPrefix}-storage`, {
    network,
    allowedOrigin,
    entryRole,
  });
  const authnz = new AuthnzStack(app, `${stackPrefix}-authnz`, {
    claimsMappings: auth.initialClaimsMappings,
  });
  const vkg = new VkgStack(app, `${stackPrefix}-vkg`, {
    network,
    serviceNamespace: network.serviceNamespace,
    ontologyBucket: storage.ontologyArtifactsBucket,
    alarmAction,
  });

  const namespace = new NamespaceStack(app, `${stackPrefix}-namespace`, {
    vpc: network.vpc,
    lambdaSecurityGroup: network.lambdaSecurityGroup,
    rolesTable: authnz.rolesTable,
    resourceRoleMappingsTable: authnz.resourceRoleMappingsTable,
    cacheInvalidationTable: authnz.cacheInvalidationTable,
    allowedOrigin,
    vkgClusterArn: vkg.cluster.clusterArn,
    cloudMapNamespaceId: network.serviceNamespace.namespaceId,
    ontologyBucketName: storage.ontologyArtifactsBucket.bucketName,
    ontologyEngineEndpoint: `http://ontology-engine.${prefix}-${envName}-services.local:8001`,
    entryRole,
  });
  // The deletion pipeline reads /opensearch/{endpoint,collection-arn} to drop
  // the namespace's GraphRAG doc-KG indexes on teardown. CDK cannot infer this
  // from valueForStringParameter, so the dependency must be explicit or a fresh
  // account deploys the namespace stack before those params exist.
  namespace.addDependency(storage); // needs /opensearch/endpoint + /opensearch/collection-arn
  namespace.addDependency(authnz); // /authnz/idempotency-table-name (namespace + grants APIs)

  // ── Service stacks ─────────────────────────────────────────────────
  const metricService = new MetricServiceStack(
    app,
    `${stackPrefix}-metric-service`,
    {
      vpc: network.vpc,
      lambdaSecurityGroup: network.lambdaSecurityGroup,
      aossSecurityGroup: network.aossSecurityGroup,
      neptuneEndpoint: storage.neptuneClusterEndpoint,
      neptuneClusterArn: storage.neptuneClusterArn,
      allowedOrigin,
      bedrockModelId: config.bedrockEmbedModelId,
      embedDimensions,
      alarmAction,
      entryRole,
    },
  );
  // Metric validation reads the catalog via SSM-resolved params.
  metricService.addDependency(namespace); // /namespace/namespaces-table-name; /metadata-store/table-arn
  metricService.addDependency(authnz); // /authnz/idempotency-table-name

  // The console's "open to agents" (GET / PUT / DELETE …/agent-access): its
  // function is in the mcp stack and exists with exactly one service identity.
  // The route is bound with the same test; without the function it answers 501.
  const agentAccess = hasAgentAccessFunction(
    resolveMcpServiceIdentities(app, resolveDeploymentSwitches(app)),
  );

  const api = new ApiStack(app, `${stackPrefix}-api`, {
    allowedOrigin,
    stubbedInThisDeployment: agentAccess ? [] : [AGENT_ACCESS_API_PATH],
    ...(apiWebAclId && { webAclId: apiWebAclId }),
    alarmAction,
    vpc: network.vpc,
    lambdaSecurityGroup: network.lambdaSecurityGroup,
    authorizerSecurityGroup: network.authorizerSecurityGroup,
    ...verifierTrust,
    entryRole,
    // Set only with api_endpoint_type=PRIVATE (the API is then called through it).
    ...(network.executeApiVpcEndpointId && {
      executeApiVpcEndpointId: network.executeApiVpcEndpointId,
    }),
    rolesTable: authnz.rolesTable,
    resourceRoleMappingsTable: authnz.resourceRoleMappingsTable,
    cacheInvalidationTable: authnz.cacheInvalidationTable,
    ssmPathHandlers: {
      // Namespace CRUD + status lifecycle (GET/PUT/DELETE + PATCH status)
      "/namespaces": `/${prefix}/namespace/api-fn-arn`,
      "/namespaces/{namespaceId}": `/${prefix}/namespace/api-fn-arn`,
      "/namespaces/{namespaceId}/status": `/${prefix}/namespace/api-fn-arn`,
      ...(agentAccess && {
        [AGENT_ACCESS_API_PATH]: `/${prefix}/${AGENT_ACCESS_FN_ARN_PARAMETER}`,
      }),
      "/namespaces/{namespaceId}/sources": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/rescan": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/tables": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}": `/${prefix}/sources/api-fn-arn`,
      // Resource-oriented review endpoints
      "/namespaces/{namespaceId}/sources/{sourceId}/approve": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/reject": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/review": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/metadata": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keys": `/${prefix}/sources/api-fn-arn`,
      // Re-scan: keep (decline) a table/column the re-scan flagged as removed
      "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keep": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/review": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/metadata": `/${prefix}/sources/api-fn-arn`,
      // Scan history: list a source's scan + steward-review events. Without an
      // entry here the route falls back to the not-implemented stub (501).
      "/namespaces/{namespaceId}/sources/{sourceId}/scan": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/scan/{jobId}": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/rescan-schedule": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/event-rescan": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/{sourceId}/metadata": `/${prefix}/sources/api-fn-arn`,
      "/namespaces/{namespaceId}/sources/upload-urls": `/${prefix}/sources/api-fn-arn`,
      "/roles": `/${prefix}/namespace/platform-roles-api-fn-arn`,
      "/namespaces/{namespaceId}/roles": `/${prefix}/namespace/roles-api-fn-arn`,
      "/namespaces/{namespaceId}/roles/{roleId}": `/${prefix}/namespace/roles-api-fn-arn`,
      "/namespaces/{namespaceId}/grants": `/${prefix}/namespace/grants-api-fn-arn`,
      "/namespaces/{namespaceId}/grants/{grantId}": `/${prefix}/namespace/grants-api-fn-arn`,
      "/principals/{principalId}/grants": `/${prefix}/namespace/grants-api-fn-arn`,
      // Platform-scoped grants (cross-namespace roles: platform-admin/viewer)
      "/grants": `/${prefix}/namespace/grants-api-fn-arn`,
      "/grants/{grantId}": `/${prefix}/namespace/grants-api-fn-arn`,
      // ── Metric service ──────────────────────────────────────────
      "/namespaces/{namespaceId}/metrics": `/${prefix}/metric/api-fn-arn`,
      "/namespaces/{namespaceId}/metrics/{name}": `/${prefix}/metric/api-fn-arn`,
      "/namespaces/{namespaceId}/bulk-delete-metrics": `/${prefix}/metric/api-fn-arn`,
      "/namespaces/{namespaceId}/import-osi": `/${prefix}/metric/api-fn-arn`,
      "/namespaces/{namespaceId}/import-osi/upload-url": `/${prefix}/metric/api-fn-arn`,
      "/namespaces/{namespaceId}/import-jobs/{jobId}": `/${prefix}/metric/api-fn-arn`,
      "/namespaces/{namespaceId}/export-osi": `/${prefix}/metric/api-fn-arn`,
      // ── Ontology induction ────────────────────────────────────────
      "/namespaces/{namespaceId}/induce": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/induce/jobs/{jobId}": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/induce/datasources": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/induce/datasources/induced": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals/{proposalId}": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals/{proposalId}/accept": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals/{proposalId}/cancel": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints/jobs/{jobId}": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals/{proposalId}/compile-constraints": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals/{proposalId}/validate": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals/{proposalId}/validate/jobs/{jobId}": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals/{proposalId}/repair-datatypes": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals/{proposalId}/upload-url": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals/update": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/proposals/reject": `/${prefix}/ontology-engine/api-fn-arn`,
      // ── Ontology engine — graph, ontologies, embeddings, validation ─
      "/namespaces/{namespaceId}/ontology/foundational": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/ontology/foundational/{key}/load": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/graph/search": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/graph/ontology-overview": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/graph/class": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/graph/object-property": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/graph/datatype-property": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/ontologies": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/ontologies/{ontologyId}": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/ontologies/{ontologyId}/download": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/ontologies/upload-url": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-from-s3": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-status/{jobId}": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/embeddings": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/embeddings/batch": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/embeddings/search": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/embeddings/by-entity/{entityUri}": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/embeddings/by-ontology/{ontologyId}": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/validate": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/validate/jobs": `/${prefix}/ontology-engine/api-fn-arn`,
      "/namespaces/{namespaceId}/validate/jobs/{jobId}": `/${prefix}/ontology-engine/api-fn-arn`,
      // ── System health ──────────────────────────────────────────────
      "/system-health": `/${prefix}/ontology-engine/api-fn-arn`,
      // ── Data Layer (Serve) — runtime query/retrieval ───────────────
      "/namespaces/{namespaceId}/query": `/${prefix}/data-layer/api-fn-arn`,
      "/namespaces/{namespaceId}/translate": `/${prefix}/data-layer/api-fn-arn`,
      "/namespaces/{namespaceId}/kb/search": `/${prefix}/data-layer/api-fn-arn`,
      "/namespaces/{namespaceId}/graph/traverse": `/${prefix}/data-layer/api-fn-arn`,
      // DescribeSchema — data-layer proxies to the ontology-engine api-fn.
      "/namespaces/{namespaceId}/schema": `/${prefix}/data-layer/api-fn-arn`,
    },
  });

  const serve = new ServeStack(app, `${stackPrefix}-serve`, {
    vpc: network.vpc,
    rolesTable: authnz.rolesTable,
    resourceRoleMappingsTable: authnz.resourceRoleMappingsTable,
    aossSecurityGroup: network.aossSecurityGroup,
    neptuneSecurityGroup: network.neptuneSecurityGroup,
    lambdaSecurityGroup: network.lambdaSecurityGroup,
    neptuneClusterArn: storage.neptuneClusterArn,
    neptuneEndpoint: storage.neptuneClusterEndpoint,
    ontologyBucketArn: storage.ontologyArtifactsBucket.bucketArn,
    athenaResultsBucketName: storage.athenaResultsBucket.bucketName,
    vkgEndpoint: `http://vkg.${prefix}-${envName}-services.local:${vkg.containerPort}`,
    agentCoreAzNames,
    bedrockLlmModelId: config.bedrockLlmModelId,
    bedrockEmbedModelId: config.bedrockEmbedModelId,
    embedDimensions,
    allowedOverrideModels: config.allowedOverrideModels,
    alarmAction,
    ...verifierTrust,
    jwksClientSecurityGroup: identity.jwksClientSecurityGroup,
    entryRole,
  });
  serve.addDependency(namespace); // needs /namespace/namespaces-table-name SSM param
  serve.addDependency(auth); // needs /issuer, /userpool-client-id, /mcp-client-id SSM params

  const sources = new SourcesStack(app, `${stackPrefix}-sources`, {
    network,
    storage,
    allowedOrigin,
    bedrockChatModelId: config.bedrockChatModelId,
    bedrockEmbedModelId: config.bedrockEmbedModelId,
    bedrockEmbedDimensions: embedDimensions,
    alarmAction,
    entryRole,
  });
  sources.addDependency(namespace); // needs SSM params from namespace stack (/metadata-store/table-arn)
  sources.addDependency(storage); // needs Neptune/OpenSearch endpoints
  // No dependency on serve: DbConnectorFn reads the serve runtime role ARN from SSM at runtime.
  sources.addDependency(authnz); // /authnz/idempotency-table-name

  api.addDependency(sources);
  api.addDependency(metricService);
  api.addDependency(auth); // needs /issuer, /userpool-client-id SSM params
  api.addDependency(namespace); // needs /namespace/namespaces-table-name SSM param (authorizer)

  metricService.addDependency(sources); // /sources/sources-table-name SSM param

  const dataLayer = new DataLayerStack(app, `${stackPrefix}-data-layer`, {
    vpc: network.vpc,
    lambdaSecurityGroup: network.lambdaSecurityGroup,
    allowedOrigin,
    entryRole,
  });
  dataLayer.addDependency(serve); // needs /{prefix}/serve/runtime-arn SSM param
  api.addDependency(dataLayer);

  // The entry's public files: runtime-config.json and the MCP proxy's source
  // bundle, deployed into the entry's site bucket. The entry serves no web
  // application; the stack's name ends in `-web` all the same, because renaming
  // it would replace the stack of a deployed environment (see EntryFilesStack).
  const mcpProxyBundle = Paths.mcpProxyBundle;
  const web = new EntryFilesStack(app, `${stackPrefix}-web`, {
    entrySiteBucket: identity.entry.siteBucket,
    apiEndpoint: api.api.url,
    serveRuntimeArn: serve.queryEndpoint,
    ...(fs.existsSync(mcpProxyBundle) && { publicFilesPath: mcpProxyBundle }),
  });
  web.addDependency(auth);
  web.addDependency(api);
  web.addDependency(serve);

  // ── Ontology Engine ────────────────────────────────────────────────
  // SSM params are read via valueForStringParameter (CFN dynamic refs);
  // CDK can't infer dependencies from those, so declare them here so a
  // fresh-account `cdk deploy --all` synthesizes parents first.
  const ontology = new OntologyStack(app, `${stackPrefix}-ontology`, {
    network,
    serviceNamespace: network.serviceNamespace,
    neptuneClusterArn: storage.neptuneClusterArn,
    neptuneClusterEndpoint: storage.neptuneClusterEndpoint,
    ontologyArtifactsBucket: storage.ontologyArtifactsBucket,
    allowedOrigin,
    bedrockEmbedModelId: config.bedrockEmbedModelId,
    bedrockEmbedDimensions: embedDimensions,
    bedrockInductionLlmModelId: config.bedrockInductionLlmModelId,
    bedrockChatModelId: config.bedrockChatModelId,
    bedrockGroundingLlmModelId: config.bedrockGroundingLlmModelId,
    alarmAction,
    entryRole,
  });
  ontology.addDependency(namespace); // /namespace/namespaces-table-name; /metadata-store/table-arn
  ontology.addDependency(sources); // /sources/sources-table-name
  ontology.addDependency(authnz); // /authnz/idempotency-table-name (api-proxy StartInduction)

  // ApiStack reads /ontology-engine/api-fn-arn via SSM (CFN dynamic ref).
  api.addDependency(ontology);

  // DataLayerStack reads /{prefix}/ontology-engine/api-fn-arn via SSM for its
  // DescribeSchema handler; declare the ordering explicitly (see above).
  dataLayer.addDependency(ontology);

  const mcp = new McpStack(app, `${stackPrefix}-mcp`, {
    vpc: network.vpc,
    rolesTable: authnz.rolesTable,
    resourceRoleMappingsTable: authnz.resourceRoleMappingsTable,
    agentCoreAzNames,
    ...verifierTrust,
    jwksClientSecurityGroup: identity.jwksClientSecurityGroup,
    // Used only with mcp_service_identities: a service runtime asks the
    // bundled identity provider for its own token through the entry. With an
    // external provider there is no such endpoint, and the stack refuses
    // mcp_service_identities.
    ...(!externalIdp && {
      serviceTokenEndpoint: {
        ipAddress: identity.entryIpAddress,
        port: identity.entryAddress.port,
      },
    }),
    entryRole,
    lambdaSecurityGroup: network.lambdaSecurityGroup,
    allowedOrigin,
  });
  mcp.addDependency(serve); // needs CM runtime-arn SSM param
  mcp.addDependency(namespace); // agent-access function: /namespace/namespaces-table-name
  if (agentAccess) {
    api.addDependency(mcp); // /mcp/agent-access-fn-arn (the agent-access route's function)
  }
  mcp.addDependency(auth); // needs /issuer, /mcp-client-id, /authentication-group-token-name SSM params
  // The entry files stack reads ${ssmPrefix}/mcp/runtime-arn (published by mcp) for runtime-config.json;
  // declare the ordering explicitly (see above).
  web.addDependency(mcp);

  // ── Deploy blockers ────────────────────────────────────────────────
  // A stack that would deploy stand-in values synthesizes but refuses to
  // deploy, with the reason (SCLStack.blockDeployment).
  const block = (stackName: string, id: string, reason: string): void => {
    const stack = app.node.tryFindChild(`${stackPrefix}-${stackName}`);
    if (!(stack instanceof SCLStack)) {
      throw new Error(
        `Deploy blocker ${id} names the stack "${stackName}", which this app does not create.`,
      );
    }
    stack.blockDeployment(id, reason);
  };
  // The model names the gateway serves. There are no built-in ones; the names
  // come from the deployment config, which a first-phase deploy does not have yet.
  const modelKeysByStack: Record<string, (keyof SsmConfig)[]> = {
    serve: ["bedrockLlmModelId", "bedrockEmbedModelId"],
    ontology: [
      "bedrockInductionLlmModelId",
      "bedrockChatModelId",
      "bedrockGroundingLlmModelId",
      "bedrockEmbedModelId",
    ],
    sources: ["bedrockChatModelId", "bedrockEmbedModelId"],
    "metric-service": ["bedrockEmbedModelId"],
  };
  for (const [stackName, keys] of Object.entries(modelKeysByStack)) {
    const missing = keys.filter((key) => !config[key]);
    if (missing.length > 0) {
      block(
        stackName,
        "ModelMap",
        `${configParameterName} does not name the model(s) ` +
          `${missing.join(", ")}, so this stack carries a placeholder where a model name belongs. ` +
          "Write the model names to the config (scripts/cn_deploy_config.py), then deploy again.",
      );
    }
  }

  // Every stack with a VPC Lambda waits for EniWarmStack, so its functions reuse
  // the pre-warmed Hyperplane ENIs instead of each paying a ~4 min create.
  // Derived rather than listed, so a new stack with a VPC Lambda is covered too.
  for (const stack of app.node.children) {
    if (
      !(stack instanceof cdk.Stack) ||
      stack === eniWarm ||
      stack === network
    ) {
      continue;
    }
    const hasVpcLambda = stack.node
      .findAll()
      .some((c) => c instanceof lambda.Function && c.isBoundToVpc);
    if (hasVpcLambda) {
      stack.addDependency(eniWarm);
    }
  }

  // Inject the resolved brand tokens (BRAND_PREFIX / GRAPH_BASE_URI /
  // EVENT_SOURCE_PREFIX) into every Lambda and ECS container. Applied as an
  // aspect so a new function cannot fall back to the compiled-in default brand.
  // AgentCore runtimes are not constructs the aspect can reach, so serve-stack
  // and mcp-stack spread `brandEnv()` into their environmentVariables directly.
  cdk.Aspects.of(app).add(new BrandEnvAspect());
  // Every function and container learns the deployment's metric namespace
  // prefix, so none publishes into a namespace another deployment alarms on.
  cdk.Aspects.of(app).add(new MetricNamespaceEnvAspect());

  // The stacks that hold a table or a database cannot be deleted while the
  // deployment keeps its data. Stated here, so that every deploy sets it:
  // a stack that says nothing has the protection turned off by the deploy.
  applyStackTerminationProtection(app, stackPrefix);

  app.synth();
}

void deploy();
