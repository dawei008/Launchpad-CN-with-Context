export const PrincipalType = {
    AGENT: "Agent",
    GROUP: "Group",
    USER: "User",
};
export const TimeGrain = {
    DAY: "DAY",
    MONTH: "MONTH",
    QUARTER: "QUARTER",
    WEEK: "WEEK",
    YEAR: "YEAR",
};
export const SqlDialect = {
    DATABRICKS: "DATABRICKS",
    MYSQL: "MYSQL",
    POSTGRESQL: "POSTGRESQL",
    REDSHIFT: "REDSHIFT",
    SNOWFLAKE: "SNOWFLAKE",
    TRINO: "TRINO",
};
export const WarningSeverity = {
    ERROR: "ERROR",
    INFO: "INFO",
    WARNING: "WARNING",
};
export const ExportFormat = {
    INLINE: "inline",
    S3: "s3",
};
export const ImportJobStatus = {
    COMPLETED: "COMPLETED",
    FAILED: "FAILED",
    IN_PROGRESS: "IN_PROGRESS",
};
export const AgentAccessOrigin = {
    CONSOLE: "CONSOLE",
    OPERATOR: "OPERATOR",
};
export const NamespaceStatus = {
    ACTIVE: "ACTIVE",
    ARCHIVED: "ARCHIVED",
    DELETED: "DELETED",
    DELETE_FAILED: "DELETE_FAILED",
    DELETING: "DELETING",
};
export const VkgHealthStatus = {
    DEGRADED: "DEGRADED",
    HEALTHY: "HEALTHY",
    PROVISIONING: "PROVISIONING",
    UNAVAILABLE: "UNAVAILABLE",
    UNKNOWN: "UNKNOWN",
};
export const IngestJobState = {
    COMPLETED: "completed",
    EMBEDDINGS_SYNC: "embeddings_sync",
    FAILED: "failed",
    PENDING: "pending",
    RUNNING: "running",
};
export const GraphVertexKind = {
    ANNOTATION_PROPERTY: "annotation-property",
    BLANK_NODE: "blank-node",
    CLASS: "class",
    DATATYPE_PROPERTY: "datatype-property",
    LITERAL: "literal",
    OBJECT_PROPERTY: "object-property",
    ONTOLOGY: "ontology",
    PROPERTY: "property",
    UNKNOWN: "unknown",
};
export const OntologyFileFormat = {
    JSONLD: "jsonld",
    JSON_LD: "json-ld",
    OWL_XML: "owl-xml",
    RDF_PLUS_XML: "rdf+xml",
    RDF_XML: "rdf-xml",
    TTL: "ttl",
    TURTLE: "turtle",
    XML: "xml",
};
export const OntologyType = {
    FOUNDATIONAL: "foundational",
    INDUCED: "induced",
    USER_CREATED: "user_created",
    USER_UPLOADED: "user_uploaded",
};
export const ProposalStatus = {
    ACCEPTED: "accepted",
    ACCEPTING: "accepting",
    ACCEPT_FAILED: "accept_failed",
    CANCELLED: "cancelled",
    EMBEDDINGS_SYNC: "embeddings_sync",
    FAILED: "failed",
    INDUCING: "inducing",
    PENDING: "pending",
    REJECTED: "rejected",
    UPDATED: "updated",
};
export const IncludeMode = {
    FULL: "full",
    REPORT: "report",
};
export const MatchType = {
    AMBIGUOUS: "ambiguous",
    EXACT: "exact",
    HIGH_CONFIDENCE: "high_confidence",
    NOVEL: "novel",
};
export const InductionSourceType = {
    BRIDGE: "BRIDGE",
    STRUCTURED: "STRUCTURED",
    UNSTRUCTURED: "UNSTRUCTURED",
};
export const InductionJobStatus = {
    APPLYING_RULES: "applying_rules",
    BUILDING_ONTOLOGY: "building_ontology",
    COMPLETED: "completed",
    ENTAILMENT: "entailment",
    FAILED: "failed",
    FETCHING_METADATA: "fetching_metadata",
    GENERATING_DESCRIPTIONS: "generating_descriptions",
    GENERATING_EMBEDDINGS: "generating_embeddings",
    LOADING_GROUNDING_ONTOLOGIES: "loading_grounding_ontologies",
    MATCHING: "matching",
    PENDING: "pending",
    QUERYING_NEPTUNE: "querying_neptune",
    RESOLVING_IRIS: "resolving_iris",
    RUNNING: "running",
    SAMPLING: "sampling",
    SERIALIZING: "serializing",
    STORING: "storing",
};
export const ProposalValidationSeverity = {
    ERROR: "error",
    INFO: "info",
    WARNING: "warning",
};
export const ProposalValidationTier = {
    TIER1_BLOCKING: "tier1_blocking",
    TIER2_SCORING: "tier2_scoring",
    TIER3_REVIEW: "tier3_review",
};
export const ProposalValidationJobStatus = {
    COMPLETED: "completed",
    FAILED: "failed",
    PENDING: "pending",
    RUNNING: "running",
};
export const GroundingMode = {
    ENHANCED: "ENHANCED",
    NONE: "NONE",
    STANDARD: "STANDARD",
};
export const InductionStrategy = {
    BRIDGE_TO_TABLES: "bridge_to_tables",
    RIGOR_ONTOLOGY: "rigor_ontology",
    TABLE_TO_ONTOLOGY: "table_to_ontology",
    UNSTRUCTURED_LEXICAL_GRAPH: "unstructured_lexical_graph",
};
export const RoleScope = {
    NAMESPACE: "NAMESPACE",
    PLATFORM: "PLATFORM",
};
export const SourceStatus = {
    APPROVAL_FAILED: "APPROVAL_FAILED",
    APPROVED: "APPROVED",
    APPROVING: "APPROVING",
    COMPLETED: "COMPLETED",
    DELETED: "DELETED",
    DELETE_FAILED: "DELETE_FAILED",
    DELETING: "DELETING",
    ENRICHING: "ENRICHING",
    PENDING_REVIEW: "PENDING_REVIEW",
    REGISTERED: "REGISTERED",
    REJECTED: "REJECTED",
    REJECTING: "REJECTING",
    REJECTION_FAILED: "REJECTION_FAILED",
    RESCAN_REVIEW: "RESCAN_REVIEW",
    SCANNING: "SCANNING",
    SCANNING_ENTITY_EXTRACTION: "SCANNING_ENTITY_EXTRACTION",
    SCANNING_KG_BUILD: "SCANNING_KG_BUILD",
    SCAN_FAILED: "SCAN_FAILED",
};
export const GlueExecutionEngine = {
    ATHENA: "ATHENA",
    REDSHIFT: "REDSHIFT",
};
export const DatabaseEngine = {
    MYSQL: "MYSQL",
    ORACLE: "ORACLE",
    POSTGRESQL: "POSTGRESQL",
    REDSHIFT: "REDSHIFT",
    SNOWFLAKE: "SNOWFLAKE",
    SQLSERVER: "SQLSERVER",
};
export const SparqlAuthMode = {
    SIGV4: "sigv4",
};
export const SparqlStore = {
    NEPTUNE: "neptune",
};
export const ExtractionMode = {
    CONTINUOUS: "continuous",
    SEPARATED: "separated",
};
export const SourceType = {
    DATABASE: "DATABASE",
    DOCUMENTS: "DOCUMENTS",
};
export const QueryEngine = {
    ATHENA: "ATHENA",
    JDBC: "JDBC",
    REDSHIFT: "REDSHIFT",
};
export const PreprocessingIssueType = {
    ERROR: "error",
    SKIPPED: "skipped",
};
export const SourceSubType = {
    GLUE_DATABASE: "GLUE_DATABASE",
    JDBC_DATABASE: "JDBC_DATABASE",
    LOCAL_UPLOAD: "LOCAL_UPLOAD",
    RDF_SPARQL: "RDF_SPARQL",
    S3: "S3",
};
export const SourceScanJobStatus = {
    CANCELLED: "CANCELLED",
    COMPLETED: "COMPLETED",
    DISCOVERING: "DISCOVERING",
    ENRICHING: "ENRICHING",
    FAILED: "FAILED",
    IN_PROGRESS: "IN_PROGRESS",
};
export const ReviewStatus = {
    APPROVED: "APPROVED",
    PENDING_REVIEW: "PENDING_REVIEW",
    REJECTED: "REJECTED",
};
export const RescanChangeKind = {
    CONSTRAINT: "CONSTRAINT",
    DESCRIPTION: "DESCRIPTION",
    SAMPLED_VALUES: "SAMPLED_VALUES",
    SCHEMA: "SCHEMA",
};
export const RescanColumnChangeStatus = {
    ADDED: "added",
    MODIFIED: "modified",
    REMOVED: "removed",
};
export const ReviewDecision = {
    APPROVED: "APPROVED",
    REJECTED: "REJECTED",
};
export const ScanJobEventType = {
    REVIEW: "REVIEW",
    SCAN: "SCAN",
};
export const ScanTrigger = {
    EVENT: "EVENT",
    INITIAL: "INITIAL",
    MANUAL: "MANUAL",
    SCHEDULED: "SCHEDULED",
};
