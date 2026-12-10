"""Strip the platform-appended Knowledge-bases section from a live system prompt.

Up to 1.0.9 the 方式B / zip deployers rendered ``spec.system_prompt`` plus a section
describing the agent's knowledge bases, so a prompt revised from the LIVE agent — an AI
recommendation — of an agent published by such a release carries that section. Storing it
back as the spec prompt would publish a section about tools the agent no longer has. The
section is cut from its first line through its closing line, whatever the bullet lines
between them say (a revision may have reflowed them).

Kept for 1.0.10 only: an agent published by 1.0.9 or earlier with a knowledge base keeps the
section until it is published again, and the 1.0.10 upgrade list has the operator re-publish
every such agent at its last step. 1.0.11 upgrades from 1.0.10 only, so it deletes this module
and its two calls in `evaluation/routers.py`.
(CN twin of the Global ``deployer/harness.strip_generated_prompt``, which reads the
managed-Harness prompt.)
"""

_KB_MARKER = "\n## Knowledge bases\nTwo retrieval tools are mounted for you."
_KB_END = "explicitly when retrieval returns nothing relevant."


def strip_generated_prompt(text: str) -> str:
    start = text.find(_KB_MARKER)
    if start < 0:
        return text
    end = text.find(_KB_END, start)
    tail = text[end + len(_KB_END):] if end >= 0 else ""
    return (text[:start] + tail).rstrip()
