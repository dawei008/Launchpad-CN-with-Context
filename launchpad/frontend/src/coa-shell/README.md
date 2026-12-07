# The data pages (COA's web app) and the layer that mounts them

`src/coa/` is COA's web app without its own shell: 24 pages (data domains, sources, ontology,
metrics, playground, query history, identity, system health, profile, MCP), their components,
hooks and tests. They use Cloudscape components and COA's own message catalogue; the
language they show it in is the console's (below).
`src/coa-shell/` is what stands between them and the console.

| File | What it does |
|---|---|
| `routes.tsx` | COA's route table (its own paths: `/namespaces/…`, `/playground`, `/mcp`, `/system-health`, `/query-history`), one chunk per page, rendered inside the console shell. COA's two pages about people have no route: see `embeds.tsx`. |
| `embeds.tsx`, `CoaEmbed.tsx` | COA's Identity page (platform roles and their holders) and Profile page (the caller's own roles), shown INSIDE console pages — the Users page and "My access" — with the contexts of the adapter layout and none of its layout. What they ask and decide is unchanged; COA's addresses for them (`/identity`, `/profile`) redirect (`App.tsx`). |
| `CoaLayout.tsx` | The contexts the pages read (runtime configuration, user, the two API clients, current data domain, split panel, drawers, breadcrumbs) around a Cloudscape `AppLayout` with its own navigation hidden; the data-domain bar, built from the console's own controls. |
| `CoaSession.tsx` | Who the pages are shown to: the person the console's session belongs to (below). |
| `no-browser-token.test.ts` | Reads the sources: nothing obtains, keeps or sends a token; every session-authorized request leaves through one function. |
| `data-access.ts`, `DataAccess.tsx` | What a console user without any grant on the data pages sees (below). |
| `data-entitlement.ts` | The same question asked by the shell before any data page is open: whether to list the data semantics centre in the top bar. Also, asked by "My access" for somebody the data service lists data for: whether the person holds one of the two cross-data-domain platform roles of the data service (`platform-admin`, `platform-viewer`), which is what offers them the list of platform roles there. The third platform role, `namespace-creator`, does not: its holder creates data domains and sees their own. |
| `data-overview.ts` | What the workbench shows of the data semantics centre: the first page of the data-domain list, one request through the same seam with a time limit. Called only for somebody the shell found entitled (`v2/shell-slots.ts` `DataEntitlementContext` is `open`). |
| `paths.ts` | Which addresses are data pages (`V2Shell` keeps one mount point across them and gives them the whole content area). |
| `coa-shell.css` | Layout seams: the pages' own stacking context, the domain bar, the element `AppLayout` measures as "the header above me". |
| `../../coa.vite.ts` | The import aliases the data pages' sources use; a build plugin that confines the reset in Cloudscape's global stylesheet (a full normalize.css) to the data pages. |

## Sign-in: the console's session, and no token in the browser

The data pages sign in nowhere. Their
requests go to the console's own address and carry the console's session cookie and nothing
else; before the console's host forwards one to COA it asks the console's back end, which
checks the session (signed in, approved, not disabled, not expired — on every request) and
names a short-lived token of exactly that person, which the host puts on the forwarded
request. The browser never sees a token COA accepts: there is none in memory, in storage,
in a request or in an answer.

- **One seam**: `coa/auth/session.ts`. `dataFetch` is the only function that sends a
  session-authorized request — to this origin only, with `X-Launchpad-Data: 1` (what tells
  the console's own request from one another site makes with the user's cookie), never with
  an `Authorization` header. The hand-written API client, the generated control-plane client
  (its whole transport, `components/ControlPlaneClientProvider/session-request-handler.ts`),
  question answering and downloads all go through it.
- **Who the user is** comes from the console (`useAuth`), not from a token: `CoaSession`
  hands the pages the console account. The built-in administrator has no account at the
  identity provider, so COA has nobody to answer for: the pages show a notice instead and
  request nothing.
- **A session that ended** (signed out elsewhere, disabled, expired) or has to be renewed by
  signing in again is answered `401` by the console's host; `dataFetch` then raises the
  event the console's own API client raises, and the console shows its sign-in page.
- **A 401 of COA's entry** means the entry did not accept the token the console's host
  put on the request (the host keeps it for some minutes; the identity provider can end it
  meanwhile). `dataFetch` sends the same request once more with `X-Launchpad-Data: retry`,
  for which the back end trades a new token. A second 401 is answered by `dataFetch` itself
  with `data_pages.sign_in_again` and a sentence in both languages ("sign out and sign in
  again"); the sign-in page is not shown for it, the console's own session is good. The
  workbench says the same on its data card and in the service-status row.
- **Downloads**: COA's API names a file as `/files/<ticket>`; it is redeemed at
  `/api/coa/files/<ticket>`.

## A console user without any grant

Every console user can sign in to COA's API, but signing in is not a grant: the API refuses
its platform-scope listings (data domains, the platform role catalogue, system health) with
403 to a caller who holds no role on any data domain and no platform role, and answers one
call for everyone, the caller's own grants (`coa/packages/control-plane/docs/authz-access-matrix.md`,
"Signing in is not an authorization").

- **The pages.** `useDataAccess` (`data-access.ts`) reads the data-domain list the layout
  loads anyway; when it is refused it asks for the caller's own grants. Refused **and** an
  empty list of grants: `CoaFrame` renders `NoDataAccess` in place of every data page (a
  notice with the account to be granted and a "check again" button, not an error panel) and
  the page is never mounted. `/profile`, the user's own account, stays reachable. A 403
  alone is not taken as "no grant" (an expired token or a failing authorizer answers 403
  too): in every other case the page is mounted and reports its own errors. The refused
  list is not retried; it is asked again on "check again", when the window regains focus,
  and once by itself when the user turns out to hold grants.
- **The menu.** The data semantics centre (数据语义中心) is not listed in the top bar for
  somebody who holds no grant. The shell asks when it mounts (`data-entitlement.ts`), by the
  rule above and with the same two calls, as plain requests through the console's host —
  the session cookie is all they need, so nothing of the data pages' code is loaded for it.
  Only a definite answer hides the centre: the list refused and the person's own grants an
  empty list, or the host saying the data pages are never served for this account (the
  built-in administrator, an identity provider that cannot issue the token). An error, a
  timeout or no data pages deployed leaves it listed, and the page says what is wrong. While
  a data page is open its centre is always shown, so the notice above is never without its
  place.

## Language

The console has one language preference, `src/lib/language.ts`: one `localStorage` key
(`console.language`), Simplified Chinese when nothing is stored (the browser's language is
not consulted), and one switch, in the shell's top bar (`v2/Lang.tsx`). The console's i18next
instance follows it (`src/i18n.ts`). The data pages follow it through
`coa/i18n/LocaleProvider.tsx`, which holds no state and offers no setter: the pages' own
catalogue and Cloudscape's component strings change in the same update as the shell.
`language.test.tsx` here checks both sides together; `src/locales/catalogue.test.ts` holds the
two products to one vocabulary (`src/locales/GLOSSARY.zh-CN.md`).

## Query history

Always there: a sidebar entry, a tab of the data-domain bar, and the Playground's Rationale
panel links every answer to its stored record. Nothing in the console switches it (the
deployment switch that is left is COA's own, on the serve side; a deployment that has it
off answers the pages `QueryTraceHistoryDisabled`, which they show as a sentence).

The list (`/query-history`) is the current data domain's, and choosing another one in the
bar stays on the list. A record's address (`/query-history/:namespaceId/:requestId`) names
the data domain the record belongs to: that one is current while the record is open — the
bar shows it and its tabs lead to its pages — and the list reached from the record is that
domain's (`coa/components/NamespaceProvider` `namespaceIdFromPath`). Browser walk:
`tests/e2e/oidc-local/run.py queryhistory`.

## What the deployment has to provide

None of this is in `launchpad/frontend`; without it the data pages do not work. Items 1
and 2 are the host's (`infra/ec2/data-pages.sh`, `infra/ec2/nginx-site.sh`, the stack
parameter `CoaEntryOrigin`; `docs/cn/interfaces/deploy.md` §11.0); item 3 is the identity
stack's.

1. **At the console's address, `/runtime-config.json`**: `region`; as PATHS on the console's
   address `apiEndpoint` (`/api/coa/data`), `agentCoreEndpoint`
   (`/api/coa/agentcore/serve/`) and `entryCaCertificateUrl` — an absolute address in one of
   these is dropped, never requested; and, only shown on the MCP page for people who set up
   an MCP client of their own, `mcpEndpoint` (the address of COA's entry itself),
   `authority` and `clientId`. **These seven keys are all there is.** The file COA's entry
   serves for itself has more; a page that reads one of
   those here gets `undefined` and quietly takes its "off" branch, which hides what the key
   switches. So the keys a page may read are the fields of
   `RuntimeContext` (`coa/components/RuntimeContext`), read through that type only, and
   `backend/tests/consistency/test_surface_consistency.py` (section e) holds them to what
   `infra/ec2/data-pages.sh` writes and to COA's own list: three fields are declared and not
   written, each with what a page then does (`mcpRuntimeArn`, `version`,
   `graphSourcesEnabled` — graph sources are a deployment switch of COA this environment
   does not turn on, absent means off on both sides); `queryTraceHistoryEnabled`,
   `serveRuntimeArn` and `stage` are retired and may not be named by a page.
2. **At the console's address, forwarded to COA's entry** after the back end's
   `GET /api/coa/authorize` allowed it: `/api/coa/data/`, `/api/coa/agentcore/serve/`,
   `/api/coa/files/`; and, without a session, the public files under `/questions/` and
   `/downloads/`.
3. **At the identity provider, on `launchpad-web`**: the optional client scope
   `coa-console`, which adds the audience COA's entry accepts a console user's token for.
   The id of a client that holds a token in the browser (`coa-web`) is retired there: no client may take it.

`tests/e2e/oidc-local/` sets all of it up on one machine against a real Keycloak and checks
it in a real browser (the `datapages` group).

