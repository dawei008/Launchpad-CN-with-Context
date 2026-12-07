import "./v2.css";
import "./v2-classic.css";

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link, Outlet, useLocation } from "react-router-dom";

import { useAuth } from "../auth/auth-context";
import { useDataEntitlement } from "../coa-shell/data-entitlement";
import { isCoaPath } from "../coa-shell/paths";
import { Icon } from "../components/Icon";
import { FeatureGate } from "../layout/FeatureGate";
import { PermissionGate } from "../layout/PermissionGate";
import { RouteChunk } from "../layout/RouteChunk";
import { hasFeature, useFeatures } from "../lib/capabilities";
import { useWorkspace } from "../workspace/workspace-context";
import { bundleSha, cleanSha, isNewVersion } from "./buildSha";
import { AccessChangedNotice } from "./AccessChangedNotice";
import { V2Brand } from "./Brand";
import { V2Lang } from "./Lang";
import { activeNavGroup, activeNavItem, isNavItemActive, navFor, type V2NavItem } from "./nav";
import { fmtTime } from "./format";
import { NewVersionBanner } from "./NewVersionBanner";
import { RestartingNotice } from "./RestartingNotice";
import { ModuleDemoProvider } from "./pages/videos/ModuleDemo";
import { useRegistryPendingCount } from "./registryPending";
import { CrumbSlotContext, DataEntitlementContext } from "./shell-slots";
import { TopMenu, type TopMenuItem } from "./TopMenu";
import { FilterSelect, V2ToastProvider } from "./ui";
import { useHealth } from "./useHealth";

/** Whether the reader folded the sidebar away (per browser). */
const SIDE_HIDDEN_KEY = "launchpad_v2_side_hidden";

function readSideHidden(): boolean {
  try {
    return localStorage.getItem(SIDE_HIDDEN_KEY) === "1";
  } catch {
    return false;
  }
}

/**
 * The console is laid out for an ordinary computer's browser window, 1280 px wide and up
 * (no phone or tablet layout). The narrow layout below
 * is kept working, not extended: at most 960 px wide the navigation is an overlay drawer
 * behind a menu button. Keep in step with `@media (max-width: 960px)` in v2.css.
 */
const NARROW_QUERY = "(max-width: 960px)";

/**
 * Below 960 px the navigation is an overlay drawer behind a menu button
 * instead of simply disappearing. False wherever `matchMedia` is missing, so the
 * desktop markup (and the e2e test ids that resolve against it) is the default.
 */
function useNarrow(): boolean {
  const supported = typeof window !== "undefined" && typeof window.matchMedia === "function";
  const [narrow, setNarrow] = useState(() => (supported ? window.matchMedia(NARROW_QUERY).matches : false));
  useEffect(() => {
    if (!supported) return;
    const query = window.matchMedia(NARROW_QUERY);
    const onChange = (event: MediaQueryListEvent) => setNarrow(event.matches);
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  }, [supported]);
  return narrow;
}

function WorkspaceSelect() {
  const { t } = useTranslation();
  const { workspaces, current, select } = useWorkspace();
  if (workspaces.length === 0) return null;
  return (
    <FilterSelect
      label={t("topbar.workspaceLabel")}
      title={t("topbar.workspaceTitle")}
      value={current?.id ?? ""}
      options={workspaces.map((ws) => ({ value: ws.id, label: `${ws.name} · ${ws.region}` }))}
      onChange={select}
      testId="v2-workspace-select"
    />
  );
}

/** One breadcrumb of a console page: a link when it leads somewhere, text when it is a
 *  centre (which has no page of its own) or the page that is open. */
interface Crumb {
  text: string;
  to?: string;
}

/**
 * Where a console page is: its centre, then the page. A centre is text; the page is text
 * while it is the one open, and a link back to it from one of its sub-pages (a detail, a
 * wizard), whose own name the shell does not know. `centres` are the centres the viewer has
 * in the top bar. A page under no entry (announcements) gets the way back to the workbench. The data pages publish their own, longer trail into
 * the same bar (`coa-shell/CoaLayout.tsx`).
 */
function shellTrail(pathname: string, search: string, t: (key: string) => string, centres: string[]): Crumb[] {
  const item = activeNavItem(pathname, search);
  const group = activeNavGroup(pathname, search);
  if (!item || !group) return [{ text: t("v2.nav.home"), to: "/v2" }];
  const atEntry = pathname.replace(/\/$/, "") === item.to && new URLSearchParams(search).get("view") === null;
  const page: Crumb = atEntry ? { text: t(item.labelKey) } : { text: t(item.labelKey), to: item.to };
  // a single page, or a page of a centre this viewer does not have (their own page, reached
  // from the user menu): the page alone
  if (group.kind === "page" || (group.kind === "center" && !centres.includes(group.key))) return [page];
  return [{ text: t(group.labelKey) }, page];
}

function ShellCrumbs({ trail, label }: { trail: Crumb[]; label: string }) {
  return (
    <nav className="v2-crumbs" aria-label={label} data-testid="v2-crumbs">
      <ol>
        {trail.map((crumb, index) => (
          <li key={`${index}:${crumb.text}`}>
            {index > 0 && <Icon name="angle-right" size={12} className="sep" />}
            {crumb.to !== undefined ? (
              <Link to={crumb.to} data-testid="v2-crumb-link">
                {crumb.text}
              </Link>
            ) : index === trail.length - 1 ? (
              <span className="cur" aria-current="page" data-testid="v2-crumb-current">
                {crumb.text}
              </span>
            ) : (
              <span data-testid="v2-crumb-text">{crumb.text}</span>
            )}
          </li>
        ))}
      </ol>
    </nav>
  );
}

/**
 * Chrome of the console.
 * The top bar switches between the workbench, chat and the centres; the sidebar
 * lists the pages of the centre that is open and is absent on the workbench and chat; a bar
 * under the top bar carries the breadcrumbs of every page. What a person finds there
 * follows their permissions (`nav.ts` `navFor`). It wraps the native V2 pages under /v2
 * and — with `classic` — the token-styled agent flows that have no native page yet (system
 * presets, Runtime import, a preset's configure flow).
 */
export function V2Shell({ classic = false }: { classic?: boolean }) {
  const { t } = useTranslation();
  const location = useLocation();
  const { isAdmin, can, authRequired, username, userId, logout } = useAuth();
  const { current } = useWorkspace();
  const { features } = useFeatures();
  const narrow = useNarrow();
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [sideHidden, setSideHidden] = useState(readSideHidden);
  const [crumbSlot, setCrumbSlot] = useState<HTMLElement | null>(null);
  const drawerWasOpen = useRef(false);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const sideRef = useRef<HTMLElement>(null);

  // Closing hands focus back to the button that opened the drawer (Escape, the
  // backdrop, a nav link — the link itself is hidden with the drawer).
  const closeDrawer = useCallback(() => {
    setDrawerOpen(false);
    toggleRef.current?.focus();
  }, []);
  useEffect(() => {
    drawerWasOpen.current = drawerOpen;
  }, [drawerOpen]);
  // A route change closes the drawer (the page the user picked is behind it).
  useEffect(() => {
    if (drawerWasOpen.current) closeDrawer();
  }, [location.pathname, location.search, closeDrawer]);
  // Growing past the breakpoint turns the drawer back into the fixed sidebar.
  useEffect(() => {
    if (!narrow) setDrawerOpen(false);
  }, [narrow]);
  // While open: focus moves into the drawer, Escape closes it.
  useEffect(() => {
    if (!drawerOpen) return;
    sideRef.current?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        closeDrawer();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [drawerOpen, closeDrawer]);

  // The token-styled pages read the palette from <body> (v2-classic.css), so
  // portaled UI (toasts, dialogs, row menus) follows the console's look too.
  useEffect(() => {
    document.body.classList.add("v2-body");
    return () => document.body.classList.remove("v2-body");
  }, []);

  const toggleSide = () => {
    setSideHidden((was) => {
      try {
        localStorage.setItem(SIDE_HIDDEN_KEY, was ? "0" : "1");
      } catch {
        // per-browser convenience only
      }
      return !was;
    });
  };

  const coaPage = isCoaPath(location.pathname);
  const displayName = authRequired ? (username ?? "—") : "operator";
  // the deployed build sha, read off /api/health (`./useHealth`)
  // so an operator — or a demo's `recorded_version`
  // check — can verify which commit this console runs without ssh. Hidden while unknown.
  const { health, status: healthStatus } = useHealth();
  const build = health?.build;
  // the label names THIS TAB's bundle — read off
  // /api/health it would claim the new build while an old tab still runs the old JS. The tooltip
  // adds the served console build (`dist_sha`) and the deployed commit; `stale` is the
  // banner's own verdict. A dev-server tab has no compiled sha and shows the deployed one.
  const tabSha = bundleSha();
  const servedSha = cleanSha(build?.dist_sha);
  const buildStale = isNewVersion(tabSha, servedSha);
  const buildLabel = tabSha ? tabSha.slice(0, 8) : build?.short ?? null;
  // the pending-approval count on the registry entry — administrators only,
  // re-read on every route change and after a registry action, hidden at 0
  const registryPending = useRegistryPendingCount(
    isAdmin && hasFeature(features, "registry"),
    `${current?.id ?? ""}|${location.pathname}|${location.search}`,
  );

  // What this deployment exposes and this viewer may open (nav.ts). The data centre is
  // listed for somebody COA says holds a grant there — and, whatever COA says, while a data
  // page is open, so the page that explains a refusal is never without its place.
  const entitlement = useDataEntitlement(authRequired ? userId : null);
  const nav = navFor({ isAdmin, can, dataAccess: entitlement === "open" || coaPage }, features);
  const openGroup = activeNavGroup(location.pathname, location.search, isCoaPath);
  // the centre whose pages are the sidebar: the open one, when this viewer has it as a centre
  const center = nav.top.find((group) => group.key === openGroup?.key && group.kind === "center");
  const isOpen = (item: V2NavItem) => isNavItemActive(item, location.pathname, location.search);

  const navLink = (item: V2NavItem) => {
    const active = isOpen(item);
    return (
      <Link
        key={item.to}
        to={item.to}
        className={active ? "v2-side-item active" : "v2-side-item"}
        aria-current={active ? "page" : undefined}
        data-testid={`v2-nav-${item.to}`}
      >
        {t(item.labelKey)}
        {item.badge === "registry_pending" && registryPending !== null && registryPending > 0 && (
          <span
            className="v2-side-badge"
            data-testid="v2-nav-badge-registry"
            title={t("v2.nav.registryPending", { count: registryPending })}
            aria-label={t("v2.nav.registryPending", { count: registryPending })}
          >
            {registryPending > 99 ? "99+" : registryPending}
          </span>
        )}
      </Link>
    );
  };

  const accountItems: TopMenuItem[] = [
    ...nav.account.map((item) => ({
      key: item.to,
      label: t(item.labelKey),
      to: item.to,
      current: isOpen(item),
      testId: `v2-account-${item.to}`,
    })),
    ...(authRequired
      ? [{
          key: "sign-out",
          label: (
            <>
              <Icon name="sign-out" size={14} />
              {t("auth.logout")}
            </>
          ),
          onSelect: () => void logout(),
          testId: "v2-sign-out",
        }]
      : []),
  ];
  const helpItems: TopMenuItem[] = nav.help.map((item) => ({
    key: item.to,
    label: t(item.labelKey),
    to: item.to,
    current: isOpen(item),
    testId: `v2-help-${item.to}`,
  }));

  const version = (
    <>
      {/* The product version: the repository's VERSION file, shared with the data
          pages' product, as /api/health reports it (backend app/core/version.py). */}
      {health?.version && (
        <span className="v2-build v2-muted" data-testid="v2-version">
          {`v${health.version}`}
        </span>
      )}
      {buildLabel && (
        <span
          className={buildStale ? "v2-build stale" : "v2-build v2-muted"}
          data-testid="v2-build-sha"
          data-sha={tabSha ?? build?.sha ?? undefined}
          data-server-sha={servedSha ?? undefined}
          data-stale={buildStale ? "true" : "false"}
          title={t("v2.build.title", {
            tab: tabSha ? tabSha.slice(0, 8) : "—",
            served: servedSha ? servedSha.slice(0, 8) : "—",
            sha: build?.sha ?? "—",
            builtAt: build?.built_at ? fmtTime(build.built_at) : "—",
          })}
        >
          {t("v2.build.label", { sha: buildLabel })}
          {buildStale && <span>{" · "}{t("v2.build.stale")}</span>}
        </span>
      )}
    </>
  );

  // Wide: the sidebar is the open centre's pages (absent on the workbench and chat, and
  // for a viewer without a centre). Narrow: the drawer holds the whole navigation.
  const sideShown = narrow ? true : Boolean(center) && !sideHidden;

  return (
    <div className="v2 v2-shell" data-testid="v2-shell">
      <V2ToastProvider>
        {/* per-module demo videos: one catalog load feeds every PageHeader button */}
        <ModuleDemoProvider>
          <header className="v2-top">
            {/* shown by v2.css at ≤960 px only; opens the navigation as a drawer */}
            <button
              type="button"
              ref={toggleRef}
              className="v2-nav-toggle"
              data-testid="v2-nav-toggle"
              aria-expanded={drawerOpen}
              aria-controls="v2-side"
              aria-label={t(drawerOpen ? "v2.nav.close" : "v2.nav.open")}
              title={t(drawerOpen ? "v2.nav.close" : "v2.nav.open")}
              onClick={() => (drawerOpen ? closeDrawer() : setDrawerOpen(true))}
            >
              {drawerOpen ? <Icon name="close" size={18} /> : <Icon name="menu" size={18} />}
            </button>
            <Link to="/v2" className="v2-brand" title={t("v2.brand")} data-testid="v2-brand">
              <V2Brand />
            </Link>
            {/* The entries of the console: single pages and centres, side by side. The bar is
                laid out for windows from 1280 px wide (the product's name gives way first). */}
            {!narrow && (
              <nav className="v2-centers" aria-label={t("v2.nav.label")} data-testid="v2-centers">
                  {nav.top.map((group) => {
                    const on = group.key === openGroup?.key;
                    return (
                      <Link
                        key={group.key}
                        to={group.items[0].to}
                        className={on ? "on" : undefined}
                        aria-current={on ? (group.kind === "page" ? "page" : "true") : undefined}
                        data-testid={`v2-center-${group.key}`}
                      >
                        {t(group.labelKey)}
                      </Link>
                    );
                  })}
                </nav>
            )}
            <div className="v2-top-right">
              {/* ≤960 px: the secondary actions live in the drawer, so nothing is clipped */}
              {!narrow && (
                <>
                  <WorkspaceSelect />
                  <Link
                    to="/v2/announcements"
                    className="v2-top-icon"
                    aria-label={t("v2.top.announcements")}
                    title={t("v2.top.announcements")}
                    data-testid="v2-top-announcements"
                  >
                    <Icon name="notification" size={16} />
                  </Link>
                  {helpItems.length > 0 && (
                    <TopMenu
                      className="v2-help"
                      testId="v2-help"
                      ariaLabel={t("v2.nav.help")}
                      label={<Icon name="help" size={16} />}
                      items={helpItems}
                    />
                  )}
                  <V2Lang />
                </>
              )}
              {!narrow && accountItems.length > 0 ? (
                <TopMenu
                  className="v2-user"
                  testId="v2-user-menu"
                  ariaLabel={t("v2.top.account", { name: displayName })}
                  header={displayName}
                  label={
                    <>
                      <Icon name="user" size={16} />
                      <span className="v2-user-name">{displayName}</span>
                      <Icon name="angle-down" size={14} />
                    </>
                  }
                  items={accountItems}
                />
              ) : (
                <div className="v2-user">
                  <Icon name="user" size={16} />
                  <span className="v2-user-name">{displayName}</span>
                </div>
              )}
            </div>
          </header>
          {/* The bar under the top bar: fold the sidebar away, where the page is, which
              build this is. The same on every page. */}
          <div className="v2-crumb-bar" data-testid="v2-crumb-bar">
            {!narrow && center && (
              <button
                type="button"
                className="v2-side-toggle"
                data-testid="v2-side-toggle"
                aria-expanded={!sideHidden}
                aria-controls="v2-side"
                aria-label={t(sideHidden ? "v2.nav.showSide" : "v2.nav.hideSide")}
                title={t(sideHidden ? "v2.nav.showSide" : "v2.nav.hideSide")}
                onClick={toggleSide}
              >
                <Icon name="sidebar" size={16} />
              </button>
            )}
            {/* a data page's layout renders its own trail into this element */}
            <div className="v2-crumb-slot" ref={setCrumbSlot}>
              {!coaPage && (
                <ShellCrumbs
                  trail={shellTrail(location.pathname, location.search, t, nav.top.map((group) => group.key))}
                  label={t("v2.coa.breadcrumbs")}
                />
              )}
            </div>
            {!narrow && <div className="v2-crumb-bar-end">{version}</div>}
          </div>
          <div className={sideShown ? "v2-layout" : "v2-layout no-side"}>
            {narrow && drawerOpen && (
              <div
                className="v2-drawer-backdrop"
                data-testid="v2-nav-backdrop"
                aria-hidden="true"
                onClick={closeDrawer}
              />
            )}
            {sideShown && (
              <aside
                id="v2-side"
                ref={sideRef}
                tabIndex={-1}
                className={narrow && drawerOpen ? "v2-side open" : "v2-side"}
                aria-label={narrow || !center ? t("v2.nav.label") : t(center.labelKey)}
              >
                {narrow ? (
                  <>
                    {/* the whole navigation: single pages first, then every centre with its pages */}
                    {nav.top.map((group) =>
                      group.kind === "page" ? (
                        <div key={group.key} className="v2-side-group flat">{group.items.map(navLink)}</div>
                      ) : (
                        <div key={group.key} className="v2-side-group">
                          <div className="v2-side-head">{t(group.labelKey)}</div>
                          {group.items.map(navLink)}
                        </div>
                      ),
                    )}
                    <div className="v2-side-group flat">
                      {nav.account.map(navLink)}
                      {nav.help.map(navLink)}
                      <Link to="/v2/announcements" className="v2-side-item" data-testid="v2-nav-/v2/announcements">
                        {t("v2.top.announcements")}
                      </Link>
                    </div>
                    <div className="v2-side-extras" data-testid="v2-side-extras">
                      <WorkspaceSelect />
                      <V2Lang />
                      {authRequired && (
                        <button
                          type="button"
                          className="v2-btn sm"
                          onClick={() => void logout()}
                          data-testid="v2-sign-out"
                        >
                          <Icon name="sign-out" size={13} />
                          {t("auth.logout")}
                        </button>
                      )}
                    </div>
                    <div className="v2-side-build">{version}</div>
                  </>
                ) : (
                  center && (
                    <>
                      <div className="v2-side-title" data-testid="v2-side-title">{t(center.labelKey)}</div>
                      {center.items.map(navLink)}
                    </>
                  )
                )}
              </aside>
            )}
            <div className={coaPage ? "v2-main v2-main-coa" : "v2-main"}>
              {/* this tab runs an older bundle than the one now served */}
              <NewVersionBanner bundleSha={tabSha} servedSha={build?.dist_sha} />
              {/* the backend is restarting (health fails) — non-blocking */}
              <RestartingNotice down={healthStatus === "down"} />
              {/* an administrator changed what this account may do while the page was open */}
              <AccessChangedNotice />
              {/* Workspace-bound pages refetch on selection; hub-global content
                  and admin drafts survive a workspace switch. */}
              <div
                className={classic ? "v2-main-inner view v2-classic" : "v2-main-inner"}
                key={
                  location.pathname === "/announcements" || location.pathname === "/v2/announcements" ||
                  location.pathname === "/videos" || location.pathname === "/v2/videos"
                    ? "hub-global-content"
                    : current?.id ?? "none"
                }
              >
                {/* The COA pages share one adapter layout (runtime config, API clients, the
                    current data domain): moving between them must not remount it. */}
                <RouteChunk key={coaPage ? "coa" : location.pathname}>
                  <FeatureGate>
                    <PermissionGate>
                      <CrumbSlotContext.Provider value={crumbSlot}>
                        <DataEntitlementContext.Provider value={entitlement}>
                          <Outlet />
                        </DataEntitlementContext.Provider>
                      </CrumbSlotContext.Provider>
                    </PermissionGate>
                  </FeatureGate>
                </RouteChunk>
              </div>
            </div>
          </div>
        </ModuleDemoProvider>
      </V2ToastProvider>
    </div>
  );
}
