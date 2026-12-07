# AuthNZ Role Access Matrix

## Role Hierarchy

| Scope | Role | Description |
|-------|------|-------------|
| Global | `platform-admin` | Full access to all actions on all resources |
| Global | `platform-viewer` | Read-only access across all namespaces |
| Global | `namespace-creator` | Creates namespaces and becomes the owner of each one created; **no access to any namespace by itself** — see [The namespace creator](#the-namespace-creator) |
| Namespace | `namespace-owner` | Full access within their namespace |
| Namespace | `namespace-maintainer` | Full access within their namespace (same as owner) |
| Namespace | `data-steward` | Manage data assets + read/query within their namespace |
| Namespace | `data-analyst` | Read/query only within their namespace; **schema-blind** — denied `viewSource`/`viewOntology`, so it cannot read raw source table/column or ontology class/property names |
| Namespace | `ontology-analyst` | Everything `data-analyst` may do, plus `viewOntology`: ontology classes and properties, generated SPARQL, graph entities and relationships. Read-only like the analyst; still denied `viewSource` (source tables/columns, generated SQL). For people who ask questions and need to see how the data is modelled |
| Namespace | `mcp-service-reader` | A read-only role for people (`docs/cn/interfaces/mcp-service-identity.md` §1a): `viewNamespace`, `viewOntology`, `query`, `searchDocuments`, `traverseGraph`. Seeded only where a service identity is configured; not in the matrix below |
| — | (any principal holding at least one of the roles above) | The platform-scope listings: its namespaces, the platform role catalogue, system health |
| — | (any authenticated principal, with or without a role) | Its own grants, and nothing else |

A namespace gets its roles when it is created (the templates are copied under `NS#<namespace>`).
A namespace can be without a copy of `ontology-analyst`. The role listing and grant creation then read
the role from the template (`roles/late_templates.py`); nothing is
written, and no other role is treated this way.

## API → Cedar Action Mapping

This table reflects every operation registered on the **`ControlPlaneService`**
Smithy service — the only API behind the Lambda authorizer
(`packages/control-plane/.../authorization/handler.py`). `/health` is
unauthenticated (`@optionalAuth`) and is not listed. Any route not listed here
falls through to `denyAll` (fail-closed) — a dedicated test
(`test_no_secured_smithy_operation_is_left_unmapped`) parses the tracked
Smithy sources and fails if a new `@http` operation ships without an entry
here, so this table cannot silently drift out of sync with the service again.

### Namespace, roles & grants

| API Endpoint | Method | Cedar Action | Resource Type |
|---|---|---|---|
| `/namespaces` | GET | `list` | Namespace |
| `/namespaces` | POST | `createNamespace` | Namespace |
| `/namespaces/{namespaceId}` | GET | `viewNamespace` | Namespace |
| `/namespaces/{namespaceId}` | PUT | `manageNamespace` | Namespace |
| `/namespaces/{namespaceId}` | DELETE | `deleteNamespace` | Namespace |
| `/namespaces/{namespaceId}/status` | PATCH | `setNamespaceStatus` | Namespace |
| `/namespaces/{namespaceId}/agent-access` | GET | `viewNamespace` | Namespace |
| `/namespaces/{namespaceId}/agent-access` | PUT | `manageAgentAccess` | Namespace |
| `/namespaces/{namespaceId}/agent-access` | DELETE | `manageAgentAccess` | Namespace |
| `/roles` | GET | `list` | Namespace |
| `/namespaces/{namespaceId}/roles` | GET | `viewNamespace` | Namespace |
| `/namespaces/{namespaceId}/roles/{roleId}` | GET | `viewNamespace` | Namespace |
| `/namespaces/{namespaceId}/grants` | GET | `viewNamespace` | Namespace |
| `/namespaces/{namespaceId}/grants` | POST | `grantPermissions` | Namespace |
| `/namespaces/{namespaceId}/grants/{grantId}` | DELETE | `grantPermissions` | Namespace |
| `/principals/{principalId}/grants` | GET | `viewOwnGrants` | Namespace |
| `/grants` | GET | `viewNamespace` | Namespace |
| `/grants` | POST | `grantPermissions` | Namespace |
| `/grants/{grantId}` | DELETE | `grantPermissions` | Namespace |

### Unified sources (database + document)

| API Endpoint | Method | Cedar Action | Resource Type |
|---|---|---|---|
| `/namespaces/{namespaceId}/sources` | GET | `viewSource` | Source |
| `/namespaces/{namespaceId}/sources` | POST | `manageSource` | Source |
| `/namespaces/{namespaceId}/sources/upload-urls` | POST | `manageSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}` | GET | `viewSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}` | DELETE | `manageSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}/rescan` | POST | `manageSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}/metadata` | PUT | `manageSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}/tables` | GET | `viewSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}` | GET | `viewSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}/scan` | GET | `viewSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}/scan/{jobId}` | GET | `viewSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}/approve` | POST | `manageSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}/reject` | POST | `manageSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/review` | PUT | `manageSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/metadata` | PATCH | `manageSource` | Source |
| `…/tables/{tableId}/columns/{columnName}/review` | PUT | `manageSource` | Source |
| `…/tables/{tableId}/columns/{columnName}/metadata` | PATCH | `manageSource` | Source |
| `/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keys` | PATCH | `manageSource` | Source |

### Metric service

| API Endpoint | Method | Cedar Action | Resource Type |
|---|---|---|---|
| `/namespaces/{namespaceId}/metrics` | GET | `readMetric` | Metric |
| `/namespaces/{namespaceId}/metrics` | POST | `manageMetric` | Metric |
| `/namespaces/{namespaceId}/metrics/{name}` | GET | `readMetric` | Metric |
| `/namespaces/{namespaceId}/metrics/{name}` | PUT | `manageMetric` | Metric |
| `/namespaces/{namespaceId}/metrics/{name}` | DELETE | `manageMetric` | Metric |
| `/namespaces/{namespaceId}/bulk-delete-metrics` | POST | `manageMetric` | Metric |
| `/namespaces/{namespaceId}/import-osi` | POST | `manageMetric` | Metric |
| `/namespaces/{namespaceId}/import-osi/upload-url` | POST | `manageMetric` | Metric |
| `/namespaces/{namespaceId}/import-jobs/{jobId}` | GET | `viewSource` | Metric |
| `/namespaces/{namespaceId}/export-osi` | GET | `viewSource` | Metric |

### Ontology induction, graph & catalog

| API Endpoint | Method | Cedar Action | Resource Type |
|---|---|---|---|
| `/namespaces/{namespaceId}/induce` | POST | `manageOntology` | Ontology |
| `/namespaces/{namespaceId}/induce/jobs/{jobId}` | GET | `viewOntology` | Ontology |
| `/namespaces/{namespaceId}/induce/datasources/induced` | GET | `viewOntology` | Ontology |
| `/namespaces/{namespaceId}/proposals` | GET | `viewOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/proposals/{proposalId}` | GET | `viewOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/proposals/{proposalId}/accept` | POST | `manageOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/proposals/{proposalId}/cancel` | POST | `manageOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/proposals/{proposalId}/validate` | POST | `manageOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/proposals/{proposalId}/validate/jobs/{jobId}` | GET | `viewOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints` | POST | `manageOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/proposals/{proposalId}/infer-constraints/jobs/{jobId}` | GET | `viewOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/proposals/{proposalId}/compile-constraints` | POST | `manageOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/proposals/{proposalId}/upload-url` | POST | `manageOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/proposals/update` | POST | `manageOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/proposals/reject` | POST | `manageOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/ontologies` | GET | `viewOntology` | Ontology |
| `/namespaces/{namespaceId}/ontologies` | DELETE | `manageOntology` | Ontology |
| `/namespaces/{namespaceId}/ontologies/{ontologyId}` | GET | `viewOntology` | Ontology |
| `/namespaces/{namespaceId}/ontologies/{ontologyId}/download` | GET | `viewOntology` | Ontology |
| `/namespaces/{namespaceId}/ontologies/upload-url` | POST | `manageOntology` | Ontology |
| `/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-from-s3` | POST | `manageOntology` | Ontology |
| `/namespaces/{namespaceId}/ontologies/{ontologyId}/ingest-status/{jobId}` | GET | `viewOntology` | Ontology |
| `/namespaces/{namespaceId}/ontology/foundational` | GET | `viewOntology` | Ontology |
| `/namespaces/{namespaceId}/ontology/foundational/{key}/load` | POST | `manageOntology` | Ontology |
| `/namespaces/{namespaceId}/proposals/{proposalId}/repair-datatypes` | POST | `manageOntology` | OntologyProposal |
| `/namespaces/{namespaceId}/graph/traverse` | POST | `traverseGraph` | Namespace |
| `/namespaces/{namespaceId}/graph/ontology-overview` | GET | `viewOntology` | Ontology |
| `/namespaces/{namespaceId}/schema` | GET | `viewOntology` | Namespace |
| `/namespaces/{namespaceId}/graph/search` | GET | `viewOntology` | Ontology |
| `/namespaces/{namespaceId}/graph/class` | GET | `viewOntology` | Ontology |
| `/namespaces/{namespaceId}/graph/object-property` | GET | `viewOntology` | Ontology |
| `/namespaces/{namespaceId}/graph/datatype-property` | GET | `viewOntology` | Ontology |

Two judgement calls worth surfacing:

- **Minting an upload URL is gated as a write** (`manageOntology`, not
  `viewNamespace`) on `upload-url` and `ingest-from-s3`. A
  presigned PUT hands out the ability to place an artifact, so the URL itself is
  gated like the upload it enables — matching the sibling precedents at
  `/proposals/{proposalId}/upload-url` and `/sources/upload-urls`. Polling an ingest job (`ingest-status/{jobId}`)
  only reveals progress, so it stays a read — the same split as
  `/proposals/{proposalId}/validate/jobs/{jobId}`.
- **`manageOntology` brings the archived-namespace mutation guard into play**
  (see below) where `viewNamespace` would not — intended for the writes above,
  but a real behavioural consequence of the choice.

### Platform-scoped (no `{namespaceId}`)

| API Endpoint | Method | Cedar Action | Resource Type |
|---|---|---|---|
| `/system-health` | GET | `list` | Namespace |

`/system-health` has no `{namespaceId}`, so the evaluated resource `id`
resolves to `"*"` and no namespace-scoped grant can ever match it — the same
situation as `/grants` and `/roles`. It is mapped to `list` on `Namespace`,
which `default.cedar` permits for every principal that holds at least one role
(the same basis `GET /namespaces` and `GET /roles` stand on), rather than to a
new platform-only gate.

### Not a route: an account's grants end with the account

One function of the namespace stack is on no route at all: `<prefix>-<env>-account-grants`.
The identity stack's functions invoke it directly (`coa_control_plane.grants.account_grants`,
`docs/cn/interfaces/idp.md` §8a "An account's grants in the data service"): before an
account is deleted, and before an address is given to an account that did not hold it,
`revoke-principal-grants` removes every grant made to those `User` principals — through
the handlers of the two `DELETE` routes above, so the authorizer hears of each as of any
revocation — and refuses, naming the namespaces, while the person is the only holder of
`namespace-owner` on one; `list-other-owners` says who else owns what those principals own,
so that the caller can tell whether another owner grant names anybody. `list-user-grants`
lists every person's grants for the inventory of grants whose account is gone. None of them is authorized by a token or a Cedar action: who
may end an account is decided where the account is ended, and what can invoke the
function is IAM's (those two functions, and nothing of the API). A group's grants are never
touched. The grants API's own function does not know these requests and keeps refusing a
direct invocation; the account-grants function, handed a proxy event — anything that
arrives through an API names `httpMethod` — answers nothing (`test_account_grants.py`).

### Signing in is not an authorization

The identity provider is shared with the rest of the console, so a valid token
only says "a console user". What a
principal **without any grant** (no global role, no role on any namespace,
directly or through a group) gets:

| API Endpoint | Method | Without any grant | With a grant, or platform-admin | Why |
|---|---|---|---|---|
| `/namespaces` | GET | **403** | `200`, filtered by the handler | Nothing to list, and "no access at all" should not look like "an empty platform" |
| `/roles` | GET | **403** | `200` | The role catalogue is only of use to someone who can read or make a grant |
| `/system-health` | GET | **403** | `200` | The state of the internal stores and model endpoints is not for every console user |
| `/principals/{principalId}/grants` | GET | `200`, an empty list | `200` | **Stays open to every authenticated principal.** It returns only the caller's own grants (the handler refuses any id but `me`), and it is how the caller, and the console, tell "no grant" from an error |

`GET /health` (liveness, a mock integration, no data) is the only route without
the authorizer. Every other route is refused to such a principal.
`test_no_grant_baseline.py` holds this over every mapped route: a principal
without a grant reaches `GET /principals/{principalId}/grants` and nothing
else.

A first grant opens the listings, and revoking the last one closes them, as
fast as any other grant change reaches the authorizer (the role cache: seconds
through the invalidation counter, the cache lifetime of 60 s at most).

!!! note "`query` and `searchDocuments`"
    The control-plane authorizer maps `POST /namespaces/{namespaceId}/query` to
    `query` and `POST /namespaces/{namespaceId}/kb/search` to `searchDocuments`.
    They are also evaluated on the serve / context-manager path (the
    Playground/agent runtime), which uses its own JWT authorizer and the same
    role model.

    On that path, `query` is evaluated by the **namespace admission gate** at the
    top of the runtime entrypoint — before any dispatch, and for every
    namespace-scoped surface (the Tier-1/2/3 query path plus the isolated
    `translate` / `kbSearch` / `graphTraverse` operations) — and again at SQL
    execution time for Tier 1/2 statements. The admission gate is what covers the
    paths that generate no SQL (Tier-3 retrieval and synthesis). See the
    [context-manager README](../../context-manager/README.md#cedar-authorization).

## Role × Action Access Matrix

✅ = Allowed | ❌ = Denied

`namespace-creator` has no column: it holds `list` (as every principal with a
role does), `viewOwnGrants` and `createNamespace`, and no other action.

| Cedar Action | platform-admin | platform-viewer | namespace-owner | namespace-maintainer | data-steward | data-analyst | ontology-analyst | (authenticated, no role) |
|---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| `createNamespace` (platform scope; also ✅ for `namespace-creator`) | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ |
| `list` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| `viewOwnGrants` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `viewNamespace` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| `viewSource` | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ | ❌ | ❌ |
| `viewOntology` | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ | ✅ | ❌ |
| `query` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| `traverseGraph` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| `readMetric` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| `searchDocuments` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ |
| `manageSource` | ✅ | ❌ | ✅ | ✅ | ✅ | ❌ | ❌ | ❌ |
| `manageOntology` | ✅ | ❌ | ✅ | ✅ | ✅ | ❌ | ❌ | ❌ |
| `manageMetric` | ✅ | ❌ | ✅ | ✅ | ✅ | ❌ | ❌ | ❌ |
| `manageNamespace` | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | ❌ | ❌ |
| `setNamespaceStatus` | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | ❌ | ❌ |
| `deleteNamespace` | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | ❌ | ❌ |
| `grantPermissions` | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | ❌ | ❌ |
| `manageAgentAccess` | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | ❌ | ❌ |
| `manageRoles` | ✅ | ❌ | ✅ | ✅ | ❌ | ❌ | ❌ | ❌ |

## Schema Visibility (`viewSource` / `viewOntology`)

Reading a namespace is three distinct read actions, so a
**schema-blind `data-analyst`** can query and use the namespace console without
ever seeing the raw schema vocabulary. `platform-admin`, `platform-viewer`,
`namespace-owner`, `namespace-maintainer` and `data-steward` hold all three. `ontology-analyst`
is the analyst with the ontology in view: it holds `viewOntology`
and not `viewSource`. `mcp-service-reader`, the role seeded with a service identity
of the MCP endpoint, also holds `viewOntology` and not `viewSource`.

| Action | Gates | Held by `data-analyst`? | Held by `ontology-analyst`? |
|---|---|---|---|
| `viewNamespace` | Namespace metadata, roles, grants — the reads the console needs | ✅ yes | ✅ yes |
| `viewSource` | Source **schema** reads — table/column names (`/sources…` GET rows) | ❌ no | ❌ no |
| `viewOntology` | Ontology **schema** reads — class/property names (induce, proposals, ontologies, graph GET rows) | ❌ no | ✅ yes |

Enforcement points (all must agree; each fails closed unless stated):

1. **Control-plane route map** (`handler.py` `_PATH_MAPPING`) — the GET rows
   above are gated on `viewSource`/`viewOntology`; the 5 namespace
   metadata/roles/grants reads stay on `viewNamespace`.
2. **Serve response scrub** (`context-manager` `coa_serve/schema_visibility.py`)
   — for a caller without the right, serve withholds the schema-bearing fields
   of a query response (generated SQL/SPARQL, trace step details) and redacts
   withheld identifiers from the synthesized answer, string result-row values
   and `supportingContent`; error text is sanitized the same way; replayed
   session turns are re-scrubbed with the caller's CURRENT rights; and SQL that
   references no table or only literals is refused rather than answered, so it
   cannot be used to probe the schema.
3. **MCP tool map** (`mcp-server` `grant_resolver.py` `TOOL_CEDAR_ACTION`) —
   `describe_schema` is hard-gated on `viewOntology` (pure ontology dump).
   `translate_sparql` and `graph_traversal` stay on their working-tool action
   (`query` / `traverseGraph`) so a schema-blind analyst can still RUN them.
4. **MCP output suppression** (`mcp-server` `server.py`) — the second layer
   behind serve: those two tools' schema-bearing fields are withheld unless the
   caller holds `viewOntology` (below).
5. **Metric-service field withholding** (`metric-service`
   `coa_metrics/api/schema_visibility.py`) — metric reads stay on `readMetric`,
   which every role holds; the SQL expression and `sourceTable` are blanked
   without `viewSource` and `ontologyConcepts` is dropped without
   `viewOntology`. An update that omits `ontologyConcepts` keeps the stored
   concepts, and blank SQL or a blank `sourceTable` is rejected, so a save from
   a withheld form cannot erase them.
6. **Grant-listing override stripping** (`control-plane`
   `grants/schema_visibility.py`) — `tableAllowlist` / `columnDenylist` are
   stripped from namespace grant listings without `canViewSource`, and from the
   caller's own listing on every grant outside `viewSourceNamespaces` (`*` =
   platform-wide `viewSource`, every namespace visible).

7. **Sampled column values on schema reads** (`sources` table detail, the
   ontology proxy) — a scan samples the values of categorical columns, and they
   ride on reads gated by `viewSource` / `viewOntology`. A grant's
   `columnDenylist` and `tableAllowlist` restrict data whatever the role, so for
   a caller with either on the namespace the table detail carries no
   `distinctValues`, a property lookup carries no value literals, the ontology's
   Turtle is not downloaded (403), a proposal is returned without the address of
   its Turtle and without its constraints, and a constraint-inference job
   without its result. The authorizer says
   `columnRestricted` on every `GET` of a source, an ontology, a proposal or a
   metric; only an explicit `"false"` shows sampled values (a missing flag
   withholds). See `docs/cn/interfaces/column-restriction-names.md` §4a.
8. **A metric's expression** (`metric-service` list, get, OSI export; the MCP
   `list_metrics` tool) — the text a person wrote can hold a value the grant
   keeps from the caller. A caller with a `columnDenylist` entry or a
   `tableAllowlist` on the namespace gets every metric without its expression
   and is refused the export (403), on the same flag. Serve gives such a
   caller the rows of a metric answer without the metric's statement, in the
   answer and in the query trace history.

The authorizer forwards the rights to points 5 and 6 as authorizer-context
flags (`canViewSource`, `canViewOntology`, `viewSourceNamespaces`; names and
parsing shared in `libs/common` `coa_authorization/schema_visibility.py`). Only
`"true"` (case-insensitive) grants. Missing-flag rules:

- **Metric reads:** if NEITHER flag is present the definition is returned in
  full. This is deliberate, for the deploy window in which the metric service is
  live before the authorizer that sets the flags, and for dev mode without a
  roles table. A request carrying one flag withholds the other.
- **Grant listings:** a missing key withholds (fail closed). The authorizer
  therefore always emits the key on those routes when it allows the request; in
  dev mode without a roles table it emits the withholding value (`"false"` /
  `""`).

### Artifact gate on the serve path

The Playground/agent debug artifacts are gated per-artifact by exactly the
schema each discloses: the generated **SQL** (`query_used`) on `viewSource`, the
generated **SPARQL** (`sparql_generated`) on `viewOntology`
(`context-manager` orchestrator `_resolve_include_sql` / `_resolve_include_sparql`,
fail-closed). Artifacts are returned to any role holding the right (the coarse
role-list pre-gate was removed in favour of this single per-artifact
enforcement point); a `data-analyst`, holding neither, never sees them; an
`ontology-analyst` sees the SPARQL and not the SQL.

**What a role without `viewSource` gets when it asks.** `data-analyst`, `ontology-analyst` and
`mcp-service-reader` are answered through the same layers as an administrator — a governed metric (Tier 1),
the tables through generated SQL or the VKG (Tier 2), the documents (Tier 3) — with the artifacts above
withheld. The one difference in between: a generated statement that reads no table, or returns only text
taken from itself, is refused for them (it could only echo schema names) and that way of answering is left;
the request goes on to the next one. It is not an "Access denied", which would end a
document question for these roles (`context-manager` README, "When a generated statement is refused").
A table or column outside the grant's `tableAllowlist` / `columnDenylist`, and a metric outside
`allowedMetrics`, do end the request with 403, for every role and whatever the statement looks like: the
grant and the policy are checked before the statement's shape is, so a statement that returns only its own
text and names a table outside the grant is a 403, not a statement that is left.

### Output suppression on the MCP tools

`translate_sparql` and `graph_traversal` are authorized on `query`/`traverseGraph`
(which `data-analyst` holds), so the tools run — but their whole schema-bearing
response fields are withheld unless the caller separately holds `viewOntology`:
`translate_sparql` drops `sparqlQuery`; `graph_traversal` drops
`entities`/`relationships`. An `ontology-analyst` holds `viewOntology`, so
for it `describe_schema` runs and these fields are returned. Whole-field, shape-preserving withhold (the field is
emptied, not deleted), fail-closed: the `viewOntology` decision is evaluated
once by `resolve_grant` from the same loaded policy text as the tool action,
cached on the resolved profile (`schemaVisibility`), and any evaluation error
yields "withhold". Serve has already stripped these fields and every trace step
`detail` before MCP sees the response, so this layer is defense in depth.
Local dev (auth disabled) is exempt so development is not blinded.

## Scope Notes

- **Global roles** (`platform-admin`, `platform-viewer`) apply across all namespaces unconditionally. The third global role, `namespace-creator`, applies to none: its grant names no namespace because the one action it permits has none yet.
- **Namespace roles** are scoped via `resourceUID` — they only grant access when the resource's `id` or `namespace` attribute matches the namespace the role was granted on.
- For every namespace-scoped route, the authorizer sets **both** the evaluated resource `id` **and** its `namespace` attribute to the `{namespaceId}` from the path. This lets owner/maintainer policies (which match on `resource.id`) and data-steward/data-analyst policies (which match on `resource.namespace`) resolve against the same namespace. Platform routes (`/grants`, `/roles`, `/principals/...`, `/system-health`) use `"*"`, which no namespace-scoped role can satisfy — so only global roles apply there — except `list`, which any principal holding a role may use, and `viewOwnGrants`, which every authenticated principal may.
- **Resource types are per-route.** Each route is evaluated against its proper Cedar entity type — `Source` (unified database/document sources), `Metric`, `Ontology`, `OntologyProposal`, or `Namespace` — rather than always `Namespace`. Authorization is still **namespace-scoped**: role grants target a namespace (`resourceUID = namespaceId`), and the evaluated `id`/`namespace` are the namespace id. The typed resources document intent and provide the foundation for future per-resource (resource-id-level) policies; no current policy keys on a sub-resource id.
- The `default.cedar` policy grants `list` on `Namespace` resources to every principal that holds at least one role (API-level filtering restricts what is returned), and `viewOwnGrants` to every authenticated principal. A principal without any role is refused `list`: see [Signing in is not an authorization](#signing-in-is-not-an-authorization).
- `namespace-owner` and `namespace-maintainer` are functionally identical (both use `permit(principal, action, resource)` with a resource ID match).
- **Platform grants** (`/grants`) manage `platform-admin`/`platform-viewer`/`namespace-creator` bindings. The authorizer maps the write operations (`POST`, `DELETE`) to `grantPermissions` with `resource_id="*"`, so only `platform-admin` (whose `global_admin.cedar` policy permits all actions) is allowed — a `namespace-owner` is matched by a specific `resourceUID` and never satisfies `"*"`. The read operation (`GET`) maps to `viewNamespace`, so `platform-viewer` may also list platform grants.

## The namespace creator

`namespace-creator` lets a platform administrator hand somebody the making of
their own namespaces without handing them everybody's. It is a platform role
with one statement (`seed/global_namespace_creator.cedar`): `createNamespace`
on `Namespace`, the action `POST /namespaces` maps to at platform scope
(resource id `*`). `platform-admin`'s any-action policy permits the same action;
no namespace role does, since an owner's policy is about their own namespace id.

**What its holder may do**

- Create a namespace. The create handler (`namespace/creation.py`) makes the
  caller its owner: a caller who is not a platform administrator may name only
  themselves as `owner` (403 `namespace.owner_must_be_creator` otherwise). The
  owner grant written at creation is what gives them the namespace.
- In a namespace they created: everything `namespace-owner` may do there
  (manage it, its sources, metrics and ontology; grant and revoke access; open
  it to agents; archive and delete it; query it).

**What it does not give**

- Anything in a namespace somebody else owns: not in the list
  (`GET /namespaces` shows a caller without a cross-namespace role the
  namespaces they hold a role on), not by id, not to change, delete, grant in,
  open to agents or query. The serve runtime's Cedar gate and the MCP grant
  resolver decide the same way; the resolver's emptiness check passes the two
  cross-namespace roles only (`coa_common.authnz_types.CROSS_NAMESPACE_ROLE_IDS`),
  not "any global role".
- Any platform administration: granting or revoking a platform role and reading
  the platform's members stay `platform-admin`'s (and `platform-viewer`'s to
  read). It is not a namespace role, so an owner cannot hand it out either.

**How many.** A grant of the role may state `maxNamespaces` (1–100; 5 where it
states none), set by the platform administrator who grants it
(`POST /grants`; stating it again for a principal that holds the role sets the
new number). The limit is the largest among the caller's own grant and their
groups'. A creation takes one of that many slots (an item of the Namespaces
table, `NS_CREATOR#<principal> / SLOT#<n>`, written under a condition, so two
requests at once cannot both take the last one). A slot is free again when its
namespace is gone, whoever holds a role on it by then; an archived namespace
still counts. At the limit: 403 `namespace.creation_limit_reached` with
`limit` and `created`. A platform administrator's creations take no slot.

**Nothing is allowed on what could not be found out.** A caller the authorizer
let through for whom the handler finds no creator grant (revoked a moment ago
while the authorizer still held the resolved roles; a group whose name contains
a comma and so cannot be read back from the authorizer's context) is refused,
403 `namespace.creator_role_missing`, not given the default. Whether a slot's
namespace still exists is read consistently, one item at a time; a read that
fails is a 500 and nothing is created. The limit is checked before the name,
so a holder at the limit is not told whether a name is taken (below the limit
a taken name answers 409, which unique names make unavoidable). A token that
is not a person's creates only as a platform administrator
(403 `namespace.creator_not_a_person`).

**Revoking it** stops new creations and takes nothing else away: the namespaces
the person created stay theirs through the owner grant.

Tests: `tests/unit/test_namespace_creator_role.py` sends every case through the
real authorizer (grants read from the grants table, the seeded policies, Cedar)
and the real handlers.

## Archived Namespace Mutation Guard

A namespace in **`ARCHIVED`** status is frozen: its data is retained for audit,
but no **mutating** action may be performed against it or its child resources.
This is enforced by a Cedar `forbid` policy (in `seed/default.cedar`)
that **overrides every `permit`** — including `platform-admin` and
`namespace-owner`. Archived-state immutability is a hard invariant, not a
role-overridable default.

**Blocked while `ARCHIVED`:** `manageSource`, `manageMetric`, `manageOntology`,
`manageNamespace`, `grantPermissions`, `manageRoles`.

**Still allowed while `ARCHIVED`:**

- All reads — `viewNamespace`, `viewSource`, `viewOntology`, `list`, `query`,
  `readMetric`, `searchDocuments` (queries against archived namespaces are
  intentionally permitted).
- `setNamespaceStatus` — so the namespace can be reactivated (`ARCHIVED → ACTIVE`).
  This is why the status endpoint maps to its own action rather than
  `manageNamespace`.
- `deleteNamespace` — deletion is only legal from `ARCHIVED`.
- `manageAgentAccess` — so a namespace can always be closed to agents. Opening an
  archived namespace is refused by the handler (it reads the namespace's status
  itself), not by this guard.

**How it works:** for a mutating route carrying a `{namespaceId}`, the authorizer
reads the namespace's status from the Namespaces table and passes it to Cedar as
`context.namespaceStatus`. The guard fires when that value is `"ARCHIVED"`. Reads
and lifecycle actions skip the status fetch entirely, so they incur no extra
latency and remain available. If the status lookup fails, the request is denied
(fail-closed).

> **Propagation:** the namespace status is read on every mutating request and
> never cached, so archiving takes effect on the next request.

## Data-Level Authorization (SQL Firewall)

The matrix above describes **action-level** authorization — which Cedar actions a principal may invoke on which resources. The system also enforces a second, independent layer of **data-level** authorization at query execution time. Both layers run on every authenticated query.

| Layer | Enforced where | What it controls | Mechanism |
|---|---|---|---|
| **Action-level (Cedar)** | API Gateway Lambda authorizer | Which API operations the principal may invoke on which namespace (e.g., "may alice run `query` against namespace `demo`?") | Cedar policies + RBAC (`ResourceRoleMappings`) |
| **Data-level (SQL Firewall)** | `context-manager` at query execution (`tier2/sql_firewall.py`) | Which **tables** and **columns** the principal may read once a query has been authorized at the action level | `tableAllowlist`, `columnDenylist`, `allowedMetrics` carried on the principal's grant |

The two layers compose: the request must be permitted at **both** layers to reach data.

```
client query
   │
   ▼
API Gateway ──► Lambda Authorizer ──► Cedar policy evaluation
   │                                    │
   │                                    ├─ deny → 403 (action denied)
   │                                    └─ allow ▼
   │
   ▼
context-manager (Tier 1 / Tier 2 resolution)
   │
   ▼
SQL Firewall ──► safety check (SELECT-only, dangerous funcs)
   │
   ├─ unsafe → UnsafeSQLError
   │
   └─ safe ──► table allowlist / column denylist (from grant)
                │
                ├─ deny → empty result + denial reason
                └─ allow → execute query
```

### Examples

| Scenario | Cedar (action) | SQL Firewall (data) | Outcome |
|---|---|---|---|
| `data-analyst` on `demo` runs `SELECT * FROM orders` | ✅ `query` allowed | ✅ no restrictions on grant | Query runs |
| Same principal, grant has `tableAllowlist: ["customers"]` | ✅ `query` allowed | ❌ `orders` not in allowlist | Denied at firewall |
| Same principal, grant has `columnDenylist: {"customers": ["ssn"]}`, query is `SELECT name FROM customers` | ✅ `query` allowed | ✅ `ssn` not referenced | Query runs |
| Same principal, query is `SELECT * FROM customers` | ✅ `query` allowed | ❌ `SELECT *` may expose `ssn` | Denied at firewall |
| `data-analyst` calls `manageSource` | ❌ action denied | (not reached) | 403 from authorizer |

### Key properties

- **Independent enforcement points.** The Cedar layer runs at the edge (authorizer Lambda); the data layer runs deep in the request flow inside `context-manager`. Bypassing one does not bypass the other.
- **Sparse, opt-in.** Data-level restrictions are optional fields on a grant. When they are absent, only the Cedar layer applies — every query allowed at the action level is also allowed at the data layer.
- **Case-insensitive comparisons.** SQL identifiers are case-insensitive for unquoted names; the firewall normalizes both query references and profile entries to lower-case so casing variations cannot bypass the rules.
- **Other spellings of a denied name.** A `columnDenylist` is also matched against folded names (full-width forms, the long s, accents, blanks at either end), and where a source's engine compares names by collation a name that cannot be compared is refused. Sampled values of a denied column are kept out of the query writers' prompts. See `docs/cn/interfaces/column-restriction-names.md`.
- **Fail-closed.** Parse failures, `SELECT *` or a whole-row reference (`to_json(c)`) over a restricted table, a field of a denied column (`pii.ssn`), a `USING` join on a denied column, a `NATURAL JOIN`, `MATCH_RECOGNIZE` or `PIVOT` beside a restricted table, a table function or pass-through query (`TABLE(system.query(...))`, refused for every caller), `TABLE name` used as a query (`WITH x AS (TABLE customers)`, refused for every caller), or malformed grant profiles all deny. See `packages/context-manager/src/coa_serve/tier2/sql_firewall.py`.

For the field schema and DynamoDB persistence, see [Grants API — Data Access Restrictions](../README.md#grants-api--data-access-restrictions) and the `ResourceRoleMappings` table docs.
