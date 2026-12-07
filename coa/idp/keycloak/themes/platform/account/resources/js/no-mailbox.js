// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

// The account page for an account without an e-mail address.
//
// Such an account carries `<login name>@<realm>.invalid` (idp/init/idp_init.py,
// placeholder_email): the address the data service keys the person by, which receives
// nothing and which nobody is shown. The page prints whatever the account API answers,
// so this script stands between the two, for the personal information only:
//
//   read   the page is given "no e-mail set" in place of the address, in the page's
//          language (a text of the realm, idp/init/registration.py; an empty field when
//          the text cannot be had); the field stays read-only;
//   save   the form comes back with that field as it was shown, and goes on to the
//          provider with the address as the provider holds it.
//
// Nothing stored changes, and an account with a mailbox is shown and sent as before.
// The page loads this after its own script and makes its first request only once it
// has signed in, so the first read already comes through here.

const { serverBaseUrl, realm, locale } = JSON.parse(document.getElementById("environment").textContent);
const MADE_UP = `@${realm}.invalid`.toLowerCase();
const NO_EMAIL_KEY = "accountNoEmailSet";
const PERSONAL_INFO = new URL(`${serverBaseUrl}/realms/${encodeURIComponent(realm)}/account`, location.href);
// The texts the page itself is served: Keycloak's, with the realm's own on top.
const MESSAGES = `${serverBaseUrl}/resources/${encodeURIComponent(realm)}/account/${encodeURIComponent(locale)}`;

const send = window.fetch.bind(window);
// The account being shown: the address the provider holds, and what the page shows for it.
let held = null;
let noEmail = null;

/** What stands for the address, in the page's language; empty when the texts cannot be read. */
function noEmailText() {
  noEmail ??= send(MESSAGES)
    .then((response) => (response.ok ? response.json() : []))
    .then((texts) => texts.find((text) => text.key === NO_EMAIL_KEY)?.value ?? "")
    .catch(() => "");
  return noEmail;
}

function isPersonalInfo(input) {
  const url = new URL(input instanceof Request ? input.url : String(input), location.href);
  return url.origin === PERSONAL_INFO.origin && url.pathname.replace(/\/$/, "") === PERSONAL_INFO.pathname;
}

function isMadeUp(email) {
  return typeof email === "string" && email.length > MADE_UP.length && email.toLowerCase().endsWith(MADE_UP);
}

async function read(input, init) {
  const response = await send(input, init);
  if (!response.ok) return response;
  const account = await response.clone().json().catch(() => null);
  if (account === null || typeof account !== "object") return response;
  held = isMadeUp(account.email) ? { address: account.email, shown: await noEmailText() } : null;
  if (held === null) return response;
  const headers = new Headers(response.headers);
  headers.delete("content-length");
  headers.delete("content-encoding");
  return new Response(JSON.stringify({ ...account, email: held.shown }), {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

function save(input, init) {
  if (held === null || typeof init?.body !== "string") return send(input, init);
  let form;
  try {
    form = JSON.parse(init.body);
  } catch {
    return send(input, init);
  }
  if (form === null || typeof form !== "object" || form.email !== held.shown) return send(input, init);
  return send(input, { ...init, body: JSON.stringify({ ...form, email: held.address }) });
}

window.fetch = (input, init) => {
  if (!isPersonalInfo(input)) return send(input, init);
  const method = (init?.method ?? (input instanceof Request ? input.method : "GET")).toUpperCase();
  return method === "GET" ? read(input, init) : save(input, init);
};
