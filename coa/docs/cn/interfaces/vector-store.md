# Interface: vector store

The vector store is the managed OpenSearch Service domain in the VPC. It is the only one: the run-time packages have no OpenSearch Serverless (`aoss`) path and read no `VECTOR_STORE_BACKEND`; the stacks set no such variable.

Requests are signed for the SigV4 service `es`. The request shapes are the ones the upstream client sent to OpenSearch Serverless; a domain accepts them as they are.

Evidence levels used below: **doc** = AWS or OpenSearch documentation; **local** = run against the open-source OpenSearch 3.9.0 image (no security plugin: proves request shapes and engine behaviour, not signing, IAM or networking); **run** = needs the real domain, listed in §9.

## 1. Run-time contract

Nothing selects a backend. Everything a client has to know about the store is in one module, `coa_common.vector_store` (`signing_service()`, `endpoint_host()`, `index_settings()`, `graphrag_index_body()`, `vector_store_status()`), which all four code paths use: the shared client, the search-proxy Lambda, the graphrag signer patch (kg-build, graph cleanup, Tier-3 retriever) and the system-health probe. It imports no opensearch-py, so a Lambda that bundles `coa_common` without opensearch-py can use it.

A consumer needs only the endpoint:

| Consumer | Where the endpoint is set | Endpoint variable | Other vector variables (upstream's) |
|---|---|---|---|
| Ontology engine (ECS task) | `ontology-stack.ts` | `OSS_ENDPOINT` | `OSS_REGION`, `OSS_INDEX` (= index prefix) |
| Ontology API-proxy Lambda (system health) | `ontology-stack.ts` | `OPENSEARCH_ENDPOINT` | — |
| Metric API Lambda | `metric-service-stack.ts` | `OPENSEARCH_ENDPOINT` | `OSS_INDEX_PREFIX` |
| Metric import worker Lambda | `metric-service-stack.ts` | `OPENSEARCH_ENDPOINT` | `OSS_INDEX_PREFIX` |
| kg-build ECS task | `sources-stack.ts` | `OPENSEARCH_ENDPOINT` | — |
| Graph-cleanup ECS task (container override in the state machine) | `sources-stack.ts` | `OPENSEARCH_ENDPOINT` | — |
| Search-proxy Lambda | `serve-stack.ts` | `OPENSEARCH_ENDPOINT` | — |
| Serve AgentCore runtime | `serve-stack.ts` | `OPENSEARCH_ENDPOINT` | `OPENSEARCH_PROXY_LAMBDA_ARN`, `OSS_ONTOLOGY_INDEX` |
| Namespace-deletion `DeleteSources` Lambda | `namespace-deletion-pipeline.ts` | `OSS_ENDPOINT` | — |

`grep -n "OPENSEARCH_ENDPOINT\|OSS_ENDPOINT" infra/lib/stacks -r` finds exactly these.

Vector dimension: there is no dimension key of the vector store's own. The rule, for the embedder and for every index: `BEDROCK_EMBED_DIMENSIONS`; when that is not set, `OSS_DIMENSIONS`; when neither is set, 1024. A variable that is set but blank, non-numeric, zero or negative **raises**; it never falls through. The rule is implemented once, in `coa_common.embeddings.resolve_embed_dimensions`; `coa_common.vector_store.index_dimensions()` is a call to it, and so is every embedder construction site, so an index and the embedder that writes to it cannot resolve different dimensions. See `model-provider.md` §3.

| Index | Where its dimension is fixed | Source |
|---|---|---|
| Ontology `<prefix>-<ns>` | `coa_ontology/stores/opensearch_vector.py` | `index_dimensions()` |
| Metric `<prefix>-<ns>` | `coa_metrics/opensearch_client.py` | the module constant that also builds the embedder, through the same helper |
| GraphRAG `chunk_*`, `topic_*` | `kg_build/vector_patches.py` (domain), `graph_build.py` (serverless) | the dimension the toolkit passes, which is the one its embedder was built with; on a domain it is checked against `index_dimensions()` and a difference raises |
| Namespace cleanup, graph-cleanup probe, Tier-3 retriever | — | never create a mapping |

## 2. Endpoint and SSM parameters

Keep the three parameter names (switches.md §2 rule 2); consumers do not branch.

| Parameter | `aoss` (upstream) | `opensearch` |
|---|---|---|
| `/<prefix>/opensearch/endpoint` | `https://<id>.<region>.aoss.<suffix>` | `OpenSearchDomain.endpoint` = `https://<DomainEndpoint>`, i.e. `https://vpc-<name>-<id>.<region>.es.<suffix>` |
| `/<prefix>/opensearch/collection-name` | collection name; used as the **index prefix** (`<name>-<namespaceId>`) | `OpenSearchDomain.indexPrefix` (= the domain name) |
| `/<prefix>/opensearch/collection-arn` | `arn:<p>:aoss:<region>:<acct>:collection/<id>` | `OpenSearchDomain.domainArn` = `arn:<p>:es:<region>:<acct>:domain/<name>` |

- Both backends are reached on port 443. The value may carry `https://` or not; every client strips it.
- No code builds a domain host, so no DNS-suffix literal exists. The construct takes the host from CloudFormation and builds the ARN with `partitionOf()`.
- Guard in run-time code, at `AossVectorClient` construction and at the proxy's cold start: an endpoint whose host has an `aoss` DNS label (an OpenSearch Serverless collection) raises `ValueError` with the reason, instead of a 403 on the first request. Any other host passes.

## 3. The construct

`infra/lib/constructs/cn/opensearch-domain.ts` (test `infra/test/constructs/cn/opensearch-domain.test.ts`, 51 cases).

```ts
import { OpenSearchDomain } from "../../constructs/cn/opensearch-domain";

// storage-stack.ts
const vectors = new OpenSearchDomain(this, "VectorDomain", {
  vpc: network.vpc,
  securityGroup: network.aossSecurityGroup,   // see §6
  // optional: domainName, engineVersion, dataNodeInstanceType, dataNodeCount,
  // availabilityZoneCount, volumeSizeGiB, encryptionKey, tlsSecurityPolicy, removalPolicy
});
this.opensearchEndpoint = vectors.endpoint;
this.opensearchCollectionName = vectors.indexPrefix;
this.opensearchCollectionArn = vectors.domainArn;
```

| Prop | Default | Notes |
|---|---|---|
| `vpc` | required | |
| `vpcSubnets` | private subnets with egress | one subnet per Availability Zone in use is taken; a public subnet throws |
| `domainName` | `opensearchDomainName(node, "vector-store")` → `<prefix>-<env>-vector-store`, shortened with a hash above 28 characters | same string as upstream's collection name when it fits, so index names are upstream's |
| `securityGroup` | a new group, no outbound | pass `network.aossSecurityGroup` to reuse its existing ingress rules |
| `consumerSecurityGroups` | none | one L1 ingress rule each, tcp 443 |
| `engineVersion` | `OpenSearch_3.9` | highest version offered in cn-northwest-1 |
| `dataNodeInstanceType` | `t3.medium.search` | also offered there: `t3.small.search`, `r7g.large.search` |
| `dataNodeCount` | 1 | |
| `availabilityZoneCount` | 1 for one node, else 2 | node count must be a multiple of it |
| `volumeSizeGiB` | 20 (gp3) | |
| `encryptionKey` | AWS-owned service key | |
| `tlsSecurityPolicy` | `Policy-Min-TLS-1-2-PFS-2023-10` | TLS 1.2–1.3, forward secrecy |
| `removalPolicy` | `RETAIN` in `prod`, else `DESTROY` | as `DynamoDBTable` |
| `principalRestriction` | on; role-name patterns `["<prefix>-<env>-*"]`, no operators | the explicit `Deny` of §4. `{ enabled, roleNamePatterns, operatorPrincipalArns }` |
| `logPublishing` | off | `{ applicationLogGroup, searchSlowLogGroup, indexSlowLogGroup }`. The construct does not create the CloudWatch Logs resource policy that lets the OpenSearch Service principal write to the groups (an account has ten per region); the caller supplies it, otherwise domain creation fails naming the log group |

Fixed: VPC only; encryption at rest; node-to-node encryption; HTTPS enforced; Multi-AZ with standby off; no dedicated master nodes; no fine-grained access control; no custom resource (L1 `CfnDomain`).

Members: `endpoint`, `domainArn`, `domainName`, `indexPrefix`, `namespaceIndexPattern` (`<indexPrefix>-*`), `securityGroup`, `domain` (the `CfnDomain`), `allowConnectionsFrom(scope, id, securityGroup, description?)`, `grantIndexRead(grantee, ...patterns)`, `grantIndexReadWrite(...)`, `grantIndexDelete(...)`, `grantHealthCheck(grantee)`.

Stand-alone, for a stack that only holds the ARN and the index prefix from SSM: `grantVectorIndexAccess(grantee, { domainArn, access, indexPatterns })` (a pattern may be built from a token, e.g. `` `${collectionName}-*` ``), `vectorIndexPolicyStatements(...)`, `GRAPHRAG_INDEX_PATTERNS` (`chunk_*`, `topic_*`, `statement_*`), `vectorStoreEnvironment(backend)`, `estimateHnswVectorCapacity(ramGiB, options?)`.

Sizing. OpenSearch documents `1.1 * (4 * dimension + 8 * m)` bytes per vector for HNSW; with 1024 dimensions and Faiss's default `m = 16` that is 4,646 bytes. OpenSearch Service gives half the RAM to the heap and k-NN half of the rest (doc: `knn.html`).

| Instance | RAM | Graph memory | Vectors, no replica |
|---|---|---|---|
| `t3.small.search` | 2 GiB | 0.5 GiB | 115,545 |
| `t3.medium.search` (default) | 4 GiB | 1 GiB | 231,091 |
| `r7g.large.search` | 16 GiB | 4 GiB | 924,364 |

Measured locally on OpenSearch 3.9.0: 2,000 unit vectors of 1024 dimensions in one Faiss segment used 8,296 KB of graph memory, 4,248 bytes per vector, so the formula is about 9 % conservative. One vector is one ontology class or property embedding, one metric, or one document chunk or topic. **These figures are a hard ceiling for ingestion, not a latency guideline.** When the graphs on a node reach the k-NN memory limit the circuit breaker trips, and from then on every vector write on the domain, to any index, is refused with HTTP 400 (`mapper_parsing_exception` caused by `knn_circuit_breaker_exception`); non-vector reads continue. Verified on the local node. What an operator sees: the ingest fails with `VectorCapacityError` ("the vector store is out of k-NN memory: N of M vector(s) were refused …"), a subclass of `PartialIndexError`, from the shared client; kg-build fails the scan with the toolkit's "non-retryable bulk index errors" carrying the same cause. Nothing is reported as indexed. CloudWatch: `KNNGraphMemoryUsage` against the budget above; `GET /_plugins/_knn/stats` shows `circuit_breaker_triggered`. Remedy: delete indexes or use larger data nodes.

Shard budget. Every index is one primary shard (§8). A namespace has one ontology/metric index and, with documents, `chunk_*` and `topic_*` (plus legacy `statement_*`), and the domain has a few system indexes. AWS guidance of about 25 shards per GiB of heap gives roughly 50 shards on `t3.medium.search` (2 GiB heap): plan for **about ten namespaces** on the default node.

T3 limits (doc: `supported-instance-types.html`): not for production, at most 10 instances, no Multi-AZ with standby, no UltraWarm or Auto-Tune. For production use `r7g.large.search` × 2 or more (then every index gets one replica, which halves the figures above).

## 4. Access control

Decision: **domain resource policy with an explicit `Deny` for principals outside the deployment, plus identity policies limited to index patterns. No fine-grained access control.**

Domain policy (in the construct), two statements:

1. `Allow`, principal = this account, `es:ESHttp*` on `domain/<name>/*`. Naming an IAM principal makes the domain require a SigV4 signature (doc: `vpc.html` "About access policies on VPC domains"). The account is named, not each role, because the roles are created in stacks that deploy after the storage stack.
2. `Deny`, principal `*`, `es:ESHttp*`, condition `ArnNotLike aws:PrincipalArn` over the deployment's role patterns and an operator allow-list (`principalRestriction` prop; on by default; default pattern `arn:<p>:iam::<account>:role/<prefix>-<env>-*`, which covers every role the stacks create: CloudFormation names them after their stack, `<prefix>-<env>-<stack>-…`, and explicitly named ones use `prefixed()`). Inside one account an identity policy alone can allow access, so without this statement any role holding `es:*` could use the domain once it reaches it through a shared security group. The condition is also true for a request with no principal, so unsigned requests are denied by it too. The construct turns it on in every partition; it does not test the partition. Operators who must reach the domain from inside the VPC are added through `operatorPrincipalArns`.

Identity policies (the grant helpers): `es:ESHttp<Method>` on `domain/<name>/<path>` (doc: `ac.html`), always for explicit index patterns. There is no grant "on every index": a pattern must start with a letter or digit, so no grant can cover a `_`-prefixed cluster path. The only cluster-level paths any role gets are the four the code calls: `GET /`, `POST /_bulk`, `GET /_cat/indices`, `GET /_cluster/health`.

Every index grant also carries a `Deny` for request paths that contain a comma or an asterisk (plain or percent-encoded). OpenSearch accepts `DELETE /chunk_a,other-index` and `DELETE /chunk_*`, and an IAM `*` matches both; COA addresses one concrete index per request, so those forms are refused outright. The delete-index grant additionally denies everything below an index.

Per consumer (`D` = the domain ARN, `P` = `<indexPrefix>-*`, `G` = `chunk_*`, `topic_*`, `statement_*`):

| Consumer role | AOSS (upstream) | Helper call on a domain | Allowed |
|---|---|---|---|
| Ontology engine task role | `ontology-oss`: index CRUD + documents on the collection | `grantIndexReadWrite(role, P)` and `grantIndexRead(role, "chunk_*")` (the bridge searches the namespace's chunk index) | all methods on `D/P`; `POST D/_bulk`; `GET D/`, `D/_cat/indices`; `GET`/`HEAD` and `_search` on `D/chunk_*` |
| Metric API + import worker roles | `metric-data-access` | `grantIndexReadWrite(role, P)` | as above, without the chunk read |
| kg-build task role (also runs graph cleanup) | `src-ingestion-access` | `grantIndexReadWrite(role, ...G)` | all methods on `D/G`; `POST D/_bulk`; `GET D/`, `D/_cat/indices` |
| Search-proxy Lambda role | `proxy-read-only` | `grantIndexRead(role, P, ...G)` | `GET`/`HEAD` on `D/`, `D/P`, `D/G`; `POST` on `D/P/_search`, `D/G/_search` |
| Serve runtime role | `serve-read-only` | `grantIndexRead(role, P, ...G)` | same |
| Namespace-deletion `DeleteSources` role | `ns-del-graphrag`: describe + delete on `chunk_*`, `topic_*`, `statement_*` | `grantIndexDelete(role, ...G)` | `HEAD`/`DELETE` on `D/<one G index>` only |
| Ontology API-proxy Lambda role | `aoss:BatchGetCollection` | `grantHealthCheck(role)` | `GET D/_cluster/health` |

`infra/test/constructs/cn/opensearch-domain.test.ts` evaluates 59 method-and-path cases against these statements, allowed and refused, per role.

How this compares with the serverless policies it replaces:

- Same or narrower: readers are read-only; `DeleteSources` reaches only GraphRAG indexes, one at a time, and nothing below them; writers are held to their own index families for every request whose path names the index. The serverless writer policies cover every index of the collection; here the ontology and metric writers cannot touch GraphRAG indexes and kg-build cannot touch ontology indexes through path-addressed requests.
- Not reproduced, limit 1: `POST /_bulk` carries its index names in the body (doc: `ac.html` "Advanced options and API considerations"). A writer can therefore write or delete documents in any index through `_bulk`. It cannot create or delete an index outside its patterns.
- Not reproduced, limit 2: a search body can read another index (a `terms` lookup). Index patterns on readers reduce accidents; they are not isolation between readers. Both reader roles are entitled to every COA index anyway.
- Unverified: which string the service evaluates for a path with a comma or a percent-encoded character (§9 item 6).

Do not put a delete-index grant and another grant on the same role: its `Deny` on everything below an index would cancel the other grant.

Why not fine-grained access control: it would close limits 1 and 2, which COA does not rely on, and needs a custom resource Lambda inside the VPC that calls the security REST API as the master role on every deploy.

## 5. What the managed domain made unnecessary (removed from the stacks)

| Resource / statement | File |
|---|---|
| Encryption policy, network policy, collection group, collection; context `aoss_min_ocu`, `aoss_max_ocu` | `storage-stack.ts` |
| `aoss-data` and `aoss` interface endpoints; `aoss_vpc_endpoint_id`; AZ lookup | — |
| `aoss:APIAccessAll` ×7 | `ontology-stack.ts`; `metric-service-stack.ts`; `sources-stack.ts`; `serve-stack.ts`; `namespace-deletion-pipeline.ts` |
| `CfnAccessPolicy` ×6: `ontology-oss`, `metric-data-access`, `src-ingestion-access`, `proxy-read-only`, `serve-read-only`, `ns-del-graphrag` | `ontology-stack.ts`; `metric-service-stack.ts`; `sources-stack.ts`; `serve-stack.ts`; `namespace-deletion-pipeline.ts` |
| `aoss:BatchGetCollection` (`HealthCheckBatchGetCollection`) | `ontology-stack.ts` |
| `aossName()` calls for policy names | with the policies above |

Still needed: the three SSM parameters (§2), `network.aossSecurityGroup` (§6), the search-proxy Lambda (§7).

Deploy prerequisite: the service-linked role `AWSServiceRoleForAmazonOpenSearchService` must exist before a VPC domain is created (doc: `slr-aos.html`). The construct does not create it (a second creation fails when it already exists). See §9.

## 6. Security-group edges

Every consumer reaches the domain on tcp 443 inside the VPC. The domain's group must admit:

| Source group | Consumers behind it | Rule |
|---|---|---|
| `network.ecsSecurityGroup` | ontology engine, kg-build, graph cleanup | exists on `aossSecurityGroup` (`network-stack.ts`) |
| `network.lambdaSecurityGroup` | metric API and import worker, search proxy, ontology API proxy, namespace-deletion Lambdas | exists on `aossSecurityGroup` (`metric-service-stack.ts`) |
| serve `agentCoreSg` | serve AgentCore runtime (Tier-3 retriever goes direct) | exists on `aossSecurityGroup` (`serve-stack.ts`) |

Recommendation: pass `securityGroup: network.aossSecurityGroup` to the construct. That group exists in every deployment, is attached to nothing else, and carries exactly these three rules, so no stack needs a new rule. Its name and description say "AOSS VPC endpoint" (upstream's); changing them replaces the group, so leave them.

If the construct creates its own group instead, add the three rules with `consumerSecurityGroups` / `allowConnectionsFrom()`.

Egress: all three source groups already allow tcp 443 to the VPC (`ecsSecurityGroup` and `lambdaSecurityGroup` to anywhere, `network-stack.ts`; `agentCoreSg` to the VPC CIDR, `serve-stack.ts`). The domain's group needs no outbound rule.

The MCP runtime does not talk to the vector store; it calls the search proxy by ARN.

## 7. Is the search-proxy Lambda still needed?

It exists because the AgentCore runtime could not call the collection for the hand-written vector search (`serve-stack.ts`). The same runtime already calls the vector store directly for the graphrag Tier-3 retriever, with its own role and its own security group (`serve-stack.ts`).

On a domain the runtime, in VPC mode, signs for `es` with its execution role and connects to the domain's network interfaces. Nothing in that path is specific to Lambda, so the proxy is **not technically required**. Leaving `OPENSEARCH_PROXY_LAMBDA_ARN` unset makes `coa_serve.clients.opensearch` use the direct client with no code change.

The stacks **keep the proxy, wired as upstream wires it**: same resources, only the proxy's IAM and environment differ.

- Both paths are needed anyway: Tier 3 goes direct whatever is decided here. If the direct path from an AgentCore VPC-mode runtime to a VPC domain fails in Ningxia (unverified), keeping the proxy leaves Tier-1/Tier-2 vector search working and isolates the fault to Tier 3.
- The proxy's result cap (50) and query allow-list add no protection once the runtime has direct read access, so removing it later loses nothing.

Once a real deployment confirms the direct path (§9 item 9), the proxy can go: drop `OPENSEARCH_PROXY_LAMBDA_ARN` from the runtime, then the Lambda.

## 8. Index settings and request differences

| Topic | `aoss` | `opensearch` | Evidence |
|---|---|---|---|
| Settings at index creation | `{"index": {"knn": true}}` | `{"index": {"knn": true, "number_of_shards": 1, "auto_expand_replicas": "0-1"}}` | doc (`bp-sharding.html`: the service default is 5 primaries + 1 replica; `handling-errors.html`: a single node cannot place a replica) + local (green on one node; upstream body is yellow) |
| Ontology / metric mapping | explicit `hnsw`/`faiss`/`l2`, method-less fallback if rejected | explicit `hnsw`/`faiss`/`l2` (accepted, engine echoed) | local |
| GraphRAG mapping (`chunk_*`, `topic_*`) | method-less (NEXTGEN rejects `method.engine`) | explicit `hnsw`/`faiss`/`l2` + the settings above | doc (default engine `faiss`, NMSLIB blocked for new indexes from 3.0) + local |
| Space type | `l2` | `l2` (unit-length Titan v2 vectors: same ranking as cosine, same score scale as upstream) | local |
| Document `_id` | assigned by the service | assigned by the node; no client `_id` | local |
| Delete | search ids, delete each, recount | same; no `_delete_by_query` | local |
| Refresh | none issued | none issued; default `refresh_interval` 1 s | local (20 bulk-written documents searchable after 0.90–0.95 s, 8 runs) |
| graphrag-toolkit mode | AOSS mode | AOSS mode kept (`id` field, auto `_id`); the signature differs and `index_exists` is replaced | local, with the real toolkit 3.20.0, in one process and unsigned; the patches in spawned workers are verified by a unit test with the real `run_pipeline` (signing service and index body per worker), not against a node |
| graphrag-toolkit `index_exists` | COA's method-less replacement in the parent; the toolkit's own in build workers (upstream behaviour) | COA's domain replacement in **every** process, including the spawn-started build workers (`worker_patches._worker_init`): creates with the body above, raises if the creation is refused | unit (real spawn) |
| Refused index creation | toolkit logs and continues | raises `RuntimeError`. The toolkit alone would report the index absent and swap in a client that drops every vector without an error (its own body names NMSLIB, which OpenSearch 3.x rejects) | unit, with the real toolkit class |
| `sort` on `_id` (toolkit paging) | works | needs the cluster setting `indices.id_field_data.enabled = true`, the default of OpenSearch 3.9. Not documented for the managed service; §9 item 8 | local |
| Vector write when the node is out of k-NN memory | n/a | HTTP 400; surfaced as `VectorCapacityError` (§3) | local |
| Retry | 429, 5xx | same | — |

Replicas when the domain grows: `auto_expand_replicas: 0-1` gives one replica as soon as there are two data nodes, also for existing indexes. Indexes created before a change of these settings keep what they were created with.

graphrag-toolkit is pinned: `coa_common.opensearch.graphrag_signing` refuses to run against any version other than `graphrag-lexical-graph==3.20.0` when the backend is `opensearch` (`RuntimeError`). Upgrading the toolkit requires re-reading its two client factories and changing `SUPPORTED_GRAPHRAG_VERSION`.

## 9. Checklist: needs a real run

None of these can be established without a domain. Each is a pass/fail check.

| # | Check | Why it is open |
|---|---|---|
| 1 | The service-linked role `AWSServiceRoleForAmazonOpenSearchService` exists in the account before the storage stack deploys (`aws iam get-role --role-name AWSServiceRoleForAmazonOpenSearchService`; create with `aws iam create-service-linked-role --aws-service-name opensearchservice.amazonaws.com`) | the principal name in aws-cn is not verified |
| 2 | The domain creates with `OpenSearch_3.9`, `t3.medium.search`, `gp3`, `Policy-Min-TLS-1-2-PFS-2023-10`, encryption at rest with the service key | Nothing local validates the TLS policy name or the engine version for aws-cn (`cfn-lint` accepts made-up values for both; the aws-cn developer guide shows only the 2019 policy). Fallbacks, both props: `tlsSecurityPolicy: "Policy-Min-TLS-1-2-2019-07"`; `engineVersion: "OpenSearch_2.19"` or the highest version `aws opensearch list-versions` returns in Ningxia (on 2.x the explicit Faiss mapping is still valid) |
| 3 | `DomainEndpoint` of the VPC domain is the `vpc-…` host and resolves inside the VPC | attribute behaviour for VPC domains |
| 4 | A request signed for `es` by a consumer role is accepted; an unsigned request from an admitted security group gets 403 | IAM cannot be exercised locally |
| 5 | Identity-policy paths match what the service evaluates: `GET /` (root is granted as `D` and `D/`), `POST /_bulk`, `GET /_cat/indices`, `POST /<index>/_search`, `HEAD`/`DELETE /<index>`, `GET /_cluster/health` | the exact resource string for the empty path and for `_`-prefixed paths is documented only by example |
| 6 | Negative cases: a reader gets 403 on `PUT /<index>` and `POST /<index>/_doc`; `DeleteSources` gets 403 on an ontology index, on `DELETE /chunk_<t>,<ontology index>`, on the same with `%2C`, and on `DELETE /chunk_*`; a writer gets 403 on `PUT /_cluster/settings`; a role outside the deployment that holds `es:*` gets 403 from inside the VPC; a listed operator is admitted | negative side of §4; the resource string the service evaluates for comma lists and encoded characters is not documented |
| 7 | A new index reports `number_of_shards: 1`, `number_of_replicas: 0` and the cluster is green on one node (system indexes may stay yellow) | `auto_expand_replicas` is a standard index setting; not confirmed on the managed service |
| 8 | `GET /_cluster/settings?include_defaults=true` shows `indices.id_field_data.enabled: true`, and paginated searches sorted on `_id` succeed (kg-build, graph cleanup, Tier-3 retriever) | the deployment requires this setting. Default `true` in OpenSearch 3.9; not documented for the managed service. If it is `false`: `PUT /_cluster/settings {"persistent": {"indices.id_field_data.enabled": true}}`; if the service refuses that, the fallback is to sort COA's two `paginated_search` replacements and the availability probe on `id.keyword` (verified locally to work on the documents AOSS mode writes), a code change |
| 9 | The serve AgentCore runtime reaches the domain directly (a Tier-3 `traversal` query returns results), and the search proxy reaches it (a Tier-1 vector search returns results) | not verified before a first deployment |
| 10 | Document ingestion end to end with `BUILD_NUM_WORKERS` > 1 (the stack sets 4): the scan completes; `chunk_<tenant>` and `topic_<tenant>` have the explicit Faiss mapping, one shard, and a **non-zero document count that matches the chunks and topics extracted**; then graph cleanup deletes them | the build stage writes vectors from spawn-started workers. Their patches are proved per worker by a unit test, not against a signed domain. A zero count with a successful scan would mean vectors were dropped. Stop-gap if it fails: `BUILD_NUM_WORKERS=1` on the kg-build task (in-process, verified), at the cost of throughput |
| 11 | `KNNGraphMemoryUsage` after the evaluation data set is loaded stays below the 1 GiB graph budget of `t3.medium.search`; `circuit_breaker_triggered` is false; the shard count stays below about 50; no `circuit_breaking_exception` during bulk ingest | sizing in §3 is an estimate; the budget is a hard ceiling for writes |
| 12 | `/system-health` reports `opensearch: ok` **and `ontologyInduction.vectorStore: ok`** | two code paths: the engine's own readiness probe is a different request from the Lambda's |
| 13 | Destroy: with `removalPolicy` DESTROY the domain deletes; the domain's network interfaces are released before the VPC is deleted | deletion ordering |

## 10. Files

| File | Role |
|---|---|
| `libs/common/src/coa_common/vector_store.py` | signing service, endpoint check, index settings, health probe |
| `libs/common/src/coa_common/opensearch/client.py` | shared client: signing service, endpoint check, settings per backend |
| `libs/common/src/coa_common/opensearch/graphrag_signing.py` | graphrag-toolkit signer patch, pinned to 3.20.0 |
| `packages/context-manager/lambda/aoss-search-proxy/index.py` | search proxy: same helpers as the shared client |
| `packages/ontology-engine/src/coa_ontology/api_proxy_handler.py` | system health through `vector_store_status` |
| `infra/lib/constructs/cn/opensearch-domain.ts` | the domain, grants, environment |
| `packages/sources/src/coa_sources/documents/kg_build/vector_patches.py` | `apply_vector_store_patches()`: signing and `index_exists` for a domain, per process |
| `packages/sources/src/coa_sources/documents/kg_build/worker_patches.py` | worker initializer calls `apply_vector_store_patches()` |
| `packages/sources/src/coa_sources/documents/kg_build/graph_build.py` | serverless index body from `graphrag_index_body`; `_patch_graphrag_vector_signing()` called in `_setup_graphrag` |
| `packages/sources/src/coa_sources/documents/kg_build/graph_cleanup.py` | `_patch_graphrag_vector_signing(allow_create=False)` called in `main` |
| `packages/ontology-engine/src/coa_ontology/stores/opensearch_vector.py` | index dimension from `index_dimensions()`; on a domain, the readiness probe is one `HEAD /<index prefix>-readiness-probe` (an index name the engine's grant `<index prefix>-*` admits; nothing is created) instead of ensuring the default namespace's index |
| `packages/context-manager/src/coa_serve/lexical/baseline_retriever.py` | `patch_graphrag_vector_signing()` called in `_get_engine` |

Every process that uses the toolkit's vector store, and where it is patched on a domain:

| Process | Patched by |
|---|---|
| kg-build task, parent process | `_setup_graphrag` → `_patch_graphrag_vector_signing()` |
| kg-build build-stage and extraction workers (`run_pipeline`, spawn, `BUILD_NUM_WORKERS`) | `worker_patches._worker_init` → `apply_vector_store_patches()` |
| graph-cleanup task (single process; the toolkit runs its delete pipeline with one worker) | `main` → `_patch_graphrag_vector_signing(allow_create=False)` |
| serve runtime, Tier-3 retriever (in-process, read-only stores) | `_get_engine` → `patch_graphrag_vector_signing()` |

`run_pipeline` is the toolkit's only process pool (`indexing/utils/pipeline_utils.py`); no COA code starts another process that touches the vector store.

The `aoss://<host>` URI that kg-build, graph cleanup and `coa_serve/clients/factory.py` hand to graphrag-toolkit is unchanged on a domain: the toolkit uses the scheme to select its OpenSearch factory and strips it.
