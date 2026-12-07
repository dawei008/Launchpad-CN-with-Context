// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  CreateGrantCommand,
  ControlPlaneServiceServiceException,
} from "@coa/control-plane-client";
import type {
  CreateGrantInput,
  CreateGrantOutput,
} from "@coa/control-plane-client";
import { useControlPlaneClient } from "@components/ControlPlaneClientProvider";
import { OWN_GRANTS_QUERY_KEY } from "./use-list-principal-grants";

/**
 * Mutation hook to grant a principal (user/group) a role on a namespace.
 * Invalidates the namespace grants list on success.
 */
export function useCreateGrant() {
  const client = useControlPlaneClient();
  const queryClient = useQueryClient();

  return useMutation<
    CreateGrantOutput,
    ControlPlaneServiceServiceException,
    CreateGrantInput
  >({
    mutationFn: async (input) => {
      return client.send(new CreateGrantCommand(input));
    },
    onSuccess: (_data, variables) => {
      queryClient.invalidateQueries({
        queryKey: ["namespace-grants", variables.namespaceId],
      });
      // The grant may be the caller's own, or their group's.
      queryClient.invalidateQueries({ queryKey: OWN_GRANTS_QUERY_KEY });
    },
  });
}
