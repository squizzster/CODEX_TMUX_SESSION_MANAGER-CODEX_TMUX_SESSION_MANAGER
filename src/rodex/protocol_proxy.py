"""Codex WebSocket proxy with Rodex-only TUI notices and derived signals."""

from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import stat
import subprocess
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Condition, Event, Lock, Thread
from typing import TYPE_CHECKING, Any, Final

from websockets.exceptions import ConnectionClosed, InvalidHandshake
from websockets.sync.client import unix_connect
from websockets.sync.server import ServerConnection, unix_serve

from .analytics_source_reader import AnalyticsSourceReadError, open_rollout_descriptor
from .app_server_contract import CODEX_APP_SERVER
from .context_threshold_steering import ContextThresholdSteeringController
from .interaction_pipeline import (
    DeliveryStatus,
    InteractionOperation,
    InteractionRejected,
    InteractionRequest,
    InteractionResult,
    InteractionTarget,
    SessionInteractionPipeline,
)
from .interaction_transport import SESSION_INTERACTION_CONNECTION_PATH, serve_session_interaction
from .pane_control import TmuxPaneController
from .primary_thread_binding import PrimaryThreadBinding
from .prompt_expansion_display import PromptExpansionDisplay
from .protocol_input_text import UserPromptHookError
from .protocol_projection import ProtocolProjectionFailure, ProtocolProjectionGuard
from .runtime_endpoint import ExclusiveUnixEndpoint
from .runtime_peer import RuntimePeerIdentity, require_unix_peer_process, runtime_peer_server_hooks
from .status_bar import (
    CONTEXT_COMPACTION_FRAME_INTERVAL_SECONDS,
    RODEX_CONTEXT_STATUS_OPTION,
    RODEX_TOOL_CALL_STATUS_OPTION,
    compacting_status_segment,
    context_status_segment,
)
from .tmux_session_capability import TmuxRuntimeCapability
from .tmux_status import TmuxStatusOption

if TYPE_CHECKING:
    from .agent_observer import AgentObserverCoordinator

TOOL_CALL_ITEM_TYPES: Final = frozenset(
    {
        "collabAgentToolCall",
        "commandExecution",
        "dynamicToolCall",
        "fileChange",
        "imageGeneration",
        "imageView",
        "mcpToolCall",
        "sleep",
        "webSearch",
    }
)

ToolCountCallback = Callable[[int], None]
NATIVE_CONNECTION_PATHS: Final = frozenset({"/", "/rpc"})
_WORKING_STATUS_EVENT_METHODS: Final = frozenset(
    {
        CODEX_APP_SERVER.thread_started_method,
        CODEX_APP_SERVER.thread_status_changed_method,
        CODEX_APP_SERVER.turn_started_method,
        CODEX_APP_SERVER.turn_completed_method,
    }
)
ProtocolEventCallback = Callable[[str | bytes, dict[str, Any] | None], None]
ContextStatusCallback = Callable[[str], None]
ContextPercentCallback = Callable[[str, float, str], None]
DisconnectCallback = Callable[[], None]
ROLLOUT_CONTEXT_POLL_INTERVAL_SECONDS: Final = 0.25
ROLLOUT_CONTEXT_MAX_IDLE_POLL_INTERVAL_SECONDS: Final = 2.0
CONTEXT_COMPACTION_WATCHDOG_SECONDS: Final = 5.0
_ROLLOUT_CONTEXT_TAIL_BYTES: Final = 8 * 1024 * 1024
_ROLLOUT_CONTEXT_LINE_BYTES: Final = 256 * 1024
_ROLLOUT_CONTEXT_BOUNDARY_BYTES: Final = 4 * 1024
_EVENT_STREAM_CLOSED: Final = object()
EVENT_STREAM_READY_METHOD: Final = "rodex/event-stream/ready"
CONTROL_CONNECTION_PATH: Final = "/rodex-control"
ANALYTICS_EVENT_STREAM_PATH: Final = "/rodex-analytics"
AGENT_OBSERVER_EVENT_STREAM_PATH: Final = "/rodex-agent-observer"
ANALYTICS_WAKE_EVENT_METHODS: Final = frozenset(
    {
        CODEX_APP_SERVER.thread_started_method,
        CODEX_APP_SERVER.turn_started_method,
        CODEX_APP_SERVER.turn_completed_method,
        "item/started",
        "item/completed",
        "thread/tokenUsage/updated",
    }
)
EVENT_STREAM_READY_MESSAGE: Final = json.dumps(
    {
        "method": EVENT_STREAM_READY_METHOD,
        "params": {"activeTurns": {}, "knownThreads": []},
    },
    separators=(",", ":"),
)


@dataclass(frozen=True, slots=True)
class _RolloutFollowCheckpoint:
    source_device: int
    source_inode: int
    source_size_bytes: int
    source_mtime_ns: int
    source_ctime_ns: int
    cursor_offset: int
    boundary_sha256: str


class RodexProtocolProxyError(RuntimeError):
    """The local Codex protocol proxy could not start or stop cleanly."""


class CodexProtocolEventTap:
    """Fan out primary TUI protocol events without blocking its live stream."""

    def __init__(self, event_socket_path: Path, *, peer_identity: RuntimePeerIdentity, queue_size: int = 1024) -> None:
        if queue_size < 1:
            raise ValueError("queue_size must be positive")
        self._event_socket_path = event_socket_path
        self._peer_identity = peer_identity
        self._endpoint = ExclusiveUnixEndpoint(event_socket_path)
        self._queue_size = queue_size
        self._subscribers: dict[queue.Queue[str | bytes | object], tuple[str, Any]] = {}
        self._subscribers_lock = Lock()
        self._closed = False
        self._source_epoch = 0
        self._source_available = False
        self._active_turns: dict[str, str] = {}
        self._known_threads: dict[str, dict[str, object]] = {}
        self._server: Any | None = None
        self._server_thread: Thread | None = None

    def start(self) -> None:
        """Bind the runtime-only event socket and accept event subscribers."""
        with self._subscribers_lock:
            if self._closed:
                raise RodexProtocolProxyError("Codex protocol event tap is closed")
            if self._server is not None:
                raise RodexProtocolProxyError("Codex protocol event tap is already running")
            try:
                server = unix_serve(
                    self._handle_subscriber,
                    sock=self._endpoint.open(),
                    compression=None,
                    max_size=None,
                    **runtime_peer_server_hooks(self._peer_identity),
                )
            except OSError as error:
                self._endpoint.close()
                raise RodexProtocolProxyError(f"could not bind Codex protocol event tap: {error}") from error
            server_thread = Thread(
                target=server.serve_forever,
                name="rodex-codex-protocol-event-tap",
                daemon=True,
            )
            self._server = server
            self._server_thread = server_thread
            server_thread.start()

    def activate_primary_source(self) -> int:
        """Admit subscriptions only after the proxy verifies its primary upstream."""
        with self._subscribers_lock:
            if self._closed or self._source_available:
                raise RodexProtocolProxyError("event tap cannot activate another primary source")
            self._source_epoch += 1
            self._source_available = True
            return self._source_epoch

    def publish(self, message: str | bytes, *, source_epoch: int) -> None:
        """Offer one event to every live subscriber without delaying the TUI."""
        self.publish_protocol_event(message, _json_object(message), source_epoch=source_epoch)

    def read_active_turn(self, thread_id: str, *, source_epoch: int) -> tuple[bool, str | None]:
        """Read current primary-source lifecycle evidence without admitting old epochs."""
        with self._subscribers_lock:
            if self._closed or not self._source_available or source_epoch != self._source_epoch:
                return False, None
            return True, self._active_turns.get(thread_id)

    def publish_protocol_event(
        self,
        message: str | bytes,
        event: dict[str, Any] | None,
        *,
        source_epoch: int,
    ) -> None:
        """Publish raw transport bytes using the proxy's single decoded value."""
        slow_subscribers = []
        is_analytics_event = event is not None and event.get("method") in ANALYTICS_WAKE_EVENT_METHODS
        with self._subscribers_lock:
            if self._closed or not self._source_available or source_epoch != self._source_epoch:
                return
            if event is not None:
                _update_active_turns(self._active_turns, event)
                _update_known_threads(self._known_threads, self._active_turns, event)
            # Registration, publication and source loss share one ordering point.
            # Never enqueue an old frame after invalidation drained its queue.
            for subscriber, (path, _connection) in self._subscribers.items():
                if path == AGENT_OBSERVER_EVENT_STREAM_PATH or (
                    path == ANALYTICS_EVENT_STREAM_PATH and not is_analytics_event
                ):
                    continue
                try:
                    subscriber.put_nowait(message)
                except queue.Full:
                    slow_subscribers.append(subscriber)
        for subscriber in slow_subscribers:
            self._disconnect_slow_subscriber(subscriber)

    def close(self) -> None:
        """Close subscribers, stop the event server, and remove its socket."""
        with self._subscribers_lock:
            self._closed = True
            self._source_available = False
            server = self._server
            server_thread = self._server_thread
            self._server = None
            self._server_thread = None
            subscribers = tuple(self._subscribers.items())
            self._subscribers.clear()
            self._active_turns.clear()
            self._known_threads.clear()
        for subscriber, (_path, connection) in subscribers:
            _close_subscriber_queue(subscriber)
            _interrupt_subscriber_connection(connection)
        if server is not None:
            server.shutdown(close_connections=True)
        if server_thread is not None:
            server_thread.join(timeout=5)
            if server_thread.is_alive():
                raise RodexProtocolProxyError("Codex protocol event tap did not stop")
        self._endpoint.close()

    def reset_after_disconnect(self, *, source_epoch: int | None = None) -> None:
        """Invalidate continuity, including blocked subscribers, before any projection reset."""
        with self._subscribers_lock:
            if source_epoch is not None and source_epoch != self._source_epoch:
                return
            self._source_available = False
            subscribers = tuple(self._subscribers.items())
            self._subscribers.clear()
            self._active_turns.clear()
            self._known_threads.clear()
        for subscriber, (_path, connection) in subscribers:
            _close_subscriber_queue(subscriber)
            _interrupt_subscriber_connection(connection)

    def _handle_subscriber(self, connection: Any) -> None:
        subscriber: queue.Queue[str | bytes | object] = queue.Queue(self._queue_size)
        path = _connection_path(connection)
        with self._subscribers_lock:
            if self._closed or not self._source_available:
                admitted = False
            else:
                admitted = True
                self._subscribers[subscriber] = (path, connection)
                ready_state = (
                    None
                    if path == AGENT_OBSERVER_EVENT_STREAM_PATH
                    else {
                        "activeTurns": dict(self._active_turns),
                        "knownThreads": list(self._known_threads.values()),
                    }
                )
        if not admitted:
            _interrupt_subscriber_connection(connection)
            return
        try:
            ready_message = (
                EVENT_STREAM_READY_MESSAGE
                if ready_state is None
                else json.dumps({"method": EVENT_STREAM_READY_METHOD, "params": ready_state}, separators=(",", ":"))
            )
            connection.send(ready_message)
            while True:
                try:
                    message = subscriber.get(timeout=0.25)
                except queue.Empty:
                    # The synchronous transport receives close frames on its own
                    # reader. Its public close_code is set even without a send.
                    if getattr(connection, "close_code", None) is not None:
                        return
                    continue
                if message is _EVENT_STREAM_CLOSED:
                    return
                connection.send(message)
        except (ConnectionClosed, OSError):
            return
        finally:
            with self._subscribers_lock:
                self._subscribers.pop(subscriber, None)
            _interrupt_subscriber_connection(connection)

    def _disconnect_slow_subscriber(self, subscriber: queue.Queue[str | bytes | object]) -> None:
        with self._subscribers_lock:
            registration = self._subscribers.pop(subscriber, None)
            if registration is None:
                return
        _close_subscriber_queue(subscriber)
        _path, connection = registration
        _interrupt_subscriber_connection(connection)


class ToolCallCounter:
    """Count unique Codex tool-call items when their lifecycle starts."""

    def __init__(self, on_count_changed: ToolCountCallback) -> None:
        self._on_count_changed = on_count_changed
        self._item_ids: set[str] = set()
        self._count = 0
        self._lock = Lock()

    @property
    def count(self) -> int:
        """Return the current runtime's tool-call count."""
        with self._lock:
            return self._count

    def observe_server_message(self, message: str | bytes) -> None:
        """Update the count from one app-server-to-TUI protocol message."""
        self.observe_protocol_event(_json_object(message))

    def observe_protocol_event(self, event: dict[str, Any] | None) -> None:
        """Update the count from an already decoded protocol event."""
        lifecycle = _tool_call_item_lifecycle(event)
        if lifecycle is None:
            return
        method, item_id = lifecycle
        with self._lock:
            if method == "item/completed":
                self._item_ids.discard(item_id)
                return
            if item_id in self._item_ids:
                return
            self._item_ids.add(item_id)
            self._count += 1
            count = self._count
        try:
            self._on_count_changed(count)
        except (OSError, subprocess.SubprocessError):
            # Status rendering must never interrupt the Codex protocol stream.
            return


class TmuxToolCallStatus:
    """Publish a proxy-derived tool count into one tmux session option."""

    def __init__(
        self,
        tmux_binary: str,
        capability: TmuxRuntimeCapability,
        tmux_pane_target: str,
        *,
        runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    ) -> None:
        self._option = TmuxStatusOption(
            tmux_binary,
            capability,
            tmux_pane_target,
            RODEX_TOOL_CALL_STATUS_OPTION,
            runner=runner,
        )

    def update(self, count: int) -> None:
        """Set the stable tmux user option consumed by the status format."""
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("tool-call count must be a non-negative integer")
        self._option.publish(str(count))


class TmuxContextStatus:
    """Publish proxy-derived context state into one tmux session option."""

    def __init__(
        self,
        tmux_binary: str,
        capability: TmuxRuntimeCapability,
        tmux_pane_target: str,
        *,
        runner: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
    ) -> None:
        self._option = TmuxStatusOption(
            tmux_binary,
            capability,
            tmux_pane_target,
            RODEX_CONTEXT_STATUS_OPTION,
            runner=runner,
        )

    def update(self, rendered_status: str) -> None:
        """Set the stable tmux user option consumed by the base status format."""
        if not isinstance(rendered_status, str) or not rendered_status:
            raise ValueError("rendered context status must be non-empty")
        self._option.publish(rendered_status)


class CodexWorkingStatusObserver:
    """Project exact main-thread activity into state transitions, never frames."""

    def __init__(self, on_working_changed: Callable[[bool], None]) -> None:
        self._on_working_changed = on_working_changed
        self._root_thread_id: str | None = None
        self._active_turn_id: str | None = None
        self._working = False
        self._closed = False
        self._lock = Lock()

    def bind_root_thread(self, thread_id: str) -> None:
        """Prefer the registered root; child starts cannot replace its identity."""
        if not isinstance(thread_id, str) or not thread_id:
            raise ValueError("working status requires a root thread identity")
        with self._lock:
            if self._closed or self._root_thread_id == thread_id:
                return
            self._active_turn_id = None
            self._set_working_locked(False)
            self._root_thread_id = thread_id

    def publish_current_state(self) -> None:
        """Reconcile a newly installed gateway in order with protocol transitions."""
        with self._lock:
            if not self._closed:
                self._publish_locked(self._working)

    def observe_protocol_event(self, event: dict[str, Any] | None) -> None:
        """Observe main-thread starts, terminal turns, and resumed thread state."""
        if event is None:
            return
        method = event.get("method")
        if not isinstance(method, str) or method not in _WORKING_STATUS_EVENT_METHODS:
            return
        params = event.get("params")
        if not isinstance(params, dict):
            return
        thread_id = (
            _started_thread_id(params) if method == CODEX_APP_SERVER.thread_started_method else _event_thread_id(params)
        )
        if thread_id is None:
            return
        with self._lock:
            if self._closed:
                return
            if method == CODEX_APP_SERVER.thread_started_method and self._root_thread_id is None:
                self._root_thread_id = thread_id
            if thread_id != self._root_thread_id:
                return
            if method in {CODEX_APP_SERVER.turn_started_method, CODEX_APP_SERVER.turn_completed_method}:
                turn = params.get("turn")
                turn_id = turn.get("id") if isinstance(turn, dict) else None
                if not isinstance(turn_id, str) or not turn_id:
                    return
                if method == CODEX_APP_SERVER.turn_started_method:
                    self._active_turn_id = turn_id
                    self._set_working_locked(True)
                elif self._active_turn_id is None or turn_id == self._active_turn_id:
                    self._active_turn_id = None
                    self._set_working_locked(False)
                return
            thread = params.get("thread")
            status = thread.get("status") if isinstance(thread, dict) else params.get("status")
            status_type = status.get("type") if isinstance(status, dict) else None
            if status_type == "active":
                self._set_working_locked(True)
            elif status_type in {"idle", "systemError", "notLoaded"}:
                self._active_turn_id = None
                self._set_working_locked(False)

    def reset_after_disconnect(self) -> None:
        """Clear activity while retaining the runtime's registered root identity."""
        with self._lock:
            if self._closed:
                return
            self._active_turn_id = None
            self._set_working_locked(False)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._active_turn_id = None
            self._set_working_locked(False)
            self._closed = True

    def _set_working_locked(self, working: bool) -> None:
        if self._working == working:
            return
        self._working = working
        self._publish_locked(working)

    def _publish_locked(self, working: bool) -> None:
        try:
            self._on_working_changed(working)
        except (OSError, subprocess.SubprocessError):
            # The original protocol output was already delivered to the TUI.
            return


class CodexContextStatusObserver:
    """Project live App Server usage and compaction events into tmux status."""

    def __init__(
        self,
        on_status_changed: ContextStatusCallback,
        *,
        on_context_percent: ContextPercentCallback = lambda _thread_id, _context_percent, _generation: None,
        animation_interval_seconds: float = CONTEXT_COMPACTION_FRAME_INTERVAL_SECONDS,
        compaction_watchdog_seconds: float = CONTEXT_COMPACTION_WATCHDOG_SECONDS,
        codex_sessions_root: Path | None = None,
        rollout_poll_interval_seconds: float = ROLLOUT_CONTEXT_POLL_INTERVAL_SECONDS,
        rollout_max_idle_poll_interval_seconds: float = (ROLLOUT_CONTEXT_MAX_IDLE_POLL_INTERVAL_SECONDS),
    ) -> None:
        if animation_interval_seconds <= 0 or not math.isfinite(animation_interval_seconds):
            raise ValueError("animation interval must be finite and positive")
        if compaction_watchdog_seconds <= 0 or not math.isfinite(compaction_watchdog_seconds):
            raise ValueError("compaction watchdog must be finite and positive")
        if rollout_poll_interval_seconds <= 0 or not math.isfinite(rollout_poll_interval_seconds):
            raise ValueError("rollout poll interval must be finite and positive")
        if rollout_max_idle_poll_interval_seconds < rollout_poll_interval_seconds or not math.isfinite(
            rollout_max_idle_poll_interval_seconds
        ):
            raise ValueError(
                "rollout maximum idle poll interval must be finite and no shorter than the rollout poll interval"
            )
        self._on_status_changed = on_status_changed
        self._on_context_percent = on_context_percent
        self._animation_interval_seconds = animation_interval_seconds
        self._compaction_watchdog_seconds = compaction_watchdog_seconds
        self._monotonic = time.monotonic
        self._codex_sessions_root = (
            None if codex_sessions_root is None else Path(codex_sessions_root).resolve(strict=False)
        )
        self._rollout_poll_interval_seconds = rollout_poll_interval_seconds
        self._rollout_max_idle_poll_interval_seconds = rollout_max_idle_poll_interval_seconds
        self._primary_thread_id: str | None = None
        self._connection_generation: str | None = None
        self._binding_revision = 0
        self._latest_context_status = context_status_segment(None)
        self._active_compaction_item_ids: set[str] = set()
        self._animation_generation = 0
        self._animation_stop: Event | None = None
        self._animation_threads: list[Thread] = []
        self._rollout_stop: Event | None = None
        self._rollout_thread: Thread | None = None
        self._rollout_wake_condition = Condition()
        self._rollout_wake_generation = 0
        self._next_rollout_wake_at = float("-inf")
        self._closed = False
        self._lock = Lock()

    def observe_server_message(self, message: str | bytes, *, connection_generation: str | None = None) -> None:
        """Consume one primary app-server-to-TUI protocol message."""
        self.observe_protocol_event(_json_object(message), connection_generation=connection_generation)

    def observe_protocol_event(self, payload: dict[str, Any] | None, *, connection_generation: str | None = None) -> None:
        """Consume the proxy's single decoded primary protocol event."""
        if payload is None:
            return
        method = payload.get("method")
        params = payload.get("params")
        if not isinstance(params, dict):
            return
        event_thread_id = (
            _started_thread_id(params) if method == CODEX_APP_SERVER.thread_started_method else _event_thread_id(params)
        )
        if event_thread_id is not None:
            self._wake_rollout_follower(event_thread_id, connection_generation)
        if method == CODEX_APP_SERVER.thread_started_method:
            thread_id = _started_thread_id(params)
            if thread_id is not None:
                with self._lock:
                    if self._closed or not self._accept_thread_locked(thread_id, connection_generation):
                        return
                    self._start_rollout_follower_locked(params)
            return
        if method == "thread/tokenUsage/updated":
            context_percent = _context_percent(params)
            thread_id = _event_thread_id(params)
            if context_percent is None or thread_id is None:
                return
            rendered_status = context_status_segment(context_percent)
            with self._lock:
                if self._closed or not self._accept_thread_locked(thread_id, connection_generation):
                    return
                self._latest_context_status = rendered_status
                if not self._active_compaction_item_ids:
                    self._publish_status_locked(rendered_status)
                revision = self._binding_revision
            self._publish_context_percent(thread_id, context_percent, connection_generation, revision)
            return
        if method == CODEX_APP_SERVER.turn_completed_method:
            thread_id = _event_thread_id(params)
            if thread_id is None:
                return
            with self._lock:
                if self._closed or not self._accept_thread_locked(thread_id, connection_generation):
                    return
                self._finish_compaction_locked()
            return
        if method not in {"item/started", "item/completed"}:
            return
        item = params.get("item")
        if not isinstance(item, dict) or item.get("type") != "contextCompaction":
            return
        item_id = item.get("id")
        thread_id = _event_thread_id(params)
        if not isinstance(item_id, str) or not item_id or thread_id is None:
            return
        if method == "item/started":
            with self._lock:
                if self._closed or not self._accept_thread_locked(thread_id, connection_generation):
                    return
                if item_id in self._active_compaction_item_ids:
                    return
                should_start_animation = not self._active_compaction_item_ids
                self._active_compaction_item_ids.add(item_id)
                if should_start_animation:
                    # The pre-compaction percentage no longer describes the live context.
                    self._latest_context_status = context_status_segment(None)
                    self._new_animation_thread_locked().start()
            return
        with self._lock:
            if self._closed or not self._accept_thread_locked(thread_id, connection_generation):
                return
            if item_id not in self._active_compaction_item_ids:
                return
            if len(self._active_compaction_item_ids) > 1:
                self._active_compaction_item_ids.remove(item_id)
                return
            self._finish_compaction_locked()

    def observe_rollout_context_percent(
        self,
        thread_id: str,
        context_percent: float,
        *,
        connection_generation: str | None = None,
    ) -> None:
        """Accept one authenticated primary-rollout context snapshot."""
        self._observe_rollout_context_percent(thread_id, context_percent, connection_generation=connection_generation)

    def _observe_rollout_context_percent(
        self,
        thread_id: str,
        context_percent: float,
        *,
        rollout_stop: Event | None = None,
        connection_generation: str | None = None,
    ) -> None:
        rendered_status = context_status_segment(context_percent)
        with self._lock:
            if (
                self._closed
                or (rollout_stop is not None and rollout_stop is not self._rollout_stop)
                or not self._accept_thread_locked(thread_id, connection_generation)
            ):
                return
            status_changed = self._latest_context_status != rendered_status
            self._latest_context_status = rendered_status
            if status_changed and not self._active_compaction_item_ids:
                self._publish_status_locked(rendered_status)
            revision = self._binding_revision
        self._publish_context_percent(thread_id, context_percent, connection_generation, revision)

    def close(self) -> None:
        """Stop any live animation without delaying protocol shutdown."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._active_compaction_item_ids.clear()
            self._animation_generation += 1
            if self._animation_stop is not None:
                self._animation_stop.set()
                self._animation_stop = None
            animation_threads = tuple(self._animation_threads)
            rollout_stop = self._rollout_stop
            rollout_thread = self._rollout_thread
            self._rollout_stop = None
            self._rollout_thread = None
            if rollout_stop is not None:
                rollout_stop.set()
        if rollout_stop is not None:
            self._signal_rollout_follower()
        for animation_thread in animation_threads:
            animation_thread.join(timeout=1)
        if rollout_thread is not None:
            rollout_thread.join(timeout=1)

    def reset_after_disconnect(self) -> None:
        """Revoke the disconnected source before any deferred projection can run."""
        self.bind_primary_thread(None, None)

    def bind_primary_thread(
        self, thread_id: str | None, connection_generation: str | None, *, thread: dict[str, Any] | None = None
    ) -> None:
        """Only the proxy's correlated lifecycle owner may supply this identity."""
        with self._lock:
            if self._closed:
                return
            if (thread_id, connection_generation) != (self._primary_thread_id, self._connection_generation):
                self._binding_revision += 1
                had_compaction = bool(self._active_compaction_item_ids)
                self._active_compaction_item_ids.clear()
                self._animation_generation += 1
                if self._animation_stop is not None:
                    self._animation_stop.set()
                    self._animation_stop = None
                if self._rollout_stop is not None:
                    self._rollout_stop.set()
                    self._signal_rollout_follower()
                self._rollout_stop = None
                self._rollout_thread = None
                self._next_rollout_wake_at = float("-inf")
                self._primary_thread_id = thread_id
                self._connection_generation = connection_generation
                unknown = context_status_segment(None)
                changed = had_compaction or self._latest_context_status != unknown
                self._latest_context_status = unknown
                if changed:
                    self._publish_status_locked(unknown)
            if (
                thread_id is not None
                and connection_generation is not None
                and thread is not None
                and thread.get("id") == thread_id
            ):
                self._start_rollout_follower_locked({"thread": thread})

    def _start_rollout_follower_locked(self, params: dict[str, Any]) -> None:
        thread_id = self._primary_thread_id
        generation = self._connection_generation
        if thread_id is None or generation is None or self._rollout_thread is not None:
            return
        rollout_path = _started_thread_rollout_path(
            params, thread_id=thread_id, codex_sessions_root=self._codex_sessions_root
        )
        if rollout_path is None:
            return
        stop = Event()
        self._rollout_stop = stop
        self._rollout_thread = Thread(
            target=self._follow_rollout_context,
            args=(thread_id, rollout_path, stop, generation),
            name="rodex-rollout-context-follower",
            daemon=True,
        )
        self._rollout_thread.start()

    def _accept_thread_locked(self, thread_id: str, connection_generation: str | None) -> bool:
        return (
            connection_generation is not None
            and self._connection_generation == connection_generation
            and self._primary_thread_id == thread_id
        )

    def _wake_rollout_follower(self, thread_id: str, connection_generation: str | None) -> None:
        with self._lock:
            if (
                self._closed
                or self._rollout_thread is None
                or not self._accept_thread_locked(thread_id, connection_generation)
            ):
                return
            now = self._monotonic()
            if now < self._next_rollout_wake_at:
                return
            self._next_rollout_wake_at = now + self._rollout_poll_interval_seconds
        self._signal_rollout_follower()

    def _signal_rollout_follower(self) -> None:
        with self._rollout_wake_condition:
            self._rollout_wake_generation += 1
            self._rollout_wake_condition.notify_all()

    def _rollout_wake_snapshot(self) -> int:
        with self._rollout_wake_condition:
            return self._rollout_wake_generation

    def _wait_for_rollout_activity(
        self,
        stop: Event,
        wake_generation: int,
        timeout_seconds: float,
    ) -> tuple[bool, int]:
        """Wait for shutdown, a primary protocol event, or the bounded poll."""
        with self._rollout_wake_condition:
            if not stop.is_set() and self._rollout_wake_generation == wake_generation:
                self._rollout_wake_condition.wait_for(
                    lambda: stop.is_set() or self._rollout_wake_generation != wake_generation,
                    timeout=timeout_seconds,
                )
            return stop.is_set(), self._rollout_wake_generation

    def _new_animation_thread_locked(self) -> Thread:
        self._animation_generation += 1
        generation = self._animation_generation
        stop = Event()
        self._animation_stop = stop
        self._animation_threads = [thread for thread in self._animation_threads if thread.is_alive()]
        animation_thread = Thread(
            target=self._animate_compaction,
            args=(generation, stop),
            name="rodex-context-compaction-animation",
            daemon=True,
        )
        self._animation_threads.append(animation_thread)
        return animation_thread

    def _animate_compaction(self, generation: int, stop: Event) -> None:
        frame_index = 0
        deadline = self._monotonic() + self._compaction_watchdog_seconds
        while not stop.is_set():
            with self._lock:
                if self._closed or generation != self._animation_generation:
                    return
                if self._monotonic() >= deadline:
                    self._finish_compaction_locked()
                    return
                self._publish_status_locked(compacting_status_segment(frame_index))
            frame_index += 1
            stop.wait(self._animation_interval_seconds)

    def _finish_compaction_locked(self) -> None:
        if not self._active_compaction_item_ids:
            return
        self._active_compaction_item_ids.clear()
        if self._animation_stop is not None:
            self._animation_stop.set()
            self._animation_stop = None
        self._animation_generation += 1
        self._publish_status_locked(self._latest_context_status)

    def _publish_status_locked(self, rendered_status: str) -> None:
        try:
            self._on_status_changed(rendered_status)
        except (OSError, subprocess.SubprocessError):
            # Status rendering must never interrupt the Codex protocol stream.
            return

    def _publish_context_percent(
        self, thread_id: str, context_percent: float, connection_generation: str | None, binding_revision: int
    ) -> None:
        with self._lock:
            if (
                self._closed
                or binding_revision != self._binding_revision
                or not self._accept_thread_locked(thread_id, connection_generation)
            ):
                return
            assert connection_generation is not None
            try:
                self._on_context_percent(thread_id, context_percent, connection_generation)
            except Exception:
                # Derived policy work cannot interrupt protocol or rollout forwarding.
                return

    def _follow_rollout_context(
        self,
        thread_id: str,
        rollout_path: Path,
        stop: Event,
        connection_generation: str,
    ) -> None:
        """Follow bounded JSONL additions without retaining arbitrary rollout bodies."""
        wake_generation = self._rollout_wake_snapshot()
        retry_interval_seconds = self._rollout_poll_interval_seconds
        while not stop.is_set():
            try:
                with _open_rollout_for_following(
                    rollout_path,
                    allowed_root=self._codex_sessions_root,
                ) as rollout:
                    retry_interval_seconds = self._rollout_poll_interval_seconds
                    idle_interval_seconds = self._rollout_poll_interval_seconds
                    initial_percent, initial_offset = _latest_rollout_context_from_open_file(rollout)
                    if initial_percent is not None:
                        self._observe_rollout_context_percent(
                            thread_id,
                            initial_percent,
                            rollout_stop=stop,
                            connection_generation=connection_generation,
                        )
                    rollout.seek(initial_offset)
                    checkpoint = _rollout_follow_checkpoint(rollout)
                    discarding_long_line = False
                    while not stop.is_set():
                        line_start = rollout.tell()
                        line = rollout.readline(_ROLLOUT_CONTEXT_LINE_BYTES + 1)
                        if not line:
                            if rollout.tell() != checkpoint.cursor_offset:
                                advanced_checkpoint = _advance_rollout_follow_checkpoint(
                                    rollout_path,
                                    rollout,
                                    checkpoint,
                                )
                                if advanced_checkpoint is None:
                                    break
                                checkpoint = advanced_checkpoint
                                idle_interval_seconds = self._rollout_poll_interval_seconds
                            previous_wake = wake_generation
                            stopped, wake_generation = self._wait_for_rollout_activity(
                                stop,
                                wake_generation,
                                idle_interval_seconds,
                            )
                            if stopped:
                                continue
                            if _rollout_path_requires_reopen(
                                rollout_path,
                                rollout,
                                checkpoint,
                            ):
                                break
                            if wake_generation != previous_wake:
                                # Catch a trailing append even when its native hint was coalesced.
                                idle_interval_seconds = self._rollout_poll_interval_seconds
                            else:
                                idle_interval_seconds = min(
                                    idle_interval_seconds * 2, self._rollout_max_idle_poll_interval_seconds
                                )
                            continue
                        idle_interval_seconds = self._rollout_poll_interval_seconds
                        if discarding_long_line:
                            if line.endswith(b"\n"):
                                discarding_long_line = False
                            continue
                        if line.endswith(b"\n"):
                            context_percent = _rollout_context_percent(line)
                            if context_percent is not None:
                                advanced_checkpoint = _advance_rollout_follow_checkpoint(
                                    rollout_path,
                                    rollout,
                                    checkpoint,
                                )
                                if advanced_checkpoint is None:
                                    break
                                checkpoint = advanced_checkpoint
                                self._observe_rollout_context_percent(
                                    thread_id,
                                    context_percent,
                                    rollout_stop=stop,
                                    connection_generation=connection_generation,
                                )
                            continue
                        if len(line) > _ROLLOUT_CONTEXT_LINE_BYTES:
                            discarding_long_line = True
                            continue
                        # The writer has not committed the newline yet. Re-read this
                        # bounded partial record after the next append.
                        rollout.seek(line_start)
                        advanced_checkpoint = _advance_rollout_follow_checkpoint(
                            rollout_path,
                            rollout,
                            checkpoint,
                        )
                        if advanced_checkpoint is None:
                            break
                        checkpoint = advanced_checkpoint
                        stopped, wake_generation = self._wait_for_rollout_activity(
                            stop,
                            wake_generation,
                            self._rollout_poll_interval_seconds,
                        )
                        if stopped:
                            continue
                        if _rollout_path_requires_reopen(
                            rollout_path,
                            rollout,
                            checkpoint,
                        ):
                            break
            except (AnalyticsSourceReadError, OSError):
                pass
            if not stop.is_set():
                stopped, wake_generation = self._wait_for_rollout_activity(
                    stop,
                    wake_generation,
                    retry_interval_seconds,
                )
                if not stopped:
                    retry_interval_seconds = min(
                        retry_interval_seconds * 2,
                        self._rollout_max_idle_poll_interval_seconds,
                    )


class CodexProtocolProxy:
    """Forward App Server traffic and accept isolated Rodex TUI notices."""

    def __init__(
        self,
        proxy_socket_path: Path,
        app_server_socket_path: Path,
        tool_call_counter: ToolCallCounter,
        on_primary_server_message: ProtocolEventCallback | None = None,
        on_primary_disconnect: DisconnectCallback | None = None,
        *,
        on_primary_client_message: ProtocolEventCallback | None = None,
        interaction_pipeline: SessionInteractionPipeline | None = None,
        peer_identity: RuntimePeerIdentity,
        app_server_process: Any,
        native_tui_process: Any,
        primary_pane: TmuxPaneController | None = None,
        model_message_sender: Callable[[InteractionRequest], InteractionResult] | None = None,
        event_tap: CodexProtocolEventTap | None = None,
        projection_guard: ProtocolProjectionGuard | None = None,
        prompt_expansion_display: PromptExpansionDisplay | None = None,
        context_observer: CodexContextStatusObserver | None = None,
        context_steering: ContextThresholdSteeringController | None = None,
        agent_observer: AgentObserverCoordinator | None = None,
    ) -> None:
        self._proxy_socket_path = proxy_socket_path
        self._app_server_socket_path = app_server_socket_path
        self._peer_identity = peer_identity
        self._app_server_process = app_server_process
        self._native_tui_process = native_tui_process
        self._endpoint = ExclusiveUnixEndpoint(proxy_socket_path)
        self._tool_call_counter = tool_call_counter
        self._on_primary_server_message = on_primary_server_message
        self._on_primary_client_message = on_primary_client_message
        self._on_primary_disconnect = on_primary_disconnect
        self._event_tap = event_tap
        self._prompt_expansion_display = prompt_expansion_display
        self._context_observer = context_observer
        self._context_steering = context_steering
        self._primary_agent_observer = agent_observer
        self._primary_observer_generation: str | None = None
        self._projection_guard = projection_guard if projection_guard is not None else ProtocolProjectionGuard()
        self._primary_source_epoch: int | None = None
        self.interactions = interaction_pipeline if interaction_pipeline is not None else SessionInteractionPipeline()
        self._runtime_identity = f"{peer_identity.runtime_id}:{peer_identity.tmux_server_id}"
        self._primary_pane = primary_pane
        self._model_message_sender = model_message_sender
        self._primary_lifecycle_lock = Lock()
        self._connection_lock = Lock()
        self._primary_send_lock = Lock()
        self._primary_connection_claimed = False
        self._primary_tui_connection: Any | None = None
        self._primary_thread_binding = PrimaryThreadBinding()
        self._primary_binding: str | None = None
        self._primary_context_identity: tuple[str | None, str | None] = (None, None)
        self._primary_context_generation: str | None = None
        self._primary_connection_released = Event()
        self._primary_connection_released.set()
        self._server: Any | None = None
        self._server_thread: Thread | None = None
        self.interactions.register(
            InteractionTarget(
                "main",
                self._runtime_identity,
                frozenset(
                    {
                        InteractionOperation.MESSAGE,
                        InteractionOperation.STEER,
                        InteractionOperation.LOCATE,
                        InteractionOperation.FOCUS,
                        InteractionOperation.RESIZE,
                    }
                ),
                self._primary_available,
                self._deliver_main_interaction,
                model_thread_id=self._primary_model_thread_id,
                binding_identity=lambda: self._primary_binding,
            )
        )

    def start(self) -> None:
        """Bind the proxy socket and begin accepting WebSocket connections."""
        if self._server is not None:
            raise RodexProtocolProxyError("Codex protocol proxy is already running")
        try:
            self._server = unix_serve(
                self._handle_connection,
                sock=self._endpoint.open(),
                compression=None,
                max_size=None,
                **runtime_peer_server_hooks(
                    self._peer_identity,
                    native_paths=NATIVE_CONNECTION_PATHS,
                    native_owner=self._native_tui_process,
                    allowed_paths=NATIVE_CONNECTION_PATHS
                    | {CONTROL_CONNECTION_PATH, SESSION_INTERACTION_CONNECTION_PATH},
                ),
            )
        except OSError as error:
            self._endpoint.close()
            raise RodexProtocolProxyError(f"could not bind Codex protocol proxy: {error}") from error
        self._server_thread = Thread(
            target=self._server.serve_forever,
            name="rodex-codex-protocol-proxy",
            daemon=True,
        )
        self._server_thread.start()

    def close(self) -> None:
        """Stop accepting connections and remove the proxy socket."""
        server = self._server
        server_thread = self._server_thread
        self._server = None
        self._server_thread = None
        if server is not None:
            server.shutdown(close_connections=True)
        if server_thread is not None:
            server_thread.join(timeout=5)
            if server_thread.is_alive():
                raise RodexProtocolProxyError("Codex protocol proxy did not stop")
        self._endpoint.close()

    def __enter__(self) -> CodexProtocolProxy:
        self.start()
        return self

    def __exit__(self, *_error: object) -> None:
        self.close()

    def wait_for_primary_connection_release(self, timeout_seconds: float) -> None:
        """Wait until the event-producing client transport has fully disconnected."""
        if timeout_seconds <= 0:
            raise ValueError("timeout must be positive")
        if not self._primary_connection_released.wait(timeout_seconds):
            raise RodexProtocolProxyError("primary Codex protocol connection did not close before retry")

    @property
    def projection_failures(self) -> tuple[ProtocolProjectionFailure, ...]:
        """Inspect auxiliary degradation without retaining conversation or error bodies."""
        return self._projection_guard.failures

    def _handle_connection(self, tui_connection: Any) -> None:
        path = _connection_path(tui_connection)
        if path == SESSION_INTERACTION_CONNECTION_PATH:
            serve_session_interaction(tui_connection, self.interactions, primary_thread_id=self.primary_thread_id)
            return
        if path not in NATIVE_CONNECTION_PATHS and path != CONTROL_CONNECTION_PATH:
            tui_connection.close(code=1008, reason="Unknown Rodex route")
            return
        is_primary_connection = path in NATIVE_CONNECTION_PATHS and self._claim_primary_connection(tui_connection)
        try:
            with unix_connect(
                str(self._app_server_socket_path),
                uri="ws://localhost/rpc",
                compression=None,
                open_timeout=5,
                close_timeout=1,
                max_size=None,
            ) as app_server_connection:
                require_unix_peer_process(app_server_connection, self._app_server_process)
                source_epoch = self._activate_primary_source(tui_connection) if is_primary_connection else None
                observer_generation = self._primary_observer_generation if is_primary_connection else None
                connection_live = Event()
                connection_live.set()
                connection_id = uuid.uuid4().hex

                def deliver_input(request: InteractionRequest) -> InteractionResult:
                    message = request.payload
                    assert isinstance(message, (str, bytes))
                    if is_primary_connection:
                        event = _json_object(message)
                        # Retain only accepted input, before upstream can reply.
                        self._observe_primary_input(event, tui_connection)
                        if self._on_primary_client_message is not None:
                            self._projection_guard.observe(
                                "primary-input", self._on_primary_client_message, message, event
                            )
                    app_server_connection.send(request.payload)
                    return InteractionResult(DeliveryStatus.DELIVERED)

                def deliver_output(request: InteractionRequest) -> InteractionResult:
                    message = request.payload
                    assert isinstance(message, (str, bytes))
                    if is_primary_connection:
                        event = _json_object(message)
                        # Establish identity before the TUI can act on its reply or
                        # observers schedule model input. This is not a projection.
                        context_generation = self._observe_primary_response(event, tui_connection)
                        native_message = message
                        if prompt_display is not None:
                            with suppress(Exception):
                                native_message = prompt_display.native_message(
                                    tui_connection, message, event, self.primary_thread_id()
                                )
                        if not self._send_primary_tui_message(native_message, expected_connection=tui_connection):
                            return InteractionResult(DeliveryStatus.FAILED, "primary connection is unavailable")
                        if self._event_tap is not None and source_epoch is not None:
                            try:
                                self._event_tap.publish_protocol_event(message, event, source_epoch=source_epoch)
                            except Exception:
                                # Forwarding already happened; incomplete observation
                                # must end continuity, never strand exact waiters.
                                self._event_tap.reset_after_disconnect(source_epoch=source_epoch)
                                raise
                        self._project_primary_context(event, tui_connection, connection_generation=context_generation)
                        self._projection_guard.observe(
                            "tool-count", self._tool_call_counter.observe_protocol_event, event
                        )
                        if self._on_primary_server_message is not None:
                            self._projection_guard.observe(
                                "primary-output", self._on_primary_server_message, message, event
                            )
                        self._project_primary_agent_observer(event, tui_connection, source_generation=observer_generation)
                    else:
                        tui_connection.send(message)
                    return InteractionResult(DeliveryStatus.DELIVERED)

                prompt_display = self._prompt_expansion_display if is_primary_connection else None
                input_target = InteractionTarget(
                    f"protocol:{connection_id}:input",
                    self._runtime_identity,
                    frozenset({InteractionOperation.PROTOCOL_INPUT}),
                    connection_live.is_set,
                    deliver_input,
                    observe_delivered=(
                        lambda original, forwarded: prompt_display.observe_forwarded(
                            tui_connection, original.payload, forwarded.payload
                        )
                    )
                    if prompt_display is not None
                    else None,
                    observe_prepared=(
                        lambda original, forwarded: prompt_display.prepare_echo(
                            tui_connection, original.payload, forwarded.payload, self.primary_thread_id()
                        )
                    )
                    if prompt_display is not None
                    else None,
                )
                output_target = InteractionTarget(
                    f"protocol:{connection_id}:output",
                    self._runtime_identity,
                    frozenset({InteractionOperation.PROTOCOL_OUTPUT}),
                    connection_live.is_set,
                    deliver_output,
                )
                self.interactions.register(input_target)
                self.interactions.register(output_target)

                def invalidate_primary_source() -> None:
                    if is_primary_connection:
                        self._invalidate_primary_binding(tui_connection)
                    if self._event_tap is not None and source_epoch is not None:
                        self._event_tap.reset_after_disconnect(source_epoch=source_epoch)

                tui_to_server = Thread(
                    target=_forward_messages,
                    args=(
                        tui_connection,
                        app_server_connection,
                        self.interactions,
                        input_target.name,
                        output_target.name,
                        invalidate_primary_source,
                    ),
                    name="rodex-codex-protocol-client-forwarder",
                    daemon=True,
                )
                tui_to_server.start()
                try:
                    for message in app_server_connection:
                        result = self.interactions.execute(
                            InteractionRequest(
                                output_target.name,
                                InteractionOperation.PROTOCOL_OUTPUT,
                                "app-server",
                                payload=message,
                            )
                        )
                        if not result.accepted:
                            tui_connection.close(code=1011, reason="Rodex rejected protocol output")
                            break
                except (ConnectionClosed, OSError):
                    pass
                finally:
                    connection_live.clear()
                    self.interactions.unregister(input_target)
                    self.interactions.unregister(output_target)
                    if is_primary_connection:
                        self._release_primary_connection(tui_connection)
                    tui_connection.close()
                    app_server_connection.close()
                    tui_to_server.join(timeout=2)
        except (ConnectionClosed, InvalidHandshake, OSError):
            tui_connection.close()
        finally:
            if is_primary_connection:
                self._release_primary_connection(tui_connection)

    def _primary_available(self) -> bool:
        with self._connection_lock:
            return self._primary_tui_connection is not None

    def validate_primary_model_binding(self, request: InteractionRequest) -> None:
        """Recheck the selected connection/thread at the exact model RPC boundary."""
        with self._connection_lock:
            if (
                self._primary_binding != request.expected_binding
                or self._primary_thread_binding.thread_id != request.expected_thread_id
            ):
                raise InteractionRejected("main conversation changed before model dispatch")

    def _deliver_main_interaction(self, request: InteractionRequest) -> InteractionResult:
        if request.operation == InteractionOperation.STEER:
            if self._model_message_sender is None:
                return InteractionResult(DeliveryStatus.REJECTED, "main model steering is unavailable")
            return self._model_message_sender(request)
        if request.operation == InteractionOperation.MESSAGE:
            if request.start_model_turn:
                if self._model_message_sender is None:
                    return InteractionResult(DeliveryStatus.REJECTED, "main model input is unavailable")
                return self._model_message_sender(request)
            assert request.text is not None
            delivered = self._send_primary_tui_message(
                self._warning_notification(request.text),
                expected_binding=request.expected_binding,
            )
            return InteractionResult(
                DeliveryStatus.DELIVERED if delivered else DeliveryStatus.FAILED,
                "native TUI transport acceptance; rendering unconfirmed",
            )
        if self._primary_pane is None:
            return InteractionResult(DeliveryStatus.REJECTED, "main pane control is unavailable")
        if request.operation == InteractionOperation.LOCATE:
            pane = self._primary_pane.locate()
            return InteractionResult(DeliveryStatus.COMPLETED if pane else DeliveryStatus.REJECTED, value=pane)
        if request.operation == InteractionOperation.FOCUS:
            completed = self._primary_pane.focus(self._primary_pane.known_pane_id)
        else:
            assert request.size_percent is not None
            completed = self._primary_pane.resize(self._primary_pane.known_pane_id, request.size_percent)
        return InteractionResult(DeliveryStatus.COMPLETED if completed else DeliveryStatus.FAILED)

    def _warning_notification(self, message: str) -> str:
        with self._connection_lock:
            thread_id = self._primary_thread_binding.thread_id
        return json.dumps(
            {
                "method": CODEX_APP_SERVER.warning_method,
                "params": {"threadId": thread_id, "message": message},
            },
            separators=(",", ":"),
        )

    def _send_primary_tui_message(
        self,
        message: str | bytes,
        *,
        expected_connection: Any | None = None,
        expected_binding: str | None = None,
    ) -> bool:
        with self._primary_send_lock:
            with self._connection_lock:
                connection = self._primary_tui_connection
                if expected_binding is not None and self._primary_binding != expected_binding:
                    return False
                if expected_connection is not None and connection is not expected_connection:
                    return False
            if connection is None:
                return False
            try:
                connection.send(message)
            except (ConnectionClosed, OSError):
                return False
        return True

    def _primary_model_thread_id(self) -> str | None:
        return self.primary_thread_id() if self._model_message_sender is not None else None

    def primary_thread_id(self) -> str | None:
        """The confirmed non-ephemeral TUI conversation, independent of steering."""
        with self._connection_lock:
            return self._primary_thread_binding.thread_id

    def _observe_primary_input(self, event: dict[str, Any] | None, connection: Any) -> None:
        with self._connection_lock:
            if event is not None and self._primary_tui_connection is connection:
                self._primary_thread_binding.observe_request(event)
                self._sync_primary_context_locked()

    def _invalidate_primary_binding(self, connection: Any) -> None:
        """Input EOF revokes authority before deferred transport cleanup."""
        observer_generation = None
        with self._connection_lock:
            if self._primary_tui_connection is connection:
                self._primary_thread_binding.invalidate_after_disconnect()
                observer_generation = self._primary_observer_generation
                self._primary_observer_generation = None
                if self._event_tap is not None and self._primary_source_epoch is not None:
                    self._event_tap.reset_after_disconnect(source_epoch=self._primary_source_epoch)
                self._sync_primary_context_locked()
                if self._prompt_expansion_display is not None:
                    self._prompt_expansion_display.release_source(connection)
        self._reset_primary_agent_observer(observer_generation)

    def _observe_primary_response(self, event: dict[str, Any] | None, connection: Any) -> str | None:
        with self._connection_lock:
            if event is not None and self._primary_tui_connection is connection:
                self._primary_thread_binding.observe_response(event)
                self._sync_primary_context_locked()
                return self._primary_context_generation
        return None

    def _sync_primary_context_locked(self) -> None:
        thread_id = self._primary_thread_binding.thread_id
        identity = (self._primary_binding, thread_id)
        if identity != self._primary_context_identity:
            self._primary_context_identity = identity
            # A suspended/rebound selection on the same connection also revokes
            # callbacks. Thread UUID equality cannot preserve old authority.
            self._primary_context_generation = uuid.uuid4().hex if thread_id is not None else None
        generation = self._primary_context_generation
        if self._context_steering is not None:
            self._projection_guard.observe(
                "context-binding-steering", self._context_steering.bind_primary_thread, thread_id, generation
            )
        if self._context_observer is not None:
            self._projection_guard.observe(
                "context-binding-status",
                self._context_observer.bind_primary_thread,
                thread_id,
                generation,
                thread=self._primary_thread_binding.thread_metadata,
            )

    def _project_primary_context(
        self, event: dict[str, Any] | None, connection: Any, *, connection_generation: str | None
    ) -> None:
        # Keep source validation and projection in one authority interval. An old
        # output callback cannot enter a reconnected binding with the same UUID.
        with self._connection_lock:
            if (
                self._primary_tui_connection is not connection
                or self._primary_context_generation != connection_generation
            ):
                return
            for name, participant in (
                ("context-steering", self._context_steering),
                ("context-status", self._context_observer),
            ):
                if (
                    participant is not None
                    and not self._projection_guard.observe(
                        name,
                        participant.observe_protocol_event,
                        event,
                        connection_generation=connection_generation,
                    )
                    and self._context_steering is not None
                ):
                    self._projection_guard.observe(
                        "context-steering-reset", self._context_steering.reset_after_disconnect
                    )

    def _claim_primary_connection(self, tui_connection: Any) -> bool:
        with self._primary_lifecycle_lock, self._connection_lock:
            if self._primary_connection_claimed:
                return False
            self._primary_connection_claimed = True
            self._primary_tui_connection = tui_connection
            self._primary_thread_binding = PrimaryThreadBinding()
            self._primary_binding = uuid.uuid4().hex
            self._sync_primary_context_locked()
            self._primary_connection_released.clear()
            return True

    def _project_primary_agent_observer(
        self, event: dict[str, Any] | None, connection: Any, *, source_generation: str | None
    ) -> None:
        with self._connection_lock:
            observer = self._primary_agent_observer
            admitted = (
                observer is not None
                and self._primary_tui_connection is connection
                and source_generation is not None
                and source_generation == self._primary_observer_generation
            )
        if admitted:
            # The reducer's source check shares its mutation lock with reset.
            # Optional pane work must not hold mandatory connection authority.
            self._projection_guard.observe(
                "agent-observer",
                observer.observe_protocol_event,
                event,
                source_generation=source_generation,
            )

    def _reset_primary_agent_observer(self, source_generation: str | None) -> None:
        if self._primary_agent_observer is not None and source_generation is not None:
            self._projection_guard.observe(
                "agent-observer-reset", self._primary_agent_observer.reset_protocol_source, source_generation
            )

    def _activate_primary_source(self, tui_connection: Any) -> int | None:
        with self._primary_lifecycle_lock, self._connection_lock:
            if self._primary_tui_connection is not tui_connection:
                raise RodexProtocolProxyError("primary connection changed during upstream verification")
            if self._event_tap is not None:
                self._primary_source_epoch = self._event_tap.activate_primary_source()
            if self._prompt_expansion_display is not None:
                self._prompt_expansion_display.bind_source(tui_connection)
            self._primary_observer_generation = self._primary_binding
            if self._primary_agent_observer is not None:
                assert self._primary_binding is not None
                tap, epoch = self._event_tap, self._primary_source_epoch
                if not self._projection_guard.observe(
                    "agent-observer-binding",
                    self._primary_agent_observer.bind_protocol_source,
                    self._primary_binding,
                    active_turn_reader=lambda target: (
                        tap.read_active_turn(target, source_epoch=epoch)
                        if tap is not None and epoch is not None
                        else (False, None)
                    ),
                ):
                    self._primary_observer_generation = None
            return self._primary_source_epoch

    def _release_primary_connection(self, tui_connection: Any) -> None:
        with self._primary_lifecycle_lock:
            released = False
            source_epoch = None
            observer_generation = None
            with self._primary_send_lock, self._connection_lock:
                if self._primary_tui_connection is tui_connection:
                    source_epoch = self._primary_source_epoch
                    self._primary_source_epoch = None
                    self._primary_connection_claimed = False
                    self._primary_tui_connection = None
                    self._primary_thread_binding = PrimaryThreadBinding()
                    self._primary_binding = None
                    observer_generation = self._primary_observer_generation
                    self._primary_observer_generation = None
                    if source_epoch is not None and self._event_tap is not None:
                        self._event_tap.reset_after_disconnect(source_epoch=source_epoch)
                    self._sync_primary_context_locked()
                    if self._prompt_expansion_display is not None:
                        self._prompt_expansion_display.release_source(tui_connection)
                    released = True
            self._reset_primary_agent_observer(observer_generation)
            if released and self._on_primary_disconnect is not None:
                with suppress(Exception):
                    self._on_primary_disconnect()
            if released:
                self._primary_connection_released.set()


def _forward_messages(
    source: Any,
    destination: Any,
    pipeline: SessionInteractionPipeline,
    target: str,
    output_target: str,
    on_source_end: DisconnectCallback | None = None,
) -> None:
    try:
        for message in source:
            result = pipeline.execute(
                InteractionRequest(
                    target,
                    InteractionOperation.PROTOCOL_INPUT,
                    "codex-client",
                    payload=message,
                )
            )
            if not result.accepted:
                if isinstance(result.value, UserPromptHookError):
                    frame = _json_object(message)
                    request_id = frame.get("id") if frame is not None else None
                    if type(request_id) in {int, str}:
                        # This request was never admitted upstream. A correlated
                        # RPC error lets native/control clients retry after a fix.
                        # Display-only notification never starts a model turn.
                        notice_delivered = True
                        for error in result.value.errors or (result.value,):
                            delivered = False
                            with suppress(Exception):
                                delivered = error.notice.notify(
                                    lambda detail=str(error): (
                                        pipeline.send_message(
                                            target="main",
                                            text=f"Rodex prompt was not submitted: {detail}",
                                            source="user-prompt-hook",
                                            start_model_turn=False,
                                        ).accepted
                                    )
                                )
                            notice_delivered = notice_delivered and delivered
                        response = pipeline.execute(
                            InteractionRequest(
                                output_target,
                                InteractionOperation.PROTOCOL_OUTPUT,
                                "user-prompt-hook-rejection",
                                payload=json.dumps(
                                    {
                                        "id": request_id,
                                        "error": {
                                            "code": -32603,
                                            "message": "Rodex prompt not submitted; correct the hook configuration."
                                            if notice_delivered
                                            else result.detail,
                                        },
                                    }
                                ),
                            )
                        )
                        if response.accepted:
                            continue
                source.close(code=1011, reason="Rodex rejected protocol input")
                break
    except (ConnectionClosed, OSError):
        pass
    finally:
        try:
            # The output thread may be inside a projection. Loss of the input
            # transport already disproves continuity; don't wait for that thread.
            if on_source_end is not None:
                on_source_end()
        finally:
            destination.close()


def _connection_path(connection: ServerConnection) -> str | None:
    request = connection.request
    return None if request is None else request.path


def _close_subscriber_queue(
    subscriber: queue.Queue[str | bytes | object],
) -> None:
    while True:
        try:
            subscriber.get_nowait()
        except queue.Empty:
            break
    try:
        subscriber.put_nowait(_EVENT_STREAM_CLOSED)
    except queue.Full:
        return


def _interrupt_subscriber_connection(connection: Any) -> None:
    """Interrupt a blocked writer without waiting for a WebSocket close handshake."""
    try:
        connection.close_socket()
    except Exception:
        # Reclaiming one failed subscriber must never reach the primary stream.
        return


def _tool_call_item_lifecycle(
    payload: dict[str, Any] | None,
) -> tuple[str, str] | None:
    if payload is None or payload.get("method") not in {
        "item/started",
        "item/completed",
    }:
        return None
    method = payload["method"]
    params = payload.get("params")
    if not isinstance(params, dict):
        return None
    item = params.get("item")
    if not isinstance(item, dict):
        return None
    item_id = item.get("id")
    if not isinstance(item_id, str) or not item_id:
        return None
    if method == "item/started" and item.get("type") not in TOOL_CALL_ITEM_TYPES:
        return None
    return method, item_id


def _update_active_turns(active_turns: dict[str, str], payload: dict[str, Any]) -> None:
    """Track only the live turn identity needed for safe external steering."""
    method = payload.get("method")
    params = payload.get("params")
    if not isinstance(params, dict):
        return
    thread_id = params.get("threadId")
    if not isinstance(thread_id, str) or not thread_id:
        return
    if method == CODEX_APP_SERVER.turn_started_method:
        turn = params.get("turn")
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if isinstance(turn_id, str) and turn_id:
            active_turns[thread_id] = turn_id
        return
    if method == CODEX_APP_SERVER.turn_completed_method:
        turn = params.get("turn")
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if active_turns.get(thread_id) == turn_id:
            active_turns.pop(thread_id, None)
        return
    if method == CODEX_APP_SERVER.thread_status_changed_method:
        status = params.get("status")
        if isinstance(status, dict) and status.get("type") != "active":
            active_turns.pop(thread_id, None)


def _json_object(message: str | bytes) -> dict[str, Any] | None:
    if isinstance(message, bytes):
        try:
            message = message.decode("utf-8")
        except UnicodeDecodeError:
            return None
    try:
        payload = json.loads(message)
    except (json.JSONDecodeError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _started_thread_id(params: dict[str, Any]) -> str | None:
    thread = params.get("thread")
    if isinstance(thread, dict):
        thread_id = thread.get("id")
        if isinstance(thread_id, str) and thread_id:
            return thread_id
    return None


def _started_thread_rollout_path(
    params: dict[str, Any],
    *,
    thread_id: str,
    codex_sessions_root: Path | None,
) -> Path | None:
    """Accept only the exact primary rollout path beneath the configured Codex root."""
    if codex_sessions_root is None:
        return None
    thread = params.get("thread")
    path_value = thread.get("path") if isinstance(thread, dict) else None
    if not isinstance(path_value, str) or not path_value:
        return None
    candidate = Path(path_value)
    if not candidate.is_absolute() or not candidate.name.endswith(f"-{thread_id}.jsonl"):
        return None
    if candidate.is_symlink():
        return None
    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(codex_sessions_root):
        return None
    return resolved


def _update_known_threads(
    known_threads: dict[str, dict[str, object]],
    active_turns: dict[str, str],
    payload: dict[str, Any],
) -> None:
    method = payload.get("method")
    params = payload.get("params")
    if not isinstance(params, dict):
        return
    if method in {
        CODEX_APP_SERVER.turn_completed_method,
        CODEX_APP_SERVER.thread_status_changed_method,
    }:
        thread_id = _event_thread_id(params)
        if thread_id is not None and thread_id not in active_turns:
            known_threads.pop(thread_id, None)
        return
    if method == CODEX_APP_SERVER.turn_started_method:
        thread_id = _event_thread_id(params)
        if thread_id is not None:
            known_threads.setdefault(thread_id, {"id": thread_id})
        return
    if method != CODEX_APP_SERVER.thread_started_method:
        return
    thread = params.get("thread")
    if not isinstance(thread, dict):
        return
    thread_id = _started_thread_id(params)
    if thread_id is None:
        return
    remembered: dict[str, object] = {"id": thread_id}
    created_at = thread.get("createdAt")
    if isinstance(created_at, int) and not isinstance(created_at, bool):
        remembered["createdAt"] = created_at
    known_threads[thread_id] = remembered


def _event_thread_id(params: dict[str, Any]) -> str | None:
    thread_id = params.get("threadId")
    return thread_id if isinstance(thread_id, str) and thread_id else None


def _context_percent(params: dict[str, Any]) -> float | None:
    """Use the current analyzer's last-usage/context-window calculation."""
    token_usage = params.get("tokenUsage")
    if not isinstance(token_usage, dict):
        return None
    last_usage = token_usage.get("last")
    if not isinstance(last_usage, dict):
        return None
    total_tokens = _finite_number(last_usage.get("totalTokens"))
    context_window = _finite_number(token_usage.get("modelContextWindow"))
    if total_tokens is None or context_window is None:
        return None
    if total_tokens < 0 or context_window <= 0:
        return None
    return 100.0 * total_tokens / context_window


def _open_rollout_for_following(
    rollout_path: Path,
    *,
    allowed_root: Path | None,
) -> Any:
    """Open one owned regular rollout and bind its descriptor to the allowed root."""
    if allowed_root is None:
        raise AnalyticsSourceReadError("rollout following requires an allowed root")
    root = allowed_root.resolve(strict=True)
    descriptor = open_rollout_descriptor(rollout_path)
    try:
        descriptor_state = os.fstat(descriptor)
        path_state = os.stat(rollout_path, follow_symlinks=False)
        resolved_path = rollout_path.resolve(strict=True)
        if not resolved_path.is_relative_to(root):
            raise AnalyticsSourceReadError("rollout source escapes the configured sessions root")
        if not stat.S_ISREG(path_state.st_mode) or (
            descriptor_state.st_dev,
            descriptor_state.st_ino,
        ) != (path_state.st_dev, path_state.st_ino):
            raise AnalyticsSourceReadError("rollout source identity changed while it was opened")
        return os.fdopen(descriptor, "rb", closefd=True)
    except BaseException:
        os.close(descriptor)
        raise


def _latest_rollout_context_from_open_file(rollout: Any) -> tuple[float | None, int]:
    """Read a bounded complete-line baseline and retain a trailing partial offset."""
    rollout.seek(0, 2)
    end_offset = rollout.tell()
    start_offset = max(0, end_offset - _ROLLOUT_CONTEXT_TAIL_BYTES)
    rollout.seek(start_offset)
    tail = rollout.read(end_offset - start_offset)
    content_offset = start_offset
    if start_offset:
        first_newline = tail.find(b"\n")
        if first_newline < 0:
            return None, end_offset
        content_offset += first_newline + 1
        tail = tail[first_newline + 1 :]
    if tail.endswith(b"\n"):
        complete_content = tail
        follow_offset = end_offset
    else:
        final_newline = tail.rfind(b"\n")
        if final_newline < 0:
            complete_content = b""
            follow_offset = content_offset
        else:
            complete_content = tail[: final_newline + 1]
            follow_offset = content_offset + final_newline + 1
    for line in reversed(complete_content.splitlines()):
        if not line or len(line) > _ROLLOUT_CONTEXT_LINE_BYTES:
            continue
        context_percent = _rollout_context_percent(line)
        if context_percent is not None:
            return context_percent, follow_offset
    return None, follow_offset


def _rollout_follow_checkpoint(rollout: Any) -> _RolloutFollowCheckpoint:
    state = os.fstat(rollout.fileno())
    cursor_offset = rollout.tell()
    return _RolloutFollowCheckpoint(
        source_device=state.st_dev,
        source_inode=state.st_ino,
        source_size_bytes=state.st_size,
        source_mtime_ns=state.st_mtime_ns,
        source_ctime_ns=state.st_ctime_ns,
        cursor_offset=cursor_offset,
        boundary_sha256=_rollout_boundary_sha256(rollout.fileno(), cursor_offset),
    )


def _advance_rollout_follow_checkpoint(
    rollout_path: Path,
    rollout: Any,
    checkpoint: _RolloutFollowCheckpoint,
) -> _RolloutFollowCheckpoint | None:
    """Advance only after the preceding trusted boundary still validates."""
    if _rollout_path_requires_reopen(rollout_path, rollout, checkpoint):
        return None
    state = os.fstat(rollout.fileno())
    if rollout.tell() == checkpoint.cursor_offset and (
        state.st_size,
        state.st_mtime_ns,
        state.st_ctime_ns,
    ) == (
        checkpoint.source_size_bytes,
        checkpoint.source_mtime_ns,
        checkpoint.source_ctime_ns,
    ):
        return checkpoint
    advanced = _rollout_follow_checkpoint(rollout)
    if _rollout_path_requires_reopen(rollout_path, rollout, checkpoint):
        return None
    return advanced


def _rollout_boundary_sha256(descriptor: int, cursor_offset: int) -> str:
    """Fingerprint bounded head and cursor-boundary bytes without moving the cursor."""
    head_size = min(cursor_offset, _ROLLOUT_CONTEXT_BOUNDARY_BYTES)
    boundary_start = max(head_size, cursor_offset - _ROLLOUT_CONTEXT_BOUNDARY_BYTES)
    head = os.pread(descriptor, head_size, 0)
    boundary = os.pread(descriptor, cursor_offset - boundary_start, boundary_start)
    digest = hashlib.sha256()
    digest.update(head)
    digest.update(boundary_start.to_bytes(8, "big"))
    digest.update(boundary)
    return digest.hexdigest()


def _rollout_path_requires_reopen(
    rollout_path: Path,
    rollout: Any,
    checkpoint: _RolloutFollowCheckpoint,
) -> bool:
    """Reject replacement, truncation, rewrite, or truncate-regrow at a boundary."""
    try:
        descriptor_state = os.fstat(rollout.fileno())
        path_state = os.stat(rollout_path, follow_symlinks=False)
    except OSError:
        return True
    if (
        not stat.S_ISREG(path_state.st_mode)
        or (
            descriptor_state.st_dev,
            descriptor_state.st_ino,
        )
        != (
            checkpoint.source_device,
            checkpoint.source_inode,
        )
        or (path_state.st_dev, path_state.st_ino)
        != (
            checkpoint.source_device,
            checkpoint.source_inode,
        )
    ):
        return True
    if descriptor_state.st_size < checkpoint.cursor_offset or descriptor_state.st_size < checkpoint.source_size_bytes:
        return True
    metadata_changed = (
        descriptor_state.st_size,
        descriptor_state.st_mtime_ns,
        descriptor_state.st_ctime_ns,
    ) != (
        checkpoint.source_size_bytes,
        checkpoint.source_mtime_ns,
        checkpoint.source_ctime_ns,
    )
    if not metadata_changed:
        return False
    if _rollout_boundary_sha256(rollout.fileno(), checkpoint.cursor_offset) != checkpoint.boundary_sha256:
        return True
    return descriptor_state.st_size == checkpoint.source_size_bytes


def _rollout_context_percent(line: bytes) -> float | None:
    try:
        record = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(record, dict) or record.get("type") != "event_msg":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None
    info = payload.get("info")
    if not isinstance(info, dict):
        return None
    last_usage = info.get("last_token_usage")
    if not isinstance(last_usage, dict):
        return None
    total_tokens = _finite_number(last_usage.get("total_tokens"))
    context_window = _finite_number(info.get("model_context_window"))
    if total_tokens is None or context_window is None:
        return None
    if total_tokens < 0 or context_window <= 0:
        return None
    return 100.0 * total_tokens / context_window


def _finite_number(value: object) -> float | None:
    if not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None
