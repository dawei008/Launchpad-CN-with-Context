/**
 * @public
 * @enum
 */
export declare const PrincipalType: {
    /**
     * A non-human agent identity (e.g. a service or automation).
     */
    readonly AGENT: "Agent";
    /**
     * A group of users; the grant applies to all members.
     */
    readonly GROUP: "Group";
    /**
     * An individual user identity.
     */
    readonly USER: "User";
};
/**
 * @public
 */
export type PrincipalType = (typeof PrincipalType)[keyof typeof PrincipalType];
/**
 * @public
 * @enum
 */
export declare const TimeGrain: {
    /**
     * Daily granularity.
     */
    readonly DAY: "DAY";
    /**
     * Monthly granularity.
     */
    readonly MONTH: "MONTH";
    /**
     * Quarterly granularity.
     */
    readonly QUARTER: "QUARTER";
    /**
     * Weekly granularity.
     */
    readonly WEEK: "WEEK";
    /**
     * Yearly granularity.
     */
    readonly YEAR: "YEAR";
};
/**
 * @public
 */
export type TimeGrain = (typeof TimeGrain)[keyof typeof TimeGrain];
/**
 * @public
 * @enum
 */
export declare const SqlDialect: {
    /**
     * Databricks SQL dialect.
     */
    readonly DATABRICKS: "DATABRICKS";
    /**
     * MySQL SQL dialect.
     */
    readonly MYSQL: "MYSQL";
    /**
     * PostgreSQL SQL dialect.
     */
    readonly POSTGRESQL: "POSTGRESQL";
    /**
     * Amazon Redshift SQL dialect.
     */
    readonly REDSHIFT: "REDSHIFT";
    /**
     * Snowflake SQL dialect.
     */
    readonly SNOWFLAKE: "SNOWFLAKE";
    /**
     * Trino SQL dialect.
     */
    readonly TRINO: "TRINO";
};
/**
 * @public
 */
export type SqlDialect = (typeof SqlDialect)[keyof typeof SqlDialect];
/**
 * @public
 * @enum
 */
export declare const WarningSeverity: {
    /**
     * Blocking issue: the metric is rejected at create/update. This includes
     * SQL accepted by neither the persistence gate nor serve-time firewall,
     * an unapproved source, and a provably absent declared source table.
     */
    readonly ERROR: "ERROR";
    /**
     * Informational, non-blocking notice.
     */
    readonly INFO: "INFO";
    /**
     * Warning-level issue; non-fatal but should be reviewed.
     */
    readonly WARNING: "WARNING";
};
/**
 * @public
 */
export type WarningSeverity = (typeof WarningSeverity)[keyof typeof WarningSeverity];
/**
 * @public
 * @enum
 */
export declare const ExportFormat: {
    readonly INLINE: "inline";
    readonly S3: "s3";
};
/**
 * @public
 */
export type ExportFormat = (typeof ExportFormat)[keyof typeof ExportFormat];
/**
 * @public
 * @enum
 */
export declare const ImportJobStatus: {
    readonly COMPLETED: "COMPLETED";
    readonly FAILED: "FAILED";
    readonly IN_PROGRESS: "IN_PROGRESS";
};
/**
 * @public
 */
export type ImportJobStatus = (typeof ImportJobStatus)[keyof typeof ImportJobStatus];
/**
 * @public
 * @enum
 */
export declare const AgentAccessOrigin: {
    /**
     * Opened with OpenNamespaceToAgents by a signed-in person; `openedBy` is that person.
     */
    readonly CONSOLE: "CONSOLE";
    /**
     * Opened by an operator of the deployment, outside this API; `openedBy` is
     * what that operator stated.
     */
    readonly OPERATOR: "OPERATOR";
};
/**
 * @public
 */
export type AgentAccessOrigin = (typeof AgentAccessOrigin)[keyof typeof AgentAccessOrigin];
/**
 * @public
 * @enum
 */
export declare const NamespaceStatus: {
    /**
     * The namespace is active and accepting reads and writes.
     */
    readonly ACTIVE: "ACTIVE";
    /**
     * The namespace is archived and read-only; mutations are rejected.
     */
    readonly ARCHIVED: "ARCHIVED";
    /**
     * The namespace and its resources have been fully deleted.
     */
    readonly DELETED: "DELETED";
    /**
     * The deletion pipeline failed; the namespace may be partially deleted.
     */
    readonly DELETE_FAILED: "DELETE_FAILED";
    /**
     * Deletion pipeline is running (async cleanup of child resources in
     * progress). Set immediately when DELETE /namespaces/{id} is accepted;
     * cleared to DELETED on success or DELETE_FAILED on error.
     */
    readonly DELETING: "DELETING";
};
/**
 * @public
 */
export type NamespaceStatus = (typeof NamespaceStatus)[keyof typeof NamespaceStatus];
/**
 * @public
 * @enum
 */
export declare const VkgHealthStatus: {
    /**
     * A task is running but its container health check is failing, so the
     * service cannot answer queries (e.g. the published R2RML/schema could not
     * be loaded). Distinct from UNAVAILABLE, which means no task is running.
     */
    readonly DEGRADED: "DEGRADED";
    /**
     * Running and able to translate queries.
     */
    readonly HEALTHY: "HEALTHY";
    /**
     * The service is starting up (deployment in progress); expected to become HEALTHY shortly.
     */
    readonly PROVISIONING: "PROVISIONING";
    /**
     * The service exists but is not currently serving (no running task).
     */
    readonly UNAVAILABLE: "UNAVAILABLE";
    /**
     * Not deployed yet, or the state could not be determined.
     */
    readonly UNKNOWN: "UNKNOWN";
};
/**
 * @public
 */
export type VkgHealthStatus = (typeof VkgHealthStatus)[keyof typeof VkgHealthStatus];
/**
 * @public
 * @enum
 */
export declare const IngestJobState: {
    /**
     * The ingest job finished successfully.
     */
    readonly COMPLETED: "completed";
    /**
     * Ingest finished writing; waiting for the just-written embeddings to
     * become searchable in the (eventually-consistent) vector index before
     * the job is reported COMPLETED.
     */
    readonly EMBEDDINGS_SYNC: "embeddings_sync";
    /**
     * The ingest job failed.
     */
    readonly FAILED: "failed";
    /**
     * The ingest job is queued and has not started yet.
     */
    readonly PENDING: "pending";
    /**
     * The ingest job is currently running.
     */
    readonly RUNNING: "running";
};
/**
 * @public
 */
export type IngestJobState = (typeof IngestJobState)[keyof typeof IngestJobState];
/**
 * @public
 * @enum
 */
export declare const GraphVertexKind: {
    /**
     * An annotation property (metadata such as labels or comments).
     */
    readonly ANNOTATION_PROPERTY: "annotation-property";
    /**
     * A blank (anonymous) node.
     */
    readonly BLANK_NODE: "blank-node";
    /**
     * An OWL/RDFS class.
     */
    readonly CLASS: "class";
    /**
     * A datatype property (relates individuals to literal values).
     */
    readonly DATATYPE_PROPERTY: "datatype-property";
    /**
     * A literal value node.
     */
    readonly LITERAL: "literal";
    /**
     * An object property (relates individuals to individuals).
     */
    readonly OBJECT_PROPERTY: "object-property";
    /**
     * The ontology header node itself.
     */
    readonly ONTOLOGY: "ontology";
    /**
     * A property of unspecified kind.
     */
    readonly PROPERTY: "property";
    /**
     * A vertex whose kind could not be determined.
     */
    readonly UNKNOWN: "unknown";
};
/**
 * @public
 */
export type GraphVertexKind = (typeof GraphVertexKind)[keyof typeof GraphVertexKind];
/**
 * @public
 * @enum
 */
export declare const OntologyFileFormat: {
    /**
     * JSON-LD (file-extension spelling).
     */
    readonly JSONLD: "jsonld";
    /**
     * JSON-LD.
     */
    readonly JSON_LD: "json-ld";
    /**
     * OWL in RDF/XML.
     */
    readonly OWL_XML: "owl-xml";
    /**
     * RDF/XML (media-type spelling).
     */
    readonly RDF_PLUS_XML: "rdf+xml";
    /**
     * RDF/XML.
     */
    readonly RDF_XML: "rdf-xml";
    /**
     * Turtle (file-extension spelling).
     */
    readonly TTL: "ttl";
    /**
     * Turtle.
     */
    readonly TURTLE: "turtle";
    /**
     * RDF/XML (short spelling).
     */
    readonly XML: "xml";
};
/**
 * @public
 */
export type OntologyFileFormat = (typeof OntologyFileFormat)[keyof typeof OntologyFileFormat];
/**
 * @public
 * @enum
 */
export declare const OntologyType: {
    /**
     * A foundational (upper / reference) ontology.
     */
    readonly FOUNDATIONAL: "foundational";
    /**
     * An ontology induced from data sources (e.g. tables).
     */
    readonly INDUCED: "induced";
    /**
     * An ontology created manually by a user.
     */
    readonly USER_CREATED: "user_created";
    /**
     * An ontology file a user uploaded (the web app's upload flow).
     */
    readonly USER_UPLOADED: "user_uploaded";
};
/**
 * @public
 */
export type OntologyType = (typeof OntologyType)[keyof typeof OntologyType];
/**
 * @public
 * @enum
 */
export declare const ProposalStatus: {
    /**
     * The proposal was accepted and merged successfully.
     */
    readonly ACCEPTED: "accepted";
    /**
     * In-flight state: a worker is merging the accepted ontology into the namespace.
     */
    readonly ACCEPTING: "accepting";
    /**
     * An accept ran but a pipeline step exhausted its retries. ``acceptError``
     * names the failing step. Terminal for that attempt, but the proposal stays
     * re-acceptable: the pipeline is idempotent, so re-submitting
     * ``AcceptProposal`` after fixing the cause converges.
     */
    readonly ACCEPT_FAILED: "accept_failed";
    /**
     * The proposal was cancelled.
     */
    readonly CANCELLED: "cancelled";
    /**
     * In-flight state following ``accepting``: the ontology is merged and the
     * worker is waiting for the embeddings it wrote to become searchable in the
     * eventually-consistent vector index.
     */
    readonly EMBEDDINGS_SYNC: "embeddings_sync";
    /**
     * Induction or acceptance failed.
     */
    readonly FAILED: "failed";
    /**
     * First in-flight state: induction triggered, a worker is building the ontology.
     */
    readonly INDUCING: "inducing";
    /**
     * The ontology finished building and the proposal awaits review.
     */
    readonly PENDING: "pending";
    /**
     * The proposal was rejected by a reviewer.
     */
    readonly REJECTED: "rejected";
    /**
     * The proposal's Turtle/R2RML content was revised by the user.
     */
    readonly UPDATED: "updated";
};
/**
 * @public
 */
export type ProposalStatus = (typeof ProposalStatus)[keyof typeof ProposalStatus];
/**
 * @public
 * @enum
 */
export declare const IncludeMode: {
    /**
     * Synonym for `report`.
     */
    readonly FULL: "full";
    /**
     * Return the full induction report including every entry in `report.matches`.
     * May exceed the 6MB response cap on large inductions — intended for
     * debugging, not for polling.
     */
    readonly REPORT: "report";
};
/**
 * @public
 */
export type IncludeMode = (typeof IncludeMode)[keyof typeof IncludeMode];
/**
 * @public
 * @enum
 */
export declare const MatchType: {
    /**
     * An ambiguous match requiring review.
     */
    readonly AMBIGUOUS: "ambiguous";
    /**
     * An exact match to an existing concept.
     */
    readonly EXACT: "exact";
    /**
     * A high-confidence match to an existing concept.
     */
    readonly HIGH_CONFIDENCE: "high_confidence";
    /**
     * No match found — a novel concept was created.
     */
    readonly NOVEL: "novel";
};
/**
 * @public
 */
export type MatchType = (typeof MatchType)[keyof typeof MatchType];
/**
 * @public
 * @enum
 */
export declare const InductionSourceType: {
    /**
     * A document-to-table bridge run (`bridge_to_tables` strategy) over an
     * accepted ontology. Its result is a pending proposal (or none on a dry
     * run); `bridgeReport.proposalId` names it.
     */
    readonly BRIDGE: "BRIDGE";
    /**
     * A structured (table-to-ontology) induction run.
     */
    readonly STRUCTURED: "STRUCTURED";
    /**
     * An unstructured (knowledge-graph-to-ontology) induction run.
     */
    readonly UNSTRUCTURED: "UNSTRUCTURED";
};
/**
 * @public
 */
export type InductionSourceType = (typeof InductionSourceType)[keyof typeof InductionSourceType];
/**
 * @public
 * @enum
 */
export declare const InductionJobStatus: {
    /**
     * Unstructured stage: applying induction rules.
     */
    readonly APPLYING_RULES: "applying_rules";
    /**
     * Building the induced ontology.
     */
    readonly BUILDING_ONTOLOGY: "building_ontology";
    /**
     * The induction job finished successfully.
     */
    readonly COMPLETED: "completed";
    /**
     * Unstructured stage: running entailment/reasoning.
     */
    readonly ENTAILMENT: "entailment";
    /**
     * The induction job failed.
     */
    readonly FAILED: "failed";
    /**
     * Fetching data source metadata (schema, constraints, relationships).
     */
    readonly FETCHING_METADATA: "fetching_metadata";
    /**
     * Unstructured stage: generating concept descriptions.
     */
    readonly GENERATING_DESCRIPTIONS: "generating_descriptions";
    /**
     * Generating embeddings for matching.
     */
    readonly GENERATING_EMBEDDINGS: "generating_embeddings";
    /**
     * Loading the existing ontologies to ground against.
     */
    readonly LOADING_GROUNDING_ONTOLOGIES: "loading_grounding_ontologies";
    /**
     * Matching induced concepts against grounding ontologies.
     */
    readonly MATCHING: "matching";
    /**
     * The job is queued and has not started.
     */
    readonly PENDING: "pending";
    /**
     * Unstructured stage: querying the Neptune knowledge graph.
     */
    readonly QUERYING_NEPTUNE: "querying_neptune";
    /**
     * Unstructured stage: resolving concept IRIs.
     */
    readonly RESOLVING_IRIS: "resolving_iris";
    /**
     * Bridge job (`bridge_to_tables` strategy) in progress. The current step
     * is in the job's `progress` field. A bridge job goes
     * pending → running → completed | failed.
     */
    readonly RUNNING: "running";
    /**
     * Unstructured stage: sampling graph data.
     */
    readonly SAMPLING: "sampling";
    /**
     * Unstructured stage: serializing the induced ontology.
     */
    readonly SERIALIZING: "serializing";
    /**
     * Persisting the induced ontology and proposal.
     */
    readonly STORING: "storing";
};
/**
 * @public
 */
export type InductionJobStatus = (typeof InductionJobStatus)[keyof typeof InductionJobStatus];
/**
 * @public
 * @enum
 */
export declare const ProposalValidationSeverity: {
    /**
     * An error-level finding.
     */
    readonly ERROR: "error";
    /**
     * An informational finding.
     */
    readonly INFO: "info";
    /**
     * A warning-level finding.
     */
    readonly WARNING: "warning";
};
/**
 * @public
 */
export type ProposalValidationSeverity = (typeof ProposalValidationSeverity)[keyof typeof ProposalValidationSeverity];
/**
 * @public
 * @enum
 */
export declare const ProposalValidationTier: {
    /**
     * Tier 1: blocking validators (findings block acceptance).
     */
    readonly TIER1_BLOCKING: "tier1_blocking";
    /**
     * Tier 2: scoring validators (findings contribute to a quality score).
     */
    readonly TIER2_SCORING: "tier2_scoring";
    /**
     * Tier 3: review validators (findings surfaced for human review).
     */
    readonly TIER3_REVIEW: "tier3_review";
};
/**
 * @public
 */
export type ProposalValidationTier = (typeof ProposalValidationTier)[keyof typeof ProposalValidationTier];
/**
 * @public
 * @enum
 */
export declare const ProposalValidationJobStatus: {
    /**
     * The validation job finished successfully.
     */
    readonly COMPLETED: "completed";
    /**
     * The validation job failed.
     */
    readonly FAILED: "failed";
    /**
     * The validation job is queued and has not started.
     */
    readonly PENDING: "pending";
    /**
     * The validation job is running.
     */
    readonly RUNNING: "running";
};
/**
 * @public
 */
export type ProposalValidationJobStatus = (typeof ProposalValidationJobStatus)[keyof typeof ProposalValidationJobStatus];
/**
 * @public
 * @enum
 */
export declare const GroundingMode: {
    /**
     * Default — always defers to the LLM reranker for domain verification.
     */
    readonly ENHANCED: "ENHANCED";
    /**
     * Grounding disabled — induced classes are never aligned to existing ontologies.
     */
    readonly NONE: "NONE";
    /**
     * Auto-grounds exact-name matches against existing ontologies.
     */
    readonly STANDARD: "STANDARD";
};
/**
 * @public
 */
export type GroundingMode = (typeof GroundingMode)[keyof typeof GroundingMode];
/**
 * @public
 * @enum
 */
export declare const InductionStrategy: {
    /**
     * Document-to-table bridge, run on its own on the namespace's already
     * accepted ontology named by `ontologyUriPrefix`. Links document-induced
     * classes to table and column classes and proposes document-derived
     * definitions for those tables and columns. Needs an accepted table
     * ontology with R2RML mappings into which a document induction was also
     * accepted (the same ontology). Writes nothing itself: the completed job
     * names a pending proposal (`bridgeReport.proposalId`) holding the touched
     * tables with their new definitions, which is reviewed and accepted like
     * any other proposal. `datasourceIds` is ignored; send an empty list.
     * Returns a `jobId` to poll with GetInductionJob.
     */
    readonly BRIDGE_TO_TABLES: "bridge_to_tables";
    /**
     * The RIGOR ontology induction strategy. Available only for namespaces
     * whose language has the primary subtag `en`; any other namespace is
     * rejected with a validation error before a job starts.
     */
    readonly RIGOR_ONTOLOGY: "rigor_ontology";
    /**
     * Structured strategy: induce an ontology directly from relational table schemas.
     */
    readonly TABLE_TO_ONTOLOGY: "table_to_ontology";
    /**
     * Unstructured strategy: induce an ontology from a lexical knowledge graph.
     */
    readonly UNSTRUCTURED_LEXICAL_GRAPH: "unstructured_lexical_graph";
};
/**
 * @public
 */
export type InductionStrategy = (typeof InductionStrategy)[keyof typeof InductionStrategy];
/**
 * @public
 * @enum
 */
export declare const RoleScope: {
    /**
     * The role applies within a single namespace.
     */
    readonly NAMESPACE: "NAMESPACE";
    /**
     * The role applies platform-wide, across all namespaces.
     */
    readonly PLATFORM: "PLATFORM";
};
/**
 * @public
 */
export type RoleScope = (typeof RoleScope)[keyof typeof RoleScope];
/**
 * @public
 * @enum
 */
export declare const SourceStatus: {
    /**
     * Async bulk approve worker failed; client may retry by calling
     * ApproveSource again (database sources only)
     */
    readonly APPROVAL_FAILED: "APPROVAL_FAILED";
    /**
     * All tables reviewed and approved (database sources only)
     */
    readonly APPROVED: "APPROVED";
    /**
     * Bulk approve in progress — async worker is writing DataZone revisions
     * (database sources only)
     */
    readonly APPROVING: "APPROVING";
    /**
     * Processing completed successfully (document sources)
     */
    readonly COMPLETED: "COMPLETED";
    /**
     * Fully deleted
     */
    readonly DELETED: "DELETED";
    /**
     * Deletion failed
     */
    readonly DELETE_FAILED: "DELETE_FAILED";
    /**
     * Deletion in progress
     */
    readonly DELETING: "DELETING";
    /**
     * AI metadata enrichment in progress (database sources only)
     */
    readonly ENRICHING: "ENRICHING";
    /**
     * Enrichment complete, awaiting human review (database sources only)
     */
    readonly PENDING_REVIEW: "PENDING_REVIEW";
    /**
     * Source registered, pipeline not yet started
     */
    readonly REGISTERED: "REGISTERED";
    /**
     * Bulk reject completed — the source and all its tables/columns are
     * rejected. Terminal: no further review transitions are allowed; the
     * steward must re-onboard a new source (database sources only)
     */
    readonly REJECTED: "REJECTED";
    /**
     * Bulk reject in progress — async worker is writing DataZone revisions
     * (database sources only)
     */
    readonly REJECTING: "REJECTING";
    /**
     * Async bulk reject worker failed; client may retry by calling
     * RejectSource again (database sources only)
     */
    readonly REJECTION_FAILED: "REJECTION_FAILED";
    /**
     * A re-scan of an already-APPROVED source detected changes that are
     * awaiting steward review. Distinct from PENDING_REVIEW (initial
     * enrichment) so the UI can show "approved source, N changes to review"
     * and so downstream consumers that gate on APPROVED treat the source as
     * not-currently-approved while its drift is under review. On approve the
     * source returns to APPROVED; on reject it returns to APPROVED unchanged.
     * (database sources only)
     */
    readonly RESCAN_REVIEW: "RESCAN_REVIEW";
    /**
     * Pipeline is running (schema discovery or document ingestion)
     */
    readonly SCANNING: "SCANNING";
    /**
     * LLM entity extraction in progress (document sources only)
     */
    readonly SCANNING_ENTITY_EXTRACTION: "SCANNING_ENTITY_EXTRACTION";
    /**
     * Knowledge graph build in progress (document sources only)
     */
    readonly SCANNING_KG_BUILD: "SCANNING_KG_BUILD";
    /**
     * Processing failed
     */
    readonly SCAN_FAILED: "SCAN_FAILED";
};
/**
 * @public
 */
export type SourceStatus = (typeof SourceStatus)[keyof typeof SourceStatus];
/**
 * @public
 * @enum
 */
export declare const GlueExecutionEngine: {
    /**
     * Execute via Amazon Athena (default).
     */
    readonly ATHENA: "ATHENA";
    /**
     * Execute via Amazon Redshift Serverless `awsdatacatalog` auto-mount.
     */
    readonly REDSHIFT: "REDSHIFT";
};
/**
 * @public
 */
export type GlueExecutionEngine = (typeof GlueExecutionEngine)[keyof typeof GlueExecutionEngine];
/**
 * @public
 * @enum
 */
export declare const DatabaseEngine: {
    /**
     * MySQL database engine.
     */
    readonly MYSQL: "MYSQL";
    /**
     * Oracle database engine.
     */
    readonly ORACLE: "ORACLE";
    /**
     * PostgreSQL database engine.
     */
    readonly POSTGRESQL: "POSTGRESQL";
    /**
     * Amazon Redshift database engine.
     */
    readonly REDSHIFT: "REDSHIFT";
    /**
     * Snowflake database engine.
     */
    readonly SNOWFLAKE: "SNOWFLAKE";
    /**
     * Microsoft SQL Server database engine.
     */
    readonly SQLSERVER: "SQLSERVER";
};
/**
 * @public
 */
export type DatabaseEngine = (typeof DatabaseEngine)[keyof typeof DatabaseEngine];
/**
 * @public
 * @enum
 */
export declare const SparqlAuthMode: {
    /**
     * AWS Signature V4 with the caller's IAM role. No credential secret.
     */
    readonly SIGV4: "sigv4";
};
/**
 * @public
 */
export type SparqlAuthMode = (typeof SparqlAuthMode)[keyof typeof SparqlAuthMode];
/**
 * @public
 * @enum
 */
export declare const SparqlStore: {
    /**
     * Amazon Neptune (SPARQL 1.1 over HTTPS, SigV4/IAM auth).
     */
    readonly NEPTUNE: "neptune";
};
/**
 * @public
 */
export type SparqlStore = (typeof SparqlStore)[keyof typeof SparqlStore];
/**
 * @public
 * @enum
 */
export declare const ExtractionMode: {
    /**
     * Extract documents in a single continuous pass.
     */
    readonly CONTINUOUS: "continuous";
    /**
     * Extract documents as separated units.
     */
    readonly SEPARATED: "separated";
};
/**
 * @public
 */
export type ExtractionMode = (typeof ExtractionMode)[keyof typeof ExtractionMode];
/**
 * @public
 * @enum
 */
export declare const SourceType: {
    /**
     * A structured database source.
     */
    readonly DATABASE: "DATABASE";
    /**
     * An unstructured documents source.
     */
    readonly DOCUMENTS: "DOCUMENTS";
};
/**
 * @public
 */
export type SourceType = (typeof SourceType)[keyof typeof SourceType];
/**
 * @public
 * @enum
 */
export declare const QueryEngine: {
    /**
     * Query via Amazon Athena — native Glue catalog, or a JDBC federated catalog.
     */
    readonly ATHENA: "ATHENA";
    /**
     * Query the database directly over JDBC (no Athena).
     */
    readonly JDBC: "JDBC";
    /**
     * Query Glue/Iceberg tables via Amazon Redshift Serverless using the
     * `awsdatacatalog` auto-mount (an alternative execution engine to Athena
     * for Glue-backed sources; opt-in per source via
     * GlueConfiguration.executionEngine).
     */
    readonly REDSHIFT: "REDSHIFT";
};
/**
 * @public
 */
export type QueryEngine = (typeof QueryEngine)[keyof typeof QueryEngine];
/**
 * @public
 * @enum
 */
export declare const PreprocessingIssueType: {
    /**
     * The file errored during preprocessing.
     */
    readonly ERROR: "error";
    /**
     * The file was skipped during preprocessing.
     */
    readonly SKIPPED: "skipped";
};
/**
 * @public
 */
export type PreprocessingIssueType = (typeof PreprocessingIssueType)[keyof typeof PreprocessingIssueType];
/**
 * @public
 * @enum
 */
export declare const SourceSubType: {
    /**
     * Structured: AWS Glue Data Catalog database
     */
    readonly GLUE_DATABASE: "GLUE_DATABASE";
    /**
     * Structured: JDBC-connected relational database
     */
    readonly JDBC_DATABASE: "JDBC_DATABASE";
    /**
     * Unstructured: direct file upload
     */
    readonly LOCAL_UPLOAD: "LOCAL_UPLOAD";
    /**
     * Structured: an RDF graph store queried natively over SPARQL 1.1 (e.g.
     * Amazon Neptune). NL→SPARQL executes directly against the source endpoint;
     * no Glue catalog and no schema scan — the ontology is imported separately.
     * The engine is `SparqlConfiguration.store`, not a further sub-type.
     */
    readonly RDF_SPARQL: "RDF_SPARQL";
    /**
     * Unstructured: S3 bucket prefix
     */
    readonly S3: "S3";
};
/**
 * @public
 */
export type SourceSubType = (typeof SourceSubType)[keyof typeof SourceSubType];
/**
 * @public
 * @enum
 */
export declare const SourceScanJobStatus: {
    /**
     * Scan job was cancelled.
     */
    readonly CANCELLED: "CANCELLED";
    /**
     * Scan job completed successfully.
     */
    readonly COMPLETED: "COMPLETED";
    /**
     * Scan job is discovering tables and schema.
     */
    readonly DISCOVERING: "DISCOVERING";
    /**
     * Scan job is enriching metadata.
     */
    readonly ENRICHING: "ENRICHING";
    /**
     * Scan job failed.
     */
    readonly FAILED: "FAILED";
    /**
     * Scan job is running.
     */
    readonly IN_PROGRESS: "IN_PROGRESS";
};
/**
 * @public
 */
export type SourceScanJobStatus = (typeof SourceScanJobStatus)[keyof typeof SourceScanJobStatus];
/**
 * @public
 * @enum
 */
export declare const ReviewStatus: {
    /**
     * Reviewed and approved.
     */
    readonly APPROVED: "APPROVED";
    /**
     * Awaiting steward review.
     */
    readonly PENDING_REVIEW: "PENDING_REVIEW";
    /**
     * Reviewed and rejected.
     */
    readonly REJECTED: "REJECTED";
};
/**
 * @public
 */
export type ReviewStatus = (typeof ReviewStatus)[keyof typeof ReviewStatus];
/**
 * @public
 * @enum
 */
export declare const RescanChangeKind: {
    /**
     * Primary key or foreign keys.
     */
    readonly CONSTRAINT: "CONSTRAINT";
    /**
     * Source-derived comment on the table or column.
     */
    readonly DESCRIPTION: "DESCRIPTION";
    /**
     * Column distinct-value sample. Reserved: sampled values are data churn
     * rather than a schema change, so the diff does not emit this today. Kept
     * for a planned re-induction signal.
     */
    readonly SAMPLED_VALUES: "SAMPLED_VALUES";
    /**
     * Physical shape: data type, nullability, partition flag, storage format,
     * location, or partition keys.
     */
    readonly SCHEMA: "SCHEMA";
};
/**
 * @public
 */
export type RescanChangeKind = (typeof RescanChangeKind)[keyof typeof RescanChangeKind];
/**
 * @public
 * @enum
 */
export declare const RescanColumnChangeStatus: {
    /**
     * Present in the fresh scan, absent from the last approved scan.
     */
    readonly ADDED: "added";
    /**
     * Present in both, but one or more source-owned fields differ.
     */
    readonly MODIFIED: "modified";
    /**
     * Present in the last approved scan, gone from the source. Deleted on
     * approve unless the steward keeps it.
     */
    readonly REMOVED: "removed";
};
/**
 * @public
 */
export type RescanColumnChangeStatus = (typeof RescanColumnChangeStatus)[keyof typeof RescanColumnChangeStatus];
/**
 * @public
 * @enum
 */
export declare const ReviewDecision: {
    /**
     * Approve the metadata.
     */
    readonly APPROVED: "APPROVED";
    /**
     * Reject the metadata.
     */
    readonly REJECTED: "REJECTED";
};
/**
 * @public
 */
export type ReviewDecision = (typeof ReviewDecision)[keyof typeof ReviewDecision];
/**
 * @public
 * @enum
 */
export declare const ScanJobEventType: {
    /**
     * A steward approve/reject decision (including re-scan approve/reject).
     */
    readonly REVIEW: "REVIEW";
    /**
     * A discovery/enrichment scan of the source.
     */
    readonly SCAN: "SCAN";
};
/**
 * @public
 */
export type ScanJobEventType = (typeof ScanJobEventType)[keyof typeof ScanJobEventType];
/**
 * @public
 * @enum
 */
export declare const ScanTrigger: {
    /**
     * Rescan fired by a matched upstream event rule.
     */
    readonly EVENT: "EVENT";
    /**
     * First scan, run when the source was connected.
     */
    readonly INITIAL: "INITIAL";
    /**
     * User-initiated rescan (UI or API).
     */
    readonly MANUAL: "MANUAL";
    /**
     * Rescan fired by a configured recurring schedule.
     */
    readonly SCHEDULED: "SCHEDULED";
};
/**
 * @public
 */
export type ScanTrigger = (typeof ScanTrigger)[keyof typeof ScanTrigger];
