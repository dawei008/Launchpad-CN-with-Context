// Adapter layout of the data pages. It does what COA's web app does in its
// main.tsx and App.tsx, less what the Launchpad shell owns (the top bar, the side bar, sign-in,
// theme and language): the contexts the data pages read (runtime config, user, the two API
// clients, current namespace, split panel, drawers, breadcrumbs) and a Cloudscape AppLayout
// with its own navigation hidden, rendered inside the shell's content area.
import "@cloudscape-design/global-styles/index.css";
import "./coa-shell.css";

import AppLayout from "@cloudscape-design/components/app-layout-toolbar";
import SplitPanel from "@cloudscape-design/components/split-panel";
import { applyTheme } from "@cloudscape-design/components/theming";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";
import { Outlet, useLocation, useNavigate } from "react-router-dom";

import { useUser } from "../coa/auth";
import { ApiClientProvider } from "../coa/components/ApiClientProvider";
import { BreadcrumbProvider, useBreadcrumbs, type BreadcrumbItem } from "../coa/components/BreadcrumbProvider";
import { ControlPlaneClientProvider } from "../coa/components/ControlPlaneClientProvider";
import { NamespaceProvider, useCurrentNamespace } from "../coa/components/NamespaceProvider";
import { OwnGrantsProvider } from "../coa/components/OwnGrants";
import { PageErrorBoundary } from "../coa/components/PageErrorBoundary";
import { RuntimeContextProvider } from "../coa/components/RuntimeContext";
import { SplitPanelProvider, useSplitPanel } from "../coa/components/SplitPanelProvider";
import { ToolsPanelProvider, useToolsPanel } from "../coa/components/ToolsPanelProvider";
import { LocaleProvider } from "../coa/i18n/LocaleProvider";
import { isForbiddenError } from "../coa/utils/errors";
import { cloudscapeTheme } from "../theme/cloudscape-theme";
import { isNavItemActive, V2_NAV } from "../v2/nav";
import { CrumbSlotContext } from "../v2/shell-slots";
import { FilterSelect, SubTabs } from "../v2/ui";
import { CoaBreadcrumbs } from "./CoaBreadcrumbs";
import { CoaSession } from "./CoaSession";
import { isNotSupported, NAMESPACES_KEY, OWN_GRANTS_KEY, useDataAccess } from "./data-access";
import { DataPagesUnsupported, NoDataAccess } from "./DataAccess";

// The component library's look, on the console's design variables. Once, when this chunk
// loads: the override is a stylesheet of custom properties only Cloudscape components read,
// so it changes nothing on the console's own pages.
applyTheme({ theme: cloudscapeTheme });

/** A refusal is an answer, not a failure: asked once. Anything else three more times. */
export function retryUnlessRefused(failureCount: number, error: unknown): boolean {
  return !isForbiddenError(error) && !isNotSupported(error) && failureCount < 3;
}

function newQueryClient(): QueryClient {
  // Every read of the data pages: a 403 is the data service's decision, and asking three
  // more times (with a growing pause) only keeps the reader waiting some thirteen seconds
  // for the sentence that says so.
  const client = new QueryClient({ defaultOptions: { queries: { retry: retryUnlessRefused } } });
  // The two calls the layout reads a user's access from (data-access.ts), named here so
  // that a default set on a narrower key later cannot bring the retries back for them.
  for (const key of [NAMESPACES_KEY, OWN_GRANTS_KEY]) {
    client.setQueryDefaults(key, { retry: retryUnlessRefused });
  }
  return client;
}

/** One cache of fetched data per signed-in person: what one account loaded is never
 *  shown to the next one in the same tab. */
function DataQueries({ children }: { children: ReactNode }) {
  const person = useUser().user?.userid;
  // a new cache whenever the person changes
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const client = useMemo(() => newQueryClient(), [person]);
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

/** Data-domain switch plus the pages of the current domain. Built from the shell's own
 *  controls, labelled from the console's own catalogue and rendered outside `.coa-root`: in
 *  the console this bar belongs to the shell, not to COA. */
function DomainBar() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const { namespaces, namespaceId, setNamespace } = useCurrentNamespace();
  const base = `/namespaces/${namespaceId}`;
  const tabs = [
    { to: `${base}/sources`, label: t("v2.coa.tabSources") },
    { to: `${base}/ontology`, label: t("v2.coa.tabInduction") },
    { to: `${base}/ontology/graph`, label: t("v2.coa.tabExplorer") },
    { to: `${base}/metrics`, label: t("v2.coa.tabMetrics") },
    { to: "/playground", label: t("v2.nav.dataAsk") },
    // the questions answered for this domain; a record under it belongs to its own domain,
    // which the address names and the switch then shows (coa/components/NamespaceProvider)
    { to: "/query-history", label: t("v2.nav.dataQueryHistory") },
  ];
  // the longest address that is a prefix of this one: a proposal under /ontology belongs to
  // Induction, /ontology/graph to Explorer
  const active = [...tabs]
    .sort((a, b) => b.to.length - a.to.length)
    .find((tab) => pathname === tab.to || pathname.startsWith(`${tab.to}/`));
  return (
    <div className="coa-domain-bar" data-testid="coa-domain-bar">
      <FilterSelect
        label={t("v2.coa.domain")}
        value={namespaceId}
        options={namespaces.map((n) => ({ value: n.namespaceId ?? "", label: n.displayName ?? n.name ?? "" }))}
        onChange={setNamespace}
        testId="coa-domain-select"
      />
      <SubTabs
        value={active?.to ?? ""}
        tabs={tabs.map((tab) => ({ value: tab.to, label: tab.label }))}
        onChange={(to) => navigate(to)}
      />
    </div>
  );
}

/** While a COA page is mounted, <body> says so: Cloudscape renders modals and dropdowns
 *  under <body>, outside `.coa-root`, and the style scoping has to find them. */
export function useCoaBodyClass() {
  useEffect(() => {
    document.body.classList.add("coa-body");
    return () => document.body.classList.remove("coa-body");
  }, []);
}

/** Where a page is before it has said so itself, and for a page that never does (the MCP
 *  page): the sidebar's own words for it, group and entry. Both are text — a group of the
 *  sidebar has no page, and the entry is the page that is open. */
function sidebarTrail(pathname: string, t: (key: string) => string): BreadcrumbItem[] {
  for (const group of V2_NAV) {
    const entry = group.items.find((item) => isNavItemActive(item, pathname, ""));
    if (entry) return [{ text: t(group.labelKey) }, { text: t(entry.labelKey) }];
  }
  return [{ text: t("v2.nav.groupData") }];
}

function CoaFrame() {
  const { t } = useTranslation();
  const { state: splitPanel, closePanel } = useSplitPanel();
  const { state: tools, openDrawer, closeDrawer } = useToolsPanel();
  const { items: crumbs } = useBreadcrumbs();
  const [splitPosition, setSplitPosition] = useState<{ position: "side" | "bottom" }>({ position: "side" });
  // The pages of one data domain get the domain bar; the domain list and its create form do not.
  const { pathname } = useLocation();
  const trail = crumbs.length > 0 ? crumbs : sidebarTrail(pathname, t);
  const { namespaces } = useCurrentNamespace();
  const withBar = namespaces.length > 0 && pathname !== "/namespaces" && pathname !== "/namespaces/create";
  useCoaBodyClass();

  // The trail is drawn where every page of the console has its breadcrumbs: in the shell's
  // bar (`v2/shell-slots.ts`), whatever this layout shows below. Without a shell around it
  // (this layout alone, in a test) the trail stays in the toolbar AppLayout gives the page.
  const crumbSlot = useContext(CrumbSlotContext);
  const breadcrumbs = <CoaBreadcrumbs items={trail} label={t("v2.coa.breadcrumbs")} />;
  const inShellBar = crumbSlot ? createPortal(breadcrumbs, crumbSlot) : null;

  // A user without any grant on the data pages gets one notice in place of every page
  // (data-access.ts). The page about their own account is a console page ("My access").
  const { access, recheck } = useDataAccess();
  if (access === "checking")
    return (
      <>
        {inShellBar}
        <div className="route-pending" role="status" data-testid="coa-access-pending" />
      </>
    );
  if (access === "unsupported")
    return (
      <>
        {inShellBar}
        <DataPagesUnsupported />
      </>
    );
  if (access === "none")
    return (
      <>
        {inShellBar}
        <NoDataAccess onRecheck={recheck} />
      </>
    );

  return (
    <>
      {inShellBar}
      {/* What AppLayout measures as "the header above me": the shell's top bar plus, when
          shown, the domain bar. It sizes itself and pins its toolbar, drawers and split panel
          below this height. Invisible; coa-shell.css gives it the two heights. */}
      <div className={withBar ? "coa-header-measure with-bar" : "coa-header-measure"} aria-hidden="true" />
      {withBar && <DomainBar />}
      <div className="coa-root" data-testid="coa-root">
        <AppLayout
          headerSelector=".coa-header-measure"
          navigationHide
          toolsHide
          breadcrumbs={crumbSlot ? undefined : breadcrumbs}
          splitPanel={
            splitPanel.isOpen && splitPanel.content ? (
              <SplitPanel header={splitPanel.header}>{splitPanel.content}</SplitPanel>
            ) : undefined
          }
          splitPanelOpen={splitPanel.isOpen}
          onSplitPanelToggle={() => closePanel()}
          splitPanelPreferences={splitPosition}
          onSplitPanelPreferencesChange={({ detail }) => setSplitPosition(detail)}
          drawers={tools.drawers.map((d) => ({
            id: d.id,
            content: d.content,
            trigger: d.trigger,
            ariaLabels: d.ariaLabels,
          }))}
          activeDrawerId={tools.activeDrawerId}
          onDrawerChange={({ detail }) => (detail.activeDrawerId ? openDrawer(detail.activeDrawerId) : closeDrawer())}
          content={
            <PageErrorBoundary>
              <Outlet />
            </PageErrorBoundary>
          }
        />
      </div>
    </>
  );
}

/** The contexts a data page reads: the console's language, the person the session
 *  belongs to, runtime config, the two API clients, one cache per person, the person's own
 *  grants and the current data domain. Around the layout below, and around a data page
 *  that a console page shows inside itself (`CoaEmbed.tsx`). */
export function CoaProviders({ children }: { children: ReactNode }) {
  return (
    <LocaleProvider>
      {/* outermost: without a person to show them to, nothing below is even fetched */}
      <CoaSession>
        <RuntimeContextProvider>
          <ControlPlaneClientProvider>
            <ApiClientProvider>
              <DataQueries>
                {/* the person's own grants, once: what a page asks before it offers an action */}
                <OwnGrantsProvider>
                  <NamespaceProvider>
                    <SplitPanelProvider>
                      <ToolsPanelProvider>
                        <BreadcrumbProvider>{children}</BreadcrumbProvider>
                      </ToolsPanelProvider>
                    </SplitPanelProvider>
                  </NamespaceProvider>
                </OwnGrantsProvider>
              </DataQueries>
            </ApiClientProvider>
          </ControlPlaneClientProvider>
        </RuntimeContextProvider>
      </CoaSession>
    </LocaleProvider>
  );
}

export function CoaLayout() {
  return (
    <CoaProviders>
      <CoaFrame />
    </CoaProviders>
  );
}
