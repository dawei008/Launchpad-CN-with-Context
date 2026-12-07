// The console's member permissions as a person reads them: what each one opens.
//
// "Which pages it shows" is not written down a second time: it is read off the navigation
// (`v2/nav.ts`), where an entry lists the permissions that open it — the table the sidebar
// and the route gate already follow, held to the server's by
// `backend/tests/consistency/test_surface_consistency.py`.
import type { AgentPermission } from "../../../lib/api";
import { type Feature, hasFeature } from "../../../lib/capabilities";
import { V2_NAV } from "../../nav";

/** The i18n key of the sentence that says what a permission lets its holder do. */
export function permissionDoesKey(key: AgentPermission): string {
  return `v2.access.perm.${key.replace(".", "_")}`;
}

/** The label keys of the pages a member is listed once they hold `key` (and none of the
 *  entry's other permissions), in the navigation's order, among the modules this
 *  deployment exposes. */
export function pagesOpenedBy(key: AgentPermission, features: Set<Feature> | null): string[] {
  return V2_NAV.flatMap((group) => group.items)
    .filter((item) => item.permissions?.includes(key) && (!item.feature || hasFeature(features, item.feature)))
    .map((item) => item.labelKey);
}
