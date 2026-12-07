// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

export {
  UI_DISPLAY_TITLE,
  DEFAULT_RESOURCE_PREFIX,
  DEFAULT_ENV,
  DEFAULT_EVENT_BUS_NAME,
  RUNTIME_CONFIG_FILENAME,
  SUPPORTED_UPLOAD_CONTENT_TYPES,
  MAX_UPLOAD_FILES,
  TABLE_NAMES,
  DEFAULT_GRAPH_BASE_URI,
  DEFAULT_URN_PREFIX,
  DEFAULT_VOCAB_PREFIX,
  DEFAULT_EVENT_SOURCE_PREFIX,
  DEFAULT_DZ_TYPE_PREFIX,
  BRAND,
} from "./constants";
export type { RuntimeConfig } from "./types";
export {
  awsPartition,
  awsDnsSuffix,
  agentCoreDataPlaneEndpoint,
} from "./partition";
export type { AwsPartition } from "./partition";
export { NAMESPACE_ID_PREFIX } from "./namespace";
export { PrincipalType, ResourceType, sanitizePrincipalKey } from "./authnz";
export type { ResourceRoleMapping } from "./authnz";
export {
  DEFAULT_LANGUAGE,
  LanguageTagError,
  canonicalizeLanguageTag,
  primaryLanguage,
} from "./language-tags";
