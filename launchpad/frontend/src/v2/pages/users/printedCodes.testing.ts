import { BUILT_IN_ROLE_IDS } from "../../../coa/utils/role-text";
import { AGENT_PERMISSIONS } from "../../../lib/api";
import { PLATFORM_ROLE_IDS } from "./dataAccess";

/**
 * The internal names a page of the console must not print: the keys of the member
 * permissions (`agents.deploy` …) and the ids of the data service's roles
 * (`namespace-creator`, `platform-admin` …). A page says what a permission or a role
 * allows; the key or id may be a tooltip. For the tests of the pages that list them.
 */
const CODES: readonly string[] = [...new Set<string>([...AGENT_PERMISSIONS, ...BUILT_IN_ROLE_IDS, ...PLATFORM_ROLE_IDS])];

/** The codes found in `text` (a rendered page's or card's `textContent`). */
export function printedCodes(text: string | null | undefined): string[] {
  return CODES.filter((code) => (text ?? "").includes(code));
}
