#!/usr/bin/env python3
"""An operator's part of a chat channel (`docs/cn/interfaces/channels.md`,
`docs/cn/interfaces/deploy.md` §16), on the console host, as the back end's own user with
its settings. Run through `scripts/feishu-channel.sh`, which also writes the channel
process's files — this script only reads and writes the ledger.

    feishu_channel.py register --agent ID --name NAME --app-id cli_… [--tenant-key K]
                               [--workspace W] --emit-key
    feishu_channel.py set-tenant --channel C --tenant-key K
    feishu_channel.py end --channel C
    feishu_channel.py list
    feishu_channel.py bindings [--account NAME|ID] [--sender ID|TAIL] [--channel C] [--limit N]

Every answer is one JSON document on stdout. `register` answers the channel key — once,
and only into a pipe: it refuses to write it to a terminal. Nothing else here ever shows
a secret. `bindings` is the record of who was bound to which sender, when, and when and
why it ended; it outlives the credential, the channel and the account.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="action", required=True)
    register = sub.add_parser("register")
    register.add_argument("--agent", required=True)
    register.add_argument("--name", required=True)
    register.add_argument("--app-id", required=True)
    register.add_argument("--tenant-key", default=None)
    register.add_argument("--workspace", default=None)
    register.add_argument("--emit-key", action="store_true")
    tenant = sub.add_parser("set-tenant")
    tenant.add_argument("--channel", required=True)
    tenant.add_argument("--tenant-key", required=True)
    end = sub.add_parser("end")
    end.add_argument("--channel", required=True)
    sub.add_parser("list")
    bindings = sub.add_parser("bindings")
    bindings.add_argument("--account", default=None)
    bindings.add_argument("--sender", default=None)
    bindings.add_argument("--channel", default=None)
    bindings.add_argument("--limit", type=int, default=200)
    args = parser.parse_args(argv)

    if args.action == "register" and (not args.emit_key or sys.stdout.isatty()):
        # the key exists once, in this answer: it goes to the wrapper that stores it
        print("register answers the channel key: run it through scripts/feishu-channel.sh "
              "(--emit-key, into a pipe), never onto a terminal", file=sys.stderr)
        return 2

    from app.core.config import get_settings
    from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
    from app.core.errors import AppError
    from app.services import channels, oidc

    with SessionLocal() as db:
        try:
            if args.action == "register":
                row, key = channels.register(
                    db, kind=channels.KIND_FEISHU,
                    workspace_id=args.workspace or DEFAULT_WORKSPACE_ID, agent_id=args.agent,
                    name=args.name, app_id=args.app_id, tenant_key=args.tenant_key,
                    created_by="operator")
                answer = {"channel_id": row.id, "agent_id": row.agent_id,
                          "workspace_id": row.workspace_id, "app_id": row.app_id,
                          "tenant_key": row.tenant_key, "name": row.name, "key": key}
            elif args.action == "set-tenant":
                row = channels.set_tenant(db, args.channel, args.tenant_key)
                answer = {"channel_id": row.id, "tenant_key": row.tenant_key}
            elif args.action == "end":
                if not oidc.enabled(get_settings()) and channels.keeps_sign_ins(db, args.channel):
                    # the bindings keep sign-ins that must be revoked at the identity
                    # provider; without its settings they would only be forgotten here
                    print("this process has no identity provider settings: run the command "
                          "through scripts/feishu-channel.sh, which reads the back end's",
                          file=sys.stderr)
                    return 2
                answer = {"channel_id": args.channel,
                          "ended_credentials": channels.end(db, args.channel)}
            elif args.action == "list":
                answer = {"channels": channels.list_channels(db)}
            else:
                answer = {"events": channels.history(
                    db, account=args.account, sender=args.sender, channel_id=args.channel,
                    limit=args.limit)}
        except AppError as error:
            print(json.dumps({"error": error.code, "message": error.message},
                             ensure_ascii=False))
            return 1
    print(json.dumps(answer, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
