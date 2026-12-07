// Where a person's access is shown, and where COA's addresses of the data service's
// two account pages lead (`/profile`, `/identity`: App.tsx).

/** "My access": what the signed-in person may do in the console and in the data service. */
export const MY_ACCESS_PATH = "/v2/my-access";

/** The Users page of the configuration centre (administrators). */
export const USERS_PATH = "/v2/users";

/** The `?view=` of the data service's platform roles as a whole: every holder, groups
 *  included. A sub-page of Users for an administrator of the console, and of "My access"
 *  for a holder of a platform role there who is not one. */
export const PLATFORM_ROLES_VIEW = "platform-roles";

export function platformRolesPath(isAdmin: boolean): string {
  return `${isAdmin ? USERS_PATH : MY_ACCESS_PATH}?view=${PLATFORM_ROLES_VIEW}`;
}
