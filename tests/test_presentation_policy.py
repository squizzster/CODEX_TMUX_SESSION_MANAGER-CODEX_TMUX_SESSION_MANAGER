"""Typed presentation policies preserve event meaning independently of rendering."""

from rodex.interaction_pipeline import InteractionOperation, InteractionRequest, SessionInteractionPipeline
from rodex.presentation_policy import (
    PRESENTATION_EVENT_HISTORY_LIMIT,
    PRESENTATION_ITEM_SELECTOR_HISTORY_LIMIT,
    PRESENTATION_ITEM_TEXT_HISTORY_LIMIT,
    PRESENTATION_POLICY_TARGET,
    PRESENTATION_TEXT_LIMIT_CHARS,
    PresentationEventKind,
    PresentationEventSelector,
    PresentationPolicyConfig,
    PresentationPolicyInteractionAdapter,
    PresentationSurface,
    SessionPresentationPipeline,
)

ROOT = "root-thread"
CHILD = "child-thread"


def item_event(method, item, *, thread_id=ROOT, turn_id="turn-1"):
    return {
        "method": method,
        "params": {
            "threadId": thread_id,
            "turnId": turn_id,
            "item": item,
        },
    }


def message_started(item_id="message-1", *, phase="commentary", thread_id=ROOT):
    return item_event(
        "item/started",
        {"id": item_id, "type": "agentMessage", "phase": phase, "text": ""},
        thread_id=thread_id,
    )


def message_delta(text, item_id="message-1", *, thread_id=ROOT):
    return {
        "method": "item/agentMessage/delta",
        "params": {
            "threadId": thread_id,
            "turnId": "turn-1",
            "itemId": item_id,
            "delta": text,
        },
    }


def message_completed(text, item_id="message-1", *, phase="commentary", thread_id=ROOT):
    return item_event(
        "item/completed",
        {"id": item_id, "type": "agentMessage", "phase": phase, "text": text},
        thread_id=thread_id,
    )


def thread_read_response(request_id, *items):
    return {
        "id": request_id,
        "result": {
            "thread": {
                "id": ROOT,
                "turns": [{"id": "turn-1", "items": list(items)}],
            }
        },
    }


def test_light_projects_only_exact_root_commentary_while_dark_remains_native():
    presentation = SessionPresentationPipeline()
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(
        item_event(
            "item/started",
            {"id": "command-1", "type": "commandExecution", "status": "inProgress"},
        )
    )
    presentation.observe_protocol_output(message_started())
    presentation.observe_protocol_output(message_delta("Checking "))
    presentation.observe_protocol_output(message_delta("the boundary."))
    presentation.observe_protocol_output(message_completed("Checking the boundary."))
    presentation.observe_protocol_output(message_completed("Partial answer", "partial-1", phase="partial_answer"))
    presentation.observe_protocol_output(message_completed("Secret final", "final-1", phase="final_answer"))
    presentation.observe_protocol_output(message_completed("Child update", "child-1", thread_id=CHILD))

    dark = presentation.snapshot()
    assert dark.policy_name == "dark" and dark.surface == PresentationSurface.NATIVE
    assert dark.events == () and dark.items == ()

    presentation.select_policy("light")
    light = presentation.snapshot()
    assert light.surface == PresentationSurface.SEMANTIC
    assert [item.text for item in light.items] == ["Checking the boundary."]
    assert {event.item_type for event in light.events} == {"agentMessage"}
    assert {event.phase for event in light.events} == {"commentary"}
    assert all(event.thread_id == ROOT for event in light.events)


def test_revision_is_a_cheap_change_token_and_subscribers_receive_only_real_changes():
    presentation = SessionPresentationPipeline(initial_policy="light")
    wakes = []
    unsubscribe = presentation.subscribe(lambda: wakes.append(presentation.revision))

    assert presentation.revision == 0
    presentation.bind_root_thread(ROOT)
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(None)
    assert presentation.revision == 1
    assert wakes == [1]

    unsubscribe()
    presentation.select_policy("dark")
    assert presentation.revision == 2
    assert wakes == [1]


def test_light_only_streams_public_summary_sections_and_replaces_them_on_completion():
    view = SessionPresentationPipeline(initial_policy="light")
    view.bind_root_thread(ROOT)
    item = {"type": "reasoning", "id": "rs_1", "summary": [], "content": ["raw body"], "text": "untyped body"}
    view.observe_protocol_output(item_event("item/started", item))

    def send(method, text, index=0):
        view.observe_protocol_output(
            {
                "method": "item/reasoning/" + method,
                "params": {"threadId": ROOT, "turnId": "turn-1", "itemId": "rs_1", "summaryIndex": index, "delta": text},
            }
        )

    send("textDelta", "raw body")
    send("summaryTextDelta", "invalid body", -1)
    view.observe_protocol_output(item_event("item/completed", {"id": "rs_1", "text": "untyped body"}))
    assert view.snapshot().items == ()
    send("summaryTextDelta", "Checking ")
    send("summaryTextDelta", "state")
    send("summaryTextDelta", "Next step", 1)
    assert [i.text for i in view.snapshot().items] == ["Checking state\n\nNext step"]
    view.observe_protocol_output(item_event("item/completed", {**item, "summary": ["Verified", "Ready"]}))
    view.observe_protocol_output(item_event("item/completed", {**item, "summary": ["child body"]}, thread_id=CHILD))
    send("summaryTextDelta", "late body", 1)
    assert [i.text for i in view.snapshot().items] == ["Verified\n\nReady"]
    assert "raw body" not in repr(view.snapshot())
    assert "untyped body" not in repr(view.snapshot())


def test_empty_reasoning_history_does_not_evict_visible_text_from_bulk_restore():
    view = SessionPresentationPipeline(initial_policy="light")
    view.observe_protocol_input({"id": 7, "method": "thread/read"})
    items = [{"type": "reasoning", "id": f"empty-{i}", "summary": [], "content": ["private"]} for i in range(1300)]
    items[0] = {"type": "reasoning", "id": "rs", "summary": ["Public summary"], "content": ["private"]}
    items[1] = {"type": "agentMessage", "id": "comment", "phase": "commentary", "text": "Progress"}
    turns = [{"id": str(i), "items": items[i : i + 200]} for i in range(0, len(items), 200)]
    view.observe_protocol_output({"id": 7, "result": {"thread": {"id": ROOT, "turns": turns}}})
    view.bind_root_thread(ROOT)
    assert [i.text for i in view.snapshot().items] == ["Public summary", "Progress"]
    assert "private" not in repr(view.snapshot())


def test_summary_delta_requires_the_open_turn_and_checks_across_chunk_boundaries():
    view = SessionPresentationPipeline(initial_policy="light")
    view.bind_root_thread(ROOT)
    item = {"id": "rs", "type": "reasoning", "summary": []}

    def delta(text, turn="turn-1"):
        view.observe_protocol_output(
            {
                "method": "item/reasoning/summaryTextDelta",
                "params": {"threadId": ROOT, "turnId": turn, "itemId": "rs", "summaryIndex": 0, "delta": text},
            }
        )

    view.observe_protocol_output(item_event("item/started", item))
    delta("wrong turn", "turn-2")
    assert view.snapshot().items == ()
    view.observe_protocol_output(item_event("item/completed", item))
    delta("after empty completion")
    assert view.snapshot().items == ()
    view.observe_protocol_output(item_event("item/started", item))
    delta("gAA")
    delta("AAsynthetic")
    delta("suffix")
    assert view.snapshot().items == ()
    assert "synthetic" not in repr(view.snapshot())
    view.observe_protocol_output(item_event("item/completed", {**item, "summary": ["Public"]}))
    assert [i.text for i in view.snapshot().items] == ["Public"]


def test_native_view_keeps_history_without_waking_and_reveals_it_on_policy_change():
    presentation = SessionPresentationPipeline()
    wakes = []
    presentation.subscribe(lambda: wakes.append(presentation.snapshot()))
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(message_started())
    for _ in range(PRESENTATION_EVENT_HISTORY_LIMIT + 1):
        presentation.observe_protocol_output(message_delta("x"))
    presentation.observe_protocol_output(message_completed("Completed in native mode"))
    presentation.observe_protocol_input({"id": 7, "method": "thread/read"})
    presentation.observe_protocol_output(
        thread_read_response(
            7,
            {"id": "hydrated", "type": "agentMessage", "phase": "commentary", "text": "From history"},
        )
    )
    presentation.observe_protocol_output(message_started("partial"))
    presentation.observe_protocol_output(message_delta("discard on disconnect", "partial"))
    presentation.reset_after_disconnect()

    assert wakes == []
    assert presentation.revision == presentation.snapshot().revision == 0
    assert presentation.snapshot().events == presentation.snapshot().items == ()
    presentation.select_policy("light")
    assert len(wakes) == 1
    assert [item.text for item in wakes[0].items] == ["Completed in native mode", "From history"]
    presentation.select_policy("light")
    assert len(wakes) == 1
    presentation.select_policy("dark")
    assert len(wakes) == 2 and wakes[-1].items == ()


def test_hidden_event_wakes_only_when_it_evicts_visible_event_history():
    presentation = SessionPresentationPipeline(initial_policy="light")
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(message_completed("Retained separately"))
    wakes = []
    presentation.subscribe(lambda: wakes.append(presentation.snapshot()))

    for _ in range(PRESENTATION_EVENT_HISTORY_LIMIT - 1):
        presentation.observe_protocol_output({"method": "hidden", "params": {"threadId": CHILD}})
    assert wakes == []
    presentation.observe_protocol_output({"method": "hidden", "params": {"threadId": CHILD}})
    assert len(wakes) == 1 and wakes[0].events == ()
    assert [item.text for item in wakes[0].items] == ["Retained separately"]
    presentation.observe_protocol_output({"method": "hidden", "params": {"threadId": CHILD}})
    assert len(wakes) == 1


def test_child_item_eviction_invalidates_visible_root_item_and_rebinding_reveals_child_history():
    presentation = SessionPresentationPipeline(initial_policy="light")
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(message_completed("Root item"))
    wakes = []
    presentation.subscribe(lambda: wakes.append(presentation.snapshot()))

    for index in range(PRESENTATION_ITEM_TEXT_HISTORY_LIMIT - 1):
        presentation.observe_protocol_output(message_completed("Child item", f"child-{index}", thread_id=CHILD))
    assert wakes == []
    presentation.observe_protocol_output(message_completed("Last child item", "last-child", thread_id=CHILD))
    assert len(wakes) == 1 and wakes[0].items == ()
    presentation.bind_root_thread(CHILD)
    assert len(wakes) == 2
    assert len(wakes[-1].items) == PRESENTATION_ITEM_TEXT_HISTORY_LIMIT
    assert wakes[-1].items[-1].text == "Last child item"


def test_unbound_view_and_hidden_disconnect_do_not_wake_but_visible_disconnect_does():
    presentation = SessionPresentationPipeline(initial_policy="light")
    wakes = []
    presentation.subscribe(lambda: wakes.append(presentation.snapshot()))
    presentation.observe_protocol_output(message_started())
    presentation.observe_protocol_output(message_delta("Waiting for root"))
    assert wakes == []
    presentation.bind_root_thread(ROOT)
    assert len(wakes) == 1 and wakes[0].items[0].text == "Waiting for root"
    presentation.reset_after_disconnect()
    assert len(wakes) == 2 and wakes[-1].items == ()
    presentation.observe_protocol_output(message_started("child", thread_id=CHILD))
    presentation.observe_protocol_output(message_delta("Hidden partial", "child", thread_id=CHILD))
    presentation.reset_after_disconnect()
    assert len(wakes) == 2


def test_streamed_commentary_is_visible_before_completion_and_completed_text_is_not_duplicated():
    presentation = SessionPresentationPipeline(initial_policy="light")
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(message_started())
    presentation.observe_protocol_output(message_delta("Live "))
    presentation.observe_protocol_output(message_delta("update"))
    assert [item.text for item in presentation.snapshot().items] == ["Live update"]
    assert presentation.snapshot().items[0].complete is False

    presentation.observe_protocol_output(message_completed("Live update"))
    assert [item.text for item in presentation.snapshot().items] == ["Live update"]
    assert presentation.snapshot().items[0].complete is True


def test_unknown_or_missing_phase_is_not_guessed_from_message_words():
    presentation = SessionPresentationPipeline(initial_policy="light")
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(message_completed("commentary", phase="final_answer"))
    presentation.observe_protocol_output(message_completed("I sound like an update", "unknown", phase=None))
    assert presentation.snapshot().items == ()


def test_semantic_policy_waits_for_the_exact_root_thread_binding():
    presentation = SessionPresentationPipeline(initial_policy="light")
    presentation.observe_protocol_output(message_completed("Not yet bound"))
    assert presentation.snapshot().items == ()

    presentation.bind_root_thread(ROOT)
    assert [item.text for item in presentation.snapshot().items] == ["Not yet bound"]


def test_noisy_unselected_events_cannot_evict_selected_item_text():
    presentation = SessionPresentationPipeline(initial_policy="light")
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(message_completed("Keep this commentary"))
    for index in range(600):
        presentation.observe_protocol_output(
            item_event(
                "item/completed",
                {
                    "id": f"command-{index}",
                    "type": "commandExecution",
                    "status": "completed",
                    "text": f"hidden output {index}",
                },
            )
        )

    snapshot = presentation.snapshot()
    assert snapshot.events == ()
    assert [item.text for item in snapshot.items] == ["Keep this commentary"]


def test_new_policy_selectors_can_admit_another_structural_event_without_transport_changes():
    policies = (
        PresentationPolicyConfig("dark", PresentationSurface.NATIVE),
        PresentationPolicyConfig(
            "commands",
            PresentationSurface.SEMANTIC,
            (PresentationEventSelector(item_types=frozenset({"commandExecution"})),),
            "Command activity",
        ),
    )
    presentation = SessionPresentationPipeline(policies)
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(
        item_event(
            "item/completed",
            {"id": "command-1", "type": "commandExecution", "status": "completed"},
        )
    )
    presentation.select_policy("commands")
    assert [(event.item_type, event.status) for event in presentation.snapshot().events] == [
        ("commandExecution", "completed")
    ]


def test_item_delta_inherits_its_structural_identity_for_future_configured_policies():
    policies = (
        PresentationPolicyConfig(
            "command-output",
            PresentationSurface.SEMANTIC,
            (
                PresentationEventSelector(
                    kinds=frozenset({PresentationEventKind.ITEM_DELTA}),
                    item_types=frozenset({"commandExecution"}),
                ),
            ),
            "Command output",
        ),
    )
    presentation = SessionPresentationPipeline(policies, initial_policy="command-output")
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(
        item_event(
            "item/started",
            {"id": "command-1", "type": "commandExecution", "status": "inProgress"},
        )
    )
    presentation.observe_protocol_output(
        {
            "method": "item/commandExecution/outputDelta",
            "params": {
                "threadId": ROOT,
                "turnId": "turn-1",
                "itemId": "command-1",
                "delta": "typed command output",
            },
        }
    )

    assert [(event.item_type, event.text) for event in presentation.snapshot().events] == [
        ("commandExecution", "typed command output")
    ]
    assert [(item.item_type, item.text) for item in presentation.snapshot().items] == [
        ("commandExecution", "typed command output")
    ]


def test_item_retains_configured_selector_evidence_while_later_events_supply_its_text():
    policies = (
        PresentationPolicyConfig(
            "started-commands",
            PresentationSurface.SEMANTIC,
            (
                PresentationEventSelector(
                    methods=frozenset({"item/started"}),
                    item_types=frozenset({"commandExecution"}),
                ),
            ),
            "Started command output",
        ),
    )
    presentation = SessionPresentationPipeline(policies, initial_policy="started-commands")
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(
        item_event(
            "item/started",
            {"id": "command-1", "type": "commandExecution", "status": "inProgress"},
        )
    )
    wakes = []
    presentation.subscribe(lambda: wakes.append(presentation.snapshot()))
    for index in range(20):
        presentation.observe_protocol_output(
            {
                "method": "item/commandExecution/outputDelta",
                "params": {
                    "threadId": ROOT,
                    "turnId": "turn-1",
                    "itemId": "command-1",
                    "delta": str(index % 10),
                },
            }
        )

    assert [item.text for item in presentation.snapshot().items] == ["01234567890123456789"]
    assert len(wakes) == 20
    assert wakes[-1].items == presentation.snapshot().items


def test_other_policy_selector_history_eviction_invalidates_selected_item():
    policies = tuple(
        PresentationPolicyConfig(
            name,
            PresentationSurface.SEMANTIC,
            (PresentationEventSelector(methods=frozenset({method})),),
            name,
        )
        for name, method in (("completed", "item/completed"), ("deltas", "item/agentMessage/delta"))
    )
    presentation = SessionPresentationPipeline(policies, initial_policy="completed")
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(message_completed("Retained text"))
    initial = presentation.snapshot()
    wakes = []
    presentation.subscribe(lambda: wakes.append(presentation.snapshot()))

    for _ in range(PRESENTATION_ITEM_SELECTOR_HISTORY_LIMIT - 1):
        presentation.observe_protocol_output(message_delta(""))
    assert wakes == []
    presentation.observe_protocol_output(message_delta(""))
    assert len(wakes) == 1
    assert wakes[0].revision == initial.revision + 1
    assert wakes[0].items == ()
    assert wakes[0].events == initial.events
    presentation.select_policy("deltas")
    assert [item.text for item in wakes[-1].items] == ["Retained text"]


def test_thread_read_response_hydrates_typed_history_once_using_exact_request_identity():
    presentation = SessionPresentationPipeline(initial_policy="light")
    presentation.bind_root_thread(ROOT)
    response = thread_read_response(
        7,
        {"id": "commentary-1", "type": "agentMessage", "phase": "commentary", "text": "From history"},
        {"id": "answer-1", "type": "agentMessage", "phase": "final_answer", "text": "Hidden answer"},
        {"id": "command-1", "type": "commandExecution", "status": "completed"},
    )
    presentation.observe_protocol_input({"id": 7, "method": "thread/read"})
    presentation.observe_protocol_output({**response, "id": "7"})
    assert presentation.snapshot().items == ()

    presentation.observe_protocol_output(response)
    first_snapshot = presentation.snapshot()
    assert [item.text for item in first_snapshot.items] == ["From history"]

    presentation.observe_protocol_input({"id": 8, "method": "thread/read"})
    presentation.observe_protocol_output({**response, "id": 8})
    second_snapshot = presentation.snapshot()
    assert second_snapshot.items == first_snapshot.items
    assert second_snapshot.events == first_snapshot.events


def test_disconnect_forgets_pending_response_correlations_even_without_partial_text():
    presentation = SessionPresentationPipeline(initial_policy="light")
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_input({"id": 7, "method": "thread/read"})
    presentation.reset_after_disconnect()
    presentation.observe_protocol_output(
        thread_read_response(
            7,
            {"id": "commentary-1", "type": "agentMessage", "phase": "commentary", "text": "Stale response"},
        )
    )
    assert presentation.snapshot().items == ()


def test_native_paginated_restore_correlates_requests_and_preserves_the_latest_text():
    view = SessionPresentationPipeline(initial_policy="light")
    view.bind_root_thread(ROOT)
    params = {"threadId": ROOT, "sortDirection": "desc"}
    request = {"method": "thread/items/list", "id": 7, "params": params}

    def entry(index):
        return {
            "turnId": f"turn-{index}",
            "item": {"id": f"rs-{index}", "type": "reasoning", "summary": [str(index)], "content": ["private"]},
        }

    page = {"id": 7, "result": {"data": [entry(4), entry(3)], "nextCursor": "older"}}
    view.observe_protocol_input(request)
    view.observe_protocol_output({**page, "id": "7"})
    assert view.snapshot().items == ()
    view.observe_protocol_output(page)
    view.observe_protocol_input(request)
    view.observe_protocol_output(page)
    assert [(i.turn_id, i.text) for i in view.snapshot().items] == [("turn-3", "3"), ("turn-4", "4")]
    view.observe_protocol_output(message_completed("latest"))
    view.observe_protocol_input({**request, "params": {**params, "cursor": "older"}})
    view.observe_protocol_output({"id": 7, "result": {"data": [entry(i) for i in range(3, -150, -1)]}})
    items = view.snapshot().items
    assert len(items) == PRESENTATION_ITEM_TEXT_HISTORY_LIMIT
    assert [i.text for i in items[-5:]] == ["1", "2", "3", "4", "latest"]
    assert "private" not in repr(view.snapshot())


def test_resume_turns_and_ascending_item_pages_share_history_identity_and_order():
    view = SessionPresentationPipeline(initial_policy="light")
    view.bind_root_thread(ROOT)

    def message(index):
        return {"id": str(index), "type": "agentMessage", "phase": "commentary", "text": str(index)}

    def request(method):
        view.observe_protocol_input({"method": method, "id": 1, "params": {"threadId": ROOT}})

    request("thread/resume")
    view.observe_protocol_output(thread_read_response(1, message(1)))
    request("thread/turns/list")
    view.observe_protocol_output(
        {"id": 1, "result": {"data": [{"id": f"turn-{i}", "items": [message(i)]} for i in (3, 2, 1)]}}
    )
    request("thread/items/list")
    view.observe_protocol_output(
        {"id": 1, "result": {"data": [{"turnId": "turn-3", "item": message(i)} for i in (3, 4, 5)]}}
    )
    request("thread/items/list")
    view.reset_after_disconnect()
    view.observe_protocol_output({"id": 1, "result": {"data": [{"turnId": "turn-3", "item": message(6)}]}})
    assert [i.text for i in view.snapshot().items] == ["1", "2", "3", "4", "5"]


def test_policy_selection_uses_the_shared_interaction_target_and_rejects_unknown_policies():
    interactions = SessionInteractionPipeline()
    presentation = SessionPresentationPipeline()
    adapter = PresentationPolicyInteractionAdapter(interactions, presentation, "runtime-1")
    try:
        result = interactions.execute(
            InteractionRequest(
                PRESENTATION_POLICY_TARGET,
                InteractionOperation.SELECT_PRESENTATION_POLICY,
                "configured-input",
                payload="light",
            )
        )
        assert result.accepted and presentation.snapshot().policy_name == "light"
        rejected = interactions.execute(
            InteractionRequest(
                PRESENTATION_POLICY_TARGET,
                InteractionOperation.SELECT_PRESENTATION_POLICY,
                "configured-input",
                payload="unknown",
            )
        )
        assert not rejected.accepted and presentation.snapshot().policy_name == "light"
    finally:
        adapter.close()
    assert PRESENTATION_POLICY_TARGET not in interactions._targets


def test_disconnect_discards_only_partial_item_text_state():
    presentation = SessionPresentationPipeline(initial_policy="light")
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(message_started("partial"))
    presentation.observe_protocol_output(message_delta("unfinished", "partial"))
    presentation.observe_protocol_output(message_completed("retained", "complete"))
    presentation.reset_after_disconnect()
    assert [item.text for item in presentation.snapshot().items] == ["retained"]


def test_saturated_stream_keeps_its_text_buffer_until_the_exact_completion():
    presentation = SessionPresentationPipeline(initial_policy="light")
    presentation.bind_root_thread(ROOT)
    presentation.observe_protocol_output(message_started())
    presentation.observe_protocol_output(message_delta("x" * (PRESENTATION_TEXT_LIMIT_CHARS - 1)))
    presentation.observe_protocol_output(message_delta("yz"))
    full = presentation.snapshot().items[0].text
    assert full.endswith("y") and len(full) == PRESENTATION_TEXT_LIMIT_CHARS
    for _ in range(10):
        presentation.observe_protocol_output(message_delta("z"))
    assert presentation.snapshot().items[0].text is full
    presentation.observe_protocol_output(message_completed("finished"))
    assert presentation.snapshot().items[0].text == "finished"
