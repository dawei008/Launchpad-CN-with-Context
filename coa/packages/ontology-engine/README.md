# Ontology Engine

Automated induction of OWL 2 ontologies from relational schemas and
unstructured documents. Grounds against foundational ontologies
(Schema.org, Dublin Core, PROV-O, FOAF, FIBO) via vector similarity
(Amazon Bedrock Cohere Embed v4). Uses large language models
(Amazon Bedrock Claude) for concept extraction, alignment, and
rigor-style generate/judge induction. Persists ontologies and
embeddings in Neptune Database + an OpenSearch Service domain.

**Data model:** see [`docs/ontology-data-model.md`](docs/ontology-data-model.md)
for the RDF/OWL terminology (including reification and RDF-star), how a
relational schema is represented, where metadata lives, and the tradeoffs of
that design.

## Layout

    packages/ontology-engine/
    ├── src/coa_ontology/
    │   ├── main.py                      FastAPI service entry
    │   ├── induce_catalog.py            induction driven by data-catalog datasources
    │   ├── proposals.py                 proposal review workflow
    │   ├── dynamo_store.py              DynamoDB single-table store
    │   ├── bedrock_embeddings.py        direct Bedrock embedding client
    │   ├── catalog/                     ontology and embedding CRUD
    │   ├── inducer/                     induction pipelines
    │   │   ├── routers/                 /induce/unstructured endpoint
    │   │   ├── services/                pipeline, LLM, embedding clients
    │   │   └── strategies/              pluggable induction strategies
    │   │       ├── table_to_ontology.py embedding-based matching
    │   │       └── rigor_ontology.py    RIGOR Gen-LLM + Judge-LLM
    │   └── validation/                  three-tier validation (HermiT, OntoQA, OoPS!)
    └── tests/
        ├── unit/                        mocked, no live AWS (pytest.mark.unit)
        └── fixtures/
            └── data-catalog/            OpenMetadata-compatible mock catalog service

## Induction strategies

`table_to_ontology` (default) — embed each column name, vector-search
against grounding-ontology class and property embeddings, emit matches
at configurable similarity thresholds. One OWL class per table; columns
become datatype properties (object properties for foreign keys).

`rigor_ontology` — implements
[Retrieval-Augmented Generation of Ontologies from Relational
Databases](https://arxiv.org/abs/2506.01232) (Nayyeri et al., 2025). For
each table in FK topological order, retrieve related classes and
properties from the growing core ontology via embedding similarity,
call a generator LLM to produce an OWL fragment (Turtle), then call a
judge LLM to review and refine. Merge the refined fragment into the
core ontology. Finishes with a novelty check that separates matched
from novel terms.

## Unstructured induction (v0)

Induces an OWL 2 ontology directly from an unstructured lexical knowledge
graph in Neptune Database (entities, facts, and topics produced by the
document-ingestion pipeline) rather than from a relational schema. The
backend services live under `inducer/unstructured/`; the API + orchestration
wiring exposes them as a job-based HTTP endpoint that mirrors the structured
`/induce` surface.

### Calling the API

Start a job (returns `202 Accepted` + a `job_id`):

    POST /induce/unstructured/
    {
        "namespace": "default",
        "name": "my-ontology",
        "graph_arn": "neptune-db",
        "ontology_uri_prefix": "http://coa.amazon.com/namespace/default/ontology/my-ontology",
        "description_mode": "schema",
        "include_individuals": false,
        "entailment_enabled": false
    }

Poll and list jobs:

    GET /induce/unstructured/jobs            # list jobs in a namespace
    GET /induce/unstructured/jobs/{job_id}   # poll a single job

On success the worker writes an `OntologyProposals` record tagged
`source_type=UNSTRUCTURED`. Review and accept it through the existing,
source-type-agnostic proposal endpoint:

    POST /ontology/proposals/{id}/accept

### Stage progression

A job moves through these statuses:

    pending → querying_neptune → sampling → generating_descriptions
        → resolving_iris → applying_rules → entailment → serializing
        → storing → completed → failed

`applying_rules` covers alignment and axiom proposal (the class normalizer's
`skos:closeMatch` bands are the only alignment v0 emits). `entailment` is
reported for API-contract stability but is a pass-through in v0 (see below).
There is no validation stage in v0. The orchestrator emits stages through `serializing`; the worker thread
owns the terminal `storing` / `completed` / `failed` transitions.

### v0 limitations

v0 is intentionally incomplete in four areas. These are known gaps, not bugs;
the first three are also surfaced at runtime in the job's
`InductionReport.warnings` list so they show up in the API response, not just
here.

1. **Sparse `owl:DatatypeProperty` output.** ~84% of `__Fact__` nodes on the
   dev graph encode the complement inline in the `value` string with no
   `__OBJECT__` edge, so Rule 4 (`induce_datatype_properties`) sees no SPC
   facts and emits few or zero datatype properties.
2. **No cross-run normalizer persistence.** The `ClassNormalizer` rebuilds an
   in-memory class-embedding index on every run, so later batches do not yet
   reuse earlier runs' IRIs.
3. **No hierarchy axioms.** The `entailment` stage is a pass-through and emits
   zero `rdfs:subClassOf` / `owl:equivalentClass` / `owl:disjointWith` axioms.
   The only alignment triples come from the class normalizer's
   `skos:closeMatch` bands.
4. **No SHACL / HermiT validation.** Tier 1/2/3 validation (HermiT, OntoQA,
   OoPS!) is not invoked, so proposals are stored without conformance checks.
   The validation framework (`validation/`) is its own subsystem, wired in
   separately rather than by a single deferred induction task.

## Backend

One backend, with no setting that selects another: Neptune Database for the
graph, an OpenSearch Service domain for vector search
(`docs/cn/interfaces/vector-store.md`). Namespace registry rows and
the readiness answer record it under the name `opensearch_neptune`.

The embedding model and the language models are reached through the
deployment's OpenAI-compatible model gateway (`coa_common.llm`,
`docs/cn/interfaces/model-provider.md`). `bedrock_embeddings.py` is an adapter
over `OpenAICompatEmbedder`, and no code in this package calls Amazon Bedrock.

## Quick start

Set the variables of the Configuration section below, then from the monorepo root:

    uv run --package coa-ontology uvicorn \
        coa_ontology.main:app --port 8080

## Tests

Unit tests (no live AWS required):

    uv run pytest packages/ontology-engine -m unit -v

The `tests/fixtures/data-catalog/` directory contains a standalone
OpenMetadata-compatible mock catalog. See its `README.md` for standalone use.

## Configuration

Runtime environment variables:

| Variable | Purpose |
|---|---|
| `NDB_ENDPOINT`, `OSS_ENDPOINT` | Neptune DB + OpenSearch |
| `DYNAMODB_TABLE` | Single-table store for jobs and proposals |
| `BEDROCK_REGION`, `BEDROCK_EMBED_MODEL_ID` | Embedding model config |
| `LLM_MODEL_ID`, `LLM_REGION` | LLM config (RIGOR strategy and document induction) |
| `DATA_CATALOG_URL` | URL of the data-catalog service (default `http://localhost:8003`) |

## References

- [OWL 2 Profiles](https://www.w3.org/TR/owl2-profiles/) (QL, RL, EL)
- [R2RML — RDB to RDF Mapping Language](https://www.w3.org/TR/r2rml/)
- [SKOS Simple Knowledge Organization System](https://www.w3.org/TR/skos-reference/)
- [Cohere Embed v4 on Amazon Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/models-supported.html)
- Nayyeri et al., [RIGOR: Retrieval-Augmented Generation of Ontologies](https://arxiv.org/abs/2506.01232), 2025
- Sequeda et al., [A Benchmark to Understand the Role of Knowledge Graphs on LLM's Accuracy for QA on Enterprise SQL Databases](https://arxiv.org/abs/2311.07509), 2023
- Tartir et al., OntoQA: Metric-Based Ontology Quality Analysis, 2005
- Poveda-Villalón et al., OOPS! (OntOlogy Pitfall Scanner), 2014
