// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { useQuery } from "@tanstack/react-query";
import { ListPlatformRolesCommand } from "@coa/control-plane-client";
import type { ListPlatformRolesOutput } from "@coa/control-plane-client";
import { useControlPlaneClient } from "../components/ControlPlaneClientProvider";

/**
 * The platform role catalogue. The API refuses it (403) to a caller who holds
 * no grant at all, so a page that needs it only for some callers passes
 * `enabled` instead of asking for everyone.
 */
export function useListPlatformRoles(options?: { enabled?: boolean }) {
  const client = useControlPlaneClient();

  return useQuery<ListPlatformRolesOutput, Error>({
    queryKey: ["roles"],
    enabled: options?.enabled ?? true,
    queryFn: async () => {
      return client.send(new ListPlatformRolesCommand({}));
    },
  });
}
