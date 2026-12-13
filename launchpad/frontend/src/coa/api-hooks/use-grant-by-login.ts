// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type ApiError, type LoginGrantBody } from "../../lib/api";
import { OWN_GRANTS_QUERY_KEY } from "./use-list-principal-grants";

/**
 * A data domain's grant to a login name, through the console's back end
 * (`api.grantByLogin`), for a Permissions page that cannot read the console's accounts.
 * Refreshes what `useCreateGrant` refreshes.
 */
export function useGrantByLogin() {
  const queryClient = useQueryClient();
  return useMutation<
    { granted: boolean },
    ApiError,
    { namespaceId: string; body: LoginGrantBody }
  >({
    mutationFn: ({ namespaceId, body }) => api.grantByLogin(namespaceId, body),
    onSuccess: (_data, variables) => {
      queryClient.invalidateQueries({
        queryKey: ["namespace-grants", variables.namespaceId],
      });
      queryClient.invalidateQueries({ queryKey: OWN_GRANTS_QUERY_KEY });
    },
  });
}
