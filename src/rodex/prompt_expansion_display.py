"""Bounded, transient display of forwarded primary input; never another submission."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from threading import Lock
from typing import Any

from .app_server_contract import CODEX_APP_SERVER
from .protocol_input_text import is_user_input_submission, user_input_text_items

PROMPT_EXPANSION_MAX_CHARACTERS = 8192
PROMPT_EXPANSION_VISIBLE_SECONDS = 15.0
_MAX_PENDING = 128


@dataclass(frozen=True, slots=True)
class PromptExpansion:
    """Bounded before/after text from one successfully forwarded submission."""

    original_text: str
    forwarded_text: str
    native_echoed: bool = False


def _text_digest(parts: object) -> bytes | None:
    """Compare ordered text parts without retaining message or attachment bodies."""
    if not isinstance(parts, (list, tuple)):
        return None
    digest = hashlib.sha256()
    found = False
    for part in parts:
        if not isinstance(part, dict):
            return None
        if part.get("type") != "text":
            continue
        text = part.get("text")
        if not isinstance(text, str):
            return None
        encoded = text.encode()
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        found = True
    return digest.digest() if found else None


def _identifier(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 1024


@dataclass(frozen=True, slots=True)
class _Echo:
    method: str
    thread: str
    client: str | None
    digest: bytes
    turn: str | None = None
    queued: str | None = None


class PromptExpansionDisplay:
    """Latest-only handoff. Producers never render, write terminal data, or await it."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._source: object | None = None
        self._expansion: PromptExpansion | None = None
        self._expires_at: float | None = None
        self._wake: Callable[[], None] | None = None
        self._requests: OrderedDict[int | str, _Echo] = OrderedDict()
        self._accepted: OrderedDict[tuple[str, str], _Echo] = OrderedDict()
        self._preview: _Echo | None = None
        self._echoed = False

    def bind_source(self, source: object) -> None:
        with self._lock:
            self._source = source
            self._reset_echoes()
            self._expansion = self._expires_at = None
            wake = self._wake
        self._notify(wake)

    def release_source(self, source: object) -> None:
        with self._lock:
            if self._source is not source:
                return
            self._source = self._expansion = self._expires_at = None
            self._reset_echoes()
            wake = self._wake
        self._notify(wake)

    def _reset_echoes(self) -> None:
        self._requests.clear()
        self._accepted.clear()
        self._preview = None
        self._echoed = False

    def prepare_echo(self, source: object, original: str | bytes, forwarded: str | bytes, root: str | None) -> None:
        """Correlate the final rewrite before send. Only a server echo can publish it."""
        frame = json.loads(forwarded)
        if not _identifier(root) or not is_user_input_submission(frame):
            return
        params, key = frame["params"], frame.get("id")
        if params.get("threadId") != root or not (type(key) is int or _identifier(key)):
            return
        client = params.get("clientUserMessageId")
        queued = params.get("queuedSubmissionId")
        turn = params.get("expectedTurnId")
        if not _identifier(queued if frame["method"] == CODEX_APP_SERVER.thread_queue_update_method else client):
            return
        if frame["method"] == CODEX_APP_SERVER.turn_steer_method and not _identifier(turn):
            return
        if any(value is not None and not _identifier(value) for value in (client, queued, turn)):
            return
        digest = _text_digest(params["input"])
        if digest is None or digest == _text_digest(user_input_text_items(json.loads(original))):
            return
        with self._lock:
            if self._source is not source:
                return
            self._preview = _Echo(frame["method"], root, client, digest, turn, queued)
            self._echoed = False
            self._requests[key] = self._preview
            self._requests.move_to_end(key)
            if len(self._requests) > _MAX_PENDING:
                self._requests.popitem(last=False)

    def _accept_reply(self, event: dict[str, Any]) -> None:
        key = event.get("id")
        if type(key) not in (int, str) or (request := self._requests.pop(key, None)) is None:
            return
        result = event.get("result")
        if "error" in event or not isinstance(result, dict):
            return
        client = request.client
        queued = result.get("queuedSubmission")
        if request.method in (CODEX_APP_SERVER.thread_queue_add_method, CODEX_APP_SERVER.thread_queue_update_method):
            if not isinstance(queued, dict) or not _identifier(queued.get("id")):
                return
            client = queued.get("clientUserMessageId")
            if request.queued is not None and request.queued != queued.get("id"):
                return
            if request.client is not None and request.client != client:
                return
            turn_id = None
        else:
            turn = result.get("turn")
            turn_id = (
                result.get("turnId")
                if request.method == CODEX_APP_SERVER.turn_steer_method
                else (turn.get("id") if isinstance(turn, dict) else None)
            )
            if not _identifier(turn_id) or request.turn not in (None, turn_id):
                return
        if not _identifier(client):
            return
        accepted = replace(request, client=client, turn=turn_id)
        if self._preview is request:
            self._preview = accepted
        self._accepted[request.thread, client] = accepted
        self._accepted.move_to_end((request.thread, client))
        if len(self._accepted) > _MAX_PENDING:
            self._accepted.popitem(last=False)

    def native_message(
        self,
        source: object,
        message: str | bytes,
        event: dict[str, Any] | None,
        root: str | None,
    ) -> str | bytes:
        """Show a confirmed rewrite to Codex without altering the event tap or model input."""
        if not event or not root:
            return message
        if "method" not in event:
            with self._lock:
                if self._source is source:
                    self._accept_reply(event)
            return message
        params = event.get("params")
        if event["method"] != "item/completed" or not isinstance(params, dict) or params.get("threadId") != root:
            return message
        item = params.get("item")
        if (
            not isinstance(item, dict)
            or item.get("type") != "userMessage"
            or not _identifier(item.get("clientId"))
            or not _identifier(item.get("id"))
        ):
            return message
        with self._lock:
            if self._source is not source:
                return message
            accepted = self._accepted.get((root, item["clientId"]))
        if accepted is None or not _identifier(params.get("turnId")) or accepted.turn not in (None, params["turnId"]):
            return message
        if accepted.digest != _text_digest(item.get("content")):
            return message
        # Native deduplication keeps the optimistic draft for the original clientId.
        # Give only this display copy a distinct correlation key. Preserve the
        # actual item ID, server content and every upstream dispatch identifier.
        echoed = item | {"clientId": "rodex-display-" + uuid.uuid4().hex}
        rendered = json.dumps(event | {"params": params | {"item": echoed}}, separators=(",", ":"))
        with self._lock:
            if self._source is not source or self._accepted.get((root, item["clientId"])) is not accepted:
                return message
            del self._accepted[root, item["clientId"]]
            if self._preview is accepted:
                self._echoed = True
                if self._expansion is not None:
                    self._expansion = replace(self._expansion, native_echoed=True)
            wake = self._wake
        self._notify(wake)
        return rendered.encode() if isinstance(message, bytes) else rendered

    def observe_forwarded(self, source: object, original: str | bytes | None, forwarded: str | bytes | None) -> None:
        """Compare actual wire text after send; do not invoke transformation again."""
        if original == forwarded or not isinstance(forwarded, (str, bytes)):
            return
        try:
            frame = json.loads(forwarded)
            if not is_user_input_submission(frame):
                return
            before = user_input_text_items(json.loads(original)) if isinstance(original, (str, bytes)) else ()
        except (ValueError, UnicodeDecodeError):
            return
        after = user_input_text_items(frame)
        before_texts = tuple(item["text"] for item in before)
        after_texts = tuple(item["text"] for item in after)
        if before_texts == after_texts:
            # Native startup can immediately submit an unchanged helper-thread
            # prompt. It must not erase the visible user expansion before attach.
            return
        original_text = _bounded_text(before_texts, 512)
        expansion = PromptExpansion(
            original_text,
            _bounded_text(after_texts, PROMPT_EXPANSION_MAX_CHARACTERS - len(original_text)),
        )
        with self._lock:
            if self._source is not source:
                return
            self._expansion = replace(
                expansion,
                native_echoed=self._echoed and self._preview is not None and self._preview.digest == _text_digest(after),
            )
            self._expires_at = time.monotonic() + PROMPT_EXPANSION_VISIBLE_SECONDS
            wake = self._wake
        self._notify(wake)

    def snapshot(self, now: float) -> tuple[PromptExpansion | None, float | None]:
        with self._lock:
            if self._expires_at is not None and now >= self._expires_at:
                self._expansion = self._expires_at = None
            return self._expansion, self._expires_at

    def subscribe(self, wake: Callable[[], None]) -> Callable[[], None]:
        """Bind the current gateway's nonblocking wake; preserve startup publications."""
        with self._lock:
            self._wake = wake

        def unsubscribe() -> None:
            with self._lock:
                if self._wake is wake:
                    self._wake = None

        return unsubscribe

    @staticmethod
    def _notify(wake: Callable[[], None] | None) -> None:
        if wake is not None:
            with suppress(Exception):
                wake()


def _bounded_text(texts: tuple[str, ...], limit: int) -> str:
    """Slice before joining; even multipart input stays within the display budget."""
    parts = []
    remaining = limit
    for index, text in enumerate(texts):
        remaining -= bool(index)
        if remaining < 0:
            return "\n".join(parts)[: limit - 1] + "…"
        parts.append(text[:remaining])
        if len(text) > remaining:
            return "\n".join(parts)[: limit - 1] + "…"
        remaining -= len(text)
    return "\n".join(parts)
