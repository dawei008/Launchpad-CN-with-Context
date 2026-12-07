// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * "Open to agents": whether the deployment's agent endpoint serves a namespace.
 *
 * Opening gives nobody a right to read. A query made through an agent is
 * carried out as the person who asked, with that person's own grant.
 *
 * These components decide nothing. Whether the signed-in person may change the
 * state is `canChange` in COA's answer; the request to change it carries the
 * namespace id in its path and no body. The disabled states here only spare a
 * request COA would refuse.
 */
import React, { useState } from "react";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Modal from "@cloudscape-design/components/modal";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import { AgentAccessOrigin, NamespaceStatus } from "@coa/control-plane-client";
import type { NamespaceAgentAccess } from "@coa/control-plane-client";
import {
  agentAccessStatus,
  isAgentChannelAbsent,
  useChangeNamespaceAgentAccess,
  useNamespaceAgentAccess,
} from "@api-hooks/use-namespace-agent-access";
import { useAppI18n } from "../../i18n/LocaleProvider";
import type { AppMessage } from "../../i18n/appMessages";
import { formatApiTime } from "../../../lib/timestamps";
import { personLabel } from "@utils/person";

function when(iso: string | undefined, locale: string): string | undefined {
  if (!iso) return undefined;
  try {
    return (
      formatApiTime(iso, locale, {
        year: "numeric",
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      }) ?? undefined
    );
  } catch {
    return iso;
  }
}

/** Who opened the namespace and when, as one sentence; undefined when nothing is recorded. */
function useOpenedLine(state: NamespaceAgentAccess | undefined) {
  const { locale, t } = useAppI18n();
  if (!state?.open) return undefined;
  const at = when(state.openedAt, locale);
  if (state.openedVia === AgentAccessOrigin.CONSOLE && state.openedBy && at) {
    return t("Opened by {who} on {when}. In effect from the next query.", {
      who: personLabel(state.openedBy),
      when: at,
    });
  }
  if (state.openedVia === AgentAccessOrigin.OPERATOR) {
    return at
      ? t("Set by an operator on {when}.", { when: at })
      : t("Set by an operator.");
  }
  return undefined;
}

export interface AgentAccessStatusProps {
  namespaceId: string;
  /** Adds who opened it and how many namespaces are open (the namespace page). */
  detailed?: boolean;
}

/** The state of one namespace, read from COA. */
export const AgentAccessStatus: React.FC<AgentAccessStatusProps> = ({
  namespaceId,
  detailed = false,
}) => {
  const { t } = useAppI18n();
  const { data, isLoading, error } = useNamespaceAgentAccess(namespaceId);
  const opened = useOpenedLine(data);

  if (isLoading) return <Spinner />;
  if (error || !data) {
    return isAgentChannelAbsent(error) ? (
      <StatusIndicator type="stopped">
        {t("This environment has no agent channel")}
      </StatusIndicator>
    ) : (
      <StatusIndicator type="warning">
        {t("The agent access state could not be read")}
      </StatusIndicator>
    );
  }
  const status = data.open ? (
    <StatusIndicator type="success">{t("Open to agents")}</StatusIndicator>
  ) : (
    <StatusIndicator type="stopped">{t("Not open to agents")}</StatusIndicator>
  );
  if (!detailed) return status;
  return (
    <SpaceBetween size="xxs">
      {status}
      {opened && (
        <Box variant="small" color="text-body-secondary">
          {opened}
        </Box>
      )}
      <Box variant="small" color="text-body-secondary">
        {t("{count} of {limit} namespaces are open to agents.", {
          count: data.openCount ?? 0,
          limit: data.limit ?? 0,
        })}
      </Box>
    </SpaceBetween>
  );
};

function failureText(error: unknown): AppMessage {
  const status = agentAccessStatus(error);
  if (status === 403)
    return "You are not allowed to open or close this namespace to agents.";
  if (status === 409)
    return "Nothing was changed. The namespace may no longer be active, the limit may have been reached, or somebody else changed the open namespaces at the same moment. Check the state and try again.";
  return "The request did not succeed. The state shown on this page has been read again; try again if it is not what you asked for.";
}

/** Why the button cannot be used, or undefined when it can. */
function blocked(
  state: NamespaceAgentAccess,
  namespaceStatus: string | undefined,
): { message: AppMessage } | undefined {
  if (state.open) return undefined;
  if (namespaceStatus !== NamespaceStatus.ACTIVE) {
    return { message: "Only an active namespace can be opened to agents." };
  }
  // The limit is COA's to apply: it first takes the ids of deleted namespaces out
  // of the open set, so a count of ten here does not mean that nothing can be opened.
  return undefined;
}

/**
 * In the confirmation of a deletion: says that deleting a namespace that is open
 * to agents closes it to them. Renders nothing for one that is not known to be open.
 */
export const AgentAccessDeletionNote: React.FC<{ namespaceId: string }> = ({
  namespaceId,
}) => {
  const { t } = useAppI18n();
  const { data } = useNamespaceAgentAccess(namespaceId);
  if (!data?.open) return null;
  return (
    <Alert type="info">
      {t(
        "This namespace is open to agents. Deleting it also closes it to agents.",
      )}
    </Alert>
  );
};

export interface AgentAccessActionProps {
  namespaceId: string;
  /** The namespace's own status: only an ACTIVE one can be opened. */
  namespaceStatus: string | undefined;
}

/**
 * The button that opens the namespace to agents or closes it, with the
 * confirmation that says what follows. Renders nothing while the state is
 * unknown or the environment has no agent channel.
 */
export const AgentAccessAction: React.FC<AgentAccessActionProps> = ({
  namespaceId,
  namespaceStatus,
}) => {
  const { t } = useAppI18n();
  const { data } = useNamespaceAgentAccess(namespaceId);
  const change = useChangeNamespaceAgentAccess();
  const [confirming, setConfirming] = useState(false);

  // The service says whether this person may change it. Somebody who may not
  // is told the state beside the namespace's name, and is offered no button.
  if (!data || !data.canChange) return null;
  const opening = !data.open;
  const why = blocked(data, namespaceStatus);
  const label = opening
    ? t("Open it to agents")
    : t("Close to agents");
  const openCount = data.openCount ?? 0;

  const dismiss = () => {
    if (change.isPending) return;
    setConfirming(false);
    change.reset();
  };
  const confirm = () =>
    change.mutate(
      { namespaceId, open: opening },
      { onSuccess: () => setConfirming(false) },
    );

  return (
    <>
      <Button
        disabled={!!why}
        disabledReason={why ? t(why.message) : undefined}
        onClick={() => {
          change.reset();
          setConfirming(true);
        }}
      >
        {label}
      </Button>
      {confirming && (
        <Modal
          visible
          onDismiss={dismiss}
          header={
            opening
              ? t("Open this namespace to agents?")
              : t("Close this namespace to agents?")
          }
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button
                  variant="link"
                  disabled={change.isPending}
                  onClick={dismiss}
                >
                  {t("Cancel")}
                </Button>
                <Button
                  variant="primary"
                  loading={change.isPending}
                  onClick={confirm}
                >
                  {label}
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="s">
            {change.error && (
              <Alert type="error">{t(failureText(change.error))}</Alert>
            )}
            {opening ? (
              <>
                <Box>
                  {t(
                    "People who may already view this namespace will be able to query it through an agent. Nobody gains access they do not have.",
                  )}
                </Box>
                <Box>
                  {t("What they query enters the agent's conversation.")}
                </Box>
                {openCount >= 1 && (
                  <Alert type="warning">
                    {t(
                      "Already open to agents: {count}. Once more than one namespace is open, an agent must say which one it queries, and a query that does not say is refused. An agent can list the namespaces it may query first.",
                      { count: openCount },
                    )}
                  </Alert>
                )}
              </>
            ) : (
              <>
                <Box>
                  {t(
                    "From the next query on, agents cannot query this namespace. A query in progress finishes, and what agents have already received is not affected.",
                  )}
                </Box>
                {openCount === 2 && (
                  <Alert type="warning">
                    {t(
                      "One namespace stays open afterwards, and a query that does not say which namespace it is for is answered from that one.",
                    )}
                  </Alert>
                )}
              </>
            )}
          </SpaceBetween>
        </Modal>
      )}
    </>
  );
};
