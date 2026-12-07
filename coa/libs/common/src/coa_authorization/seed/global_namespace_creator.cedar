// Namespace Creator: may create a namespace, and nothing else.
//
// A platform-scope role (its grant names no namespace) for people who set up
// their own data: it permits the one action "create a namespace" and no action
// on any existing namespace. What its holder may do afterwards comes from the
// namespace-owner grant the create handler writes for the creator on the new
// namespace, and from nothing in this file: a holder sees and changes another
// person's namespace only where that namespace's owner granted them a role.
//
// The handler behind the action (namespace/create_handler.py) makes the caller
// the owner and counts how many namespaces the caller created against the
// limit the grant carries; platform-admin's any-action policy still permits
// the action without either.
//
// Not a cross-namespace role: code that widens what a principal sees because
// it holds a platform role names platform-admin and platform-viewer
// (coa_common.authnz_types.CROSS_NAMESPACE_ROLE_IDS), never "any global role".
permit (
  principal,
  action == SCL::Action::"createNamespace",
  resource is SCL::Namespace
)
when { principal.globalRoles.contains("namespace-creator") };
