"""Typed protocol-event presentation policies, independent of event processing.

The Codex TUI continues to receive and process its complete protocol stream. This
pipeline retains bounded semantic projections for Rodex-owned presentation surfaces,
where a configured policy may choose what the human sees without changing execution,
logging, lifecycle state, or protocol control flow.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import lru_cache
from threading import RLock
from typing import Final, Protocol, TypeAlias

from .agent_trace_privacy import CODEX_ENCRYPTED_VALUE_MARKER, contains_codex_encrypted_value
from .app_server_contract import CODEX_APP_SERVER
from .interaction_pipeline import (
    DeliveryStatus,
    InteractionOperation,
    InteractionRequest,
    InteractionResult,
    InteractionTarget,
    SessionInteractionPipeline,
)
from .reasoning_summaries import SUMMARY_DELTA, public_summary_text

PRESENTATION_POLICY_TARGET: Final = "presentation-policy"
PRESENTATION_EVENT_HISTORY_LIMIT: Final = 512
PRESENTATION_ITEM_TEXT_HISTORY_LIMIT: Final = 128
PRESENTATION_ITEM_IDENTITY_LIMIT: Final = 512
PRESENTATION_ITEM_SELECTOR_HISTORY_LIMIT: Final = 8
PRESENTATION_TEXT_LIMIT_CHARS: Final = 64 * 1024
PRESENTATION_FIELD_LIMIT_CHARS: Final = 1024
PRESENTATION_HYDRATED_TURN_LIMIT: Final = 128
PRESENTATION_HYDRATED_ITEM_LIMIT: Final = 256
PRESENTATION_REQUEST_LIMIT: Final = 256

ProtocolRequestIdentity: TypeAlias = tuple[str, int | str]


class PresentationSurface(StrEnum):
    """Choose the native Codex screen or a Rodex-owned semantic projection."""

    NATIVE = "native"
    SEMANTIC = "semantic"


class PresentationEventKind(StrEnum):
    """Stable structural event families available to configured selectors."""

    ITEM = "item"
    ITEM_DELTA = "item_delta"
    LIFECYCLE = "lifecycle"
    CONTROL_REQUEST = "control_request"
    ERROR = "error"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class ProtocolPresentationEvent:
    """Bounded semantic identity from one App Server event, never rendered prose."""

    sequence: int
    method: str
    kind: PresentationEventKind
    thread_id: str | None = None
    turn_id: str | None = None
    item_id: str | None = None
    item_type: str | None = None
    phase: str | None = None
    status: str | None = None
    text: str | None = None
    summary_index: int | None = None


@dataclass(frozen=True, slots=True)
class PresentationEventSelector:
    """Declaratively match typed fields; omitted fields are wildcards."""

    methods: frozenset[str] | None = None
    kinds: frozenset[PresentationEventKind] | None = None
    item_types: frozenset[str] | None = None
    phases: frozenset[str] | None = None
    statuses: frozenset[str] | None = None

    def matches(self, event: ProtocolPresentationEvent) -> bool:
        return (
            (self.methods is None or event.method in self.methods)
            and (self.kinds is None or event.kind in self.kinds)
            and (self.item_types is None or event.item_type in self.item_types)
            and (self.phases is None or event.phase in self.phases)
            and (self.statuses is None or event.status in self.statuses)
        )


@dataclass(frozen=True, slots=True)
class PresentationPolicyConfig:
    """One named display policy selected by a configured input action."""

    name: str
    surface: PresentationSurface
    visible_events: tuple[PresentationEventSelector, ...] = ()
    heading: str = ""

    def __post_init__(self) -> None:
        if not self.name or any(character.isspace() for character in self.name):
            raise ValueError("presentation policy names must be non-empty single tokens")
        if self.surface == PresentationSurface.SEMANTIC and not self.visible_events:
            raise ValueError("a semantic presentation policy needs at least one event selector")
        if self.surface == PresentationSurface.SEMANTIC and not self.heading:
            raise ValueError("a semantic presentation policy needs a heading")

    def admits(self, event: ProtocolPresentationEvent) -> bool:
        return any(selector.matches(event) for selector in self.visible_events)


PRESENTATION_POLICIES: Final = (
    PresentationPolicyConfig("dark", PresentationSurface.NATIVE),
    PresentationPolicyConfig(
        "light",
        PresentationSurface.SEMANTIC,
        visible_events=(
            PresentationEventSelector(
                item_types=frozenset({"agentMessage"}),
                phases=frozenset({"commentary"}),
            ),
            PresentationEventSelector(
                methods=frozenset({SUMMARY_DELTA, "item/completed"}),
                item_types=frozenset({"reasoning"}),
            ),
        ),
        heading="RODEX LIGHT  commentary and reasoning summaries",
    ),
)


@dataclass(frozen=True, slots=True)
class PresentationItemText:
    """Latest bounded display text accumulated for one structurally typed item."""

    thread_id: str
    turn_id: str | None
    item_id: str
    item_type: str
    phase: str | None
    status: str | None
    text: str
    complete: bool


@dataclass(frozen=True, slots=True)
class PresentationSnapshot:
    revision: int
    policy_name: str
    surface: PresentationSurface
    heading: str
    events: tuple[ProtocolPresentationEvent, ...]
    items: tuple[PresentationItemText, ...]


class PresentationSnapshotSource(Protocol):
    """Expose the selected view's revision and wake only when that view changes."""

    @property
    def revision(self) -> int: ...

    def snapshot(self) -> PresentationSnapshot: ...

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]: ...


@dataclass(slots=True)
class _AccumulatedItemText:
    thread_id: str
    turn_id: str | None
    item_id: str
    item_type: str
    phase: str | None
    status: str | None
    text: str = ""
    complete: bool = False
    summary_index: int | None = None
    selector_events: deque[ProtocolPresentationEvent] = field(
        default_factory=lambda: deque(maxlen=PRESENTATION_ITEM_SELECTOR_HISTORY_LIMIT)
    )

    def snapshot(self) -> PresentationItemText:
        return PresentationItemText(
            self.thread_id,
            self.turn_id,
            self.item_id,
            self.item_type,
            self.phase,
            self.status,
            self.text,
            self.complete,
        )

    def admitted_by(self, policy: PresentationPolicyConfig) -> bool:
        return any(policy.admits(event) for event in self.selector_events)


@dataclass(frozen=True, slots=True)
class _HistoryRequest:
    method: str
    thread_id: str | None
    descending: bool
    continuation: bool


@dataclass(frozen=True, slots=True)
class _ItemIdentity:
    item_type: str
    phase: str | None
    turn_id: str | None
    streaming: bool


@dataclass(frozen=True, slots=True)
class PresentationHistory:
    thread_id: str
    turns: tuple[tuple[str | None, list[object]], ...]
    older_page: bool = False


class SessionPresentationPipeline:
    """Project every structured event once and derive one configured display view."""

    def __init__(
        self,
        policies: tuple[PresentationPolicyConfig, ...] = PRESENTATION_POLICIES,
        *,
        initial_policy: str = "dark",
    ) -> None:
        if not policies or len({policy.name for policy in policies}) != len(policies):
            raise ValueError("presentation policies must have unique names")
        self._policies = {policy.name: policy for policy in policies}
        if initial_policy not in self._policies:
            raise ValueError(f"unknown initial presentation policy: {initial_policy}")
        self._selected_policy = initial_policy
        self._root_thread_id: str | None = None
        self._sequence = 0
        self._view_revision = 0
        self._events: deque[ProtocolPresentationEvent] = deque(maxlen=PRESENTATION_EVENT_HISTORY_LIMIT)
        self._item_texts: OrderedDict[tuple[str, str], _AccumulatedItemText] = OrderedDict()
        self._item_identities: OrderedDict[tuple[str, str], _ItemIdentity] = OrderedDict()
        self._history_requests: OrderedDict[ProtocolRequestIdentity, _HistoryRequest] = OrderedDict()
        self._lock = RLock()
        self._change_listeners: set[Callable[[], None]] = set()

    @property
    def policy_names(self) -> frozenset[str]:
        return frozenset(self._policies)

    @property
    def revision(self) -> int:
        """Hidden history keeps accumulating without invalidating the selected view."""
        with self._lock:
            return self._view_revision

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register one non-blocking wake callback and return its exact unsubscriber."""
        if not callable(listener):
            raise TypeError("presentation change listener must be callable")
        with self._lock:
            self._change_listeners.add(listener)

        def unsubscribe() -> None:
            with self._lock:
                self._change_listeners.discard(listener)

        return unsubscribe

    def _advance_revision(self) -> None:
        """Invalidate the selected view; subscribers treat the wake as a hint."""
        self._view_revision += 1
        for listener in tuple(self._change_listeners):
            # Presentation state remains authoritative if a wake destination
            # concurrently closes or otherwise cannot accept the hint.
            with suppress(Exception):
                listener()

    def bind_root_thread(self, thread_id: str) -> None:
        """Scope semantic output to the exact main conversation, never a child thread."""
        if not isinstance(thread_id, str) or not thread_id:
            raise ValueError("presentation requires a root thread identity")
        with self._lock:
            if self._root_thread_id == thread_id:
                return
            self._root_thread_id = thread_id
            if self._policies[self._selected_policy].surface == PresentationSurface.SEMANTIC:
                self._advance_revision()

    def select_policy(self, policy_name: str) -> None:
        if policy_name not in self._policies:
            raise ValueError(f"unknown presentation policy: {policy_name}")
        with self._lock:
            if self._selected_policy == policy_name:
                return
            self._selected_policy = policy_name
            self._advance_revision()

    def observe_protocol_input(self, request: Mapping[str, object] | None) -> None:
        """Correlate bounded primary-TUI requests with their later responses."""
        if request is None:
            return
        method = request.get("method")
        request_key = _request_key(request.get("id"))
        if not isinstance(method, str) or request_key is None:
            return
        with self._lock:
            self._history_requests.pop(request_key, None)
            if method not in {
                CODEX_APP_SERVER.thread_read_method,
                "thread/resume",
                "thread/fork",
                CODEX_APP_SERVER.thread_items_list_method,
                CODEX_APP_SERVER.thread_turns_list_method,
            }:
                return
            params = request.get("params")
            params = params if isinstance(params, Mapping) else {}
            direction = params.get("sortDirection")
            if direction not in (None, "asc", "desc"):
                return
            descending = direction == "desc" or (
                direction is None and method == CODEX_APP_SERVER.thread_turns_list_method
            )
            self._history_requests[request_key] = _HistoryRequest(
                method, _bounded_optional_text(params.get("threadId")), descending, params.get("cursor") is not None
            )
            if len(self._history_requests) > PRESENTATION_REQUEST_LIMIT:
                self._history_requests.popitem(last=False)

    def observe_protocol_output(self, event: Mapping[str, object] | None) -> None:
        """Retain bounded structural meaning; never decide from rendered terminal words."""
        if event is None:
            return
        with self._lock:
            if not isinstance(event.get("method"), str):
                history = self._take_history(event)
                if history is not None and self._hydrate(history):
                    self._advance_revision()
                return
            projected = self._project_event(event)
            if projected is None:
                return
            if self._retain_event(projected):
                self._advance_revision()

    def reset_after_disconnect(self) -> None:
        """Discard connection-scoped partial text while retaining completed item text."""
        with self._lock:
            incomplete_keys = [key for key, item_text in self._item_texts.items() if not item_text.complete]
            visible_change = any(self._visible_item(self._item_texts[key]) is not None for key in incomplete_keys)
            for key in incomplete_keys:
                del self._item_texts[key]
            self._item_identities.clear()
            self._history_requests.clear()
            if visible_change:
                self._advance_revision()

    def snapshot(self) -> PresentationSnapshot:
        with self._lock:
            policy = self._policies[self._selected_policy]
            if policy.surface == PresentationSurface.NATIVE or self._root_thread_id is None:
                return PresentationSnapshot(self._view_revision, policy.name, policy.surface, policy.heading, (), ())
            root_thread_id = self._root_thread_id
            events = tuple(
                event
                for event in self._events
                if root_thread_id is not None and event.thread_id == root_thread_id and policy.admits(event)
            )
            items = tuple(
                item_text.snapshot()
                for item_text in self._item_texts.values()
                if item_text.text
                and root_thread_id is not None
                and item_text.thread_id == root_thread_id
                and item_text.admitted_by(policy)
            )
            return PresentationSnapshot(self._view_revision, policy.name, policy.surface, policy.heading, events, items)

    def _event_visible(self, event: ProtocolPresentationEvent) -> bool:
        policy = self._policies[self._selected_policy]
        return (
            policy.surface == PresentationSurface.SEMANTIC
            and self._root_thread_id is not None
            and event.thread_id == self._root_thread_id
            and policy.admits(event)
        )

    def _visible_item(self, item: _AccumulatedItemText | None) -> PresentationItemText | None:
        policy = self._policies[self._selected_policy]
        if (
            policy.surface == PresentationSurface.SEMANTIC
            and item is not None
            and item.text
            and self._root_thread_id is not None
            and item.thread_id == self._root_thread_id
            and item.admitted_by(policy)
        ):
            return item.snapshot()
        return None

    def _retain_event(self, event: ProtocolPresentationEvent) -> bool:
        """Retain all history, checking only the changed/evicted entries for visibility."""
        visible_change = self._event_visible(event)
        if len(self._events) == PRESENTATION_EVENT_HISTORY_LIMIT:
            visible_change |= self._event_visible(self._events[0])
        self._events.append(event)
        self._remember_item_identity(event)
        return self._accumulate_item_text(event) or visible_change

    def _project_event(self, event: Mapping[str, object]) -> ProtocolPresentationEvent | None:
        raw_method = event.get("method")
        if not isinstance(raw_method, str) or not raw_method:
            return None
        params = event.get("params")
        params = params if isinstance(params, Mapping) else {}
        item = params.get("item")
        item = item if isinstance(item, Mapping) else {}
        self._sequence += 1
        item_id = _bounded_optional_text(item.get("id")) or _bounded_optional_text(params.get("itemId"))
        item_type = _bounded_optional_text(item.get("type"))
        phase = _bounded_optional_text(item.get("phase"))
        item_key = _item_key(params, item_id)
        identity = self._item_identities.get(item_key) if item_key is not None else None
        if identity is not None:
            item_type = item_type or identity.item_type
            phase = phase or identity.phase
        turn_id = _bounded_optional_text(params.get("turnId"))
        summary_index = None
        if raw_method.startswith("item/reasoning/"):
            if (
                raw_method != SUMMARY_DELTA
                or identity is None
                or identity.item_type != "reasoning"
                or not identity.streaming
                or turn_id != identity.turn_id
                or item_type != "reasoning"
            ):
                return None
            summary_index = params.get("summaryIndex")
            if type(summary_index) is not int or summary_index < 0:
                return None
        elif item_type == "reasoning" and (
            raw_method not in {"item/started", "item/completed"} or item.get("type") != "reasoning"
        ):
            return None
        text = _event_text(raw_method, params, item)
        if summary_index is not None and item_key is not None and text:
            prior = self._item_texts.get(item_key)
            if prior is not None and prior.summary_index == summary_index:
                overlap = len(CODEX_ENCRYPTED_VALUE_MARKER) - 1
                if contains_codex_encrypted_value(prior.text[-overlap:] + text[:overlap]):
                    text = None
        return ProtocolPresentationEvent(
            sequence=self._sequence,
            method=raw_method,
            kind=_event_kind(raw_method, event),
            thread_id=_bounded_optional_text(params.get("threadId")),
            turn_id=turn_id,
            item_id=item_id,
            item_type=item_type,
            phase=phase,
            status=_event_status(params, item),
            text=text,
            summary_index=summary_index,
        )

    def _remember_item_identity(self, event: ProtocolPresentationEvent) -> None:
        if event.thread_id is None or event.item_id is None or event.item_type is None:
            return
        key = (event.thread_id, event.item_id)
        # Empty completions also close the stream, without consuming a text slot.
        streaming = event.method == "item/started" or (event.method == SUMMARY_DELTA and event.text is not None)
        self._item_identities[key] = _ItemIdentity(event.item_type, event.phase, event.turn_id, streaming)
        self._item_identities.move_to_end(key)
        if len(self._item_identities) > PRESENTATION_ITEM_IDENTITY_LIMIT:
            self._item_identities.popitem(last=False)

    def _take_history(self, response: Mapping[str, object]) -> PresentationHistory | None:
        request_key = _request_key(response.get("id"))
        request = None if request_key is None else self._history_requests.pop(request_key, None)
        result = response.get("result")
        if request is None or not isinstance(result, Mapping) or "error" in response:
            return
        older_page = request.descending and request.continuation
        if request.method in (CODEX_APP_SERVER.thread_items_list_method, CODEX_APP_SERVER.thread_turns_list_method):
            thread_id = request.thread_id
            data = result.get("data")
            if thread_id is None or not isinstance(data, list) or not data:
                return
            if request.method == CODEX_APP_SERVER.thread_items_list_method:
                # The paginated native TUI loads one newest-first page across turns.
                entries = (
                    reversed(data[:PRESENTATION_HYDRATED_ITEM_LIMIT])
                    if request.descending
                    else data[-PRESENTATION_HYDRATED_ITEM_LIMIT:]
                )
                by_turn: dict[str, list[object]] = {}
                for entry in entries:
                    if isinstance(entry, Mapping) and (turn_id := _bounded_optional_text(entry.get("turnId"))):
                        by_turn.setdefault(turn_id, []).append(entry.get("item"))
                if not by_turn:
                    return
                return PresentationHistory(
                    thread_id, tuple(by_turn.items())[-PRESENTATION_HYDRATED_TURN_LIMIT:], older_page
                )
            turns = data[:PRESENTATION_HYDRATED_TURN_LIMIT][::-1] if request.descending else data
        else:
            thread = result.get("thread")
            if not isinstance(thread, Mapping):
                return
            thread_id = _bounded_optional_text(thread.get("id"))
            if request.method != "thread/fork" and request.thread_id is not None and thread_id != request.thread_id:
                return
            turns = thread.get("turns")
        if thread_id is None or not isinstance(turns, list):
            return
        bounded_turns = tuple(
            (_bounded_optional_text(turn.get("id")), items[-PRESENTATION_HYDRATED_ITEM_LIMIT:])
            for turn in turns[-PRESENTATION_HYDRATED_TURN_LIMIT:]
            if isinstance(turn, Mapping) and isinstance(items := turn.get("items"), list)
        )
        return (
            PresentationHistory(thread_id, bounded_turns, older_page)
            if any(items for _, items in bounded_turns)
            else None
        )

    def _hydrate(self, history: PresentationHistory, cancelled: Callable[[], bool] = lambda: False) -> bool:
        # Older pages fill spare transcript space from the newest end. Never
        # evict a more recent message or finish a live stream with an old copy.
        prepend = history.older_page and bool(self._item_texts)
        if (
            not prepend
            and self._root_thread_id is None
            and sum(len(items) for _, items in history.turns) > 2 * PRESENTATION_EVENT_HISTORY_LIMIT
            and self._seed_history_tails(history, cancelled)
        ):
            return False
        changed = False
        for turn_id, items in reversed(history.turns) if prepend else history.turns:
            if cancelled():
                break
            for item in reversed(items) if prepend else items:
                if prepend and len(self._item_texts) >= PRESENTATION_ITEM_TEXT_HISTORY_LIMIT:
                    return changed
                if not isinstance(item, Mapping):
                    continue
                item_text = _event_text("item/completed", {}, item)
                if item_text is None:
                    continue
                item_id = _bounded_optional_text(item.get("id"))
                item_type = _bounded_optional_text(item.get("type"))
                if item_id is None or item_type is None:
                    continue
                key = (history.thread_id, item_id)
                if prepend and (key in self._item_texts or key in self._item_identities):
                    continue
                self._sequence += 1
                projected = ProtocolPresentationEvent(
                    sequence=self._sequence,
                    method="item/completed",
                    kind=PresentationEventKind.ITEM,
                    thread_id=history.thread_id,
                    turn_id=turn_id,
                    item_id=item_id,
                    item_type=item_type,
                    phase=_bounded_optional_text(item.get("phase")),
                    status=_event_status({}, item),
                    text=item_text,
                )
                if self._completed_item_text_already_matches(projected):
                    continue
                changed = self._retain_event(projected) or changed
                if prepend and key in self._item_texts:
                    self._item_texts.move_to_end(key, last=False)
        return changed

    def _seed_history_tails(self, history: PresentationHistory, cancelled: Callable[[], bool]) -> bool:
        """Skip transient entries in a staged read of distinct completed items.

        Duplicates or overlap with retained texts require the ordinary reducer's
        deduplication, insertion order and field inheritance. Check before mutating.
        """

        @lru_cache(maxsize=PRESENTATION_ITEM_TEXT_HISTORY_LIMIT)
        def admits(item_type: str, phase: str | None, status: str | None) -> bool:
            # Hydrated items share method and kind. These are the remaining selector fields.
            return self._admitted_by_any_semantic_policy(
                ProtocolPresentationEvent(
                    sequence=0,
                    method="item/completed",
                    kind=PresentationEventKind.ITEM,
                    item_type=item_type,
                    phase=phase,
                    status=status,
                )
            )

        seen = {item_id for thread, item_id in self._item_texts if thread == history.thread_id}
        retained = []
        admitted = 0
        count = 0
        tail = max(PRESENTATION_EVENT_HISTORY_LIMIT, PRESENTATION_ITEM_IDENTITY_LIMIT)
        for turn_id, items in reversed(history.turns):
            if cancelled():
                return True
            for item in reversed(items):
                if not isinstance(item, dict) and not isinstance(item, Mapping):
                    continue
                text = _event_text("item/completed", {}, item)
                if text is None:
                    continue
                item_id = _bounded_optional_text(item.get("id"))
                item_type = _bounded_optional_text(item.get("type"))
                if item_id is None or item_type is None:
                    continue
                if item_id in seen:
                    return False
                seen.add(item_id)
                count += 1
                if count > tail and admitted >= PRESENTATION_ITEM_TEXT_HISTORY_LIMIT:
                    continue
                phase = _bounded_optional_text(item.get("phase"))
                status = _bounded_optional_text(item.get("status"))
                include_text = (
                    admitted < PRESENTATION_ITEM_TEXT_HISTORY_LIMIT
                    and (item_type != "reasoning" or bool(text))
                    and admits(item_type, phase, status)
                )
                if include_text:
                    admitted += 1
                if count <= tail or include_text:
                    retained.append(
                        ProtocolPresentationEvent(
                            sequence=count,
                            method="item/completed",
                            kind=PresentationEventKind.ITEM,
                            thread_id=history.thread_id,
                            turn_id=turn_id,
                            item_id=item_id,
                            item_type=item_type,
                            phase=phase,
                            status=status,
                            text=text,
                        )
                    )
        self._sequence += count
        for event in reversed(retained):
            self._retain_event(replace(event, sequence=self._sequence - event.sequence + 1))
        return True

    def _copy_for_history(self) -> SessionPresentationPipeline:
        """Fork only bounded reducer state. Published events and strings are immutable."""
        stage = SessionPresentationPipeline(tuple(self._policies.values()), initial_policy=self._selected_policy)
        stage._sequence = self._sequence
        stage._events = self._events.copy()
        stage._item_identities = self._item_identities.copy()
        stage._item_texts = OrderedDict(
            (key, replace(item, selector_events=item.selector_events.copy())) for key, item in self._item_texts.items()
        )
        return stage

    def _adopt_history(self, stage: SessionPresentationPipeline) -> None:
        self._sequence = stage._sequence
        self._events = stage._events
        self._item_texts = stage._item_texts
        self._item_identities = stage._item_identities

    def _completed_item_text_already_matches(self, event: ProtocolPresentationEvent) -> bool:
        if event.thread_id is None or event.item_id is None:
            return False
        existing = self._item_texts.get((event.thread_id, event.item_id))
        return (
            existing is not None
            and existing.complete
            and (event.turn_id is None or existing.turn_id == event.turn_id)
            and existing.item_type == event.item_type
            and (event.phase is None or existing.phase == event.phase)
            and (event.status is None or existing.status == event.status)
            and existing.text == (event.text or "")
        )

    def _accumulate_item_text(self, event: ProtocolPresentationEvent) -> bool:
        if event.item_type is None or event.thread_id is None or event.item_id is None:
            return False
        key = (event.thread_id, event.item_id)
        item_text = self._item_texts.get(key)
        before = self._visible_item(item_text)
        visible_eviction = False
        admitted = self._admitted_by_any_semantic_policy(event)
        if item_text is None:
            if not admitted or (event.item_type == "reasoning" and not event.text):
                return False
            item_text = _AccumulatedItemText(
                event.thread_id,
                event.turn_id,
                event.item_id,
                event.item_type,
                event.phase,
                event.status,
            )
            self._item_texts[key] = item_text
            if len(self._item_texts) > PRESENTATION_ITEM_TEXT_HISTORY_LIMIT:
                _, evicted = self._item_texts.popitem(last=False)
                visible_eviction = self._visible_item(evicted) is not None
        elif event.phase is not None:
            item_text.phase = event.phase
        item_text.item_type = event.item_type
        if event.status is not None:
            item_text.status = event.status
        if event.turn_id is not None:
            item_text.turn_id = event.turn_id
        if event.method == SUMMARY_DELTA and event.text is None:
            # A blocked segment invalidates the partial text until a safe snapshot arrives.
            item_text.text = ""
        elif event.kind == PresentationEventKind.ITEM_DELTA and event.text:
            text = event.text
            if event.summary_index is not None:
                if item_text.complete:
                    return False
                if item_text.text and item_text.summary_index != event.summary_index:
                    text = "\n\n" + text
                item_text.summary_index = event.summary_index
            remaining = PRESENTATION_TEXT_LIMIT_CHARS - len(item_text.text)
            if remaining > 0:
                item_text.text += text[:remaining]
        elif event.method == "item/completed":
            if event.text is not None:
                item_text.text = event.text
            item_text.complete = True
        if admitted:
            item_text.selector_events.append(event)
        return visible_eviction or before != self._visible_item(item_text)

    def _admitted_by_any_semantic_policy(self, event: ProtocolPresentationEvent) -> bool:
        return any(
            policy.surface == PresentationSurface.SEMANTIC and policy.admits(event) for policy in self._policies.values()
        )


class PresentationPolicyInteractionAdapter:
    """Expose policy selection through the same typed interaction pipeline as menus."""

    def __init__(
        self,
        interactions: SessionInteractionPipeline,
        presentation: SessionPresentationPipeline,
        runtime_identity: str,
    ) -> None:
        self._interactions = interactions
        self._presentation = presentation
        self._target = InteractionTarget(
            PRESENTATION_POLICY_TARGET,
            runtime_identity,
            frozenset({InteractionOperation.SELECT_PRESENTATION_POLICY}),
            exists=lambda: True,
            deliver=self._deliver,
        )
        interactions.register(self._target)

    def _deliver(self, request: InteractionRequest) -> InteractionResult:
        if not isinstance(request.payload, str):
            return InteractionResult(DeliveryStatus.REJECTED, "presentation selection requires a policy name")
        try:
            self._presentation.select_policy(request.payload)
        except ValueError as error:
            return InteractionResult(DeliveryStatus.REJECTED, str(error))
        return InteractionResult(DeliveryStatus.COMPLETED, f"presentation policy selected: {request.payload}")

    def close(self) -> None:
        self._interactions.unregister(self._target)


def _item_key(params: Mapping[str, object], item_id: str | None) -> tuple[str, str] | None:
    thread_id = _bounded_optional_text(params.get("threadId"))
    return None if thread_id is None or item_id is None else (thread_id, item_id)


def _bounded_optional_text(value: object, limit: int = PRESENTATION_FIELD_LIMIT_CHARS) -> str | None:
    return value[:limit] if isinstance(value, str) and value else None


def _event_text(method: str, params: Mapping[str, object], item: Mapping[str, object]) -> str | None:
    if method == SUMMARY_DELTA:
        delta = params.get("delta")
        if not isinstance(delta, str) or contains_codex_encrypted_value(delta):
            return None
        return delta[:PRESENTATION_TEXT_LIMIT_CHARS]
    if item.get("type") == "reasoning":
        if method != "item/completed":
            return None
        return public_summary_text(item.get("summary"))[:PRESENTATION_TEXT_LIMIT_CHARS]
    value = params.get("delta") if _is_item_delta_method(method) else item.get("text")
    return value[:PRESENTATION_TEXT_LIMIT_CHARS] if isinstance(value, str) else None


def _event_status(params: Mapping[str, object], item: Mapping[str, object]) -> str | None:
    status = item.get("status")
    if isinstance(status, str):
        return _bounded_optional_text(status)
    nested_status = params.get("status")
    if isinstance(nested_status, Mapping):
        return _bounded_optional_text(nested_status.get("type"))
    turn = params.get("turn")
    return _bounded_optional_text(turn.get("status")) if isinstance(turn, Mapping) else None


def _event_kind(method: str, event: Mapping[str, object]) -> PresentationEventKind:
    if method == "error":
        return PresentationEventKind.ERROR
    if _is_item_delta_method(method):
        return PresentationEventKind.ITEM_DELTA
    if method in {"item/started", "item/completed"}:
        return PresentationEventKind.ITEM
    if method.startswith(("turn/", "thread/")):
        return PresentationEventKind.LIFECYCLE
    if "id" in event:
        return PresentationEventKind.CONTROL_REQUEST
    return PresentationEventKind.OTHER


def _is_item_delta_method(method: str) -> bool:
    return method.startswith("item/") and (method.endswith("/delta") or method.endswith("Delta"))


def _request_key(value: object) -> ProtocolRequestIdentity | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return "integer", value
    if isinstance(value, str):
        return "string", value
    return None
