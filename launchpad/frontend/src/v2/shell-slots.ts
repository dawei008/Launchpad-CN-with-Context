import { createContext } from "react";

import type { DataEntitlement } from "../coa-shell/data-entitlement";

/**
 * Where the shell draws breadcrumbs: the bar under the top bar, the same place on every
 * page. A page of the console gets its trail from the shell (`V2Shell`: the centre, then
 * the page). The data pages publish a longer trail of their own; their layout
 * (`coa-shell/CoaLayout.tsx`) renders it INTO this element instead of into a toolbar of
 * its own. `null` outside the shell (a unit test of that layout alone): the layout then
 * keeps the trail to itself.
 */
export const CrumbSlotContext = createContext<HTMLElement | null>(null);

/**
 * What COA says about the signed-in person, as the shell read it for the navigation
 * (`coa-shell/data-entitlement.ts`; `open` is `NavViewer.dataAccess`). A page that shows
 * something of the data semantics centre — the workbench — reads it here and asks COA
 * nothing while it is not `open`: the shell asked once, and a person without a grant (or
 * the built-in administrator, whom COA does not know) is not asked for again. `none`
 * outside the shell (a unit test of a page alone): nothing of the data pages is shown or
 * requested.
 */
export const DataEntitlementContext = createContext<DataEntitlement>("none");
