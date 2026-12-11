# The Feishu channel process

A bot in Feishu that answers with ONE Launchpad Agent, as the person who asked. It holds the
platform's long connection (the official SDK, `lark-oapi`) and calls Launchpad's `/v1` on
the host's loopback with the access credential of the person who wrote.

- Contract: `launchpad/docs/cn/interfaces/channels.md`.
- The host's side (its unit, what it can reach, the operator's command):
  `launchpad/docs/cn/interfaces/deploy.md` §16.

| | |
|---|---|
| `feishu_channel/channel.py` | what the bot does with a message: which events count, binding, the turn, the answer that is not sent when the binding ended meanwhile |
| `feishu_channel/feishu.py` | the SDK: the long connection, a reply, the one notice |
| `feishu_channel/launchpad.py` | `/v1` on loopback, and nowhere else |
| `feishu_channel/store.py` | bound senders' credentials (encrypted), requests under way, message ids |
| `feishu_channel/config.py` | settings from the unit's environment file, the two secrets from systemd's credentials |
| `packaging/` | the two units, root's step that fetches the application secret, the isolation probe |
| `tests/` | the logic with stand-ins on both sides; the process with the real SDK against a stand-in platform (`fake_feishu.py`) |

It is installed and started by `launchpad/scripts/feishu-channel.sh register` on the console
host; it is not started by hand. It calls no cloud API and has no cloud credentials.

## Tests

```bash
uv sync --frozen
uv run ruff check .
uv run pytest -q            # through the queue script on a shared development machine
```
