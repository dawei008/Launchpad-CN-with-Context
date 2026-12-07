// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

export {
  DATA_REQUEST_HEADER,
  DOWNLOAD_PREFIX,
  SESSION_LOST_EVENT,
  currentSessionUser,
  dataFetch,
  dataHeaders,
  sameOrigin,
} from "./session";
export { UserProvider, useUser } from "./UserContext";
export type { UserInfo } from "./UserContext";
