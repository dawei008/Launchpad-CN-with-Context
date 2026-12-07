// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  CloseNamespaceToAgentsCommand,
  ControlPlaneServiceServiceException,
  GetNamespaceAgentAccessCommand,
  OpenNamespaceToAgentsCommand,
} from "@coa/control-plane-client";
import type { NamespaceAgentAccess } from "@coa/control-plane-client";
import { useControlPlaneClient } from "@components/ControlPlaneClientProvider";

const KEY = "namespace-agent-access";
const MAX_RETRIES = 3;

/** HTTP status of a failed agent-access call; undefined for a network failure. */
export function agentAccessStatus(error: unknown): number | undefined {
  return error instanceof ControlPlaneServiceServiceException
    ? error.$metadata?.httpStatusCode
    : undefined;
}

/**
 * The deployment has no agent endpoint: the API answers 501 for the
 * agent-access paths, and no namespace can be opened here.
 */
export function isAgentChannelAbsent(error: unknown): boolean {
  return agentAccessStatus(error) === 501;
}

/**
 * Whether a namespace is open to agents, who opened it and whether the caller
 * may change that. The page never decides the last part itself: `canChange`
 * is what COA's authorizer answered for the signed-in person.
 *
 * 400, 404 and 501 are final. A 403 is retried like 5xx: an expired token
 * gets the same answer.
 */
export function useNamespaceAgentAccess(namespaceId: string) {
  const client = useControlPlaneClient();

  return useQuery<NamespaceAgentAccess, Error>({
    queryKey: [KEY, namespaceId],
    queryFn: async () => {
      const output = await client.send(
        new GetNamespaceAgentAccessCommand({ namespaceId }),
      );
      if (!output.agentAccess) throw new Error("The answer carried no state");
      return output.agentAccess;
    },
    enabled: !!namespaceId,
    staleTime: 30_000,
    retry: (failureCount, error) =>
      ![400, 404, 501].includes(agentAccessStatus(error) ?? 0) &&
      failureCount < MAX_RETRIES,
  });
}

/**
 * Closing a namespace to agents as part of deleting it: the same request the "close"
 * button sends, made as the person who deletes. A namespace that is known not to be
 * open, or an environment without an agent channel, needs none. A closing that does
 * not succeed does not stop the deletion: COA takes the id of a deleted namespace out
 * of the open set at the next opening.
 */
export function useCloseToAgentsOnDeletion(namespaceId: string) {
  const state = useNamespaceAgentAccess(namespaceId);
  const change = useChangeNamespaceAgentAccess();
  const needed =
    !!namespaceId &&
    state.data?.open !== false &&
    !isAgentChannelAbsent(state.error);
  return {
    /** Whether the namespace is known to be open to agents now. */
    isOpen: state.data?.open === true,
    isPending: change.isPending,
    /** true: closed, or nothing to close. false: the closing did not succeed. */
    close: async (): Promise<boolean> => {
      if (!needed) return true;
      try {
        await change.mutateAsync({ namespaceId, open: false });
        return true;
      } catch {
        return false;
      }
    },
  };
}

export interface AgentAccessChange {
  namespaceId: string;
  /** true opens the namespace to agents, false closes it. */
  open: boolean;
}

/**
 * Opens a namespace to agents or closes it. The request carries the namespace
 * id in its path and nothing else. Afterwards the state of every namespace is
 * read again: the count of open namespaces changed for all of them, and what
 * the page then shows is the item the agent endpoint reads at each query.
 */
export function useChangeNamespaceAgentAccess() {
  const client = useControlPlaneClient();
  const queryClient = useQueryClient();

  return useMutation<NamespaceAgentAccess, Error, AgentAccessChange>({
    mutationFn: async ({ namespaceId, open }) => {
      const output = await client.send(
        open
          ? new OpenNamespaceToAgentsCommand({ namespaceId })
          : new CloseNamespaceToAgentsCommand({ namespaceId }),
      );
      if (!output.agentAccess) throw new Error("The answer carried no state");
      return output.agentAccess;
    },
    onSuccess: (state, { namespaceId }) => {
      queryClient.setQueryData([KEY, namespaceId], state);
    },
    // After a failure too: a request whose answer was lost may have been carried out.
    onSettled: () => queryClient.invalidateQueries({ queryKey: [KEY] }),
  });
}
