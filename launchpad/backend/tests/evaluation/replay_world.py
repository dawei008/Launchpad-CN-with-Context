"""A Runtime under replay with its memory, for the replay-partition tests.

``ReplayWorld`` is a data-plane client (``invoke_agent_runtime``) in front of the REAL
runtime memory library — the module ``templates/strands_agent`` renders into every
generated agent, loaded as the suite's ``test_memory_runtime`` loads it, over the hermetic
S3 / OpenSearch / SQS fakes. A turn does what the template's ``_turn_events`` does with
memory, in its order: the actor is ``payload["actor_id"]`` (``default`` without one), the
session manager and the hooks are built for (actor, session), ``recall_context(actor,
prompt)`` is put in front of the model, and after the answer the hook files the turn event
and queues the extraction. The model is a stand-in that answers with what it was shown, so
a test reads straight off the answer what the agent recalled. ``extract()`` stands in for
the extractor Lambda: one fact per queued turn, in the partition the message names, and a
message whose turn event is gone is dropped (``lambdas/memory_extractor/handler.py``).

One store for every agent, as deployed: a memory namespace is keyed on the actor only.
"""

from __future__ import annotations

import io
import json
import types
from datetime import UTC, datetime
from typing import Any

from strands.hooks import AfterInvocationEvent

from app.services import opensearch_http as core
from tests.test_memory_runtime import MEM_ENV, SPEC, _load

STORE = MEM_ENV["LAUNCHPAD_MEMORY_ID"]
BUCKET = MEM_ENV["LAUNCHPAD_MEMORY_BUCKET"]
INDEX = core.memory_index("t1")
JOBS_INDEX = core.jobs_index("t1")
SUBSTRATE = {
    "memory_id": STORE, "memory_bucket": BUCKET, "memory_prefix": "memory",
    "memory_os_endpoint": MEM_ENV["LAUNCHPAD_MEMORY_OS_ENDPOINT"],
    "memory_queue_url": MEM_ENV["LAUNCHPAD_MEMORY_QUEUE_URL"], "artifacts_bucket": "artifacts",
}


def arn(agent_id: str) -> str:
    return f"arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:runtime/{agent_id}-rt"


class ReplayWorld:
    def __init__(self, tmp_path, monkeypatch) -> None:
        for key, value in MEM_ENV.items():
            monkeypatch.setenv(key, value)
        self.mod = _load(SPEC, tmp_path, monkeypatch, "replay_world_main")
        fakes = self.mod._fakes
        self.s3, self.sqs, self.os, self.emb = fakes["s3"], fakes["sqs"], fakes["os"], fakes["emb"]
        self.os.ensure_index(JOBS_INDEX, core.jobs_index_body())
        self.calls: list[dict[str, Any]] = []
        self._extracted = 0
        self._snapshots: dict[str, Any] = {}

        world = self

        class _Recorder:  # where the real SnapshotSessionManager would write
            def __init__(self, session_id, bucket, prefix="", **_kw):
                world._snapshots.update(session_id=session_id, bucket=bucket, prefix=prefix)

        monkeypatch.setattr(self.mod, "S3SessionManager", _Recorder)
        monkeypatch.setattr(
            self.mod, "SnapshotSessionManager",
            type("Snap", (_Recorder,), {"__init__": self.mod.SnapshotSessionManager.__init__}),
        )

    # ── the data plane ──
    def invoke_agent_runtime(self, **params: Any) -> dict[str, Any]:
        payload = json.loads(params["payload"])
        session_id = params["runtimeSessionId"]
        prompt = str(payload.get("prompt") or "")
        actor = str(payload.get("actor_id", "default"))  # the template's own line
        self.calls.append({"runtime_arn": params["agentRuntimeArn"], "session_id": session_id,
                           "actor_id": actor, "prompt": prompt, "payload": payload})
        if self.mod.make_session_manager(actor, session_id) is not None:
            key = f"{self._snapshots['prefix']}/session_{session_id}/session.json"
            self.s3.put_object(Bucket=self._snapshots["bucket"], Key=key, Body=b"{}")
        known = self.mod.recall_context(actor, prompt)
        answer = f"answer to {prompt!r}; known: [{known}]"
        for hook in self.mod.make_memory_hooks(actor, session_id):
            callbacks: dict[Any, Any] = {}
            hook.register_hooks(types.SimpleNamespace(
                add_callback=lambda kind, cb, _c=callbacks: _c.__setitem__(kind, cb)))
            agent = types.SimpleNamespace(messages=[
                {"role": "user", "content": [{"text": prompt}]},
                {"role": "assistant", "content": [{"text": answer}]},
            ])
            callbacks[AfterInvocationEvent](types.SimpleNamespace(agent=agent, result=answer))
        return {"response": io.BytesIO(json.dumps({"result": answer}).encode()),
                "contentType": "application/json"}

    # ── the extractor ──
    def extract(self) -> int:
        """File one fact per queued turn; returns how many were filed."""
        filed = filed_or_dropped = 0
        pending, self._extracted = self.sqs.sent[self._extracted:], len(self.sqs.sent)
        for _url, message in pending:
            actor, session_id = message["actor_id"], message["session_id"]
            job_id = f"ex{self._extracted - len(pending) + filed_or_dropped:04d}"
            filed_or_dropped += 1
            try:
                event = json.loads(self.s3.get_object(
                    Bucket=BUCKET, Key=message["event_key"])["Body"].read())
            except Exception:  # noqa: BLE001 — the turn event is gone: the message is dropped
                continue
            said = event["payload"][0]["conversational"]["content"]["text"]
            self.os.put_doc(INDEX, f"rec-{job_id}", {
                "store_id": message["store_id"], "workspace_id": "default", "actor_id": actor,
                "namespace": f"/facts/{actor}", "strategy": "semantic", "session_id": session_id,
                "text": f"The user said: {said}", "embedding": self.emb.embed(said),
                "created_at": datetime.now(UTC).isoformat(), "source_event_ids": [],
            })
            self.os.put_doc(JOBS_INDEX, job_id, {
                "job_id": job_id, "kind": "memory_extract", "store_id": message["store_id"],
                "actor_id": actor, "session_id": session_id, "status": "COMPLETED",
                "created_at": datetime.now(UTC).isoformat(),
            })
            filed += 1
        return filed

    # ── what is there ──
    def actors(self) -> list[str]:
        return [call["actor_id"] for call in self.calls]

    def records(self, actor_prefix: str = "") -> list[str]:
        return sorted(doc["text"] for doc in self.os.indices[INDEX].values()
                      if str(doc.get("actor_id") or "").startswith(actor_prefix))

    def job_rows(self, actor_prefix: str = "") -> int:
        return sum(1 for doc in self.os.indices[JOBS_INDEX].values()
                   if str(doc.get("actor_id") or "").startswith(actor_prefix))

    def objects(self, actor_prefix: str = "") -> list[str]:
        root = f"memory/{STORE}/{actor_prefix}"
        return sorted(key for (_bucket, key) in self.s3.objects if key.startswith(root))
