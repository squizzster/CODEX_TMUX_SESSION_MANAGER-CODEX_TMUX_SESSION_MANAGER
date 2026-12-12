from __future__ import annotations

import fcntl
import io
import json
import os
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Lock, Thread, current_thread
from types import SimpleNamespace
from typing import Any

import pytest

import rodex.cli as cli_module
import rodex.exact_turn_mutation as exact_turn_mutation_module
import rodex.managed_session_lifecycle as managed_lifecycle_module
import rodex.session_commands as session_commands_module
from codex_cli_contract import CODEX_CLI_0_151_0_COMMAND_TOKENS
from rodex.app_server_contract import RodexAppServerVersionError
from rodex.cli import RodexExecutableNotFoundError, RodexLaunchError, main, run
from rodex.control import (
    CodexDispatchMatch,
    CodexDispatchStatus,
    CodexThreadState,
    CodexTurnResult,
    LiveRodexControl,
    PromptDispatch,
    RodexControlError,
    RodexDispatchIndeterminateError,
    RodexWaitTimeoutError,
)
from rodex.daemon_client import RodexDaemonError
from rodex.live_runtime import find_relocated_live_runtime, rename_tmux_identity
from rodex.runtime import (
    CurrentTmuxPaneContext,
    LiveRodexRuntime,
    LiveTmuxSession,
    RodexAttachmentOutcome,
    RodexCodexSessionNotFoundError,
    RodexRuntimeError,
    TmuxScrollbackSnapshot,
    TmuxScrollbackState,
)
from rodex.session_tail import SessionTailRequest
from rodex.tmux_session_capability import TmuxSessionCapability
from rodex_registry import (
    RodexRegistryId,
    RodexRuntimeId,
    RodexRuntimeRegistrationRejectedError,
    RodexSessionError,
    RodexSessionId,
    RodexSessionsUserIdentity,
    assign_a_user_defined_cool_name,
    create_a_rodex_session,
    initialise_rodex_database,
    lookup_codex_session_id_from_a_rodex_sessions_id,
    lookup_rodex_registry_id,
    lookup_rodex_runtime_instance,
    lookup_rodex_runtime_registration,
    lookup_rodex_session_id_from_a_rodex_sessions_id,
    lookup_rodex_session_names,
    lookup_rodex_sessions_id_from_a_codex_session_id,
    lookup_rodex_sessions_id_from_a_cool_name,
    lookup_rodex_tmux_session,
    open_a_user_defined_cool_name_assignment,
    record_a_rodex_session_runtime_resume,
)
from rodex_sql import RodexSQLError

CODEX_SESSION_ID = uuid.UUID("01a00654-f2bc-7a30-834a-a5f886a65f82")
REPLACEMENT_CODEX_SESSION_ID = uuid.UUID(int=CODEX_SESSION_ID.int + 1)
RUNTIME_ID = RodexRuntimeId.parse("0c01ee2ead7240e1")


class StubLauncher:
    def __init__(self, tmp_path: Path) -> None:
        self.runtime = LiveRodexRuntime(
            tmux_server_socket_path=tmp_path / "tmux.sock",
            tmux_session_name="rodex-example",
            app_server_socket_path=tmp_path / "app.sock",
            app_server_log_path=tmp_path / "app.log",
            protocol_proxy_socket_path=tmp_path / "proxy.sock",
            protocol_event_socket_path=tmp_path / "events.sock",
            runtime_id=RUNTIME_ID,
        )
        self.started: list[tuple[Path, list[str]]] = []
        self.started_runtime_ids: list[RodexRuntimeId] = []
        self.analytics_identities: list[tuple[RodexSessionId | None, Path | None]] = []
        self.registry_identities: list[RodexRegistryId | None] = []
        self.renamed: list[tuple[LiveTmuxSession, str]] = []
        self.configured: list[LiveTmuxSession] = []
        self.reconciled: list[LiveTmuxSession] = []
        self.refreshed_hooks: list[LiveTmuxSession] = []
        self.attached: list[LiveTmuxSession] = []
        self.scrollback_captures: list[LiveTmuxSession] = []
        self.scrollback = tuple(f"line {number}" for number in range(1, 16))
        self.stopped: list[tuple[LiveTmuxSession, bool]] = []
        self.existing_checks: list[LiveTmuxSession] = []
        self.live = True
        self.observed_codex_session_id = CODEX_SESSION_ID
        self.persisted_codex_session_ids: set[uuid.UUID] = set()
        self.persistence_checks: list[uuid.UUID] = []
        self.start_error: RodexRuntimeError | None = None
        self.start_errors: list[RodexRuntimeError] = []
        self.control = LiveRodexControl(
            tmp_path / "proxy.sock",
            tmp_path / "events.sock",
            CODEX_SESSION_ID,
            runtime_id=RUNTIME_ID,
        )
        self.control_discoveries: list[LiveTmuxSession] = []
        self.confirmed: list[LiveTmuxSession] = []
        self.session_names: tuple[str, ...] = ()
        self.mouse_state = "off"
        self.mouse_targets: list[LiveTmuxSession] = []
        self.current_tmux_session = LiveTmuxSession(tmp_path / "tmux.sock", "automatic-beluga")
        self.current_tmux_session_id = "$0"
        self.attached_client_count = 1
        self.attachment_outcome = RodexAttachmentOutcome.EXITED
        self.tmp_path = tmp_path

    def codex_session_is_persisted(self, codex_session_id: uuid.UUID) -> bool:
        self.persistence_checks.append(codex_session_id)
        return codex_session_id in self.persisted_codex_session_ids

    def start(
        self,
        workspace: Path,
        arguments: list[str],
        *,
        runtime_id: RodexRuntimeId,
        rodex_session_id: RodexSessionId | None = None,
        rodex_registry_id: RodexRegistryId | None = None,
        rodex_database_path: Path | None = None,
    ) -> tuple[LiveRodexRuntime, uuid.UUID]:
        self.started.append((workspace, arguments))
        self.started_runtime_ids.append(runtime_id)
        self.runtime = replace(self.runtime, runtime_id=runtime_id)
        self.analytics_identities.append((rodex_session_id, rodex_database_path))
        self.registry_identities.append(rodex_registry_id)
        if self.start_errors:
            raise self.start_errors.pop(0)
        if self.start_error is not None:
            error = self.start_error
            self.start_error = None
            raise error
        return self.runtime, self.observed_codex_session_id

    def session_exists(self, runtime: LiveTmuxSession) -> bool:
        self.existing_checks.append(runtime)
        return self.live

    def rename(self, runtime: LiveTmuxSession, tmux_session_name: str) -> LiveTmuxSession:
        self.renamed.append((runtime, tmux_session_name))
        return replace(runtime, tmux_session_name=tmux_session_name)

    def initialise_session_ui(self, runtime: LiveTmuxSession) -> None:
        self.configured.append(runtime)

    def reconcile_session_ui(self, runtime: LiveTmuxSession) -> None:
        self.reconciled.append(runtime)

    def prepare_runtime_upgrade(self, _runtime: LiveTmuxSession) -> None:
        return None

    def refresh_shared_tmux_coordination(self, runtime: LiveTmuxSession) -> None:
        self.refreshed_hooks.append(runtime)

    def attach(self, runtime: LiveTmuxSession) -> RodexAttachmentOutcome:
        self.attached.append(runtime)
        return self.attachment_outcome

    def capture_scrollback(self, runtime: LiveTmuxSession) -> tuple[str, ...]:
        self.scrollback_captures.append(runtime)
        return self.scrollback

    def capture_scrollback_snapshot(self, runtime: LiveTmuxSession) -> TmuxScrollbackSnapshot:
        return TmuxScrollbackSnapshot(self.capture_scrollback(runtime), max(len(self.scrollback) - 2, 0))

    def capture_scrollback_state(self, runtime: LiveTmuxSession) -> TmuxScrollbackState:
        snapshot = self.capture_scrollback_snapshot(runtime)
        return TmuxScrollbackState(
            history_line_count=snapshot.history_line_count,
            history_tail_lines=snapshot.history_lines,
            visible_lines=snapshot.visible_lines,
            runtime_identity="stub-runtime",
        )

    def stop(self, runtime: LiveTmuxSession, *, check: bool = True) -> None:
        self.stopped.append((runtime, check))

    def discover_runtime_control(self, runtime: LiveTmuxSession) -> LiveRodexControl:
        self.control_discoveries.append(runtime)
        if (
            self.control.rodex_session_id is not None
            and self.control.rodex_registry_id is not None
            and self.control.registration_state is not None
            and (self.control.registration_state != "registered" or self.control.tmux_capability is not None)
        ):
            return self.control
        for database in self.tmp_path.rglob("*.sqlite3"):
            try:
                session_id = lookup_rodex_sessions_id_from_a_codex_session_id(self.control.codex_session_id, database)
                if session_id is None:
                    continue
                rodex_session_id = lookup_rodex_session_id_from_a_rodex_sessions_id(session_id, database)
            except (sqlite3.Error, ValueError):
                continue
            if rodex_session_id is not None:
                registry_id = lookup_rodex_registry_id(database)
                advertised_rodex_session_id = (
                    rodex_session_id if self.control.rodex_session_id is None else self.control.rodex_session_id
                )
                advertised_registry_id = (
                    registry_id if self.control.rodex_registry_id is None else self.control.rodex_registry_id
                )
                registration_state = (
                    "registered" if self.control.registration_state is None else self.control.registration_state
                )
                capability = (
                    TmuxSessionCapability(
                        runtime.tmux_server_socket_path,
                        "0123456789abcdef0123456789abcdef",
                        "$0",
                        "%0",
                        self.control.runtime_id,
                        advertised_rodex_session_id,
                        advertised_registry_id,
                        session_id,
                        self.control.codex_session_id,
                    )
                    if (registration_state == "registered" and self.control.runtime_id is not None)
                    else None
                )
                self.control = replace(
                    self.control,
                    rodex_session_id=advertised_rodex_session_id,
                    rodex_registry_id=advertised_registry_id,
                    registration_state=registration_state,
                    tmux_capability=capability,
                )
                return self.control
        return self.control

    def confirm_runtime_registration(
        self,
        runtime: LiveTmuxSession,
        _rodex_sessions_id: int,
        **_expected_identity: object,
    ) -> None:
        self.confirmed.append(runtime)
        if self.control.registration_state == "pending":
            self.control = replace(self.control, registration_state="registered")

    def list_session_names(self, _socket_path: Path) -> tuple[str, ...]:
        return self.session_names

    def discover_current_tmux_pane_context(self) -> CurrentTmuxPaneContext:
        return CurrentTmuxPaneContext(
            tmux_session=self.current_tmux_session,
            tmux_session_id=self.current_tmux_session_id,
            tmux_window_id="@0",
            tmux_pane_id="%4",
            attached_client_count=self.attached_client_count,
        )

    def set_mouse_mode(self, runtime: LiveTmuxSession, mode: str) -> str:
        self.mouse_targets.append(runtime)
        if mode == "toggle":
            self.mouse_state = "off" if self.mouse_state == "on" else "on"
        elif mode in {"on", "off"}:
            self.mouse_state = mode
        return self.mouse_state


class StubControlClient:
    def __init__(self) -> None:
        self.waited: list[LiveRodexControl] = []
        self.event_streams: list[LiveRodexControl] = []
        self.started: list[tuple[LiveRodexControl, str]] = []
        self.steered: list[tuple[LiveRodexControl, str, str]] = []
        self.started_dispatch_ids: list[str | None] = []
        self.steered_dispatch_ids: list[str | None] = []
        self.interrupted: list[tuple[LiveRodexControl, str]] = []
        self.exact_waited: list[tuple[LiveRodexControl, str, float | None]] = []
        self.start_error: RodexControlError | None = None
        self.wait_error: RodexControlError | None = None
        self.version_error: RodexAppServerVersionError | None = None
        self.dispatch_status_result = CodexDispatchStatus(
            dispatch_id="rodex:dispatch:test",
            observation="accepted",
            matches=(
                CodexDispatchMatch(
                    turn_id="turn-1",
                    turn_status="completed",
                    user_message_item_id="message-1",
                ),
            ),
        )
        self.state = CodexThreadState(
            thread_id=str(CODEX_SESSION_ID),
            session_id=str(CODEX_SESSION_ID),
            cwd="/workspace/project",
            status="idle",
            active_flags=(),
            active_turn_id=None,
            can_accept_direct_input=True,
        )
        self.turn_result = CodexTurnResult(
            turn_id="turn-1",
            status="completed",
            final_agent_message="done",
            final_agent_message_bytes=4,
            final_agent_message_truncated=False,
            structured_output=None,
            error=None,
            started_at=10,
            completed_at=12,
            duration_ms=2000,
            changed_paths=(),
            changed_paths_truncated=False,
        )

    def inspect(self, _control: LiveRodexControl) -> CodexThreadState:
        return self.state

    def inspect_live(self, _control: LiveRodexControl) -> CodexThreadState:
        return self.state

    def exact_control_version(self, _control: LiveRodexControl) -> str:
        if self.version_error is not None:
            raise self.version_error
        return "0.151.0"

    def wait_until_idle(self, control: LiveRodexControl, *, revalidate: Any) -> None:
        revalidate()
        self.waited.append(control)

    def _start_turn(
        self,
        control: LiveRodexControl,
        prompt: str,
        *,
        dispatch_id: str | None = None,
        revalidate: Any,
    ) -> PromptDispatch:
        revalidate()
        if self.start_error is not None:
            raise self.start_error
        self.started.append((control, prompt))
        self.started_dispatch_ids.append(dispatch_id)
        return PromptDispatch(
            "started",
            "turn-1",
            dispatch_id or "rodex:dispatch:test",
            str(CODEX_SESSION_ID),
            str(CODEX_SESSION_ID),
        )

    def _steer_turn(
        self,
        control: LiveRodexControl,
        turn_id: str,
        prompt: str,
        *,
        dispatch_id: str | None = None,
        revalidate: Any,
    ) -> PromptDispatch:
        revalidate()
        self.steered.append((control, turn_id, prompt))
        self.steered_dispatch_ids.append(dispatch_id)
        return PromptDispatch(
            "steered",
            turn_id,
            dispatch_id or "rodex:dispatch:test",
            str(CODEX_SESSION_ID),
            str(CODEX_SESSION_ID),
        )

    def dispatch_status(
        self,
        _control: LiveRodexControl,
        dispatch_id: str,
        *,
        revalidate: Any,
    ) -> tuple[CodexThreadState, CodexDispatchStatus]:
        revalidate()
        return self.state, replace(self.dispatch_status_result, dispatch_id=dispatch_id)

    def _interrupt_turn(self, control: LiveRodexControl, turn_id: str, *, revalidate: Any) -> CodexThreadState:
        revalidate()
        self.interrupted.append((control, turn_id))
        return replace(self.state, status="active", active_turn_id=turn_id)

    def result(
        self, _control: LiveRodexControl, _turn_id: str, *, revalidate: Any
    ) -> tuple[CodexThreadState, CodexTurnResult]:
        revalidate()
        return self.state, self.turn_result

    def wait_for_turn(
        self,
        control: LiveRodexControl,
        turn_id: str,
        *,
        timeout_seconds: float | None,
        revalidate: Any,
    ) -> tuple[CodexThreadState, CodexTurnResult]:
        revalidate()
        if self.wait_error is not None:
            raise self.wait_error
        self.exact_waited.append((control, turn_id, timeout_seconds))
        return self.state, self.turn_result

    def stream_events(
        self,
        control: LiveRodexControl,
        write_event: Any,
        *,
        revalidate: Any,
    ) -> None:
        revalidate()
        self.event_streams.append(control)
        for event in (
            '{"method":"thread/status/changed"}',
            '{"method":"turn/started"}',
            '{"method":"item/started"}',
        ):
            write_event(event)


class RecordingCodexDelegator:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.calls: list[tuple[str, list[str]]] = []

    def __call__(self, codex_binary: str, arguments: list[str]) -> int:
        self.calls.append((codex_binary, arguments))
        return self.returncode


def available_prerequisite(command: str) -> str:
    return f"/usr/bin/{command}"


def create_controlled_session(database: Path, tmp_path: Path, executing_user: RodexSessionsUserIdentity) -> None:
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="automatic-beluga",
    )


def create_exact_controlled_session(database: Path, tmp_path: Path, executing_user: RodexSessionsUserIdentity) -> None:
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="automatic-beluga",
        runtime_id=RUNTIME_ID,
    )


def test_help_prints_rodex_commands_without_codex_tmux_or_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = tmp_path / "rodex.sqlite3"
    delegator = RecordingCodexDelegator()
    monkeypatch.setattr(
        "rodex.cli.shutil.which",
        lambda command: pytest.fail(f"unexpected prerequisite lookup: {command}"),
    )

    assert run(["_help"], database_path=database, codex_delegator=delegator) == 0

    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.startswith("usage: rodex [CODEX_OPTIONS] [PROMPT]\n")
    assert "_help" in output.out
    assert "_create" in output.out
    assert "_running" in output.out
    assert "_context" in output.out
    assert "current interactive options" in output.out
    assert "Other Codex 0.151.0 subcommand forms" in output.out
    assert "'resume SESSION' uses the same selector pipeline" in output.out
    assert "canonical Codex UUID" in output.out
    assert delegator.calls == []
    assert not database.exists()


def test_help_rejects_arguments_without_checking_prerequisites(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "rodex.cli.shutil.which",
        lambda command: pytest.fail(f"unexpected prerequisite lookup: {command}"),
    )

    with pytest.raises(RodexLaunchError, match=r"^usage: rodex _help$"):
        run(["_help", "unexpected"], database_path=tmp_path / "rodex.sqlite3")


def test_version_reports_compatibility_without_codex_tmux_or_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr(
        "rodex.cli.shutil.which",
        lambda command: pytest.fail(f"unexpected prerequisite lookup: {command}"),
    )
    monkeypatch.delenv("RODEX_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)

    assert run(["_version"], database_path=database) == 0

    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.startswith("Rodex compatibility:\n  release: 0.17a\n")
    assert "  implementation: 0.17a+installation." in output.out
    assert "  daemon protocol: rodex-daemon-v5\n" in output.out
    assert f"  daemon socket: /tmp/rodex-{os.getuid()}/" in output.out
    assert ".sock\n" in output.out
    assert "  SQLite catalog: generation 22 (rodex-v22.sqlite3)\n" in output.out
    assert not database.exists()


def test_version_rejects_arguments_without_checking_prerequisites(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "rodex.cli.shutil.which",
        lambda command: pytest.fail(f"unexpected prerequisite lookup: {command}"),
    )

    with pytest.raises(RodexLaunchError, match=r"^usage: rodex _version$"):
        run(["_version", "unexpected"], database_path=tmp_path / "rodex.sqlite3")


@pytest.mark.parametrize("arguments", [["_context"], ["_context", "--json"]])
def test_context_reports_the_verified_current_rodex_session_as_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    launcher.attached_client_count = 2

    assert run(arguments, database_path=database, launcher=launcher) == 0  # type: ignore[arg-type]

    rodex_session_id = lookup_rodex_session_id_from_a_rodex_sessions_id(1, database)
    assert rodex_session_id is not None
    assert json.loads(capsys.readouterr().out) == {
        "managed_by": "rodex",
        "rodex_session_name": "automatic-beluga",
        "rodex_permanent_name": "automatic-beluga",
        "rodex_user_defined_name": None,
        "rodex_session_id": str(rodex_session_id),
        "rodex_registry_id": str(lookup_rodex_registry_id(database)),
        "rodex_database_path": str(database),
        "codex_session_id": str(CODEX_SESSION_ID),
        "tmux_server_socket_path": str(tmp_path / "tmux.sock"),
        "tmux_session_name": "automatic-beluga",
        "tmux_session_id": "$0",
        "tmux_window_id": "@0",
        "tmux_pane_id": "%4",
        "registration_state": "registered",
        "runtime_id": str(RUNTIME_ID),
        "runtime_identity_persisted": True,
        "attached_clients": 2,
        "shared": True,
    }
    assert launcher.control_discoveries == [
        launcher.current_tmux_session,
        launcher.current_tmux_session,
    ]


def test_context_rejects_a_different_registry_before_printing_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    rodex_session_id = lookup_rodex_session_id_from_a_rodex_sessions_id(1, database)
    assert rodex_session_id is not None
    launcher = StubLauncher(tmp_path)
    launcher.control = replace(
        launcher.control,
        rodex_session_id=rodex_session_id,
        rodex_registry_id=RodexRegistryId(lookup_rodex_registry_id(database).value ^ 1),
        registration_state="registered",
    )

    with pytest.raises(RodexLaunchError, match="different Rodex registry"):
        run(["_context"], database_path=database, launcher=launcher)  # type: ignore[arg-type]

    assert capsys.readouterr().out == ""


def test_context_distinguishes_permanent_and_user_defined_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    create_exact_controlled_session(database, tmp_path, executing_user)
    assign_a_user_defined_cool_name(
        "automatic-beluga",
        "work",
        database,
        user_identity=executing_user,
        renamed_tmux_session_name="work",
    )
    launcher = StubLauncher(tmp_path)
    launcher.current_tmux_session = replace(
        launcher.current_tmux_session,
        tmux_session_name="work",
    )

    assert run(["_context"], database_path=database, launcher=launcher) == 0  # type: ignore[arg-type]

    context = json.loads(capsys.readouterr().out)
    assert context["rodex_session_name"] == "work"
    assert context["rodex_permanent_name"] == "automatic-beluga"
    assert context["rodex_user_defined_name"] == "work"


def test_context_rejects_a_live_name_not_recorded_for_its_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    launcher.current_tmux_session = replace(
        launcher.current_tmux_session,
        tmux_session_name="externally-renamed",
    )

    with pytest.raises(RodexLaunchError, match="does not match its recorded"):
        run(["_context"], database_path=database, launcher=launcher)  # type: ignore[arg-type]


def test_context_rejects_a_registered_session_owned_by_another_posix_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    foreign_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    session = create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=foreign_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="automatic-beluga",
    )
    launcher = StubLauncher(tmp_path)
    launcher.control = replace(
        launcher.control,
        rodex_session_id=session.rodex_session_id,
        rodex_registry_id=lookup_rodex_registry_id(database),
        registration_state="registered",
    )

    with pytest.raises(RodexLaunchError, match="not owned by the current POSIX user"):
        run(["_context"], database_path=database, launcher=launcher)  # type: ignore[arg-type]


def test_context_rejects_unknown_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)

    with pytest.raises(RodexLaunchError, match=r"^usage: rodex _context \[--json\]$"):
        run(
            ["_context", "unexpected"],
            database_path=tmp_path / "rodex.sqlite3",
            launcher=StubLauncher(tmp_path),  # type: ignore[arg-type]
        )


def test_cli_does_not_resolve_away_an_explicit_database_symlink(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.sqlite3"
    create_a_rodex_session(target, codex_session_id=CODEX_SESSION_ID)
    linked = tmp_path / "linked.sqlite3"
    linked.symlink_to(target)

    with pytest.raises(RodexSQLError, match="not a regular file"):
        run(["_stats-status", "unused"], database_path=linked)


@pytest.mark.parametrize("prompt", ["Project: CODEX_TMUX_SESSION_MANAGER", "woof woof woof", "unmatched-name"])
def test_initial_prompt_starts_one_managed_session_without_codex_passthrough(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    launcher = StubLauncher(tmp_path)
    delegator = RecordingCodexDelegator()
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")

    assert (
        run(
            [prompt],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            codex_delegator=delegator,
        )
        == 0
    )

    assert launcher.started == [
        (Path.cwd(), [prompt]),
    ]
    assert launcher.attached == launcher.configured
    assert delegator.calls == []
    assert database.exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ["--model", "gpt-5.6-sol", "Project: CODEX_TMUX_SESSION_MANAGER"],
        ["-C", "/tmp/project", "inspect this project"],
        ["--image", "one.png", "two.png", "--", "inspect these images"],
        ["--", "exec"],
    ],
)
def test_native_interactive_options_reach_managed_codex_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
) -> None:
    launcher = StubLauncher(tmp_path)
    delegator = RecordingCodexDelegator()
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")

    assert (
        run(
            arguments,
            database_path=tmp_path / "rodex.sqlite3",
            launcher=launcher,  # type: ignore[arg-type]
            codex_delegator=delegator,
        )
        == 0
    )

    assert launcher.started == [(Path.cwd(), arguments)]
    assert launcher.attached == launcher.configured
    assert delegator.calls == []


@pytest.mark.evolutionary_regression
def test_pending_runtime_with_exact_durable_identity_is_recovered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    rodex_session_id = lookup_rodex_session_id_from_a_rodex_sessions_id(1, database)
    assert rodex_session_id is not None
    launcher = StubLauncher(tmp_path)
    launcher.control = replace(
        launcher.control,
        rodex_session_id=rodex_session_id,
        registration_state="pending",
    )

    assert run(["automatic-beluga"], database_path=database, launcher=launcher) == 0  # type: ignore[arg-type]

    assert launcher.confirmed == [
        LiveTmuxSession(
            tmp_path / "tmux.sock",
            "automatic-beluga",
            runtime_id=RUNTIME_ID,
        )
    ]
    assert launcher.attached
    persisted_runtime = lookup_rodex_runtime_instance(1, database)
    assert persisted_runtime is not None
    assert persisted_runtime.runtime_id == RUNTIME_ID


def test_named_attach_rejects_a_wrong_live_rodex_identity_without_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    launcher.control = replace(
        launcher.control,
        rodex_session_id=RodexSessionId(0xFFFFFFFFFFFFFFFF),
        registration_state="registered",
    )

    with pytest.raises(RodexLaunchError, match="unexpected Rodex identity"):
        run(["automatic-beluga"], database_path=database, launcher=launcher)  # type: ignore[arg-type]

    assert launcher.renamed == []
    assert launcher.configured == []
    assert launcher.attached == []
    assert launcher.stopped == []


def test_named_attach_rejects_a_runtime_from_another_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_controlled_session(database, tmp_path, executing_user)
    rodex_session_id = lookup_rodex_session_id_from_a_rodex_sessions_id(1, database)
    assert rodex_session_id is not None
    launcher = StubLauncher(tmp_path)
    launcher.control = replace(
        launcher.control,
        rodex_session_id=rodex_session_id,
        rodex_registry_id=RodexRegistryId(lookup_rodex_registry_id(database).value ^ 1),
        registration_state="registered",
    )

    with pytest.raises(RodexLaunchError, match="registry identity"):
        run(["automatic-beluga"], database_path=database, launcher=launcher)  # type: ignore[arg-type]

    assert launcher.attached == []


@pytest.mark.parametrize(
    ("missing_field", "expected_diagnostic"),
    [
        ("registration_state", "not durably registered"),
        ("rodex_session_id", "unexpected Rodex identity"),
        ("rodex_registry_id", "unexpected Rodex registry identity"),
    ],
)
def test_named_attach_fails_closed_when_a_runtime_identity_marker_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_field: str,
    expected_diagnostic: str,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_controlled_session(database, tmp_path, executing_user)
    rodex_session_id = lookup_rodex_session_id_from_a_rodex_sessions_id(1, database)
    assert rodex_session_id is not None
    launcher = StubLauncher(tmp_path)
    complete = replace(
        launcher.control,
        rodex_session_id=rodex_session_id,
        rodex_registry_id=lookup_rodex_registry_id(database),
        registration_state="registered",
    )
    launcher.control = replace(complete, **{missing_field: None})
    launcher.discover_runtime_control = lambda _runtime: launcher.control  # type: ignore[method-assign]

    with pytest.raises(RodexLaunchError, match=expected_diagnostic):
        run(["automatic-beluga"], database_path=database, launcher=launcher)  # type: ignore[arg-type]

    assert launcher.attached == []
    assert launcher.renamed == []


def test_named_attach_fails_closed_when_the_codex_identity_marker_is_wrong(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_controlled_session(database, tmp_path, executing_user)
    rodex_session_id = lookup_rodex_session_id_from_a_rodex_sessions_id(1, database)
    assert rodex_session_id is not None
    launcher = StubLauncher(tmp_path)
    launcher.control = replace(
        launcher.control,
        codex_session_id=REPLACEMENT_CODEX_SESSION_ID,
        rodex_session_id=rodex_session_id,
        rodex_registry_id=lookup_rodex_registry_id(database),
        registration_state="registered",
    )
    launcher.discover_runtime_control = lambda _runtime: launcher.control  # type: ignore[method-assign]

    with pytest.raises(RodexLaunchError, match="unexpected Codex identity"):
        run(["automatic-beluga"], database_path=database, launcher=launcher)  # type: ignore[arg-type]

    assert launcher.attached == []


def test_named_attach_recovers_one_externally_renamed_exact_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_controlled_session(database, tmp_path, executing_user)
    rodex_session_id = lookup_rodex_session_id_from_a_rodex_sessions_id(1, database)
    assert rodex_session_id is not None
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    launcher.session_names = ("renamed-outside-rodex",)
    launcher.control = replace(
        launcher.control,
        rodex_session_id=rodex_session_id,
        registration_state="registered",
    )

    assert run(["automatic-beluga"], database_path=database, launcher=launcher) == 0  # type: ignore[arg-type]

    assert launcher.started == []
    assert len(launcher.renamed) == 1
    renamed_runtime, renamed_to = launcher.renamed[0]
    assert renamed_runtime.tmux_session_name == "renamed-outside-rodex"
    assert renamed_runtime.runtime_id == RUNTIME_ID
    assert renamed_runtime.tmux_capability is not None
    assert renamed_to == "automatic-beluga"
    assert launcher.attached


def test_named_attach_recovers_one_relocated_pending_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_controlled_session(database, tmp_path, executing_user)
    rodex_session_id = lookup_rodex_session_id_from_a_rodex_sessions_id(1, database)
    assert rodex_session_id is not None
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    launcher.session_names = ("interrupted-resume",)
    launcher.control = replace(
        launcher.control,
        rodex_session_id=rodex_session_id,
        registration_state="pending",
    )

    assert run(["automatic-beluga"], database_path=database, launcher=launcher) == 0  # type: ignore[arg-type]

    assert launcher.confirmed == [
        LiveTmuxSession(
            tmp_path / "tmux.sock",
            "interrupted-resume",
            runtime_id=RUNTIME_ID,
        )
    ]
    assert launcher.started == []
    assert len(launcher.renamed) == 1
    renamed_runtime, renamed_to = launcher.renamed[0]
    assert renamed_runtime.tmux_session_name == "interrupted-resume"
    assert renamed_runtime.runtime_id == RUNTIME_ID
    assert renamed_runtime.tmux_capability is not None
    assert renamed_to == "automatic-beluga"
    persisted_runtime = lookup_rodex_runtime_instance(1, database)
    assert persisted_runtime is not None
    assert persisted_runtime.runtime_id == RUNTIME_ID


def test_named_attach_refuses_multiple_relocated_exact_runtimes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_controlled_session(database, tmp_path, executing_user)
    rodex_session_id = lookup_rodex_session_id_from_a_rodex_sessions_id(1, database)
    assert rodex_session_id is not None
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    launcher.session_names = ("first-copy", "second-copy")
    launcher.control = replace(
        launcher.control,
        rodex_session_id=rodex_session_id,
        registration_state="registered",
    )

    with pytest.raises(RodexLaunchError, match="multiple live runtimes"):
        run(["automatic-beluga"], database_path=database, launcher=launcher)  # type: ignore[arg-type]

    assert launcher.started == []
    assert launcher.attached == []


def test_relocation_ignores_the_same_codex_identity_from_a_foreign_registry(
    tmp_path: Path,
) -> None:
    expected_rodex_session_id = RodexSessionId.parse("1111111111111111")
    expected_registry_id = RodexRegistryId.parse("2222222222222222")
    foreign_registry_id = RodexRegistryId.parse("3333333333333333")
    foreign_capability = TmuxSessionCapability(
        tmp_path / "tmux.sock",
        "0123456789abcdef0123456789abcdef",
        "$9",
        "%9",
        RUNTIME_ID,
        expected_rodex_session_id,
        foreign_registry_id,
        1,
        CODEX_SESSION_ID,
    )

    class ForeignRegistryLauncher:
        def list_session_names(self, _socket_path: Path) -> tuple[str, ...]:
            return ("foreign-runtime",)

        def discover_runtime_control(self, _runtime: LiveTmuxSession) -> LiveRodexControl:
            return LiveRodexControl(
                tmp_path / "proxy.sock",
                tmp_path / "events.sock",
                CODEX_SESSION_ID,
                expected_rodex_session_id,
                foreign_registry_id,
                "registered",
                RUNTIME_ID,
                foreign_capability,
            )

    assert (
        find_relocated_live_runtime(
            ForeignRegistryLauncher(),  # type: ignore[arg-type]
            tmp_path / "tmux.sock",
            expected_rodex_session_id=expected_rodex_session_id,
            expected_registry_id=expected_registry_id,
            expected_codex_session_id=CODEX_SESSION_ID,
        )
        is None
    )


def test_display_name_is_the_complete_tmux_session_name(
    tmp_path: Path,
) -> None:
    renamed_to: list[str] = []

    class RenameLauncher:
        def rename(self, runtime: LiveTmuxSession, tmux_session_name: str) -> LiveTmuxSession:
            renamed_to.append(tmux_session_name)
            return replace(runtime, tmux_session_name=tmux_session_name)

    active = LiveTmuxSession(
        tmp_path / "tmux.sock",
        "bootstrap-name",
        runtime_id=RUNTIME_ID,
    )
    rename_tmux_identity(
        RenameLauncher(),  # type: ignore[arg-type]
        active,
        "automatic-beluga",
    )

    assert renamed_to == ["automatic-beluga"]


def test_running_reports_an_unregistered_live_tmux_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    socket_path = tmp_path / "tmux.sock"
    socket_path.touch()
    launcher = StubLauncher(tmp_path)
    launcher.session_names = ("orphan-name",)
    monkeypatch.setattr("rodex.session_commands.current_tmux_server_socket_paths", lambda: (socket_path,))
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)

    assert run(["_running"], database_path=tmp_path / "rodex.sqlite3", launcher=launcher) == 0  # type: ignore[arg-type]

    output = capsys.readouterr().out
    assert output == (
        f"Rodex running: 0.\nRodex unregistered: 1.\nRodex unregistered [orphan-name]: tmux socket {socket_path}.\n"
    )


@pytest.mark.parametrize("failure_stage", ["registration", "liveness", "inventory"])
def test_running_reports_one_broken_runtime_without_losing_other_servers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_stage: str,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    create_exact_controlled_session(database, tmp_path, executing_user)
    primary_socket = tmp_path / "tmux.sock"
    other_socket = tmp_path / "other.sock"
    primary_socket.touch()
    other_socket.touch()
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("rodex.session_commands.current_tmux_server_socket_paths", lambda: (primary_socket, other_socket))

    def verify(*_args: object, **_kwargs: object) -> None:
        if failure_stage == "registration":
            raise RodexRuntimeRegistrationRejectedError("incumbent changed")

    def exists(_runtime: LiveTmuxSession) -> bool:
        if failure_stage == "liveness":
            raise RodexRuntimeError("liveness unavailable")
        return True

    def names(socket_path: Path) -> tuple[str, ...]:
        if socket_path == primary_socket:
            if failure_stage == "inventory":
                raise RodexRuntimeError("inventory unavailable")
            return ("automatic-beluga",)
        return ("other-runtime",)

    monkeypatch.setattr(session_commands_module, "verify_live_runtime_identity", verify)
    monkeypatch.setattr(launcher, "session_exists", exists)
    monkeypatch.setattr(launcher, "list_session_names", names)

    assert run(["_running"], database_path=database, launcher=launcher) == 0  # type: ignore[arg-type]
    output = capsys.readouterr().out
    assert "Rodex unverified: 1." in output
    assert "Rodex unregistered [other-runtime]" in output


def test_help_exposes_only_the_current_exact_control_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)

    assert (
        run(
            ["_help"],
            database_path=tmp_path / "rodex.sqlite3",
        )
        == 0
    )

    help_text = capsys.readouterr().out
    assert "_start SESSION" in help_text
    assert "idle or in systemError" in help_text
    assert "_steer SESSION" in help_text
    assert "_send" not in help_text


@pytest.mark.parametrize("command", ["_wait"])
def test_wait_command_waits_for_the_verified_named_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()

    assert (
        run(
            [command, "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=control,  # type: ignore[arg-type]
        )
        == 0
    )

    assert control.waited == [launcher.control]
    assert capsys.readouterr().out == "Rodex turn complete [automatic-beluga].\n"


def test_machine_start_reads_stdin_and_emits_the_versioned_identity_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr(sys, "stdin", io.StringIO("run focused tests\n"))
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()

    status = run(
        [
            "_start",
            "automatic-beluga",
            "--dispatch",
            "controller:dispatch:42",
            "--stdin",
            "--json",
        ],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 0
    assert control.started == [(launcher.control, "run focused tests\n")]
    assert control.started_dispatch_ids == ["controller:dispatch:42"]
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 5
    assert payload["operation"] == "turn.start"
    assert payload["ok"] is True
    assert payload["runtime"] == {
        "runtime_id": str(RUNTIME_ID),
        "state": "running",
    }
    assert payload["codex"] == {
        "thread_id": str(CODEX_SESSION_ID),
        "session_id": str(CODEX_SESSION_ID),
        "turn_id": "turn-1",
    }
    assert payload["data"]["dispatch"] == {
        "id": "controller:dispatch:42",
        "observation": "accepted",
        "evidence": "mutation_response",
    }
    assert payload["data"]["recommended_next"]["command"] == [
        "rodex",
        "_wait",
        "automatic-beluga",
        "--turn",
        "turn-1",
        "--json",
    ]


@pytest.mark.evolutionary_regression
def test_accepted_machine_mutation_emits_one_success_when_access_bookkeeping_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    """Current evidence: auxiliary SQL failure cannot reverse an accepted turn start."""
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr(sys, "stdin", io.StringIO("run focused tests\n"))
    create_exact_controlled_session(database, tmp_path, executing_user)
    monkeypatch.setattr(
        "rodex.machine_commands.record_a_rodex_session_access",
        lambda *_args: (_ for _ in ()).throw(RodexSessionError("database unavailable")),
    )
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()

    status = run(
        ["_start", "automatic-beluga", "--stdin", "--json"],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["data"] == {
        "accepted": True,
        "dispatch": {
            "evidence": "mutation_response",
            "id": "rodex:dispatch:test",
            "observation": "accepted",
        },
        "recommended_next": {
            "action": "wait_for_turn",
            "command": [
                "rodex",
                "_wait",
                "automatic-beluga",
                "--turn",
                "turn-1",
                "--json",
            ],
            "reason": "one exact accepted turn is still in progress",
        },
        "warnings": [
            {
                "code": "access_record_failed",
                "message": "database unavailable",
            }
        ],
    }


@pytest.mark.evolutionary_regression
def test_machine_blank_turn_id_is_one_invalid_argument_envelope(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    status = run(
        ["_result", "automatic-beluga", "--turn", "   ", "--json"],
        database_path=tmp_path / "rodex.sqlite3",
    )

    assert status == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_argument"


def test_machine_exact_control_requires_a_persisted_runtime_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr(sys, "stdin", io.StringIO("run tests"))
    create_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()

    status = run(
        ["_start", "automatic-beluga", "--stdin", "--json"],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 3
    assert control.started == []
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "runtime_identity_missing"
    assert payload["error"]["retryable"] is False


def test_machine_steer_targets_only_the_supplied_turn_and_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr(sys, "stdin", io.StringIO("also lint"))
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()

    status = run(
        [
            "_steer",
            "automatic-beluga",
            "--turn",
            "turn-active",
            "--dispatch",
            "controller:steer:42",
            "--stdin",
            "--json",
        ],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 0
    assert control.steered == [(launcher.control, "turn-active", "also lint")]
    assert control.steered_dispatch_ids == ["controller:steer:42"]
    assert json.loads(capsys.readouterr().out)["codex"]["turn_id"] == "turn-active"


def test_machine_wait_parses_timeout_and_reports_exact_terminal_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()

    status = run(
        [
            "_wait",
            "automatic-beluga",
            "--turn",
            "turn-1",
            "--timeout",
            "2m",
            "--json",
        ],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 0
    assert control.exact_waited == [(launcher.control, "turn-1", 120.0)]
    payload = json.loads(capsys.readouterr().out)
    assert payload["operation"] == "turn.wait"
    assert payload["data"]["turn"]["status"] == "completed"


def test_machine_wait_timeout_is_retryable_and_does_not_call_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()
    control.wait_error = RodexWaitTimeoutError("timed out waiting for turn-1")

    status = run(
        ["_wait", "automatic-beluga", "--turn", "turn-1", "--json"],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 4
    assert control.interrupted == []
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == {
        "code": "wait_timeout",
        "message": "timed out waiting for turn-1",
        "retryable": True,
    }
    assert payload["codex"]["turn_id"] == "turn-1"


def test_machine_command_reports_missing_tmux_in_its_json_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("rodex.cli.shutil.which", lambda _binary: None)

    status = run(
        ["_result", "automatic-beluga", "--turn", "turn-1", "--json"],
        database_path=tmp_path / "rodex.sqlite3",
    )

    assert status == 3
    output = capsys.readouterr()
    assert output.err == ""
    payload = json.loads(output.out)
    assert payload["operation"] == "turn.result"
    assert payload["error"] == {
        "code": "runtime_unavailable",
        "message": "tmux executable was not found: tmux",
        "retryable": True,
    }


@pytest.mark.evolutionary_regression
def test_machine_indeterminate_dispatch_returns_status_hook_and_next_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr(sys, "stdin", io.StringIO("run tests"))
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()
    control.start_error = RodexDispatchIndeterminateError(
        "turn/start was sent but its acceptance is unknown",
        method="turn/start",
        dispatch_id="controller:dispatch:42",
        thread_id=str(CODEX_SESSION_ID),
    )

    status = run(
        ["_start", "automatic-beluga", "--stdin", "--json"],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 7
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == {
        "code": "dispatch_indeterminate",
        "message": "turn/start was sent but its acceptance is unknown",
        "retryable": False,
    }
    assert payload["data"]["dispatch"] == {
        "id": "controller:dispatch:42",
        "observation": "indeterminate",
        "evidence": "mutation_response_unavailable",
        "method": "turn/start",
        "thread_id": str(CODEX_SESSION_ID),
        "turn_id": None,
    }
    assert payload["data"]["recommended_next"] == {
        "action": "query_dispatch_status",
        "command": [
            "rodex",
            "_dispatch-status",
            "automatic-beluga",
            "--dispatch",
            "controller:dispatch:42",
            "--json",
        ],
        "reason": "query exact thread history before the controller decides",
    }


@pytest.mark.evolutionary_regression
def test_machine_dispatch_status_recommends_the_next_exact_turn_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    """Current evidence: status lookup reports facts and a controller-ready next call."""
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()

    status = run(
        [
            "_dispatch-status",
            "automatic-beluga",
            "--dispatch",
            "controller:dispatch:42",
            "--json",
        ],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["operation"] == "dispatch.status"
    assert payload["codex"]["turn_id"] == "turn-1"
    assert payload["data"]["dispatch"] == {
        "id": "controller:dispatch:42",
        "observation": "accepted",
        "evidence": "thread_history",
        "matches": [
            {
                "turn_id": "turn-1",
                "turn_status": "completed",
                "user_message_item_id": "message-1",
            }
        ],
    }
    assert payload["data"]["recommended_next"]["command"] == [
        "rodex",
        "_result",
        "automatic-beluga",
        "--turn",
        "turn-1",
        "--json",
    ]


def test_machine_dispatch_status_does_not_treat_absence_as_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()
    control.dispatch_status_result = CodexDispatchStatus(
        "controller:dispatch:42",
        "not_observed",
        (),
    )

    status = run(
        [
            "_dispatch-status",
            "automatic-beluga",
            "--dispatch",
            "controller:dispatch:42",
            "--json",
        ],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["dispatch"]["observation"] == "not_observed"
    recommendation = payload["data"]["recommended_next"]
    assert recommendation["action"] == "poll_dispatch_status"
    assert "not evidence that it was rejected" in recommendation["reason"]


def test_machine_wait_distinguishes_a_failed_turn_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()
    control.turn_result = replace(
        control.turn_result,
        status="failed",
        error={"message": "model failed"},
    )

    status = run(
        ["_wait", "automatic-beluga", "--turn", "turn-1", "--json"],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 6
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "turn_failed"
    assert payload["data"]["turn"]["error"] == {"message": "model failed"}


def test_machine_inspect_rejects_a_runtime_without_durable_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()
    control.state = replace(
        control.state,
        status="active",
        active_turn_id="turn-active",
    )

    status = run(
        ["_inspect", "automatic-beluga", "--json"],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "runtime_identity_missing"


def test_machine_inspect_emits_only_the_current_runtime_and_app_server_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()
    control.state = replace(
        control.state,
        status="active",
        active_turn_id="turn-active",
    )

    status = run(
        ["_inspect", "automatic-beluga", "--json"],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 5
    assert payload["operation"] == "thread.inspect"
    assert payload["ok"] is True
    assert payload["runtime"] == {
        "runtime_id": str(RUNTIME_ID),
        "state": "running",
    }
    assert payload["data"] == {
        "thread": {
            "cwd": "/workspace/project",
            "status": "active",
            "active_flags": [],
            "active_turn_id": "turn-active",
            "can_accept_direct_input": True,
        },
        "app_server": {"version": "0.151.0"},
    }


def test_machine_inspect_rejects_a_noncharacterized_app_server_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()
    control.version_error = RodexAppServerVersionError(
        "exact control requires Codex App Server 0.151.0 or newer; live server is 0.150.1"
    )

    status = run(
        ["_inspect", "automatic-beluga", "--json"],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"] == {
        "code": "app_server_version_mismatch",
        "message": ("exact control requires Codex App Server 0.151.0 or newer; live server is 0.150.1"),
        "retryable": False,
    }


def test_machine_result_returns_live_final_message_and_bounded_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()
    control.turn_result = replace(
        control.turn_result,
        final_agent_message="finished",
        changed_paths=("src/rodex/cli.py",),
    )

    status = run(
        ["_result", "automatic-beluga", "--turn", "turn-1", "--json"],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["turn"]["final_agent_message"] == "finished"
    assert payload["data"]["turn"]["changes"] == {
        "paths": ["src/rodex/cli.py"],
        "truncated": False,
    }


@pytest.mark.evolutionary_regression
def test_machine_result_maps_failed_turn_outcome_to_exit_six(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()
    control.turn_result = replace(control.turn_result, status="failed", error={"message": "x"})

    status = run(
        ["_result", "automatic-beluga", "--turn", "turn-1", "--json"],
        database_path=database,
        launcher=launcher,  # type: ignore[arg-type]
        control_client=control,  # type: ignore[arg-type]
    )

    assert status == 6
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "turn_failed"
    assert payload["data"]["turn"]["status"] == "failed"


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("on", "on"),
        ("off", "off"),
        ("toggle", "on"),
        ("inherit", "off"),
        ("status", "off"),
    ],
)
def test_mouse_command_targets_only_the_verified_named_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    expected: str,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)

    assert (
        run(
            ["_mouse", "automatic-beluga", mode],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert capsys.readouterr().out == (f"Rodex mouse [automatic-beluga]: {expected}.\n")
    assert launcher.attached == []
    assert len(launcher.mouse_targets) == 1
    assert launcher.mouse_targets[0].runtime_id == RUNTIME_ID


@pytest.mark.evolutionary_regression
def test_cat_prints_the_complete_verified_session_snapshot_and_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    """Finite session text remains composable with the system head and tail tools."""
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)

    assert (
        run(
            ["_cat", "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    captured = capsys.readouterr()
    assert len(launcher.scrollback_captures) == 1
    captured_runtime = launcher.scrollback_captures[0]
    assert captured_runtime.tmux_server_socket_path == tmp_path / "tmux.sock"
    assert captured_runtime.tmux_session_name == "automatic-beluga"
    assert captured_runtime.runtime_id == RUNTIME_ID
    assert captured_runtime.tmux_capability is not None
    assert captured.out == "".join(f"line {number}\n" for number in range(1, 16))
    assert captured.err == ""


@pytest.mark.evolutionary_regression
def test_events_continues_the_verified_protocol_stream_without_session_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    """Replacing `_tail` must not turn the live event source into pane scrollback."""
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()

    assert (
        run(
            ["_events", "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=control,  # type: ignore[arg-type]
        )
        == 0
    )

    captured = capsys.readouterr()
    assert control.event_streams == [launcher.control]
    assert captured.out == ('{"method":"thread/status/changed"}\n{"method":"turn/started"}\n{"method":"item/started"}\n')
    assert captured.err == ("Rodex events [automatic-beluga]: following live Codex protocol events.\n")
    assert launcher.scrollback_captures == []


def test_events_refuses_to_write_into_the_same_session_it_observes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setenv("TMUX", f"{tmp_path / 'tmux.sock'},1,0")
    monkeypatch.setenv("TMUX_PANE", "%4")
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)

    with pytest.raises(RodexLaunchError, match="same Rodex session"):
        run(
            ["_events", "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=StubControlClient(),  # type: ignore[arg-type]
        )


def test_events_refuses_renamed_same_session_by_stable_tmux_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setenv("TMUX", f"{tmp_path / 'tmux.sock'},1,0")
    monkeypatch.setenv("TMUX_PANE", "%4")
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    launcher.current_tmux_session = replace(launcher.current_tmux_session, tmux_session_name="renamed-session")

    with pytest.raises(RodexLaunchError, match="same Rodex session"):
        run(
            ["_events", "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=StubControlClient(),  # type: ignore[arg-type]
        )


def test_events_allows_a_different_stable_tmux_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setenv("TMUX", f"{tmp_path / 'tmux.sock'},1,0")
    monkeypatch.setenv("TMUX_PANE", "%4")
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    launcher.current_tmux_session = replace(launcher.current_tmux_session, tmux_session_name="observer-shell")
    launcher.current_tmux_session_id = "$1"
    control = StubControlClient()

    assert (
        run(
            ["_events", "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=control,  # type: ignore[arg-type]
        )
        == 0
    )

    assert control.event_streams == [launcher.control]


def test_events_fail_closed_when_current_tmux_identity_cannot_be_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setenv("TMUX", f"{tmp_path / 'tmux.sock'},1,0")
    monkeypatch.setenv("TMUX_PANE", "%4")
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr(
        launcher,
        "discover_current_tmux_pane_context",
        lambda: (_ for _ in ()).throw(RodexRuntimeError("discovery failed")),
    )

    with pytest.raises(RodexLaunchError, match="could not be verified"):
        run(
            ["_events", "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=StubControlClient(),  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    ("options", "retained_count", "first_line", "last_line"),
    [
        ([], 15, 6, 15),
        (["-5"], 15, 11, 15),
        (["-10000"], 12_000, 2_001, 12_000),
        (["-10000"], 3, 1, 3),
        (["-5"], 0, 1, 0),
        (["-n", "0"], 15, 1, 0),
        (["--lines=+3"], 15, 3, 15),
    ],
)
def test_tail_prints_selected_retained_lines_and_exits_without_following(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    retained_count: int,
    first_line: int,
    last_line: int,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    launcher.scrollback = tuple(f"line {number}" for number in range(1, retained_count + 1))
    control = StubControlClient()

    def reject_follow(*_args: object, **_kwargs: object) -> None:
        pytest.fail("tail without -f must exit after one verified snapshot")

    monkeypatch.setattr(session_commands_module, "follow_session_tail", reject_follow)
    monkeypatch.setattr(launcher, "capture_scrollback_state", reject_follow)

    assert (
        run(
            ["_tail", *options, "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=control,  # type: ignore[arg-type]
        )
        == 0
    )

    captured = capsys.readouterr()
    assert captured.out == "".join(f"line {number}\n" for number in range(first_line, last_line + 1))
    assert captured.err == ""
    assert len(launcher.scrollback_captures) == 1
    assert control.event_streams == []


@pytest.mark.evolutionary_regression
@pytest.mark.parametrize(
    ("arguments", "line_count"),
    [
        (["_tail", "-5", "automatic-beluga", "--follow"], 5),
        (["_tail", "-f", "automatic-beluga"], 10),
        (["_tail", "-10000", "-f", "automatic-beluga"], 10_000),
    ],
)
def test_tail_follows_verified_session_text_without_protocol_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    line_count: int,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()
    observed: list[object] = []

    def follow(
        request: SessionTailRequest,
        runtime: LiveTmuxSession,
        capture: object,
        capture_state: object,
        revalidate: object,
    ) -> None:
        observed.extend((request, runtime, capture, capture_state, revalidate))

    monkeypatch.setattr(session_commands_module, "follow_session_tail", follow)

    assert (
        run(
            arguments,
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=control,  # type: ignore[arg-type]
        )
        == 0
    )

    assert observed[0] == SessionTailRequest("automatic-beluga", line_count, follow=True)
    observed_runtime = observed[1]
    assert isinstance(observed_runtime, LiveTmuxSession)
    assert observed_runtime.tmux_server_socket_path == tmp_path / "tmux.sock"
    assert observed_runtime.tmux_session_name == "automatic-beluga"
    assert observed_runtime.runtime_id == RUNTIME_ID
    assert observed_runtime.tmux_capability is not None
    assert observed[2] == launcher.capture_scrollback_snapshot
    assert observed[3] == launcher.capture_scrollback_state
    assert callable(observed[4])
    assert control.event_streams == []


@pytest.mark.parametrize("command", ["_cat", "_tail", "_events"])
def test_session_read_commands_reject_invalid_grammar_before_live_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    launcher = StubLauncher(tmp_path)

    with pytest.raises(RodexLaunchError, match=rf"^usage: rodex {command}"):
        run(
            [command],
            database_path=tmp_path / "rodex.sqlite3",
            launcher=launcher,  # type: ignore[arg-type]
        )

    assert launcher.existing_checks == []
    assert launcher.scrollback_captures == []


def test_removed_ambiguous_head_command_passes_through_to_codex_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    delegator = RecordingCodexDelegator(returncode=23)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    command = "_head"
    arguments = [command, "automatic-beluga"]

    assert run(arguments, database_path=database, codex_delegator=delegator) == delegator.returncode

    assert delegator.calls == [("/usr/bin/codex", arguments)]
    assert not database.exists()


@pytest.mark.parametrize("arguments", [[], ["_create"]], ids=["bare", "explicit"])
def test_default_and_explicit_create_link_identities_before_attach(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
) -> None:
    database = tmp_path / "rodex.sqlite3"
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr(
        "cool_name.functions.coolname.generate_slug",
        lambda word_count: "automatic-beluga" if word_count == 2 else "unused-name-here",
    )

    assert (
        run(
            arguments,
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.started == [(Path.cwd(), [])]
    planned_session_id, planned_database = launcher.analytics_identities[0]
    assert planned_session_id == lookup_rodex_session_id_from_a_rodex_sessions_id(1, database)
    assert planned_database == database
    registry_id = lookup_rodex_registry_id(database)
    tmux_session_name = "automatic-beluga"
    assert launcher.registry_identities == [registry_id]
    assert launcher.renamed == [(launcher.runtime, tmux_session_name)]
    assert len(launcher.configured) == 1
    assert launcher.configured[0].tmux_session_name == tmux_session_name
    assert launcher.attached == launcher.configured
    tmux_link = lookup_rodex_tmux_session(1, database)
    assert lookup_codex_session_id_from_a_rodex_sessions_id(1, database) == CODEX_SESSION_ID
    assert tmux_link is not None
    assert tmux_link.tmux_server_socket_path == str(launcher.runtime.tmux_server_socket_path)
    assert tmux_link.tmux_session_name == tmux_session_name
    output = capsys.readouterr().out
    assert output == ("Rodex attach [automatic-beluga].\nRodex exited [automatic-beluga].\n")


def test_failed_attach_does_not_claim_that_rodex_exited_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FailingAttachLauncher(StubLauncher):
        def attach(self, runtime: LiveTmuxSession) -> None:
            super().attach(runtime)
            raise RodexRuntimeError("attach failed")

    database = tmp_path / "rodex.sqlite3"
    launcher = FailingAttachLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr(
        "cool_name.functions.coolname.generate_slug",
        lambda _word_count: "automatic-beluga",
    )

    with pytest.raises(RodexRuntimeError, match="attach failed"):
        run([], database_path=database, launcher=launcher)  # type: ignore[arg-type]

    assert capsys.readouterr().out == "Rodex attach [automatic-beluga].\n"


def test_detached_client_reports_detach_and_uses_the_complete_session_process_title(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import setproctitle

    class TitleRecordingLauncher(StubLauncher):
        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.process_title_at_attach: str | None = None
            self.attachment_outcome = RodexAttachmentOutcome.DETACHED

        def attach(self, runtime: LiveTmuxSession) -> RodexAttachmentOutcome:
            self.process_title_at_attach = setproctitle.getproctitle()
            return super().attach(runtime)

    database = tmp_path / "rodex.sqlite3"
    launcher = TitleRecordingLauncher(tmp_path)
    original_process_title = setproctitle.getproctitle()
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _word_count: "cyan-mackerel")

    assert run([], database_path=database, launcher=launcher) == 0  # type: ignore[arg-type]

    assert launcher.process_title_at_attach == "rodex_cyan_mackerel"
    assert setproctitle.getproctitle() == original_process_title
    assert capsys.readouterr().out == "Rodex attach [cyan-mackerel].\nRodex detach [cyan-mackerel].\n"


@pytest.mark.parametrize(
    "arguments",
    [
        ["--help"],
        ["-h"],
        ["--version"],
        ["-V"],
        *[[command] for command in sorted(CODEX_CLI_0_151_0_COMMAND_TOKENS)],
        ["exec", "--json", "run tests"],
        ["review", "--uncommitted"],
        ["features", "list"],
        ["mcp", "list"],
        ["completion", "bash"],
        ["doctor"],
        ["resume", "--last"],
        ["fork", "--last"],
        ["--remote", "unix:///tmp/codex.sock"],
        ["--remote=unix:///tmp/codex.sock"],
        ["--future-codex-option"],
        ["future-codex-command", "argument"],
        ["--create", "project_1234"],
        ["--detach"],
        ["--force"],
    ],
)
def test_codex_passthrough_invocations_delegate_unchanged_without_tmux_or_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
) -> None:
    database = tmp_path / "rodex.sqlite3"
    delegator = RecordingCodexDelegator(returncode=23)
    monkeypatch.setattr(
        "rodex.cli.shutil.which",
        lambda command: "/usr/bin/codex" if command == "codex" else None,
    )

    assert run(arguments, database_path=database, codex_delegator=delegator) == delegator.returncode

    assert delegator.calls == [("/usr/bin/codex", arguments)]
    assert not database.exists()


def test_default_codex_passthrough_removes_the_rodex_bootstrap_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rodex_virtual_environment = Path(sys.prefix)
    monkeypatch.setenv(
        "PATH",
        f"{rodex_virtual_environment / 'bin'}:/usr/local/bin:/usr/bin",
    )
    monkeypatch.setenv("VIRTUAL_ENV", str(rodex_virtual_environment))
    monkeypatch.setenv("VIRTUAL_ENV_PROMPT", "(rodex)")
    monkeypatch.setenv("UV_RUN_RECURSION_DEPTH", "1")
    observed: list[tuple[str, list[str], dict[str, str]]] = []

    def record_execve(
        executable: str,
        arguments: list[str],
        environment: dict[str, str],
    ) -> None:
        observed.append((executable, arguments, environment))

    monkeypatch.setattr(cli_module.os, "execve", record_execve)

    with pytest.raises(AssertionError, match=r"os\.execve returned unexpectedly"):
        cli_module._exec_codex("/usr/bin/codex", ("exec", "probe"))

    assert observed == [
        (
            "/usr/bin/codex",
            ["/usr/bin/codex", "exec", "probe"],
            {
                **{
                    name: value
                    for name, value in os.environ.items()
                    if name
                    not in {
                        "PATH",
                        "VIRTUAL_ENV",
                        "VIRTUAL_ENV_PROMPT",
                        "UV_RUN_RECURSION_DEPTH",
                    }
                },
                "PATH": "/usr/local/bin:/usr/bin",
            },
        )
    ]


def test_bare_invocation_never_delegates_to_codex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = StubLauncher(tmp_path)
    delegator = RecordingCodexDelegator(returncode=23)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")

    assert (
        run(
            [],
            database_path=tmp_path / "rodex.sqlite3",
            launcher=launcher,  # type: ignore[arg-type]
            codex_delegator=delegator,
        )
        == 0
    )

    assert delegator.calls == []
    assert launcher.started == [(Path.cwd(), [])]
    assert launcher.attached == launcher.configured


def test_bare_invocation_is_observably_equivalent_to_explicit_create(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    observed: list[tuple[object, ...]] = []

    for label, arguments in (("bare", []), ("explicit", ["_create"])):
        case_root = tmp_path / label
        launcher = StubLauncher(case_root)
        database = case_root / "rodex.sqlite3"

        assert run(arguments, database_path=database, launcher=launcher) == 0  # type: ignore[arg-type]

        tmux_link = lookup_rodex_tmux_session(1, database)
        names = lookup_rodex_session_names(1, database)
        assert tmux_link is not None
        assert names is not None
        expected_tmux_name = "automatic-beluga"
        assert [runtime.tmux_session_name for runtime in launcher.configured] == [expected_tmux_name]
        assert [runtime.tmux_session_name for runtime in launcher.attached] == [expected_tmux_name]
        assert tmux_link.tmux_session_name == expected_tmux_name
        observed.append(
            (
                launcher.started,
                names.display_name,
                lookup_codex_session_id_from_a_rodex_sessions_id(1, database),
            )
        )

    assert observed[0] == observed[1]


def test_create_command_forwards_interactive_codex_arguments_to_managed_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = StubLauncher(tmp_path)
    delegator = RecordingCodexDelegator()
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")

    assert (
        run(
            ["_create", "--model", "review"],
            database_path=tmp_path / "rodex.sqlite3",
            launcher=launcher,  # type: ignore[arg-type]
            codex_delegator=delegator,
        )
        == 0
    )

    assert launcher.started == [(Path.cwd(), ["--model", "review"])]
    assert delegator.calls == []


@pytest.mark.parametrize("create_flag", ["_create"])
def test_explicit_create_assigns_the_requested_display_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    create_flag: str,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")

    assert (
        run(
            [create_flag, "project_1234"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.started == [(Path.cwd(), [])]
    tmux_session_name = "project_1234"
    assert launcher.renamed == [(launcher.runtime, tmux_session_name)]
    assert launcher.attached[0].tmux_session_name == tmux_session_name
    names = lookup_rodex_session_names(1, database)
    assert names is not None
    assert names.cool_name == "automatic-beluga"
    assert names.user_defined_cool_name == "project_1234"
    tmux_link = lookup_rodex_tmux_session(1, database)
    assert tmux_link is not None
    assert tmux_link.tmux_session_name == tmux_session_name


def test_named_creation_holds_transition_lock_during_alias_transition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    real_assignment = managed_lifecycle_module.open_a_user_defined_cool_name_assignment

    def require_transition_lock(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        session_id = lookup_rodex_sessions_id_from_a_cool_name("automatic-beluga", database)
        assert session_id is not None
        transition_identity = lookup_rodex_session_id_from_a_rodex_sessions_id(session_id, database)
        assert transition_identity is not None
        lock_path = database.parent / f".{database.name}.session-{transition_identity}.lock"
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(descriptor)
        return real_assignment(*args, **kwargs)

    monkeypatch.setattr(
        managed_lifecycle_module,
        "open_a_user_defined_cool_name_assignment",
        require_transition_lock,
    )

    assert (
        run(
            ["_create", "project_1234"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )


def test_new_session_publication_waits_for_identity_ui_and_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    initialise_rodex_database(database)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")

    row_published = Event()
    allow_creator_to_finalize = Event()
    opener_waiting_for_transition = Event()
    opener_finished = Event()
    real_create = managed_lifecycle_module.create_a_rodex_session
    real_transition_lock = managed_lifecycle_module.session_transition_lock

    def publish_then_pause(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        session = real_create(*args, **kwargs)
        row_published.set()
        assert allow_creator_to_finalize.wait(5)
        return session

    @contextmanager
    def observed_transition_lock(
        lock_database: Path,
        session_identity: RodexSessionId,
    ):
        if current_thread().name == "selector-opener":
            opener_waiting_for_transition.set()
        with real_transition_lock(lock_database, session_identity):
            yield

    monkeypatch.setattr(managed_lifecycle_module, "create_a_rodex_session", publish_then_pause)
    monkeypatch.setattr(managed_lifecycle_module, "session_transition_lock", observed_transition_lock)

    class PublicationLauncher(StubLauncher):
        def __init__(self) -> None:
            super().__init__(tmp_path)
            self.live_name = self.runtime.tmux_session_name
            self.ui_and_guards_ready = False
            self.registration_confirmed = False
            self.ui_installations = 0

        def start(
            self,
            workspace: Path,
            arguments: list[str],
            *,
            runtime_id: RodexRuntimeId,
            rodex_session_id: RodexSessionId | None = None,
            rodex_registry_id: RodexRegistryId | None = None,
            rodex_database_path: Path | None = None,
        ) -> tuple[LiveRodexRuntime, uuid.UUID]:
            runtime, codex_session_id = super().start(
                workspace,
                arguments,
                runtime_id=runtime_id,
                rodex_session_id=rodex_session_id,
                rodex_registry_id=rodex_registry_id,
                rodex_database_path=rodex_database_path,
            )
            self.control = replace(
                self.control,
                rodex_session_id=rodex_session_id,
                rodex_registry_id=rodex_registry_id,
                registration_state="pending",
                runtime_id=runtime_id,
            )
            return runtime, codex_session_id

        def session_exists(self, runtime: LiveTmuxSession) -> bool:
            self.existing_checks.append(runtime)
            return runtime.tmux_session_name == self.live_name

        def rename(self, runtime: LiveTmuxSession, tmux_session_name: str) -> LiveTmuxSession:
            assert runtime.tmux_session_name == self.live_name
            renamed = super().rename(runtime, tmux_session_name)
            self.live_name = renamed.tmux_session_name
            self.runtime = replace(self.runtime, tmux_session_name=self.live_name)
            return renamed

        def discover_runtime_control(self, runtime: LiveTmuxSession) -> LiveRodexControl:
            assert runtime.tmux_session_name == self.live_name
            self.control_discoveries.append(runtime)
            return self.control

        def initialise_session_ui(self, runtime: LiveTmuxSession) -> None:
            assert runtime.tmux_session_name == self.live_name
            assert not self.ui_and_guards_ready
            assert self.registration_confirmed
            self.ui_and_guards_ready = True
            self.ui_installations += 1
            self.configured.append(runtime)

        def reconcile_session_ui(self, runtime: LiveTmuxSession) -> None:
            assert self.ui_and_guards_ready
            self.reconciled.append(runtime)

        def confirm_runtime_registration(
            self,
            runtime: LiveTmuxSession,
            rodex_sessions_id: int,
            **_expected_identity: object,
        ) -> None:
            assert not self.ui_and_guards_ready
            assert runtime.tmux_session_name == self.live_name
            assert self.control.runtime_id is not None
            assert self.control.rodex_session_id is not None
            assert self.control.rodex_registry_id is not None
            self.confirmed.append(runtime)
            self.control = replace(
                self.control,
                registration_state="registered",
                tmux_capability=TmuxSessionCapability(
                    runtime.tmux_server_socket_path,
                    "0123456789abcdef0123456789abcdef",
                    "$0",
                    "%0",
                    self.control.runtime_id,
                    self.control.rodex_session_id,
                    self.control.rodex_registry_id,
                    rodex_sessions_id,
                    self.control.codex_session_id,
                ),
            )
            self.registration_confirmed = True

    launcher = PublicationLauncher()
    outcomes: list[tuple[str, int]] = []
    errors: list[BaseException] = []
    outcome_lock = Lock()

    def invoke(label: str, arguments: list[str]) -> None:
        try:
            result = run(arguments, database_path=database, launcher=launcher)
        except BaseException as error:
            with outcome_lock:
                errors.append(error)
        else:
            with outcome_lock:
                outcomes.append((label, result))
        finally:
            if label == "opener":
                opener_finished.set()

    creator = Thread(target=invoke, args=("creator", ["_create"]), name="creator")
    opener = Thread(
        target=invoke,
        args=("opener", ["automatic-beluga"]),
        name="selector-opener",
    )
    creator.start()
    assert row_published.wait(5), errors
    opener.start()
    assert opener_waiting_for_transition.wait(5), errors
    opener_was_serialized = not opener_finished.wait(0.25)
    allow_creator_to_finalize.set()
    creator.join(5)
    opener.join(5)

    assert opener_was_serialized
    assert not creator.is_alive()
    assert not opener.is_alive()
    assert errors == []
    assert sorted(outcomes) == [("creator", 0), ("opener", 0)]
    assert launcher.started == [(Path.cwd(), [])]
    assert launcher.live_name == "automatic-beluga"
    assert launcher.ui_and_guards_ready
    assert launcher.ui_installations == 1
    assert len(launcher.confirmed) == 1
    assert len(launcher.attached) == 2
    session_id = lookup_rodex_sessions_id_from_a_cool_name("automatic-beluga", database)
    assert session_id == 1
    tmux_link = lookup_rodex_tmux_session(session_id, database)
    assert tmux_link is not None
    assert tmux_link.tmux_session_name == launcher.live_name
    assert launcher.control.registration_state == "registered"


def test_unknown_alias_selector_is_not_re_resolved_after_its_failed_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookup_calls = 0

    def unknown_then_present(*_args: object, **_kwargs: object) -> int | None:
        nonlocal lookup_calls
        lookup_calls += 1
        return None if lookup_calls == 1 else 42

    monkeypatch.setattr(
        exact_turn_mutation_module,
        "lookup_owned_rodex_sessions_id_from_a_cool_name",
        unknown_then_present,
    )

    with pytest.raises(RodexLaunchError, match="unknown Rodex session"):
        run(
            ["_alias", "not-yet-present", "new-name"],
            database_path=tmp_path / "rodex.sqlite3",
            launcher=StubLauncher(tmp_path),  # type: ignore[arg-type]
            control_client=StubControlClient(),  # type: ignore[arg-type]
        )

    assert lookup_calls == 1


def test_concurrent_requested_name_creation_leaves_only_the_successful_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr(
        "cool_name.functions.coolname.generate_slug",
        lambda _count: f"{current_thread().name}-generated",
    )
    initialise_rodex_database(database)
    both_prechecks_completed = Barrier(2)

    class ConcurrentCreateLauncher(StubLauncher):
        def __init__(self, codex_session_id: uuid.UUID) -> None:
            super().__init__(tmp_path)
            self.observed_codex_session_id = codex_session_id
            self.runtime = replace(
                self.runtime,
                tmux_session_name=f"rodex-{codex_session_id.hex[-8:]}",
            )

        def start(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
            result = super().start(*args, **kwargs)
            both_prechecks_completed.wait(timeout=5)
            return result

    outcomes: list[str] = []
    unexpected_errors: list[BaseException] = []
    outcome_lock = Lock()

    def create_requested_session(
        launcher: ConcurrentCreateLauncher,
    ) -> None:
        try:
            run(
                ["_create", "same-name"],
                database_path=database,
                launcher=launcher,  # type: ignore[arg-type]
            )
        except RodexSessionError:
            outcome = "collision"
        except BaseException as error:
            with outcome_lock:
                unexpected_errors.append(error)
            return
        else:
            outcome = "created"
        with outcome_lock:
            outcomes.append(outcome)

    threads = (
        Thread(
            target=create_requested_session,
            args=(ConcurrentCreateLauncher(CODEX_SESSION_ID),),
            name="first-create",
        ),
        Thread(
            target=create_requested_session,
            args=(ConcurrentCreateLauncher(REPLACEMENT_CODEX_SESSION_ID),),
            name="second-create",
        ),
    )
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert unexpected_errors == []
    assert sorted(outcomes) == ["collision", "created"]
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM rodex_sessions").fetchone() == (1,)
    winning_session_id = lookup_rodex_sessions_id_from_a_cool_name("same-name", database)
    assert winning_session_id == 1


@pytest.mark.parametrize("create_flag", ["_create"])
def test_explicit_create_forwards_ordinary_codex_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    create_flag: str,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")

    assert (
        run(
            [create_flag, "project_1234", "--model", "gpt-5.6-luna"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.started == [
        (Path.cwd(), ["--model", "gpt-5.6-luna"]),
    ]
    names = lookup_rodex_session_names(1, database)
    assert names is not None
    assert names.display_name == "project_1234"


def test_codex_short_config_starts_a_managed_interactive_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    launcher = StubLauncher(tmp_path)
    delegator = RecordingCodexDelegator()
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")

    assert (
        run(
            ["-c", 'model="gpt-5.6-luna"'],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            codex_delegator=delegator,
        )
        == 0
    )

    assert launcher.started == [(Path.cwd(), ["-c", 'model="gpt-5.6-luna"'])]
    assert launcher.attached == launcher.configured
    assert delegator.calls == []
    assert database.exists()


@pytest.mark.parametrize(
    "codex_argument",
    ["--create", "--c", "-create", "-d", "--d", "-detach", "--detach"],
)
def test_codex_end_of_options_preserves_rodex_looking_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    codex_argument: str,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    delegator = RecordingCodexDelegator()
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)

    assert (
        run(
            ["exec", "--", codex_argument],
            database_path=database,
            codex_delegator=delegator,
        )
        == 0
    )

    assert delegator.calls == [("/usr/bin/codex", ["exec", "--", codex_argument])]
    assert not database.exists()


def test_rodex_launch_options_are_consumed_only_from_the_command_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delegator = RecordingCodexDelegator()
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    arguments = ["exec", "-d", "--create", "report"]

    assert run(arguments, codex_delegator=delegator) == 0

    assert delegator.calls == [("/usr/bin/codex", arguments)]


def test_explicit_create_can_forward_codex_arguments_after_end_of_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")

    assert (
        run(
            ["_create", "project_1234", "--", "--create"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.started == [(Path.cwd(), ["--create"])]
    names = lookup_rodex_session_names(1, database)
    assert names is not None
    assert names.display_name == "project_1234"


@pytest.mark.parametrize(
    ("arguments", "expected_name"),
    [
        (["_create", "--", "automatic-beluga"], "deliberate-tortoise"),
        (["_create", "project_1234", "--", "automatic-beluga"], "project_1234"),
    ],
)
def test_explicit_create_never_resolves_a_literal_prompt_as_an_existing_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    expected_name: str,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    generated_names = iter(("automatic-beluga", "deliberate-tortoise"))
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: next(generated_names))
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    launcher.observed_codex_session_id = REPLACEMENT_CODEX_SESSION_ID

    assert run(arguments, database_path=database, launcher=launcher) == 0  # type: ignore[arg-type]

    assert launcher.started == [(Path.cwd(), ["automatic-beluga"])]
    assert lookup_rodex_sessions_id_from_a_cool_name("automatic-beluga", database) == 1
    assert lookup_rodex_sessions_id_from_a_cool_name(expected_name, database) == 2


@pytest.mark.parametrize("detach_flag", ["_detach"])
def test_detach_starts_without_attaching_and_prints_compact_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    detach_flag: str,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")

    assert (
        run(
            [detach_flag],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.started == [(Path.cwd(), [])]
    assert launcher.attached == []
    output = capsys.readouterr().out
    payload = json.loads(output)
    assert payload == {
        "status": "running",
        "rodex_session_name": "automatic-beluga",
        "rodex_session_id": str(lookup_rodex_session_id_from_a_rodex_sessions_id(1, database)),
        "codex_session_id": str(CODEX_SESSION_ID),
    }
    assert output == f"{json.dumps(payload, indent=2)}\n"


@pytest.mark.parametrize("detach_flag", ["_detach"])
def test_detach_command_forwards_interactive_codex_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    detach_flag: str,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")

    assert (
        run(
            [detach_flag, "--model", "gpt-5.6-terra"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.attached == []
    assert launcher.started == [(Path.cwd(), ["--model", "gpt-5.6-terra"])]
    assert json.loads(capsys.readouterr().out)["rodex_session_name"] == ("automatic-beluga")


@pytest.mark.parametrize("detach_flag", ["_detach"])
def test_detach_existing_name_resolves_without_attaching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    detach_flag: str,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)

    assert (
        run(
            [detach_flag, "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.started == []
    assert launcher.attached == []
    assert json.loads(capsys.readouterr().out)["rodex_session_name"] == ("automatic-beluga")


def test_detach_separator_keeps_an_existing_session_name_as_literal_codex_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    generated_names = iter(("automatic-beluga", "deliberate-tortoise"))
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: next(generated_names))
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    launcher.observed_codex_session_id = REPLACEMENT_CODEX_SESSION_ID

    assert (
        run(
            ["_detach", "--", "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.started == [(Path.cwd(), ["automatic-beluga"])]
    assert launcher.attached == []
    assert json.loads(capsys.readouterr().out)["rodex_session_name"] == "deliberate-tortoise"
    assert lookup_rodex_sessions_id_from_a_cool_name("automatic-beluga", database) == 1
    assert lookup_rodex_sessions_id_from_a_cool_name("deliberate-tortoise", database) == 2


def test_detach_ended_name_resumes_exact_codex_session_without_attaching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    session = create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "stale.sock",
        tmux_session_name="automatic-beluga",
    )
    launcher = StubLauncher(tmp_path)
    launcher.live = False

    assert (
        run(
            ["_detach", "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    output = json.loads(capsys.readouterr().out)
    assert launcher.started == [(Path.cwd(), ["resume", str(CODEX_SESSION_ID)])]
    assert launcher.analytics_identities == [(session.rodex_session_id, database)]
    tmux_session_name = "automatic-beluga"
    assert launcher.renamed == [(launcher.runtime, tmux_session_name)]
    assert launcher.configured[0].tmux_session_name == tmux_session_name
    assert launcher.attached == []
    assert output == {
        "status": "running",
        "rodex_session_name": "automatic-beluga",
        "rodex_session_id": str(session.rodex_session_id),
        "codex_session_id": str(CODEX_SESSION_ID),
    }


def test_detach_unsaved_name_recovers_identity_without_attaching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    session = create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "stale.sock",
        tmux_session_name="automatic-beluga",
    )
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    launcher.start_error = RodexCodexSessionNotFoundError(
        f"Codex has no saved session for exact identity {CODEX_SESSION_ID}"
    )
    launcher.observed_codex_session_id = REPLACEMENT_CODEX_SESSION_ID

    assert (
        run(
            ["_recover-empty", "automatic-beluga", "--detach"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    output = json.loads(capsys.readouterr().out)
    assert launcher.started == [
        (Path.cwd(), ["resume", str(CODEX_SESSION_ID)]),
        (Path.cwd(), []),
    ]
    assert launcher.analytics_identities == [
        (session.rodex_session_id, database),
        (session.rodex_session_id, database),
    ]
    assert launcher.configured[0].tmux_session_name == "automatic-beluga"
    assert launcher.attached == []
    assert (
        lookup_rodex_session_id_from_a_rodex_sessions_id(session.rodex_sessions_id, database) == session.rodex_session_id
    )
    assert (
        lookup_codex_session_id_from_a_rodex_sessions_id(session.rodex_sessions_id, database)
        == REPLACEMENT_CODEX_SESSION_ID
    )
    assert output == {
        "status": "running",
        "rodex_session_name": "automatic-beluga",
        "rodex_session_id": str(session.rodex_session_id),
        "codex_session_id": str(REPLACEMENT_CODEX_SESSION_ID),
    }


def test_unknown_underscore_command_passes_through_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    delegator = RecordingCodexDelegator()
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    arguments = ["_future-command", "argument"]

    assert run(arguments, codex_delegator=delegator) == 0

    assert delegator.calls == [("/usr/bin/codex", arguments)]


def test_existing_name_wins_over_a_possible_future_codex_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "future-command")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="rodex-token",
        runtime_id=RUNTIME_ID,
    )
    launcher = StubLauncher(tmp_path)
    delegator = RecordingCodexDelegator()

    assert (
        run(
            ["future-command"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            codex_delegator=delegator,
        )
        == 0
    )

    assert delegator.calls == []
    assert launcher.started == []
    assert launcher.attached[0].tmux_session_name == "future-command"
    assert launcher.attached[0].tmux_capability is not None


def test_live_cool_name_argument_renames_configures_and_reattaches_without_starting_codex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr(
        "cool_name.functions.coolname.generate_slug",
        lambda word_count: "automatic-beluga" if word_count == 2 else "unused-name-here",
    )
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="rodex-token",
        runtime_id=RUNTIME_ID,
    )
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr(
        "rodex.cli.shutil.which",
        lambda command: None if command == "codex" else available_prerequisite(command),
    )

    assert (
        run(
            ["automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.started == []
    assert launcher.existing_checks == [LiveTmuxSession(tmp_path / "tmux.sock", "rodex-token", runtime_id=RUNTIME_ID)]
    assert len(launcher.renamed) == 1
    assert launcher.renamed[0][0].tmux_session_name == "rodex-token"
    tmux_session_name = "automatic-beluga"
    assert launcher.renamed[0][1] == tmux_session_name
    assert len(launcher.refreshed_hooks) == 1
    assert launcher.refreshed_hooks[0].tmux_session_name == tmux_session_name
    assert launcher.refreshed_hooks[0].runtime_id == RUNTIME_ID
    assert launcher.refreshed_hooks[0].tmux_capability is not None
    assert launcher.attached == launcher.refreshed_hooks
    tmux_link = lookup_rodex_tmux_session(1, database)
    assert tmux_link is not None
    assert tmux_link.tmux_session_name == tmux_session_name
    assert capsys.readouterr().out == ("Rodex attach [automatic-beluga].\nRodex exited [automatic-beluga].\n")


@pytest.mark.evolutionary_regression
@pytest.mark.parametrize("prefix", [[], ["resume"]], ids=["bare-id", "explicit-resume"])
@pytest.mark.parametrize("selector", [str(CODEX_SESSION_ID), "automatic-beluga", "remarkable-aardvark"])
def test_live_selector_opens_its_registered_rodex_display_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prefix: list[str],
    selector: str,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    """Codex UUID, generated name, and alias converge on the same live identity."""
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    assign_a_user_defined_cool_name("automatic-beluga", "remarkable-aardvark", database, user_identity=executing_user)
    launcher = StubLauncher(tmp_path)

    assert (
        run(
            [*prefix, selector],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.started == []
    assert launcher.persistence_checks == []
    assert len(launcher.attached) == 1
    assert launcher.attached[0].tmux_session_name == "remarkable-aardvark"
    assert launcher.attached[0].runtime_id == RUNTIME_ID
    assert launcher.attached[0].tmux_capability is not None
    assert capsys.readouterr().out == ("Rodex attach [remarkable-aardvark].\nRodex exited [remarkable-aardvark].\n")


@pytest.mark.parametrize("prefix", [[], ["resume"]], ids=["bare-id", "explicit-resume"])
@pytest.mark.parametrize("selector", [str(CODEX_SESSION_ID), "automatic-beluga", "remarkable-aardvark"])
def test_ended_selector_resumes_the_registered_rodex_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prefix: list[str],
    selector: str,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "stale.sock",
        tmux_session_name="automatic-beluga",
    )
    assign_a_user_defined_cool_name("automatic-beluga", "remarkable-aardvark", database, user_identity=executing_user)
    launcher = StubLauncher(tmp_path)
    launcher.live = False

    assert (
        run(
            [*prefix, selector],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.started == [(Path.cwd(), ["resume", str(CODEX_SESSION_ID)])]
    assert launcher.persistence_checks == []
    assert launcher.attached[0].tmux_session_name == "remarkable-aardvark"
    assert lookup_codex_session_id_from_a_rodex_sessions_id(1, database) == CODEX_SESSION_ID
    assert capsys.readouterr().out == ("Rodex attach [remarkable-aardvark].\nRodex exited [remarkable-aardvark].\n")


@pytest.mark.parametrize("prefix", [[], ["resume"]], ids=["bare-id", "explicit-resume"])
def test_persisted_unregistered_codex_uuid_becomes_a_managed_rodex_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prefix: list[str],
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "remarkable-aardvark")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    launcher = StubLauncher(tmp_path)
    launcher.persisted_codex_session_ids.add(REPLACEMENT_CODEX_SESSION_ID)
    launcher.observed_codex_session_id = REPLACEMENT_CODEX_SESSION_ID

    assert (
        run(
            [*prefix, str(REPLACEMENT_CODEX_SESSION_ID)],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.persistence_checks == [REPLACEMENT_CODEX_SESSION_ID]
    assert launcher.started == [(Path.cwd(), ["resume", str(REPLACEMENT_CODEX_SESSION_ID)])]
    assert len(launcher.attached) == 1
    assert launcher.attached[0].tmux_server_socket_path == tmp_path / "tmux.sock"
    assert launcher.attached[0].tmux_session_name == "remarkable-aardvark"
    assert lookup_rodex_sessions_id_from_a_codex_session_id(REPLACEMENT_CODEX_SESSION_ID, database) == 1
    assert capsys.readouterr().out == ("Rodex attach [remarkable-aardvark].\nRodex exited [remarkable-aardvark].\n")


@pytest.mark.parametrize("disappears_after_probe", [False, True])
def test_unmatched_explicit_codex_resume_passes_through_without_creating_an_unrelated_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    disappears_after_probe: bool,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    launcher = StubLauncher(tmp_path)
    if disappears_after_probe:
        launcher.persisted_codex_session_ids.add(REPLACEMENT_CODEX_SESSION_ID)
        launcher.start_error = RodexCodexSessionNotFoundError("history disappeared")
    delegator = RecordingCodexDelegator(returncode=23)

    assert (
        run(
            ["resume", str(REPLACEMENT_CODEX_SESSION_ID)],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            codex_delegator=delegator,
        )
        == 23
    )

    assert launcher.started == (
        [(Path.cwd(), ["resume", str(REPLACEMENT_CODEX_SESSION_ID)])] if disappears_after_probe else []
    )
    assert launcher.attached == []
    assert delegator.calls == [("/usr/bin/codex", ["resume", str(REPLACEMENT_CODEX_SESSION_ID)])]
    if database.exists():
        assert lookup_rodex_sessions_id_from_a_codex_session_id(REPLACEMENT_CODEX_SESSION_ID, database) is None


@pytest.mark.parametrize("selector", ["unknown-name", str(REPLACEMENT_CODEX_SESSION_ID)])
def test_unmatched_explicit_resume_passes_through_without_tmux_or_creating_rodex_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selector: str,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("rodex.cli.shutil.which", lambda command: "/usr/bin/codex" if command == "codex" else None)
    launcher = StubLauncher(tmp_path)
    delegator = RecordingCodexDelegator(returncode=23)
    assert (
        run(
            ["resume", selector],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            codex_delegator=delegator,
        )
        == 23
    )
    assert launcher.started == []
    assert launcher.attached == []
    assert delegator.calls == [("/usr/bin/codex", ["resume", selector])]
    assert not database.exists()


def test_missing_canonical_codex_uuid_becomes_a_managed_initial_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    session_selector = str(REPLACEMENT_CODEX_SESSION_ID)
    launcher = StubLauncher(tmp_path)
    delegator = RecordingCodexDelegator(returncode=23)

    assert (
        run(
            [session_selector],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            codex_delegator=delegator,
        )
        == 0
    )

    assert launcher.persistence_checks == [REPLACEMENT_CODEX_SESSION_ID]
    assert launcher.started == [(Path.cwd(), [session_selector])]
    assert launcher.attached == launcher.configured
    assert database.exists()
    assert delegator.calls == []


def test_noncanonical_codex_uuid_spelling_becomes_a_managed_initial_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    delegator = RecordingCodexDelegator(returncode=23)

    assert (
        run(
            [CODEX_SESSION_ID.hex],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            codex_delegator=delegator,
        )
        == 0
    )

    assert launcher.persistence_checks == []
    assert launcher.started == [(Path.cwd(), [CODEX_SESSION_ID.hex])]
    assert launcher.attached == launcher.configured
    assert database.exists()
    assert delegator.calls == []


def test_ended_cool_name_argument_transparently_resumes_its_codex_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr(
        "cool_name.functions.coolname.generate_slug",
        lambda word_count: "automatic-beluga" if word_count == 2 else "unused-name-here",
    )
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "stale.sock",
        tmux_session_name="automatic-beluga",
    )
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)

    assert (
        run(
            ["automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.started == [(Path.cwd(), ["resume", str(CODEX_SESSION_ID)])]
    tmux_session_name = "automatic-beluga"
    assert launcher.renamed == [(launcher.runtime, tmux_session_name)]
    assert launcher.attached[0].tmux_session_name == tmux_session_name
    tmux_link = lookup_rodex_tmux_session(1, database)
    assert tmux_link is not None
    assert tmux_link.tmux_server_socket_path == str(launcher.runtime.tmux_server_socket_path)
    assert tmux_link.tmux_session_name == tmux_session_name
    assert capsys.readouterr().out == ("Rodex attach [automatic-beluga].\nRodex exited [automatic-beluga].\n")


def test_concurrent_ended_session_opens_start_only_one_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    session = create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "stale.sock",
        tmux_session_name="automatic-beluga",
    )
    registry_id = lookup_rodex_registry_id(database)
    state_lock = Lock()
    live_name: list[str | None] = [None]
    start_calls = 0
    first_start_entered = Event()
    allow_first_start = Event()
    second_attempt_entered = Event()
    second_finished = Event()

    class ConcurrentResumeLauncher(StubLauncher):
        def __init__(self, *, first: bool) -> None:
            super().__init__(tmp_path)
            self.first = first
            self.control = replace(
                self.control,
                rodex_session_id=session.rodex_session_id,
                rodex_registry_id=registry_id,
                registration_state="registered",
            )

        def session_exists(self, runtime: LiveTmuxSession) -> bool:
            with state_lock:
                return runtime.tmux_session_name == live_name[0]

        def list_session_names(self, _socket_path: Path) -> tuple[str, ...]:
            with state_lock:
                return () if live_name[0] is None else (live_name[0],)

        def start(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
            nonlocal start_calls
            with state_lock:
                start_calls += 1
            if self.first:
                first_start_entered.set()
                assert allow_first_start.wait(5)
            with state_lock:
                live_name[0] = self.runtime.tmux_session_name
            return self.runtime, CODEX_SESSION_ID

        def rename(self, runtime: LiveTmuxSession, tmux_session_name: str) -> LiveTmuxSession:
            renamed = super().rename(runtime, tmux_session_name)
            with state_lock:
                live_name[0] = tmux_session_name
            return renamed

    errors: list[BaseException] = []
    first_launcher = ConcurrentResumeLauncher(first=True)
    second_launcher = ConcurrentResumeLauncher(first=False)

    def open_session(launcher: ConcurrentResumeLauncher, *, second: bool) -> None:
        if second:
            second_attempt_entered.set()
        try:
            run(["automatic-beluga"], database_path=database, launcher=launcher)
        except BaseException as error:
            errors.append(error)
        finally:
            if second:
                second_finished.set()

    first_thread = Thread(target=open_session, args=(first_launcher,), kwargs={"second": False})
    second_thread = Thread(
        target=open_session,
        args=(second_launcher,),
        kwargs={"second": True},
    )
    first_thread.start()
    assert first_start_entered.wait(5), errors
    second_thread.start()
    assert second_attempt_entered.wait(5)
    try:
        second_was_serialized = not second_finished.wait(0.25)
    finally:
        allow_first_start.set()
    first_thread.join(5)
    second_thread.join(5)

    assert second_was_serialized
    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert errors == []
    assert start_calls == 1
    assert first_launcher.attached
    assert second_launcher.attached
    lock_path = tmp_path / f".rodex.sqlite3.session-{session.rodex_session_id}.lock"
    assert lock_path.stat().st_mode & 0o777 == 0o600


def test_named_session_transition_lock_rejects_a_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    session = create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "stale.sock",
        tmux_session_name="automatic-beluga",
    )
    lock_target = tmp_path / "lock-target"
    lock_target.touch()
    (tmp_path / f".rodex.sqlite3.session-{session.rodex_session_id}.lock").symlink_to(lock_target)
    launcher = StubLauncher(tmp_path)

    with pytest.raises(OSError):
        run(["automatic-beluga"], database_path=database, launcher=launcher)

    assert launcher.attached == []


@pytest.mark.parametrize("prefix", [[], ["resume"], ["_detach"]])
@pytest.mark.parametrize("selector", [str(CODEX_SESSION_ID), "automatic-beluga"])
def test_missing_thread_never_implies_permission_to_replace_it(tmp_path, monkeypatch, prefix, selector):
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        tmux_server_socket_path=tmp_path / "stale.sock",
        tmux_session_name="automatic-beluga",
    )
    before = lookup_rodex_runtime_registration(1, database)
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    launcher.start_error = RodexCodexSessionNotFoundError("missing in this home")
    with pytest.raises(RodexLaunchError, match=r"CODEX_HOME.*_recover-empty"):
        run([*prefix, selector], database_path=database, launcher=launcher)
    assert launcher.started == [(Path.cwd(), ["resume", str(CODEX_SESSION_ID)])]
    assert lookup_rodex_runtime_registration(1, database) == before


@pytest.mark.parametrize("args", [[], ["missing"], [str(CODEX_SESSION_ID)], ["missing", "wrong"]])
def test_empty_recovery_never_treats_unresolved_arguments_as_a_prompt(tmp_path, monkeypatch, args):
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    launcher = StubLauncher(tmp_path)
    database = tmp_path / "unused.sqlite3"
    with pytest.raises(RodexLaunchError):
        run(["_recover-empty", *args], database_path=database, launcher=launcher)
    assert launcher.started == []
    assert not database.exists()


def test_unsaved_codex_session_starts_fresh_and_relinks_the_rodex_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    session = create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "stale.sock",
        tmux_session_name="automatic-beluga",
    )
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    launcher.start_error = RodexCodexSessionNotFoundError(
        f"Codex has no saved session for exact identity {CODEX_SESSION_ID}"
    )
    launcher.observed_codex_session_id = REPLACEMENT_CODEX_SESSION_ID

    assert (
        run(
            ["_recover-empty", "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )
        == 0
    )

    assert (
        lookup_rodex_session_id_from_a_rodex_sessions_id(session.rodex_sessions_id, database) == session.rodex_session_id
    )
    assert (
        lookup_codex_session_id_from_a_rodex_sessions_id(session.rodex_sessions_id, database)
        == REPLACEMENT_CODEX_SESSION_ID
    )
    assert launcher.started == [
        (Path.cwd(), ["resume", str(CODEX_SESSION_ID)]),
        (Path.cwd(), []),
    ]
    tmux_session_name = "automatic-beluga"
    assert launcher.renamed == [(launcher.runtime, tmux_session_name)]
    assert launcher.configured[0].tmux_session_name == tmux_session_name
    assert launcher.attached == launcher.configured
    assert launcher.stopped == []
    tmux_link = lookup_rodex_tmux_session(session.rodex_sessions_id, database)
    assert tmux_link is not None
    assert tmux_link.tmux_server_socket_path == str(launcher.runtime.tmux_server_socket_path)
    captured = capsys.readouterr()
    assert captured.out == ("Rodex attach [automatic-beluga].\nRodex exited [automatic-beluga].\n")
    assert str(CODEX_SESSION_ID) in captured.err and str(REPLACEMENT_CODEX_SESSION_ID) in captured.err


def test_non_missing_history_resume_failure_does_not_start_a_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "stale.sock",
        tmux_session_name="automatic-beluga",
    )
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    launcher.start_error = RodexRuntimeError("Codex transport failed")
    recorded_tmux = lookup_rodex_tmux_session(1, database)

    with pytest.raises(RodexLaunchError, match="Codex transport failed"):
        run(
            ["automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )

    assert lookup_codex_session_id_from_a_rodex_sessions_id(1, database) == CODEX_SESSION_ID
    assert lookup_rodex_tmux_session(1, database) == recorded_tmux
    assert launcher.started == [(Path.cwd(), ["resume", str(CODEX_SESSION_ID)])]


def test_unsaved_session_remains_linked_to_the_stored_codex_session_id_if_recovery_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "stale.sock",
        tmux_session_name="automatic-beluga",
    )
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    launcher.start_errors = [
        RodexCodexSessionNotFoundError(f"Codex has no saved session for exact identity {CODEX_SESSION_ID}"),
        RodexRuntimeError("fresh Codex startup failed"),
    ]
    recorded_tmux = lookup_rodex_tmux_session(1, database)

    with pytest.raises(RodexLaunchError, match="replacement Codex runtime") as raised:
        run(
            ["_recover-empty", "automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )

    assert "fresh Codex startup failed" in str(raised.value)
    assert lookup_codex_session_id_from_a_rodex_sessions_id(1, database) == CODEX_SESSION_ID
    assert lookup_rodex_tmux_session(1, database) == recorded_tmux
    assert launcher.started == [
        (Path.cwd(), ["resume", str(CODEX_SESSION_ID)]),
        (Path.cwd(), []),
    ]
    assert launcher.renamed == []
    assert launcher.configured == []
    assert launcher.attached == []


@pytest.mark.parametrize("lookup_name", ["black-sawfly", "work"])
def test_either_name_route_reconciles_tmux_with_the_current_display_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    lookup_name: str,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    recorded_tmux_name = "black-sawfly"
    monkeypatch.setattr(
        "cool_name.functions.coolname.generate_slug",
        lambda _word_count: "black-sawfly",
    )
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name=recorded_tmux_name,
        runtime_id=RUNTIME_ID,
    )
    assign_a_user_defined_cool_name("black-sawfly", "work", database, user_identity=executing_user)
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr(
        "rodex.cli.shutil.which",
        lambda command: None if command == "codex" else available_prerequisite(command),
    )

    assert run([lookup_name], database_path=database, launcher=launcher) == 0  # type: ignore[arg-type]

    tmux_session_name = "work"
    assert len(launcher.renamed) == 1
    assert launcher.renamed[0][0].tmux_session_name == recorded_tmux_name
    assert launcher.renamed[0][0].runtime_id == RUNTIME_ID
    assert launcher.renamed[0][0].tmux_capability is not None
    assert launcher.renamed[0][1] == tmux_session_name
    assert len(launcher.refreshed_hooks) == 1
    assert launcher.refreshed_hooks[0].tmux_session_name == tmux_session_name
    assert launcher.refreshed_hooks[0].runtime_id == RUNTIME_ID
    assert launcher.refreshed_hooks[0].tmux_capability is not None
    tmux_link = lookup_rodex_tmux_session(1, database)
    assert tmux_link is not None
    assert tmux_link.tmux_session_name == tmux_session_name
    assert capsys.readouterr().out == ("Rodex attach [work].\nRodex exited [work].\n")


@pytest.mark.parametrize("command", ["_alias"])
@pytest.mark.parametrize("force_flag", ["--force"])
def test_alias_command_accepts_force_without_starting_codex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    force_flag: str,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr(
        "cool_name.functions.coolname.generate_slug",
        lambda _word_count: "black-sawfly",
    )
    monkeypatch.setattr(
        "rodex.cli.shutil.which",
        lambda name: None if name == "codex" else available_prerequisite(name),
    )
    session = create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="black-sawfly",
        runtime_id=RUNTIME_ID,
    )
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()

    assert (
        run(
            [command, "black-sawfly", "first"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=control,  # type: ignore[arg-type]
        )
        == 0
    )
    assert (
        run(
            [command, force_flag, "black-sawfly", "replacement"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=control,  # type: ignore[arg-type]
        )
        == 0
    )

    assert launcher.started == []
    assert [name for _, name in launcher.renamed] == [
        "first",
        "replacement",
    ]
    assert launcher.refreshed_hooks[-1].tmux_session_name == "replacement"
    tmux_link = lookup_rodex_tmux_session(1, database)
    assert tmux_link is not None
    assert tmux_link.tmux_session_name == "replacement"
    assert [prompt for _live_control, prompt in control.started] == [
        (f"RODEX_AUTO_INFO: Rodex session {session.rodex_session_id} is now named 'first'."),
        (f"RODEX_AUTO_INFO: Rodex session {session.rodex_session_id} is now named 'replacement'."),
    ]
    assert capsys.readouterr().out == ("Rodex alias [first].\nRodex alias [replacement].\n")


def test_alias_does_not_send_auto_info_when_the_session_is_not_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "black-sawfly")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="black-sawfly",
    )
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    control = StubControlClient()

    assert (
        run(
            ["_alias", "black-sawfly", "work"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=control,  # type: ignore[arg-type]
        )
        == 0
    )

    assert control.started == []
    assert control.steered == []


def test_alias_does_not_send_auto_info_when_the_display_name_is_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "black-sawfly")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="black-sawfly",
    )
    assign_a_user_defined_cool_name(
        "black-sawfly",
        "work",
        database,
        user_identity=executing_user,
        renamed_tmux_session_name="work",
    )
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()

    assert (
        run(
            ["_alias", "work", "work"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=control,  # type: ignore[arg-type]
        )
        == 0
    )

    assert control.started == []
    assert control.steered == []


def test_alias_reports_auto_info_failure_without_rolling_back_the_new_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "black-sawfly")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="black-sawfly",
        runtime_id=RUNTIME_ID,
    )
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()
    control.start_error = RodexControlError("delivery unavailable")

    with pytest.raises(
        RodexLaunchError,
        match=r"name changed to 'work'.*RODEX_AUTO_INFO delivery failed",
    ):
        run(
            ["_alias", "black-sawfly", "work"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=control,  # type: ignore[arg-type]
        )

    names = lookup_rodex_session_names(1, database)
    assert names is not None
    assert names.display_name == "work"
    tmux_link = lookup_rodex_tmux_session(1, database)
    assert tmux_link is not None
    assert tmux_link.tmux_session_name == "work"


def test_alias_replacement_without_force_is_reported_on_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    state_home = tmp_path / "state"
    database = state_home / "rodex" / "rodex-v22.sqlite3"
    monkeypatch.setattr(
        "cool_name.functions.coolname.generate_slug",
        lambda _word_count: "black-sawfly",
    )
    monkeypatch.setattr(
        "rodex.cli.shutil.which",
        lambda name: None if name == "codex" else available_prerequisite(name),
    )
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="black-sawfly",
    )
    assign_a_user_defined_cool_name("black-sawfly", "first", database, user_identity=executing_user)
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setattr(sys, "argv", ["rodex", "_alias", "black-sawfly", "replacement"])

    with pytest.raises(SystemExit) as raised:
        main()

    assert raised.value.code == 1
    assert "use --force" in capsys.readouterr().err


@pytest.mark.parametrize("unsupported_force", ["-f", "--f", "-force"])
def test_alias_rejects_removed_force_spellings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unsupported_force: str,
) -> None:
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)

    with pytest.raises(RodexLaunchError, match="unknown alias option"):
        run(
            ["_alias", unsupported_force, "session", "replacement"],
            database_path=tmp_path / "rodex.sqlite3",
            launcher=launcher,  # type: ignore[arg-type]
        )


def test_empty_alias_is_a_concise_stderr_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    executing_user: RodexSessionsUserIdentity,
) -> None:
    state_home = tmp_path / "state"
    database = state_home / "rodex" / "rodex-v22.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _word_count: "safe-name")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="safe-name",
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setattr(sys, "argv", ["rodex", "_alias", "safe-name", ""])

    with pytest.raises(SystemExit) as raised:
        main()

    assert raised.value.code == 1
    error_output = capsys.readouterr().err
    assert error_output.startswith("rodex: ")
    assert "non-empty" in error_output
    assert "Traceback" not in error_output


def test_sqlite_operational_error_is_a_concise_stderr_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "rodex.cli.run",
        lambda: (_ for _ in ()).throw(sqlite3.OperationalError("database unavailable")),
    )

    with pytest.raises(SystemExit) as raised:
        main()

    assert raised.value.code == 1
    assert capsys.readouterr().err == "rodex: database unavailable\n"


def test_daemon_error_is_a_concise_stderr_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "rodex.cli.run",
        lambda: (_ for _ in ()).throw(
            RodexDaemonError("shared Rodex daemon implementation does not match the current code")
        ),
    )

    with pytest.raises(SystemExit) as raised:
        main()

    assert raised.value.code == 1
    assert capsys.readouterr().err == ("rodex: shared Rodex daemon implementation does not match the current code\n")


def test_app_server_version_error_is_a_concise_stderr_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "rodex.cli.run",
        lambda: (_ for _ in ()).throw(
            RodexAppServerVersionError("exact control requires Codex App Server 0.151.0 or newer")
        ),
    )

    with pytest.raises(SystemExit) as raised:
        main()

    assert raised.value.code == 1
    assert capsys.readouterr().err == "rodex: exact control requires Codex App Server 0.151.0 or newer\n"


def test_missing_executable_retains_command_not_found_exit_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "rodex.cli.run",
        lambda: (_ for _ in ()).throw(RodexExecutableNotFoundError("tmux executable was not found: tmux")),
    )

    with pytest.raises(SystemExit) as raised:
        main()

    assert raised.value.code == 127
    assert "tmux executable" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["_running"])
def test_running_commands_show_only_the_current_users_live_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    executing_user: RodexSessionsUserIdentity,
    foreign_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr(
        "cool_name.functions.coolname.generate_slug",
        lambda _word_count: "black-sawfly",
    )
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "dna.sock",
        tmux_session_name="black-sawfly",
    )
    record_a_rodex_session_runtime_resume(
        1,
        tmp_path / "dna.sock",
        "black-sawfly",
        database,
        runtime_id=RUNTIME_ID,
        codex_session_id=CODEX_SESSION_ID,
        expected_previous_runtime_id=None,
    )
    monkeypatch.setattr(
        "cool_name.functions.coolname.generate_slug",
        lambda _word_count: "silver-otter",
    )
    create_a_rodex_session(
        database,
        codex_session_id=uuid.UUID(int=CODEX_SESSION_ID.int + 1),
        user_identity=foreign_user,
        tmux_server_socket_path=tmp_path / "other.sock",
        tmux_session_name="silver-otter",
    )
    assign_a_user_defined_cool_name("black-sawfly", "work", database, user_identity=executing_user)
    monkeypatch.setattr(
        "rodex.cli.shutil.which",
        lambda name: None if name == "codex" else available_prerequisite(name),
    )
    launcher = StubLauncher(tmp_path)

    assert run([command], database_path=database, launcher=launcher) == 0  # type: ignore[arg-type]

    assert launcher.started == []
    assert launcher.existing_checks == [LiveTmuxSession(tmp_path / "dna.sock", "black-sawfly")]
    output = capsys.readouterr().out
    assert output == "Rodex running: 1.\nRodex running [work].\n"
    assert "black-sawfly" not in output
    assert "silver-otter" not in output


@pytest.mark.parametrize("arguments", [[], ["_create"]], ids=["bare", "explicit"])
def test_new_launch_cleans_up_the_renamed_runtime_when_persistence_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    database = tmp_path / "rodex.sqlite3"
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _word_count: "safe-name")
    monkeypatch.setattr(
        "rodex.managed_session_lifecycle.update_rodex_tmux_session_name",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("persist failed")),
    )

    with pytest.raises(RuntimeError, match="persist failed"):
        run(arguments, database_path=database, launcher=launcher)  # type: ignore[arg-type]

    tmux_session_name = "safe-name"
    assert launcher.renamed == [(launcher.runtime, tmux_session_name)]
    assert launcher.stopped == [(replace(launcher.runtime, tmux_session_name=tmux_session_name), False)]
    assert launcher.attached == []


def test_live_reattach_restores_the_recorded_name_when_persistence_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _word_count: "safe-name")
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="rodex-token",
        runtime_id=RUNTIME_ID,
    )
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr(
        "rodex.managed_session_lifecycle.update_rodex_tmux_session_name",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("persist failed")),
    )

    with pytest.raises(RuntimeError, match="persist failed"):
        run(["safe-name"], database_path=database, launcher=launcher)  # type: ignore[arg-type]

    assert [name for _, name in launcher.renamed] == [
        "safe-name",
        "rodex-token",
    ]
    tmux_link = lookup_rodex_tmux_session(1, database)
    assert tmux_link is not None
    assert tmux_link.tmux_session_name == "rodex-token"
    assert launcher.attached == []


def test_alias_rename_failure_preserves_the_previous_name_everywhere(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _word_count: "safe-name")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="safe-name",
        runtime_id=RUNTIME_ID,
    )
    launcher = StubLauncher(tmp_path)
    control = StubControlClient()
    assert (
        run(
            ["_alias", "safe-name", "first"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=control,  # type: ignore[arg-type]
        )
        == 0
    )

    def fail_rename(*args: object, **kwargs: object) -> LiveTmuxSession:
        raise RodexRuntimeError("rename failed")

    monkeypatch.setattr(launcher, "rename", fail_rename)
    with pytest.raises(RodexRuntimeError, match="rename failed"):
        run(
            ["_alias", "--force", "safe-name", "replacement"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
            control_client=control,  # type: ignore[arg-type]
        )

    names = lookup_rodex_session_names(1, database)
    assert names is not None
    assert names.display_name == "first"
    assert lookup_rodex_sessions_id_from_a_cool_name("replacement", database) is None
    tmux_link = lookup_rodex_tmux_session(1, database)
    assert tmux_link is not None
    assert tmux_link.tmux_session_name == "first"


def test_alias_database_failure_renames_tmux_back_and_leaves_no_alias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _word_count: "safe-name")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="safe-name",
        runtime_id=RUNTIME_ID,
    )
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr(
        "rodex_registry.lifecycle.reserve_specific_cool_name",
        lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("database failed")),
    )

    with pytest.raises(sqlite3.OperationalError, match="database failed"):
        run(
            ["_alias", "safe-name", "work"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )

    assert [name for _, name in launcher.renamed] == [
        "work",
        "safe-name",
    ]
    names = lookup_rodex_session_names(1, database)
    assert names is not None
    assert names.user_defined_cool_name is None
    assert lookup_rodex_sessions_id_from_a_cool_name("work", database) is None
    tmux_link = lookup_rodex_tmux_session(1, database)
    assert tmux_link is not None
    assert tmux_link.tmux_session_name == "safe-name"


def test_concurrent_alias_commands_serialize_across_tmux_and_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executing_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _word_count: "safe-name")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    session = create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=executing_user,
        tmux_server_socket_path=tmp_path / "tmux.sock",
        tmux_session_name="safe-name",
        runtime_id=RUNTIME_ID,
    )
    registry_id = lookup_rodex_registry_id(database)
    state_lock = Lock()
    live_name = ["safe-name"]
    first_rename_started = Event()
    allow_first_commit = Event()
    second_attempt_started = Event()
    second_finished = Event()

    class ConcurrentAliasLauncher:
        def __init__(self, *, pause_after_rename: bool) -> None:
            self.pause_after_rename = pause_after_rename

        def session_exists(self, runtime: LiveTmuxSession) -> bool:
            with state_lock:
                return runtime.tmux_session_name == live_name[0]

        def rename(self, runtime: LiveTmuxSession, tmux_session_name: str) -> LiveTmuxSession:
            with state_lock:
                assert runtime.tmux_session_name == live_name[0]
                live_name[0] = tmux_session_name
            if self.pause_after_rename:
                first_rename_started.set()
                assert allow_first_commit.wait(5)
            return replace(runtime, tmux_session_name=tmux_session_name)

        def initialise_session_ui(self, runtime: LiveTmuxSession) -> None:
            return None

        def refresh_shared_tmux_coordination(self, runtime: LiveTmuxSession) -> None:
            return None

        def discover_runtime_control(self, _runtime: LiveTmuxSession) -> LiveRodexControl:
            return LiveRodexControl(
                tmp_path / "proxy.sock",
                tmp_path / "events.sock",
                CODEX_SESSION_ID,
                session.rodex_session_id,
                registry_id,
                "registered",
                RUNTIME_ID,
                TmuxSessionCapability(
                    tmp_path / "tmux.sock",
                    "0123456789abcdef0123456789abcdef",
                    "$0",
                    "%0",
                    RUNTIME_ID,
                    session.rodex_session_id,
                    registry_id,
                    session.rodex_sessions_id,
                    CODEX_SESSION_ID,
                ),
            )

    first_errors: list[BaseException] = []
    second_errors: list[BaseException] = []
    control = StubControlClient()

    def assign_name(
        name: str,
        launcher: ConcurrentAliasLauncher,
        errors: list[BaseException],
        finished: Event | None = None,
    ) -> None:
        try:
            run(
                ["_alias", "safe-name", name],
                database_path=database,
                launcher=launcher,  # type: ignore[arg-type]
                control_client=control,  # type: ignore[arg-type]
            )
        except BaseException as error:
            errors.append(error)
        finally:
            if finished is not None:
                finished.set()

    first_thread = Thread(
        target=assign_name,
        args=("first", ConcurrentAliasLauncher(pause_after_rename=True), first_errors),
    )
    second_thread = Thread(
        target=assign_name,
        args=(
            "second",
            ConcurrentAliasLauncher(pause_after_rename=False),
            second_errors,
            second_finished,
        ),
    )

    def observe_assignment_attempt(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        if current_thread() is second_thread:
            second_attempt_started.set()
        return open_a_user_defined_cool_name_assignment(*args, **kwargs)

    monkeypatch.setattr(
        "rodex.exact_turn_mutation.open_a_user_defined_cool_name_assignment",
        observe_assignment_attempt,
    )
    first_thread.start()
    assert first_rename_started.wait(5), first_errors
    second_thread.start()
    try:
        second_was_serialized = not second_finished.wait(0.25)
    finally:
        allow_first_commit.set()
    assert second_was_serialized
    assert second_attempt_started.wait(5)
    first_thread.join(5)
    second_thread.join(5)

    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert first_errors == []
    assert len(second_errors) == 1
    assert isinstance(second_errors[0], RodexSessionError)
    assert "use --force" in str(second_errors[0])
    names = lookup_rodex_session_names(1, database)
    assert names is not None
    assert names.display_name == "first"
    tmux_link = lookup_rodex_tmux_session(1, database)
    assert tmux_link is not None
    assert tmux_link.tmux_session_name == "first"
    assert live_name == ["first"]
    assert [prompt for _live_control, prompt in control.started] == [
        (f"RODEX_AUTO_INFO: Rodex session {session.rodex_session_id} is now named 'first'.")
    ]


def test_named_open_rejects_a_session_owned_by_another_posix_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    foreign_user: RodexSessionsUserIdentity,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _word_count: "other-work")
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        user_identity=foreign_user,
        tmux_server_socket_path=tmp_path / "other.sock",
        tmux_session_name="other-work",
    )
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    launcher = StubLauncher(tmp_path)

    with pytest.raises(RodexSessionError, match="not owned"):
        run(["other-work"], database_path=database, launcher=launcher)  # type: ignore[arg-type]

    assert launcher.started == []
    assert launcher.existing_checks == []
    assert launcher.attached == []


def test_resume_stops_new_runtime_if_codex_reports_a_different_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr(
        "cool_name.functions.coolname.generate_slug",
        lambda word_count: "automatic-beluga" if word_count == 2 else "unused-name-here",
    )
    create_a_rodex_session(
        database,
        codex_session_id=CODEX_SESSION_ID,
        tmux_server_socket_path=tmp_path / "stale.sock",
        tmux_session_name="automatic-beluga",
    )
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    launcher.observed_codex_session_id = uuid.UUID(int=CODEX_SESSION_ID.int + 1)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)

    with pytest.raises(RodexLaunchError, match="unexpected session"):
        run(
            ["automatic-beluga"],
            database_path=database,
            launcher=launcher,  # type: ignore[arg-type]
        )

    assert launcher.stopped == [(launcher.runtime, False)]
    assert lookup_codex_session_id_from_a_rodex_sessions_id(1, database) == CODEX_SESSION_ID
    tmux_link = lookup_rodex_tmux_session(1, database)
    assert tmux_link is not None
    assert tmux_link.tmux_server_socket_path == str(tmp_path / "stale.sock")
    assert launcher.renamed == []
    assert launcher.configured == []
    assert launcher.attached == []


@pytest.mark.parametrize(
    ("missing", "message"),
    [("codex", "Codex executable"), ("tmux", "tmux executable")],
)
@pytest.mark.parametrize("arguments", [[], ["_create"]], ids=["bare", "explicit"])
def test_run_does_not_create_a_session_when_a_prerequisite_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
    message: str,
    arguments: list[str],
) -> None:
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr(
        "rodex.cli.shutil.which",
        lambda command: None if command == missing else f"/usr/bin/{command}",
    )

    with pytest.raises(RodexLaunchError, match=message):
        run(arguments, database_path=database)

    assert not database.exists()


@pytest.mark.parametrize("arguments", [[], ["_create"]], ids=["bare", "explicit"])
def test_database_failure_stops_the_unregistered_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr(
        "rodex.managed_session_lifecycle.create_a_rodex_session",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("database failed")),
    )

    with pytest.raises(RuntimeError, match="database failed"):
        run(
            arguments,
            database_path=tmp_path / "db.sqlite3",
            launcher=launcher,  # type: ignore[arg-type]
        )

    assert launcher.stopped == [(launcher.runtime, False)]
    assert launcher.attached == []


def test_cleanup_failure_does_not_replace_the_causal_transition_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr(
        "rodex.managed_session_lifecycle.create_a_rodex_session",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("database failed")),
    )
    monkeypatch.setattr(
        launcher,
        "stop",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RodexRuntimeError("cleanup capability changed")),
    )

    with pytest.raises(RuntimeError, match="database failed") as raised:
        run(
            ["_create"],
            database_path=tmp_path / "db.sqlite3",
            launcher=launcher,  # type: ignore[arg-type]
        )

    assert raised.value.__notes__ == ["tmux cleanup also failed: cleanup capability changed"]


def test_registration_confirmation_failure_stops_the_pending_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = StubLauncher(tmp_path)
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr(
        launcher,
        "confirm_runtime_registration",
        lambda _runtime, _session_id, **_identity: (_ for _ in ()).throw(RodexRuntimeError("confirm failed")),
    )

    with pytest.raises(RodexRuntimeError, match="confirm failed"):
        run(
            ["_create"],
            database_path=tmp_path / "rodex.sqlite3",
            launcher=launcher,  # type: ignore[arg-type]
        )

    assert launcher.configured == []
    assert len(launcher.stopped) == 1
    assert launcher.stopped[0][1] is False
    assert launcher.attached == []


def test_project_root_launcher_is_executable_and_uses_the_sealed_entrypoint() -> None:
    project_root = Path(__file__).parents[1]
    launcher = project_root / "rodex"

    assert os.access(launcher, os.X_OK)
    contents = launcher.read_text(encoding="utf-8")
    assert 'exec "$RODEX_ENTRYPOINT" "$@"' in contents
    assert "uv run" not in contents


def test_main_prints_actionable_multiline_resume_guidance(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "rodex.cli.run",
        lambda: (_ for _ in ()).throw(
            RodexSessionError("Codex session already belongs to Rodex sturdy-warthog.\nResume with: rodex sturdy-warthog")
        ),
    )

    with pytest.raises(SystemExit) as raised:
        main()

    assert raised.value.code == 1
    assert capsys.readouterr().err == (
        "rodex: Codex session already belongs to Rodex sturdy-warthog.\nResume with: rodex sturdy-warthog\n"
    )


@pytest.mark.parametrize("prefix", [[], ["resume"], ["_detach"]])
def test_retained_runtime_upgrade_uses_exact_resume_and_original_workspace(
    tmp_path, monkeypatch, prefix, executing_user: RodexSessionsUserIdentity
):
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    workspace = tmp_path / "original-workspace"
    workspace.mkdir()
    launcher = StubLauncher(tmp_path)
    stopped = []

    def stop(old_database):
        assert old_database == database
        assert lookup_rodex_runtime_registration(1, database).runtime_id == RUNTIME_ID
        stopped.append(RUNTIME_ID)
        return workspace

    monkeypatch.setattr(launcher, "prepare_runtime_upgrade", lambda _runtime: SimpleNamespace(stop=stop))
    assert run([*prefix, "automatic-beluga"], database_path=database, launcher=launcher) == 0
    assert stopped == [RUNTIME_ID]
    assert launcher.started == [(workspace, ["resume", str(CODEX_SESSION_ID)])]
    assert launcher.reconciled == []
    assert len(launcher.configured) == 1
    assert lookup_rodex_runtime_registration(1, database).runtime_id == launcher.started_runtime_ids[0] != RUNTIME_ID
    assert lookup_codex_session_id_from_a_rodex_sessions_id(1, database) == CODEX_SESSION_ID


def test_busy_upgrade_reports_stderr_and_never_replaces_the_runtime(
    tmp_path, monkeypatch, capsys, executing_user: RodexSessionsUserIdentity
):
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)

    def stop(_database):
        raise RodexLaunchError(
            "Session 'automatic-beluga' is still working on an older Rodex version.\n"
            "Upgrading would interrupt its work. Wait until it is idle, then run: rodex automatic-beluga\n"
            "Reconnect without upgrading: rodex automatic-beluga --force-old"
        )

    monkeypatch.setattr(launcher, "prepare_runtime_upgrade", lambda _runtime: SimpleNamespace(stop=stop))
    monkeypatch.setattr(cli_module, "run", lambda: run(["automatic-beluga"], database_path=database, launcher=launcher))
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "Upgrading would interrupt its work" in output.err
    assert "rodex automatic-beluga --force-old" in output.err
    assert launcher.started == launcher.stopped == launcher.reconciled == launcher.attached == []
    assert lookup_rodex_runtime_registration(1, database).runtime_id == RUNTIME_ID


@pytest.mark.parametrize("selector", ["automatic-beluga", str(CODEX_SESSION_ID)])
@pytest.mark.parametrize("prefix", [[], ["resume"]])
def test_force_old_attaches_unchanged_after_releasing_session_lock_without_codex_preflight(
    tmp_path,
    monkeypatch,
    selector,
    prefix,
    executing_user: RodexSessionsUserIdentity,
):
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr(
        "rodex.cli.shutil.which", lambda binary: None if binary == "codex" else available_prerequisite(binary)
    )
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    lock_held = False
    real_lock = managed_lifecycle_module.session_transition_lock
    attachments = []

    @contextmanager
    def track_lock(*arguments):
        nonlocal lock_held
        with real_lock(*arguments):
            lock_held = True
            try:
                yield
            finally:
                lock_held = False

    def attach(old_database):
        assert not lock_held
        assert old_database == database
        assert lookup_rodex_runtime_registration(1, database).runtime_id == RUNTIME_ID
        attachments.append(RUNTIME_ID)
        return "detach"

    monkeypatch.setattr(managed_lifecycle_module, "session_transition_lock", track_lock)
    monkeypatch.setattr(launcher, "prepare_runtime_upgrade", lambda _runtime: SimpleNamespace(attach=attach))
    assert run([*prefix, selector, "--force-old"], database_path=database, launcher=launcher) == 0
    assert attachments == [RUNTIME_ID]
    assert launcher.started == launcher.stopped == launcher.reconciled == launcher.attached == launcher.configured == []
    assert lookup_rodex_runtime_registration(1, database).runtime_id == RUNTIME_ID
    assert lookup_codex_session_id_from_a_rodex_sessions_id(1, database) == CODEX_SESSION_ID


@pytest.mark.parametrize("prefix", [[], ["resume"], ["_detach"]])
def test_missing_upgrade_receipt_reopens_existing_runtime_after_releasing_lock(
    tmp_path, monkeypatch, capsys, prefix, executing_user: RodexSessionsUserIdentity
):
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    lock_held = False
    real_lock = managed_lifecycle_module.session_transition_lock
    attachments = []

    @contextmanager
    def track_lock(*arguments):
        nonlocal lock_held
        with real_lock(*arguments):
            lock_held = True
            try:
                yield
            finally:
                lock_held = False

    def stop(old_database):
        assert lock_held
        assert old_database == database
        return None  # Authenticated missing-process-receipt result, before stop.

    def attach(old_database):
        assert not lock_held
        assert old_database == database
        attachments.append(RUNTIME_ID)
        return "detach"

    monkeypatch.setattr(managed_lifecycle_module, "session_transition_lock", track_lock)
    monkeypatch.setattr(launcher, "prepare_runtime_upgrade", lambda _runtime: SimpleNamespace(stop=stop, attach=attach))
    assert run([*prefix, "automatic-beluga"], database_path=database, launcher=launcher) == 0
    output = capsys.readouterr()
    assert "missing a process record" in output.err
    assert "skipping the upgrade" in output.err
    if prefix == ["_detach"]:
        assert attachments == []
        assert json.loads(output.out)["codex_session_id"] == str(CODEX_SESSION_ID)
    else:
        assert attachments == [RUNTIME_ID]
    assert launcher.started == launcher.stopped == launcher.reconciled == launcher.attached == launcher.configured == []
    assert lookup_rodex_runtime_registration(1, database).runtime_id == RUNTIME_ID
    assert lookup_codex_session_id_from_a_rodex_sessions_id(1, database) == CODEX_SESSION_ID


def test_force_old_on_current_version_uses_normal_attach_without_restarting(
    tmp_path, monkeypatch, executing_user: RodexSessionsUserIdentity
):
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    assert run(["automatic-beluga", "--force-old"], database_path=database, launcher=launcher) == 0
    assert len(launcher.attached) == 1
    assert launcher.started == launcher.stopped == []
    assert lookup_rodex_runtime_registration(1, database).runtime_id == RUNTIME_ID


def test_detailed_refuses_live_then_resumes_same_thread_with_launch_override(
    tmp_path, monkeypatch, executing_user: RodexSessionsUserIdentity
):
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    arguments = ["automatic-beluga", "--detailed"]
    with pytest.raises(RodexLaunchError, match="/exit"):
        run(arguments, database_path=database, launcher=launcher)
    assert launcher.started == launcher.stopped == launcher.attached == []
    launcher.live = False
    assert run(arguments, database_path=database, launcher=launcher) == 0
    assert launcher.started == [
        (Path.cwd(), ["--config", 'model_reasoning_summary="detailed"', "resume", str(CODEX_SESSION_ID)])
    ]
    assert lookup_codex_session_id_from_a_rodex_sessions_id(1, database) == CODEX_SESSION_ID


def test_force_old_never_recreates_a_runtime_that_has_exited(
    tmp_path, monkeypatch, executing_user: RodexSessionsUserIdentity
):
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    with pytest.raises(RodexLaunchError, match="no longer running"):
        run(["automatic-beluga", "--force-old"], database_path=database, launcher=launcher)
    assert launcher.started == launcher.stopped == launcher.attached == []
    assert lookup_rodex_runtime_registration(1, database).runtime_id == RUNTIME_ID


def test_upgrade_never_substitutes_a_fresh_codex_thread_when_exact_resume_fails(
    tmp_path, monkeypatch, executing_user: RodexSessionsUserIdentity
):
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    launcher.start_error = RodexCodexSessionNotFoundError("saved transcript disappeared")
    monkeypatch.setattr(
        launcher, "prepare_runtime_upgrade", lambda _runtime: SimpleNamespace(stop=lambda _path: tmp_path)
    )
    with pytest.raises(RodexLaunchError, match=r"could not be upgraded.*exact Codex session"):
        run(["automatic-beluga"], database_path=database, launcher=launcher)
    assert launcher.started == [(tmp_path, ["resume", str(CODEX_SESSION_ID)])]
    assert lookup_codex_session_id_from_a_rodex_sessions_id(1, database) == CODEX_SESSION_ID
    assert lookup_rodex_runtime_registration(1, database).runtime_id == RUNTIME_ID


def test_relocated_runtime_upgrade_uses_the_repaired_incarnation_as_cas_predecessor(
    tmp_path, monkeypatch, executing_user: RodexSessionsUserIdentity
):
    database = tmp_path / "rodex.sqlite3"
    monkeypatch.setattr("cool_name.functions.coolname.generate_slug", lambda _count: "automatic-beluga")
    monkeypatch.setattr("rodex.cli.shutil.which", available_prerequisite)
    create_exact_controlled_session(database, tmp_path, executing_user)
    launcher = StubLauncher(tmp_path)
    launcher.live = False
    relocated_id = RodexRuntimeId.parse("4444444444444444")
    launcher.control = replace(launcher.control, runtime_id=relocated_id)
    relocated = LiveTmuxSession(tmp_path / "tmux.sock", "relocated-old", runtime_id=relocated_id)
    control = launcher.discover_runtime_control(relocated)
    monkeypatch.setattr(
        managed_lifecycle_module, "find_relocated_live_runtime", lambda *_args, **_kw: (relocated, control)
    )

    def stop(_database):
        assert lookup_rodex_runtime_registration(1, database).runtime_id == relocated_id
        return tmp_path

    monkeypatch.setattr(launcher, "prepare_runtime_upgrade", lambda _runtime: SimpleNamespace(stop=stop))
    assert run(["automatic-beluga"], database_path=database, launcher=launcher) == 0
    assert launcher.started == [(tmp_path, ["resume", str(CODEX_SESSION_ID)])]
    assert lookup_rodex_runtime_registration(1, database).runtime_id == launcher.started_runtime_ids[0]
