// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, vi } from "vitest";
import { cleanup } from "@testing-library/react";
import { setLanguage } from "../lib/language";

// Page tests provide no control-plane client, so the breadcrumb hook is a no-op
// here. use-breadcrumb-trail.test.ts unmocks it to test it.
vi.mock("@api-hooks/use-breadcrumb-trail", () => ({
  useBreadcrumbTrail: () => undefined,
}));

// The stub echoes the id as the name with canAccess false, so namespace crumbs
// render as plain text. Breadcrumb tests supply their own mock.
vi.mock("@api-hooks/use-namespace", () => ({
  useNamespace: (namespaceId?: string) => ({
    name: namespaceId ?? "",
    canAccess: false,
    isLoading: false,
  }),
}));

// The console defaults to Simplified Chinese, but unit tests assert on the
// English copy, which is also the catalogue key. Choose English before each
// test so a test that mounts LocaleProvider reads English, as a component
// rendered without the provider already does. A test of the Chinese console
// stores "zh-CN" under the console's language key (or clears it) itself.
beforeEach(() => {
  // A test file can opt into the node environment, where there is no window.
  if (typeof window !== "undefined") setLanguage("en");
});

// Unmount any component rendered by a test after it finishes. Without this,
// happy-dom accumulates every test's DOM in one document, so a test that
// asserts the ABSENCE of text (e.g. `queryByText(...).toBeNull()`) can match a
// leaked node from an earlier test's render and flake under parallel load.
afterEach(() => {
  cleanup();
});
