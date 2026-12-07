// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { useQuery } from "@tanstack/react-query";
import { ListPrincipalGrantsCommand } from "@coa/control-plane-client";
import type { ListPrincipalGrantsOutput } from "@coa/control-plane-client";
import { useControlPlaneClient } from "../components/ControlPlaneClientProvider";
import { collectAllPages } from "../utils/pagination";

const SELF_PRINCIPAL = "me";

/**
 * The cache key of the caller's own grants. A mutation that can change them
 * (creating or deleting a namespace, giving or removing a grant) invalidates
 * it, so what the pages offer the person follows what they just did.
 */
export const OWN_GRANTS_QUERY_KEY = [
  "principals",
  SELF_PRINCIPAL,
  "grants",
] as const;

/**
 * The caller's own grants: the one call the API answers for every signed-in
 * user, with or without a grant. `enabled: false` holds it back until asked.
 */
export function useListPrincipalGrants(options?: { enabled?: boolean }) {
  const client = useControlPlaneClient();

  return useQuery<ListPrincipalGrantsOutput, Error>({
    queryKey: OWN_GRANTS_QUERY_KEY,
    enabled: options?.enabled ?? true,
    // Every page, merged into one output: the profile lists all of the
    // caller's grants. A page can be short or empty while nextToken is set.
    queryFn: async () => {
      const grants = await collectAllPages(
        "ListPrincipalGrants",
        async (nextToken) => {
          const out = await client.send(
            new ListPrincipalGrantsCommand({
              principalId: SELF_PRINCIPAL,
              nextToken,
            }),
          );
          return { items: out.grants ?? [], nextToken: out.nextToken };
        },
      );
      return { grants };
    },
  });
}
