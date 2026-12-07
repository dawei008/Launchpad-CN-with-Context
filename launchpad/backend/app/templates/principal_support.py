"""Rendering seam of the per-user principal carrier (contract I2 in
docs/cn/interfaces/policy-principal-contracts.md).

ONE module source, ``principal_carrier.py.tmpl``, plus five one-line splice placeholders:

- ``__LAUNCHPAD_PRINCIPAL_SOURCE__`` (``strands_agent/main.py.tmpl``): the carrier module;
- ``__LAUNCHPAD_PRINCIPAL_CAPTURE__`` (the entrypoint): the turn's events wrapped in
  ``launchpad_principal_turn(payload, …)`` — the token is set when the turn starts and cleared
  in its ``finally`` (turn-scoped);
- ``__LAUNCHPAD_PRINCIPAL_RENEWAL__`` (the entrypoint's first lines): a request that only
  renews the running turn's credentials (``payload["launchpad"]["renew"]``) is answered by the
  carrier and never becomes a turn — before the entrypoint refuses its empty prompt;
- ``__LAUNCHPAD_PRINCIPAL_EXECUTOR__`` (the agent builder): ``SequentialToolExecutor`` for an
  agent with governed tools (the engine's per-session history needs calls in order);
- ``__LAUNCHPAD_PRINCIPAL_INJECT__`` (``sigv4_gateway_transport.py.tmpl``'s auth flow): the
  request it signs carries the token in ``params._meta`` and the policy-session header.

Everything renders ONLY when the deployer says the carrier is on
(``policy_enforcement.principal_carrier_for``); off, every placeholder line is removed so the
output carries nothing of the carrier (``test_principal_render.py``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

CARRIER_TEMPLATE = Path(__file__).with_name("principal_carrier.py.tmpl")
CARRIER_START = "# <launchpad-principal-carrier:v1>"
CARRIER_END = "# </launchpad-principal-carrier:v1>"

PH_SOURCE = "__LAUNCHPAD_PRINCIPAL_SOURCE__"
PH_CAPTURE = "__LAUNCHPAD_PRINCIPAL_CAPTURE__"
PH_EXECUTOR = "__LAUNCHPAD_PRINCIPAL_EXECUTOR__"
PH_INJECT = "__LAUNCHPAD_PRINCIPAL_INJECT__"
PH_RENEWAL = "__LAUNCHPAD_PRINCIPAL_RENEWAL__"
MAIN_PLACEHOLDERS = (PH_SOURCE, PH_CAPTURE, PH_EXECUTOR, PH_RENEWAL)

CAPTURE_SNIPPET = (
    "turn = launchpad_principal_turn(payload, turn)  # <launchpad-principal-capture:v1>")
EXECUTOR_SNIPPET = (
    "# <launchpad-principal-executor:v1>  # --- governed tools run in order ---\n"
    "from strands.tools.executors import SequentialToolExecutor\n"
    'kwargs["tool_executor"] = SequentialToolExecutor()\n'
    "# </launchpad-principal-executor:v1>"
)
RENEWAL_SNIPPET = (
    "# <launchpad-principal-renewal:v1>  # --- a renewal for the running turn is not a turn ---\n"
    "_launchpad_renewed = launchpad_renew(payload)\n"
    "if _launchpad_renewed is not None:\n"
    '    yield {"launchpad_renewed": _launchpad_renewed}\n'
    "    return\n"
    "# </launchpad-principal-renewal:v1>"
)
INJECT_SNIPPET = "request = _launchpad_with_principal(request)  # <launchpad-principal-inject:v1>"



def carries_principal(sources: Iterable[str]) -> bool:
    """Whether rendered code puts the turn's principal token on the Gateway requests it
    signs: the injection line is in the transport of one of its files (the Strands
    entrypoint itself, a Harness bundle's ``mcp_client/client.py``). Read off the code that
    is packaged — what a deploy decided, or what the spec would render now, is not it."""
    return any(INJECT_SNIPPET in source for source in sources)


def render_optional_line(code: str, placeholder: str, source: str) -> str:
    """Replace the line that holds ``placeholder`` with ``source`` (each line re-indented to
    the placeholder's column) — or remove the whole line, newline included, when ``source``
    is empty. The placeholder must stand alone on its line, exactly once."""
    pattern = re.compile(rf"^([ \t]*){re.escape(placeholder)}[ \t]*\n", re.MULTILINE)
    matches = list(pattern.finditer(code))
    if len(matches) != 1:
        raise ValueError(f"{placeholder} must appear exactly once on its own line "
                         f"(found {len(matches)})")
    match = matches[0]
    if not source:
        return code[: match.start()] + code[match.end():]
    indent = match.group(1)
    body = "\n".join((indent + line) if line else "" for line in source.rstrip("\n").split("\n"))
    return code[: match.start()] + body + "\n" + code[match.end():]

def render_carrier_source() -> str:
    """The carrier module source: the same text for every spec."""
    return CARRIER_TEMPLATE.read_text(encoding="utf-8")


def render_principal_placeholders(code: str, *, enabled: bool) -> str:
    """The four placeholders of the Strands entrypoint in one pass."""
    code = render_optional_line(code, PH_SOURCE,
                                render_carrier_source().rstrip("\n") if enabled else "")
    code = render_optional_line(code, PH_CAPTURE, CAPTURE_SNIPPET if enabled else "")
    code = render_optional_line(code, PH_RENEWAL, RENEWAL_SNIPPET if enabled else "")
    return render_optional_line(code, PH_EXECUTOR, EXECUTOR_SNIPPET if enabled else "")


def render_transport(transport: str, *, enabled: bool) -> str:
    """The SigV4 transport block with (or without) the principal injection line."""
    return render_optional_line(transport, PH_INJECT, INJECT_SNIPPET if enabled else "")
