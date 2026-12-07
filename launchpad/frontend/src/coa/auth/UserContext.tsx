// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React, {
  createContext,
  PropsWithChildren,
  useContext,
  useEffect,
  useMemo,
} from "react";
import { setSessionUser } from "./session";

export interface UserInfo {
  userid: string;
  name: string;
  email: string;
  groups: string[];
}

interface UserContextValue {
  user?: UserInfo;
  error?: string;
  logout: () => Promise<void>;
}

const UserContext = createContext<UserContextValue>({
  user: undefined,
  logout: async () => {},
});

/**
 * Returns the current user, an optional error, and a `logout` function.
 * Must be used within a {@link UserProvider} tree.
 */
export const useUser = () => useContext(UserContext);

interface UserProviderProps extends PropsWithChildren {
  /** The person the console's session belongs to. The pages hold no token to read a
   *  profile from: who the user is, is what the console says (`coa-shell/CoaSession`). */
  user: UserInfo;
  /** The console's own sign-out. */
  logout?: () => Promise<void>;
}

const NO_LOGOUT = async () => {};

export const UserProvider: React.FC<UserProviderProps> = ({
  user,
  logout = NO_LOGOUT,
  children,
}) => {
  const { userid, name, email } = user;
  const groups = user.groups.join("\n");
  const value = useMemo(
    () => ({
      user: { userid, name, email, groups: groups ? groups.split("\n") : [] },
      logout,
    }),
    [userid, name, email, groups, logout],
  );

  useEffect(() => {
    setSessionUser(userid);
    return () => setSessionUser(undefined);
  }, [userid]);

  return <UserContext.Provider value={value}>{children}</UserContext.Provider>;
};
