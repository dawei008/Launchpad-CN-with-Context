// Default policy — applied to every authenticated principal on every
// authorization decision (the authorizer always loads ROLE#default in
// addition to the principal's resolved roles). It therefore also carries the
// archived-namespace mutation guard below, which must participate in every
// evaluation regardless of the principal's roles.

// Platform-scope listings (GET /namespaces, GET /roles, GET /system-health) are
// for principals that hold at least one role, global or on any namespace,
// directly or through a group. Signing in is not an authorization: with a shared
// identity provider every user of the console is an authenticated principal
// here, and one without any grant is refused these (403) instead of being shown
// an empty list, the role catalogue and the state of the internal components.
// What a principal with a role then sees is filtered by the API handlers.
permit (
  principal,
  action == SCL::Action::"list",
  resource is SCL::Namespace
)
when { !principal.globalRoles.isEmpty() || !principal.resourceRoles.isEmpty() };

// The one thing every authenticated principal may do: read its own grants
// (GET /principals/me/grants; the handler serves no other principal id). A
// principal without any grant gets an empty list, which is how it, and the
// console, learn that it has none.
permit (
  principal,
  action == SCL::Action::"viewOwnGrants",
  resource is SCL::Namespace
);

// Non-ACTIVE-namespace mutation guard.
//
// A namespace that is not ACTIVE — ARCHIVED (frozen, data retained for
// audit), DELETING (async deletion pipeline running), or DELETE_FAILED
// (deletion attempt failed, awaiting retry) — must never accept a MUTATING
// action against it or its child resources (sources, metrics, ontologies,
// grants, roles). Because this is a `forbid`, it overrides every `permit` —
// including platform-admin and namespace-owner — so "no mutations unless
// ACTIVE" is a hard invariant, not a role-overridable default. Blocking
// DELETING/DELETE_FAILED (not just ARCHIVED) prevents a create/update racing
// against the deletion pipeline's cleanup steps, or against a retry of a
// failed deletion, which could otherwise resurrect a child resource the
// pipeline just tore down (or is about to).
//
// It lives in default.cedar (rather than a standalone seed file) so it is
// always loaded: the authorizer always includes ROLE#default in the evaluated
// policy set, so the guard is guaranteed to participate without any extra
// seeding or per-request policy loading.
//
// Intentionally NOT blocked in any non-ACTIVE status:
//   - Reads: viewNamespace, list, query, readMetric, searchDocuments
//   - setNamespaceStatus → reactivate (ARCHIVED -> ACTIVE)
//   - deleteNamespace     → tear down / retry (ARCHIVED or DELETE_FAILED -> DELETING)
//
// The authorizer only sets context.namespaceStatus for mutating routes that
// carry a namespaceId, so the `context has namespaceStatus` guard leaves
// platform-scoped and create routes (no namespace yet) unaffected.
forbid (
  principal,
  action in [
    SCL::Action::"manageSource",
    SCL::Action::"manageMetric",
    SCL::Action::"manageOntology",
    SCL::Action::"manageNamespace",
    SCL::Action::"grantPermissions",
    SCL::Action::"manageRoles"
  ],
  resource
)
when {
  context has namespaceStatus && context.namespaceStatus != "ACTIVE"
};
