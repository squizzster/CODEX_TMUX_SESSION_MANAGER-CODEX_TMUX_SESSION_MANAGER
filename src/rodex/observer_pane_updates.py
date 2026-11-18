"""Serialize pane I/O while retaining only the latest display state and outstanding retirement."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from threading import Condition, Thread


@dataclass(frozen=True, slots=True)
class ObserverPaneUpdate:
    generation: int
    retire: bool = False
    retry_close: bool = False
    ensure_open: bool = False
    snapshot: dict[str, object] | None = None

    def followed_by(self, newer: ObserverPaneUpdate) -> ObserverPaneUpdate:
        if newer.retire or newer.generation != self.generation:
            # A queued retirement must survive a source change before it runs.
            return replace(newer, retire=self.retire or newer.retire)
        return ObserverPaneUpdate(
            self.generation,
            retire=self.retire,
            retry_close=self.retry_close or newer.retry_close,
            ensure_open=self.ensure_open or newer.ensure_open,
            snapshot=newer.snapshot if newer.snapshot is not None else self.snapshot,
        )


class ObserverPaneUpdates:
    def __init__(self, apply: Callable[[ObserverPaneUpdate], None]) -> None:
        self._apply = apply
        self._condition = Condition()
        self._pending: ObserverPaneUpdate | None = None
        self._closed = False
        self._thread: Thread | None = None

    def submit(self, update: ObserverPaneUpdate) -> None:
        with self._condition:
            if self._closed:
                return
            self._pending = update if self._pending is None else self._pending.followed_by(update)
            if self._thread is None:
                self._thread = Thread(target=self._run, name="rodex-observer-pane-updates", daemon=True)
                self._thread.start()
            self._condition.notify()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._pending = None
            self._condition.notify()
            thread = self._thread
        if thread is not None:
            thread.join()

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._pending is not None)
                if self._closed:
                    return
                update, self._pending = self._pending, None
            assert update is not None
            self._apply(update)
