// How the data pages' requests are authorized: by the console's own session, and by
// nothing the browser holds.
//
// Every request goes to the console's own address. The browser adds the console's session
// cookie by itself; the console's host asks the console's back end whether that session may
// (signed in, approved, not disabled, not expired) and puts that person's short-lived token
// on the request it forwards to COA. No token COA accepts ever reaches this page: there is
// none to read from memory, storage, a request or an answer — and so no sign-in flow, no
// silent renewal and no token cache here either.
//
// This file is the one place that sends such a request. It guarantees three things:
//   * the address is on this origin (a session-authorized request never leaves it);
//   * the request carries no `Authorization` header, whatever a caller passed;
//   * it carries `X-Launchpad-Data: 1`. A page of another site can make the browser send
//     the user's cookie, but not this header (the console grants no cross-origin request
//     anything), and a form cannot add a header at all: the back end refuses a request
//     that changes something without it.
//
// And one more thing: a request COA's entry answers 401 is sent once more.
// The 401 says the entry did not accept what the console's host put on the request — the
// host keeps that for some minutes, and the identity provider can end it meanwhile without
// the console hearing of it. The second send says so (`X-Launchpad-Data: retry`), the host
// then asks the back end for a new one, and nothing was done by the request the entry
// refused. A second 401 reaches the caller as this console's own answer, in words: sign
// out and sign in again. It does not bring the sign-in page by itself — the console's
// session is good, and somebody the data service never accepts would be thrown out of
// every page of the console, each time they opened one.

/** The header that marks a request as made by the console's own pages. */
export const DATA_REQUEST_HEADER = "X-Launchpad-Data";
/** Its value on the one repeat of a request COA's entry answered 401 (backend
 *  `services/data_pages.py` `RETRY_VALUE`). */
export const DATA_REQUEST_RETRY = "retry";

/** What a data request reads when COA's entry answered 401 to the repeat as well. */
export const SIGN_IN_AGAIN_CODE = "data_pages.sign_in_again";
/** Both languages in one sentence, like every answer the console's host writes itself for
 *  these addresses (`infra/ec2/nginx-site.sh`): the pages show `message` as it is. */
export const SIGN_IN_AGAIN_MESSAGE =
  "数据语义服务没有接受这次登录，请退出登录后重新登录。 " +
  "The data service did not accept this sign-in; sign out and sign in again.";

/** Where a download reference (`/files/<ticket>`, as COA's API names it) is redeemed:
 *  a path on the console's address, forwarded like every other data request
 *  (`infra/ec2/nginx-site.sh`). */
export const DOWNLOAD_PREFIX = "/api/coa/files/";

/** What the console's own API client raises on a 401 (`lib/api` `AUTH_UNAUTHORIZED_EVENT`):
 *  the sign-in page appears. Raised here when the console's host says the session is over
 *  or has to be renewed by signing in again. */
export const SESSION_LOST_EVENT = "launchpad-unauthorized";

/** The console's own refusals of a data request for want of a (current) sign-in. An answer
 *  of COA itself with status 401 is not one of them and reaches the page as it is. */
const SESSION_REFUSALS = new Set(["auth.required", "auth.sign_in_again"]);

/** `url` as an absolute address on this origin; throws for any other. */
export function sameOrigin(url: string, origin: string = window.location.origin): string {
  let parsed: URL;
  try {
    parsed = new URL(url, origin);
  } catch {
    throw new Error("Not an address on this site.");
  }
  if (parsed.origin !== origin || parsed.username || parsed.password) {
    throw new Error("Not an address on this site.");
  }
  return parsed.toString();
}

/** The headers of a data request: the caller's, without any credential, plus the marker
 *  (`repeat`: this is the one repeat of a request COA's entry answered 401). */
export function dataHeaders(init?: HeadersInit, repeat: boolean = false): Headers {
  const headers = new Headers(init);
  headers.delete("Authorization");
  headers.set(DATA_REQUEST_HEADER, repeat ? DATA_REQUEST_RETRY : "1");
  return headers;
}

/** Whose 401 this is: `console` — the console's host refused for want of a (current)
 *  sign-in; `entry` — anybody else's, which on these addresses is COA's entry not
 *  accepting what the host put on the request. */
async function refusedBy(response: Response): Promise<"console" | "entry" | null> {
  if (response.status !== 401) return null;
  try {
    const body: unknown = await response.clone().json();
    const code = (body as { code?: unknown } | null)?.code;
    return typeof code === "string" && SESSION_REFUSALS.has(code) ? "console" : "entry";
  } catch {
    return "entry";
  }
}

/** A body that can be sent a second time as it is (a stream is read once). */
function repeatable(body: BodyInit | null | undefined): boolean {
  return !(typeof ReadableStream !== "undefined" && body instanceof ReadableStream);
}

function signInAgain(): Response {
  return new Response(JSON.stringify({ code: SIGN_IN_AGAIN_CODE, message: SIGN_IN_AGAIN_MESSAGE }), {
    status: 401,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
  });
}

/**
 * `fetch` for the data pages: same origin only, the session cookie as the one credential,
 * never a redirect to follow elsewhere. When the console's host answers that there is no
 * (current) sign-in, the console is told and shows its sign-in page. A request COA's entry
 * answers 401 is sent once more (the head of this file); a second 401 is answered here,
 * with `SIGN_IN_AGAIN_CODE` and a sentence.
 */
export async function dataFetch(url: string, init: RequestInit = {}): Promise<Response> {
  const address = sameOrigin(url);
  const send = (repeat: boolean) =>
    fetch(address, {
      ...init,
      headers: dataHeaders(init.headers, repeat),
      credentials: "same-origin",
      redirect: "error",
    });
  let response = await send(false);
  let refused = await refusedBy(response);
  if (refused === "entry" && repeatable(init.body)) {
    // nobody reads the refused answer: let it go, or the browser holds the connection
    void response.body?.cancel().catch(() => undefined);
    response = await send(true);
    refused = await refusedBy(response);
    if (refused === "entry") {
      void response.body?.cancel().catch(() => undefined);
      response = signInAgain();
    }
  }
  if (refused === "console") {
    window.dispatchEvent(new Event(SESSION_LOST_EVENT));
  }
  return response;
}

// The signed-in account, as the console knows it. Set by UserProvider; read where a
// request needs a stable per-person key (the runtime session of question answering).
let sessionUserId: string | undefined;

export function setSessionUser(userId: string | undefined): void {
  sessionUserId = userId;
}

/** The console account id of the person these pages are shown to. */
export function currentSessionUser(): string | undefined {
  return sessionUserId;
}
