# Interface: metadata store

The metadata store holds one project per namespace and one asset per scanned table. There is one implementation behind `coa_common.metadata_store.MetadataStoreClient`: `DynamoDBMetadataStore`, on one DynamoDB table. Nothing selects another: upstream's Amazon DataZone client (`SMUSClient`) is not part of this build.

Run-time code never reads the region. §4–§6 say what the stacks set, grant and create.

## 1. Run-time API

```python
from coa_common.metadata_store import (
    MetadataStoreClient, DynamoDBMetadataStore, build_metadata_store_client,
    MetadataStoreError, InvalidPageTokenError, AssetNameConflictError, AssetTooLargeError,
)

client = build_metadata_store_client(region_name=...)
```

It returns `DynamoDBMetadataStore(table_name=$METADATA_STORE_TABLE_NAME, region_name=region_name)` and raises `MetadataStoreError` when the variable is not set. Access is IAM on the table: there is no domain and no role to assume.

Construction points: `libs/common/.../metadata_store/reader.py`; `packages/control-plane/.../namespace/create_handler.py` and `namespace/cleanup.py::delete_metadata_project`; `packages/sources/.../api/database_routes.py`, `database/bulk_review/worker.py`, `database/metadata_writer.py`, `database/enrichment/table_enricher.py`.

Operations (all keyword-only; all raise `MetadataStoreError` or a subclass on failure):

| Operation | Notes |
|---|---|
| `create_project(name, description) -> ProjectResult` | The id is stored as `dataZoneProjectId` on the namespace row (the attribute keeps its name: it is stored data and an API field) |
| `delete_project(project_id)` | Refuses a project that owns assets. No product code calls it |
| `delete_project_cascade(project_id)` | Namespace teardown: project, assets, memberships. Idempotent; a missing project is success |
| `create_project_membership(project_id, user_identifier, designation)` | Recorded, not enforced. No product code calls it: namespace creation registers no member |
| `create_asset(project_id, name, type_identifier, description, forms_input) -> AssetResult` | |
| `create_asset_revision(asset_id, name, description, forms_input) -> AssetResult` | Full replacement of the forms |
| `delete_asset(asset_id)` | |
| `get_asset_forms(asset_id) -> dict` | `{"formsOutput": [{"formName", "typeName", "content"}], "id", "name", "owningProjectId", "description", "revision", "typeIdentifier"}`. Callers read only `formsOutput[i].formName` / `.content` |
| `search_assets(project_id, search_text, max_results, next_token, include_forms, search_in_attributes) -> SearchResult` | See §3 |
| `find_asset_by_name(project_id, name) -> AssetResult \| None` | One consistent key lookup |

The contract is written as tests: `libs/common/tests/unit/metadata_store_contract.py`, run against the store on moto by `test_metadata_store_contract.py`.

## 2. Table

One table, `<prefix>-<env>-metadata-store`. String partition key `PK`, string sort key `SK`. On-demand billing, point-in-time recovery, encryption at rest with the AWS-managed key. **No secondary index, no stream, no TTL.**

| Item | `PK` | `SK` | Attributes |
|---|---|---|---|
| Project | `PROJECT#<projectId>` | `#META` | `entity=PROJECT`, `projectId`, `name` (the namespace UUID), `description`, `createdAt`, `deletingAt` (only while a delete is in progress) |
| Member | `PROJECT#<projectId>` | `MEMBER#<userIdentifier>` | `entity=MEMBER`, `projectId`, `userIdentifier`, `designation`, `createdAt` |
| Asset head | `PROJECT#<projectId>` | `ASSET#<name>` | `entity=ASSET`, `assetId`, `name`, `projectId`, `typeIdentifier`, `revision` (number), `formsBytes` (stored size of the body's forms), `formsRawBytes` (their size before compression), `createdAt`, `updatedAt` |
| Asset body | `ASSET#<assetId>` | `#BODY` | `entity=ASSET_BODY`, the head's attributes, `description`, `formsEncoding` (`inline` or `zlib`), and `forms` (list of `{formName, typeName, content}`) or `formsZ` (binary, zlib-compressed JSON of that list) |

A project item may carry an empty `projectProfileId`; nothing reads it. Ids are 32 random hexadecimal characters. Asset names are `DS#<sourceId>:<database>.<table>`, at most 256 characters (DataZone's limit) and 1018 UTF-8 bytes (the sort key).

| Access pattern | Request | Used by |
|---|---|---|
| Create project | `PutItem` (project), `attribute_not_exists(PK)` | namespace create |
| Project exists and is not being deleted | `GetItem` (project), consistent | before create asset / membership |
| Asset by name | `GetItem` (head), consistent | `find_asset_by_name` |
| Assets of a project by name prefix | `Query` `PK = :p AND begins_with(SK, "ASSET#<search_text>")`, consistent, `Limit = page + 1` | `search_assets` |
| Forms of a page of assets | `BatchGetItem` (bodies), consistent | `search_assets(include_forms=True)` |
| Asset by id | `GetItem` (body), consistent | `get_asset_forms`, and the first step of revise / delete |
| Create asset | `TransactWriteItems`: put head + put body, both `attribute_not_exists(PK)`; then one more consistent `GetItem` of the project, and the asset is removed again if the project was deleted meanwhile | `create_asset` |
| Revise asset | `TransactWriteItems`: update head if `assetId = :id`, put body if `revision = :read`; re-read and retry on conflict (5 attempts) | `create_asset_revision` |
| Delete asset | `TransactWriteItems`: delete head if absent or `assetId = :id`, delete body | `delete_asset` |
| Delete a project and its contents | mark `deletingAt`; repeat: query 25 heads, delete heads + bodies in one transaction (cut at 3 MB of bodies by the heads' `formsBytes`, since a transaction is limited to 4 MB); delete members; sweep once more; delete the project item | `delete_project_cascade` |

Properties that follow from the layout:

- **Name uniqueness is atomic.** The name is the head's key; a second asset with the same name fails a condition in the transaction that would write it (`AssetNameConflictError`). There is no read-then-write.
- **Read-after-write is strongly consistent** for every operation: there is no index to lag.
- **Head and body always exist together.** Every asset write is one transaction over the two items.
- **Listing is cheap and not shortened by large forms**: a page reads heads of a few hundred bytes.
- A store instance can be shared by threads (it holds a low-level boto3 client), which `metadata_writer` and the bulk-review worker do.

## 3. Semantics, and how they differ from the DataZone store of upstream

`search_assets`:

- Matches assets whose **name starts with `search_text`**, in name order. It is not a full-text search; `search_in_attributes` is accepted and ignored. Every caller in upstream v0.3.11 passes `DS#<sourceId>` or a full asset name and re-filters by name, so results are the same set.
- `max_results` must be 1 to 50 and `search_text` at most 512 characters, as in DataZone; anything else is a `MetadataStoreError`. Every caller already stays inside (the list route reduces larger values itself).
- With `include_forms=True` a page can hold fewer than `max_results` assets: it is cut once its forms reach 16 MB before compression (DataZone's equivalent ceiling is 50 × 300,000 characters), and `next_token` continues from there. This bounds the memory of the table-list route; see below.
- `next_token` is opaque (URL-safe base64, well under the API's 8192-character limit), valid across client instances, and bound to its project, search text and page size (`max_results`): a token of one listing is refused on any other, including the same listing with another page size. It is returned only when another asset follows, so no caller fetches an empty last page. It is not signed, and does not need to be: it is accepted only with exactly the shape the store mints (types checked strictly), only for the listing it names, and only if its key is a possible sort key inside that listing's prefix, so a forged token can at most choose where to resume inside what the caller is already allowed to list.
- **Invalid token.** Any token this store did not mint for the same project and search text raises `InvalidPageTokenError` (a `MetadataStoreError`) whose `__cause__` is a botocore `ClientError` with code `ValidationException` and HTTP status 400. `database_routes._is_search_validation_error` recognises it unchanged, and `GET .../sources/{id}/tables?nextToken=<bad>` answers **HTTP 400 `{"error": "Invalid nextToken"}`**. Verified through the real route in `packages/sources/tests/unit/api/test_metadata_store_dynamodb_backend.py`.

Large items (DynamoDB's limit is 400 KB per item):

- Forms up to 256,000 UTF-8 bytes are stored as they are, readable in the console.
- Larger forms are stored zlib-compressed.
- Forms over 2,500,000 bytes before compression are refused as well (repetitive JSON would otherwise compress under the stored limit and expand to any size in a reader's memory).
- If the compressed forms exceed 350,000 bytes the create or revision is refused with `AssetTooLargeError` naming the asset and carrying `stored_bytes`, `limit_bytes` and `raw_bytes`. Nothing is truncated; a refused revision leaves the previous one in place.
- **What the user sees.** The five sources API routes that write a table's form (table review, table metadata edit, key edit, column review, column metadata edit) answer **HTTP 413** with `Table '<tableId>' metadata is too large to store: <n> bytes after compression (limit 350000 bytes)` (or `before compression (limit 2500000 bytes)`), followed by `The change was not saved. Shorten descriptions, synonyms or sample values and try again.` Other write failures stay 500.
- **413 is not in the Smithy model.** None of the five operations (`ReviewSourceTable`, `UpdateSourceTableMetadata`, `UpdateSourceTableKeys`, `ReviewSourceColumn`, `UpdateSourceColumnMetadata`) declares it, and the models were left as upstream wrote them. What the web app receives: the generated client throws `ControlPlaneServiceServiceException` with `message === "UnknownError"`, `$metadata.httpStatusCode === 413` and the body's `error` field copied onto the exception; `launchpad/frontend/src/coa/utils/errors.ts::extractErrorMessage` returns that `error` text for unmodeled errors. On the table page (`launchpad/frontend/src/coa/pages/TableDetail.tsx`) the key edit passes its error through `extractErrorMessage` and shows that text; the table and column reviews and the two metadata edits show the exception's `message`, which is `UnknownError`.
- **Memory of the table list.** Measured on moto with `tracemalloc` (includes moto building the responses): a page request over 50 assets of 0.45 MB random Chinese text each peaks at 47 MB inside `search_assets` and returns 35 assets; over 50 assets at the raw limit (2.4 MB of JSON each) it peaks at 20 MB and returns the 6 that fit in 16 MB. Without the page budget the same request held 114 MB (121 MB peak), too much beside everything else in the sources API Lambda's 256 MB; with it, the store's share of a page stays under 50 MB. The bulk-review worker and the enrichment task read a source's tables whole, as they do on DataZone; their memory scales with the form size limit, which here is up to 2.5 MB per table instead of 300,000 characters. In a scan, the table is reported in the scan failure (`Failed to write 1 asset(s): [...]`, with the sizes in the log); the other tables are written.
- **How many columns that is.** Measured with `build_forms_input` on synthetic tables (random-word descriptions, three synonyms and a tag per column, which compresses worse than real prose): about 2,900 columns with 15-word descriptions, about 1,600 with 40-word descriptions. The same metadata hits DataZone's 300,000-character limit at about 510 and 390 columns. Not measured for Chinese descriptions.
- For scale: DataZone refuses form content over 300,000 characters, so everything the DataZone backend can store fits. Column-metadata JSON compresses about 5–10×, so the practical ceiling is a form of roughly 2–3 MB.

What a caller could observe differently from upstream's DataZone store:

| Topic | DataZone | DynamoDB |
|---|---|---|
| Two assets with one name in a project | possible | impossible; the second create raises `AssetNameConflictError` |
| Asset name length, `max_results`, `search_text` length | 256 characters, 1–50, 512 characters | the same limits are enforced |
| A page token used with another page size | not established | refused (400 through the list route) |
| Page size with `include_forms` | up to `max_results` | can be shorter for wide tables (16 MB of forms per page) |
| Search | token-based full text over name, description and `@searchable` form members; relevance order | name prefix only; name order |
| Lookup right after a write | the search index can lag (hence the fallback in `_find_table_asset`) | immediately visible |
| `delete_asset` / `delete_project` of something already gone | error (assumed; not verified) | success |
| Renaming an asset through a revision | allowed | refused |
| Revision with empty `forms_input` or `description` | not established | keeps the stored value |
| Project membership | required for access | recorded only |
| Form content limit | 300,000 characters | 350,000 bytes after compression and 2,500,000 bytes before (deliberately more than DataZone, so that wider tables fit) |

**What is lost relative to DataZone:**

1. Search beyond the name prefix: no full-text search over descriptions, synonyms or glossary terms. COA's own code never used it.
2. Revision history: only a counter is kept; earlier revisions cannot be read. COA never reads them (re-scan rollback uses its own S3 backup).
3. The SageMaker Unified Studio / DataZone console as a second UI on the catalog, and the `<prefix>-smus-login` role that opens it. Assets can be inspected in the DynamoDB console instead (small forms are plain text).
4. Validation of the form against the `CoaTableMetadata` form type: the store accepts any JSON.
5. DataZone's authorization model (project ownership and membership). Access is IAM on the table.
6. Any later use of DataZone governance features (glossary, subscriptions, lineage). None is used today.

## 4. Environment variables

| Variable | Value | Read by |
|---|---|---|
| `METADATA_STORE_TABLE_NAME` | the table name | `metadata_store/factory.py` |

That is the only one. `metadataStoreEnvironment(table)` in the CDK construct returns exactly it. Not set, and not read by any code: `METADATA_STORE_BACKEND`, `SMUS_DOMAIN_ID`, `DATAZONE_DOMAIN_ID`, `PROJECT_ACCESS_ROLE_ARN`, `PROJECT_ACCESS_ROLE_ARN_SSM`, `DATAZONE_PROJECT_PROFILE_ID`.

Two tunables of the sources stack carry the store's name: `METADATA_WRITE_PARALLELISM` (discovery Lambda, parallel asset writes) and `METADATA_CLEANUP_BUDGET_S` (source-delete worker).

Services that get the variable:

| Stack file | Principal |
|---|---|
| `namespace-stack.ts` | namespace API Lambda (`namespaceApiFn`) |
| `namespace-deletion-pipeline.ts` | DeletePlatform Lambda |
| `sources-stack.ts` | discovery Lambda (`dbConnectorFn`), enrichment task, bulk-review worker, source-delete worker, sources API |
| `metric-service-stack.ts` | the two Lambdas that build the catalog lookup |
| `ontology-stack.ts` | ontology engine ECS task |

## 5. IAM

`TransactWriteItems` is authorized through the item actions it contains, so it has no entry. The store never scans.

| Helper | Actions on the table ARN |
|---|---|
| `grantMetadataStoreRead(table, grantee)` | `dynamodb:GetItem`, `dynamodb:BatchGetItem`, `dynamodb:Query` |
| `grantMetadataStoreReadWrite(table, grantee)` | the three above plus `dynamodb:PutItem`, `dynamodb:UpdateItem`, `dynamodb:DeleteItem` |

| Consumer | Grant | Why |
|---|---|---|
| Namespace API Lambda | read-write | creates the project |
| DeletePlatform Lambda (deletion pipeline) | read-write | `delete_project_cascade` |
| Discovery Lambda | read-write | creates and revises assets; reads them for re-scan |
| Enrichment ECS task | read-write | reads assets, writes enriched revisions |
| Bulk-review worker Lambda | read-write | revises and deletes assets |
| Source-delete worker Lambda | read-write | deletes a source's assets |
| Sources API Lambda | read-write | review, edit and key-validation revisions; source delete |
| Metric service Lambdas (two) | **read** | `read_asset_names_for_datasource`, `read_table_for_asset`, `read_approved_catalog` |
| Ontology engine ECS task | **read** | `read_approved_catalog` |

No KMS grant is needed (AWS-managed key). No VPC interface endpoint is needed: the network stack already has the DynamoDB gateway endpoint.

The stacks grant nothing of DataZone's: no `sts:AssumeRole` on a project-access role for the eight principals above, no `datazone:*` statement, and no assumption of the namespace API role by the deletion pipeline (upstream has it only because DataZone authorizes `DeleteProject` by project ownership).

## 6. CDK construct and what the stacks contain

`infra/lib/constructs/cn/metadata-table.ts` (test: `infra/test/constructs/cn/metadata-table.test.ts`):

```ts
import {
  MetadataTable, importMetadataTable,
  grantMetadataStoreRead, grantMetadataStoreReadWrite, metadataStoreEnvironment,
} from "../../constructs/cn/metadata-table";

// In the stack that owns the catalog (namespace-stack.ts):
const metadata = new MetadataTable(this, "MetadataStore");   // table + two SSM parameters
metadata.grantReadWrite(namespaceApiFn);
namespaceApiFn.addEnvironment(...)   // or spread metadata.environment() into the function's environment

// In any other stack (sources, metric-service, ontology, the deletion pipeline):
const table = importMetadataTable(this, "MetadataStoreTable");   // from SSM, no cross-stack export
grantMetadataStoreRead(table, metricFn);
const env = metadataStoreEnvironment(table);
```

- `MetadataTable` reuses the project's `DynamoDBTable` construct: `PAY_PER_REQUEST`, point-in-time recovery, AWS-managed encryption, removal policy `RETAIN` when `env` is `prod` and `DESTROY` otherwise (overridable), name `<prefix>-<env>-metadata-store`.
- It publishes `/<prefix>/metadata-store/table-name` and `/<prefix>/metadata-store/table-arn` which `importMetadataTable` reads at deploy time. The importing stack must deploy after the owning one.
- The construct reads no switch and no region.

What the stacks contain for the catalog, and what they do not:

| Stack | Contains | Does not contain |
|---|---|---|
| `namespace-stack.ts` | the table and its two SSM parameters; `metadata.environment()` and a read-write grant on the namespace API; the table, its environment and a read-write grant on the deletion pipeline's DeletePlatform Lambda | any `AWS::DataZone::*` resource, the asset-type custom resource, the roles `<prefix>-smus-exec`, `<prefix>-dz-project-access` and `<prefix>-smus-login`, the `/smus/*` SSM parameters, the outputs `DomainId` and `DomainArn`, `datazone:*` IAM |
| `sources-stack.ts` | `importMetadataTable`, the environment of §4 and read-write grants | SSM lookups of `/smus/*`, `grantAssumeRole` on a project-access role, `datazone:*` IAM |
| `metric-service-stack.ts`, `ontology-stack.ts` | `importMetadataTable`, the environment of §4 and **read** grants | the same |
| `network-stack.ts` | the DynamoDB gateway endpoint | a DataZone interface endpoint |
| `api-stack.ts` | the WAF size-rule exception on `/sources/*/tables`, written for DataZone search tokens. It is harmless: the tokens of this backend are shorter | |

Deploy scripts: there is no SMUS admin-role preflight, and `destroy.sh` has no DataZone step; the table goes with its stack, or stays when the stack retains it. The stack that creates the table deploys before sources, metric-service and ontology.

`infra/test/cn-wiring.test.ts` asserts that the templates have no `AWS::DataZone::*` resource and no `datazone:` action, and that the ten functions and tasks that use the catalog have `METADATA_STORE_TABLE_NAME` and no unit has a backend selector, a domain id or a project-access role.

## 7. Web app

No web-app change is needed. Everything the UI shows from the catalog comes through the sources API, whose responses have the shape the UI was written for:

| UI | Route | Behaviour |
|---|---|---|
| Table list of a source (review status, column counts, "load more") | `GET .../sources/{id}/tables` | Same items. Order is by table name instead of DataZone's relevance order. `nextToken` works the same; a stale or foreign token gives 400. Forms always come inline, so the per-asset fallback read is not needed |
| Table detail | `GET .../tables/{tableId}` | Same. Found by a direct key lookup; visible immediately after a scan |
| Review, edit, key validation | `PATCH`/`POST` under `.../tables/...` | Same; each writes a revision |
| Bulk approve / reject | bulk-review worker | Same |
| Namespace detail | `dataZoneProjectId` field | Present; it holds the metadata-store project id. The web app does not display it |

Text that says "DataZone" (cosmetic; `launchpad/frontend/src/coa`): the namespace delete dialog, "The Athena workgroup and DataZone project" (`pages/NamespaceList.tsx`, `i18n/messages.zh-CN.ts`). Server log event names (`datazone_asset_cleanup_*`, `datazone_project_created`, `smus_*`), the stored attribute and API field `dataZoneProjectId`, the class `SmusCatalogDataSourceLookup` and the value `CATALOG_SOURCE=smus` also keep the word: they are names of live things. The web app has no link to the SMUS portal.

## 8. Operating notes

- Nothing to initialize: the table starts empty; the first namespace creates the first project item.
- To look at a namespace's catalog: query `PK = PROJECT#<dataZoneProjectId>`; assets are the items whose `SK` starts with `ASSET#`. A table's metadata is the item `PK = ASSET#<assetId>, SK = #BODY`.
- A scan that fails with `Failed to write 1 asset(s)` and an `AssetTooLargeError` in its log means that table's metadata is over the limit in §3. The other tables of the scan were written; the scan itself is marked failed, as for any asset write failure.
- After a namespace is deleted, a query on its `PROJECT#` partition returns nothing; if the DeletePlatform step failed half-way, the project item carries `deletingAt` and the step's retry finishes the job.
- moto's `TransactWriteItems` is not thread-safe; tests that drive the scan writer on moto set `METADATA_WRITE_PARALLELISM=1`. Real DynamoDB has no such restriction.
