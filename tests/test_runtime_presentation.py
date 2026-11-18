"""Bulk history may lag the terminal, but subsequent semantic deltas must stay ordered."""

from __future__ import annotations

import json
from threading import Event

import pytest
from test_presentation_policy import ROOT, message_completed, message_delta, thread_read_response
from test_primary_event_continuity import connect, running_proxy

import rodex.runtime_presentation as runtime
from rodex.presentation_policy import PresentationSurface, SessionPresentationPipeline
from rodex.protocol_projection import ProtocolProjectionGuard


@pytest.fixture
def panel():
    view = runtime.RuntimePresentationPipeline(ProtocolProjectionGuard())
    view.select_policy("light")
    view.bind_root_thread(ROOT)
    yield view
    view.close()


def pause_history(monkeypatch):
    entered, release = Event(), Event()
    original = SessionPresentationPipeline._hydrate

    def paused(self, history, cancelled):
        entered.set()
        assert release.wait(3)
        return original(self, history, cancelled)

    monkeypatch.setattr(SessionPresentationPipeline, "_hydrate", paused)
    return entered, release


def response(key=1, text="original"):
    return thread_read_response(key, {"id": "message-1", "type": "agentMessage", "phase": "commentary", "text": text})


def start_read(panel, key=1, text="original"):
    panel.observe_protocol_input({"id": key, "method": "thread/read"})
    panel.observe_native_output(response(key, text), source_bytes=500)


def test_blocked_history_cannot_hold_native_frames_or_display_reads(panel, tmp_path, monkeypatch):
    entered, release = pause_history(monkeypatch)
    displayed = Event()

    def on_change():
        if any(item.text == "original suffix" for item in panel.snapshot().items):
            displayed.set()

    panel.subscribe(on_change)

    def project(frame, event):
        panel.observe_native_output(event, source_bytes=len(frame))

    with (
        running_proxy(tmp_path, on_server_message=project) as (_proxy, _tap),
        connect(tmp_path / "proxy.sock", "/rpc") as tui,
    ):
        try:
            panel.observe_protocol_input({"id": 1, "method": "thread/read"})
            frame = json.dumps(response())
            tui.send(frame)
            assert tui.recv(timeout=1) == frame and entered.wait(1)
            assert panel.snapshot().items == ()
            for frame in (json.dumps(message_delta(" suffix")), b"next native frame"):
                tui.send(frame)
                assert tui.recv(timeout=1) == frame
        finally:
            release.set()
        assert displayed.wait(1)


@pytest.mark.parametrize("reset", [True, False], ids=["disconnect", "overload"])
def test_stale_read_cannot_overwrite_replacement_and_recovery(panel, monkeypatch, reset):
    entered, release = pause_history(monkeypatch)
    monkeypatch.setattr(runtime, "_PENDING_FRAMES", 1)
    recovered = Event()
    panel.subscribe(lambda: recovered.set() if any(i.text == "replacement" for i in panel.snapshot().items) else None)
    try:
        start_read(panel)
        assert entered.wait(1)
        if reset:
            panel.reset_after_disconnect()
        else:
            for _ in range(2):
                panel.observe_native_output(message_delta("lost"), source_bytes=50)
            assert panel.snapshot().surface == PresentationSurface.NATIVE
        start_read(panel, 2, "replacement")
        release.set()
        assert recovered.wait(1)
        assert [i.text for i in panel.snapshot().items] == ["replacement"]
    finally:
        release.set()


def test_ordinary_output_uses_no_worker(panel):
    panel.observe_native_output(message_completed("live"), source_bytes=50)
    assert panel._worker is None
    assert [i.text for i in panel.snapshot().items] == ["live"]


@pytest.mark.parametrize("sparse,overlap", [(False, False), (True, False), (True, True)])
def test_large_staged_history_preserves_order_sparse_items_and_dedup(sparse, overlap):
    expected = SessionPresentationPipeline(initial_policy="light")
    expected.bind_root_thread(ROOT)
    expected.observe_protocol_output(message_completed("preexisting", "old"))
    stage = expected._copy_for_history()
    turns = []
    for turn in range(8):
        items = [
            {
                "id": f"{turn}-{i}",
                "type": "agentMessage",
                "phase": "commentary" if not sparse or i == 0 else "final_answer",
                "text": f"{turn}.{i}",
            }
            for i in range(256)
        ]
        turns.append({"id": str(turn), "items": items})
    if overlap:
        turns[1]["items"][0]["id"] = "old"
        turns[-1]["items"][-1]["id"] = "0-0"
    value = {"id": 1, "result": {"thread": {"id": ROOT, "turns": turns}}}
    for view in (expected, stage):
        view.observe_protocol_input({"id": 1, "method": "thread/read"})
        view.observe_protocol_output(value)
    stage.bind_root_thread(ROOT)
    assert stage.snapshot().items == expected.snapshot().items
    assert list(stage._events) == list(expected._events)
    assert list(stage._item_identities.items()) == list(expected._item_identities.items())


def test_native_fallback_allows_explicit_return_to_live_view(panel, monkeypatch):
    entered, release = pause_history(monkeypatch)
    monkeypatch.setattr(runtime, "_PENDING_FRAMES", 1)
    try:
        start_read(panel)
        assert entered.wait(1)
        for _ in range(2):
            panel.observe_native_output(message_delta("discarded"), source_bytes=50)
        assert panel.snapshot().surface == PresentationSurface.NATIVE
        panel.select_policy("light")
        painted = Event()
        panel.subscribe(lambda: painted.set() if any(i.text == "fresh live" for i in panel.snapshot().items) else None)
        panel.observe_native_output(message_completed("fresh live"), source_bytes=100)
        release.set()
        assert painted.wait(1)
        assert [i.text for i in panel.snapshot().items] == ["fresh live"]
    finally:
        release.set()
