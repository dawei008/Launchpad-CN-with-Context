// A data tool call that read nothing because it carried no person's identity.
// COA reads data only as the person a call is made for, so a call
// without that person's token is refused — by COA itself (`coa.identity.no_user`) or, where
// the gateway has the interceptor, there first (`coa_identity_required`). Either refusal
// reaches the conversation as a failed tool's result, in English, and the agent's model
// retells it in its own words ("try again in an authorised session" — which never helps).
// Both refusals name their reason by one word right after the code; this module reads the
// word, and the Chat page says in the console's language what happened and what to do
// (`v2.chat.dataIdentity.reason.<word>`).

/** Every reason either refusal can name: the hub's own (`services/coa_delegation.py`
 *  `REASON_*`) and what the interceptor finds itself. The server's list is
 *  `policy/interceptor/core.py` `COA_REASON_SENTENCES`
 *  (`tests/consistency/test_surface_consistency.py` keeps the two equal). */
export const DATA_IDENTITY_REASONS = [
  "builtin_admin",
  "unsupported_runtime",
  "interceptor_missing",
  "token_unavailable",
  "provider_unsupported",
  "token_too_large",
  "seal_unavailable",
  "sealed_token_unreadable",
  "agent_to_agent",
  "no_principal",
  "system_task",
  "not_stated",
] as const;

export type DataIdentityReason = (typeof DATA_IDENTITY_REASONS)[number];

// the code of either refusal, as a whole word (`coa.identity.no_user_x` is another code)
const REFUSAL = /(?:^|[^\w.])(?:coa\.identity\.no_user|coa_identity_required)(?![\w.])/;
const REASON = /(?:coa\.identity\.no_user|coa_identity_required): no data was read \(reason: ([a-z][a-z0-9_]{0,31})\)/;

/** The reason a tool result (or a deny card's reason text) gives for a data call that named
 *  no person — `null` when the text is not that refusal. A refusal that names no
 *  reason word, and a word this
 *  console has no sentence for, read as `not_stated`. */
export function dataIdentityRefusal(text: string | null | undefined): DataIdentityReason | null {
  if (!text || !REFUSAL.test(text)) return null;
  const word = REASON.exec(text)?.[1];
  return (DATA_IDENTITY_REASONS as readonly string[]).includes(word ?? "") ? (word as DataIdentityReason) : "not_stated";
}
