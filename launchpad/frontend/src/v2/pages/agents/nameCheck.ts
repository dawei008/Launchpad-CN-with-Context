import { useEffect, useState } from "react";

import { AGENT_NAME_RE } from "../../../lib/agent-spec";
import { api } from "../../../lib/api";

/** Why a typed name cannot be used for a new agent, by the server's word. */
export type NameTaken = "exists" | "reserved";

/** How long the name has to rest before the server is asked. */
export const NAME_CHECK_DELAY_MS = 350;

/**
 * Is the typed name free? Asked while it is typed — once it has the shape of a name and
 * has rested for a moment — so a taken name is said at the field, not by "create and deploy"
 * two steps later. The answer is kept with the name it was given for: a name typed since
 * shows nothing until its own answer arrives. A check that fails says nothing either (the
 * create route decides anyway, and says so itself).
 */
export function useAgentNameCheck(name: string, enabled: boolean): NameTaken | null {
  const [answer, setAnswer] = useState<{ name: string; reason: NameTaken } | null>(null);
  useEffect(() => {
    if (!enabled || !AGENT_NAME_RE.test(name)) return;
    let live = true;
    const timer = window.setTimeout(() => {
      api
        .agentNameCheck(name)
        .then((res) => {
          if (live) setAnswer(res.available || !res.reason ? null : { name, reason: res.reason });
        })
        .catch(() => undefined);
    }, NAME_CHECK_DELAY_MS);
    return () => {
      live = false;
      window.clearTimeout(timer);
    };
  }, [name, enabled]);
  return enabled && answer && answer.name === name ? answer.reason : null;
}
