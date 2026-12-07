#!/usr/bin/env python3
"""Read-only: lines of the environment's runtime and entry logs between two UTC times of today.

    logs.py audit   HH:MM:SS HH:MM:SS     COA's audit lines of the dedicated MCP runtime (this round's users by tag)
    logs.py events  HH:MM:SS HH:MM:SS     cut / resend / start-up events of the three runtimes and the entry
    logs.py raw <fragment> HH:MM:SS HH:MM:SS [chars]

Account ids, addresses, e-mail addresses and tokens are masked; this round's users are shown by their tag.
"""
import datetime as dt
import json
import re
import sys


import iv

V = iv.V
PREFIX = iv.PREFIX
logs = iv.session.client("logs")
RUNTIMES = f"/aws/bedrock-agentcore/runtimes/{V['SCL_PREFIX']}_{V['LPCOA_COA_ENV']}_"
ENTRY = f"/ecs/{V['SCL_PREFIX']}-{V['LPCOA_COA_ENV']}-entry"
DAY = dt.datetime.now(dt.timezone.utc).date()


def ms(t: str) -> int:
    return int(dt.datetime.combine(DAY, dt.time.fromisoformat(t), dt.timezone.utc).timestamp() * 1000)


def mask(x: str) -> str:
    x = re.sub(rf"{PREFIX}-([a-z]+)@example\.com", r"<user \1>", x)
    x = re.sub(r"[A-Za-z0-9._-]+@[A-Za-z0-9.-]+\.[a-z]+", "<EMAIL>", x)
    x = re.sub(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_.-]+", "<TOKEN>", x)
    x = re.sub(r"\d{12}", "<ACCOUNT>", x)
    return re.sub(r"\b\d{1,3}(\.\d{1,3}){3}\b", "<IP>", x)


def groups(fragment: str) -> list[str]:
    found = []
    for page in logs.get_paginator("describe_log_groups").paginate(logGroupNamePrefix=RUNTIMES):
        found += [g["logGroupName"] for g in page["logGroups"] if fragment in g["logGroupName"]]
    return found


def events(group: str, t0: str, t1: str, pattern: str | None = None) -> list[dict]:
    kw = dict(logGroupName=group, startTime=ms(t0), endTime=ms(t1))
    if pattern:
        kw["filterPattern"] = pattern
    rows = []
    while True:
        p = logs.filter_log_events(**kw)
        rows += p["events"]
        if not p.get("nextToken"):
            break
        kw["nextToken"] = p["nextToken"]
    return sorted(rows, key=lambda e: e["timestamp"])


def at(e: dict) -> str:
    return dt.datetime.fromtimestamp(e["timestamp"] / 1000, dt.timezone.utc).strftime("%H:%M:%S.%f")[:-3]


def audit(t0: str, t1: str) -> None:
    for group in groups("mcp_svc"):
        for e in events(group, t0, t1, '"mcp_service_call"'):
            try:
                d = json.loads(e["message"])
            except ValueError:
                continue
            who = mask(str(d.get("end_user_email") or ""))
            if PREFIX not in str(d.get("end_user_email") or "") and "--all" not in sys.argv:
                who = "<somebody else>" if d.get("end_user_email") else "<no user>"
                print(at(e), d.get("tool"), d.get("identity"), who, d.get("outcome"))
                continue
            dur = d.get("duration_ms")
            began = (dt.datetime.fromtimestamp(e["timestamp"] / 1000, dt.timezone.utc) - dt.timedelta(milliseconds=dur or 0)).strftime("%H:%M:%S.%f")[:-3]
            print(at(e), "began", began, d.get("tool"), d.get("identity"), who, d.get("outcome"), d.get("reason"),
                  "ms", dur, "retries", d.get("cm_stream_retries"), "agent", d.get("caller_agent_id"), "stream", e["logStreamName"][-6:])


WORDS = ("cm_invoke_stream_cut", "cm_invoke_replay_refused", "cm_invoke_retry_timeout", "cm_invoke_error", "agentcore_answer_cut",
         "context_manager_initialized", "orchestrator_cancelled", "Invalid HTTP request", "agentcore_call_failed", "cm_client_initialized",
         # a first attempt refused because the session had no environment yet (the MCP service's client, the entry)
         "cm_invoke_not_ready", "agentcore_runtime_not_ready")


def show_events(t0: str, t1: str) -> None:
    for fragment in ("mcp_svc", "mcp_server", "context_manager"):
        for group in groups(fragment):
            print("##", fragment)
            for e in events(group, t0, t1):
                m = e["message"]
                if not any(w in m for w in WORDS):
                    continue
                try:
                    d = json.loads(m)
                    keep = {k: d[k] for k in ("event", "retry", "attempt", "attempts", "first", "status", "elapsed_ms", "remaining_ms", "total_ms", "detail", "last") if k in d}
                    print(at(e), e["logStreamName"][-6:], mask(json.dumps(keep, ensure_ascii=False))[:300])
                except ValueError:
                    print(at(e), e["logStreamName"][-6:], mask(m.strip())[:160])
    print("## entry")
    for e in events(ENTRY, t0, t1):
        m = e["message"]
        if "/agentcore/" not in m and "agentcore_answer_cut" not in m and "agentcore_runtime_not_ready" not in m:
            continue
        try:
            d = json.loads(m)
        except ValueError:
            continue
        if d.get("event") == "request" and not (d.get("upstream_ended") or d.get("agentcore_resends") or d.get("bytes_sent") == 0):
            continue
        keep = {k: d[k] for k in ("event", "path", "status", "duration_ms", "upstream_status", "bytes_sent", "upstream_ended", "agentcore_resends",
                                  "resend_status", "resend_error", "stream_ended_by", "runtime", "sent_again", "attempts") if k in d}
        f = d.get("fields") or {}
        keep.update({k: f[k] for k in ("runtime", "sent_again", "attempts") if k in f})
        print(at(e), mask(json.dumps(keep, ensure_ascii=False))[:400])


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "audit":
        audit(sys.argv[2], sys.argv[3])
    elif len(sys.argv) >= 4 and sys.argv[1] == "events":
        show_events(sys.argv[2], sys.argv[3])
    elif len(sys.argv) >= 5 and sys.argv[1] == "raw":
        for group in groups(sys.argv[2]) or ([ENTRY] if sys.argv[2] == "entry" else []):
            print("##", re.sub(r"-[A-Za-z0-9]{10}-", "-…-", group))
            for e in events(group, sys.argv[3], sys.argv[4]):
                print(at(e), e["logStreamName"][-6:], mask(e["message"].strip())[: int(sys.argv[5]) if len(sys.argv) > 5 else 300])
    else:
        sys.exit(__doc__)
