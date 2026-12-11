#!/usr/bin/env python3
"""A stand-in for COA's entry, for walking the browser-driven acceptance items on one machine.

It answers what the console's data pages and the acceptance scripts ask of COA: the control
plane's routes under /api/, the question-answering runtime under /agentcore/serve/, the
runtime configuration and the health probe. It remembers what was created (data domains,
sources, proposals, metrics, the questions asked) and lets time do what the real services
do in the background: a scan finishes a moment after it was asked for, an induction leaves
a proposal. All data is invented.

Who is asking is read from the bearer token's claims WITHOUT checking its signature: this
is a stand-in on loopback. The token's issuer, expiry, audience and client are still required
to be what COA's entry requires (the console's back end for the API and the runtime, COA's
public client for MCP), so a request that carries no token, or a browser's, is refused as COA would.
A member of the group "Admin" is a platform administrator; anyone else holds no grant.

Every request is appended to --log as one JSON line (method, path, status, who, and
"unknown": true for a route this stand-in does not answer): the first place to look when a
page shows nothing.

    fake_coa.py --port 36810 --issuer https://<address>:<port>/idp/realms/platform \\
        --prefix coa9 --env local --log /dev/shm/.../coa-requests.jsonl
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

SCAN_SECONDS = 2.0  # how long a scan, an ingestion or an induction "runs"
QUESTIONS = Path(__file__).resolve().parents[2] / "sample-data" / "questions.json"
# Who COA's entry takes a request from. The data API and the question-answering runtime: the
# console's back end only, with the signed-in user's token it holds (audience below, issued
# to the console's client); a browser has no such token. The MCP endpoint: an external client
# that signed its user in at the realm with COA's public client.
CONSOLE_AUDIENCE, CONSOLE_CLIENT = "coa-console", "launchpad-web"
MCP_CLIENT = "coa-mcp-cli"
NOW = lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())  # noqa: E731


class World:
    def __init__(self, args):
        self.args = args
        self.lock = threading.RLock()
        self.namespaces: dict[str, dict] = {}
        self.sources: dict[str, dict] = {}  # source id -> source (with "namespaceId")
        self.proposals: dict[str, dict] = {}
        self.metrics: dict[str, dict] = {}
        self.traces: list[dict] = []
        self.grants: list[dict] = []
        self.opened: dict[str, dict] = {}  # namespace id -> who opened it to agents, and when

    def runtime_config(self) -> dict:
        a = self.args
        arn = f"arn:aws-cn:bedrock-agentcore:{a.region}:000000000000:runtime/{a.prefix}_{a.env}_{{}}-AbCd123456"
        return {
            "region": a.region,
            "stage": a.env,
            "authority": a.issuer,
            "clientId": CONSOLE_AUDIENCE,  # as a deployment's entry says: not a client of the realm
            "apiEndpoint": "/api/",
            "serveRuntimeArn": arn.format("context_manager"),
            "mcpRuntimeArn": arn.format("mcp_server"),
            "agentCoreEndpoint": "/agentcore/serve/",
            "mcpEndpoint": "/agentcore/mcp/",
            "version": "1.0.8",
            "queryTraceHistoryEnabled": True,
        }


def caller(world: World, header: str | None, mcp: bool = False) -> dict | None:
    """Who the bearer token says is asking; None when there is no usable token for this endpoint."""
    if not header or not header.startswith("Bearer "):
        return None
    parts = header[7:].split(".")
    if len(parts) != 3:
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except ValueError:
        return None
    audience = claims.get("aud") if isinstance(claims.get("aud"), list) else [claims.get("aud")]
    if claims.get("iss") != world.args.issuer or float(claims.get("exp", 0)) < time.time():
        return None
    if mcp:
        if claims.get("azp") != MCP_CLIENT:
            return None
    elif CONSOLE_AUDIENCE not in audience or claims.get("azp") != CONSOLE_CLIENT:
        return None
    email = str(claims.get("email") or claims.get("preferred_username") or claims.get("sub"))
    return {"email": email, "admin": "Admin" in (claims.get("groups") or []), "sub": claims.get("sub")}


class Refused(Exception):
    def __init__(self, status: int, error: str, message: str = ""):
        super().__init__(message or error)
        self.status, self.body = status, {"error": error, "message": message or error}


def api(world: World, method: str, path: str, query: dict, body: dict, who: dict) -> dict | tuple[int, dict]:
    """One control-plane route. Returns the answer (200), or (status, answer)."""

    def match(pattern: str):
        return re.fullmatch(pattern, path)

    def namespace(ns_id: str) -> dict:
        found = world.namespaces.get(ns_id)
        if not found:
            raise Refused(404, "NamespaceNotFoundError", f"namespace {ns_id} not found")
        if not who["admin"] and found["owner"] != who["email"]:
            raise Refused(403, "AccessDeniedError", "not admitted to the namespace")
        return found

    if path == "/namespaces" and method == "GET":
        visible = [n for n in world.namespaces.values() if who["admin"] or n["owner"] == who["email"]]
        return {"namespaces": visible}
    if path == "/namespaces" and method == "POST":
        if not who["admin"]:
            raise Refused(403, "AccessDeniedError", "creating a namespace needs a platform role")
        ns_id = str(uuid.uuid4())
        created = {
            "namespaceId": ns_id,
            "name": body.get("name"),
            "displayName": body.get("displayName") or body.get("name"),
            "description": body.get("description", ""),
            "owner": body.get("owner") or who["email"],
            "language": body.get("language", "en"),
            "status": "ACTIVE",
            "createdAt": NOW(),
            "updatedAt": NOW(),
            "canAccess": True,
        }
        world.namespaces[ns_id] = created
        return 201, {"namespace": created}
    if m := match(r"/namespaces/([^/]+)"):
        found = namespace(m.group(1))
        if method == "GET":
            return {"namespace": found}
        if method == "DELETE":
            if found["status"] != "ARCHIVED":
                raise Refused(409, "ConflictError", "archive the namespace first")
            del world.namespaces[m.group(1)]
            return 202, {"namespaceId": m.group(1), "status": "DELETING"}
    # ---- open to agents (control-plane agent_access/handler.py): the state, open (PUT), close (DELETE)
    if (m := match(r"/namespaces/([^/]+)/agent-access")) and method in ("GET", "PUT", "DELETE"):
        found = namespace(m.group(1))
        ns_id = found["namespaceId"]
        if method == "PUT":
            if found["status"] != "ACTIVE":
                raise Refused(409, "ConflictError", "only an active namespace can be opened to agents")
            world.opened.setdefault(ns_id, {"openedBy": who["email"], "openedAt": NOW()})
        elif method == "DELETE":
            world.opened.pop(ns_id, None)
        state = {
            "namespaceId": ns_id,
            "open": ns_id in world.opened,
            "openCount": len(world.opened),
            "limit": 10,
            "canChange": who["admin"] or found["owner"] == who["email"],
        }
        if state["open"]:
            state |= {"openedVia": "CONSOLE", **world.opened[ns_id]}
        return {"agentAccess": state}
    if (m := match(r"/namespaces/([^/]+)/status")) and method in ("PATCH", "PUT", "POST"):
        found = namespace(m.group(1))
        found["status"] = body.get("status", found["status"])
        return {"namespace": found}
    # ---- sources: registered, scanned a moment later, reviewed, approved
    if m := match(r"/namespaces/([^/]+)/sources"):
        found = namespace(m.group(1))
        if method == "GET":
            wanted = query.get("sourceType")
            rows = [source_row(world, x) for x in world.sources.values() if x["namespaceId"] == found["namespaceId"]]
            return {"items": [r for r in rows if not wanted or r["sourceType"] == wanted]}
        if method == "POST":
            return 201, source_row(world, new_source(world, found, body, who))
    if m := match(r"/namespaces/([^/]+)/sources/((?!upload-urls$)[^/]+)"):
        namespace(m.group(1))
        found = source(world, m.group(2))
        if method == "GET":
            return source_row(world, found, detail=True)
        if method == "DELETE":
            del world.sources[m.group(2)]
            return 202, {"sourceId": m.group(2), "status": "DELETING"}
    if (m := match(r"/namespaces/([^/]+)/sources/([^/]+)/approve")) and method == "POST":
        namespace(m.group(1))
        found = source(world, m.group(2))
        found["approved"] = True
        return 202, source_row(world, found)
    if (m := match(r"/namespaces/([^/]+)/sources/([^/]+)/tables")) and method == "GET":
        namespace(m.group(1))
        found = source(world, m.group(2))
        return {"items": [table_row(found, t) for t in found["tables"]] if scanned(found) else []}
    if (m := match(r"/namespaces/([^/]+)/sources/([^/]+)/tables/([^/]+)")) and method == "GET":
        namespace(m.group(1))
        found = source(world, m.group(2))
        table = next((t for t in found["tables"] if table_row(found, t)["tableId"] == m.group(3)), None)
        if table is None:
            raise Refused(404, "TableNotFoundError")
        return table_row(found, table, detail=True)
    if (m := match(r"/namespaces/([^/]+)/sources/([^/]+)/scan(/[^/]+)?")) and method == "GET":
        namespace(m.group(1))
        found = source(world, m.group(2))
        job = {
            "jobId": found["scanJobId"],
            "sourceId": found["sourceId"],
            "status": "COMPLETED" if scanned(found) else "RUNNING",
            "startedAt": found["createdAt"],
            "tablesDiscovered": len(found["tables"]) if scanned(found) else 0,
            "tablesScanned": len(found["tables"]) if scanned(found) else 0,
        }
        return job if m.group(3) else {"items": [{"at": found["createdAt"], "eventType": "SCAN", **job}]}
    # ---- documents are uploaded to addresses this stand-in hands out, then registered by upload id
    if (m := match(r"/namespaces/([^/]+)/(?:sources/)?upload-urls")) and method == "POST":
        namespace(m.group(1))
        upload = "up-" + uuid.uuid4().hex[:10]
        names = [f.get("filename") for f in body.get("files", [])]
        # In a deployment these are presigned S3 addresses. Here: a path on the console's own address
        # that env.sh adds to the console's site for this purpose (the page's policy allows itself).
        urls = [{"filename": n, "uploadUrl": f"/_e2e_uploads/{upload}/{quote(str(n))}"} for n in names]
        return {"uploadId": upload, "s3Prefix": f"uploads/{upload}/", "uploadUrls": urls}
    # ---- metrics
    if m := match(r"/namespaces/([^/]+)/metrics"):
        found = namespace(m.group(1))
        mine = [x for x in world.metrics.values() if x["namespaceId"] == found["namespaceId"]]
        if method == "GET":
            return {"metrics": mine}
        if method == "POST":
            metric = {**body, "namespaceId": found["namespaceId"], "metricId": "m-" + uuid.uuid4().hex[:8]}
            metric.update(definedBy=who["email"], effectiveFrom=NOW())
            world.metrics[f"{found['namespaceId']}/{body.get('name')}"] = metric
            return 201, {"metric": metric}
    if (m := match(r"/namespaces/([^/]+)/metrics/([^/]+)")) and method == "GET":
        found = namespace(m.group(1))
        metric = world.metrics.get(f"{found['namespaceId']}/{m.group(2)}")
        if not metric:
            raise Refused(404, "MetricNotFoundError")
        return {"metric": metric}
    # ---- ontology: an induction leaves a proposal a moment later; accepting it makes its classes live
    if (m := match(r"/namespaces/([^/]+)/induce")) and method == "POST":
        found = namespace(m.group(1))
        job_id = "job-" + uuid.uuid4().hex[:10]
        documents = "nstructured" in json.dumps(body) or "lexical" in json.dumps(body).lower()
        names = (
            ["Document", "Policy", "Topic"] if documents else ["Customer", "Order", "Product", "Supplier", "Shipment"]
        )
        base = f"http://coa.amazon.com/namespace/{found['namespaceId']}/ontology/induced#"
        world.proposals[job_id] = {
            "proposal_id": job_id,
            "job_id": job_id,
            "namespace": found["namespaceId"],
            "ontology_id": base.rstrip("#"),
            "proposal_type": "lexical_graph" if documents else "ontology",
            "source_type": "DOCUMENTS" if documents else "DATABASE",
            "status": "pending",
            "created_at": NOW(),
            "updated_at": NOW(),
            "readyAt": time.time() + SCAN_SECONDS,
            "classes": [{"uri": base + n, "label": n, "comment": f"Invented class {n}"} for n in names],
            "request": body,
        }
        return 202, {"job_id": job_id, "status": "pending", "created_at": NOW()}
    if (m := match(r"/namespaces/([^/]+)/induce/jobs/([^/]+)")) and method == "GET":
        namespace(m.group(1))
        job = world.proposals.get(m.group(2))
        if not job:
            raise Refused(404, "JobNotFoundError")
        done = time.time() >= job["readyAt"]
        return {
            "job_id": job["job_id"],
            "status": "completed" if done else "building_ontology",
            "created_at": job["created_at"],
        }
    if (m := match(r"/namespaces/([^/]+)/induce/datasources/induced")) and method == "GET":
        namespace(m.group(1))
        return {"datasources": []}
    if (m := match(r"/namespaces/([^/]+)/proposals")) and method == "GET":
        found = namespace(m.group(1))
        ready = [
            x
            for x in world.proposals.values()
            if x["namespace"] == found["namespaceId"] and time.time() >= x["readyAt"]
        ]
        wanted = query.get("status")
        return {"proposals": [proposal_row(x) for x in ready if not wanted or x["status"] == wanted]}
    if m := match(r"/namespaces/([^/]+)/proposals/([^/]+)"):
        namespace(m.group(1))
        found = world.proposals.get(m.group(2))
        if not found or time.time() < found["readyAt"]:
            raise Refused(404, "ProposalNotFoundError")
        if method == "GET":
            return proposal_row(found, detail=True)
    if (m := match(r"/namespaces/([^/]+)/proposals/([^/]+)/accept")) and method == "POST":
        namespace(m.group(1))
        found = world.proposals.get(m.group(2))
        if not found:
            raise Refused(404, "ProposalNotFoundError")
        found.update(status="accepted", updated_at=NOW())
        return {"proposal_id": found["proposal_id"], "status": "accepted", "ontology_id": found["ontology_id"]}
    if (m := match(r"/namespaces/([^/]+)/ontologies")) and method == "GET":
        found = namespace(m.group(1))
        live = live_classes(world, found["namespaceId"])
        if not live:
            return {"ontologies": []}
        onto = live[0]["uri"].split("#")[0]
        row = {"ontology_id": onto, "ontologyId": onto, "name": "induced", "graph_uri": onto, "status": "READY"}
        return {"ontologies": [{**row, "triple_count": 3 * len(live), "class_count": len(live), "created_at": NOW()}]}
    if (m := match(r"/namespaces/([^/]+)/graph/(search|ontology-overview|class)")) and method == "GET":
        found = namespace(m.group(1))
        live = live_classes(world, found["namespaceId"])
        onto = live[0]["uri"].split("#")[0] if live else ""
        if m.group(2) == "search":
            asked = (query.get("q") or "*").replace("*", "").lower()
            hits = [c for c in live if not asked or asked in c["label"].lower()]
            rows = [{"uri": c["uri"], "kind": "class", "label": c["label"], "labels": [c["label"]]} for c in hits]
            return {
                "total_count": len(rows),
                "hits": [{**r, "comment": "", "graph_uris": [onto], "score": 1} for r in rows],
            }
        if m.group(2) == "ontology-overview":
            classes = [{**c, "groundedTo": None, "matchType": None, "subClassOf": []} for c in live]
            return {
                "ontology_id": onto,
                "graph_uri": onto,
                "classes": classes,
                "objectProperties": [],
                "datatypeProperties": [],
            }
        one = next((c for c in live if c["uri"] == query.get("uri")), None)
        if not one:
            raise Refused(404, "ClassNotFoundError")
        return {"uri": one["uri"], "kind": "class", "labels": [one["label"]], "comments": [one["comment"]], "edges": []}
    if path == "/system-health" and method == "GET":
        if not who["admin"]:
            raise Refused(403, "AccessDeniedError")
        return {"status": "healthy", "dynamodb": "healthy", "neptuneKg": "healthy", "opensearch": "healthy"}
    if path == "/roles" and method == "GET":
        if not who["admin"]:
            raise Refused(403, "AccessDeniedError")
        return {"roles": [{"roleName": "platform-admin", "description": "Everything"}]}
    # The caller's own grants (grants/list_principal_grants_handler.py, `me` only): what the pages read to decide
    # which controls to offer. An administrator holds platform-admin; anybody else owns what they created.
    if path == "/principals/me/grants" and method == "GET":
        mine = [
            {
                "grantId": f"g-{n['namespaceId']}",
                "namespaceId": n["namespaceId"],
                "principalType": "User",
                "principalId": who["email"],
                "role": "namespace-owner",
            }
            for n in world.namespaces.values()
            if n["owner"] == who["email"]
        ]
        if who["admin"]:
            mine.insert(
                0,
                {
                    "grantId": "g-platform",
                    "namespaceId": "GLOBAL",
                    "principalType": "User",
                    "principalId": who["email"],
                    "role": "platform-admin",
                },
            )
        return {"grants": mine}
    if path == "/grants" and method == "GET":
        if not who["admin"]:
            raise Refused(403, "AccessDeniedError")
        return {"grants": world.grants}
    raise KeyError(path)


# The tables each kind of source "discovers": (name, description already in the catalog or None).
TABLES = {
    "GLUE_DATABASE": [("customers", "Customers of the shop"), ("orders", "One row per order"), ("products", None)],
    "JDBC_DATABASE": [("suppliers", "Suppliers"), ("shipments", "Shipments"), ("warehouses", None)],
    "S3": [],
}


def new_source(world: World, namespace: dict, body: dict, who: dict) -> dict:
    # What the wizard sends: {"sourceType": "DATABASE", "databaseSource": {"name", "glueConfiguration" |
    # "jdbcConfiguration"}} or {"sourceType": "DOCUMENTS", "documentSource": {"name", "uploadId" | ...}}.
    kind = body.get("sourceType") or "DATABASE"
    spec = body.get("databaseSource") or body.get("documentSource") or body
    glue, jdbc = spec.get("glueConfiguration"), spec.get("jdbcConfiguration")
    sub = "S3" if kind == "DOCUMENTS" else "GLUE_DATABASE" if glue else "JDBC_DATABASE"
    created = {
        "sourceId": str(uuid.uuid4()),
        "namespaceId": namespace["namespaceId"],
        "name": spec.get("name"),
        "description": spec.get("description", ""),
        "sourceType": kind,
        "sourceSubType": sub,
        "database": (glue or {}).get("databaseName") or (jdbc or {}).get("schemaFilter") or "documents",
        "tables": TABLES.get(sub, []),
        "createdAt": time.time(),
        "readyAt": time.time() + SCAN_SECONDS,
        "approved": False,
        "scanJobId": "scan-" + uuid.uuid4().hex[:8],
        "request": {k: v for k, v in spec.items() if k.endswith("Configuration")},
        "createdBy": who["email"],
    }
    world.sources[created["sourceId"]] = created
    return created


def source(world: World, source_id: str) -> dict:
    if source_id not in world.sources:
        raise Refused(404, "SourceNotFoundError", f"source {source_id} not found")
    return world.sources[source_id]


def scanned(found: dict) -> bool:
    return time.time() >= found["readyAt"]


def source_row(world: World, found: dict, detail: bool = False) -> dict:
    documents = found["sourceType"] == "DOCUMENTS"
    if not scanned(found):
        status = "INGESTING" if documents else "SCANNING"
    elif found["approved"]:
        status = "APPROVED"
    else:
        status = "COMPLETED" if documents else "PENDING_REVIEW"
    row = {k: found[k] for k in ("sourceId", "namespaceId", "name", "description", "sourceType", "sourceSubType")}
    row.update(status=status, tableCount=len(found["tables"]) if scanned(found) else 0)
    row.update(createdAt=found["createdAt"], updatedAt=found["createdAt"])
    if detail:
        row["databaseDetails"] = {
            **found["request"],
            "metadataEnrichmentEnabled": True,
            "queryEngine": "ATHENA",
            "tablesDiscovered": row["tableCount"],
            "tablesApproved": row["tableCount"] if found["approved"] else 0,
            "lastScanJobId": found["scanJobId"],
            "lastScanAt": found["createdAt"],
        }
    return row


def table_row(found: dict, table: tuple, detail: bool = False) -> dict:
    name, catalog_description = table
    row = {
        "tableId": f"{found['database']}.{name}",
        "name": name,
        "database": found["database"],
        "columnCount": 2,
        "columnsApproved": 2 if found["approved"] else 0,
        "reviewStatus": "APPROVED" if found["approved"] else "PENDING_REVIEW",
    }
    if detail:
        generated = f"Invented description of {name}, written by the stand-in's enrichment for the test."
        meta = {
            "description": catalog_description or generated,
            "enrichmentSource": "DETERMINISTIC" if catalog_description else "AI_GENERATED",
            "synonyms": [f"{name} list"],
            "reviewStatus": row["reviewStatus"],
        }
        columns = [
            {"name": f"{name[:-1]}_id", "dataType": "bigint", "nullable": False, "businessMetadata": dict(meta)},
            {"name": "name", "dataType": "string", "nullable": True, "businessMetadata": dict(meta)},
        ]
        row.update(columns=columns, businessMetadata=meta, primaryKey={"columns": [columns[0]["name"]]}, foreignKeys=[])
        row["technicalMetadata"] = {"columnCount": 2, "format": "csv", "location": "s3://example-bucket/x/"}
    return row


def live_classes(world: World, namespace_id: str) -> list[dict]:
    accepted = [x for x in world.proposals.values() if x["namespace"] == namespace_id and x["status"] == "accepted"]
    return [c for x in accepted for c in x["classes"]]


def proposal_row(found: dict, detail: bool = False) -> dict:
    row = {k: found[k] for k in ("proposal_id", "job_id", "namespace", "ontology_id", "proposal_type", "source_type")}
    row.update(status=found["status"], created_at=found["created_at"], updated_at=found["updated_at"])
    row["metadata"] = {"class_count": len(found["classes"]), "property_count": 0}
    if detail:
        lines = [f"@prefix : <{found['ontology_id']}#> .", "@prefix owl: <http://www.w3.org/2002/07/owl#> ."]
        lines.append("@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .")
        for c in found["classes"]:
            lines.append(
                f':{c["label"]} a owl:Class ; rdfs:label "{c["label"]}"@en ; rdfs:comment "{c["comment"]}"@en .'
            )
        row.update(ontology_turtle="\n".join(lines) + "\n", r2rml_turtle="")
    return row


def serve(world: World, body: dict, who: dict) -> dict:
    """One action of the question-answering runtime that answers with a single object."""
    action = body.get("action")
    if action == "listQueryTraces":
        found = world.namespaces.get(str(body.get("namespace")))
        if not found:
            return {"error": "NamespaceNotFoundError", "statusCode": 404, "requestId": "r"}
        if not who["admin"] and found["owner"] != who["email"]:
            return {"error": "AccessDeniedError", "statusCode": 403, "requestId": "r"}
        items = [t for t in world.traces if t["namespaceId"] == found["namespaceId"]]
        return {"items": items[::-1][:100], "nextToken": None, "scope": "namespace", "scanned": len(items)}
    if action == "getSessionHistory":
        return {"sessionId": body.get("sessionId"), "messages": [], "hasMore": False, "cursor": None}
    return {"error": "ValidationError", "statusCode": 400, "requestId": "r"}


def answer_events(world: World, body: dict, who: dict) -> list[dict]:
    """The events one question is answered with: steps, the answer in pieces, the result.

    A question of sample-data/questions.json gets an answer that states its reference figures
    and names, through the first tier the question expects; any other question gets a sentence.
    The query is recorded for the trace history, as serve does when a query ends.
    """
    asked = str(body.get("query") or body.get("question") or "")
    listed = json.loads(QUESTIONS.read_text(encoding="utf-8"))["questions"]
    known = next((q for q in listed if q["question"] == asked), None)
    tier = known["expect_tier"][0] if known else 2
    # An entry of "contains" that is a list names alternatives: any one of them will do.
    names = [c if isinstance(c, str) else str(c[0]) for c in known.get("contains", [])] if known else []
    facts = [str(n) for n in known.get("numbers", [])] + names if known else []
    answer = ("The figures are: " + "; ".join(facts) + ".") if facts else "The stand-in has no data for this question."
    request_id = str(body.get("requestId") or uuid.uuid4())
    namespace_id = str(body.get("namespace"))
    base = {"requestId": request_id, "timestamp": NOW(), "sessionId": body.get("sessionId")}
    sql = "SELECT 1 /* invented by the stand-in */" if tier in (1, 2) else None
    steps = [{"step": "intent_classification", "status": "success", "durationMs": 12, "detail": "invented"}]
    result = {
        "tier": tier,
        "confidence": {"score": 0.9, "rationale": "invented by the stand-in"},
        "synthesizedAnswer": answer,
        "queryUsed": sql,
        "resultRows": [{"value": f} for f in facts] if sql else [],
        "supportingContent": [] if sql else [{"documentName": "returns-policy.md", "title": "returns-policy.md"}],
        "trace": steps,
        "dataSources": [],
        "partial": False,
        "executionMode": "standard",
        "metadata": {"namespace": namespace_id, "modelId": "stand-in-model"},
    }
    world.traces.append(
        {
            "requestId": request_id,
            "namespaceId": namespace_id,
            "ts": NOW(),
            "entry": "playground",
            "principal": who["sub"],
            "principalLabel": who["email"],
            "mode": "standard",
            "answeredBy": {1: "tier1-metric", 2: "tier2-sql", 3: "tier3-retrieval"}.get(tier),
            "status": "ok",
            "totalMs": 30,
            "stepCount": len(steps),
            "truncated": False,
            "question": asked,
        }
    )
    events = [{**base, "type": "step", "payload": {"stepName": x["step"], **x}} for x in steps]
    events += [{**base, "type": "token", "payload": {"text": answer[i : i + 24]}} for i in range(0, len(answer), 24)]
    return [*events, {**base, "type": "done", "payload": {"result": result}}]


MCP_TOOLS = ("describe_schema", "list_metrics", "query")


def mcp(world: World, message: dict, who: dict) -> dict | None:
    """One JSON-RPC message of the MCP endpoint (streamable HTTP, answered as plain JSON)."""
    method, params = message.get("method"), message.get("params") or {}
    if method == "initialize":
        version = params.get("protocolVersion") or "2025-03-26"
        info = {"name": "stand-in for COA's MCP server", "version": "1.0.8"}
        result = {"protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": info}
    elif method == "tools/list":
        schema = {"type": "object", "properties": {"namespaceId": {"type": "string"}, "query": {"type": "string"}}}
        result = {"tools": [{"name": n, "description": f"invented {n}", "inputSchema": schema} for n in MCP_TOOLS]}
    elif method == "tools/call":
        arguments = params.get("arguments") or {}
        found = world.namespaces.get(str(arguments.get("namespaceId")))
        if not found or not (who["admin"] or found["owner"] == who["email"]):
            out, failed = {"error": "AccessDeniedError"}, True
        elif params.get("name") == "describe_schema":
            live = live_classes(world, found["namespaceId"])
            out, failed = {"classes": [{"uri": c["uri"], "label": c["label"]} for c in live]}, False
        elif params.get("name") == "list_metrics":
            mine = [x for x in world.metrics.values() if x["namespaceId"] == found["namespaceId"]]
            out, failed = {"metrics": [{"name": x.get("name"), "label": x.get("label")} for x in mine]}, False
        else:
            asked = {"query": arguments.get("query"), "namespace": found["namespaceId"]}
            done = answer_events(world, asked, who)[-1]["payload"]["result"]
            world.traces[-1]["entry"] = "mcp"
            out, failed = {"answer": done["synthesizedAnswer"], "tier": done["tier"]}, False
        result = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}], "isError": failed}
    elif "id" not in message:
        return None  # a notification
    else:
        return {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32601, "message": "no such method"}}
    return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}


def make_handler(world: World):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def record(self, status: int, who: dict | None, unknown: bool = False, body: object = None):
            row = {"at": NOW(), "method": self.command, "path": self.path, "status": status}
            row["who"] = (who or {}).get("email")
            if unknown:
                row.update(unknown=True, body=body)
            with world.lock, open(world.args.log, "a", encoding="utf-8") as log:
                log.write(json.dumps(row, ensure_ascii=False) + "\n")

        def answer(self, status: int, body: object, kind: str = "application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def handle_any(self):
            url = urlsplit(self.path)
            path, query = url.path, {k: v[0] for k, v in parse_qs(url.query).items()}
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {}
            if path == "/healthz":
                return self.answer(200, {"status": "ok"})
            if path == "/runtime-config.json":
                return self.answer(200, world.runtime_config())
            if path == "/":
                page = "<!doctype html><main><h1>stand-in for COA's entry</h1><p>no web interface</p></main>"
                return self.answer(200, page.encode(), "text/html; charset=utf-8")
            if path.startswith("/_e2e_uploads/") and self.command == "PUT":  # a "presigned" address: no token
                self.record(200, None)
                return self.answer(200, b"", "text/plain")
            who = caller(world, self.headers.get("Authorization"), mcp=path.rstrip("/") == "/agentcore/mcp")
            if path.startswith(("/api/", "/agentcore/")) and who is None:
                self.record(401, None)
                return self.answer(401, {"message": "Unauthorized"})
            if path.rstrip("/") == "/agentcore/serve":
                with world.lock:
                    frames = [serve(world, body, who)] if body.get("action") else answer_events(world, body, who)
                self.record(200, who)
                text = "".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames)
                return self.answer(200, text.encode(), "text/event-stream")
            if path.rstrip("/") == "/agentcore/mcp":
                if self.command != "POST":
                    self.record(405, who)
                    return self.answer(405, {"message": "Method Not Allowed"})
                with world.lock:
                    out = mcp(world, body, who)
                self.record(200 if out else 202, who)
                return self.answer(200, out) if out else self.answer(202, b"", "application/json")
            if path.startswith("/api/"):
                try:
                    with world.lock:
                        out = api(world, self.command, path[4:].rstrip("/") or "/", query, body, who)
                except Refused as refusal:
                    self.record(refusal.status, who)
                    return self.answer(refusal.status, refusal.body)
                except KeyError:
                    self.record(404, who, unknown=True, body=body)
                    return self.answer(404, {"message": f"the stand-in has no route {self.command} {path}"})
                status, out = out if isinstance(out, tuple) else (200, out)
                self.record(status, who)
                return self.answer(status, out)
            self.record(404, who, unknown=True)
            return self.answer(404, {"message": "Not Found"})

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any  # noqa: N815

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--issuer", required=True)
    ap.add_argument("--prefix", required=True)
    ap.add_argument("--env", required=True)
    ap.add_argument("--region", default="cn-northwest-1")
    ap.add_argument("--log", required=True)
    world = World(ap.parse_args())
    server = ThreadingHTTPServer(("127.0.0.1", world.args.port), make_handler(world))
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
