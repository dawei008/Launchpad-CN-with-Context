// The two pages of the data service about people — its platform roles and their holders
// (COA's Identity page), the signed-in person's own roles (COA's Profile page) — as parts
// a console page shows inside itself. Each is the page COA wrote, unchanged in what it
// asks and decides; only its page title is left out. Lazy: nothing of COA or its component
// library reaches the chunk of the console page that shows one.
import { lazy, Suspense } from "react";

const PlatformRoles = lazy(async () => {
  const [{ CoaEmbed }, { IdentityPage }] = await Promise.all([import("./CoaEmbed"), import("../coa/pages/IdentityPage")]);
  return {
    default: () => (
      <CoaEmbed testId="data-platform-roles">
        <IdentityPage embedded />
      </CoaEmbed>
    ),
  };
});

const OwnRoles = lazy(async () => {
  const [{ CoaEmbed }, { ProfilePage }] = await Promise.all([import("./CoaEmbed"), import("../coa/pages/ProfilePage")]);
  return {
    default: () => (
      <CoaEmbed testId="data-own-roles">
        <ProfilePage embedded />
      </CoaEmbed>
    ),
  };
});

const pending = <div className="route-pending" role="status" />;

/** Every holder of a platform role of the data service, to grant and to revoke. */
export function DataPlatformRoles() {
  return (
    <Suspense fallback={pending}>
      <PlatformRoles />
    </Suspense>
  );
}

/** The signed-in person's roles in the data service and the data domains they reach. */
export function OwnDataRoles() {
  return (
    <Suspense fallback={pending}>
      <OwnRoles />
    </Suspense>
  );
}
