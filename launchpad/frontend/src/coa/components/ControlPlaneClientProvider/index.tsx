// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React, {
  createContext,
  PropsWithChildren,
  useContext,
  useMemo,
  useRef,
} from "react";
import { ControlPlaneServiceClient } from "@coa/control-plane-client";
import { RuntimeConfigContext } from "../RuntimeContext";
import { sessionRequestHandler } from "./session-request-handler";
import {
  isForbiddenError,
  isRefusalBoilerplate,
  REFUSAL_SENTENCE,
} from "../../utils/errors";
import { useAppI18n } from "../../i18n/LocaleProvider";

const ControlPlaneClientContext = createContext<
  ControlPlaneServiceClient | undefined
>(undefined);

export const useControlPlaneClient = (): ControlPlaneServiceClient => {
  const ctx = useContext(ControlPlaneClientContext);
  if (!ctx)
    throw new Error(
      "useControlPlaneClient must be used within ControlPlaneClientProvider",
    );
  return ctx;
};

/**
 * A refusal's sentence, wherever the service wrote it. The sources service answers `{error, ...}`  while the generated client reads only `message`, falling back to "UnknownError"; the client keeps every body
 * field on the exception, so the sentence is there to read. A modeled `message` is kept as it is.
 */
function withServiceSentence(err: unknown, refusal: () => string): unknown {
  if (err instanceof Error) {
    const sentence = "error" in err ? err.error : undefined;
    const fallback = !err.message || err.message === "UnknownError";
    if (fallback && typeof sentence === "string" && sentence) {
      err.message = sentence;
    }
    // A refusal that says no more than "refused" (the entry's fixed English
    // sentence for every authorization denial) is told in the reader's
    // language, with what to do next. Every page shows `message`.
    if (isForbiddenError(err) && isRefusalBoilerplate(err.message)) {
      err.message = refusal();
    }
  }
  return err;
}

export const ControlPlaneClientProvider: React.FC<PropsWithChildren> = ({
  children,
}) => {
  const runtimeContext = useContext(RuntimeConfigContext);
  const apiEndpoint = runtimeContext?.apiEndpoint;
  // The client outlives a language switch: it reads the sentence when it needs it.
  const { t } = useAppI18n();
  const refusal = useRef(() => t(REFUSAL_SENTENCE));
  refusal.current = () => t(REFUSAL_SENTENCE);

  const client = useMemo(() => {
    if (!apiEndpoint) return undefined;

    const created = new ControlPlaneServiceClient({
      endpoint: apiEndpoint.replace(/\/$/, ""),
      // The model says "bearer token", so the generated client insists on one and writes
      // it into an Authorization header. There is no token in the browser: this
      // placeholder is all it gets, and `sessionRequestHandler` removes the header before
      // anything is sent (the console's session authorizes the request, see @auth).
      token: { token: "none" },
      requestHandler: sessionRequestHandler() as never,
    });
    created.middlewareStack.add(
      (next) => async (args) => {
        try {
          return await next(args);
        } catch (err) {
          throw withServiceSentence(err, () => refusal.current());
        }
      },
      { step: "initialize", name: "coaServiceSentence" },
    );
    return created;
  }, [apiEndpoint]);

  return (
    <ControlPlaneClientContext.Provider value={client}>
      {children}
    </ControlPlaneClientContext.Provider>
  );
};
