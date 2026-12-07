// Baseline, Stage BT (the user behind the call): members, administrators and
// the hub's own system principal may call every tool.
// A replay the platform runs (an evaluation's scenarios, a canary's traffic, an optimiser's
// rollouts) is NOT a system principal: it is the member or administrator who started it,
// on the token channel `eval` or `canary` (`context.launchpad.channel`) instead of `chat` —
// a rule written for one channel does not reach the others, so name all three, or none,
// when a rule is about the person.
// Narrow it with `forbid_tool_for_members` or a tool-specific permit instead of removing it.
permit(
  principal in Launchpad::Role::"member",
  action == Launchpad::Action::"call_tool",
  resource
);

permit(
  principal in Launchpad::Role::"admin",
  action == Launchpad::Action::"call_tool",
  resource
);

permit(
  principal is Launchpad::System,
  action == Launchpad::Action::"call_tool",
  resource
);
