// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { useEffect, useMemo } from "react";
import { useNavigate } from "react-router-dom";
import {
  useBreadcrumbs,
  type BreadcrumbItem,
} from "@components/BreadcrumbProvider";
import { useAppI18n } from "../i18n/LocaleProvider";
import { useNamespace } from "./use-namespace";

/**
 * Declarative description of one crumb a page wants to publish.
 *
 * A page describes *where it is*; this hook turns that into the final
 * `BreadcrumbItem[]`, prepending the root (the console's menu group these
 * pages sit in, "Data semantics" — a group of the sidebar, which has no page
 * of its own and is therefore plain text), giving a crumb with an `href` its
 * address and the `navigate` click that goes there, and security-trimming
 * namespace up-links.
 */
export interface TrailCrumb {
  text: string;
  /**
   * Target path. When present the crumb becomes a navigable link; when
   * omitted the crumb is plain text (use for the current page — the last
   * crumb — and for non-navigable grouping labels like "Ontology").
   */
  href?: string;
  /**
   * Namespace this crumb's link belongs to. When set, the link is only kept
   * if the current user has access to that namespace; otherwise the crumb
   * falls back to plain text (security trim). Omit for namespace-agnostic
   * crumbs (e.g. "Namespaces", "Profile").
   */
  namespaceId?: string;
}

/**
 * Publish a context-aware, grant-trimmed breadcrumb trail for the current page.
 *
 * Callers pass only the crumbs below the implicit root. A crumb whose
 * `namespaceId` the user cannot open (per `GetNamespace(id)`) renders as plain
 * text. Pass `undefined` to publish nothing (the shell's route-default
 * breadcrumb) without violating the rules-of-hooks.
 */
export function useBreadcrumbTrail(trail: TrailCrumb[] | undefined): void {
  const navigate = useNavigate();
  const { t } = useAppI18n();
  const { setBreadcrumbs, clearBreadcrumbs } = useBreadcrumbs();

  // A trail references at most one namespace, so one GetNamespace(id) call
  // answers the access check for every crumb; the dev-mode check enforces it.
  const namespaceIds = trail
    ?.map((c) => c.namespaceId)
    .filter((id): id is string => id !== undefined);
  if (
    process.env.NODE_ENV !== "production" &&
    namespaceIds &&
    new Set(namespaceIds).size > 1
  ) {
    console.error(
      "useBreadcrumbTrail: trail references more than one distinct " +
        `namespaceId (${[...new Set(namespaceIds)].join(", ")}); only the ` +
        "first is used for access trimming, so crumbs for the others may " +
        "be gated incorrectly.",
    );
  }
  const trailNamespaceId = namespaceIds?.[0];
  const { canAccess: canAccessNamespace } = useNamespace(trailNamespaceId);

  // Serialize the trail so the effect only re-runs on a real change, not on
  // every render's fresh array identity.
  const trailKey = JSON.stringify(trail ?? null);

  const items = useMemo<BreadcrumbItem[] | null>(() => {
    if (!trail) return null;
    const root: BreadcrumbItem = { text: t("Data semantics") };
    const rest = trail.map((c) => {
      const linkable =
        c.href !== undefined &&
        (c.namespaceId === undefined || canAccessNamespace);
      const href = c.href;
      return linkable && href !== undefined
        ? { text: c.text, href, onClick: () => navigate(href) }
        : { text: c.text };
    });
    return [root, ...rest];
    // trailKey captures the trail's content, navigate is a stable identity
    // and t changes only with the language. canAccessNamespace is included because it starts false while
    // GetNamespace is loading and flips once it resolves — a namespace crumb
    // trimmed on first render must re-link as soon as access is confirmed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [trailKey, navigate, canAccessNamespace, t]);

  useEffect(() => {
    if (!items) return;
    setBreadcrumbs(items);
    return () => clearBreadcrumbs();
  }, [items, setBreadcrumbs, clearBreadcrumbs]);
}
