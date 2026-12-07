// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * SSE streaming hook for the Playground chat: POSTs to the AgentCore Runtime
 * /invocations endpoint and parses the stream with `eventsource-parser`.
 * Session affinity uses the X-Amzn-Bedrock-AgentCore-Runtime-Session-Id header.
 * The caller does any token buffering.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { EventSourceParserStream } from "eventsource-parser/stream";
import { currentSessionUser, dataFetch } from "@auth";
import type {
  PlaygroundRequest,
  StreamingEvent,
  StreamingErrorEvent,
} from "@app-types/playground";
import { isStreamingEvent } from "@utils/sse-type-guards";
import { deriveRuntimeSessionId } from "@utils/runtime-session-id";

/** Shown when the Playground has no query service to send to. */
export const PLAYGROUND_UNAVAILABLE_MESSAGE =
  "The Playground's query service is not available in this environment yet, so questions cannot be sent.";

/**
 * Shown when the answer's stream ended without its final event (`done` or
 * `error`): the query service was cut off while it answered. Without this the
 * answer would stay "in progress" for ever, with nothing to retry.
 */
export const PLAYGROUND_STREAM_ENDED_MESSAGE =
  "The answer was interrupted before it finished. Ask again.";

export interface UsePlaygroundStreamOptions {
  /** The question-answering endpoint: a path on the console's own address. */
  queryEndpoint: string | undefined;
  onEvent: (event: StreamingEvent) => void;
}

export interface UsePlaygroundStreamReturn {
  submit: (request: PlaygroundRequest) => void;
  isStreaming: boolean;
  cancel: () => void;
}

export function usePlaygroundStream({
  queryEndpoint,
  onEvent,
}: UsePlaygroundStreamOptions): UsePlaygroundStreamReturn {
  const [isStreaming, setIsStreaming] = useState(false);
  const controllerRef = useRef<AbortController | null>(null);
  const onEventRef = useRef(onEvent);

  useEffect(() => {
    onEventRef.current = onEvent;
  });

  const submit = useCallback(
    async (request: PlaygroundRequest) => {
      if (!queryEndpoint) {
        // Emit an error so the request ends instead of spinning forever.
        onEventRef.current(
          makeErrorEvent(
            request.requestId ?? "",
            503,
            PLAYGROUND_UNAVAILABLE_MESSAGE,
            "PlaygroundUnavailable",
          ),
        );
        return;
      }

      // Cancel any in-flight stream.
      controllerRef.current?.abort();
      const controller = new AbortController();
      controllerRef.current = controller;
      setIsStreaming(true);

      // Session affinity: X-Amzn-Bedrock-AgentCore-Runtime-Session-Id must be ≥33 chars
      // and stable per person. The console account id is what the browser knows of who is
      // signed in; deriveRuntimeSessionId pads / normalizes it.
      const runtimeSessionId = deriveRuntimeSessionId(currentSessionUser());

      try {
        const response = await dataFetch(queryEndpoint, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            ...(runtimeSessionId && {
              "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": runtimeSessionId,
            }),
          },
          body: JSON.stringify({ ...request, stream: true }),
          signal: controller.signal,
        });

        // Pre-stream error: HTTP 4xx/5xx before streaming starts
        if (!response.ok) {
          let errorBody = "";
          try {
            errorBody = await response.text();
          } catch {
            // ignore read failure
          }
          onEventRef.current(
            makeErrorEvent(
              request.requestId ?? "",
              response.status,
              errorBody || `HTTP ${response.status}`,
            ),
          );
          setIsStreaming(false);
          return;
        }

        if (!response.body) {
          onEventRef.current(
            makeErrorEvent(
              request.requestId ?? "",
              0,
              "Response body is empty",
            ),
          );
          setIsStreaming(false);
          return;
        }

        // Pipe response through eventsource-parser's TransformStream
        const eventStream = response.body
          .pipeThrough(new TextDecoderStream())
          .pipeThrough(new EventSourceParserStream());

        const reader = eventStream.getReader();
        // Whether the answer's final event (`done` or `error`) was delivered.
        let finished = false;

        while (true) {
          const { done, value: sseMessage } = await reader.read();
          if (done) break;

          // AgentCore sends each yielded dict as: data: {json}\n\n
          // eventsource-parser delivers { data: string, event?: string }
          // The event type lives inside the JSON payload as "type" field.
          const data = (sseMessage as { data?: string; event?: string }).data;
          if (!data) continue;

          try {
            const parsed: unknown = JSON.parse(data);
            if (isStreamingEvent(parsed)) {
              if (parsed.type === "done" || parsed.type === "error") {
                finished = true;
              }
              onEventRef.current(parsed);
            }
          } catch {
            // Non-JSON data line, skip (e.g., keepalive or comment)
          }
        }

        if (!finished && !controller.signal.aborted) {
          // The stream closed cleanly but nothing ended the answer.
          onEventRef.current(
            makeErrorEvent(
              request.requestId ?? "",
              0,
              PLAYGROUND_STREAM_ENDED_MESSAGE,
              "StreamEnded",
            ),
          );
        }
      } catch (err: unknown) {
        // AbortError: user cancelled via new query or navigation, suppress
        if (err instanceof DOMException && err.name === "AbortError") {
          return;
        }
        onEventRef.current(
          makeErrorEvent(request.requestId ?? "", 0, "Stream reading failed"),
        );
      } finally {
        setIsStreaming(false);
      }
    },
    [queryEndpoint],
  );

  const cancel = useCallback(() => {
    controllerRef.current?.abort();
  }, []);

  // Cleanup on unmount: abort any in-flight stream to prevent orphaned requests
  useEffect(() => {
    return () => {
      controllerRef.current?.abort();
    };
  }, []);

  return { submit, isStreaming, cancel };
}

/** Construct a typed error event for the reducer. */
function makeErrorEvent(
  requestId: string,
  statusCode: number,
  message: string,
  error = statusCode === 401 ? "AuthError" : "StreamError",
): StreamingErrorEvent {
  return {
    type: "error",
    requestId,
    timestamp: new Date().toISOString(),
    payload: {
      error,
      message,
      statusCode,
    },
  };
}
