"""Keep ordered history restoration off the managed terminal's native forwarding path."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from threading import Event, Thread

from .presentation_policy import (
    PresentationHistory,
    SessionPresentationPipeline,
)
from .protocol_projection import ProtocolProjectionGuard

# Only frames waiting behind an active read use this budget. A single large native
# history response can still restore the view. The original tool and history bodies
# are borrowed from the decoded wire message and are never copied recursively.
_PENDING_FRAMES = 512
_PENDING_SOURCE_BYTES = 8 * 1024 * 1024


class RuntimePresentationPipeline(SessionPresentationPipeline):
    def __init__(self, guard: ProtocolProjectionGuard) -> None:
        super().__init__()
        self._guard = guard
        self._pending: deque[tuple[PresentationHistory | Mapping[str, object], int]] = deque()
        self._pending_bytes = 0
        self._worker: Thread | None = None
        self._cancel = Event()
        self._recover_policy: str | None = None
        self._closed = False

    def observe_native_output(self, event: Mapping[str, object] | None, *, source_bytes: int) -> None:
        if event is None:
            return
        with self._lock:
            if self._closed:
                return
            job: PresentationHistory | Mapping[str, object]
            if isinstance(event.get("method"), str):
                if self._worker is None:
                    super().observe_protocol_output(event)
                    return
                job = event
            else:
                history = self._take_history(event)
                if history is None:
                    return
                if self._recover_policy is not None and history.thread_id != self._root_thread_id:
                    return
                job = history

            if self._worker is not None and (
                len(self._pending) >= _PENDING_FRAMES or self._pending_bytes + source_bytes > _PENDING_SOURCE_BYTES
            ):
                self._fall_back_to_native()
                if not isinstance(job, PresentationHistory) or job.thread_id != self._root_thread_id:
                    return
                # A fresh root snapshot can replace the cancelled backlog.
                source_bytes = 0
            if self._worker is None:
                # Reserve the first history as the active job even before the thread is scheduled.
                source_bytes = 0
            self._pending.append((job, source_bytes))
            self._pending_bytes += source_bytes
            if self._worker is None:
                self._worker = Thread(target=self._drain, name="rodex-presentation-history", daemon=True)
                try:
                    self._worker.start()
                except Exception:
                    self._worker = None
                    self._fall_back_to_native()
                    raise

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._pending or self._closed:
                    self._worker = None
                    return
                job, size = self._pending.popleft()
                self._pending_bytes -= size
                cancel = self._cancel
                if not isinstance(job, PresentationHistory) and not self._guard.observe(
                    "presentation-output", super().observe_protocol_output, job
                ):
                    self._fall_back_to_native()
            if isinstance(job, PresentationHistory) and not self._guard.observe(
                "presentation-history", self._restore, job, cancel
            ):
                with self._lock:
                    if not cancel.is_set():
                        self._fall_back_to_native()
            # Release the borrowed response outside the admission lock.
            del job

    def _restore(self, history: PresentationHistory, cancel: Event) -> None:
        with self._lock:
            if cancel.is_set():
                return
            stage = self._copy_for_history()
        stage._hydrate(history, cancel.is_set)
        with self._lock:
            if cancel.is_set():
                return
            before = self.snapshot()
            self._adopt_history(stage)
            if self._recover_policy is not None and history.thread_id == self._root_thread_id:
                self._selected_policy, self._recover_policy = self._recover_policy, None
            if self.snapshot() != before:
                self._advance_revision()

    def _cancel_pending(self) -> None:
        self._cancel.set()
        self._cancel = Event()
        self._pending.clear()
        self._pending_bytes = 0

    def _fall_back_to_native(self) -> None:
        self._cancel_pending()
        self._events.clear()
        self._item_identities.clear()
        self._item_texts.clear()
        if self._selected_policy != "dark":
            self._recover_policy = self._selected_policy
            super().select_policy("dark")

    def select_policy(self, policy_name: str) -> None:
        with self._lock:
            super().select_policy(policy_name)
            # An explicit selection can show live output again immediately and
            # takes precedence over automatic recovery on the next root read.
            self._recover_policy = None

    def reset_after_disconnect(self) -> None:
        with self._lock:
            if self._worker is not None:
                self._fall_back_to_native()
            super().reset_after_disconnect()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._cancel_pending()
            worker = self._worker
        if worker is not None:
            worker.join()
