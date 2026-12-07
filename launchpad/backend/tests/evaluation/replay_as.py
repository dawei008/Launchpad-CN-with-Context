"""Who a hermetic replay is sent as. A replay names its initiator (contract I9 v3): tests
that plan or execute one without a signed-in caller use the built-in administrator — an
account without a ``users`` row, so nothing about it can lapse under a test."""

from __future__ import annotations

from app.services import eval_tokens

OPERATOR = eval_tokens.Initiator(username="local-admin", role="admin")


def confirmation(client, agent_id: str, **scope) -> dict[str, str]:
    """What the console adds to the request that starts a replay of a dataset:
    it asks the pre-start notice whose questions they are, and — when they are not the
    caller's and the caller has not run them before — sends back their fingerprint as
    ``confirm_questions`` (the caller ticked the notice's box). ``{}`` when nothing needs
    confirming or the notice cannot be had. ``scope``: ``dataset_id`` / ``cloud_dataset_id``
    / ``dataset_version`` / ``split`` / ``run_id``, as the notice takes them."""
    answer = client.get("/api/eval/replay-identity", params={"agent_id": agent_id, **scope})
    questions = (answer.json() or {}).get("questions") if answer.status_code == 200 else None
    if questions and questions.get("needs_confirmation"):
        return {"confirm_questions": questions["fingerprint"]}
    return {}
