// MCP Service Reader: what an unattended service identity may do in ONE namespace
// through a service MCP runtime (docs/cn/interfaces/mcp-service-identity.md).
// Role name "mcp-service-reader" (kebab-case) matches the identifier stored in DynamoDB.
//
// Granting this role to a service principal shares the namespace, read-only, with
// everyone who can use the gateway that calls the service runtime, outside the
// per-user restrictions. It is installed only where a service identity is configured.
//
// Grants exactly what the six MCP tools are gated on:
//   - viewNamespace   (list_metrics; scoped via resource.id)
//   - viewOntology    (describe_schema; SPARQL and graph output of the other tools)
//   - query           (query, translate_sparql; also the check serve makes)
//   - searchDocuments (rag_retrieval)
//   - traverseGraph   (graph_traversal)
//
// Does NOT grant viewSource (generated SQL, source tables and metric SQL stay
// withheld), readMetric, translateQuery, or any write/manage action.
permit (
  principal,
  action == SCL::Action::"query",
  resource
)
when {
  principal.resourceRoles.contains({
    "role": "mcp-service-reader",
    "resourceUID": resource.namespace
  })
};

permit (
  principal,
  action == SCL::Action::"searchDocuments",
  resource
)
when {
  principal.resourceRoles.contains({
    "role": "mcp-service-reader",
    "resourceUID": resource.namespace
  })
};

permit (
  principal,
  action == SCL::Action::"traverseGraph",
  resource
)
when {
  principal.resourceRoles.contains({
    "role": "mcp-service-reader",
    "resourceUID": resource.namespace
  })
};

permit (
  principal,
  action == SCL::Action::"viewOntology",
  resource
)
when {
  principal.resourceRoles.contains({
    "role": "mcp-service-reader",
    "resourceUID": resource.namespace
  })
};

permit (
  principal,
  action == SCL::Action::"viewNamespace",
  resource
)
when {
  principal.resourceRoles.contains({
    "role": "mcp-service-reader",
    "resourceUID": resource.id
  })
};
