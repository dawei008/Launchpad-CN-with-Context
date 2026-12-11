"""The Feishu channel process: a bot in Feishu answers with one Launchpad Agent, as the
person who asked. Contract: ``launchpad/docs/cn/interfaces/channels.md``.

It holds the platform's long connection and talks to Launchpad through ``/v1`` on loopback
only — never the ledger, never a console session, never AWS.
"""
