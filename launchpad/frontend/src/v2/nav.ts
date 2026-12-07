import type { AgentPermission } from "../lib/api";
import { type Feature, hasFeature } from "../lib/capabilities";

/**
 * One page of the console's navigation. Every entry is a native V2 page under /v2
 * (`v2: true`) or a data page on its own address; `also` lists the token-styled agent flows
 * that still live on their original routes (`/agents/new`, `/agents/:id/edit`). Entries carry no icon: the navigation is text.
 */
export interface V2NavItem {
  to: string;
  labelKey: string;
  v2?: boolean;
  /** only rendered for administrators */
  admin?: boolean;
  /** Only rendered for an administrator or a member holding AT LEAST ONE of these
   *  (omitted = every member, a business user included). They are the permissions the
   *  page's own API asks for on its writes (backend `core/route_policy.py`), so a member
   *  never sees an entry whose page would refuse what it is for; `agents.deploy` also stands
   *  for "builds agents" on pages a builder reads (a member without
   *  it is a business user). `tests/consistency/test_surface_consistency.py` holds the two
   *  tables together. */
  permissions?: AgentPermission[];
  /** only rendered when this deployment exposes the feature (omitted = always) */
  feature?: Feature;
  /** exact-match active state (the /v2 index) */
  end?: boolean;
  /** other path prefixes that belong to this entry (e.g. the agent flows that
   *  still render on their original routes next to the native list) */
  also?: string[];
  /** a count pill after the label: `registry_pending` = the workspace's PENDING_APPROVAL
   *  registry records, administrators only and hidden at 0 */
  badge?: "registry_pending";
  /** A page about the viewer's own account (their authorizations, their access keys). When
   *  it is all a viewer may open in its centre, the centre is not shown to them and the
   *  page is reached from the user menu instead (`navFor`). */
  personal?: boolean;
}

/**
 * Where a group stands in the shell:
 * - `page`: one page, a top-bar entry of its own, no sidebar (the workbench, chat);
 * - `center`: a top-bar entry whose pages are the sidebar while one of them is open;
 * - `help`: pages reached from the top bar's Help menu.
 */
export type V2NavKind = "page" | "center" | "help";

export interface V2NavGroup {
  key: string;
  kind: V2NavKind;
  labelKey: string;
  items: V2NavItem[];
}

/** The evaluation pages: running evaluations is `eval.run`; a builder reads the results of
 *  its agents there and accepts a recommendation as a new version (`agents.deploy`). */
const EVALUATES: AgentPermission[] = ["eval.run", "agents.deploy"];

export const V2_NAV: V2NavGroup[] = [
  {
    key: "home",
    kind: "page",
    labelKey: "v2.nav.home",
    items: [{ to: "/v2", labelKey: "v2.nav.home", v2: true, end: true }],
  },
  {
    key: "chat",
    kind: "page",
    labelKey: "nav.chat",
    items: [{ to: "/v2/chat", labelKey: "nav.chat", v2: true, feature: "chat" }],
  },
  // Agent centre: an agent and everything one is built from, guarded by and watched with.
  {
    key: "agents",
    kind: "center",
    labelKey: "v2.nav.centerAgents",
    items: [
      {
        to: "/v2/agents",
        labelKey: "nav.createAgent",
        v2: true,
        feature: "agents",
        permissions: ["agents.deploy", "agents.delete"],
        also: ["/agents"],
      },
      {
        to: "/v2/knowledge-bases",
        labelKey: "nav.knowledgeBases",
        v2: true,
        feature: "knowledge_bases",
        permissions: ["agents.deploy"],
      },
      // a builder reads what its agents remembered; managing the memory resources is its own key
      {
        to: "/v2/memory",
        labelKey: "nav.memory",
        v2: true,
        feature: "memory",
        permissions: ["memory.manage", "agents.deploy"],
      },
      // gateways and their targets are `identity.manage`; the tool catalogue and its demos
      // (code interpreter, browser) are a builder's
      {
        to: "/v2/governance",
        labelKey: "nav.gateway",
        v2: true,
        feature: "gateway",
        permissions: ["identity.manage", "agents.deploy"],
        also: ["/governance"],
      },
      // which principal may call which tool, decided at the gateway: policy engines, their
      // policies, the simulator, decisions and the gateway attachments. Next to the gateways
      // it guards
      { to: "/v2/policy", labelKey: "nav.policy", v2: true, feature: "policy", permissions: ["policy.manage"] },
      // `identity.grant` is the one key a business user holds: the page then shows only the
      // member's own authorizations (pages/Connections.tsx)
      {
        to: "/v2/connections",
        labelKey: "nav.identity",
        v2: true,
        feature: "identity",
        permissions: ["identity.manage", "identity.grant"],
        personal: true,
      },
      {
        to: "/v2/registry",
        labelKey: "nav.registry",
        v2: true,
        feature: "registry",
        permissions: ["agents.deploy"],
        badge: "registry_pending",
      },
      {
        to: "/v2/observability",
        labelKey: "nav.observability",
        v2: true,
        feature: "observability",
        permissions: ["agents.deploy", "eval.run"],
      },
    ],
  },
  // Data centre: COA's data-semantics pages, on COA's own paths. The pages
  // of one data domain (sources, ontology, metrics) are reached from the domain bar on top
  // of them. The entries carry no console permission: COA's own grants decide. Whether the
  // centre is listed at all follows those grants too (`NavViewer.dataAccess`).
  {
    key: "data",
    kind: "center",
    labelKey: "v2.nav.groupData",
    items: [
      { to: "/namespaces", labelKey: "v2.nav.dataDomains" },
      { to: "/playground", labelKey: "v2.nav.dataAsk" },
      // every question answered for a data domain, step by step (Tier 1–3). Always there:
      // no deployment switch and no runtime-config key stands in front of it. COA's API
      // decides what a person reads — everything in a domain they maintain, their own
      // questions elsewhere — so the entry, like its neighbours, is not filtered here
      { to: "/query-history", labelKey: "v2.nav.dataQueryHistory" },
      { to: "/mcp", labelKey: "v2.nav.dataMcp" },
      // Who may reach which data domain is not here: a person's roles in the data service
      // are on the Users page of the configuration centre (administrators) and under "My
      // access" (everybody): users and roles are one place in
      // the console, whatever keeps them underneath. COA's addresses, /profile and
      // /identity, lead there (App.tsx).
    ],
  },
  // Evaluation centre. Its second entry is the "generate an evaluation plan" wizard.
  {
    key: "eval",
    kind: "center",
    labelKey: "v2.nav.centerEval",
    items: [
      { to: "/v2/eval/insights", labelKey: "v2.nav.insights", v2: true, feature: "evaluation", permissions: EVALUATES },
      // the "generate an evaluation plan" wizard: every route of it asks for `eval.run`
      { to: "/v2/eval/plan", labelKey: "v2.nav.evalPlan", v2: true, feature: "evaluation", permissions: ["eval.run"] },
      { to: "/v2/eval/data", labelKey: "v2.nav.dataCenter", v2: true, feature: "evaluation", permissions: EVALUATES },
      { to: "/v2/eval/evaluators", labelKey: "v2.nav.evaluators", v2: true, feature: "evaluation", permissions: EVALUATES },
      { to: "/v2/eval/tasks", labelKey: "v2.nav.tasks", v2: true, feature: "evaluation", permissions: EVALUATES },
      { to: "/v2/eval/online", labelKey: "v2.nav.online", v2: true, feature: "evaluation", permissions: EVALUATES },
      { to: "/v2/eval/experiments", labelKey: "v2.nav.experiments", v2: true, feature: "optimization", permissions: ["agents.deploy"] },
    ],
  },
  // Configuration centre: what an administrator, or the holder of one management
  // permission, sets up once for everyone.
  {
    key: "config",
    kind: "center",
    labelKey: "v2.nav.centerConfig",
    items: [
      // The model registry always exists (no feature flag). Providers are
      // owner-bound — every member registers their own — so the entry carries no `admin`
      // flag; the page itself hides the admin tabs (roles, workspaces, changes) from members.
      // Registering a provider and its key is `identity.manage`, and so is
      // the entry.
      { to: "/v2/settings/model-providers", labelKey: "nav.modelProviders", v2: true, permissions: ["identity.manage"] },
      { to: "/v2/users", labelKey: "nav.users", v2: true, admin: true, feature: "users" },
      {
        to: "/v2/workspaces",
        labelKey: "nav.workspaces",
        v2: true,
        admin: true,
        feature: "workspaces",
      },
      // A person's access credentials for the public /v1 API (calling an agent from a
      // program as oneself): every member, a business user included — the page's writes are
      // the member's own (`route_policy.BUSINESS_USER_WRITES`). No feature flag: /v1 always
      // exists. About the viewer's own account, so for somebody who may open nothing else
      // here it sits in the user menu (`navFor`).
      { to: "/v2/api-access", labelKey: "nav.apiAccess", v2: true, personal: true },
      // What the viewer may do: in the console (role, permissions, validity) and in the
      // data service (their roles, the data domains they reach). Every member's, a business
      // user included — the page reads the viewer's own account and their own grants, and
      // writes nothing. Like the access credentials above it sits in the user menu for
      // somebody who may open nothing else here.
      { to: "/v2/my-access", labelKey: "nav.myAccess", v2: true, personal: true },
    ],
  },
  // Help (top bar): the hub-global tutorial video library; administrators manage the
  // directory on its 「管理」 tab (`?view=manage`).
  {
    key: "help",
    kind: "help",
    labelKey: "v2.nav.help",
    items: [
      { to: "/v2/videos", labelKey: "nav.videos", v2: true, feature: "videos", also: ["/videos"] },
    ],
  },
];

/**
 * Places kept for pages that do not exist yet. An entry here is listed NOWHERE: a link
 * whose page is not built would be a dead link. When the page and its route exist, move
 * the entry into the group's `items` in `V2_NAV`, right after `after`, and delete it here
 * (`nav.test.ts` holds the position).
 * Empty today.
 */
export const RESERVED_ENTRIES: { group: string; after: string; path: string; label: string }[] = [];

export function isNavItemActive(item: V2NavItem, pathname: string, search: string): boolean {
  const [path, query] = item.to.split("?");
  if (query) {
    // an entry for a `?view=` sub-page is active only on that sub-page
    const want = new URLSearchParams(query);
    const have = new URLSearchParams(search);
    if (pathname !== path) return false;
    return [...want].every(([k, v]) => have.get(k) === v);
  }
  if (item.end) return pathname === path || pathname === `${path}/`;
  return [path, ...(item.also ?? [])].some(
    (prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`),
  );
}

/** The navigation entry (module) a location belongs to, including its sub-pages. */
export function activeNavItem(pathname: string, search: string): V2NavItem | undefined {
  for (const group of V2_NAV) {
    const item = group.items.find((entry) => isNavItemActive(entry, pathname, search));
    if (item) return item;
  }
  return undefined;
}

/** The group (a top-bar page, a centre, Help) a location belongs to: the one holding its
 *  entry. `isDataPage` says whether an address under no entry is a data page (its account
 *  and health pages): those belong to the data centre. */
export function activeNavGroup(
  pathname: string,
  search: string,
  isDataPage: (pathname: string) => boolean = () => false,
): V2NavGroup | undefined {
  const group = V2_NAV.find((candidate) => candidate.items.some((entry) => isNavItemActive(entry, pathname, search)));
  if (group) return group;
  return isDataPage(pathname) ? V2_NAV.find((candidate) => candidate.key === "data") : undefined;
}

/** Who is looking at the console: `useAuth()` has the first two. `dataAccess` is what COA
 *  says about the person (`coa-shell/data-entitlement.ts`): `false` = holds no grant on any
 *  data domain, so the data centre is not listed; omitted or `true` = listed. */
export interface NavViewer {
  isAdmin: boolean;
  can: (permission: AgentPermission) => boolean;
  dataAccess?: boolean;
}

/** Why an entry is or is not open to a viewer: `admin` = administrators only,
 *  `permission` = the viewer holds none of the entry's permissions. */
export type NavAccess = "ok" | "admin" | "permission";

/** The one rule for both the navigation (what is listed) and the route gate (what opens). */
export function navAccess(item: V2NavItem, viewer: NavViewer): NavAccess {
  if (viewer.isAdmin) return "ok";
  if (item.admin) return "admin";
  if (item.permissions && !item.permissions.some((permission) => viewer.can(permission))) return "permission";
  return "ok";
}

/** The navigation for a viewer: entries of modules this deployment exposes that the viewer
 *  may open, and only the groups that still hold one. The data centre is dropped for a
 *  viewer COA says holds no grant (the pages themselves still answer a typed address). */
export function visibleNav(viewer: NavViewer, features: Set<Feature> | null, groups: V2NavGroup[] = V2_NAV): V2NavGroup[] {
  return groups.filter((group) => !(group.key === "data" && viewer.dataAccess === false))
    .map((group) => ({
      ...group,
      items: group.items.filter(
        (item) => (!item.feature || hasFeature(features, item.feature)) && navAccess(item, viewer) === "ok",
      ),
    }))
    .filter((group) => group.items.length > 0);
}

/** What the shell draws for a viewer. */
export interface ShellNav {
  /** the top bar's entries, in order: single pages and centres */
  top: V2NavGroup[];
  /** the user menu: pages about the viewer's own account whose centre is not shown */
  account: V2NavItem[];
  /** the Help menu */
  help: V2NavItem[];
}

/**
 * The shell's navigation for a viewer (`visibleNav`, laid out). A centre in which the
 * viewer may open nothing but pages about their own account is not a centre for them: its
 * entry leaves the top bar and those pages go to the user menu. A business user therefore
 * has the workbench and chat in the top bar, no sidebar, and their authorizations under
 * their name.
 */
export function navFor(viewer: NavViewer, features: Set<Feature> | null, all: V2NavGroup[] = V2_NAV): ShellNav {
  const groups = visibleNav(viewer, features, all);
  const top: V2NavGroup[] = [];
  const account: V2NavItem[] = [];
  for (const group of groups) {
    if (group.kind === "help") continue;
    if (group.kind === "center" && group.items.every((item) => item.personal)) account.push(...group.items);
    else top.push(group);
  }
  return { top, account, help: groups.filter((group) => group.kind === "help").flatMap((group) => group.items) };
}

/** Whether a viewer may open an address of the console: the entry it belongs to decides;
 *  an address under no entry (a page reached from another page) is open. */
export function canOpen(to: string, viewer: NavViewer): boolean {
  const [pathname, search = ""] = to.split("?");
  const item = activeNavItem(pathname, search ? `?${search}` : "");
  return !item || navAccess(item, viewer) === "ok";
}
