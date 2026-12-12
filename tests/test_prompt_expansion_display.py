"""Forwarded text is a bounded local view, never another model submission."""

import json
from dataclasses import replace

import pytest

from rodex.interaction_pipeline import (
    DeliveryStatus,
    InteractionOperation,
    InteractionRequest,
    InteractionResult,
    InteractionTarget,
    SessionInteractionPipeline,
)
from rodex.prompt_expansion_display import PROMPT_EXPANSION_MAX_CHARACTERS, PromptExpansion, PromptExpansionDisplay
from rodex.protocol_input_text import PromptTextEdit


def submission(*texts, method="turn/start"):
    return json.dumps({"id": 1, "method": method, "params": {"input": [{"type": "text", "text": t} for t in texts]}})


@pytest.mark.parametrize("method", ["turn/start", "turn/steer", "thread/queue/add", "thread/queue/update"])
def test_forwarded_actual_multipart_expansion_without_a_second_hook_call(method):
    display = PromptExpansionDisplay()
    source = object()
    display.bind_source(source)
    calls, sent = [], []

    def hook(texts):
        calls.append(texts)
        return tuple((PromptTextEdit(len(text), len(text), "!"),) for text in texts)

    pipeline = SessionInteractionPipeline(input_text_hook=hook)

    def deliver(request):
        assert display.snapshot(0) == (None, None)  # No speculative preview before send.
        sent.append(request.payload)
        return InteractionResult(DeliveryStatus.DELIVERED)

    pipeline.register(
        InteractionTarget(
            "primary",
            "runtime",
            frozenset({InteractionOperation.PROTOCOL_INPUT}),
            lambda: True,
            deliver,
            observe_delivered=lambda original, forwarded: display.observe_forwarded(
                source, original.payload, forwarded.payload
            ),
        )
    )
    assert pipeline.execute(
        InteractionRequest(
            "primary", InteractionOperation.PROTOCOL_INPUT, "test", payload=submission("Hello", "world", method=method)
        )
    ).accepted
    assert calls == [("Hello", "world")]
    assert len(sent) == 1
    assert display.snapshot(0)[0] == PromptExpansion("Hello\nworld", "Hello!\nworld!")
    assert not hasattr(pipeline.records[0], "payload")


@pytest.mark.parametrize("failure", ["reject", "raise", "display"])
def test_failed_delivery_never_displays_and_display_failure_never_retries(failure):
    observations, sends = [], []
    pipeline = SessionInteractionPipeline()

    def deliver(request):
        sends.append(request)
        if failure == "raise":
            raise OSError("transport failed")
        return InteractionResult(DeliveryStatus.REJECTED if failure == "reject" else DeliveryStatus.DELIVERED)

    def observe(original, forwarded):
        observations.append(forwarded)
        raise RuntimeError("display failed")

    target = InteractionTarget("primary", "runtime", frozenset(InteractionOperation), lambda: True, deliver)
    pipeline.register(replace(target, observe_delivered=observe))
    request = InteractionRequest("primary", InteractionOperation.PROTOCOL_INPUT, "test", payload=submission("push"))
    if failure == "raise":
        with pytest.raises(OSError):
            pipeline.execute(request)
    else:
        assert pipeline.execute(request).accepted == (failure == "display")
    assert len(sends) == 1
    assert len(observations) == (1 if failure == "display" else 0)


def test_latest_only_source_fencing_startup_expiry_and_unchanged_submission():
    display = PromptExpansionDisplay()
    old, current = object(), object()
    display.bind_source(old)
    display.observe_forwarded(old, submission("push"), submission("expanded"))
    wakes = []
    unsubscribe = display.subscribe(lambda: wakes.append(True))
    assert display.snapshot(0)[0] == PromptExpansion("push", "expanded")  # Initial argv precedes gateway subscription.
    display.bind_source(current)
    display.observe_forwarded(old, submission("push"), submission("stale"))
    display.release_source(old)
    assert display.snapshot(0) == (None, None)
    for i in range(1000):
        display.observe_forwarded(current, submission("push"), submission(str(i)))
    assert display.snapshot(0)[0] == PromptExpansion("push", "999")
    display.observe_forwarded(current, submission("plain"), submission("plain"))
    assert display.snapshot(0)[0] == PromptExpansion("push", "999")  # Unchanged native helper input does not erase it.
    display.observe_forwarded(current, submission("push"), submission("x" * 100_000))
    expansion, expiry = display.snapshot(0)
    assert len(expansion.original_text) + len(expansion.forwarded_text) <= PROMPT_EXPANSION_MAX_CHARACTERS
    assert expansion.forwarded_text.endswith("…")
    assert display.snapshot(expiry) == (None, None)
    unsubscribe()
    before = len(wakes)
    display.release_source(current)
    assert len(wakes) == before


def test_replacing_gateway_subscription_cannot_be_unsubscribed_by_old_gateway():
    display = PromptExpansionDisplay()
    wakes = []
    old = display.subscribe(lambda: wakes.append("old"))
    display.subscribe(lambda: wakes.append("new"))
    old()
    display.bind_source(object())
    assert wakes == ["new"]


def test_large_original_and_multipart_expansion_share_one_bounded_display_budget():
    display = PromptExpansionDisplay()
    source = object()
    display.bind_source(source)
    display.observe_forwarded(source, submission("o" * 100_000), submission("a" * 4000, "b" * 100_000))
    expansion, _expiry = display.snapshot(0)
    assert len(expansion.original_text) == 512
    assert expansion.original_text.endswith("…")
    assert expansion.forwarded_text.startswith("a" * 4000 + "\n")
    assert expansion.forwarded_text.endswith("…")
    assert len(expansion.original_text) + len(expansion.forwarded_text) == PROMPT_EXPANSION_MAX_CHARACTERS


def echo_request(method, text, rpc_id=7):
    params = {"threadId": "root", "input": [{"type": "text", "text": text}]}
    if method == "thread/queue/update":
        params["queuedSubmissionId"] = "queued"
    else:
        params["clientUserMessageId"] = "client"
    if method == "turn/steer":
        params["expectedTurnId"] = "turn"
    return json.dumps({"id": rpc_id, "method": method, "params": params})


def echo_event(text="expanded", thread="root", client="client", turn="turn"):
    return {
        "method": "item/completed",
        "params": {
            "threadId": thread,
            "turnId": turn,
            "item": {
                "type": "userMessage",
                "id": "saved",
                "clientId": client,
                "content": [{"type": "text", "text": text}],
            },
        },
    }


@pytest.mark.parametrize("method", ["turn/start", "turn/steer", "thread/queue/add", "thread/queue/update"])
@pytest.mark.parametrize("fast", [True, False])
def test_only_confirmed_rewrite_changes_native_client_correlation_once(method, fast):
    display = PromptExpansionDisplay()
    source = object()
    display.bind_source(source)
    original, sent = echo_request(method, "push"), echo_request(method, "expanded")
    display.prepare_echo(source, original, sent, "root")
    assert display.snapshot(0)[0] is None
    if not fast:
        display.observe_forwarded(source, original, sent)
    result = {
        "turn/start": {"turn": {"id": "turn"}},
        "turn/steer": {"turnId": "turn"},
    }.get(method, {"queuedSubmission": {"id": "queued", "clientUserMessageId": "client"}})
    reply = {"id": 7, "result": result}
    raw = json.dumps(reply)
    assert display.native_message(source, raw, reply, "root") is raw
    event = echo_event()
    wire = json.dumps(event).encode()
    changed = display.native_message(source, wire, event, "root")
    assert isinstance(changed, bytes)
    local = json.loads(changed)
    assert local["params"]["item"]["clientId"].startswith("rodex-display-")
    local["params"]["item"]["clientId"] = "client"
    assert local == event == json.loads(wire)
    assert display.native_message(source, wire, event, "root") is wire
    if fast:
        display.observe_forwarded(source, original, sent)
    assert display.snapshot(0)[0] == PromptExpansion("push", "expanded", native_echoed=True)


@pytest.mark.parametrize(
    "scenario",
    [
        "unacknowledged",
        "error",
        "wrong_rpc_type",
        "wrong_thread",
        "wrong_turn",
        "wrong_client",
        "wrong_text",
        "wrong_binding",
        "disconnected",
        "unchanged",
        "other_method",
        "wrong_shape",
    ],
)
def test_unconfirmed_messages_are_byte_identical(scenario):
    display = PromptExpansionDisplay()
    source = object()
    display.bind_source(source)
    before = echo_request("turn/start", "push")
    after = echo_request("turn/start", "expanded")
    display.prepare_echo(source, before if scenario != "unchanged" else after, after, "root")
    reply = {"id": "7" if scenario == "wrong_rpc_type" else 7, "result": {"turn": {"id": "turn"}}}
    if scenario == "error":
        reply = {"id": 7, "error": {"code": -32000}}
    if scenario == "wrong_shape":
        reply = {"id": 7, "result": {"turnId": "turn"}}
    if scenario != "unacknowledged":
        display.native_message(source, json.dumps(reply), reply, "root")
    if scenario == "disconnected":
        display.release_source(source)
        source = object()
        display.bind_source(source)
    event = echo_event(
        **{
            "wrong_thread": {"thread": "child"},
            "wrong_client": {"client": "other"},
            "wrong_turn": {"turn": "newer"},
            "wrong_text": {"text": "different"},
        }.get(scenario, {})
    )
    if scenario == "other_method":
        event["method"] = "item/started"
    wire = json.dumps(event)
    assert display.native_message(source, wire, event, "other" if scenario == "wrong_binding" else "root") is wire
