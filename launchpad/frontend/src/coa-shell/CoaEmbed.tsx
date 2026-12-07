// One of COA's pages, shown INSIDE a page of the console (the Users page, "My
// access") instead of on an address of its own. It gets what the adapter layout gives a
// data page — the same contexts, the component library's styles under `.coa-root` — and
// none of the layout: no toolbar, no domain bar, no breadcrumbs (the console page has its
// own). This file imports the adapter layout, so it is reached through `embeds.tsx`, as a
// chunk of its own.
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { PageErrorBoundary } from "../coa/components/PageErrorBoundary";
import { CoaProviders, useCoaBodyClass } from "./CoaLayout";
import { useDataAccess } from "./data-access";

function EmbedFrame({ children, testId }: { children: ReactNode; testId: string }) {
  const { t } = useTranslation();
  const { access } = useDataAccess();
  // dialogs and dropdowns are rendered under <body>: the style scope has to find them
  useCoaBodyClass();
  if (access === "checking") return <div className="route-pending" role="status" data-testid={`${testId}-pending`} />;
  if (access === "unsupported")
    return (
      <p className="v2-muted" role="note" data-testid={`${testId}-unsupported`}>
        {t("v2.coa.notSupported")}
      </p>
    );
  // `none` (no grant anywhere) is left to the page: its own account shows an empty list,
  // the platform roles say whom they are for
  return (
    <div className="coa-root coa-embed" data-testid={testId}>
      <PageErrorBoundary>{children}</PageErrorBoundary>
    </div>
  );
}

export function CoaEmbed({ children, testId }: { children: ReactNode; testId: string }) {
  return (
    <CoaProviders>
      <EmbedFrame testId={testId}>{children}</EmbedFrame>
    </CoaProviders>
  );
}
