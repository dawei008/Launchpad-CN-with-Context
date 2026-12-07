"""Evidence: one directory per run, one sub-directory per acceptance item with
screenshots and result.json. Every string written is passed through the masker."""

from __future__ import annotations

import calendar
import contextlib
import json
import re
import time
import traceback
from pathlib import Path
from typing import Any

PASS, FAIL, NOT_RUN = "pass", "fail", "not-run"
STARTED = "started"  # an attempt that began and has no outcome: still running, or killed
_ACCOUNT = re.compile(r"(?<![0-9A-Za-z.])\d{12}(?![0-9A-Za-z])")
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}")
# Tags elements whose text or value shows an account id / secret so that the
# screenshot can paint over them. Adds an attribute only; the page keeps working.
_TAG_JS = r"""
(needles) => {
  const acct = /(^|[^0-9A-Za-z.])\d{12}(?![0-9A-Za-z])/;
  const hit = (s) => !!s && (acct.test(s) || needles.some((n) => n && s.includes(n)));
  let n = 0;
  document.querySelectorAll('[data-e2e-mask]').forEach((e) => e.removeAttribute('data-e2e-mask'));
  for (const el of document.querySelectorAll('input, textarea')) {
    if (el.type === 'password' || hit(el.value)) { el.setAttribute('data-e2e-mask', '1'); n++; }
  }
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (w.nextNode()) {
    const t = w.currentNode;
    if (hit(t.nodeValue) && t.parentElement) { t.parentElement.setAttribute('data-e2e-mask', '1'); n++; }
  }
  return n;
}
"""


class Masker:
    def __init__(self, secrets: list[str]):
        self.secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def add(self, secret: str | None) -> None:
        if secret and secret not in self.secrets:
            self.secrets = sorted({*self.secrets, secret}, key=len, reverse=True)

    def text(self, s: str) -> str:
        for sec in self.secrets:
            s = s.replace(sec, "<MASKED>")
        s = _JWT.sub("<TOKEN>", s)
        return _ACCOUNT.sub("<ACCOUNT_ID>", s)

    def obj(self, o: Any) -> Any:
        if isinstance(o, str):
            return self.text(o)
        if isinstance(o, dict):
            return {self.text(str(k)): self.obj(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [self.obj(v) for v in o]
        return o


class Item:
    """Result of one acceptance item. Use as a context manager: an exception
    becomes status 'fail' with the reason, never a silent pass."""

    def __init__(self, cfg, number: int, title: str, masker: Masker, target_note: str = "", subdir: str | None = None):
        self.cfg, self.number, self.title, self.masker = cfg, number, title, masker
        # One directory per item, one sub-directory per attempt: a rerun never overwrites the
        # screenshots, the error text or the result of an earlier attempt.
        self.base: Path = cfg.evidence_dir / (subdir or f"item{number:02d}")
        self.history: list[dict] = previous_attempts(self.base)
        self.attempt = len(self.history) + 1
        self.dir: Path = self.base / f"attempt-{self.attempt:02d}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.highlights: dict = {}
        self.checks: list[dict] = []
        self.artifacts: list[str] = []
        self.observations: list[dict] = []
        self.status, self.reason = NOT_RUN, "not started"
        self.started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._shot = 0
        self.collect = None  # optional callable returning records to add when the item ends
        self._incomplete: list[str] = []
        self.target_note = target_note
        # The attempt is on record from its first moment: one that dies inside the item is
        # then visible as "started", instead of leaving the previous attempt as the last word.
        self.status, self.reason = STARTED, "the attempt began and did not finish (still running, or killed)"
        self.write()
        self.status, self.reason = NOT_RUN, "not started"

    # -- recording
    def check(self, name: str, ok: bool, detail: Any = "") -> bool:
        self.checks.append({"name": name, "status": PASS if ok else FAIL, "detail": detail})
        print(
            f"  [{'ok' if ok else 'FAIL'}] {name}" + (f" — {self.masker.text(str(detail))[:300]}" if detail else ""),
            flush=True,
        )
        return ok

    def require(self, name: str, ok: bool, detail: Any = "") -> None:
        if not self.check(name, ok, detail):
            raise AssertionError(f"{name}: {detail}")

    def observe(self, name: str, value: Any) -> None:
        """Records a value without judging it. Every observation is listed by name under
        "recorded_not_judged" in the result, so that what nobody checked is visible."""
        self.observations.append({"name": name, "value": value})
        print(
            f"  [obs] {name}: {self.masker.text(json.dumps(value, ensure_ascii=False, default=str))[:300]}", flush=True
        )

    def shot(self, page, label: str, full_page: bool = False) -> str:
        self._shot += 1
        path = self.dir / f"{self._shot:02d}-{re.sub(r'[^a-z0-9]+', '-', label.lower()).strip('-')}.png"
        try:
            page.evaluate(_TAG_JS, self.masker.secrets)
            page.screenshot(
                path=str(path), full_page=full_page, mask=[page.locator("[data-e2e-mask]")], mask_color="#333333"
            )
            self.artifacts.append(path.name)
        except Exception as e:  # a failed screenshot must not hide the real result
            print(f"  [warn] screenshot {label} failed: {e}", flush=True)
        return path.name

    def highlight(self, key: str, value: Any) -> None:
        """A fact the summary should show next to the item's status (e.g. "Tier 1 hit": "no")."""
        self.highlights[key] = value
        print(f"  [note] {key}: {self.masker.text(str(value))[:200]}", flush=True)

    def save_text(self, name: str, text: str) -> str:
        (self.dir / name).write_text(self.masker.text(text), encoding="utf-8")
        self.artifacts.append(name)
        return name

    def save_json(self, name: str, obj: Any) -> str:
        return self.save_text(name, json.dumps(self.masker.obj(obj), indent=2, ensure_ascii=False, default=str))

    def incomplete(self, reason: str) -> None:
        """Part of the item was not executed: the item ends as 'not-run' (never 'pass'),
        unless a check failed. The checks that did run stay in the result."""
        self._incomplete.append(reason)
        print(f"  [not-run] {self.masker.text(reason)[:300]}", flush=True)

    # -- lifecycle
    def __enter__(self) -> Item:
        print(f"== item {self.number}: {self.title}", flush=True)
        return self

    def __exit__(self, et, ev, tb) -> bool:
        if self.collect:
            with contextlib.suppress(Exception):
                records = self.collect()
                if isinstance(records, dict):
                    for name, value in records.items():
                        if value:
                            self.observe(name, value)
                elif records:
                    self.observe("write requests and the status the API answered", records)
        if et is _NotRun:
            self.status, self.reason = NOT_RUN, str(ev)
        elif et is not None:
            self.status = FAIL
            self.reason = f"{et.__name__}: {ev}"
            self.save_text("error.txt", "".join(traceback.format_exception(et, ev, tb)))
        elif any(c["status"] == FAIL for c in self.checks):
            self.status = FAIL
            self.reason = "; ".join(c["name"] for c in self.checks if c["status"] == FAIL)
        elif self._incomplete:
            self.status, self.reason = NOT_RUN, "; ".join(self._incomplete)
        elif not self.checks:
            self.status, self.reason = NOT_RUN, "no check was executed"
        else:
            self.status, self.reason = PASS, ""
        self.write()
        print(
            f"== item {self.number}: {self.status.upper()}"
            + (f" — {self.masker.text(self.reason)[:400]}" if self.reason else ""),
            flush=True,
        )
        return True  # the runner goes on with the next item

    def write(self) -> None:
        finished = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        this = {
            "attempt": self.attempt,
            "status": self.status,
            "reason": self.reason,
            "started": self.started,
            "finished": finished,
            "failed_checks": [c["name"] for c in self.checks if c["status"] == FAIL],
            "dir": self.dir.name,
        }
        attempts = [a for a in self.history if a.get("attempt") != self.attempt] + [this]
        result = {
            "item": self.number,
            "title": self.title,
            "status": self.status,
            "reason": self.reason,
            "attempt": self.attempt,
            "attempts": attempts,
            "run_id": self.cfg.run_id,
            "target": {
                "base_url": self.cfg.base_url,
                "login": self.cfg.login,
                "tls": self.cfg.tls,
                "namespace_language": self.cfg.ns_language,
                "note": self.target_note,
            },
            "started": self.started,
            "finished": finished,
            "checks": self.checks,
            "highlights": self.highlights,
            "observations": self.observations,
            "recorded_not_judged": [o["name"] for o in self.observations],
            "artifacts": [f"{self.dir.name}/{a}" for a in self.artifacts],
        }
        text = json.dumps(self.masker.obj(result), indent=2, ensure_ascii=False, default=str) + "\n"
        # The attempt keeps its own copy; the item's result.json is the latest attempt plus the history.
        (self.dir / "result.json").write_text(text, encoding="utf-8")
        (self.base / "result.json").write_text(text, encoding="utf-8")


def previous_attempts(base: Path) -> list[dict]:
    """The attempts already recorded for an item directory (oldest first)."""
    path = base / "result.json"
    if not path.exists():
        return []
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return [{"attempt": 1, "status": "unreadable", "reason": "result.json could not be read", "dir": ""}]
    if isinstance(old.get("attempts"), list) and old["attempts"]:
        return old["attempts"]
    # A result without a list of attempts counts as attempt 1.
    return [
        {
            "attempt": 1,
            "status": old.get("status"),
            "reason": old.get("reason", ""),
            "started": old.get("started"),
            "finished": old.get("finished"),
            "failed_checks": [c["name"] for c in old.get("checks", []) if c.get("status") == FAIL],
            "dir": "",
        }
    ]


class _NotRun(Exception):
    pass


def skip(reason: str):
    """Raise inside `with Item(...)` to record 'not-run' with a reason."""
    raise _NotRun(reason)


class State:
    """Values one item hands to the next (namespace id, source ids)."""

    def __init__(self, cfg):
        self.path = cfg.evidence_dir / "state.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data: dict = json.loads(self.path.read_text()) if self.path.exists() else {}

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def set(self, key: str, value) -> None:
        self.data[key] = value
        self.path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# The twelve acceptance items (RUNBOOK.md says what each one judges). A summary is about all
# of them unless the caller names the subset that was intended.
ACCEPTANCE_ITEMS = {
    1: "Deployment: all stacks complete, second deployment unchanged",
    2: "Login through the identity provider, home page",
    3: "Create a namespace",
    4: "Scan: Glue source and JDBC source, AI enrichment",
    5: "Model: ontology induction, review, accept, publish",
    6: "Serve: Playground answers, Tier 1/2 on Glue and JDBC, one Tier 3",
    7: "Serve: external MCP client lists tools and calls one",
    8: "Documents: upload, preprocessing, extraction, knowledge graph, Tier 3 retrieval",
    9: "Permissions: unauthenticated API refused, non-admin restricted",
    10: "Security: private storage, VPC-only data stores, single public port",
    11: "Regression: credentialless synth for the deployment's region and unit tests",
    12: "Chinese (zh) namespace: full chain with Chinese data and questions",
}


def _seconds(attempt: dict) -> int | None:
    """How long an attempt took, from its two time stamps; None while it has not finished."""
    if attempt.get("status") == STARTED or not (attempt.get("started") and attempt.get("finished")):
        return None
    try:
        began, ended = (time.strptime(attempt[k], "%Y-%m-%dT%H:%M:%SZ") for k in ("started", "finished"))
    except ValueError:
        return None
    return calendar.timegm(ended) - calendar.timegm(began)


# What the runner records about a round beside the items (run.py).
ROUND_KEYS = ("deployment", "steps", "left_behind")


def summarize(cfg, expected: list[int] | None = None, extra: dict | None = None) -> dict:
    """Writes summary.json for the run directory and returns it.

    One row per expected item (all twelve by default). An item without a result is listed
    as "not-run"; an item that passed after earlier attempts says so ("pass on attempt 2
    of 2"). ``ok`` is true only when every expected item passed. Each row says how long the
    latest attempt took (``seconds``) and where its evidence is (``evidence``, relative to
    ``evidence_dir``). ``not_run`` lists every expected item that is not-run: without a
    result, or with one that says a part of the item was not executed.

    ``extra`` are keys the runner adds about the round (its steps, what was left behind); a
    summary regenerated later keeps the ones already there.
    """
    expected = sorted(expected or ACCEPTANCE_ITEMS)
    rows = []
    for n in expected:
        path = cfg.evidence_dir / f"item{n:02d}" / "result.json"
        if not path.exists():
            rows.append(
                {
                    "item": n,
                    "title": ACCEPTANCE_ITEMS.get(n, ""),
                    "status": NOT_RUN,
                    "reason": "no result for this item in the run directory",
                    "attempts": 0,
                    "outcome": "not run",
                    "seconds": None,
                    "evidence": None,
                }
            )
            continue
        r = json.loads(path.read_text(encoding="utf-8"))
        attempts = r.get("attempts") or [{"attempt": 1, "status": r["status"]}]
        last = attempts[-1].get("attempt", len(attempts))
        if r["status"] == STARTED:
            outcome = f"attempt {last} of {len(attempts)} started and did not finish"
        else:
            outcome = f"{r['status']} on attempt {last} of {len(attempts)}"
        earlier = [f"attempt {a.get('attempt')}: {a.get('status')}" for a in attempts[:-1]]
        rows.append(
            {
                "item": r["item"],
                "title": r["title"],
                "status": r["status"],
                "reason": r["reason"],
                "attempts": len(attempts),
                "outcome": outcome,
                "seconds": _seconds(attempts[-1]),
                "evidence": f"item{n:02d}/{attempts[-1].get('dir') or ''}".rstrip("/"),
                "earlier_attempts": earlier,
                "attempt_times": [
                    {
                        "attempt": a.get("attempt"),
                        "status": a.get("status"),
                        "started": a.get("started"),
                        "finished": a.get("finished") if a.get("status") != STARTED else None,
                    }
                    for a in attempts
                ],
                "highlights": r.get("highlights", {}),
                "recorded_not_judged": r.get("recorded_not_judged", [o["name"] for o in r.get("observations", [])]),
            }
        )
    present = sorted(int(p.parent.name[4:]) for p in cfg.evidence_dir.glob("item[0-9][0-9]/result.json"))
    outside = []
    for n in present:
        if n in expected:
            continue
        try:
            r = json.loads((cfg.evidence_dir / f"item{n:02d}" / "result.json").read_text(encoding="utf-8"))
            outside.append({"item": n, "status": r.get("status"), "reason": r.get("reason", "")})
        except ValueError:
            outside.append({"item": n, "status": "unreadable", "reason": "result.json could not be read"})
    kept = {}
    previous = cfg.evidence_dir / "summary.json"
    if previous.exists():
        with contextlib.suppress(ValueError):
            kept = {k: v for k, v in json.loads(previous.read_text(encoding="utf-8")).items() if k in ROUND_KEYS}
    out = {
        "run_id": cfg.run_id,
        "base_url": cfg.base_url,
        "evidence_dir": str(cfg.evidence_dir),
        "expected_items": expected,
        # A result that did not pass counts against the run even when its item was not among
        # the expected ones: a subset named earlier must not hide a later failure.
        "ok": all(r["status"] == PASS for r in rows) and not [o for o in outside if o["status"] != PASS],
        "not_run": [r["item"] for r in rows if r["status"] == NOT_RUN],
        "results_outside_the_expected_items": [o["item"] for o in outside],
        "not_passing_outside_the_expected_items": [o for o in outside if o["status"] != PASS],
        "items": rows,
        **kept,
        **{k: v for k, v in (extra or {}).items() if k in ROUND_KEYS},
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    cfg.evidence_dir.mkdir(parents=True, exist_ok=True)
    (cfg.evidence_dir / "summary.json").write_text(
        json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return out


def refresh_summary(cfg) -> dict:
    """Regenerates summary.json after an item wrote its result outside run.py.

    Items 1, 10 and 11 are separate commands; each calls this when it ends, so that the
    summary never predates a result in the run directory. The items the summary is about
    and the deployment's address are taken from the summary already there (the twelve
    items when there is none): a stand-alone item does not narrow or widen what was
    expected of the run.
    """
    from types import SimpleNamespace

    path = cfg.evidence_dir / "summary.json"
    expected, base_url = None, cfg.base_url
    if path.exists():
        with contextlib.suppress(ValueError):
            old = json.loads(path.read_text(encoding="utf-8"))
            expected = old.get("expected_items") or None
            base_url = old.get("base_url") or base_url
    out = summarize(SimpleNamespace(run_id=cfg.run_id, evidence_dir=cfg.evidence_dir, base_url=base_url), expected)
    print(f"summary.json regenerated for run {cfg.run_id}: {verdict_line(out)}", flush=True)
    return out


def verdict_line(summary: dict) -> str:
    """One line saying whether the run is ok, and what stands against it."""
    if summary["ok"]:
        return f"ALL EXPECTED ITEMS PASS (expected: {summary['expected_items']})"
    parts = []
    failing = [r["item"] for r in summary["items"] if r["status"] not in (PASS, NOT_RUN)]
    if failing:
        parts.append(f"expected items not passing: {failing}")
    if summary["not_run"]:
        parts.append(f"expected but not run: {summary['not_run']}")
    outside = summary.get("not_passing_outside_the_expected_items") or []
    if outside:
        named = ", ".join(f"item {o['item']} ({o['status']})" for o in outside)
        parts.append(f"not passing outside the expected items: {named}")
    return f"RUN NOT OK (expected: {summary['expected_items']}) — " + "; ".join(parts)
