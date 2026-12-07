// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * How a person is shown, wherever the console or the data pages name one.
 *
 * An account opened without an e-mail address is given `<login name>@platform.invalid`
 * by the identity provider (`coa/idp/init`): an address that receives nothing, which the
 * data service keys the person's grants by. It is stored and sent as it is, and never
 * shown: a reader sees the login name, and an e-mail field says that none is set.
 */

const NO_MAILBOX = "@platform.invalid";
/** The identity provider's rule for a login name (`add-user`, `username`). */
const LOGIN_NAME = /^[a-z0-9][a-z0-9._-]{2,31}$/;
const ADDRESS = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

type Address = string | null | undefined;

/** The login name of the account `address` was made up for; null for a real address or none. */
export function loginOfMadeUpAddress(address: Address): string | null {
  const text = (address ?? "").trim();
  const local = text.slice(0, -NO_MAILBOX.length);
  return local && !local.includes("@") && text.toLowerCase().endsWith(NO_MAILBOX) ? local : null;
}

/** The text that names the person `address` stands for: the login name of an account
 *  without a mailbox, else the address as it is. */
export function personLabel(address: Address): string {
  return loginOfMadeUpAddress(address) ?? address ?? "";
}

/** The address to show in an e-mail field; null when the account has none. */
export function mailboxOf(address: Address): string | null {
  const text = (address ?? "").trim();
  return text && loginOfMadeUpAddress(text) === null ? text : null;
}

/**
 * The principal a grant form sends for what was typed: an address as typed, and a bare
 * login name as the address of that account without a mailbox — what the person reads as
 * their account on their own pages. Null when it is neither.
 */
export function principalOfInput(typed: string): string | null {
  const text = typed.trim();
  if (ADDRESS.test(text)) return text;
  const login = text.toLowerCase();
  return LOGIN_NAME.test(login) ? `${login}${NO_MAILBOX}` : null;
}
