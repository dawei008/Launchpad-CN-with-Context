// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import {
  useMutation,
  useQueryClient,
  UseMutationOptions,
} from "@tanstack/react-query";
import {
  CreateNamespaceCommand,
  ControlPlaneServiceServiceException,
} from "@coa/control-plane-client";
import type {
  CreateNamespaceInput,
  CreateNamespaceOutput,
} from "@coa/control-plane-client";
import { useControlPlaneClient } from "@components/ControlPlaneClientProvider";
import { OWN_GRANTS_QUERY_KEY } from "./use-list-principal-grants";

export function useCreateNamespace(
  options?: Omit<
    UseMutationOptions<
      CreateNamespaceOutput,
      ControlPlaneServiceServiceException,
      CreateNamespaceInput
    >,
    "mutationFn"
  >,
) {
  const client = useControlPlaneClient();
  const queryClient = useQueryClient();

  return useMutation<
    CreateNamespaceOutput,
    ControlPlaneServiceServiceException,
    CreateNamespaceInput
  >({
    ...options,
    mutationFn: async (input) => {
      return client.send(new CreateNamespaceCommand(input));
    },
    // See use-create-source: a caller onSuccess must not skip this refresh.
    onSuccess: (...args) => {
      void queryClient.invalidateQueries({ queryKey: ["namespaces"] });
      // The creator owns what they created: their own grants have one more.
      void queryClient.invalidateQueries({ queryKey: OWN_GRANTS_QUERY_KEY });
      return options?.onSuccess?.(...args);
    },
  });
}
