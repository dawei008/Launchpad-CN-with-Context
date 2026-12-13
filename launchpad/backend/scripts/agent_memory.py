#!/usr/bin/env python
"""This environment's agent memory, for its operator: two checks and what follows them.

    cd backend && uv run python scripts/agent_memory.py narrow            # read-only list
    cd backend && uv run python scripts/agent_memory.py narrow --apply    # change it
    cd backend && uv run python scripts/agent_memory.py unowned           # read-only list
    cd backend && uv run python scripts/agent_memory.py forget --user-name <name> [--apply]

On the console host: `sudo scripts/agent-memory.sh <the same arguments>`.

``narrow`` — what an agent's execution role may do with memory is held to its own actors:
it reads and writes its own partition in the bucket and writes nothing on the memory
index (what a SEARCH there can learn about other agents' records is confined by the
index's engine, not by this command: the release notes say how far). Agents deployed by a
release before that rule have a role that reaches the whole store, and the memory index
maps every agent role to its read-write role. Without
``--apply`` this LISTS, per agent, the memory statements of its role as they are and as
they will be, whether its own (read-only) role on the index and its entry as a
sender of extraction messages exist, and the agent roles the read-write mapping still
names. With ``--apply`` it writes them, in that order, one agent after the other; the
agent roles leave the read-write mapping last, and only when every agent has its own role
on the index. No agent is deployed again and no runtime is touched: the role is the same
role. A step that cannot be done is listed and the others go on; the exit status is 1
while anything is left or failed, so run the list again afterwards.

It narrows an agent's OWN role. An agent with memory on whose runtime uses the shared
execution role (per-agent roles turned off, or the agent was published while they were
off) is listed as NOT NARROWED, with what to do, and the exit status stays 1 while there
is one — as it does while per-agent roles are off: this command never reports an
environment as narrowed that it could not narrow.

``unowned`` — the memory filed under a user name that no account has (an account deleted
before deleting an account removed its memory). Lists the agent, the name and where the
memory lies; removes nothing. Whether to delete what it lists is the environment owner's
decision.

``forget --user-name <name>`` — what follows that decision, one name at a time: counts the
memory partitions, objects and long-term records filed under the name; with ``--apply``
deletes them (every agent's memory of that name, by exact actor). Refused, with nothing
deleted, while an account of that name exists: that memory is a person's.

Prints role names, agent names and resource patterns. No record, event or key material.
"""

import argparse
import sys


def _resources(statement: dict) -> str:
    resource = statement.get("Resource")
    resources = resource if isinstance(resource, list) else [resource]
    text = ", ".join(str(r) for r in resources)
    condition = statement.get("Condition")
    if condition:
        prefixes = [v for keys in condition.values() if isinstance(keys, dict)
                    for v in (keys.get("s3:prefix") or [])]
        text += f" (s3:prefix {', '.join(prefixes)})"
    return text


def _actions(statement: dict) -> str:
    action = statement.get("Action")
    return ", ".join(action if isinstance(action, list) else [str(action)])


def _print_plan(plan, out) -> None:
    for row in plan.agents:
        state = "to change" if row.pending else "as it should be"
        print(f"agent {row.name} ({row.agent_id}) · workspace {row.workspace_id} · "
              f"role {row.role}: {state}", file=out)
        if row.unreadable:
            print(f"    NOT READ: {row.unreadable}", file=out)
        if row.narrow_policy:
            print("    role policy, memory statements now:", file=out)
            for statement in row.before:
                print(f"      {statement.get('Sid')}: {_actions(statement)} on "
                      f"{_resources(statement)}", file=out)
            print("    will be:", file=out)
            for statement in row.after:
                print(f"      {statement.get('Sid')}: {_actions(statement)} on "
                      f"{_resources(statement)}", file=out)
        if row.make_index_role:
            print("    memory index: its own security role is missing or differs — will be "
                  "written (search and read by id, no write; document-level security on "
                  "this agent's records)", file=out)
        if row.register_sender:
            print("    extraction: its role is not registered as the agent's sender, or the "
                  "registered providers changed — will be registered", file=out)
        for step, why in row.failed.items():
            print(f"    FAILED {step}: {why}", file=out)
    if plan.stale_index_roles:
        print("memory index: security roles of agents that are gone or have no memory grant "
              "— will be removed:", file=out)
        for agent_id in plan.stale_index_roles:
            print(f"    {agent_id}", file=out)
    if plan.mapping_unreadable:
        print(f"security roles and mappings of the memory index: NOT READ "
              f"({plan.mapping_unreadable})", file=out)
    elif plan.mapped_agent_roles:
        print("read-write mapping of the memory index still names agent roles — will be "
              "taken out:", file=out)
        for entry in plan.mapped_agent_roles:
            print(f"    {entry}", file=out)
    else:
        print("read-write mapping of the memory index: names no agent role", file=out)
    if plan.mapping_failed:
        print(f"    FAILED: {plan.mapping_failed}", file=out)


_NOT_ON_ITS_OWN_ROLE = """\
  This release narrows an agent's OWN execution role. For the agents above nothing is
  narrowed: the role their runtime uses still reaches the whole memory store and writes
  the memory index. And their long-term memory is not written any more: the extraction
  function acts only on messages sent by an agent's own, registered role. (An agent
  whose role was NOT READ is not known to be on its own role: a runtime that was deleted
  outside the console reads so until the agent is deleted in the console.)"""
_WHAT_TO_DO = """\
  What to do: have per-agent execution roles on (the default — take
  LAUNCHPAD_PER_AGENT_EXECUTION_ROLES=false out of the host's environment file, or
  per_agent_execution_roles: false out of config/launchpad.yaml, and restart the back
  end), re-publish each agent listed (Agents -> re-publish; that makes its own role and
  moves the runtime onto it), then run this list again."""
_SWITCH_OFF_ONLY = """\
  No agent with memory on runs on the shared role now, but each one published or
  re-published while the switch is off will: its role will not be narrowed and its
  long-term memory will not be written."""


def _print_not_covered(plan, out) -> None:
    from app.services import memory_access

    if plan.per_agent_roles_off:
        print("per-agent execution roles are turned OFF in this environment: every agent "
              "published now runs on the shared execution role.", file=out)
    if plan.not_covered:
        print("NOT NARROWED — agents with memory on whose runtime does not use a role of "
              "its own:", file=out)
    for row in plan.not_covered:
        why = {
            memory_access.SHARED_ROLE: f"its runtime uses the shared execution role "
                                       f"{row.detail}",
            memory_access.OTHER_ROLE: f"its runtime uses the role {row.detail or '(none)'}, "
                                      "not the agent's own",
            memory_access.NOT_READ: f"the role its runtime uses was NOT READ ({row.detail}) "
                                    "— not known to be its own",
        }[row.why]
        print(f"    agent {row.name} ({row.agent_id}) · workspace {row.workspace_id}: {why}",
              file=out)
    if plan.not_covered:
        print(_NOT_ON_ITS_OWN_ROLE, file=out)
    elif plan.per_agent_roles_off:
        print(_SWITCH_OFF_ONLY, file=out)
    if plan.per_agent_roles_off or plan.not_covered:
        print(_WHAT_TO_DO, file=out)


def narrow(apply: bool, out=sys.stdout) -> int:
    from app.core.db import SessionLocal
    from app.services import memory_access

    db = SessionLocal()
    try:
        if apply:
            result = memory_access.apply(db, log=lambda line: print(line, file=out))
        else:
            result = memory_access.plan(db)
    finally:
        db.close()
    _print_plan(result, out)
    _print_not_covered(result, out)
    left = sum(1 for row in result.agents if row.pending)
    failures = result.failures
    if not result.agents:
        print("no agent role carries a memory grant", file=out)
    if failures:
        print(f"{len(failures)} could not be done or read:", file=out)
        for line in failures:
            print(f"    {line}", file=out)
    status = 0
    if left or result.mapped_agent_roles or result.stale_index_roles or failures:
        verb = "left after this run" if apply else "to change"
        print(f"{left} agent role(s) {verb}; "
              f"{len(result.mapped_agent_roles)} agent role entr(ies) in the read-write "
              f"mapping; {len(result.stale_index_roles)} index role(s) without an agent"
              + ("" if apply else " — nothing was changed (give --apply)"), file=out)
        status = 1
    if result.not_covered:
        unread = sum(1 for row in result.not_covered if row.why == memory_access.NOT_READ)
        print(f"{len(result.not_covered) - unread} agent(s) with memory on are not narrowed "
              f"and cannot be by this command; of {unread} more the runtime's role was not "
              "read (see above)", file=out)
        status = 1
    if result.per_agent_roles_off:
        print("per-agent execution roles are off: this command does not pass until they "
              "are on", file=out)
        status = 1
    if status:
        return status
    # What this says is what was read: the roles' policies, the index's roles and mappings,
    # the sender entries. Reading other agents' records through a search is confined by
    # document-level security in the index's own engine — measured per engine version, not
    # by this command (the release notes say on which it was).
    print("nothing to change: each agent's role reads and writes its own memory in the "
          "bucket, searches the memory index under document-level security on its own "
          "records and writes nothing on the memory index. This does not say what a search "
          "can learn about other agents' records: that depends on the index's engine — see "
          "the release notes.", file=out)
    return 0


def unowned(out=sys.stdout) -> int:
    from app.core.config import get_settings
    from app.core.db import SessionLocal
    from app.models.ledger import Agent, User
    from app.services import memory_access, person_memory, users

    db = SessionLocal()
    try:
        names = {row.username for row in db.query(User).all()}
        names.add(get_settings().auth_username)
        names.add(users.OPEN_CONSOLE_ACTOR)      # the operator of a console without sign-in
        agents = {row.id: row.name for row in db.query(Agent).filter(Agent.status != "deleted")}
        rows = person_memory.unowned(memory_access.contexts(db).values(), names, agents)
    finally:
        db.close()
    for row in rows:
        where = " + ".join(part for part, there in (
            ("events and snapshots", row.in_snapshots), ("long-term records", row.in_records))
            if there)
        agent = agents.get(row.agent_id) or "(agent deleted)"
        print(f"user name {row.human} · agent {agent} ({row.agent_id}) · {where}", file=out)
    print(f"{len(rows)} memory partition(s) are filed under a user name no account has; "
          "nothing was deleted", file=out)
    return 0


def forget(user_name: str, apply: bool, out=sys.stdout) -> int:
    from app.core.config import get_settings
    from app.core.db import SessionLocal
    from app.models.ledger import User
    from app.services import memory_access, person_memory

    db = SessionLocal()
    try:
        taken = (db.query(User).filter(User.username == user_name).first() is not None
                 or user_name == get_settings().auth_username)
        workspaces = list(memory_access.contexts(db).values())
    finally:
        db.close()
    if taken:
        print(f"refused: an account named {user_name} exists — its memory is that person's; "
              "nothing was deleted", file=out)
        return 2
    held = person_memory.held(workspaces, user_name)
    print(f"user name {user_name}: {held.actors} memory partition(s) · {held.objects} "
          f"object(s) · {held.records} long-term record(s)", file=out)
    for line in held.failed:
        print(f"    NOT READ: {line}", file=out)
    if not apply:
        print("nothing was deleted (give --apply)", file=out)
        return 1 if held.actors or held.failed else 0
    done = person_memory.purge(workspaces, user_name)
    print(f"deleted: {done.actors} memory partition(s) · {done.objects} object(s) · "
          f"{done.records} long-term record(s)", file=out)
    for line in done.failed:
        print(f"    FAILED: {line}", file=out)
    return 1 if done.failed else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    narrow_cmd = sub.add_parser("narrow", help="list what narrowing the agent roles changes")
    narrow_cmd.add_argument("--apply", action="store_true", help="change it (default: list)")
    sub.add_parser("unowned", help="list memory filed under a user name no account has")
    forget_cmd = sub.add_parser("forget", help="count, or delete, the memory under one such name")
    forget_cmd.add_argument("--user-name", required=True)
    forget_cmd.add_argument("--apply", action="store_true", help="delete (default: count)")
    args = ap.parse_args(argv)
    if args.command == "narrow":
        return narrow(args.apply)
    if args.command == "forget":
        return forget(args.user_name, args.apply)
    return unowned()


if __name__ == "__main__":
    sys.exit(main())
