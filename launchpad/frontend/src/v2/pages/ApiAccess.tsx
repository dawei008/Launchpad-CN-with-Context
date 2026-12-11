import { useSearchParams } from "react-router-dom";

import { BindConfirm } from "./apiAccess/BindConfirm";
import { CredentialList } from "./apiAccess/CredentialList";
import { Issued } from "./apiAccess/Issued";
import { PairConfirm } from "./apiAccess/PairConfirm";
import "./apiAccess/apiAccess.css";

/**
 * API 访问 — a person's access credentials for the public `/v1` API
 * (`docs/cn/interfaces/api-access.md`). Every member has the page: calling an agent from a
 * program is what a business user does in Chat, from somewhere else.
 *
 * Sub-pages are `?view=` states:
 * - (none) — the caller's credentials: what, from where, when, last used; revoke one or all;
 * - `pair[&code=]` — confirm a program that asked to be paired (the address the program
 *   opens or prints); after the password page the console returns here with
 *   `&confirmed=1` or `&error=<code>`;
 * - `issued` — the one-time display of a credential asked for on this page, also reached
 *   from the password page;
 * - `bind` — bind the account to a sender of a chat channel (a Feishu bot): its own page and
 *   its own ten-letter code, never the program's (`docs/cn/interfaces/channels.md`); after
 *   the password page the console returns here with `&confirmed=1&code=…` and the page
 *   shows the number to send back in the chat.
 */
export function V2ApiAccess() {
  const [params] = useSearchParams();
  const view = params.get("view");
  if (view === "pair") {
    return (
      <PairConfirm
        code={params.get("code") ?? ""}
        confirmed={params.get("confirmed") === "1"}
        error={params.get("error")}
      />
    );
  }
  if (view === "bind") {
    return (
      <BindConfirm
        code={params.get("code") ?? ""}
        confirmed={params.get("confirmed") === "1"}
        error={params.get("error")}
      />
    );
  }
  if (view === "issued") {
    return <Issued confirmed={params.get("confirmed") === "1"} error={params.get("error")} />;
  }
  return <CredentialList />;
}
