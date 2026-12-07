// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * How the data pages name a person. The rule is the console's (`lib/person`): an account
 * without an e-mail address is known to the data service by an address the identity
 * provider made up, which is sent and matched as it is and shown as the login name.
 */
import { personLabel } from "../../lib/person";

export {
  loginOfMadeUpAddress,
  mailboxOf,
  personLabel,
  principalOfInput,
} from "../../lib/person";

/** Whom a grant is made to: a person as {@link personLabel} names them, a group by its name. */
export function granteeLabel(grant: {
  principalType?: string;
  principalId?: string;
}): string {
  const id = grant.principalId ?? "";
  return grant.principalType === "User" ? personLabel(id) : id;
}
