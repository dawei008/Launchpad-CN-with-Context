// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * Lets a page publish breadcrumb items into the AppLayout `breadcrumbs` slot
 * via `setBreadcrumbs`/`clearBreadcrumbs`.
 */
import React, { createContext, useCallback, useContext, useState } from "react";

/**
 * A single breadcrumb crumb. What it is decides how the layout shows it:
 *
 * - `href`: the address of the page the crumb leads to. A real link (it can be
 *   opened in a new tab); a plain click runs `onClick`, which navigates there.
 * - `onClick` alone: something the crumb does on the page that is open (the
 *   graph explorer's "back to the search"). No address.
 * - neither: plain text. A group the page sits in that has no page of its own
 *   ("Data semantics", "Ontology"), and the page that is open.
 */
export interface BreadcrumbItem {
  text: string;
  href?: string;
  onClick?: () => void;
}

interface BreadcrumbContextValue {
  items: BreadcrumbItem[];
  setBreadcrumbs: (items: BreadcrumbItem[]) => void;
  clearBreadcrumbs: () => void;
}

const BreadcrumbContext = createContext<BreadcrumbContextValue>({
  items: [],
  setBreadcrumbs: () => {},
  clearBreadcrumbs: () => {},
});

export function BreadcrumbProvider({
  children,
}: {
  children: React.ReactNode;
}) {
  const [items, setItems] = useState<BreadcrumbItem[]>([]);

  const setBreadcrumbs = useCallback((next: BreadcrumbItem[]) => {
    setItems(next);
  }, []);

  const clearBreadcrumbs = useCallback(() => {
    setItems([]);
  }, []);

  return (
    <BreadcrumbContext.Provider
      value={{ items, setBreadcrumbs, clearBreadcrumbs }}
    >
      {children}
    </BreadcrumbContext.Provider>
  );
}

export function useBreadcrumbs() {
  return useContext(BreadcrumbContext);
}
