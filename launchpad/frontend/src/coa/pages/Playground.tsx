// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React, {
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useInView } from "react-intersection-observer";
import {
  Box,
  Button,
  Flashbar,
  Header,
  SegmentedControl,
  SpaceBetween,
  StatusIndicator,
} from "@cloudscape-design/components";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import { useCurrentNamespace } from "@components/NamespaceProvider";
import { useSplitPanel } from "@components/SplitPanelProvider";
import { useToolsPanel } from "@components/ToolsPanelProvider";
import {
  ChatContainer,
  ChatMessage,
  ChatErrorBoundary,
  SamplePrompts,
} from "@components/Chat";
import { RationalePanel } from "@components/Chat/RationalePanel";
import { usePlaygroundChatSSE } from "@api-hooks/use-playground-chat-sse";
import { usePlaygroundStarters } from "@api-hooks/use-playground-starters";
import type { ChatMessage as ChatMessageType, ExecutionMode } from "@app-types";
import { HomeHelpPanel } from "./HomeHelpPanel";
import { scrollToBottom } from "@utils/scroll";
import { useViewportFill } from "@utils/viewport-fill";

import { buildQueryEndpoint } from "@utils/build-query-endpoint";
import { interpretedQueryOf } from "@utils/interpreted-query";
import { queryTraceDetailPath } from "@utils/query-trace-paths";
import { useAppI18n } from "../i18n/LocaleProvider";

export const Playground: React.FC = () => {
  const { t } = useAppI18n();
  const executionModeOptions: readonly {
    id: ExecutionMode;
    text: string;
  }[] = [
    { id: "standard", text: t("Standard") },
    { id: "deep-reasoning", text: t("Deep Reasoning") },
  ];
  const runtimeContext = useContext(RuntimeConfigContext);
  const { namespaceId: urlNamespaceId } = useParams<{ namespaceId: string }>();
  const { namespaceId: providerNamespaceId } = useCurrentNamespace();

  const namespaceId =
    providerNamespaceId ||
    urlNamespaceId ||
    (import.meta.env.DEV ? "demo" : "");

  useBreadcrumbTrail([{ text: t("Serve") }, { text: t("Playground") }]);

  const [inputValue, setInputValue] = useState("");
  // Defaults to "standard" to match serve's deployment default.
  const [mode, setMode] = useState<ExecutionMode>("standard");
  const [selectedMessage, setSelectedMessage] = useState<
    ChatMessageType | undefined
  >();

  const navigate = useNavigate();
  const { openPanel, closePanel } = useSplitPanel();
  const { registerDrawer, unregisterDrawer } = useToolsPanel();

  const {
    state,
    sessionId,
    isRestoring,
    restoreTimedOut,
    dismissRestoreWarning,
    isStreaming,
    sendQuery,
    newChat,
    retryQuery,
    hasMoreHistory,
    isLoadingOlderHistory,
    requestOlderHistory,
  } = usePlaygroundChatSSE({
    queryEndpoint: buildQueryEndpoint(runtimeContext),
    namespaceId,
  });

  // Published sample questions, else starters made from the namespace's metrics.
  const exampleQuestions = usePlaygroundStarters(namespaceId);

  // Auto-load older history when sentinel scrolls into view.
  // onChange fires only on visibility TRANSITIONS (not while staying visible),
  // which prevents the re-trigger loop after prepend.
  const { ref: loadMoreRef } = useInView({
    threshold: 0,
    onChange: (visible) => {
      if (visible && hasMoreHistory && !isLoadingOlderHistory) {
        requestOlderHistory();
      }
    },
  });

  const chatScrollRef = useRef<HTMLDivElement>(null);
  const page = useViewportFill<HTMLDivElement>();

  const handleSubmit = () => {
    const query = inputValue.trim();
    if (!query || !namespaceId) return;
    sendQuery(query, mode);
    setInputValue("");
    requestAnimationFrame(() => {
      scrollToBottom(chatScrollRef.current);
    });
  };

  const handleSamplePrompt = useCallback(
    (question: string) => {
      if (!namespaceId) return;
      sendQuery(question, mode);
      setInputValue("");
    },
    [namespaceId, sendQuery, mode],
  );

  const findUserQuery = useCallback(
    (msg: ChatMessageType): string | undefined => {
      if (!msg.replyToId) return undefined;
      const userMsg = state.messages.find((m) => m.id === msg.replyToId);
      return userMsg?.content;
    },
    [state.messages],
  );

  const handleRationaleClick = useCallback(
    (msg: ChatMessageType) => {
      setSelectedMessage(msg);
      const query = findUserQuery(msg);
      openPanel(
        t("Rationale"),
        <RationalePanel
          message={msg}
          sessionId={sessionId}
          userQuery={query}
          namespaceId={namespaceId}
        />,
      );
    },
    [openPanel, sessionId, findUserQuery, t, namespaceId],
  );

  // Update the split panel content when the selected message's response arrives
  const selectedMessageId = selectedMessage?.id;
  useEffect(() => {
    if (!selectedMessageId) return;
    const updated = state.messages.find((m) => m.id === selectedMessageId);
    if (updated && updated.response && updated !== selectedMessage) {
      setSelectedMessage(updated);
      const query = findUserQuery(updated);
      openPanel(
        t("Rationale"),
        <RationalePanel
          message={updated}
          sessionId={sessionId}
          userQuery={query}
          namespaceId={namespaceId}
        />,
      );
    }
  }, [
    state.messages,
    selectedMessageId,
    selectedMessage,
    openPanel,
    sessionId,
    findUserQuery,
    t,
    namespaceId,
  ]);

  useEffect(() => {
    registerDrawer({
      id: "onboarding",
      content: <HomeHelpPanel />,
      trigger: {
        iconName: "map",
      },
      ariaLabels: {
        drawerName: t("Get started"),
        closeButton: t("Close Get started"),
      },
    });
    return () => {
      closePanel();
      unregisterDrawer("onboarding");
    };
  }, [registerDrawer, unregisterDrawer, closePanel, t]);

  const isReady = !isRestoring && !isStreaming && !!namespaceId;
  const canSubmit = isReady && inputValue.trim().length > 0;

  return (
    <div
      ref={page.ref}
      data-testid="playground-page"
      style={{
        display: "flex",
        flexDirection: "column",
        // what is left of the window under this block: the question box stays in the
        // window, so asking does not scroll the title away (utils/viewport-fill)
        height: page.height ?? "calc(100vh - 240px)",
        overflow: "hidden",
      }}
    >
      <Header
        description={t(
          "For testing and trying out questions on your data only. For real use, go through an Agent.",
        )}
        variant="h1"
        actions={
          <SpaceBetween direction="horizontal" size="xs">
            <SegmentedControl
              selectedId={mode}
              onChange={({ detail }) => {
                // A typed lookup, so an id and the setter cannot drift apart.
                const picked = executionModeOptions.find(
                  (o) => o.id === detail.selectedId,
                );
                if (picked) setMode(picked.id);
              }}
              label={t("Execution mode")}
              options={executionModeOptions}
            />
            <Button
              variant="normal"
              onClick={newChat}
              disabled={state.messages.length === 0}
            >
              {t("New chat")}
            </Button>
          </SpaceBetween>
        }
      >
        {t("Playground")}
      </Header>

      {!buildQueryEndpoint(runtimeContext) && (
        <StatusIndicator type="warning">
          {t("Query endpoint not configured.")}
        </StatusIndicator>
      )}
      {!namespaceId && (
        <StatusIndicator type="warning">
          {t("No namespace selected. Choose one from the top navigation.")}
        </StatusIndicator>
      )}

      <div
        style={{
          flex: 1,
          position: "relative",
          marginTop: "16px",
          minHeight: 0,
        }}
      >
        <div style={{ position: "absolute", inset: 0 }}>
          {restoreTimedOut && (
            <Flashbar
              items={[
                {
                  type: "warning",
                  content: t("Previous session history may not have loaded"),
                  dismissible: true,
                  onDismiss: dismissRestoreWarning,
                  id: "restore-timeout-warning",
                },
              ]}
            />
          )}
          <ChatContainer
            isEmpty={state.messages.length === 0 && isReady && !hasMoreHistory}
            inputValue={inputValue}
            onInputChange={setInputValue}
            onSubmit={handleSubmit}
            inputDisabled={!isReady}
            submitDisabled={!canSubmit}
            emptyStateContent={
              <SamplePrompts
                questions={exampleQuestions}
                onSelect={handleSamplePrompt}
                disabled={!isReady}
              />
            }
          >
            {!isReady && !isStreaming && state.messages.length === 0 && (
              <Box textAlign="center" padding="l">
                <StatusIndicator type="loading">
                  {!namespaceId ? t("Connecting") : t("Restoring session")}
                </StatusIndicator>
              </Box>
            )}
            {hasMoreHistory && !isRestoring && (
              <div ref={loadMoreRef}>
                <Box
                  textAlign="center"
                  padding={{ vertical: "xs" }}
                  color="text-body-secondary"
                  fontSize="body-s"
                >
                  {isLoadingOlderHistory ? (
                    <StatusIndicator type="loading">
                      {t("Loading earlier messages")}
                    </StatusIndicator>
                  ) : (
                    <Button
                      iconName="angle-up"
                      variant="normal"
                      onClick={requestOlderHistory}
                    >
                      {t("Load earlier messages")}
                    </Button>
                  )}
                </Box>
              </div>
            )}
            <div ref={chatScrollRef} />
            {(isReady || state.messages.length > 0) &&
              state.messages.map((msg) => (
                <ChatErrorBoundary
                  key={msg.id}
                  onRetry={
                    msg.role === "assistant" && !msg.isLoading
                      ? () => retryQuery(msg, mode)
                      : undefined
                  }
                >
                  <ChatMessage
                    role={msg.role}
                    messageId={msg.id}
                    state={
                      msg.isLoading
                        ? "loading"
                        : msg.error
                          ? "error"
                          : "success"
                    }
                    content={msg.content}
                    timestamp={msg.timestamp}
                    errorMessage={msg.error?.message}
                    errorDetails={
                      msg.error
                        ? {
                            error: msg.error.error,
                            statusCode: msg.error.statusCode,
                            requestId: msg.error.requestId,
                            details: msg.error.details,
                          }
                        : undefined
                    }
                    onRetry={
                      msg.role === "assistant" && msg.error
                        ? () => retryQuery(msg, mode)
                        : undefined
                    }
                    stage={msg.stage}
                    streamingTokens={msg.streamingTokens}
                    liveTraceSteps={msg.liveTraceSteps}
                    onRationaleClick={
                      msg.role === "assistant" &&
                      msg.response &&
                      (!msg.isRestored ||
                        (msg.response.result?.trace?.length ?? 0) > 0)
                        ? () => handleRationaleClick(msg)
                        : undefined
                    }
                    onOpenRecord={
                      // A restored turn has no live trace; its stored record has the steps.
                      msg.role === "assistant" &&
                      msg.isRestored &&
                      msg.requestId &&
                      namespaceId
                        ? () =>
                            navigate(
                              queryTraceDetailPath(
                                namespaceId,
                                msg.requestId ?? "",
                              ),
                            )
                        : undefined
                    }
                    response={
                      msg.response
                        ? {
                            tier: msg.response.result?.tier ?? 0,
                            confidence:
                              msg.response.result?.confidence?.score ?? 0,
                            rationale:
                              msg.response.result?.confidence?.rationale ?? "",
                            synthesizedAnswer:
                              msg.response.result?.synthesizedAnswer,
                            resultRows: msg.response.result?.resultRows,
                            queryUsed: msg.response.result?.queryUsed,
                            sparqlGenerated:
                              msg.response.result?.sparqlGenerated,
                            executionMode: msg.response.result?.executionMode,
                            latencyMs: (
                              msg.response.result?.trace ?? []
                            ).reduce((sum, t) => sum + t.durationMs, 0),
                            suppressedRows:
                              msg.response.result?.metadata?.suppressedRows,
                            interpretedQuery: interpretedQueryOf(
                              msg.response.result?.metadata,
                              state.messages.find((m) => m.id === msg.replyToId)
                                ?.content,
                            ),
                            trace: msg.response.result?.trace,
                            supportingContent:
                              msg.response.result?.supportingContent,
                            graphContext: msg.response.result?.graphContext,
                            restored: msg.isRestored,
                            restoredRowCount:
                              msg.response.result?.restoredRowCount,
                          }
                        : undefined
                    }
                  />
                </ChatErrorBoundary>
              ))}
          </ChatContainer>
        </div>
      </div>
    </div>
  );
};
