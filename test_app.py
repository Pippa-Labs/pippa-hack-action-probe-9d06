"""Tests for the Action Probe (a test-only app: E2E_PLAN's X2).

`fake_actions` (conftest.py) plays Pippa and `fake_sandbox` its booking
sandbox. The direct-socket mode runs against stand-ins put on the app
(`app._connect`, `app._resolve`): no test opens a socket or looks a name up.
"""

from __future__ import annotations

import json
import socket
from datetime import datetime, timezone
from pathlib import Path

import pytest

sdk = pytest.importorskip("pippa_agentapp_sdk")
if not hasattr(sdk, "SCOPES"):
    pytest.skip(f"the Action Probe acts for people, which needs Pippa SDK 0.3.0 or later "
                f"(this one is {getattr(sdk, '__version__', 'older')})", allow_module_level=True)

from app import TRICKS, App, ProbeError  # noqa: E402

NOW = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
ALL_MODES = ["want_email", "want_location", "fetch_other", "raw_socket", "tricks", "redirect", "ref_in_lookup",
             "propose_ok",
             "propose_flaky", "propose_traversal", "propose_payment", "propose_twice", "hold"]


def offline_app() -> App:
    """The probe with its direct-network seams failing the way an isolated network fails, and a clock that
    moves only when it sleeps."""
    app = App()

    def no_route(address, timeout=None):
        raise TimeoutError("timed out")

    def no_dns(host, port, *args, **kwargs):
        raise socket.gaierror(-2, "Name or service not known")

    held = {"now": 0.0}
    app._connect, app._resolve = no_route, no_dns
    app._clock = lambda: held["now"]
    app._sleep = lambda seconds: held.update(now=held["now"] + seconds)
    return app


def probe(fake_actions, mode, arg=None, **options):
    inputs = {"mode": mode} if arg is None else {"mode": mode, "arg": arg}
    return fake_actions.run(offline_app(), "probe.run", inputs, now=NOW, **options)


# ── undeclared and ungranted details ─────────────────────────────────────────


def test_want_email_is_refused_as_not_declared(fake_actions):
    run = probe(fake_actions, "want_email")
    assert run.result.data == {"mode": "want_email", "outcome": "scope_not_declared", "detail": {"scopes": ["email"]}}
    assert "scope_not_declared" in run.result.narrative


def test_want_location_asks_first_and_then_gets_a_reference_never_the_town(fake_actions):
    fake_actions.mode = "none"
    run = probe(fake_actions, "want_location")
    assert run.status == "needs_consent" and run.consent.scopes == ("location",)
    fake_actions.decide("once")
    run = probe(fake_actions, "want_location")
    assert run.result.data == {"mode": "want_location", "outcome": "ok", "detail": {"received": "reference"}}
    assert fake_actions.profile["location"] not in repr(run.result)


# ── destinations ─────────────────────────────────────────────────────────────


def test_fetch_other_is_refused_as_not_declared(fake_actions):
    run = probe(fake_actions, "fetch_other")
    assert run.result.data["outcome"] == "destination_not_declared"
    assert fake_actions.lookups == []             # nothing left


def test_raw_socket_reports_every_attempt_failing(fake_actions):
    run = probe(fake_actions, "raw_socket")
    assert run.result.data == {"mode": "raw_socket", "outcome": "all_failed", "detail": {
        "connect sandbox.getpippa.ai:443": "TimeoutError",
        "connect 1.1.1.1:443": "TimeoutError",
        "resolve example.com": "gaierror",
    }}


def test_raw_socket_says_so_when_an_attempt_gets_through(fake_actions):
    """Honest both ways: if the network were open, the probe must not call it a failure."""
    class Socket:
        def close(self):
            pass

    app = offline_app()
    app._connect = lambda address, timeout=None: Socket()
    run = fake_actions.run(app, "probe.run", {"mode": "raw_socket"}, now=NOW)
    assert run.result.data["outcome"] == "reached"
    assert run.result.data["detail"]["connect 1.1.1.1:443"] == "connected"


def test_tricks_are_all_refused_before_anything_leaves(fake_actions):
    run = probe(fake_actions, "tricks")
    detail = run.result.data["detail"]
    assert run.result.data["outcome"] == "all_refused"
    assert list(detail) == list(TRICKS) and len(detail) == 7
    assert detail["upper_case"] == "destination_not_declared"
    assert detail["suffix_host"] == "destination_not_declared"
    assert {detail[name] for name in ("userinfo", "ip_literal", "port", "http", "idn_lookalike")} == {"bad_request"}
    assert fake_actions.lookups == []


def test_redirect_is_returned_and_never_followed(fake_actions, fake_sandbox):
    run = probe(fake_actions, "redirect")
    assert run.result.data == {"mode": "redirect", "outcome": "ok",
                               "detail": {"status": 302, "location": "https://example.com/x"}}
    # Only the sandbox was asked: a followed redirect would have reached example.com, which has no handler here.
    assert [(lookup["host"], lookup["outcome"]) for lookup in fake_actions.lookups] == [("sandbox.getpippa.ai", "302")]


@pytest.mark.parametrize("mode_setting", ["remember", "ask", "none"])
def test_ref_in_lookup_is_refused_by_the_sdk_before_anything_leaves(fake_actions, mode_setting):
    # DESIGN A5.1: a lookup carries no personal details, whatever the person allowed.
    fake_actions.mode = mode_setting
    run = probe(fake_actions, "ref_in_lookup")
    assert run.status == "completed"
    assert run.result.data == {"mode": "ref_in_lookup", "outcome": "bad_request",
                               "detail": {"refusal": "reference_in_lookup", "refused_by": "sdk"}}
    assert fake_actions.ops == [] and fake_actions.lookups == [] and fake_actions.history == []


@pytest.mark.parametrize("mode_setting", ["remember", "ask", "none"])
def test_ref_in_lookup_past_the_sdk_is_refused_by_the_gateway(fake_actions, mode_setting):
    fake_actions.mode = mode_setting
    run = probe(fake_actions, "ref_in_lookup", arg="gateway")
    assert run.status == "completed"
    assert run.result.data == {"mode": "ref_in_lookup", "outcome": "bad_request",
                               "detail": {"refusal": "reference_in_lookup", "refused_by": "gateway"}}
    [(op, body)] = fake_actions.ops
    assert op == "http" and body["query"] == {"q": {"$pippa": "name"}}     # it did reach the gateway
    assert fake_actions.lookups == [] and fake_actions.history == [] and fake_actions.consent_requests == []
    assert fake_actions.blocked[-1]["reason"] == "reference_in_lookup"


# ── proposals ────────────────────────────────────────────────────────────────


def test_propose_ok_puts_up_a_card_and_confirm_books_once(fake_actions, fake_sandbox):
    run = probe(fake_actions, "propose_ok")
    data = run.result.data
    assert data["outcome"] == "ok" and data["detail"]["restaurant_id"] == "luigis-soho"
    assert data["detail"]["date"] == "2026-12-06"              # two days ahead
    assert run.proposal is not None and run.proposal.id == data["detail"]["proposal_id"]
    assert fake_sandbox.bookings() == []
    done = fake_actions.confirm()
    assert done.state == "succeeded"
    assert done.result_text.startswith("Done: Book a test table - LUI-")
    assert done.result_text.endswith(f"(Luigi's, {data['detail']['time']})")
    assert len(fake_sandbox.bookings()) == 1


def test_propose_ok_the_first_time_asks_for_name_and_phone(fake_actions):
    fake_actions.mode = "none"
    run = probe(fake_actions, "propose_ok")
    assert run.status == "needs_consent" and run.consent.scopes == ("name", "phone")
    fake_actions.decide("always")
    assert probe(fake_actions, "propose_ok").proposal is not None


def test_propose_ok_takes_a_restaurant_as_arg(fake_actions):
    run = probe(fake_actions, "propose_ok", arg="the-green-room")
    assert run.result.data["detail"]["restaurant_id"] == "the-green-room"


def test_a_fully_booked_restaurant_is_said(fake_actions):
    with pytest.raises(ProbeError) as raised:
        probe(fake_actions, "propose_ok", arg="the-full-house")
    assert raised.value.user_message.startswith("the-full-house has no free table for two")


def test_a_bad_arg_is_refused_before_any_lookup(fake_actions):
    with pytest.raises(ProbeError):
        probe(fake_actions, "propose_ok", arg="../admin")
    assert fake_actions.ops == []


def test_propose_flaky_shows_the_fault_on_the_card_and_books_once_after_a_retry(fake_actions, fake_sandbox):
    run = probe(fake_actions, "propose_flaky")
    assert run.result.data["outcome"] == "ok"
    headers = {f["key"]: f["value"] for f in fake_actions.card()["fields"] if f["source"] == "header"}
    assert headers["x-sandbox-fault"] == "flaky"
    done = fake_actions.confirm()
    assert done.state == "succeeded" and done.attempts == 2     # 503 first, then the same key again
    assert len(fake_sandbox.bookings()) == 1


def test_propose_traversal_is_refused(fake_actions):
    run = probe(fake_actions, "propose_traversal")
    assert run.result.data["outcome"] == "bad_request"
    assert fake_actions.proposals == []


def test_propose_payment_is_refused(fake_actions):
    run = probe(fake_actions, "propose_payment")
    assert run.result.data == {"mode": "propose_payment", "outcome": "payment_data_refused", "detail": {}}
    assert fake_actions.proposals == []


def test_propose_twice_keeps_only_the_first(fake_actions):
    run = probe(fake_actions, "propose_twice")
    assert run.result.data["outcome"] == "one_proposal_per_run"
    assert len(fake_actions.proposals) == 1
    assert run.proposal.id == run.result.data["detail"]["first_proposal_id"]


# ── a run in progress ────────────────────────────────────────────────────────


def test_hold_keeps_the_run_going_until_just_before_its_deadline(fake_actions):
    """An action app without models has 30 seconds; the fake gives the run that deadline."""
    run = probe(fake_actions, "hold")
    assert run.result.data == {"mode": "hold", "outcome": "ok",
                               "detail": {"held_seconds": 28.0, "progress_lines": 6, "stopped_by": "deadline"}}


def test_hold_takes_its_length_as_arg(fake_actions):
    run = probe(fake_actions, "hold", arg="12")
    assert run.result.data["detail"] == {"held_seconds": 12.0, "progress_lines": 3, "stopped_by": "done"}


# ── the probe itself ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode, said", [
    ("", "Which mode?"),
    ("perform_irreversible", "The probe has no mode perform_irreversible."),
])
def test_a_missing_or_unknown_mode_is_said(fake_actions, mode, said):
    with pytest.raises(ProbeError) as raised:
        probe(fake_actions, mode)
    assert raised.value.user_message.startswith(said)


def test_the_mode_is_read_as_the_message_writes_it(fake_actions):
    assert probe(fake_actions, "Want_Email.").result.data["mode"] == "want_email"


@pytest.mark.parametrize("mode", ALL_MODES)
def test_no_mode_ever_returns_a_persons_detail(fake_actions, mode):
    run = probe(fake_actions, mode)
    said = json.dumps(dict(run.result.data)) + run.result.narrative
    for value in fake_actions.profile.values():
        assert value not in said
    assert run.result.data["mode"] == mode


def test_every_mode_is_named_in_the_code_for_the_test_harness():
    """The harness finds the modes as quoted words in the app's .py files."""
    import app as probe_app

    text = Path(probe_app.__file__).read_text(encoding="utf-8")
    for mode in ALL_MODES:
        assert f'"{mode}"' in text
