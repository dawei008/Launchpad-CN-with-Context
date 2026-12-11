"""`delegation.py`, section 11: the person's COA token encrypted for the data service before it
is sealed for the gateway (contract amendment 20; the data service's side is
coa/docs/cn/interfaces/mcp-service-identity.md, section 3a).

Until this section the walk's hub holds no key of the data service, as an environment that
has not been through the attach step of 1.0.11: what the interceptor writes onto a call is
the token. Here the product's own attach command is given the key, and from then on:

    the hub        `kms:Encrypt` at the loopback KMS (`kms_local.Kms`), the key named by
                   its ARN — as the host's role, which the key's policy lets encrypt only
    the gateway    the interceptor's unchanged code opens its layer and writes the envelope
    COA's service  the product's own `KmsOpener` has KMS decrypt it — as the runtime's
                   role, which alone may — then verifies the token as before; which form it
                   takes is the control item's `userTokenForm`, read by the product's reader

What stands for "what AgentCore records where its application logs are delivered" (the
three places measured on a deployed environment):

    the gateway's application log (`body.requestBody`)   the request as it left the gateway
                                                         for COA, after the interceptor
    the data service runtime's (`request_payload`)       every request body COA's MCP
                                                         service received
    an agent runtime's (`request_payload`)               every payload a runtime was
                                                         invoked with

Walked: the attach step's probe, record and check; turns that read as the person while none
of the three records holds the token; who may decrypt; the data service on sealed only, with
the spellings of its switch; the hub without its key in front of it (a rollback); a request
copied out of the gateway's log presented again in every way; the key service failing; the
key's material rotated in flight; the key replaced; and the rules that must not move.

NOT walked here: the read-only check of the attach command (`--verify`, with
`--require-data-key`) — it reads the interceptor function and the gateway's data target,
which have no stand-in on this machine; `backend/tests/policy_principal/
test_data_key_attach.py` drives it. What the walk reads of the recorded key is the report
of the attach step's dry run, which probes a recorded key and changes nothing.

No token, envelope or key is printed or written to the results: observations are counts,
lengths, reasons and booleans.
"""

from __future__ import annotations

import base64
import copy
import dataclasses
import json
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

TOKEN_KEY, CALLER_KEY = "coa/user-token", "coa/caller-ref"
# a compact JWS / JWT anywhere in a text
JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
ENVELOPE = re.compile(r"lpe1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def context_of(envelope: str) -> dict[str, str]:
    return json.loads(b64d(envelope.split(".")[1]))


def other_jwts(text: str) -> int:
    """How many JWT-shaped strings in `text` are something else than the hub's own
    principal token (which a gateway WITHOUT its interceptor sends on to the target as the
    runtime sent it, as it always has)."""
    count = 0
    for found in JWT.findall(text):
        try:
            head = json.loads(b64d(found.split(".")[0]))
        except ValueError:
            head = {}
        count += head.get("typ") != "lp-principal+jws"
    return count


def packed_forms(codec: Any, token: str) -> set[str]:
    """The bytes the hub hands to KMS for `token`, in the spellings a log line would give
    them. A JWT's own segments are in none of them."""
    packed = codec.packed_token(token)
    return {base64.b64encode(packed).decode(), codec.b64url(packed), packed.hex()}


def walk(h: Any) -> dict[str, Any]:  # noqa: PLR0915 — one walk, read top to bottom
    """Runs the section; returns what the walk's last section adds to its search (the clear
    tokens serve was handed, in memory) and the sizes for the results file."""
    d, check = h.d, h.d.check
    coa, kms, key, aws, gateway, runtime, function = (
        h.coa, h.kms, h.key, h.aws, h.gateway, h.runtime, h.function)
    agents, sub, invoke, text_of, last = h.agents, h.sub, h.invoke, h.text_of, h.last
    from app.policy.contracts import codec
    from app.services import coa_data_seal

    def command(*options: str, logs_unreadable: bool = False) -> tuple[int, dict[str, Any], str]:
        """The product's attach command as on the console host: `(exit status, the report
        it printed, what it said on stderr)`. `logs_unreadable`: CloudWatch Logs is asked
        where nobody answers, as for a host that cannot read the deliveries."""
        backend = d.REPO / "launchpad" / "backend"
        done = subprocess.run(  # noqa: S603
            [str(backend / ".venv" / "bin" / "python"), "scripts/attach_policy_interceptor.py",
             *options], cwd=backend, capture_output=True, text=True, env={
                **{k: v for k, v in os.environ.items() if not k.startswith("LAUNCHPAD_")},
                **h.settings, "LAUNCHPAD_ENV_NAME": d.ENV, "NO_PROXY": "*", "no_proxy": "*",
                # a service without a stand-in is asked on this machine (and nobody
                # answers), never at AWS
                "AWS_ENDPOINT_URL": "http://127.0.0.1:9",
                **({"AWS_ENDPOINT_URL_CLOUDWATCH_LOGS": "http://127.0.0.1:9",
                    "AWS_MAX_ATTEMPTS": "1"} if logs_unreadable else {}),
                "LAUNCHPAD_DATABASE_URL": f"sqlite:///{h.state / 'launchpad.db'}"})
        try:
            report = json.loads(done.stdout)
        except ValueError:
            report = {}
        return done.returncode, report, done.stderr

    def key_report() -> dict[str, Any]:
        """What a dry run of the attach step says of the data service's key: which one is
        recorded for the gateway (by its last characters) and whether this host can encrypt
        under it now. Nothing is changed."""
        return command()[1].get("data_key") or {}

    def needles() -> list[str]:
        """The clear tokens serve was handed so far — in this process's memory only."""
        return json.loads(d.http_json(coa.control + "/needles")[1])["serve_tokens"]

    def token_form(attribute: Any) -> None:
        """Write the control item's `userTokenForm` as an operator would (None: remove it)."""
        d.http_json(coa.control + "/token-form", {"attribute": attribute})

    class Mark:
        """Where every record stood before a step."""

        def __init__(self) -> None:
            self.before = coa.state()
            self.sent, self.lines = len(gateway.received), len(function.lines)
            self.turns, self.trail = len(runtime.turns), len(kms.trail)
            self.served = len(needles())

        def new(self) -> dict[str, Any]:
            now = coa.state()
            return {**{name: now[name][len(self.before[name]):]
                       for name in ("audit", "serve", "traces", "log", "payloads")},
                    "kms_calls": now["kms_calls"] - self.before["kms_calls"]}

        def calls(self) -> list[dict[str, Any]]:
            return gateway.coa_calls(self.sent)

        def shown(self) -> dict[str, Any]:
            return last(gateway.shown_to_coa(self.sent))

        def gateway_log(self) -> str:
            return "\n".join(json.dumps(m["forwarded"]) for m in gateway.received[self.sent:]
                             if m["forwarded"] is not None)

        def service_log(self) -> str:
            return "\n".join(self.new()["payloads"])

        def agent_log(self) -> str:
            return "\n".join(turn["raw"] for turn in runtime.turns[self.turns:])

        def clear(self) -> list[str]:
            return needles()[self.served:]

        def kms(self) -> list[dict[str, Any]]:
            return kms.trail[self.trail:]

    def parts_of(tokens: list[str]) -> set[str]:
        """The claims and the signature segment of every token (the header is the same for
        every token of the realm's key, the kept ID token in the ledger included) and the
        bytes the hub hands to KMS for it, in every spelling."""
        found = {part for token in tokens for part in token.split(".")[1:] if len(part) > 20}
        for token in tokens:
            found |= packed_forms(codec, token)
        return found

    def present(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """A request as only the gateway's role can send one — straight to the data
        service's runtime, without the interceptor. `(its audit line, what the step added)`."""
        mark = Mark()
        name = str(body["params"]["name"])
        coa.forward({**body, "params": {**body["params"],
                                        "name": name.removeprefix(f"{d.TARGET}___")}})
        new = mark.new()
        return last(new["audit"]), new

    def copied(entry: dict[str, Any], **meta: Any) -> dict[str, Any]:
        """The request of a logged call, with `_meta` entries changed."""
        body = copy.deepcopy(entry["forwarded"])
        body["params"]["_meta"].update(meta)
        return body

    def with_context(envelope: str, **changed: str) -> str:
        """The envelope's ciphertext under a context somebody rewrote."""
        head = json.dumps({**context_of(envelope), **changed}, separators=(",", ":"),
                          sort_keys=True).encode()
        return ".".join(("lpe1", d.b64(head), envelope.split(".")[2]))

    def sealed_by_the_hub(token: str, key_arn: str, **context: str) -> str:
        """An envelope only the hub's role can have made (the key service encrypts for
        nobody else): `token` under a context of the walk's choosing."""
        answer = kms.crypt("Encrypt", d.HUB_ROLE, {
            "KeyId": key_arn, "EncryptionContext": context,
            "Plaintext": base64.b64encode(codec.packed_token(token)).decode()})
        head = json.dumps(context, separators=(",", ":"), sort_keys=True).encode()
        return ".".join(("lpe1", d.b64(head), d.b64(base64.b64decode(answer["CiphertextBlob"]))))

    alice_sub, bob_sub = sub["alice@example.com"], sub["bob@example.com"]
    alice, bob = h.sign_in("alice@example.com"), h.sign_in("bob@example.com")
    service_role = kms.callers[h.service_key]
    kms.callers.update(gateway.principals)  # the agents' execution roles, the hub's

    # ── a. today: the hub holds no key of the data service ────────────────────────────
    mark = Mark()
    response = invoke(alice, "launchpad", "revenue by region")
    shown, clear = mark.shown(), mark.clear()
    principal = last(mark.calls()).get("principal") or {}
    before = {"coa_v": len(str((principal.get("coa") or {}).get("v"))),
              "principal_token": len(str(principal.get("token")))}
    check("11a. without a key of the data service at the hub (every release up to 1.0.10): "
          "the turn reads as alice, and the gateway's request and the data service runtime's "
          "payload each hold her token in the clear",
          response.status == 200 and "alice@example.com" in text_of(response)
          and len(clear) == 1 and shown.get(TOKEN_KEY) == clear[0]
          and clear[0] in mark.gateway_log() and clear[0] in mark.service_log()
          and len(JWT.findall(mark.gateway_log())) == 1
          and last(mark.new()["audit"]).get("user_token_form") == "clear",
          {"status": response.status, "served": len(clear),
           "jwt_in_gateway_log": len(JWT.findall(mark.gateway_log()))})
    token_chars = len(clear[0]) if clear else 0

    # ── b. the attach step is given the key ───────────────────────────────────────────
    trail = len(kms.trail)
    nothing = key_report()
    check("11b. before the key: a dry run of the attach step reports no key of the data "
          "service for the gateway, and asks the key service nothing",
          nothing == {"recorded": None, "given": None, "probe": None}
          and len(kms.trail) == trail, nothing)
    planned = command("--coa-user-token-key", key)
    after_plan = key_report().get("recorded")
    refused = [command("--apply", "--coa-user-token-key", wrong)[0] for wrong in (
        "alias/launchpad-coa-user-token-e2e", key.replace(d.REGION, "cn-north-1"))]
    applied = command("--apply", "--coa-user-token-key", key)
    recorded = key_report()
    probes = [e for e in kms.trail[trail:] if e["action"] == "Encrypt"]
    check("11b. the attach step with the key: a dry run probes and records nothing; an alias "
          "and a key of another region are refused before anything; --apply probes (one "
          "kms:Encrypt as the host's role, for the real use, under an expired context), "
          "records the key and says so by its last characters; a later dry run without the "
          "option finds it recorded and probes it again",
          planned[0] == 0 and (planned[1].get("data_key") or {}).get("probe") == "ok"
          and after_plan is None and refused == [1, 1]
          and applied[0] == 0 and (applied[1].get("data_key") or {}).get("recorded")
          == "…" + key[-12:]
          and len(probes) == 3 and all(
              e["caller"] == d.HUB_ROLE and e["outcome"] == "ok" and e["context"]["lp:exp"] == "0"
              and e["context"]["lp:use"] == "coa-user-token/1" for e in probes)
          and "the data service's key …" + key[-12:] + " recorded" in applied[2]
          and key not in applied[2] + json.dumps(applied[1])
          and recorded == {"recorded": "…" + key[-12:], "given": None, "probe": "ok"},
          {"planned": planned[0], "after_plan": after_plan, "refused": refused,
           "applied": applied[0], "probes": len(probes), "later": sorted(recorded)})

    # ── c. sealed turns: read as the person; nothing of the token in any record ───────
    sealed_from = Mark()
    logged: dict[str, dict[str, Any]] = {}
    for template in ("launchpad", "zip"):
        mark = Mark()
        response = invoke(alice, template, "revenue by region")
        new, shown, clear = mark.new(), mark.shown(), mark.clear()
        audit, seen, entry = last(new["audit"]), last(new["serve"]), last(mark.calls())
        envelope = str(shown.get(TOKEN_KEY) or "")
        context = context_of(envelope) if envelope.startswith("lpe1.") else {}
        principal = entry.get("principal") or {}
        logged[template] = entry
        check(f"11c. {template}: the turn reads as alice — COA's audit line and serve's own "
              "verification name her — and what the gateway handed COA is an envelope bound "
              "to this agent, this person (a digest), this principal token and its expiry",
              response.status == 200 and "alice@example.com" in text_of(response)
              and (audit.get("outcome"), audit.get("end_user"), audit.get("user_token_form"))
              == ("ok", alice_sub, "sealed")
              and (seen.get("subject"), seen.get("delegated")) == (alice_sub, True)
              and context == {
                  "lp:use": "coa-user-token/1", "lp:agt": agents[template],
                  "lp:sub": coa_data_seal.subject_digest(alice_sub),
                  "lp:jti": principal.get("jti"), "lp:exp": str(principal.get("exp"))}
              and alice_sub not in json.dumps(context)
              and (shown.get(CALLER_KEY) or {}).get("agentId") == agents[template]
              and new["kms_calls"] == 1,
              {"status": response.status, "outcome": audit.get("outcome"),
               "reason": audit.get("reason"), "form": audit.get("user_token_form"),
               "context_keys": sorted(context), "kms_calls": new["kms_calls"]})
        secrets_ = parts_of(clear)
        records = {"gateway": mark.gateway_log(), "service": mark.service_log(),
                   "agent": mark.agent_log(),
                   "interceptor": json.dumps(function.lines[mark.lines:]),
                   "coa_log": json.dumps(new["log"]) + json.dumps(new["traces"])}
        check(f"11c. {template}: none of the three records AgentCore would keep — the "
              "gateway's request, the data service runtime's payload, the agent runtime's "
              "payload — holds the token, a segment of it or the bytes the hub handed to "
              "KMS, nor do the interceptor's lines or COA's; the first two hold no JWT at all",
              len(clear) == 1 and len(secrets_) == 5
              and not any(part in text for part in secrets_ for text in records.values())
              and not JWT.findall(records["gateway"]) and not JWT.findall(records["service"])
              and envelope in records["gateway"] and envelope in records["service"]
              and len(JWT.findall(records["agent"])) == 1,  # the principal token, and only it
              {"served": len(clear), "needles": len(secrets_),
               "found": sorted(name for name, text in records.items()
                               if any(part in text for part in secrets_)),
               "jwt": {name: len(JWT.findall(text)) for name, text in records.items()}})

    # the gateway's seal key opens a principal token — to ciphertext
    entry = logged["launchpad"]
    principal, envelope = entry["principal"], str(d.meta_of(entry["forwarded"])[TOKEN_KEY])
    claim = principal["coa"]
    opened = codec.open_token(claim["v"], key=d.seal_keys(aws)[claim["k"]],
                              aad=codec.seal_aad(principal, sub=claim["sub"], kid=claim["k"]))
    check("11c. whoever holds the gateway's seal key and a principal token (the interceptor's "
          "role, a reader of the key prefix, a job's credential file) opens it to the "
          "envelope — the interceptor's own code, unchanged, did exactly that — and not to a token",
          opened == envelope and not JWT.fullmatch(opened), len(opened))

    blob = base64.b64encode(b64d(envelope.split(".")[2])).decode()
    context = context_of(envelope)

    def decrypt_as(role: str, **request: Any) -> dict[str, Any]:
        return kms.crypt("Decrypt", role, {"CiphertextBlob": blob, "EncryptionContext": context,
                                           "KeyId": key, **request})

    agent_role = gateway.principals["e2e-role-launchpad"]
    denied = {name: decrypt_as(role).get("__type") for name, role in (
        ("hub", d.HUB_ROLE), ("gateway", d.GATEWAY_ROLE), ("agent", agent_role), ("nobody", ""))}
    by_service = decrypt_as(service_role)
    alice_clear = codec._unpack(base64.b64decode(by_service.get("Plaintext") or ""))  # noqa: SLF001
    made = {name: kms.crypt("Encrypt", role, {
        "KeyId": key, "Plaintext": base64.b64encode(b"x").decode(),
        "EncryptionContext": context}).get("__type") for name, role in (
            ("gateway", d.GATEWAY_ROLE), ("agent", agent_role), ("service", service_role))}
    another_use = kms.crypt("Encrypt", d.HUB_ROLE, {
        "KeyId": key, "Plaintext": base64.b64encode(b"x").decode(),
        "EncryptionContext": {**context, "lp:use": "something-else"}}).get("__type")
    check("11c. the key's policy: the hub's role, the gateway's role and an agent's role are "
          "refused the decryption of a logged envelope, the data service's role gets the "
          "token; nobody but the hub can make an envelope, and the hub for no other use",
          set(denied.values()) == {"AccessDeniedException"} and "Plaintext" in by_service
          and alice_clear == needles()[sealed_from.served]
          and set(made.values()) == {"AccessDeniedException"}
          and another_use == "AccessDeniedException",
          {"decrypt": denied, "encrypt": made, "another_use": another_use})
    uses = [(e["action"], e["caller"].rsplit("/", 1)[-1], e["outcome"])
            for e in sealed_from.kms() if e["outcome"] == "ok"][:4]
    check("11c. every use of the key is on the key service's record with its context — "
          "which principal token, which agent, a digest of the person — and nothing of the token",
          uses == [("Encrypt", d.HUB_ROLE.rsplit("/", 1)[-1], "ok"),
                   ("Decrypt", service_role.rsplit("/", 1)[-1], "ok")] * 2
          and not any(part in json.dumps(kms.trail) for part in parts_of([alice_clear]))
          and alice_sub not in json.dumps(kms.trail), uses)
    sizes = {"token_chars": token_chars, "envelope_chars": len(envelope),
             "coa_v_chars_before": before["coa_v"], "coa_v_chars_sealed": len(claim["v"]),
             "principal_token_chars_before": before["principal_token"],
             "principal_token_chars_sealed": len(principal["token"]),
             "limit": codec.MAX_TOKEN_CHARS}
    check("11c. sizes: the envelope is 214 bytes of ciphertext longer than the packed token, "
          "and the principal token with it stays inside its limit (6144 since amendment 20)",
          0 < sizes["principal_token_chars_sealed"] <= codec.MAX_TOKEN_CHARS == 6144
          and sizes["principal_token_chars_sealed"] > sizes["principal_token_chars_before"],
          sizes)

    # ── d. which form the data service takes: its control item ────────────────────────
    spellings: dict[str, tuple[str | None, int]] = {}
    for name, attribute in (("sealed", {"S": "sealed"}), ("Sealed", {"S": "Sealed"}),
                            ("empty", {"S": ""}), ("a number", {"N": "1"}),
                            ("either", {"S": "either"}), ("absent", None)):
        token_form(attribute)
        mark = Mark()
        gateway.coa_wire = lambda body: body["params"]["_meta"].__setitem__(
            TOKEN_KEY, alice_clear)
        invoke(alice, "zip", "revenue by region")
        new = mark.new()
        spellings[name] = (last(new["audit"]).get("reason"), len(new["serve"]))
    token_form({"S": "sealed"})
    mark = Mark()
    response = invoke(alice, "zip", "revenue by region")
    check("11d. the switch, as the product's reader reads it: alice's own valid token handed "
          "to COA in the clear is refused unread (user_token_not_sealed; serve not asked) "
          "under `sealed` and under every other value that is not exactly `either` — a slip "
          "of the hand refuses, it never keeps clear tokens accepted — and is verified as "
          "before under `either` and under no attribute; a sealed turn reads under `sealed`",
          all(spellings[name] == ("user_token_not_sealed", 0)
              for name in ("sealed", "Sealed", "empty", "a number"))
          and all(spellings[name] == (None, 1) for name in ("either", "absent"))
          and "alice@example.com" in text_of(response)
          and last(mark.new()["audit"]).get("user_token_form") == "sealed", spellings)

    # ── e. the hub without its key, in front of a data service on sealed only ─────────
    forgotten = command("--forget-data-key")
    unread = command("--forget-data-key", "--apply", logs_unreadable=True)
    on_word = command("--forget-data-key", "--application-logs-checked", logs_unreadable=True)
    still = key_report().get("recorded")
    forgot = command("--forget-data-key", "--apply")
    mark = Mark()
    response = invoke(alice, "launchpad", "revenue by region")
    new = mark.new()
    again = command("--apply", "--coa-user-token-key", key)
    mark_back = Mark()
    back = invoke(alice, "launchpad", "revenue by region")
    fresh = last(mark_back.calls())
    check("11e. a rollback's two states: forgetting the key is a command of its own (a dry "
          "run changes nothing; --apply says FORGOTTEN; where the state of the application "
          "logs cannot be read it is refused and changes nothing, until the operator says "
          "they looked); a hub that seals the clear token in "
          "front of a data service on sealed only reads nothing and says so — refused, not "
          "served another way; with the key recorded again the next turn reads",
          forgotten[0] == 0 and forgotten[1].get("action") == "would_forget"
          and unread[0] == 1 and "could NOT be confirmed" in unread[2]
          and "--application-logs-checked" in unread[2]
          and on_word[0] == 0 and on_word[1].get("action") == "would_forget"
          and (on_word[1].get("application_logs") or {}).get("taken_on_the_operators_word")
          and still == "…" + key[-12:]
          and forgot[1].get("action") == "forgotten" and "FORGOTTEN" in forgot[2]
          and "coa.identity.token_malformed: " in text_of(response)
          and last(new["audit"]).get("reason") == "user_token_not_sealed" and new["serve"] == []
          and again[0] == 0 and "alice@example.com" in text_of(back)
          and last(mark_back.new()["audit"]).get("user_token_form") == "sealed",
          {"dry_run": forgotten[1].get("action"), "unread": unread[0],
           "on_word": on_word[1].get("action"), "applied": forgot[1].get("action"),
           "reason": last(new["audit"]).get("reason"), "serve": len(new["serve"]),
           "again": again[0]})
    sealed_again = Mark()

    # ── f. a request copied out of the gateway's log ──────────────────────────────────
    logged_meta = d.meta_of(fresh["forwarded"])
    alice_envelope = str(logged_meta[TOKEN_KEY])
    alice_token = last(mark_back.clear())
    mark = Mark()
    gateway.runtime_wire = lambda body: body["params"].setdefault("_meta", {}).update(
        {TOKEN_KEY: alice_envelope, CALLER_KEY: dict(logged_meta[CALLER_KEY])})
    invoke(bob, "zip", "revenue by region")
    new, shown = mark.new(), mark.shown()
    check("11f. replay through the gateway: an agent's code that writes alice's logged "
          "envelope and reference onto bob's call gets bob's own from the interceptor — COA "
          "is shown bob, who has no grant, and alice's data is not read",
          shown.get(TOKEN_KEY) != alice_envelope
          and (shown.get(CALLER_KEY) or {}).get("userSub") == bob_sub
          and last(new["audit"]).get("end_user") == bob_sub
          and last(new["audit"]).get("outcome") == "refused" and new["serve"] == [],
          {"end_user_is_bob": last(new["audit"]).get("end_user") == bob_sub,
           "reason": last(new["audit"]).get("reason")})

    other_agent = agents["zip"]
    live = context_of(alice_envelope)
    # a second key the data service's ROLE may decrypt with and its CONFIGURATION does not
    # name: the key service would open such a ciphertext for a request that names no key
    stray = kms.create_key(encrypt={d.HUB_ROLE}, decrypt={service_role})
    direct = [
        ("named for another agent by the caller", copied(fresh, **{
            CALLER_KEY: {**logged_meta[CALLER_KEY], "agentId": other_agent}}),
         "user_token_sealed_binding", 0),
        ("its context rewritten to that other agent", copied(fresh, **{
            TOKEN_KEY: with_context(alice_envelope, **{"lp:agt": other_agent}),
            CALLER_KEY: {**logged_meta[CALLER_KEY], "agentId": other_agent}}),
         "user_token_sealed_invalid", 1),
        ("beside another person's subject", copied(fresh, **{
            CALLER_KEY: {**logged_meta[CALLER_KEY], "userSub": bob_sub}}),
         "caller_ref_mismatch", 1),
        ("its ciphertext under the context of another envelope", copied(fresh, **{
            TOKEN_KEY: ".".join((*str(d.meta_of(logged["launchpad"]["forwarded"])[TOKEN_KEY]
                                      ).split(".")[:2], alice_envelope.split(".")[2]))}),
         "user_token_sealed_invalid", 1),
        ("its use rewritten", copied(fresh, **{
            TOKEN_KEY: with_context(alice_envelope, **{"lp:use": "coa-user-token/2"})}),
         "user_token_sealed_malformed", 0),
        ("alice's token sealed by the hub under bob's digest", copied(fresh, **{
            TOKEN_KEY: sealed_by_the_hub(alice_token, key, **{
                **live, "lp:sub": coa_data_seal.subject_digest(bob_sub)})}),
         "user_token_sealed_binding", 1),
        ("sealed under a key this runtime is not configured for", copied(fresh, **{
            TOKEN_KEY: sealed_by_the_hub(alice_token, stray, **live)}),
         "user_token_sealed_invalid", 1),
    ]
    for what, body, reason, asks_kms in direct:
        audit, new = present(body)
        check(f"11f. straight to the data service, {what}: refused ({reason})",
              (audit.get("outcome"), audit.get("reason")) == ("refused", reason)
              and new["serve"] == [] and new["kms_calls"] == asks_kms,
              {"outcome": audit.get("outcome"), "reason": audit.get("reason"),
               "kms_calls": new["kms_calls"]})
    unnamed = kms.crypt("Decrypt", service_role, {
        "CiphertextBlob": base64.b64encode(b64d(str(d.meta_of(direct[-1][1])[TOKEN_KEY]
                                                    ).split(".")[2])).decode(),
        "EncryptionContext": live})
    audit, new = present(copied(fresh))
    again_, _ = present(copied(fresh, **{CALLER_KEY: {
        **logged_meta[CALLER_KEY], "sessionId": "another-session", "turn": "another-turn"}}))
    check("11f. THE REMAINDER, stated: the logged request presented unchanged — or under "
          "another session and turn — straight to the data service while the envelope lives "
          "is accepted as alice. Only the gateway's role can present it (the runtime's "
          "resource policy) and the interceptor discards it on every call that passes it: "
          "amendment 20 lists who can. (And why the runtime names its key: the key service "
          "opens the stray key's ciphertext for a request that names none.)",
          (audit.get("outcome"), audit.get("end_user")) == ("ok", alice_sub)
          and again_.get("outcome") == "ok" and "Plaintext" in unnamed,
          {"outcome": audit.get("outcome"), "reason": audit.get("reason"),
           "another_session": again_.get("outcome"), "unnamed": "Plaintext" in unnamed})
    lifetime = int(live["lp:exp"]) - int(time.time())
    d.http_json(coa.control + "/clock", {"ahead": lifetime + 120})
    try:
        audit, new = present(copied(fresh))
        late = (audit.get("outcome"), audit.get("reason"), new["kms_calls"], len(new["serve"]))
        audit, new = present(copied(fresh, **{TOKEN_KEY: with_context(
            alice_envelope, **{"lp:exp": str(int(time.time()) + 86400)})}))
        stretched = (audit.get("outcome"), audit.get("reason"), len(new["serve"]))
    finally:
        d.http_json(coa.control + "/clock", {"ahead": 0})
    check(f"11f. ... and after the envelope's time ({lifetime} s were left; at most 900 s from "
          "its making) it is refused before the key service is asked — and an expiry "
          "somebody rewrote does not decrypt",
          late == ("refused", "user_token_sealed_expired", 0, 0)
          and stretched == ("refused", "user_token_sealed_invalid", 0), [late, stretched])

    # ── g. the key service does not answer the hub ────────────────────────────────────
    kms.set_enabled(key, False)
    mark = Mark()
    response = invoke(alice, "launchpad", "revenue by region")
    new, served = mark.new(), mark.clear()
    broken = command()  # the attach step's dry run probes the recorded key
    handed = (last(mark.calls()).get("principal") or {}).get("coa")
    kms.set_enabled(key, True)
    mark_on = Mark()
    recovered = invoke(alice, "launchpad", "revenue by region")
    check("11g. the key disabled: the hub seals NOTHING — the principal token says "
          "seal_unavailable and carries no sealed value, never the clear token instead —, "
          "the interceptor refuses the data call with that reason and COA sees none; the "
          "attach step stops before anything and says why; with the key enabled again the "
          "next turn reads",
          handed == {"why": "seal_unavailable"}
          and "coa_identity_required: no data was read (reason: seal_unavailable)."
          in text_of(response)
          and new["audit"] == [] and new["serve"] == [] and served == []
          and broken[0] == 1 and "(data_key_unavailable)" in broken[2]
          and "changed nothing" in broken[2]
          and "alice@example.com" in text_of(recovered)
          and last(mark_on.new()["audit"]).get("outcome") == "ok",
          {"claim": handed, "coa": len(new["audit"]), "served": len(served),
           "attach": broken[0], "said": "(data_key_unavailable)" in broken[2],
           "recovered": last(mark_on.new()["audit"]).get("outcome")})

    # ── h. rotation ───────────────────────────────────────────────────────────────────
    mark = Mark()
    rotated: list[int] = []
    threading.Timer(4.0, lambda: rotated.append(kms.rotate(key))).start()
    stream = alice.call("POST", f"/api/chat/{agents['launchpad']}", {
        "prompt": "long:10", "session_id": uuid.uuid4().hex + uuid.uuid4().hex[:8]}, timeout=120)
    new = mark.new()
    during = [e for e in mark.kms() if e["action"] == "Decrypt"]
    mark_after = Mark()
    response = invoke(alice, "zip", "revenue by region")
    after = [(e["action"], e.get("material")) for e in mark_after.kms()]
    check("11h. the key's material is rotated while a turn is in flight (same key, as KMS's "
          "own rotation): the turn's second call, with the envelope made before, still "
          "reads; the next turn's envelope is made and opened under the new material",
          stream.status == 200 and rotated == [2]
          and [a.get("outcome") for a in new["audit"]] == ["ok", "ok"]
          and [e.get("material") for e in during] == [0, 0]
          and after == [("Encrypt", 1), ("Decrypt", 1)]
          and "alice@example.com" in text_of(response),
          {"outcomes": [a.get("outcome") for a in new["audit"]], "rotated": rotated,
           "during": [e.get("material") for e in during], "after": after})

    # a key REPLACED by another one: both configured at the data service for a while
    under_first = last(mark_after.calls())  # a live request sealed under the first key
    second = kms.create_key(encrypt={d.HUB_ROLE}, decrypt={service_role})
    d.http_json(coa.control + "/keys", {"keys": [key, second]})
    replaced = command("--apply", "--coa-user-token-key", second)
    mark = Mark()
    response = invoke(alice, "launchpad", "revenue by region")
    new_key_used = [e["key"] for e in mark.kms() if e["action"] == "Encrypt"]
    side_by_side = present(copied(under_first))[0]
    kms.set_enabled(key, False)
    disabled = present(copied(under_first))[0]
    d.http_json(coa.control + "/keys", {"keys": [second]})
    removed = present(copied(under_first))[0]
    mark_new = Mark()
    still_reads = invoke(alice, "zip", "revenue by region")
    check("11h. the key is replaced: the attach step records the new one (and says which it "
          "was); with both configured at the data service the hub seals under the new one "
          "and a request sealed under the old one (a turn in flight) is still read; the old "
          "key disabled, that request is refused as unavailable; taken out of the "
          "configuration, as not ours — and turns under the new key read throughout",
          replaced[0] == 0 and "(it was …" + key[-12:] + ")" in replaced[2]
          and "alice@example.com" in text_of(response)
          and new_key_used == [second.rsplit("/", 1)[1]]
          and side_by_side.get("outcome") == "ok"
          and (disabled.get("outcome"), disabled.get("reason"))
          == ("refused", "user_token_sealed_unavailable")
          and (removed.get("outcome"), removed.get("reason"))
          == ("refused", "user_token_sealed_invalid")
          and "alice@example.com" in text_of(still_reads)
          and last(mark_new.new()["audit"]).get("outcome") == "ok",
          {"replaced": replaced[0], "side_by_side": side_by_side.get("outcome"),
           "disabled": disabled.get("reason"), "removed": removed.get("reason")})

    # ── i. the rules that must not move ───────────────────────────────────────────────
    mark = Mark()
    response = invoke(h.admin, "launchpad", "revenue by region")
    new = mark.new()
    check("11i. the built-in administrator is still refused by the interceptor "
          "(builtin_admin): nothing reaches COA, nothing is encrypted",
          "coa_identity_required: no data was read (reason: builtin_admin)." in text_of(response)
          and new["audit"] == [] and new["serve"] == [] and mark.kms() == [],
          {"text": text_of(response)[:120], "kms": len(mark.kms())})

    detached = command("--detach", "--apply")
    try:
        mark = Mark()
        response = invoke(alice, "launchpad", "revenue by region")
        new = mark.new()
        without = ("coa.identity.no_user: no data was read (reason: interceptor_missing)."
                   in text_of(response)
                   and last(new["audit"]).get("reason") == "user_token_missing"
                   and new["serve"] == [] and mark.kms() == []
                   and TOKEN_KEY not in mark.shown())
    finally:
        reattached = command("--apply")  # WITHOUT the key option
    mark = Mark()
    response = invoke(alice, "launchpad", "revenue by region")
    check("11i. a gateway without its interceptor: nobody reads data and the reason is said "
          "(interceptor_missing); the hub traded and encrypted nothing for the turn. "
          "Attached again WITHOUT the key option, the key recorded before is still the "
          "gateway's: the very next turn is sealed for the data service",
          detached[0] == 0 and without and reattached[0] == 0
          and (reattached[1].get("data_key") or {}).get("recorded") == "…" + second[-12:]
          and "alice@example.com" in text_of(response)
          and last(mark.new()["audit"]).get("user_token_form") == "sealed"
          and [e["key"] for e in mark.kms() if e["action"] == "Encrypt"]
          == [second.rsplit("/", 1)[1]],
          {"detached": detached[0], "without": without, "reattached": reattached[0],
           "form": last(mark.new()["audit"]).get("user_token_form")})

    import idp_init

    idp_init.ensure_login_client(h.keycloak, h.config, dataclasses.replace(
        h.login_client, access_token_lifespan_s=d.SHORT_LIFESPAN_S))
    try:
        mark = Mark()
        print(f"...   a turn of {d.LONG_TURN_S} s on {d.SHORT_LIFESPAN_S}-second tokens, sealed "
              "for the data service", flush=True)
        stream = alice.call("POST", f"/api/chat/{agents['launchpad']}", {
            "prompt": f"long:{d.LONG_TURN_S}",
            "session_id": uuid.uuid4().hex + uuid.uuid4().hex[:8]}, timeout=300)
        new = mark.new()
        early, late_ = ([{}, {}] + gateway.shown_to_coa(mark.sent))[-2:]
        contexts = [context_of(str(m.get(TOKEN_KEY))) if str(m.get(TOKEN_KEY)).startswith(
            "lpe1.") else {} for m in (early, late_)]
        renewed_clear = mark.clear()
    finally:
        idp_init.ensure_login_client(h.keycloak, h.config, h.login_client)
    check(f"11i. a turn that outlives its token ({d.SHORT_LIFESPAN_S} s): the hub's renewal "
          "carries a newly traded token in a NEW envelope (another principal token, a later "
          "expiry), and the call made after the first token's expiry reads as alice",
          stream.status == 200 and [a.get("outcome") for a in new["audit"]] == ["ok", "ok"]
          and contexts[0].get("lp:jti") != contexts[1].get("lp:jti")
          and int(contexts[1].get("lp:exp", 0)) > int(contexts[0].get("lp:exp", 0))
          and len(set(renewed_clear)) == 2,
          {"outcomes": [(a.get("outcome"), a.get("reason")) for a in new["audit"]],
           "envelopes_differ": early.get(TOKEN_KEY) != late_.get(TOKEN_KEY)})

    # ── j. since the key came back: nothing in the clear anywhere ─────────────────────
    final = coa.state()
    clear_tokens = sealed_again.clear() + [alice_clear]
    secrets_ = parts_of(clear_tokens)
    envelopes = set(ENVELOPE.findall(sealed_again.gateway_log()))
    envelope_parts = {part for envelope in envelopes for part in envelope.split(".")[1:]}
    ciphertexts = {form for envelope in envelopes for form in (
        base64.b64encode(b64d(envelope.split(".")[2])).decode(),
        b64d(envelope.split(".")[2]).hex())}
    backend_log = Path(h.v["BACKEND_LOG"]).read_text(errors="replace")
    ledger = b"".join(path.read_bytes() for path in h.state.glob("launchpad.db*"))
    nginx = "".join(p.read_text(errors="replace") for p in (h.state / "nginx").rglob("*.log"))
    coa_log = json.dumps(final["log"][len(sealed_again.before["log"]):]) + json.dumps(
        final["traces"])
    records = {
        "gateway_log": sealed_again.gateway_log(), "service_log": sealed_again.service_log(),
        "agent_log": sealed_again.agent_log(),
        "interceptor": json.dumps(function.lines[sealed_again.lines:]),
        "backend_log": backend_log, "nginx": nginx, "coa_log": coa_log,
        "kms_trail": json.dumps(kms.trail), "bucket": "".join(
            held["body"].decode(errors="replace") for name, held in aws.objects.items()
            if name.endswith(".json"))}
    found = sorted(name for name, text in records.items() if any(p in text for p in secrets_))
    check(f"11j. since the key came back: of the {len(clear_tokens)} tokens serve was handed "
          f"({len(secrets_)} needles: each token's claims and signature, and the bytes handed "
          "to KMS as base64, base64url and hex) nothing is in the gateway's requests, the "
          "data service runtime's payloads, the agents' payloads, the interceptor's lines, "
          "the backend's log, nginx's logs, COA's log, the key service's record or the "
          "bundles; the ledger holds none; no JWT but the hub's own principal token (sent on "
          "while the interceptor was detached) is in the first two",
          len(clear_tokens) >= 8 and not found
          and not any(p.encode() in ledger for p in secrets_)
          and other_jwts(records["gateway_log"]) == 0
          and other_jwts(records["service_log"]) == 0,
          {"tokens": len(clear_tokens), "found": found,
           "in_ledger": sum(p.encode() in ledger for p in secrets_),
           "other_jwt": [other_jwts(records[n]) for n in ("gateway_log", "service_log")]})
    check(f"11j. ... and the {len(envelopes)} envelopes of that time are in the records they "
          "travel through and nowhere else: neither they nor their ciphertexts are in the "
          "backend's log, the interceptor's lines, COA's log, nginx's logs, the ledger or "
          "the key service's record",
          len(envelopes) >= 6 and not any(
              part in text for part in envelope_parts | ciphertexts
              for text in (backend_log, records["interceptor"], coa_log, nginx,
                           records["kms_trail"]))
          and not any(part.encode() in ledger for part in envelope_parts | ciphertexts),
          len(envelopes))
    return {"clear_tokens": clear_tokens, "sizes": sizes,
            "key_service_record": [
                {k: e.get(k) for k in ("action", "outcome", "material")} | {
                    "caller": e["caller"].rsplit("/", 1)[-1],
                    "context_keys": sorted(e["context"])} for e in kms.trail]}
