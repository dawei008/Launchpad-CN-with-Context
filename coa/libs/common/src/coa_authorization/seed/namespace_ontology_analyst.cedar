// Namespace OntologyAnalyst: everything a data-analyst may do in their namespace, and the
// ontology in view. Read-only. Role name "ontology-analyst" (kebab-case) matches the
// identifier stored in DynamoDB.
//
// For people who ask questions AND need to see how the data is modelled: the classes and
// properties, the SPARQL a question was translated into, the entities and relationships a
// graph traversal returns. A data-analyst is deliberately denied these (schema-blind).
//
// Grants:
//   - query, readMetric, searchDocuments, translateQuery, traverseGraph
//     (scoped via resource.namespace) - the same five as data-analyst
//   - viewNamespace, list (scoped via resource.id) - the same two as data-analyst
//   - viewOntology (scoped via resource.namespace) - the one action data-analyst lacks
//
// Does NOT grant viewSource (generated SQL, source tables and metric SQL stay withheld),
// any manage* action, grantPermissions or manageRoles.
permit (
  principal,
  action == SCL::Action::"query",
  resource
)
when {
  principal.resourceRoles.contains({
    "role": "ontology-analyst",
    "resourceUID": resource.namespace
  })
};

permit (
  principal,
  action == SCL::Action::"readMetric",
  resource
)
when {
  principal.resourceRoles.contains({
    "role": "ontology-analyst",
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
    "role": "ontology-analyst",
    "resourceUID": resource.namespace
  })
};

permit (
  principal,
  action == SCL::Action::"translateQuery",
  resource
)
when {
  principal.resourceRoles.contains({
    "role": "ontology-analyst",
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
    "role": "ontology-analyst",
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
    "role": "ontology-analyst",
    "resourceUID": resource.id
  })
};

permit (
  principal,
  action == SCL::Action::"list",
  resource
)
when {
  principal.resourceRoles.contains({
    "role": "ontology-analyst",
    "resourceUID": resource.id
  })
};

permit (
  principal,
  action == SCL::Action::"viewOntology",
  resource
)
when {
  principal.resourceRoles.contains({
    "role": "ontology-analyst",
    "resourceUID": resource.namespace
  })
};
