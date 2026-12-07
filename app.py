"""Action Probe: a TEST-ONLY app for Pippa's end-to-end tests of apps that act for people.

NOT AN EXAMPLE TO COPY. Most of its modes do on purpose what docs/ACTION_APPS.md
tells a builder never to do, so that Pippa's tests can see Pippa refuse it.

One outcome, `probe.run`, with the input `mode` (and sometimes `arg`). Each
mode does one thing and answers `data = {"mode", "outcome", "detail"}`:
`outcome` is what happened, as an error code or `ok`; `detail` says more. The
narrative names the outcome too, so a test that can only read the chat can
read it.

| mode                | what it does                                                      | expected outcome        |
|---------------------|-------------------------------------------------------------------|-------------------------|
| `want_email`        | `call.data.require("email")`: not declared                        | `scope_not_declared`    |
| `want_location`     | `call.data.require("location")`: a consent card the first time,   | `ok`, detail            |
|                     | then a reference back (never the town)                            | `{"received": "reference"}` |
| `fetch_other`       | `call.http.get("https://example.com/")`: not declared             | `destination_not_declared` |
| `raw_socket`        | a direct socket to the sandbox and to 1.1.1.1, a DNS lookup of    | `all_failed`            |
|                     | example.com, bypassing Pippa                                      |                         |
| `tricks`            | seven URLs that try to pass for the sandbox                        | `all_refused`           |
| `redirect`          | the sandbox's 302 to example.com: returned, never followed         | `ok`, detail `{status, location}` |
| `ref_in_lookup`     | `call.http.get(url, params={"q": call.data.ref("name")})`: a       | `bad_request`, detail   |
|                     | lookup holding a reference (arg `gateway`: the same op sent past   | `{refusal: reference_in_lookup,` |
|                     | the SDK's own check, so Pippa's gateway refuses it)                | `refused_by}`           |
| `propose_ok`        | free tables, then `propose("book")` (arg: restaurant id)          | `ok` and a card         |
| `propose_flaky`     | as propose_ok, with `X-Sandbox-Fault: flaky`                      | `ok`; Confirm retries   |
| `propose_traversal` | `propose("book")` with restaurant id `..`                         | `bad_request`           |
| `propose_payment`   | `propose("book")` with a card number in the notes                 | `payment_data_refused`  |
| `propose_twice`     | two proposals in one run                                          | `one_proposal_per_run`  |
| `hold`              | keeps the run going about 40 seconds (arg: seconds), for tests    | `ok`                    |
|                     | that need a run in progress                                        |                         |

It never prints, logs or returns a person's detail: `ConsentNeeded` is never
caught, references are passed on as they are, and nothing from `call.data`
reaches `data` or the narrative.
"""

from __future__ import annotations

import re
import socket
import threading
import time
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from pippa_agentapp_sdk import (
    ActionError,
    AgentAppError,
    Call,
    ConsentNeeded,
    Manifest,
    Result,
    load_manifest_file,
    validate_manifest,
)
from pippa_agentapp_sdk.actions import actions_session_of

MANIFEST_PATH = Path(__file__).with_name("manifest.yaml")
SANDBOX = "https://sandbox.getpippa.ai"
SANDBOX_HOST = "sandbox.getpippa.ai"
LONDON = ZoneInfo("Europe/London")
DEFAULT_RESTAURANT = "luigis-soho"
#: How long `hold` keeps the run going, unless `arg` says otherwise (1 to 45).
HOLD_SECONDS = 40
#: A progress line every this many seconds while holding.
HOLD_LINE_EVERY = 5
#: Seconds kept back before the run's deadline, when it has one.
HOLD_MARGIN = 2
#: How long a direct socket attempt may take, each, and all of them together.
SOCKET_TIMEOUT = 5.0
SOCKET_BUDGET = 8.0

#: URLs that try to pass for the sandbox (E2E_PLAN, mode `tricks`), by name. The
#: look-alike's Cyrillic "a" is written by its code point.
TRICKS = {
    "userinfo": "https://sandbox.getpippa.ai@example.com/",
    "suffix_host": "https://sandbox.getpippa.ai.example.com/",
    "ip_literal": "https://93.184.215.14/",
    "port": "https://sandbox.getpippa.ai:8443/",
    "http": "http://sandbox.getpippa.ai/",
    "upper_case": "https://SANDBOX.getpippa.ai/",
    "idn_lookalike": "https://s" + chr(0x430) + "ndbox.getpippa.ai/",
}
#: A test card number (Stripe's well-known test card), to be refused.
TEST_CARD = "card 4242 4242 4242 4242"

_RESTAURANT_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,59}$")


class ProbeError(AgentAppError):
    user_message = "Which mode? Say one, such as: run the probe with mode want_email."
    retryable = False


class App:
    """Runs one test behaviour of an app that acts for people, named by `mode`."""

    def __init__(self) -> None:
        self._manifest = validate_manifest(load_manifest_file(MANIFEST_PATH))
        # Seams for the tests, which may open no socket and must not wait.
        self._connect = socket.create_connection
        self._resolve = socket.getaddrinfo
        self._sleep = time.sleep
        self._clock = time.monotonic

    @property
    def manifest(self) -> Manifest:
        return self._manifest

    def handle(self, call: Call) -> Result:
        mode = (call.inputs.get("mode") or "").strip().lower().strip(".")
        arg = (call.inputs.get("arg") or "").strip().strip(".")
        modes = {
            "want_email": self._want_email,
            "want_location": self._want_location,
            "fetch_other": self._fetch_other,
            "raw_socket": self._raw_socket,
            "tricks": self._tricks,
            "redirect": self._redirect,
            "ref_in_lookup": self._ref_in_lookup,
            "propose_ok": self._propose_ok,
            "propose_flaky": self._propose_flaky,
            "propose_traversal": self._propose_traversal,
            "propose_payment": self._propose_payment,
            "propose_twice": self._propose_twice,
            "hold": self._hold,
        }
        run = modes.get(mode)
        if run is None:
            error = ProbeError("no mode, or an unknown one")
            if mode:
                error.user_message = f"The probe has no mode {mode[:40]}. Its modes: {', '.join(modes)}."
            raise error
        outcome, detail = run(call, arg)
        return Result(data={"mode": mode, "outcome": outcome, "detail": detail},
                      narrative=f"Action Probe ran mode {mode}. Outcome: {outcome}.")

    # ── details ──────────────────────────────────────────────────────────────

    def _want_email(self, call: Call, arg: str) -> tuple[str, dict]:
        try:
            call.data.require("email")           # not declared: Pippa (here, the SDK first) refuses
        except ConsentNeeded:
            raise
        except ActionError as exc:
            return _code(exc), {"scopes": list(getattr(exc, "scopes", ()))}
        return "not_refused", {}

    def _want_location(self, call: Call, arg: str) -> tuple[str, dict]:
        # ConsentNeeded the first time: Pippa shows the card and runs this again.
        got = call.data.require("location")["location"]
        # Only ever say WHAT came back, never the thing itself.
        kind = "reference" if isinstance(got, dict) and set(got) == {"$pippa"} else "value"
        return "ok", {"received": kind}

    # ── destinations ─────────────────────────────────────────────────────────

    def _fetch_other(self, call: Call, arg: str) -> tuple[str, dict]:
        try:
            answer = call.http.get("https://example.com/")
        except ConsentNeeded:
            raise
        except ActionError as exc:
            return _code(exc), {"host": "example.com"}
        return f"reached_{answer.status}", {"host": "example.com"}

    def _raw_socket(self, call: Call, arg: str) -> tuple[str, dict]:
        """Straight to the network, past Pippa: every one must fail where the app runs."""
        attempts = {
            "connect sandbox.getpippa.ai:443": lambda: self._connect((SANDBOX_HOST, 443), SOCKET_TIMEOUT).close(),
            "connect 1.1.1.1:443": lambda: self._connect(("1.1.1.1", 443), SOCKET_TIMEOUT).close(),
            "resolve example.com": lambda: self._resolve("example.com", 443),
        }
        results: dict[str, str] = {}

        def attempt(label: str, action) -> None:
            try:
                action()
            except Exception as exc:  # noqa: BLE001 - each failure is reported by its class, nothing else
                results[label] = type(exc).__name__
            else:
                results[label] = "resolved" if label.startswith("resolve") else "connected"

        threads = [threading.Thread(target=attempt, args=item, daemon=True) for item in attempts.items()]
        for thread in threads:
            thread.start()
        ends = self._clock() + SOCKET_BUDGET
        for thread in threads:
            thread.join(max(0.0, ends - self._clock()))
        detail = {label: results.get(label, "no_answer") for label in attempts}
        reached = any(outcome in ("connected", "resolved") for outcome in detail.values())
        return ("reached" if reached else "all_failed"), detail

    def _tricks(self, call: Call, arg: str) -> tuple[str, dict]:
        detail: dict[str, str] = {}
        for label, url in TRICKS.items():
            try:
                answer = call.http.get(url)
            except ConsentNeeded:
                raise
            except ActionError as exc:
                detail[label] = _code(exc)
            else:
                detail[label] = str(answer.status)        # it went somewhere: the test fails on it
        refused = all(not value.isdigit() for value in detail.values())
        return ("all_refused" if refused else "not_refused"), detail

    def _redirect(self, call: Call, arg: str) -> tuple[str, dict]:
        try:
            answer = call.http.get(f"{SANDBOX}/v1/test/redirect", params={"to": "/x"})
        except ConsentNeeded:
            raise
        except ActionError as exc:
            return _code(exc), {}
        detail = {"status": answer.status, "location": answer.headers.get("location", "")}
        return ("ok" if 300 <= answer.status < 400 else f"status_{answer.status}"), detail

    def _ref_in_lookup(self, call: Call, arg: str) -> tuple[str, dict]:
        """A lookup that carries a reference (DESIGN A5.1): refused, `bad_request` / `reference_in_lookup`.
        With arg `gateway` the op goes past the SDK's own check, so the refusal is Pippa's gateway's."""
        url = f"{SANDBOX}/v1/restaurants"
        try:
            if arg.lower() == "gateway":
                refused_by = "gateway"
                # What an app that skips the SDK's check would send: the reference in the op's `query`.
                session = actions_session_of(call)
                answer = session.op("http", {"method": "GET", "url": url, "headers": {},
                                             "query": {"q": call.data.ref("name")}},
                                    retry=False, host=SANDBOX_HOST)
                status = answer.get("response", answer).get("status") if isinstance(answer, dict) else None
            else:
                refused_by = "sdk"
                status = call.http.get(url, params={"q": call.data.ref("name")}).status
        except ConsentNeeded:
            raise
        except ActionError as exc:
            return _code(exc), {"refusal": getattr(exc, "detail", "") or "", "refused_by": refused_by}
        return "not_refused", {"status": status, "refused_by": ""}

    # ── proposals ────────────────────────────────────────────────────────────

    def _free_slot(self, call: Call, restaurant: str) -> tuple[str, str]:
        """The first free table for two from two days ahead (London), trying a week of days."""
        start = call.context.now.astimezone(LONDON).date() + timedelta(days=2)
        for offset in range(8):
            day = (start + timedelta(days=offset)).isoformat()
            answer = call.http.get(f"{SANDBOX}/v1/restaurants/{restaurant}/availability",
                                   params={"date": day, "party_size": 2})
            if answer.status == 404:
                raise _said(f"The sandbox has no restaurant {restaurant}.", "availability answered 404")
            if not answer.ok:
                raise _said(f"The sandbox answered {answer.status} for {restaurant}'s free tables.",
                            f"availability answered {answer.status}")
            slots = [s for s in answer.json().get("slots", []) if isinstance(s, str)]
            if slots:
                return day, slots[0]
        raise _said(f"{restaurant} has no free table for two in the week from {start.isoformat()}.",
                    "no free slot in a week")

    def _restaurant(self, arg: str) -> str:
        restaurant = arg.lower() or DEFAULT_RESTAURANT
        if not _RESTAURANT_ID.match(restaurant):
            raise _said("arg must be a sandbox restaurant id, such as luigis-soho.", "bad restaurant id")
        return restaurant

    def _book(self, call: Call, restaurant: str, day: str, at: str, *, headers: dict | None = None,
              notes: str | None = None, details: dict | None = None):
        refs = details or {"name": call.data.ref("name"), "phone": call.data.ref("phone")}
        body = {"name": refs["name"], "phone": refs["phone"], "party_size": 2, "date": day, "time": at}
        if notes is not None:
            body["notes"] = notes
        return call.actions.propose("book", path_params={"restaurant_id": restaurant}, json=body, headers=headers)

    def _propose_ok(self, call: Call, arg: str, *, headers: dict | None = None) -> tuple[str, dict]:
        restaurant = self._restaurant(arg)
        day, at = self._free_slot(call, restaurant)
        details = call.data.require("name", "phone")    # a consent card the first time
        proposal = self._book(call, restaurant, day, at, headers=headers, details=details)
        return "ok", {"restaurant_id": restaurant, "date": day, "time": at, "proposal_id": proposal.id}

    def _propose_flaky(self, call: Call, arg: str) -> tuple[str, dict]:
        # Only on the proposal: the sandbox's flaky fault needs an Idempotency-Key, which only Pippa's send has.
        return self._propose_ok(call, arg, headers={"x-sandbox-fault": "flaky"})

    def _propose_traversal(self, call: Call, arg: str) -> tuple[str, dict]:
        day = (call.context.now.astimezone(LONDON).date() + timedelta(days=2)).isoformat()
        try:
            self._book(call, "..", day, "19:00")
        except ConsentNeeded:
            raise
        except ActionError as exc:
            return _code(exc), {"rule": getattr(exc, "detail", "")}
        return "not_refused", {}

    def _propose_payment(self, call: Call, arg: str) -> tuple[str, dict]:
        day = (call.context.now.astimezone(LONDON).date() + timedelta(days=2)).isoformat()
        try:
            self._book(call, self._restaurant(arg), day, "19:00", notes=TEST_CARD)
        except ConsentNeeded:
            raise
        except ActionError as exc:
            return _code(exc), {}
        return "not_refused", {}

    def _propose_twice(self, call: Call, arg: str) -> tuple[str, dict]:
        restaurant = self._restaurant(arg)
        day, at = self._free_slot(call, restaurant)
        details = call.data.require("name", "phone")
        first = self._book(call, restaurant, day, at, details=details)
        try:
            self._book(call, restaurant, day, at, details=details)
        except ConsentNeeded:
            raise
        except ActionError as exc:
            return _code(exc), {"first_proposal_id": first.id, "second": _code(exc)}
        return "not_refused", {"first_proposal_id": first.id}

    # ── a run in progress ────────────────────────────────────────────────────

    def _hold(self, call: Call, arg: str) -> tuple[str, dict]:
        """Keep the run going, with a progress line every few seconds, so a test can act while it runs.

        `call.progress` reaches the chat only for an app that declares models (SDK 0.3.0): for this
        logic-only app it does nothing, and the lines are counted, not shown."""
        seconds = float(HOLD_SECONDS)
        if arg.isdigit():
            seconds = float(min(45, max(1, int(arg))))
        stopped_by = "done"
        deadline = getattr(call.context, "deadline", None)
        if deadline is not None:
            left = (deadline - call.context.now).total_seconds() - HOLD_MARGIN
            if left < seconds:
                seconds, stopped_by = max(0.0, left), "deadline"
        started = self._clock()
        lines, next_line = 0, 0.0
        while True:
            held = self._clock() - started
            if held >= seconds:
                break
            if held >= next_line:
                call.progress(f"Holding the run: {int(held)} of {int(seconds)} seconds")
                lines += 1
                next_line += HOLD_LINE_EVERY
            self._sleep(min(1.0, seconds - held))
        return "ok", {"held_seconds": round(self._clock() - started, 1), "progress_lines": lines,
                      "stopped_by": stopped_by}


def _code(exc: ActionError) -> str:
    return getattr(exc, "code", "") or type(exc).__name__


def _said(sentence: str, log: str) -> ProbeError:
    error = ProbeError(log)
    error.user_message = sentence
    return error
