"""Own the small live boundary between Rodex, tmux, and Codex app-server."""

from __future__ import annotations

import json
import os
import secrets
import shlex
import socket
import stat as stat_module
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any, BinaryIO, Final

from websockets.exceptions import ConnectionClosed, InvalidHandshake
from websockets.sync.client import unix_connect

from rodex_registry.identity import (
    CodexSessionId,
    RodexRegistryId,
    RodexRuntimeId,
    RodexSessionId,
    parse_codex_session_id,
    parse_rodex_registry_id,
    parse_rodex_runtime_id,
)

from .agent_observer import AgentObserverCoordinator, observer_control_socket_path
from .app_server_contract import (
    CODEX_APP_SERVER,
    RODEX_RUNTIME_APP_SERVER_CLIENT,
    RODEX_SESSION_CATALOG_APP_SERVER_CLIENT,
)
from .command_contract import DETAILED_CODEX_ARGUMENTS
from .command_policy import POLICY_SOCKET_ENV, CommandPolicyBroker
from .command_policy_configuration import (
    POLICY_INACTIVE_REASONS,
    NativePolicyHookTrust,
    policy_hook_admission,
    policy_hook_override,
)
from .command_policy_status import (
    POLICY_INACTIVE_OPTION,
    POLICY_STATUS_PUBLISHER,
    POLICY_STATUS_SECONDS,
    CommandPolicyStatus,
)
from .context_threshold_steering import ContextThresholdSteeringController
from .control import CodexControlClient, LiveRodexControl
from .daemon_client import (
    RODEX_DAEMON_SOCKET_NAME,
    RODEX_RUNTIME_WAKE_REGISTRATION,
    RodexDaemonClient,
    RodexDaemonError,
)
from .input_interceptor_config import INPUT_INTERCEPTORS
from .input_interceptor_presentation import InputInterceptorPresentation
from .interaction_pipeline import (
    DeliveryStatus,
    InteractionOperation,
    InteractionRequest,
    InteractionResult,
    SessionInteractionPipeline,
)
from .interaction_transport import publish_tui_notice, read_primary_thread_id
from .pane_control import TmuxPaneController
from .presentation_policy import PresentationPolicyInteractionAdapter
from .primary_connection_lifecycle import PrimaryConnectionLifecycleCoordinator
from .process_contracts import AnalyticsRuntimeConfig, RuntimeServiceConfig
from .process_environment import (
    TMUX_OWNED_CHILD_ENVIRONMENT_VARIABLES,
    canonical_native_executable,
    canonical_python_environment_executable,
    exact_environment_exec_command,
    user_process_environment,
    validated_user_environment_entries,
)
from .process_receipts import OwnedProcessGroup, RuntimeProcessLifecycle, RuntimeProcessReceipts
from .prompt_expansion_display import PromptExpansionDisplay
from .protocol_projection import ProtocolProjectionGuard
from .protocol_proxy import (
    CONTROL_CONNECTION_PATH,
    CodexContextStatusObserver,
    CodexProtocolEventTap,
    CodexProtocolProxy,
    CodexWorkingStatusObserver,
    TmuxContextStatus,
    TmuxToolCallStatus,
    ToolCallCounter,
)
from .runtime_endpoint import BoundUnixAlias, ExclusiveUnixEndpoint
from .runtime_peer import (
    BoundProcessOwner,
    RuntimePeerIdentity,
    require_unix_listener_process,
    require_unix_peer_process,
    verified_runtime_connection,
)
from .runtime_presentation import RuntimePresentationPipeline
from .runtime_upgrade import RetainedRuntimeUpgrade, retained_coordinator_interpreter
from .server_overloaded_recovery import ServerOverloadedRecoveryController
from .source_configuration import default_codex_sessions_root
from .status_bar import context_status_segment
from .terminal_gateway import TerminalSessionGateway
from .tmux_executor import SyncTmuxExecutor, TmuxCommandResult
from .tmux_session_capability import (
    RODEX_CODEX_SESSION_ID_OPTION,
    RODEX_INTERNAL_SESSION_ID_OPTION,
    RODEX_PANE_RUNTIME_ID_OPTION,
    RODEX_PRIMARY_PANE_ID_OPTION,
    RODEX_PROTOCOL_EVENT_SOCKET_OPTION,
    RODEX_PROTOCOL_PROXY_SOCKET_OPTION,
    RODEX_REGISTRATION_PENDING,
    RODEX_REGISTRATION_REGISTERED,
    RODEX_REGISTRATION_STATE_OPTION,
    RODEX_REGISTRY_ID_OPTION,
    RODEX_RUNTIME_ID_OPTION,
    RODEX_SERVER_RUNTIME_ID_OPTION,
    RODEX_SESSION_ID_OPTION,
    RODEX_SHARED_TMUX_PROTOCOL,
    RODEX_SHARED_TMUX_PROTOCOL_OPTION,
    RODEX_SHARED_TMUX_SERVER_ID_OPTION,
    RODEX_TMUX_SOCKET_PATTERN,
    TmuxRuntimeCapability,
    TmuxSessionCapability,
    combine_tmux_if_shell_conditions,
    parse_tmux_server_id,
    parse_tmux_session_capability,
    primary_pane_capability_if_shell_condition,
    primary_pane_capability_read_arguments,
    registered_primary_pane_if_shell_condition,
    runtime_destruction_if_shell_condition,
    runtime_tmux_socket_name,
    server_identity_if_shell_condition,
)
from .tmux_shared_ctrl_c import shared_ctrl_c_binding_command
from .tmux_sharing_coordinator import (
    RODEX_SHARED_TMUX_COORDINATOR_COMMAND_OPTION,
    RODEX_SHARED_TMUX_HOOK_INDEX,
    RODEX_SHARING_ATTACHED_COUNT_OPTION,
    sharing_coordinator_hook_command,
)
from .tmux_status import (
    StatusPriority,
    TmuxStatusPipeline,
    TmuxStatusPresentation,
    TmuxWorkingStatus,
)
from .user_prompt_hook import load_user_prompt_hook

SUN_PATH_MAX_BYTES: Final = 107
DEFAULT_STARTUP_TIMEOUT_SECONDS: Final = 30.0
CODEX_ACTIVE_WRITER_HANDOFF_TIMEOUT_SECONDS: Final = 10.0
CODEX_ACTIVE_WRITER_RETRY_INTERVAL_SECONDS: Final = 0.25
CODEX_PRIMARY_CONNECTION_RELEASE_TIMEOUT_SECONDS: Final = 2.5
RUNTIME_PATH_KEEPALIVE_INTERVAL_SECONDS: Final = 60.0 * 60.0
RODEX_REGISTRATION_TIMEOUT_SECONDS: Final = 60.0
ANALYTICS_ACTIVATION_RETRY_SECONDS: Final = 1.0
RODEX_TMUX_HISTORY_LIMIT_LINES: Final = 50_000
RODEX_TMUX_SCROLLBACK_STATE_LINES: Final = 256
RODEX_TMUX_COMMAND_TIMEOUT_SECONDS: Final = 5.0
RODEX_TMUX_RENAME_TIMEOUT_SECONDS: Final = 5.0
_POLL_INTERVAL_SECONDS: Final = 0.05
RODEX_TMUX_REQUIRED_CLIENT_FEATURES: Final = "RGB"
RODEX_SHARED_TMUX_CTRL_C_COMMAND_OPTION: Final = "@rodex_shared_tmux_ctrl_c_command"
RODEX_SHARED_TMUX_CTRL_D_COMMAND_OPTION: Final = "@rodex_shared_tmux_ctrl_d_command"
RODEX_TMUX_MOUSE_TOGGLE_COMMAND: Final = "set-option mouse ; display-message 'Mouse: #{?mouse,ON,OFF}'"
TMUX_STOCK_PREFIX_M_COMMAND: Final = "select-pane -m"
RODEX_SHARED_TMUX_COORDINATION_HOOKS: Final = (
    "client-attached",
    "client-detached",
    "client-session-changed",
    "client-resized",
    "window-layout-changed",
)
Runner = Callable[..., subprocess.CompletedProcess[str]]
Connector = Callable[..., Any]
ProcessSpawner = Callable[..., subprocess.Popen[bytes]]
TuiNoticePublisher = Callable[..., bool]


class RodexRuntimeError(RuntimeError):
    """A live tmux or Codex app-server operation failed."""


class RodexCodexSessionNotFoundError(RodexRuntimeError):
    """Codex explicitly reported that an exact requested identity is not saved."""


class RodexAttachmentOutcome(StrEnum):
    """Why control returned from one interactive tmux attachment."""

    DETACHED = "detach"
    EXITED = "exited"


class _RuntimeDiagnosticRelay:
    """Persist child diagnostics and turn new output into a supervisor event."""

    def __init__(self, sink: BinaryIO) -> None:
        self._sink = sink
        self._sink_fd = os.dup(sink.fileno())
        self._read_fd, self._write_fd = os.pipe2(os.O_CLOEXEC)
        self._lock = Lock()
        self._callback: Callable[[], None] | None = None
        self._activity_revision = 0
        self._consumed_revision = 0
        self._failure: RodexRuntimeError | None = None
        self._closed = False
        self._thread = Thread(target=self._run, name="rodex-runtime-diagnostics", daemon=True)

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def failure(self) -> RodexRuntimeError | None:
        with self._lock:
            return self._failure

    def fileno(self) -> int:
        """Expose only the pipe writer to child-process descriptor duplication."""
        return self._write_fd

    def start(self) -> None:
        self._thread.start()

    def bind_supervisor_wake(self, callback: Callable[[], None] | None) -> None:
        with self._lock:
            self._callback = callback
            pending = callback is not None and self._activity_revision != self._consumed_revision
            if pending:
                self._consumed_revision = self._activity_revision
        if pending and callback is not None:
            callback()

    def write(self, data: bytes) -> int:
        """Keep dependency-injected process doubles faithful to the OS pipe path."""
        written = self._sink.write(data)
        self._sink.flush()
        self._notify_activity()
        return len(data) if written is None else written

    def flush(self) -> None:
        self._sink.flush()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with suppress(OSError):
            os.close(self._write_fd)
        self._write_fd = -1
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            raise RodexRuntimeError("runtime diagnostic relay did not stop")

    def _run(self) -> None:
        try:
            while data := os.read(self._read_fd, 65536):
                remaining = memoryview(data)
                while remaining:
                    written = os.write(self._sink_fd, remaining)
                    remaining = remaining[written:]
                self._notify_activity()
        except OSError as error:
            failure = RodexRuntimeError(f"runtime diagnostic relay failed: {error}")
            with self._lock:
                self._failure = failure
            self._notify_activity()
        finally:
            with suppress(OSError):
                os.close(self._read_fd)
            with suppress(OSError):
                os.close(self._sink_fd)
            self._read_fd = self._sink_fd = -1

    def _notify_activity(self) -> None:
        with self._lock:
            self._activity_revision += 1
            callback = self._callback
            if callback is not None:
                self._consumed_revision = self._activity_revision
        if callback is not None:
            with suppress(Exception):
                callback()


class _RuntimePathKeepalive:
    """Keep the pathnames required by one live Rodex runtime fresh."""

    def __init__(
        self,
        paths: Sequence[Path | BoundUnixAlias],
        *,
        interval_seconds: float = RUNTIME_PATH_KEEPALIVE_INTERVAL_SECONDS,
        refresh_additional_paths: Callable[[], None] | None = None,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("runtime path keepalive interval must be positive")
        expanded_paths: list[Path] = []
        self._aliases: dict[Path, Path] = {}
        for path in paths:
            if isinstance(path, BoundUnixAlias):
                self._aliases[path.path] = path.target
                expanded_paths.extend((path.path, path.target.parent, path.target))
            else:
                expanded_paths.append(path)
        self._paths = tuple(dict.fromkeys(expanded_paths))
        if not self._paths:
            raise ValueError("runtime path keepalive requires at least one path")
        self._interval_seconds = interval_seconds
        self._refresh_additional_paths = refresh_additional_paths
        self._stop = Event()
        self._thread: Thread | None = None
        self._failure: RodexRuntimeError | None = None
        self._failure_reported = Event()
        self._identities: dict[Path, tuple[int, int, int, int]] = {}
        self._descriptors: dict[Path, int] = {}
        self.failure_callback: Callable[[RodexRuntimeError], None] | None = None

    @property
    def failure(self) -> RodexRuntimeError | None:
        """Return the periodic refresh failure, if the worker stopped on one."""
        return self._failure

    def start(self) -> None:
        """Refresh synchronously, then protect the paths until closed."""
        if self._thread is not None:
            raise RodexRuntimeError("runtime path keepalive is already running")
        try:
            for path in self._paths:
                descriptor = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
                self._descriptors[path] = descriptor
                state = os.fstat(descriptor)
                alias_target = self._aliases.get(path)
                if stat_module.S_ISLNK(state.st_mode):
                    if alias_target is None or path.readlink() != alias_target or state.st_uid != os.getuid():
                        raise RodexRuntimeError(f"live runtime path is an unverified symlink: {path}")
                elif alias_target is not None:
                    raise RodexRuntimeError(f"live runtime alias is no longer a symlink: {path}")
                self._identities[path] = (state.st_dev, state.st_ino, state.st_mode & 0o170000, state.st_uid)
            self._refresh()
        except (OSError, RodexRuntimeError) as error:
            self._close_descriptors()
            raise RodexRuntimeError(f"could not retain runtime path: {error}") from error
        self._thread = Thread(
            target=self._run,
            name="rodex-runtime-path-keepalive",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        """Stop periodic refreshes before the owning runtime removes its paths."""
        thread = self._thread
        self._stop.set()
        if thread is None:
            self._close_descriptors()
            return
        thread.join(timeout=5)
        if thread.is_alive():
            raise RodexRuntimeError("runtime path keepalive did not stop")
        self._thread = None
        self._close_descriptors()

    def _close_descriptors(self) -> None:
        for descriptor in self._descriptors.values():
            os.close(descriptor)
        self._descriptors.clear()

    def wait_for_failure(self, timeout: float) -> RodexRuntimeError | None:
        """Wait briefly for a periodic failure and return the stable result."""
        self._failure_reported.wait(timeout)
        return self._failure

    def _run(self) -> None:
        while not self._stop.wait(self._interval_seconds):
            try:
                self._refresh()
            except RodexRuntimeError as error:
                self._failure = error
                self._failure_reported.set()
                callback = self.failure_callback
                if callback is not None:
                    with suppress(Exception):
                        callback(error)
                return

    def _refresh(self) -> None:
        for path in self._paths:
            try:
                expected = self._identities[path]
                if _runtime_path_identity(path) != expected:
                    raise RodexRuntimeError(f"live runtime path identity changed: {path}")
                descriptor = self._descriptors.get(path)
                if descriptor is None:
                    raise RodexRuntimeError("runtime path keepalive is closed")
                alias_target = self._aliases.get(path)
                if alias_target is None:
                    os.utime(f"/proc/self/fd/{descriptor}", None, follow_symlinks=True)
                else:
                    if path.readlink() != alias_target:
                        raise RodexRuntimeError(f"live runtime alias target changed: {path}")
                    os.utime(path, None, follow_symlinks=False)
                if _runtime_path_identity(path) != expected:
                    raise RodexRuntimeError(f"live runtime path identity changed while refreshing: {path}")
            except RodexRuntimeError:
                raise
            except OSError as error:
                raise RodexRuntimeError(f"could not refresh live runtime path {path}: {error}") from error
        if self._refresh_additional_paths is not None:
            try:
                self._refresh_additional_paths()
            except (OSError, RuntimeError) as error:
                raise RodexRuntimeError(f"could not refresh additional owned paths: {error}") from error


def _runtime_path_identity(path: Path) -> tuple[int, int, int, int]:
    try:
        state = path.lstat()
    except OSError as error:
        raise RodexRuntimeError(f"could not inspect live runtime path {path}: {error}") from error
    return (state.st_dev, state.st_ino, state.st_mode & 0o170000, state.st_uid)


@dataclass(frozen=True, slots=True)
class LiveTmuxSession:
    """The exact address of one running tmux session."""

    tmux_server_socket_path: Path
    tmux_session_name: str
    runtime_id: RodexRuntimeId | None = field(default=None, kw_only=True)
    tmux_capability: TmuxSessionCapability | None = field(default=None, kw_only=True)
    tmux_runtime_capability: TmuxRuntimeCapability | None = field(default=None, kw_only=True)
    creation_server_id: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.creation_server_id is not None:
            parse_tmux_server_id(self.creation_server_id)
        primary = self.tmux_runtime_capability
        if primary is not None:
            if primary.tmux_server_socket_path != self.tmux_server_socket_path or primary.runtime_id != self.runtime_id:
                raise ValueError("primary tmux capability belongs to a different runtime endpoint")
            if self.creation_server_id is not None and primary.tmux_server_id != self.creation_server_id:
                raise ValueError("primary tmux capability belongs to a different creation attempt")
        capability = self.tmux_capability
        if capability is None:
            return
        if capability.tmux_server_socket_path != self.tmux_server_socket_path:
            raise ValueError("tmux capability belongs to a different server socket")
        if self.runtime_id != capability.runtime_id:
            raise ValueError("tmux capability belongs to a different runtime incarnation")
        if self.creation_server_id is not None and self.creation_server_id != capability.tmux_server_id:
            raise ValueError("tmux capability belongs to a different creation attempt")
        if primary is not None and capability.runtime_capability != primary:
            raise ValueError("registered and primary tmux capabilities disagree")


@dataclass(frozen=True, slots=True)
class TmuxScrollbackSnapshot:
    """Plain tmux text split between committed history and the visible pane."""

    lines: tuple[str, ...]
    history_line_count: int

    def __post_init__(self) -> None:
        if not 0 <= self.history_line_count <= len(self.lines):
            raise ValueError("history line count must fit the captured pane")

    @property
    def history_lines(self) -> tuple[str, ...]:
        return self.lines[: self.history_line_count]

    @property
    def visible_lines(self) -> tuple[str, ...]:
        return self.lines[self.history_line_count :]


@dataclass(frozen=True, slots=True)
class TmuxScrollbackState:
    """Bounded pane content plus the identity needed for cheap tail continuity."""

    history_line_count: int
    history_tail_lines: tuple[str, ...]
    visible_lines: tuple[str, ...]
    runtime_identity: str

    def __post_init__(self) -> None:
        if self.history_line_count < len(self.history_tail_lines):
            raise ValueError("history tail cannot exceed tmux's retained history")
        if not self.runtime_identity:
            raise ValueError("scrollback state requires a runtime identity")


def _split_tmux_capture(output: str) -> tuple[str, str]:
    metadata, separator, captured = output.partition("\n")
    if not separator:
        raise RodexRuntimeError("tmux omitted scrollback capture metadata")
    return metadata, captured


def _captured_tmux_lines(captured: str) -> tuple[str, ...]:
    return tuple(captured.rstrip("\n").splitlines())


@dataclass(frozen=True, slots=True)
class CurrentTmuxPaneContext:
    """The live tmux session and attachment snapshot inherited by this process."""

    tmux_session: LiveTmuxSession
    tmux_session_id: str
    tmux_window_id: str
    tmux_pane_id: str
    attached_client_count: int


@dataclass(frozen=True, slots=True)
class LiveRodexRuntime(LiveTmuxSession):
    """Addresses for one running Codex TUI hosted by tmux."""

    app_server_socket_path: Path
    app_server_log_path: Path
    protocol_proxy_socket_path: Path
    protocol_event_socket_path: Path


def _exact_tmux_session_target(session_name: str) -> str:
    """Disable tmux prefix/glob matching for a recorded session identity."""
    return f"={session_name}"


def _exact_tmux_pane_target(session_name: str) -> str:
    """Address a session exactly through commands whose target is a pane."""
    return f"={session_name}:"


def _tmux_endpoint_has_no_listener(socket_path: Path) -> bool:
    """Distinguish a missing/refused owned Unix listener from unknown liveness.

    This proves that no server is addressable at the recorded endpoint. It does
    not assert that an externally unlinked server process has exited.
    """
    try:
        state = socket_path.lstat()
        if not stat_module.S_ISSOCK(state.st_mode) or state.st_uid != os.getuid():
            raise RodexRuntimeError("tmux endpoint is not a current-user socket")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.25)
            probe.connect(str(socket_path))
    except (FileNotFoundError, ConnectionRefusedError):
        return True
    except OSError as error:
        raise RodexRuntimeError("could not determine whether the tmux endpoint has a listener") from error
    return False


def _tmux_socket_path_from_environment(tmux_value: str | None) -> Path:
    if not tmux_value:
        raise RodexRuntimeError("rodex _context must run inside the tmux pane it is identifying")
    fields = tmux_value.rsplit(",", 2)
    if len(fields) != 3 or not fields[0] or not fields[1].isdigit() or not fields[2].isdigit():
        raise RodexRuntimeError("the inherited TMUX environment is invalid")
    socket_path = Path(fields[0])
    if not socket_path.is_absolute():
        raise RodexRuntimeError("the inherited tmux socket path is not absolute")
    return socket_path


def _tmux_pane_id_from_environment(tmux_pane_value: str | None) -> str:
    if not tmux_pane_value or not tmux_pane_value.startswith("%") or not tmux_pane_value[1:].isdigit():
        raise RodexRuntimeError("the inherited TMUX_PANE identity is invalid")
    return tmux_pane_value


def _shell_commands_are_equivalent(left: str, right: str) -> bool:
    """Compare tmux-normalized shell commands without trusting textual quoting."""
    if not left or not right:
        return False
    try:
        return shlex.split(left) == shlex.split(right)
    except ValueError:
        return False


def _tmux_command_queue(arguments: Sequence[str]) -> str:
    """Serialize an argv-style tmux command queue without quoting separators."""
    commands: list[list[str]] = [[]]
    for argument in arguments:
        if argument == ";":
            if not commands[-1]:
                raise ValueError("tmux command queue contains an empty command")
            commands.append([])
        else:
            commands[-1].append(argument)
    if not commands[-1]:
        raise ValueError("tmux command queue ends with an empty command")
    return " ; ".join(shlex.join(command) for command in commands)


def _tmux_source_command_queue(commands: Sequence[Sequence[str]]) -> str:
    """Serialize a tmux source queue as ASCII with every argument byte escaped."""
    if not commands or any(not command or isinstance(command, str) for command in commands):
        raise ValueError("tmux source queue requires nonempty argument sequences")
    if any(not isinstance(argument, str) or "\x00" in argument for command in commands for argument in command):
        raise ValueError("tmux source queue contains invalid command text")
    return " ; ".join(" ".join(_tmux_source_byte_string(argument) for argument in command) for command in commands)


def _tmux_source_byte_string(value: str) -> str:
    """Encode one Linux text value without tmux format or config interpolation."""
    return '"' + "".join(f"\\{byte:03o}" for byte in os.fsencode(value)) + '"'


def _parse_tmux_shell_environment_names(shell_commands: str) -> frozenset[str]:
    """Parse tmux's repeated assignment/export records without evaluating values."""
    names: set[str] = set()
    offset = 0
    while offset < len(shell_commands):
        assignment = _parse_tmux_shell_environment_assignment(shell_commands, offset)
        if assignment is not None:
            name, offset = assignment
            names.add(name)
            continue
        if shell_commands.startswith("unset ", offset):
            record_end = shell_commands.find(";\n", offset)
            if record_end >= 0:
                offset = record_end + 2
                continue
        raise ValueError("tmux returned a malformed global environment")
    return frozenset(names)


def _parse_tmux_shell_environment_assignment(
    shell_commands: str,
    offset: int,
) -> tuple[str, int] | None:
    assignment_index = shell_commands.find("=", offset)
    if assignment_index < 0:
        return None
    name = shell_commands[offset:assignment_index]
    value_start = assignment_index + 1
    if not name or "\x00" in name or shell_commands[value_start : value_start + 1] != '"':
        return None
    cursor = value_start + 1
    while cursor < len(shell_commands):
        character = shell_commands[cursor]
        if character == "\\":
            cursor += 2
            continue
        if character == '"':
            break
        cursor += 1
    else:
        return None
    suffix = f"; export {name};"
    if not shell_commands.startswith(suffix, cursor + 1):
        return None
    record_end = cursor + 1 + len(suffix)
    if record_end == len(shell_commands):
        return name, record_end
    if shell_commands[record_end] != "\n":
        return None
    return name, record_end + 1


class RodexRuntimeLauncher:
    """Start one private app-server/TUI pair and attach the user's terminal."""

    def __init__(
        self,
        codex_binary: str,
        tmux_binary: str,
        *,
        runner: Runner = subprocess.run,
        connector: Connector = unix_connect,
        process_spawner: ProcessSpawner = subprocess.Popen,
        python_executable: str | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        startup_timeout_seconds: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
        attach_notice: Callable[[], str | None] | None = None,
        tui_notice_publisher: TuiNoticePublisher = publish_tui_notice,
        environment: Mapping[str, str] | None = None,
        daemon_client_factory: Callable[[Path, str], RodexDaemonClient] = RodexDaemonClient,
    ) -> None:
        self._codex_binary = codex_binary
        self._tmux_binary = canonical_native_executable(tmux_binary)
        self._run = runner
        self._connect = connector
        self._spawn_process = process_spawner
        self._python_executable = canonical_python_environment_executable(
            sys.executable if python_executable is None else python_executable
        )
        self._monotonic = monotonic
        self._sleep = sleep
        self._startup_timeout_seconds = startup_timeout_seconds
        self._attach_notice = attach_notice
        self._publish_tui_notice = tui_notice_publisher
        self._user_process_environment = user_process_environment(os.environ if environment is None else environment)
        self._daemon_client_factory = daemon_client_factory
        self._catalog_lifecycle: RuntimeProcessLifecycle | None = None

    def codex_session_is_persisted(self, codex_session_id: CodexSessionId) -> bool:
        """Ask a transient App Server whether an exact thread is resumable."""
        runtime_root = default_runtime_root()
        if self._catalog_lifecycle is not None:
            self._catalog_lifecycle.close()
        token = secrets.token_hex(8)
        catalog_runtime = parse_rodex_runtime_id(token)
        catalog_operation = secrets.token_hex(16)
        receipts = RuntimeProcessReceipts(runtime_root, catalog=True)
        lifecycle = RuntimeProcessLifecycle(
            on_started=lambda kind, group: receipts.record(kind, catalog_runtime, catalog_operation, group),
            on_stopped=lambda kind, group: receipts.release(kind, catalog_runtime, catalog_operation, group),
        )
        self._catalog_lifecycle = lifecycle
        socket_path = runtime_root / f"catalog-{token}.sock"
        log_path = runtime_root / f"catalog-{token}.log"
        _require_short_unix_socket_path(socket_path)
        with ExitStack() as cleanup:
            endpoint = ExclusiveUnixEndpoint(socket_path, allow_child_alias=True)
            endpoint.acquire()
            cleanup.callback(endpoint.close)
            cleanup.callback(log_path.unlink, missing_ok=True)
            log = _open_private_runtime_log(log_path)
            cleanup.callback(log.close)
            cleanup.callback(lifecycle.close)
            process = lifecycle.start(
                "app-server",
                CODEX_APP_SERVER.command(self._codex_binary, socket_path),
                process_spawner=self._spawn_process,
                python_executable=self._python_executable,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                env=self._user_process_environment,
            )
            _wait_for_app_server_socket(process, socket_path)
            endpoint.retain_bound_path()
            if endpoint.bound_alias is not None:
                require_unix_listener_process(socket_path, process)
            return self._read_persisted_codex_session(socket_path, codex_session_id, process)

    def _read_persisted_codex_session(
        self,
        socket_path: Path,
        codex_session_id: CodexSessionId,
        process: subprocess.Popen[bytes],
    ) -> bool:
        with self._connect(
            str(socket_path),
            uri=f"ws://localhost{CODEX_APP_SERVER.rpc_connection_path}",
            compression=None,
            open_timeout=1,
            close_timeout=1,
            max_size=None,
        ) as websocket:
            require_unix_peer_process(websocket, process)
            websocket.send(json.dumps(CODEX_APP_SERVER.initialize_request(0, RODEX_SESSION_CATALOG_APP_SERVER_CLIENT)))
            initialized = _receive_response(websocket, 0)
            CODEX_APP_SERVER.require_minimum_version(initialized)
            websocket.send(json.dumps(CODEX_APP_SERVER.initialized_notification()))
            websocket.send(
                json.dumps(
                    CODEX_APP_SERVER.request(
                        1,
                        CODEX_APP_SERVER.thread_read_method,
                        {
                            "threadId": str(codex_session_id),
                            "includeTurns": False,
                        },
                    )
                )
            )
            response = _receive_message_for_request(websocket, 1)

        error = response.get("error")
        if error is not None:
            if _is_missing_persisted_codex_session(error, codex_session_id):
                return False
            raise RodexRuntimeError(f"app-server request failed: {error}")
        result = response.get("result")
        if not isinstance(result, dict):
            raise RodexRuntimeError("app-server response did not contain a result")
        thread = result.get("thread")
        if not isinstance(thread, dict):
            raise RodexRuntimeError("thread/read returned no Codex thread")
        try:
            observed_id = parse_codex_session_id(thread.get("id"))
        except (TypeError, ValueError) as error:
            raise RodexRuntimeError("thread/read returned an invalid Codex thread ID") from error
        if observed_id != codex_session_id:
            raise RodexRuntimeError(
                f"thread/read returned an unexpected Codex identity: requested {codex_session_id}, observed {observed_id}"
            )
        if thread.get("ephemeral") is not False:
            raise RodexRuntimeError(f"Codex thread {codex_session_id} is not persisted")
        return True

    def start(
        self,
        workspace: Path,
        codex_arguments: Sequence[str],
        *,
        runtime_id: RodexRuntimeId,
        rodex_session_id: RodexSessionId,
        rodex_registry_id: RodexRegistryId,
        rodex_database_path: Path,
    ) -> tuple[LiveRodexRuntime, CodexSessionId]:
        """Start tmux and return after the native TUI acknowledges its main thread."""
        resolved_workspace = workspace.expanduser().resolve()
        if not resolved_workspace.is_dir():
            raise RodexRuntimeError(f"workspace is not a directory: {resolved_workspace}")

        runtime_root = default_runtime_root()
        token = str(runtime_id)
        runtime = LiveRodexRuntime(
            tmux_server_socket_path=runtime_root / runtime_tmux_socket_name(runtime_id),
            tmux_session_name=f"rodex-{token}",
            app_server_socket_path=runtime_root / f"app-{token}.sock",
            app_server_log_path=runtime_root / f"app-{token}.log",
            protocol_proxy_socket_path=runtime_root / f"proxy-{token}.sock",
            protocol_event_socket_path=runtime_root / f"events-{token}.sock",
            runtime_id=runtime_id,
            creation_server_id=secrets.token_hex(16),
        )
        _require_short_unix_socket_path(runtime.tmux_server_socket_path)
        _require_short_unix_socket_path(runtime.app_server_socket_path)
        _require_short_unix_socket_path(runtime.protocol_proxy_socket_path)
        _require_short_unix_socket_path(runtime.protocol_event_socket_path)
        _require_short_unix_socket_path(observer_control_socket_path(runtime.protocol_event_socket_path))
        command_policy_socket_path = runtime_root / f"policy-{token}.sock"
        _require_short_unix_socket_path(command_policy_socket_path)

        session_environment = self._user_process_environment.copy()
        session_environment["PWD"] = str(resolved_workspace)
        # Ordered identities let the daemon expire bounded completion receipts
        # without allowing a delayed reservation to resurrect retired work.
        operation_id = f"{time.monotonic_ns():016x}{secrets.token_hex(8)}"
        daemon_client = self._daemon_client_factory(runtime_root, self._python_executable)
        service_config: RuntimeServiceConfig | None = None
        try:
            capability, caller_environment_names = self._stage_tmux_session(
                runtime,
                resolved_workspace,
                session_environment,
            )
            analytics_config = AnalyticsRuntimeConfig(
                rodex_database_path=rodex_database_path,
                codex_sessions_root=default_codex_sessions_root(),
                rodex_session_id=rodex_session_id,
                rodex_registry_id=rodex_registry_id,
                runtime_id=runtime_id,
                tmux_server_id=runtime.creation_server_id,
                protocol_event_socket_path=runtime.protocol_event_socket_path,
            )
            service_config = RuntimeServiceConfig(
                codex_binary=self._codex_binary,
                workspace=resolved_workspace,
                app_server_socket_path=runtime.app_server_socket_path,
                app_server_log_path=runtime.app_server_log_path,
                protocol_proxy_socket_path=runtime.protocol_proxy_socket_path,
                protocol_event_socket_path=runtime.protocol_event_socket_path,
                tmux_binary=self._tmux_binary,
                tmux_server_socket_path=runtime.tmux_server_socket_path,
                tmux_pane_target=capability.pane_target,
                command_policy_socket_path=command_policy_socket_path,
                runtime_id=runtime_id,
                codex_arguments=tuple(codex_arguments),
                analytics=analytics_config,
                user_environment=validated_user_environment_entries(session_environment),
            )
            daemon_client.reserve(operation_id, service_config)
            self._start_terminal_bridge(
                runtime,
                capability,
                operation_id,
                daemon_client.socket_path,
                caller_environment_names,
                environment=session_environment,
            )
            daemon_client.await_ready(operation_id, str(runtime_id), timeout_seconds=self._startup_timeout_seconds)
            requested_codex_session_id = _requested_exact_codex_resume(codex_arguments)
            codex_session_id = self._wait_for_primary_codex_session_id(
                runtime,
                requested_codex_session_id=requested_codex_session_id,
            )
            if requested_codex_session_id is not None and codex_session_id != requested_codex_session_id:
                raise RodexRuntimeError(
                    "Codex resumed an unexpected exact identity: "
                    f"requested {requested_codex_session_id}, observed {codex_session_id}"
                )
            self.publish_runtime_control(
                runtime,
                codex_session_id,
                rodex_session_id,
                rodex_registry_id,
            )
        except BaseException as failure:
            if service_config is not None:
                with suppress(Exception):
                    daemon_client.stop(operation_id, str(runtime_id))
            self._stop_startup_runtime(runtime, failure=failure)
            raise
        return runtime, codex_session_id

    def publish_runtime_control(
        self,
        runtime: LiveRodexRuntime,
        codex_session_id: CodexSessionId,
        rodex_session_id: RodexSessionId,
        rodex_registry_id: RodexRegistryId,
    ) -> None:
        """Advertise live-only control metadata inside the owning tmux session."""
        if runtime.runtime_id is None:
            raise RodexRuntimeError("a new live runtime requires a runtime ID")
        capability = self._resolve_bootstrap_tmux_capability(runtime)
        target = capability.pane_target
        options = [
            (RODEX_PROTOCOL_PROXY_SOCKET_OPTION, str(runtime.protocol_proxy_socket_path)),
            (RODEX_PROTOCOL_EVENT_SOCKET_OPTION, str(runtime.protocol_event_socket_path)),
            (RODEX_CODEX_SESSION_ID_OPTION, str(codex_session_id)),
            (RODEX_RUNTIME_ID_OPTION, str(runtime.runtime_id)),
            (RODEX_SESSION_ID_OPTION, str(rodex_session_id)),
            (RODEX_REGISTRY_ID_OPTION, str(rodex_registry_id)),
            (RODEX_REGISTRATION_STATE_OPTION, RODEX_REGISTRATION_PENDING),
        ]
        publication_action = " ; ".join(
            shlex.join(("set-option", "-t", target, option_name, value)) for option_name, value in options
        )
        self._tmux(
            runtime,
            "if-shell",
            "-t",
            target,
            "-F",
            primary_pane_capability_if_shell_condition(capability),
            publication_action,
            shlex.join(("run-shell", "false")),
        )

    def confirm_runtime_registration(
        self,
        runtime: LiveTmuxSession,
        rodex_sessions_id: int,
        *,
        expected_rodex_session_id: RodexSessionId,
        expected_registry_id: RodexRegistryId,
        expected_codex_session_id: CodexSessionId,
    ) -> None:
        """Mark one exact live runtime usable only after its SQL identity commits."""
        if not isinstance(rodex_sessions_id, int) or isinstance(rodex_sessions_id, bool) or rodex_sessions_id <= 0:
            raise ValueError("rodex_sessions_id must be a positive integer")
        if runtime.runtime_id is None:
            raise RodexRuntimeError("runtime registration requires a runtime ID")
        bootstrap_capability = self._resolve_bootstrap_tmux_capability(runtime)
        target = bootstrap_capability.pane_target
        control = self.discover_runtime_control(runtime)
        if (
            control.runtime_id != runtime.runtime_id
            or control.rodex_session_id != expected_rodex_session_id
            or control.rodex_registry_id != expected_registry_id
            or control.codex_session_id != expected_codex_session_id
            or (control.tmux_runtime_capability is not None and control.tmux_runtime_capability != bootstrap_capability)
        ):
            raise RodexRuntimeError("runtime registration pending identity disagrees with durable identity")
        if control.registration_state == RODEX_REGISTRATION_REGISTERED:
            capability = control.tmux_capability
            if (
                capability is None
                or capability.runtime_capability != bootstrap_capability
                or capability.internal_session_id != rodex_sessions_id
            ):
                raise RodexRuntimeError("registered runtime identity disagrees with durable identity")
            self._notify_daemon_runtime(runtime, RODEX_RUNTIME_WAKE_REGISTRATION)
            return
        if control.registration_state != RODEX_REGISTRATION_PENDING:
            raise RodexRuntimeError("runtime registration state is invalid")
        condition = combine_tmux_if_shell_conditions(
            primary_pane_capability_if_shell_condition(bootstrap_capability),
            (f"#{{==:#{{{RODEX_REGISTRATION_STATE_OPTION}}},{RODEX_REGISTRATION_PENDING}}}"),
            f"#{{==:#{{{RODEX_SESSION_ID_OPTION}}},{expected_rodex_session_id}}}",
            f"#{{==:#{{{RODEX_REGISTRY_ID_OPTION}}},{expected_registry_id}}}",
            f"#{{==:#{{{RODEX_CODEX_SESSION_ID_OPTION}}},{expected_codex_session_id}}}",
            f"#{{==:#{{{RODEX_INTERNAL_SESSION_ID_OPTION}}},}}",
        )
        action = " ; ".join(
            (
                shlex.join(
                    (
                        "set-option",
                        "-t",
                        target,
                        RODEX_INTERNAL_SESSION_ID_OPTION,
                        str(rodex_sessions_id),
                    )
                ),
                shlex.join(
                    (
                        "set-option",
                        "-t",
                        target,
                        RODEX_REGISTRATION_STATE_OPTION,
                        RODEX_REGISTRATION_REGISTERED,
                    )
                ),
            )
        )
        self._tmux(
            runtime,
            "if-shell",
            "-t",
            target,
            "-F",
            condition,
            action,
        )
        confirmed = self._resolve_registered_tmux_capability(runtime)
        if (
            confirmed.internal_session_id != rodex_sessions_id
            or confirmed.rodex_session_id != expected_rodex_session_id
            or confirmed.registry_id != expected_registry_id
            or confirmed.codex_session_id != expected_codex_session_id
        ):
            raise RodexRuntimeError("runtime registration CAS did not commit exactly")
        self._notify_daemon_runtime(runtime, RODEX_RUNTIME_WAKE_REGISTRATION)

    def _notify_daemon_runtime(self, runtime: LiveTmuxSession, cause: str) -> None:
        assert runtime.runtime_id is not None
        client = self._daemon_client_factory(runtime.tmux_server_socket_path.parent, self._python_executable)
        try:
            client.notify_runtime(str(runtime.runtime_id), cause)
        except (OSError, TimeoutError, RodexDaemonError) as error:
            raise RodexRuntimeError("shared daemon did not acknowledge the runtime state transition") from error

    def discover_runtime_control(self, runtime: LiveTmuxSession) -> LiveRodexControl:
        """Read one coherent server/session/control capability snapshot."""
        tmux_session_id = self._stable_tmux_session_target(runtime)
        target = f"{tmux_session_id}:"
        record_format = "\t".join(
            (
                f"#{{{RODEX_SHARED_TMUX_PROTOCOL_OPTION}}}",
                f"#{{{RODEX_SHARED_TMUX_SERVER_ID_OPTION}}}",
                "#{session_id}",
                f"#{{{RODEX_PRIMARY_PANE_ID_OPTION}}}",
                f"#{{{RODEX_PROTOCOL_PROXY_SOCKET_OPTION}}}",
                f"#{{{RODEX_PROTOCOL_EVENT_SOCKET_OPTION}}}",
                f"#{{{RODEX_CODEX_SESSION_ID_OPTION}}}",
                f"#{{{RODEX_SESSION_ID_OPTION}}}",
                f"#{{{RODEX_REGISTRY_ID_OPTION}}}",
                f"#{{{RODEX_INTERNAL_SESSION_ID_OPTION}}}",
                f"#{{{RODEX_REGISTRATION_STATE_OPTION}}}",
                f"#{{{RODEX_RUNTIME_ID_OPTION}}}",
                "#{session_name}",
            )
        )
        observed = self._tmux(
            runtime,
            "display-message",
            "-p",
            "-t",
            target,
            "-F",
            record_format,
            check=False,
        )
        fields = observed.stdout.rstrip("\n").split("\t")
        if observed.returncode != 0 or len(fields) != 13:
            raise RodexRuntimeError("live tmux control capability snapshot is unavailable")
        (
            protocol,
            server_id_text,
            observed_tmux_session_id,
            tmux_primary_pane_id,
            proxy_path_text,
            event_path_text,
            codex_session_id_text,
            rodex_session_id_text,
            registry_id_text,
            internal_session_id_text,
            registration_state_text,
            runtime_id_text,
            session_name,
        ) = fields
        if not session_name or session_name != session_name.strip():
            raise RodexRuntimeError("live tmux session name is empty or noncanonical")
        if protocol != RODEX_SHARED_TMUX_PROTOCOL:
            raise RodexRuntimeError("live tmux session protocol does not match Rodex")
        try:
            server_id = parse_tmux_server_id(server_id_text)
        except ValueError as error:
            raise RodexRuntimeError("live tmux server identity is invalid") from error
        if runtime.creation_server_id is not None and server_id != runtime.creation_server_id:
            raise RodexRuntimeError("live tmux server disagrees with the original creation receipt")
        if (
            not observed_tmux_session_id.startswith("$")
            or not observed_tmux_session_id[1:].isdigit()
            or (tmux_session_id.startswith("$") and observed_tmux_session_id != tmux_session_id)
        ):
            raise RodexRuntimeError("live tmux session identity changed during discovery")
        proxy_path = Path(proxy_path_text)
        event_path = Path(event_path_text)
        if not proxy_path.is_absolute() or not event_path.is_absolute():
            raise RodexRuntimeError("live tmux control socket paths must be absolute")
        try:
            codex_session_id = parse_codex_session_id(codex_session_id_text)
        except ValueError as error:
            raise RodexRuntimeError("live tmux session advertised an invalid Codex session ID") from error
        try:
            rodex_session_id = RodexSessionId.parse(rodex_session_id_text)
        except ValueError as error:
            raise RodexRuntimeError("live tmux session advertised an invalid Rodex session ID") from error
        try:
            rodex_registry_id = parse_rodex_registry_id(registry_id_text)
        except ValueError as error:
            raise RodexRuntimeError("live tmux session advertised an invalid Rodex registry ID") from error
        try:
            runtime_id = parse_rodex_runtime_id(runtime_id_text)
        except ValueError as error:
            raise RodexRuntimeError("live tmux session advertised an invalid runtime ID") from error
        if runtime.runtime_id is not None and runtime.runtime_id != runtime_id:
            raise RodexRuntimeError("live tmux runtime incarnation changed during discovery")
        endpoint_root = runtime.tmux_server_socket_path.parent
        if (
            proxy_path != endpoint_root / f"proxy-{runtime_id}.sock"
            or event_path != endpoint_root / f"events-{runtime_id}.sock"
        ):
            raise RodexRuntimeError("live tmux protocol endpoints do not belong to its runtime incarnation")
        try:
            primary = TmuxRuntimeCapability(
                runtime.tmux_server_socket_path,
                server_id,
                observed_tmux_session_id,
                tmux_primary_pane_id,
                runtime_id,
            )
        except (TypeError, ValueError) as error:
            raise RodexRuntimeError("live tmux primary capability is malformed") from error
        if runtime.tmux_runtime_capability is not None and primary != runtime.tmux_runtime_capability:
            raise RodexRuntimeError("live tmux primary capability changed during discovery")
        guarded = self._tmux(
            runtime,
            *primary_pane_capability_read_arguments(primary, record_format),
            check=False,
        )
        guarded_fields = guarded.stdout.rstrip("\n").split("\t")
        if guarded.returncode != 0 or len(guarded_fields) != 13:
            raise RodexRuntimeError("live tmux primary pane ownership could not be verified")
        completed_registration = (
            registration_state_text == RODEX_REGISTRATION_PENDING
            and guarded_fields[10] == RODEX_REGISTRATION_REGISTERED
            and fields[:9] == guarded_fields[:9]
            and fields[11:] == guarded_fields[11:]
            and internal_session_id_text == ""
        )
        if guarded_fields != fields and not completed_registration:
            raise RodexRuntimeError("live tmux control identity changed during primary validation")
        internal_session_id_text, registration_state_text = guarded_fields[9:11]
        registration_state = registration_state_text
        if registration_state not in {
            RODEX_REGISTRATION_PENDING,
            RODEX_REGISTRATION_REGISTERED,
        }:
            raise RodexRuntimeError("live tmux registration state is invalid")
        capability: TmuxSessionCapability | None = None
        if registration_state == RODEX_REGISTRATION_REGISTERED:
            try:
                capability = parse_tmux_session_capability(
                    runtime.tmux_server_socket_path,
                    server_id,
                    observed_tmux_session_id,
                    tmux_primary_pane_id,
                    runtime_id_text,
                    rodex_session_id_text,
                    registry_id_text,
                    internal_session_id_text,
                    codex_session_id_text,
                )
            except (TypeError, ValueError) as error:
                raise RodexRuntimeError("registered live tmux capability is malformed") from error
        if runtime.tmux_capability is not None and runtime.tmux_capability != capability:
            raise RodexRuntimeError("live tmux capability changed during discovery")
        return LiveRodexControl(
            proxy_path,
            event_path,
            codex_session_id,
            rodex_session_id,
            rodex_registry_id,
            registration_state,
            runtime_id,
            capability,
            tmux_runtime_capability=primary,
            tmux_session_name=session_name,
        )

    def rename(self, runtime: LiveTmuxSession, tmux_session_name: str) -> LiveTmuxSession:
        """Rename one exact tmux session and return its updated address."""
        session_name = tmux_session_name.strip()
        if not session_name:
            raise ValueError("tmux_session_name must be non-empty")
        if runtime.runtime_id is None:
            raise RodexRuntimeError("tmux rename requires a runtime incarnation")
        capability = self._resolve_registered_tmux_capability(runtime)
        action = shlex.join(("rename-session", "-t", capability.session_target, session_name))
        self._tmux(
            runtime,
            "if-shell",
            "-t",
            capability.pane_target,
            "-F",
            registered_primary_pane_if_shell_condition(capability),
            action,
            shlex.join(("run-shell", "false")),
            timeout_seconds=RODEX_TMUX_RENAME_TIMEOUT_SECONDS,
        )
        return replace(
            runtime,
            tmux_session_name=session_name,
            tmux_capability=capability,
        )

    def _resolve_bootstrap_tmux_capability(
        self,
        runtime: LiveTmuxSession,
    ) -> TmuxRuntimeCapability:
        """Resolve startup's random name once, then return immutable pane authority."""
        if runtime.runtime_id is None:
            raise RodexRuntimeError("tmux bootstrap requires a runtime incarnation")
        expected_primary = runtime.tmux_runtime_capability
        result = self._tmux(
            runtime,
            "display-message",
            "-p",
            "-t",
            expected_primary.pane_target
            if expected_primary is not None
            else _exact_tmux_pane_target(runtime.tmux_session_name),
            "-F",
            "\t".join(
                (
                    f"#{{{RODEX_SHARED_TMUX_PROTOCOL_OPTION}}}",
                    f"#{{{RODEX_SHARED_TMUX_SERVER_ID_OPTION}}}",
                    "#{session_name}",
                    "#{session_id}",
                    f"#{{{RODEX_PRIMARY_PANE_ID_OPTION}}}",
                    f"#{{{RODEX_RUNTIME_ID_OPTION}}}",
                )
            ),
            check=False,
        )
        fields = result.stdout.rstrip("\n").split("\t")
        if (
            result.returncode != 0
            or len(fields) != 6
            or fields[0] != RODEX_SHARED_TMUX_PROTOCOL
            or (expected_primary is None and fields[2] != runtime.tmux_session_name)
            or fields[5] != str(runtime.runtime_id)
            or (runtime.creation_server_id is not None and fields[1] != runtime.creation_server_id)
        ):
            raise RodexRuntimeError("startup tmux capability could not be verified")
        try:
            primary = TmuxRuntimeCapability(
                runtime.tmux_server_socket_path,
                parse_tmux_server_id(fields[1]),
                fields[3],
                fields[4],
                parse_rodex_runtime_id(fields[5]),
            )
        except ValueError as error:
            raise RodexRuntimeError("startup tmux capability is malformed") from error
        if expected_primary is not None and primary != expected_primary:
            raise RodexRuntimeError("startup tmux primary capability changed")
        return primary

    def _read_tmux_server_option(
        self,
        runtime: LiveTmuxSession,
        option_name: str,
        *,
        expected_server_id: str | None = None,
    ) -> str:
        arguments = ("show-options", "-s", "-v", option_name)
        result = (
            self._tmux(runtime, *arguments, check=False)
            if expected_server_id is None
            else self._server_capability_tmux(
                runtime,
                expected_server_id,
                *arguments,
                check=False,
            )
        )
        value = result.stdout.strip()
        return value if result.returncode == 0 else ""

    def _read_tmux_global_hook_command(
        self,
        runtime: LiveTmuxSession,
        hook_name: str,
        *,
        expected_server_id: str | None = None,
    ) -> str:
        arguments = ("show-hooks", "-g", hook_name)
        result = (
            self._tmux(runtime, *arguments, check=False)
            if expected_server_id is None
            else self._server_capability_tmux(
                runtime,
                expected_server_id,
                *arguments,
                check=False,
            )
        )
        if result.returncode != 0:
            return ""
        prefix, separator, command = result.stdout.strip().partition(" ")
        if prefix != hook_name or not separator:
            return ""
        return command.strip()

    def _read_tmux_root_key_command(
        self,
        runtime: LiveTmuxSession,
        key: str,
        *,
        expected_server_id: str | None = None,
    ) -> str:
        return self._read_tmux_key_command(
            runtime,
            table="root",
            key=key,
            expected_server_id=expected_server_id,
        )

    def _read_tmux_prefix_key_command(
        self,
        runtime: LiveTmuxSession,
        key: str,
        *,
        expected_server_id: str | None = None,
    ) -> str:
        return self._read_tmux_key_command(
            runtime,
            table="prefix",
            key=key,
            expected_server_id=expected_server_id,
        )

    def _read_tmux_key_command(
        self,
        runtime: LiveTmuxSession,
        *,
        table: str,
        key: str,
        expected_server_id: str | None = None,
    ) -> str:
        arguments = ("list-keys", "-T", table, key)
        result = (
            self._tmux(runtime, *arguments, check=False)
            if expected_server_id is None
            else self._server_capability_tmux(
                runtime,
                expected_server_id,
                *arguments,
                check=False,
            )
        )
        if result.returncode != 0 or not result.stdout.strip():
            return ""
        try:
            fields = shlex.split(result.stdout.strip())
        except ValueError:
            return ""
        if fields[:4] != ["bind-key", "-T", table, key] or len(fields) < 5:
            return ""
        return shlex.join(fields[4:])

    def _list_registered_tmux_capabilities(
        self,
        runtime: LiveTmuxSession,
        tmux_server_id: str,
    ) -> tuple[TmuxSessionCapability, ...]:
        """Validate the complete registered roster before returning any authority."""
        record_format = "\t".join(
            (
                "#{session_id}",
                f"#{{{RODEX_PRIMARY_PANE_ID_OPTION}}}",
                f"#{{{RODEX_RUNTIME_ID_OPTION}}}",
                f"#{{{RODEX_REGISTRATION_STATE_OPTION}}}",
                f"#{{{RODEX_SESSION_ID_OPTION}}}",
                f"#{{{RODEX_REGISTRY_ID_OPTION}}}",
                f"#{{{RODEX_INTERNAL_SESSION_ID_OPTION}}}",
                f"#{{{RODEX_CODEX_SESSION_ID_OPTION}}}",
            )
        )
        listed = self._tmux(
            runtime,
            "list-sessions",
            "-F",
            record_format,
            check=False,
        )
        if listed.returncode != 0:
            raise RodexRuntimeError("shared tmux roster is unavailable")
        capabilities: list[TmuxSessionCapability] = []
        for line in listed.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 8:
                raise RodexRuntimeError("shared tmux roster is malformed")
            if fields[3] != RODEX_REGISTRATION_REGISTERED:
                continue
            try:
                capabilities.append(
                    parse_tmux_session_capability(
                        runtime.tmux_server_socket_path,
                        tmux_server_id,
                        fields[0],
                        fields[1],
                        fields[2],
                        fields[4],
                        fields[5],
                        fields[6],
                        fields[7],
                    )
                )
            except (TypeError, ValueError) as error:
                raise RodexRuntimeError("registered shared tmux capability is malformed") from error
        for projection in (
            tuple(item.tmux_session_id for item in capabilities),
            tuple(item.tmux_primary_pane_id for item in capabilities),
            tuple(item.runtime_id for item in capabilities),
            tuple((item.registry_id, item.rodex_session_id) for item in capabilities),
            tuple((item.registry_id, item.internal_session_id) for item in capabilities),
            tuple((item.registry_id, item.codex_session_id) for item in capabilities),
        ):
            if len(projection) != len(set(projection)):
                raise RodexRuntimeError("registered shared tmux roster is ambiguous")
        return tuple(capabilities)

    def _resolve_registered_tmux_capability(
        self,
        runtime: LiveTmuxSession,
    ) -> TmuxSessionCapability:
        """Resolve one expected incarnation to its complete registered authority."""
        if runtime.runtime_id is None:
            raise RodexRuntimeError("registered tmux operation requires a runtime ID")
        expected_capability = runtime.tmux_capability
        protocol = self._read_tmux_server_option(
            runtime,
            RODEX_SHARED_TMUX_PROTOCOL_OPTION,
        )
        server_id_text = self._read_tmux_server_option(
            runtime,
            RODEX_SHARED_TMUX_SERVER_ID_OPTION,
        )
        if protocol != RODEX_SHARED_TMUX_PROTOCOL:
            raise RodexRuntimeError("registered tmux server protocol changed")
        try:
            server_id = parse_tmux_server_id(server_id_text)
        except ValueError as error:
            raise RodexRuntimeError("registered tmux server identity is invalid") from error
        if expected_capability is not None and expected_capability.tmux_server_id != server_id:
            raise RodexRuntimeError("registered tmux server incarnation changed")
        if runtime.creation_server_id is not None and runtime.creation_server_id != server_id:
            raise RodexRuntimeError("registered tmux server disagrees with the original creation receipt")
        matches = tuple(
            capability
            for capability in self._list_registered_tmux_capabilities(
                runtime,
                server_id,
            )
            if (
                capability == expected_capability
                if expected_capability is not None
                else capability.runtime_id == runtime.runtime_id
            )
        )
        if len(matches) != 1:
            detail = "not found" if not matches else "ambiguous"
            raise RodexRuntimeError(f"registered runtime {runtime.runtime_id} was {detail} on shared tmux")
        return matches[0]

    def _capability_tmux(
        self,
        runtime: LiveTmuxSession,
        capability: TmuxSessionCapability,
        *arguments: str,
    ) -> TmuxCommandResult:
        """Atomically fence every session-local read or mutation."""
        if not arguments:
            raise ValueError("tmux command arguments must be non-empty")
        return self._tmux(
            runtime,
            "if-shell",
            "-t",
            capability.pane_target,
            "-F",
            registered_primary_pane_if_shell_condition(capability),
            _tmux_command_queue(arguments),
            shlex.join(("run-shell", "false")),
        )

    def _server_capability_tmux(
        self,
        runtime: LiveTmuxSession,
        tmux_server_id: str,
        *arguments: str,
        check: bool = True,
    ) -> TmuxCommandResult:
        """Atomically fence one server-global action to its expected incarnation."""
        if not arguments:
            raise ValueError("tmux command arguments must be non-empty")
        return self._tmux(
            runtime,
            "if-shell",
            "-F",
            server_identity_if_shell_condition(tmux_server_id),
            _tmux_command_queue(arguments),
            shlex.join(("run-shell", "false")),
            check=check,
        )

    def initialise_session_ui(self, runtime: LiveTmuxSession) -> None:
        """Install a fresh Rodex UI after creating one new tmux runtime."""
        capability = self._resolve_registered_tmux_capability(runtime)
        self._install_shared_tmux_coordination(runtime, capability)
        self._configure_static_status(
            runtime,
            capability,
            publish_base_status=True,
        )
        self._install_terminal_key_contracts(runtime, capability)

    def prepare_runtime_upgrade(self, runtime: LiveTmuxSession) -> RetainedRuntimeUpgrade | None:
        """Recognize a retained older owner before touching its helpers or UI."""
        capability = self._resolve_registered_tmux_capability(runtime)
        command = self._read_tmux_server_option(
            runtime,
            RODEX_SHARED_TMUX_COORDINATOR_COMMAND_OPTION,
            expected_server_id=capability.tmux_server_id,
        )
        expected = sharing_coordinator_hook_command(
            self._python_executable,
            self._tmux_binary,
            runtime.tmux_server_socket_path,
            capability.tmux_server_id,
        )
        if not command or _shell_commands_are_equivalent(command, expected):
            return None
        interpreter = retained_coordinator_interpreter(command, tmux_binary=self._tmux_binary, capability=capability)
        return RetainedRuntimeUpgrade(
            interpreter,
            capability,
            runtime.tmux_session_name,
            command,
            self._codex_binary,
            self._tmux_binary,
            self._user_process_environment,
            self._run,
        )

    def reconcile_session_ui(self, runtime: LiveTmuxSession) -> None:
        """Refresh static UI configuration without replacing a transient claim."""
        capability = self._resolve_registered_tmux_capability(runtime)
        self._install_shared_tmux_coordination(runtime, capability)
        self._configure_static_status(
            runtime,
            capability,
            publish_base_status=False,
        )
        self._install_terminal_key_contracts(runtime, capability)

    def refresh_shared_tmux_coordination(self, runtime: LiveTmuxSession) -> None:
        """Reconcile the global coordinator for one verified registered runtime."""
        capability = self._resolve_registered_tmux_capability(runtime)
        self._install_shared_tmux_coordination(runtime, capability)

    def _install_shared_tmux_coordination(
        self,
        runtime: LiveTmuxSession,
        capability: TmuxSessionCapability,
    ) -> None:
        """Install only Rodex-owned server-global wake-hook slots."""
        command = sharing_coordinator_hook_command(
            self._python_executable,
            self._tmux_binary,
            runtime.tmux_server_socket_path,
            capability.tmux_server_id,
        )
        self._server_capability_tmux(
            runtime,
            capability.tmux_server_id,
            "set-option",
            "-so",
            RODEX_SHARED_TMUX_COORDINATOR_COMMAND_OPTION,
            command,
            check=False,
        )
        installed_command = self._read_tmux_server_option(
            runtime,
            RODEX_SHARED_TMUX_COORDINATOR_COMMAND_OPTION,
            expected_server_id=capability.tmux_server_id,
        )
        if installed_command != command:
            raise RodexRuntimeError("shared tmux coordinator belongs to a different Rodex installation")

        snapshot_action = shlex.join(
            (
                "set-option",
                "-F",
                "-t",
                capability.pane_target,
                RODEX_SHARING_ATTACHED_COUNT_OPTION,
                "#{session_attached}",
            )
        )
        self._capability_tmux(
            runtime,
            capability,
            *shlex.split(snapshot_action),
        )
        for event in RODEX_SHARED_TMUX_COORDINATION_HOOKS:
            hook_name = f"{event}[{RODEX_SHARED_TMUX_HOOK_INDEX}]"
            self._server_capability_tmux(
                runtime,
                capability.tmux_server_id,
                "set-option",
                "-go",
                hook_name,
                command,
                check=False,
            )
            verified_hook = self._read_tmux_global_hook_command(
                runtime,
                hook_name,
                expected_server_id=capability.tmux_server_id,
            )
            if not _shell_commands_are_equivalent(verified_hook, command):
                raise RodexRuntimeError(f"shared tmux hook slot {hook_name} was not installed exactly")

    def _configure_static_status(
        self,
        runtime: LiveTmuxSession,
        capability: TmuxSessionCapability,
        *,
        publish_base_status: bool,
    ) -> None:
        status = TmuxStatusPipeline(
            lambda *args: self._capability_tmux(runtime, capability, *args),
            capability.pane_target,
        )
        status.configure_base_status(
            reset_transient_claims=publish_base_status,
        )
        inactive = self._capability_tmux(
            runtime,
            capability,
            "show-options",
            "-q",
            "-v",
            "-t",
            capability.pane_target,
            POLICY_INACTIVE_OPTION,
        )
        reason = inactive.stdout.strip()
        if reason in POLICY_INACTIVE_REASONS:
            status.publish_timed(
                publisher=POLICY_STATUS_PUBLISHER,
                priority=StatusPriority.COMMAND_POLICY,
                presentation=TmuxStatusPresentation.message(reason),
                duration=POLICY_STATUS_SECONDS,
                capability=capability,
            )

    def _install_terminal_key_contracts(
        self,
        runtime: LiveTmuxSession,
        capability: TmuxSessionCapability,
    ) -> None:
        self._configure_detached_runtime_persistence(runtime, capability)
        self._install_shared_ctrl_c_guard(runtime, capability)
        self._install_ctrl_d_detach_binding(runtime, capability)
        self._install_mouse_toggle_fallback(runtime, capability)

    def _configure_detached_runtime_persistence(
        self,
        runtime: LiveTmuxSession,
        capability: TmuxSessionCapability,
    ) -> None:
        """Keep client detach distinct from ending a managed runtime."""
        self._server_capability_tmux(
            runtime,
            capability.tmux_server_id,
            "set-option",
            "-s",
            "exit-unattached",
            "off",
        )
        self._capability_tmux(
            runtime,
            capability,
            "set-option",
            "-t",
            capability.pane_target,
            "destroy-unattached",
            "off",
        )

    def _stage_tmux_session(
        self,
        runtime: LiveTmuxSession,
        workspace: Path,
        session_environment: Mapping[str, str],
    ) -> tuple[TmuxRuntimeCapability, frozenset[str]]:
        """Stage one exact inert pane and install its caller-owned environment."""
        if runtime.runtime_id is None:
            raise RodexRuntimeError("tmux creation requires a runtime incarnation")
        try:
            environment_entries = validated_user_environment_entries(session_environment)
        except ValueError as error:
            raise RodexRuntimeError("caller process environment is invalid") from error
        caller_environment_names = frozenset(name for name, _value in environment_entries)
        candidate_server_id = runtime.creation_server_id or secrets.token_hex(16)
        new_session_arguments = [
            "new-session",
            "-d",
            "-E",
            "-s",
            runtime.tmux_session_name,
            "-c",
            str(workspace),
            "/usr/bin/sleep",
            "30",
        ]
        new_session_arguments.extend(
            (
                ";",
                "set-option",
                "-t",
                _exact_tmux_pane_target(runtime.tmux_session_name),
                "destroy-unattached",
                "off",
                ";",
                "set-option",
                "-p",
                "-t",
                _exact_tmux_pane_target(runtime.tmux_session_name),
                "remain-on-exit",
                "on",
                ";",
                "set-option",
                "-t",
                _exact_tmux_pane_target(runtime.tmux_session_name),
                RODEX_RUNTIME_ID_OPTION,
                str(runtime.runtime_id),
                ";",
                "set-option",
                "-p",
                "-t",
                _exact_tmux_pane_target(runtime.tmux_session_name),
                RODEX_PANE_RUNTIME_ID_OPTION,
                str(runtime.runtime_id),
                ";",
                "set-option",
                "-F",
                "-t",
                _exact_tmux_pane_target(runtime.tmux_session_name),
                RODEX_PRIMARY_PANE_ID_OPTION,
                "#{pane_id}",
            )
        )
        creation_action = _tmux_command_queue(
            (
                "set-option",
                "-s",
                "exit-unattached",
                "off",
                ";",
                "set-option",
                "-g",
                "destroy-unattached",
                "off",
                ";",
                "set-option",
                "-g",
                "history-limit",
                str(RODEX_TMUX_HISTORY_LIMIT_LINES),
                ";",
                *new_session_arguments,
            )
        )
        server_matches_current_protocol = combine_tmux_if_shell_conditions(
            (f"#{{==:#{{{RODEX_SHARED_TMUX_PROTOCOL_OPTION}}},{RODEX_SHARED_TMUX_PROTOCOL}}}"),
            (f"#{{==:#{{{RODEX_SHARED_TMUX_SERVER_ID_OPTION}}},{candidate_server_id}}}"),
            (f"#{{==:#{{{RODEX_SERVER_RUNTIME_ID_OPTION}}},{runtime.runtime_id}}}"),
            "#{==:#{S:#{session_id}},}",
        )
        server_is_unclaimed = combine_tmux_if_shell_conditions(
            f"#{{==:#{{{RODEX_SHARED_TMUX_PROTOCOL_OPTION}}},}}",
            f"#{{==:#{{{RODEX_SHARED_TMUX_SERVER_ID_OPTION}}},}}",
            f"#{{==:#{{{RODEX_SERVER_RUNTIME_ID_OPTION}}},}}",
            "#{==:#{S:#{session_id}},}",
        )
        claim_action = _tmux_command_queue(
            (
                "set-option",
                "-s",
                RODEX_SHARED_TMUX_PROTOCOL_OPTION,
                RODEX_SHARED_TMUX_PROTOCOL,
                ";",
                "set-option",
                "-s",
                RODEX_SHARED_TMUX_SERVER_ID_OPTION,
                candidate_server_id,
                ";",
                "set-option",
                "-s",
                RODEX_SERVER_RUNTIME_ID_OPTION,
                str(runtime.runtime_id),
            )
        )
        self._tmux(
            runtime,
            "start-server",
            ";",
            "if-shell",
            "-F",
            server_is_unclaimed,
            claim_action,
            shlex.join(("run-shell", "true")),
            ";",
            "if-shell",
            "-F",
            server_matches_current_protocol,
            creation_action,
            shlex.join(("run-shell", "false")),
            environment=session_environment,
        )
        capability = self._resolve_bootstrap_tmux_capability(runtime)
        global_environment_names = self._read_tmux_global_environment_names(
            runtime,
            capability.tmux_server_id,
        )
        stale_global_environment_names = tuple(
            sorted(global_environment_names - caller_environment_names - TMUX_OWNED_CHILD_ENVIRONMENT_VARIABLES)
        )
        environment_action: list[tuple[str, ...]] = []
        for name, value in environment_entries:
            environment_action.append(
                (
                    "set-environment",
                    "-t",
                    capability.session_target,
                    "--",
                    name,
                    value,
                )
            )
        for name in stale_global_environment_names:
            environment_action.append(
                (
                    "set-environment",
                    "-r",
                    "-t",
                    capability.session_target,
                    "--",
                    name,
                )
            )
        environment_action.append(
            (
                "set-option",
                "-t",
                capability.pane_target,
                "update-environment",
                "",
            )
        )
        install_action = _tmux_source_command_queue(environment_action)
        source = _tmux_source_command_queue(
            (
                (
                    "if-shell",
                    "-t",
                    capability.pane_target,
                    "-F",
                    primary_pane_capability_if_shell_condition(capability),
                    install_action,
                    shlex.join(("run-shell", "false")),
                ),
            )
        )
        self._tmux(
            runtime,
            "source-file",
            "-",
            environment=session_environment,
            input_text=f"{source}\n",
        )
        return capability, caller_environment_names

    def _start_terminal_bridge(
        self,
        runtime: LiveTmuxSession,
        capability: TmuxRuntimeCapability,
        operation_id: str,
        daemon_path: Path,
        caller_environment_names: frozenset[str],
        *,
        environment: Mapping[str, str],
    ) -> None:
        """Replace the staged pane with a one-shot exact TTY handoff to ``rodexd``."""
        bridge_command = (
            self._python_executable,
            "-I",
            "-m",
            "rodex.terminal_bridge",
            "--daemon-socket",
            os.fspath(daemon_path),
            "--operation-id",
            operation_id,
            "--runtime-id",
            str(capability.runtime_id),
            "--tmux-server-id",
            capability.tmux_server_id,
            "--tmux-pane",
            capability.pane_target,
        )
        respawn_action = _tmux_command_queue(
            (
                "respawn-pane",
                "-k",
                "-t",
                capability.pane_target,
                *exact_environment_exec_command(
                    self._python_executable,
                    tuple(caller_environment_names),
                    bridge_command,
                    operation_id=operation_id,
                ),
                ";",
                "set-option",
                "-p",
                "-t",
                capability.pane_target,
                "remain-on-exit",
                "off",
            )
        )
        result = self._tmux(
            runtime,
            "if-shell",
            "-t",
            capability.pane_target,
            "-F",
            primary_pane_capability_if_shell_condition(capability),
            respawn_action,
            shlex.join(("run-shell", "false")),
            environment=environment,
        )
        if result.returncode != 0:
            raise RodexRuntimeError("terminal bridge could not replace the staged primary pane")

    def _read_tmux_global_environment_names(
        self,
        runtime: LiveTmuxSession,
        expected_server_id: str,
    ) -> frozenset[str]:
        arguments = ("show-environment", "-g", "-s")
        result = self._server_capability_tmux(
            runtime,
            expected_server_id,
            *arguments,
            check=False,
        )
        if result.returncode != 0:
            raise RodexRuntimeError("shared tmux global environment could not be read exactly")
        try:
            return _parse_tmux_shell_environment_names(result.stdout)
        except ValueError as error:
            raise RodexRuntimeError("shared tmux global environment is malformed") from error

    def attach(self, runtime: LiveTmuxSession) -> RodexAttachmentOutcome:
        """Attach the terminal and report whether its runtime remains live."""
        capability = self._resolve_registered_tmux_capability(runtime)
        notice: str | None = None
        if self._attach_notice is not None:
            with suppress(Exception):
                notice = self._attach_notice()
        if notice and isinstance(runtime, LiveRodexRuntime):
            with suppress(Exception):
                self._publish_tui_notice(
                    runtime.protocol_proxy_socket_path,
                    notice,
                    peer_identity=RuntimePeerIdentity(capability.runtime_id, capability.tmux_server_id),
                )
        environment = self._user_process_environment.copy()
        environment.pop("TMUX", None)
        attach_action = shlex.join(("attach-session", "-E", "-t", capability.session_target))
        self._tmux(
            runtime,
            "-T",
            RODEX_TMUX_REQUIRED_CLIENT_FEATURES,
            "if-shell",
            "-t",
            capability.pane_target,
            "-F",
            registered_primary_pane_if_shell_condition(capability),
            attach_action,
            shlex.join(("run-shell", "false")),
            interactive=True,
            environment=environment,
        )
        _erase_native_tmux_exit_message()
        return RodexAttachmentOutcome.DETACHED if self.session_exists(runtime) else RodexAttachmentOutcome.EXITED

    def _stable_tmux_session_target(self, runtime: LiveTmuxSession) -> str:
        target = self._lookup_tmux_session_target(runtime)
        if target is None:
            raise RodexRuntimeError(f"Rodex runtime {runtime.runtime_id} was not found")
        return target

    def _lookup_tmux_session_target(self, runtime: LiveTmuxSession) -> str | None:
        """Distinguish absent runtime/listener from failed or ambiguous discovery."""
        if runtime.runtime_id is None:
            return _exact_tmux_session_target(runtime.tmux_session_name)
        result = self._tmux(
            runtime,
            "list-sessions",
            "-F",
            f"#{{session_id}}\t#{{{RODEX_RUNTIME_ID_OPTION}}}",
            check=False,
        )
        if result.returncode != 0:
            if _tmux_endpoint_has_no_listener(runtime.tmux_server_socket_path):
                return None
            raise RodexRuntimeError("could not determine the tmux runtime inventory")
        expected_runtime_id = str(runtime.runtime_id)
        matches: list[str] = []
        for line in result.stdout.splitlines():
            tmux_session_id, separator, runtime_id = line.partition("\t")
            if not separator or not tmux_session_id.startswith("$") or not tmux_session_id[1:].isdigit():
                raise RodexRuntimeError("tmux runtime inventory is malformed")
            if runtime_id == expected_runtime_id:
                matches.append(tmux_session_id)
        if len(matches) > 1:
            raise RodexRuntimeError(f"Rodex runtime {expected_runtime_id} was advertised by multiple tmux sessions")
        return matches[0] if matches else None

    def session_exists(self, runtime: LiveTmuxSession) -> bool:
        """Return whether the exact recorded tmux session is still running."""
        if runtime.runtime_id is not None:
            return self._lookup_tmux_session_target(runtime) is not None
        return self._bootstrap_session_exists(runtime)

    def _bootstrap_session_exists(self, runtime: LiveTmuxSession) -> bool:
        """Check the unique random startup name before identity publication."""
        result = self._tmux(
            runtime,
            "has-session",
            "-t",
            _exact_tmux_session_target(runtime.tmux_session_name),
            check=False,
        )
        return result.returncode == 0

    def list_session_names(self, tmux_server_socket_path: Path) -> tuple[str, ...]:
        """List exact live names on one existing tmux server socket."""
        runtime = LiveTmuxSession(tmux_server_socket_path, "unused")
        result = self._tmux(
            runtime,
            "list-sessions",
            "-F",
            "#{session_name}",
            check=False,
        )
        if result.returncode != 0:
            return ()
        return tuple(name for line in result.stdout.splitlines() if (name := line.strip()))

    def capture_scrollback(self, runtime: LiveTmuxSession) -> tuple[str, ...]:
        """Read retained lines only from the capability's immutable primary pane."""
        capability = self._resolve_registered_tmux_capability(runtime)
        result = self._capability_tmux(
            runtime,
            capability,
            "capture-pane",
            "-p",
            "-S",
            "-",
            "-t",
            capability.pane_target,
        )
        return tuple(result.stdout.rstrip("\n").splitlines())

    def capture_scrollback_snapshot(self, runtime: LiveTmuxSession) -> TmuxScrollbackSnapshot:
        """Capture the primary pane text and boundary through one full capability."""
        capability = self._resolve_registered_tmux_capability(runtime)
        target = capability.pane_target
        result = self._capability_tmux(
            runtime,
            capability,
            "display-message",
            "-p",
            "-t",
            target,
            "-F",
            "#{history_size}",
            ";",
            "capture-pane",
            "-p",
            "-S",
            "-",
            "-t",
            target,
        )
        history_size_text, captured = _split_tmux_capture(result.stdout)
        if not history_size_text.isdigit():
            raise RodexRuntimeError("tmux returned an invalid history size")
        lines = _captured_tmux_lines(captured)
        history_line_count = int(history_size_text)
        if len(lines) < history_line_count:
            lines = (*lines, *("" for _ in range(history_line_count - len(lines))))
        return TmuxScrollbackSnapshot(lines, history_line_count)

    def capture_scrollback_state(self, runtime: LiveTmuxSession) -> TmuxScrollbackState:
        """Capture bounded state from the immutable primary pane and capability."""
        capability = self._resolve_registered_tmux_capability(runtime)
        target = capability.pane_target
        identity_format = "\t".join(
            (
                "#{history_size}",
                "#{session_id}",
                "#{window_id}",
                "#{pane_id}",
                "#{pane_pid}",
                f"#{{{RODEX_PROTOCOL_PROXY_SOCKET_OPTION}}}",
                f"#{{{RODEX_PROTOCOL_EVENT_SOCKET_OPTION}}}",
                f"#{{{RODEX_CODEX_SESSION_ID_OPTION}}}",
                f"#{{{RODEX_SESSION_ID_OPTION}}}",
                f"#{{{RODEX_REGISTRY_ID_OPTION}}}",
                f"#{{{RODEX_REGISTRATION_STATE_OPTION}}}",
                f"#{{{RODEX_RUNTIME_ID_OPTION}}}",
            )
        )
        result = self._capability_tmux(
            runtime,
            capability,
            "display-message",
            "-p",
            "-t",
            target,
            "-F",
            identity_format,
            ";",
            "capture-pane",
            "-p",
            "-S",
            f"-{RODEX_TMUX_SCROLLBACK_STATE_LINES}",
            "-t",
            target,
        )
        metadata, captured = _split_tmux_capture(result.stdout)
        history_size_text, separator, runtime_identity = metadata.partition("\t")
        if not separator or not history_size_text.isdigit() or not runtime_identity:
            raise RodexRuntimeError("tmux returned invalid scrollback state metadata")
        history_line_count = int(history_size_text)
        history_tail_count = min(
            history_line_count,
            RODEX_TMUX_SCROLLBACK_STATE_LINES,
        )
        lines = _captured_tmux_lines(captured)
        if len(lines) < history_tail_count:
            lines = (*lines, *("" for _ in range(history_tail_count - len(lines))))
        return TmuxScrollbackState(
            history_line_count=history_line_count,
            history_tail_lines=lines[:history_tail_count],
            visible_lines=lines[history_tail_count:],
            runtime_identity=runtime_identity,
        )

    def discover_current_tmux_pane_context(
        self,
        environment: Mapping[str, str] | None = None,
    ) -> CurrentTmuxPaneContext:
        """Resolve the exact session containing the calling process's tmux pane."""
        inherited = os.environ if environment is None else environment
        socket_path = _tmux_socket_path_from_environment(inherited.get("TMUX"))
        pane_id = _tmux_pane_id_from_environment(inherited.get("TMUX_PANE"))
        socket_runtime = LiveTmuxSession(socket_path, "unused")
        result = self._tmux(
            socket_runtime,
            "display-message",
            "-p",
            "-t",
            pane_id,
            "-F",
            ("#{session_name}\t#{session_id}\t#{window_id}\t#{pane_id}\t#{session_attached}"),
        )
        fields = result.stdout.rstrip("\n").split("\t")
        if (
            len(fields) != 5
            or not fields[0]
            or not fields[1].startswith("$")
            or not fields[1][1:].isdigit()
            or not fields[2].startswith("@")
            or not fields[2][1:].isdigit()
            or fields[3] != pane_id
        ):
            raise RodexRuntimeError("tmux returned an invalid current session context")
        try:
            attached_client_count = int(fields[4])
        except ValueError as error:
            raise RodexRuntimeError("tmux returned an invalid attached-client count") from error
        if attached_client_count < 0:
            raise RodexRuntimeError("tmux returned an invalid attached-client count")
        return CurrentTmuxPaneContext(
            tmux_session=LiveTmuxSession(socket_path, fields[0]),
            tmux_session_id=fields[1],
            tmux_window_id=fields[2],
            tmux_pane_id=pane_id,
            attached_client_count=attached_client_count,
        )

    def set_mouse_mode(self, runtime: LiveTmuxSession, mode: str) -> str:
        """Set, toggle, inherit, or inspect mouse mode for one exact session."""
        if mode not in {"on", "off", "toggle", "inherit", "status"}:
            raise ValueError(f"unsupported tmux mouse mode: {mode}")
        capability = self._resolve_registered_tmux_capability(runtime)
        target = capability.pane_target
        if mode == "inherit":
            self._capability_tmux(
                runtime,
                capability,
                "set-option",
                "-u",
                "-t",
                target,
                "mouse",
            )
        elif mode == "toggle":
            self._capability_tmux(
                runtime,
                capability,
                "set-option",
                "-t",
                target,
                "mouse",
            )
        elif mode != "status":
            self._capability_tmux(
                runtime,
                capability,
                "set-option",
                "-t",
                target,
                "mouse",
                mode,
            )
        readback = self._capability_tmux(
            runtime,
            capability,
            "show-options",
            "-A",
            "-v",
            "-t",
            target,
            "mouse",
        )
        value = readback.stdout.strip()
        if value not in {"on", "off"}:
            raise RodexRuntimeError(f"tmux returned an invalid mouse mode: {value}")
        return value

    def stop(self, runtime: LiveTmuxSession, *, check: bool = True) -> None:
        """Stop exactly one tmux session, allowing its supervisor to clean up."""
        if runtime.runtime_id is None:
            raise RodexRuntimeError("tmux stop requires a runtime incarnation")
        if runtime.tmux_capability is not None:
            capability = self._resolve_registered_tmux_capability(runtime)
            tmux_session_id = capability.session_target
            pane_target = capability.pane_target
            condition = runtime_destruction_if_shell_condition(capability)
        else:
            if runtime.creation_server_id is None:
                raise RodexRuntimeError("tmux stop requires registered authority or its original creation receipt")
            bootstrap_capability = self._resolve_bootstrap_tmux_capability(runtime)
            tmux_session_id = bootstrap_capability.session_target
            pane_target = bootstrap_capability.pane_target
            condition = runtime_destruction_if_shell_condition(bootstrap_capability)
        self._tmux(
            runtime,
            "if-shell",
            "-t",
            pane_target,
            "-F",
            condition,
            shlex.join(("kill-session", "-t", tmux_session_id)),
            shlex.join(("run-shell", "false")),
            check=check,
        )

    def _stop_startup_runtime(
        self,
        runtime: LiveTmuxSession,
        *,
        failure: BaseException | None = None,
    ) -> None:
        """Clean up only the runtime incarnation published during tmux creation."""
        try:
            self.stop(runtime, check=False)
        except BaseException as cleanup_failure:
            if failure is not None:
                failure.add_note(f"tmux startup cleanup also failed: {cleanup_failure}")
            elif not isinstance(cleanup_failure, RodexRuntimeError):
                raise

    def _wait_for_primary_codex_session_id(
        self,
        runtime: LiveRodexRuntime,
        *,
        requested_codex_session_id: CodexSessionId | None = None,
    ) -> CodexSessionId:
        deadline = self._monotonic() + self._startup_timeout_seconds
        last_error: BaseException | None = None
        server_admitted = False
        while self._monotonic() < deadline:
            if not self._bootstrap_session_exists(runtime):
                detail = _read_runtime_error_detail(runtime.app_server_log_path)
                if requested_codex_session_id is not None and _codex_reports_missing_session(
                    detail, requested_codex_session_id
                ):
                    raise RodexCodexSessionNotFoundError(
                        f"Codex has no saved session for exact identity {requested_codex_session_id}"
                    )
                suffix = f": {detail}" if detail else ""
                raise RodexRuntimeError(f"Codex exited before its session was ready{suffix}")
            if runtime.protocol_proxy_socket_path.exists():
                try:
                    if runtime.runtime_id is None or runtime.creation_server_id is None:
                        raise RodexRuntimeError("startup protocol discovery requires its original creation receipt")
                    peer_identity = RuntimePeerIdentity(runtime.runtime_id, runtime.creation_server_id)
                    if not server_admitted:
                        self._require_app_server_version(runtime.protocol_proxy_socket_path, peer_identity)
                        server_admitted = True
                    thread_id = read_primary_thread_id(
                        runtime.protocol_proxy_socket_path,
                        peer_identity=peer_identity,
                        connector=self._connect,
                    )
                except ValueError as error:
                    raise RodexRuntimeError(str(error)) from error
                except (ConnectionClosed, InvalidHandshake, OSError, TimeoutError) as error:
                    last_error = error
                else:
                    if thread_id is not None:
                        try:
                            return parse_codex_session_id(thread_id)
                        except ValueError as error:
                            raise RodexRuntimeError(
                                f"primary TUI acknowledged an invalid Codex session ID: {thread_id!r}"
                            ) from error
            self._sleep(_POLL_INTERVAL_SECONDS)

        detail = _read_runtime_error_detail(runtime.app_server_log_path)
        if not detail and last_error is not None:
            detail = str(last_error)
        suffix = f": {detail}" if detail else ""
        raise RodexRuntimeError(f"timed out waiting for the primary Codex session acknowledgement{suffix}")

    def _require_app_server_version(self, socket_path: Path, peer_identity: RuntimePeerIdentity) -> None:
        with verified_runtime_connection(
            self._connect,
            socket_path,
            peer_identity=peer_identity,
            uri=f"ws://localhost{CONTROL_CONNECTION_PATH}",
            compression=None,
            open_timeout=1,
            close_timeout=1,
        ) as websocket:
            websocket.send(json.dumps(CODEX_APP_SERVER.initialize_request(0, RODEX_RUNTIME_APP_SERVER_CLIENT)))
            initialized = _receive_response(websocket, 0)
            CODEX_APP_SERVER.require_minimum_version(initialized)
            websocket.send(json.dumps(CODEX_APP_SERVER.initialized_notification()))

    def _tmux(
        self,
        runtime: LiveTmuxSession,
        *arguments: str,
        check: bool = True,
        interactive: bool = False,
        environment: dict[str, str] | None = None,
        input_text: str | None = None,
        timeout_seconds: float | None = None,
    ) -> TmuxCommandResult:
        deadline = RODEX_TMUX_COMMAND_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
        executor = SyncTmuxExecutor(
            self._tmux_binary,
            runtime.tmux_server_socket_path,
            runner=self._run,
            timeout_seconds=deadline,
        )
        result = executor.run(
            arguments,
            mode="interactive" if interactive else "captured",
            environment=environment,
            input_text=input_text,
        )
        if result.timed_out:
            raise RodexRuntimeError(f"tmux command timed out after {deadline:g}s: {arguments[0]}")
        if result.unavailable:
            raise RodexRuntimeError(result.stderr or "tmux command is unavailable")
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout or "tmux command failed").strip()
            raise RodexRuntimeError(detail)
        return result

    def _install_shared_ctrl_c_guard(
        self,
        runtime: LiveTmuxSession,
        capability: TmuxSessionCapability,
    ) -> None:
        command = shared_ctrl_c_binding_command(capability)
        self._install_owned_root_key_binding(
            runtime,
            capability,
            key="C-c",
            command=command,
            owner_option=RODEX_SHARED_TMUX_CTRL_C_COMMAND_OPTION,
            contract_name="shared Ctrl-C safety guard",
        )

    def _install_ctrl_d_detach_binding(
        self,
        runtime: LiveTmuxSession,
        capability: TmuxSessionCapability,
    ) -> None:
        self._install_owned_root_key_binding(
            runtime,
            capability,
            key="C-d",
            command="detach-client",
            owner_option=RODEX_SHARED_TMUX_CTRL_D_COMMAND_OPTION,
            contract_name="Ctrl-D detach contract",
        )

    def _install_mouse_toggle_fallback(
        self,
        runtime: LiveTmuxSession,
        capability: TmuxSessionCapability,
    ) -> None:
        """Replace only tmux's stock prefix-m action with the Rodex mouse toggle."""
        existing_command = self._read_tmux_prefix_key_command(
            runtime,
            "m",
            expected_server_id=capability.tmux_server_id,
        )
        if _shell_commands_are_equivalent(existing_command, RODEX_TMUX_MOUSE_TOGGLE_COMMAND):
            return
        if existing_command and not _shell_commands_are_equivalent(
            existing_command,
            TMUX_STOCK_PREFIX_M_COMMAND,
        ):
            return
        self._server_capability_tmux(
            runtime,
            capability.tmux_server_id,
            "bind-key",
            "-T",
            "prefix",
            "m",
            RODEX_TMUX_MOUSE_TOGGLE_COMMAND,
        )
        installed_command = self._read_tmux_prefix_key_command(
            runtime,
            "m",
            expected_server_id=capability.tmux_server_id,
        )
        if _shell_commands_are_equivalent(installed_command, RODEX_TMUX_MOUSE_TOGGLE_COMMAND):
            return
        if installed_command and not _shell_commands_are_equivalent(
            installed_command,
            TMUX_STOCK_PREFIX_M_COMMAND,
        ):
            return
        raise RodexRuntimeError("Ctrl-b m mouse fallback was not installed exactly")

    def _install_owned_root_key_binding(
        self,
        runtime: LiveTmuxSession,
        capability: TmuxSessionCapability,
        *,
        key: str,
        command: str,
        owner_option: str,
        contract_name: str,
    ) -> None:
        """Claim and verify one Rodex-owned root key on its dedicated server."""
        existing_command = self._read_tmux_root_key_command(
            runtime,
            key,
            expected_server_id=capability.tmux_server_id,
        )
        owned_command = self._read_tmux_server_option(
            runtime,
            owner_option,
            expected_server_id=capability.tmux_server_id,
        )
        if owned_command and not _shell_commands_are_equivalent(owned_command, command):
            raise RodexRuntimeError(f"{contract_name} command is owned by a different Rodex installation")
        if existing_command and not _shell_commands_are_equivalent(
            existing_command,
            command,
        ):
            if owned_command:
                raise RodexRuntimeError(f"{contract_name} binding changed after Rodex claimed it")
            raise RodexRuntimeError(f"cannot install the {contract_name}: root {key} already has a non-Rodex binding")
        self._server_capability_tmux(
            runtime,
            capability.tmux_server_id,
            "set-option",
            "-so",
            owner_option,
            command,
            check=False,
        )
        installed_command = self._read_tmux_server_option(
            runtime,
            owner_option,
            expected_server_id=capability.tmux_server_id,
        )
        if installed_command != command:
            raise RodexRuntimeError(f"{contract_name} binding belongs to a different Rodex installation")
        if not existing_command:
            claimed_binding = self._read_tmux_root_key_command(
                runtime,
                key,
                expected_server_id=capability.tmux_server_id,
            )
            if claimed_binding and not _shell_commands_are_equivalent(
                claimed_binding,
                command,
            ):
                raise RodexRuntimeError(f"{contract_name} binding changed while Rodex claimed it")
            self._server_capability_tmux(
                runtime,
                capability.tmux_server_id,
                "bind-key",
                "-n",
                key,
                command,
            )
        verified_command = self._read_tmux_root_key_command(
            runtime,
            key,
            expected_server_id=capability.tmux_server_id,
        )
        if not _shell_commands_are_equivalent(verified_command, command):
            raise RodexRuntimeError(f"{contract_name} was not installed exactly")


def _erase_native_tmux_exit_message() -> None:
    """Remove tmux's mandatory successful-client exit line from a real terminal."""
    if not sys.stdout.isatty():
        return
    sys.stdout.write("\x1b[1A\x1b[2K\r")
    sys.stdout.flush()


def default_runtime_root_path() -> Path:
    """Resolve the shared runtime root without creating or changing it."""
    configured = os.environ.get("RODEX_RUNTIME_DIR")
    if configured:
        return Path(os.path.abspath(Path(configured).expanduser()))

    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime:
        candidate = Path(os.path.abspath(Path(xdg_runtime).expanduser())) / "rodex"
        if len(os.fsencode(candidate / RODEX_DAEMON_SOCKET_NAME)) <= SUN_PATH_MAX_BYTES:
            return candidate
    return Path("/tmp") / f"rodex-{os.getuid()}"


def current_tmux_server_socket_paths() -> tuple[Path, ...]:
    """Inventory current isolated-runtime sockets without admitting old contracts."""
    return tuple(sorted(path for path in default_runtime_root_path().glob(RODEX_TMUX_SOCKET_PATTERN) if path.is_socket()))


def default_runtime_root() -> Path:
    """Return a prepared private runtime directory shared by Rodex sessions."""
    return _prepare_runtime_root(default_runtime_root_path())


def _dispatch_registered_main_model_interaction(
    request: InteractionRequest,
    context: AnalyticsRuntimeConfig | None,
    config: RuntimeServiceConfig,
    protocol_proxy: CodexProtocolProxy | None,
    recovery: ServerOverloadedRecoveryController | None = None,
    context_steering: ContextThresholdSteeringController | None = None,
) -> InteractionResult:
    # Composition occurs here to keep the runtime/control dependency acyclic.
    from rodex_registry import lookup_rodex_session_names

    from .exact_turn_mutation import ExactTurnMutationCoordinator

    if context is None or context.rodex_sessions_id is None or context.codex_session_id is None:
        return InteractionResult(DeliveryStatus.REJECTED, "runtime registration is not complete")
    if request.expected_thread_id != str(context.codex_session_id):
        return InteractionResult(DeliveryStatus.REJECTED, "main chat is not the registered model thread")

    def revalidate_main_binding() -> None:
        if protocol_proxy is None:
            raise RodexRuntimeError("main conversation is unavailable")
        protocol_proxy.validate_primary_model_binding(request)

    revalidate_main_binding()

    def admit_dispatch() -> None:
        revalidate_main_binding()
        if recovery is not None:
            recovery.admit_dispatch(request)
        if context_steering is not None:
            context_steering.admit_dispatch(request)

    names = lookup_rodex_session_names(context.rodex_sessions_id, context.rodex_database_path)
    if names is None:
        return InteractionResult(DeliveryStatus.REJECTED, "registered session no longer exists")
    coordinator = ExactTurnMutationCoordinator(
        context.rodex_database_path,
        RodexRuntimeLauncher(config.codex_binary, config.tmux_binary),
        CodexControlClient(),
    )
    if request.operation == InteractionOperation.MESSAGE and request.start_model_turn:
        assert request.text is not None
        _target, dispatch = coordinator.start(
            names.display_name,
            request.text,
            dispatch_id=request.dispatch_id,
            expected_runtime_id=str(config.runtime_id),
            expected_thread_id=str(context.codex_session_id),
            before_dispatch=admit_dispatch,
        )
        return InteractionResult(DeliveryStatus.MODEL_TURN_STARTED, value=asdict(dispatch))
    if request.operation == InteractionOperation.STEER:
        assert request.text is not None and request.expected_turn_id is not None
        _target, dispatch = coordinator.steer(
            names.display_name,
            request.expected_turn_id,
            request.text,
            dispatch_id=request.dispatch_id,
            expected_runtime_id=str(config.runtime_id),
            expected_thread_id=str(context.codex_session_id),
            before_dispatch=admit_dispatch,
        )
        return InteractionResult(DeliveryStatus.COMPLETED, value=asdict(dispatch))
    return InteractionResult(DeliveryStatus.REJECTED, "unsupported main model interaction")


def run_runtime_service(
    config: RuntimeServiceConfig,
    *,
    terminal_fd: int,
    terminal_environment: Mapping[str, str],
    stop: Event,
    on_started: Callable[[], None] = lambda: None,
    on_analytics_activated: Callable[[AnalyticsRuntimeConfig], None] = lambda _config: None,
    on_analytics_event: Callable[[Mapping[str, Any]], None] = lambda _event: None,
    on_process_started: Callable[[str, OwnedProcessGroup], None] = lambda _kind, _group: None,
    on_process_stopped: Callable[[str, OwnedProcessGroup], None] = lambda _kind, _group: None,
    process_lifecycle: RuntimeProcessLifecycle | None = None,
    on_terminal_gateway_ready: Callable[[Callable[[], None], Callable[[], None]], None] = (
        lambda _supervisor_wake, _terminal_resize: None
    ),
) -> int:
    """Own one daemon-managed runtime and always release its transferred pane TTY."""
    lifecycle = process_lifecycle or RuntimeProcessLifecycle(on_process_started, on_process_stopped)
    try:
        _require_runtime_not_stopped(stop)
        return _run_runtime_service(
            config,
            terminal_fd=terminal_fd,
            terminal_environment=terminal_environment,
            stop=stop,
            on_started=on_started,
            on_analytics_activated=on_analytics_activated,
            on_analytics_event=on_analytics_event,
            process_lifecycle=lifecycle,
            on_terminal_gateway_ready=on_terminal_gateway_ready,
        )
    finally:
        try:
            lifecycle.close()
        finally:
            with suppress(OSError):
                os.close(terminal_fd)


def _run_runtime_service(
    config: RuntimeServiceConfig,
    *,
    terminal_fd: int,
    terminal_environment: Mapping[str, str],
    stop: Event,
    on_started: Callable[[], None],
    on_analytics_activated: Callable[[AnalyticsRuntimeConfig], None],
    on_analytics_event: Callable[[Mapping[str, Any]], None],
    process_lifecycle: RuntimeProcessLifecycle,
    on_terminal_gateway_ready: Callable[[Callable[[], None], Callable[[], None]], None],
) -> int:
    """Own one daemon-managed app-server, proxy, analytics task, and Codex TUI."""
    user_environment = config.environment
    unexpected_terminal_names = set(terminal_environment) - TMUX_OWNED_CHILD_ENVIRONMENT_VARIABLES
    if unexpected_terminal_names:
        raise RodexRuntimeError("terminal bridge environment contains caller-owned names")
    user_environment.update(terminal_environment)
    # The policy socket belongs to this reservation's App Server, never to the
    # caller baseline inherited from another managed runtime.
    user_environment.pop(POLICY_SOCKET_ENV, None)
    codex_binary = config.codex_binary
    app_server_socket_path = config.app_server_socket_path
    app_server_log_path = config.app_server_log_path
    protocol_proxy_socket_path = config.protocol_proxy_socket_path
    protocol_event_socket_path = config.protocol_event_socket_path
    tmux_binary = config.tmux_binary
    tmux_server_socket_path = config.tmux_server_socket_path
    codex_arguments = config.codex_arguments
    tmux_pane_target = config.tmux_pane_target
    tmux_runtime_capability = _resolve_runtime_service_tmux_capability(
        tmux_binary,
        tmux_server_socket_path,
        tmux_pane_target,
        config.runtime_id,
        config.tmux_server_id,
    )
    peer_identity = RuntimePeerIdentity(config.runtime_id, config.tmux_server_id)
    app_endpoint = ExclusiveUnixEndpoint(app_server_socket_path, allow_child_alias=True)
    app_server: subprocess.Popen[bytes] | None = None
    terminal_gateway: TerminalSessionGateway | None = None
    input_presentation: InputInterceptorPresentation | None = None
    protocol_proxy: CodexProtocolProxy | None = None
    protocol_event_tap: CodexProtocolEventTap | None = None
    context_status_observer: CodexContextStatusObserver | None = None
    working_status_observer: CodexWorkingStatusObserver | None = None
    runtime_path_keepalive: _RuntimePathKeepalive | None = None
    diagnostic_relay: _RuntimeDiagnosticRelay | None = None
    agent_observer_controller: AgentObserverCoordinator | None = None
    server_overloaded_recovery: ServerOverloadedRecoveryController | None = None
    context_threshold_steering: ContextThresholdSteeringController | None = None
    interaction_pipeline = SessionInteractionPipeline(input_text_hook=load_user_prompt_hook(environment=user_environment))
    prompt_expansion_display = PromptExpansionDisplay()
    projection_guard = ProtocolProjectionGuard()
    presentation_pipeline = RuntimePresentationPipeline(projection_guard)
    presentation_policy_interaction = PresentationPolicyInteractionAdapter(
        interaction_pipeline,
        presentation_pipeline,
        str(config.runtime_id),
    )
    registered_interaction_context: AnalyticsRuntimeConfig | None = None
    registration_deadline: float | None = time.monotonic() + RODEX_REGISTRATION_TIMEOUT_SECONDS
    analytics_activation_deadline: float | None = None
    command_policy_status = CommandPolicyStatus(tmux_binary, tmux_runtime_capability, tmux_pane_target)
    command_policy = CommandPolicyBroker(
        config.command_policy_socket_path,
        str(config.runtime_id),
        command_policy_status.allowed,
        environment={**user_environment, "PWD": os.fspath(config.workspace)},
    )
    policy_inactive_reason: str | None = None
    temporary_policy_trust: NativePolicyHookTrust | None = None
    try:
        app_endpoint.acquire()
        with _open_private_runtime_log(app_server_log_path) as log:
            diagnostic_relay = _RuntimeDiagnosticRelay(log)
            diagnostic_relay.start()
            server_overloaded_recovery = ServerOverloadedRecoveryController(
                interaction_pipeline,
                logger=lambda message: diagnostic_relay.write(f"{message}\n".encode()),
            )
            context_threshold_steering = ContextThresholdSteeringController(
                interaction_pipeline,
                logger=lambda message: diagnostic_relay.write(f"{message}\n".encode()),
            )
            _require_runtime_not_stopped(stop)
            if not config.workspace.is_dir():
                raise RodexRuntimeError(f"runtime workspace is no longer a directory: {config.workspace}")
            user_environment["PWD"] = os.fspath(config.workspace)
            command_policy.start()
            # The reserved endpoint is App Server state, never TUI environment.
            app_server_environment = {**user_environment, POLICY_SOCKET_ENV: str(config.command_policy_socket_path)}
            user_environment.pop(POLICY_SOCKET_ENV, None)
            inject_policy = True
            # Probe native inventory, optionally restart with exact temporary
            # trust, then fall back without our hook if verification fails.
            for _policy_attempt in range(3):
                app_server = process_lifecycle.start(
                    "app-server",
                    CODEX_APP_SERVER.command(
                        codex_binary,
                        app_server_socket_path,
                        command_policy_hook=policy_hook_override() if inject_policy else None,
                        command_policy_trust=(
                            temporary_policy_trust.configuration_override()
                            if temporary_policy_trust is not None
                            else None
                        ),
                    ),
                    stdin=subprocess.DEVNULL,
                    stdout=diagnostic_relay,
                    stderr=subprocess.STDOUT,
                    env=app_server_environment,
                    cwd=config.workspace,
                )
                command_policy.bind_app_server(app_server)
                _wait_for_app_server_socket(app_server, app_server_socket_path, stop)
                _require_runtime_not_stopped(stop)
                app_endpoint.retain_bound_path()
                if app_endpoint.bound_alias is not None:
                    require_unix_listener_process(app_server_socket_path, app_server)
                if not inject_policy:
                    break
                policy_admission = policy_hook_admission(
                    app_server_socket_path,
                    app_server,
                    config.workspace,
                    tuple(codex_arguments),
                    expected_trust=temporary_policy_trust,
                )
                policy_inactive_reason = policy_admission.inactive_reason
                if policy_inactive_reason is None and policy_admission.temporary_trust is None:
                    break
                # Only the provisional pre-TUI server is replaced. Untrusted native
                # onboarding otherwise prevents Rodex's thread-before-attach gate.
                process_lifecycle.stop("app-server")
                app_server = None
                app_endpoint.close()
                app_endpoint.acquire()
                _require_runtime_not_stopped(stop)
                inject_policy = policy_inactive_reason is None
                temporary_policy_trust = policy_admission.temporary_trust if inject_policy else None
            else:
                raise RodexRuntimeError("native command policy admission did not converge")
            if policy_inactive_reason is not None:
                command_policy_status.inactive(policy_inactive_reason)
            else:
                command_policy_status.active()
            agent_observer_controller = AgentObserverCoordinator(
                tmux_binary,
                tmux_runtime_capability,
                tmux_pane_target,
                protocol_event_socket_path,
                interaction_pipeline=interaction_pipeline,
                projection_guard=projection_guard,
            )
            tool_call_status = TmuxToolCallStatus(
                tmux_binary,
                tmux_runtime_capability,
                tmux_pane_target,
            )
            tool_call_status.update(0)
            context_status = TmuxContextStatus(
                tmux_binary,
                tmux_runtime_capability,
                tmux_pane_target,
            )
            context_status.update(context_status_segment(None))

            def publish_context_status(rendered_status: str) -> None:
                # Display failure must not skip the percentage callback which
                # can revoke a pending steer after usage drops below threshold.
                projection_guard.observe("context-status-render", context_status.update, rendered_status)

            def observe_context_percent(thread_id: str, context_percent: float, connection_generation: str) -> None:
                if not projection_guard.observe(
                    "context-steering-percent",
                    context_threshold_steering.observe_context_percent,
                    thread_id,
                    context_percent,
                    connection_generation=connection_generation,
                ):
                    projection_guard.observe("context-steering-reset", context_threshold_steering.reset_after_disconnect)

            live_context_observer = CodexContextStatusObserver(
                publish_context_status,
                on_context_percent=observe_context_percent,
                codex_sessions_root=config.analytics.codex_sessions_root,
            )
            context_status_observer = live_context_observer
            working_status = TmuxWorkingStatus(
                tmux_binary,
                tmux_runtime_capability,
                tmux_pane_target,
            )
            working_status.update(False)

            def publish_working_state(working: bool) -> None:
                if terminal_gateway is not None:
                    terminal_gateway.set_working(working)
                working_status.update(working)

            live_working_observer = CodexWorkingStatusObserver(publish_working_state)
            working_status_observer = live_working_observer
            if config.analytics.codex_session_id is not None:
                configured_root_thread_id = str(config.analytics.codex_session_id)
                live_working_observer.bind_root_thread(configured_root_thread_id)
                context_threshold_steering.bind_root_thread(configured_root_thread_id)
            live_event_tap = CodexProtocolEventTap(protocol_event_socket_path, peer_identity=peer_identity)
            protocol_event_tap = live_event_tap
            live_event_tap.start()
            primary_output_projections = [
                ("working-status", live_working_observer.observe_protocol_event),
            ]
            # These observers produce automatic model actions, not just pixels.
            # Lost observation must revoke pending work, even as native traffic
            # continues. Resets clear admission evidence before external cancel.
            projection_failure_resets = {}
            if server_overloaded_recovery is not None:
                primary_output_projections.append(
                    ("overload-recovery", server_overloaded_recovery.observe_protocol_event)
                )
                projection_failure_resets["overload-recovery"] = server_overloaded_recovery.reset_after_disconnect

            def publish_primary_server_message(
                message: str | bytes,
                event: dict[str, Any] | None,
            ) -> None:
                projection_guard.observe(
                    "presentation-output",
                    presentation_pipeline.observe_native_output,
                    event,
                    source_bytes=sys.getsizeof(message),
                )
                for participant_name, observe in primary_output_projections:
                    if not projection_guard.observe(participant_name, observe, event):
                        reset = projection_failure_resets.get(participant_name)
                        if reset is not None:
                            projection_guard.observe(f"{participant_name}-reset", reset)
                if event is not None:
                    projection_guard.observe("analytics", on_analytics_event, event)

            def observe_primary_client_message(
                _message: str | bytes,
                request: dict[str, Any] | None,
            ) -> None:
                projection_guard.observe("presentation-input", presentation_pipeline.observe_protocol_input, request)

            lifecycle_participants = [
                presentation_pipeline,
                live_context_observer,
                live_working_observer,
                context_threshold_steering,
            ]
            if server_overloaded_recovery is not None:
                lifecycle_participants.append(server_overloaded_recovery)
            if agent_observer_controller is not None:
                lifecycle_participants.append(agent_observer_controller)
            primary_connection_lifecycle = PrimaryConnectionLifecycleCoordinator(lifecycle_participants)

            def dispatch_model_interaction(request: InteractionRequest) -> InteractionResult:
                return _dispatch_registered_main_model_interaction(
                    request,
                    registered_interaction_context,
                    config,
                    protocol_proxy,
                    server_overloaded_recovery,
                    context_threshold_steering,
                )

            primary_pane = TmuxPaneController(
                tmux_binary,
                tmux_runtime_capability,
                tmux_pane_target,
                runner=subprocess.run,
                primary=True,
            )
            native_tui_process = BoundProcessOwner()
            protocol_proxy = CodexProtocolProxy(
                protocol_proxy_socket_path,
                app_server_socket_path,
                ToolCallCounter(tool_call_status.update),
                publish_primary_server_message,
                primary_connection_lifecycle,
                app_server_process=app_server,
                native_tui_process=native_tui_process,
                on_primary_client_message=observe_primary_client_message,
                interaction_pipeline=interaction_pipeline,
                peer_identity=peer_identity,
                primary_pane=primary_pane,
                model_message_sender=dispatch_model_interaction,
                event_tap=live_event_tap,
                projection_guard=projection_guard,
                prompt_expansion_display=prompt_expansion_display,
                context_observer=live_context_observer,
                context_steering=context_threshold_steering,
                agent_observer=agent_observer_controller,
            )
            protocol_proxy.start()
            terminal_profile = primary_pane.terminal_profile()
            log.write(f"Rodex terminal profile: {terminal_profile.name}\n".encode())
            if not terminal_profile.verified:
                log.write(
                    b"Unverified terminal profile: native relay and terminal-owned replies; "
                    b"local reconstruction disabled.\n"
                )
            log.flush()
            input_presentation = InputInterceptorPresentation(
                interaction_pipeline,
                INPUT_INTERCEPTORS,
                tmux_runtime_capability,
                primary_pane,
                terminal_profile=terminal_profile,
            )

            runtime_path_keepalive = _RuntimePathKeepalive(
                (
                    app_server_log_path.parent,
                    tmux_server_socket_path,
                    app_endpoint.bound_alias or app_server_socket_path,
                    app_server_log_path,
                    protocol_proxy_socket_path,
                    protocol_event_socket_path,
                    config.command_policy_socket_path,
                    app_endpoint.lock_path,
                    protocol_proxy_socket_path.with_suffix(".sock.lock"),
                    protocol_event_socket_path.with_suffix(".sock.lock"),
                    config.command_policy_socket_path.with_suffix(".sock.lock"),
                )
            )

            def stop_tui_after_keepalive_failure(_error: RodexRuntimeError) -> None:
                process_lifecycle.stop("native-tui")

            runtime_path_keepalive.failure_callback = stop_tui_after_keepalive_failure
            try:
                runtime_path_keepalive.start()
            except RodexRuntimeError as error:
                _record_runtime_path_keepalive_failure(log, error)
                raise
            tui_command = [
                codex_binary,
                # Rodex enforces the minimum App Server version itself. An interactive
                # updater here would block thread registration before attach.
                "--config",
                "check_for_update_on_startup=false",
                # Decorative redraws otherwise drive every managed PTY at ~30 Hz.
                # Later explicit Codex arguments can opt animations back in.
                "--config",
                "tui.animations=false",
                "--no-alt-screen",
                "--remote",
                f"unix://{protocol_proxy_socket_path}",
                *codex_arguments,
            ]
            tui_options: dict[str, object] = {"env": user_environment, "cwd": config.workspace}
            requested_codex_session_id = _requested_exact_codex_resume(codex_arguments)
            if requested_codex_session_id is not None:
                # Startup happens before attach, so preserve exact-resume failures where
                # the outer launcher can report them instead of losing the dead pane.
                tui_options["stderr"] = diagnostic_relay
            active_writer_deadline = (
                None
                if requested_codex_session_id is None
                else time.monotonic() + CODEX_ACTIVE_WRITER_HANDOFF_TIMEOUT_SECONDS
            )
            while True:
                _require_runtime_not_stopped(stop)
                attempt_log_offset = os.fstat(log.fileno()).st_size
                if terminal_gateway is not None:
                    diagnostic_relay.bind_supervisor_wake(None)
                    terminal_gateway.close()
                    terminal_gateway = None
                terminal_gateway = TerminalSessionGateway(
                    tui_command,
                    **tui_options,
                    pipeline=interaction_pipeline,
                    runtime_identity=str(config.runtime_id),
                    registrations=INPUT_INTERCEPTORS,
                    confirm_native_prefix=input_presentation.confirm_native_prefix,
                    read_terminal_size=primary_pane.terminal_size,
                    terminal_profile=terminal_profile,
                    presentation=presentation_pipeline,
                    prompt_expansion_display=prompt_expansion_display,
                    input_fd=terminal_fd,
                    output_fd=terminal_fd,
                    process_owner=native_tui_process,
                    process_lifecycle=process_lifecycle,
                )
                live_working_observer.publish_current_state()
                diagnostic_relay.bind_supervisor_wake(terminal_gateway.request_supervisor_check)
                on_terminal_gateway_ready(terminal_gateway.request_supervisor_check, terminal_gateway.resize)
                on_started()
                while True:
                    if stop.is_set():
                        returncode = 0
                        break
                    if registered_interaction_context is None:
                        activated_analytics = _registered_analytics_runtime_config(
                            config.analytics,
                            tmux_binary,
                            tmux_server_socket_path,
                            tmux_pane_target,
                        )
                        if activated_analytics is not None:
                            registration_deadline = None
                            analytics_activation_deadline = time.monotonic()
                            if registered_interaction_context is None:
                                registered_interaction_context = activated_analytics
                                assert activated_analytics.codex_session_id is not None
                                root_thread_id = str(activated_analytics.codex_session_id)
                                presentation_pipeline.bind_root_thread(root_thread_id)
                                live_working_observer.bind_root_thread(root_thread_id)
                                context_threshold_steering.bind_root_thread(root_thread_id)
                                if server_overloaded_recovery is not None:
                                    server_overloaded_recovery.bind_root_thread(root_thread_id)
                                if agent_observer_controller is not None:
                                    with suppress(Exception):
                                        assert activated_analytics.rodex_sessions_id is not None
                                        agent_observer_controller.activate(
                                            database_path=activated_analytics.rodex_database_path,
                                            rodex_sessions_id=activated_analytics.rodex_sessions_id,
                                            rodex_session_id=str(activated_analytics.rodex_session_id),
                                            root_thread_id=activated_analytics.codex_session_id,
                                        )
                        elif registration_deadline is not None and time.monotonic() >= registration_deadline:
                            raise RodexRuntimeError("runtime registration was not confirmed before its deadline")
                    if analytics_activation_deadline is not None and time.monotonic() >= analytics_activation_deadline:
                        assert registered_interaction_context is not None
                        # Registration is already accepted. Statistics may recover
                        # independently while the terminal continues relaying I/O.
                        try:
                            on_analytics_activated(registered_interaction_context)
                        except Exception:
                            analytics_activation_deadline = time.monotonic() + ANALYTICS_ACTIVATION_RETRY_SECONDS
                        else:
                            analytics_activation_deadline = None
                    failure = runtime_path_keepalive.failure
                    if failure is not None:
                        _record_runtime_path_keepalive_failure(log, failure)
                        raise failure
                    diagnostic_failure = diagnostic_relay.failure
                    if diagnostic_failure is not None:
                        raise diagnostic_failure
                    try:
                        registration_pending = registered_interaction_context is None
                        if stop.is_set():
                            returncode = 0
                            break
                        supervisor_deadline = registration_deadline or analytics_activation_deadline
                        supervisor_timeout = (
                            max(0.0, supervisor_deadline - time.monotonic()) if supervisor_deadline is not None else None
                        )
                        returncode = terminal_gateway.wait(timeout=supervisor_timeout)
                    except subprocess.TimeoutExpired:
                        continue
                    if returncode is None:
                        if (
                            registration_pending
                            and requested_codex_session_id is not None
                            and _codex_reports_active_writer(
                                _read_runtime_log_since(log, attempt_log_offset), requested_codex_session_id
                            )
                        ):
                            # Codex can leave its TUI alive after rejecting resume.
                            # Its stderr pipe is a real relay event, so retire this
                            # unregistered attempt without a supervisory timer.
                            process_lifecycle.stop("native-tui")
                            returncode = 1
                            break
                        continue
                    break
                if (
                    returncode == 0
                    or registered_interaction_context is not None
                    or requested_codex_session_id is None
                    or active_writer_deadline is None
                    or not _active_writer_handoff_can_retry(
                        _read_runtime_log_since(log, attempt_log_offset),
                        requested_codex_session_id,
                        now=time.monotonic(),
                        deadline=active_writer_deadline,
                    )
                ):
                    break
                protocol_proxy.wait_for_primary_connection_release(CODEX_PRIMARY_CONNECTION_RELEASE_TIMEOUT_SECONDS)
                stop.wait(CODEX_ACTIVE_WRITER_RETRY_INTERVAL_SECONDS)
            try:
                runtime_path_keepalive.close()
            except RodexRuntimeError as error:
                _record_runtime_path_keepalive_failure(log, error)
                raise
            failure = runtime_path_keepalive.failure
            if failure is not None:
                _record_runtime_path_keepalive_failure(log, failure)
                raise failure
            return returncode
    finally:
        try:
            if runtime_path_keepalive is not None:
                runtime_path_keepalive.close()
        finally:
            try:
                process_lifecycle.stop("native-tui")
            finally:
                if terminal_gateway is not None:
                    with suppress(Exception):
                        terminal_gateway.close()
                if input_presentation is not None:
                    with suppress(Exception):
                        input_presentation.close()
                with suppress(Exception):
                    presentation_policy_interaction.close()
                presentation_pipeline.close()
                if server_overloaded_recovery is not None:
                    with suppress(Exception):
                        server_overloaded_recovery.close()
                if context_threshold_steering is not None:
                    with suppress(Exception):
                        context_threshold_steering.close()
                if working_status_observer is not None:
                    with suppress(Exception):
                        working_status_observer.close()
                try:
                    if protocol_proxy is not None:
                        protocol_proxy.close()
                finally:
                    try:
                        if agent_observer_controller is not None:
                            agent_observer_controller.close()
                    finally:
                        try:
                            if context_status_observer is not None:
                                context_status_observer.close()
                        finally:
                            try:
                                if protocol_event_tap is not None:
                                    protocol_event_tap.close()
                            finally:
                                try:
                                    if app_server is not None:
                                        process_lifecycle.stop("app-server")
                                finally:
                                    try:
                                        command_policy.close()
                                    finally:
                                        try:
                                            command_policy_status.close()
                                        finally:
                                            try:
                                                if diagnostic_relay is not None:
                                                    diagnostic_relay.close()
                                            finally:
                                                app_endpoint.close()


def _record_runtime_path_keepalive_failure(log: BinaryIO, error: RodexRuntimeError) -> None:
    """Persist why a detached runtime could no longer guarantee its paths."""
    log.write(f"Rodex runtime path keepalive failed: {error}\n".encode())
    log.flush()


def _resolve_runtime_service_tmux_capability(
    tmux_binary: str,
    tmux_server_socket_path: Path,
    tmux_pane_target: str,
    expected_runtime_id: RodexRuntimeId,
    expected_server_id: str,
) -> TmuxRuntimeCapability:
    """Bind one daemon runtime to the exact tmux incarnation that spawned its bridge."""
    if not tmux_pane_target:
        raise RodexRuntimeError("runtime service has no exact tmux pane identity")
    result = SyncTmuxExecutor(
        tmux_binary,
        tmux_server_socket_path,
        runner=subprocess.run,
    ).run(
        (
            "display-message",
            "-p",
            "-t",
            tmux_pane_target,
            "-F",
            (
                f"#{{{RODEX_SHARED_TMUX_PROTOCOL_OPTION}}}\t"
                f"#{{{RODEX_SHARED_TMUX_SERVER_ID_OPTION}}}\t"
                "#{session_id}\t#{pane_id}\t"
                f"#{{{RODEX_PRIMARY_PANE_ID_OPTION}}}\t"
                f"#{{{RODEX_RUNTIME_ID_OPTION}}}"
            ),
        )
    )
    fields = result.stdout.rstrip("\n").split("\t")
    if (
        result.returncode != 0
        or len(fields) != 6
        or fields[0] != RODEX_SHARED_TMUX_PROTOCOL
        or fields[1] != expected_server_id
        or fields[3] != tmux_pane_target
        or fields[4] != tmux_pane_target
        or fields[5] != str(expected_runtime_id)
    ):
        raise RodexRuntimeError("runtime service tmux incarnation could not be verified")
    try:
        server_id = parse_tmux_server_id(fields[1])
        runtime_id = parse_rodex_runtime_id(fields[5])
        return TmuxRuntimeCapability(
            tmux_server_socket_path,
            server_id,
            fields[2],
            fields[3],
            runtime_id,
        )
    except ValueError as error:
        raise RodexRuntimeError("runtime service tmux capability is malformed") from error


def admit_runtime_terminal_fd(
    config: RuntimeServiceConfig,
    terminal_fd: int,
    *,
    peer_pid: int,
) -> tuple[TmuxRuntimeCapability, dict[str, str]]:
    """Bind one passed pane TTY to its exact tmux/runtime/process capability."""
    capability = _resolve_runtime_service_tmux_capability(
        config.tmux_binary,
        config.tmux_server_socket_path,
        config.tmux_pane_target,
        config.runtime_id,
        config.tmux_server_id,
    )
    observed = SyncTmuxExecutor(
        config.tmux_binary,
        config.tmux_server_socket_path,
        runner=subprocess.run,
    ).run(primary_pane_capability_read_arguments(capability, "#{pane_pid}\t#{pane_tty}"))
    fields = observed.stdout.rstrip("\n").split("\t")
    if observed.returncode != 0 or len(fields) != 2 or not fields[0].isdigit() or int(fields[0]) != peer_pid:
        raise RodexRuntimeError("terminal bridge process does not own the exact primary pane")
    terminal_path = Path(fields[1])
    try:
        descriptor_state = os.fstat(terminal_fd)
        path_state = terminal_path.stat()
        descriptor_path = Path(os.ttyname(terminal_fd))
    except (OSError, ValueError) as error:
        raise RodexRuntimeError("terminal bridge did not pass a live pane TTY") from error
    if (
        not stat_module.S_ISCHR(descriptor_state.st_mode)
        or descriptor_state.st_uid != os.getuid()
        or descriptor_path != terminal_path
        or (descriptor_state.st_dev, descriptor_state.st_ino, descriptor_state.st_uid)
        != (path_state.st_dev, path_state.st_ino, path_state.st_uid)
    ):
        raise RodexRuntimeError("terminal bridge TTY does not match the exact primary pane")
    try:
        inherited_environment = _read_process_environment(peer_pid)
        pane_identity = _tmux_pane_id_from_environment(inherited_environment.get("TMUX_PANE"))
        tmux_socket_path = _tmux_socket_path_from_environment(inherited_environment.get("TMUX"))
    except (OSError, UnicodeError, RodexRuntimeError, ValueError) as error:
        raise RodexRuntimeError("terminal bridge environment could not be verified") from error
    if pane_identity != config.tmux_pane_target or tmux_socket_path != config.tmux_server_socket_path:
        raise RodexRuntimeError("terminal bridge environment does not match the exact primary pane")
    terminal_environment = {
        name: inherited_environment[name]
        for name in TMUX_OWNED_CHILD_ENVIRONMENT_VARIABLES
        if name in inherited_environment
    }
    if not terminal_environment.get("TERM"):
        raise RodexRuntimeError("terminal bridge environment has no terminal type")
    return capability, terminal_environment


def _read_process_environment(pid: int) -> dict[str, str]:
    """Read one live bridge's exec-time environment without accepting duplicates."""
    if type(pid) is not int or pid <= 0:
        raise ValueError("process ID must be positive")
    content = Path(f"/proc/{pid}/environ").read_bytes()
    environment: dict[str, str] = {}
    for entry in content.split(b"\0"):
        if not entry:
            continue
        name_bytes, separator, value_bytes = entry.partition(b"=")
        if not separator:
            raise ValueError("process environment entry has no value")
        name = os.fsdecode(name_bytes)
        value = os.fsdecode(value_bytes)
        if not name or name in environment:
            raise ValueError("process environment contains an invalid or duplicate name")
        environment[name] = value
    return environment


def _runtime_registration_is_confirmed(
    tmux_binary: str,
    tmux_server_socket_path: Path,
    tmux_pane_target: str,
) -> bool:
    if not tmux_pane_target:
        return False
    result = SyncTmuxExecutor(
        tmux_binary,
        tmux_server_socket_path,
        runner=subprocess.run,
    ).run(
        (
            "show-options",
            "-v",
            "-t",
            tmux_pane_target,
            RODEX_REGISTRATION_STATE_OPTION,
        )
    )
    return result.returncode == 0 and result.stdout.strip() == RODEX_REGISTRATION_REGISTERED


def _registered_analytics_runtime_config(
    config: AnalyticsRuntimeConfig,
    tmux_binary: str,
    tmux_server_socket_path: Path,
    tmux_pane_target: str,
) -> AnalyticsRuntimeConfig | None:
    """Read and validate one post-commit analytics activation manifest."""
    if not tmux_pane_target:
        return None
    result = SyncTmuxExecutor(
        tmux_binary,
        tmux_server_socket_path,
        runner=subprocess.run,
    ).run(("show-options", "-t", tmux_pane_target))
    if result.returncode != 0:
        return None
    options: dict[str, str] = {}
    try:
        for line in result.stdout.splitlines():
            fields = shlex.split(line)
            if len(fields) >= 2:
                options[fields[0]] = " ".join(fields[1:])
    except ValueError as error:
        raise RodexRuntimeError("live runtime options could not be parsed") from error
    if options.get(RODEX_REGISTRATION_STATE_OPTION) != RODEX_REGISTRATION_REGISTERED:
        return None
    expected = {
        RODEX_SESSION_ID_OPTION: str(config.rodex_session_id),
        RODEX_REGISTRY_ID_OPTION: str(config.rodex_registry_id),
        RODEX_RUNTIME_ID_OPTION: str(config.runtime_id),
        RODEX_PROTOCOL_EVENT_SOCKET_OPTION: str(config.protocol_event_socket_path),
    }
    for option_name, expected_value in expected.items():
        if options.get(option_name) != expected_value:
            raise RodexRuntimeError(f"registered analytics identity disagrees at {option_name}")
    try:
        rodex_sessions_id = int(options[RODEX_INTERNAL_SESSION_ID_OPTION])
        codex_session_id = parse_codex_session_id(options[RODEX_CODEX_SESSION_ID_OPTION])
    except (KeyError, ValueError) as error:
        raise RodexRuntimeError("registered analytics identity is missing or invalid") from error
    return config.activate(
        rodex_sessions_id=rodex_sessions_id,
        codex_session_id=codex_session_id,
    )


def _receive_response(websocket: Any, request_id: int) -> dict[str, Any]:
    message = _receive_message_for_request(websocket, request_id)
    if "error" in message:
        raise RodexRuntimeError(f"app-server request failed: {message['error']}")
    result = message.get("result")
    if not isinstance(result, dict):
        raise RodexRuntimeError("app-server response did not contain a result")
    return result


def _receive_message_for_request(websocket: Any, request_id: int) -> dict[str, Any]:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        message = json.loads(websocket.recv(timeout=max(0.01, deadline - time.monotonic())))
        if not isinstance(message, dict):
            raise RodexRuntimeError("app-server response was not an object")
        if type(message.get("id")) is not int or message["id"] != request_id:
            continue
        return message
    raise TimeoutError(f"timed out waiting for app-server response {request_id}")


def _is_missing_persisted_codex_session(error: object, codex_session_id: CodexSessionId) -> bool:
    return (
        isinstance(error, dict)
        and error.get("code") == -32600
        and error.get("message") == f"thread not loaded: {codex_session_id}"
    )


def _prepare_runtime_root(root: Path) -> Path:
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _require_secure_runtime_parent(root.parent)
    with suppress(FileExistsError):
        root.mkdir(mode=0o700)
    before = root.lstat()
    if stat_module.S_ISLNK(before.st_mode) or not stat_module.S_ISDIR(before.st_mode):
        raise RodexRuntimeError(f"runtime path is not a real directory: {root}")
    if before.st_uid != os.getuid():
        raise RodexRuntimeError(f"runtime directory is not owned by uid {os.getuid()}: {root}")
    os.chmod(root, 0o700, follow_symlinks=False)
    after = root.lstat()
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
        raise RodexRuntimeError(f"runtime directory changed while securing it: {root}")
    return root


def _require_secure_runtime_parent(parent: Path) -> None:
    state = parent.lstat()
    if stat_module.S_ISLNK(state.st_mode):
        raise RodexRuntimeError(f"runtime parent is a symbolic link: {parent}")
    if not stat_module.S_ISDIR(state.st_mode):
        raise RodexRuntimeError(f"runtime parent is not a directory: {parent}")
    if state.st_uid == os.getuid() and state.st_mode & 0o022 == 0:
        return
    if state.st_uid == 0 and state.st_mode & stat_module.S_ISVTX:
        return
    raise RodexRuntimeError(f"runtime parent is not private or root-owned sticky storage: {parent}")


def _open_private_runtime_log(path: Path) -> BinaryIO:
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    try:
        state = os.fstat(descriptor)
        if not stat_module.S_ISREG(state.st_mode) or state.st_uid != os.getuid():
            raise RodexRuntimeError(f"runtime log is not a private regular file: {path}")
        os.fchmod(descriptor, 0o600)
        return os.fdopen(descriptor, "a+b", buffering=0)
    except BaseException:
        os.close(descriptor)
        raise


def _require_short_unix_socket_path(path: Path) -> None:
    if len(os.fsencode(path)) > SUN_PATH_MAX_BYTES:
        raise RodexRuntimeError(f"Unix socket path is too long: {path}")


def _require_runtime_not_stopped(stop: Event | None) -> None:
    if stop is not None and stop.is_set():
        raise RodexRuntimeError("runtime startup was cancelled")


def _wait_for_app_server_socket(process: subprocess.Popen[bytes], socket_path: Path, stop: Event | None = None) -> None:
    # Native first-use database initialization can take longer than five seconds
    # on disk. Use the managed-startup allowance instead of an earlier cutoff.
    deadline = time.monotonic() + DEFAULT_STARTUP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        _require_runtime_not_stopped(stop)
        returncode = process.poll()
        if returncode is not None:
            raise RodexRuntimeError(f"Codex app-server exited during startup with status {returncode}")
        if socket_path.exists():
            return
        if stop is None:
            time.sleep(_POLL_INTERVAL_SECONDS)
        else:
            stop.wait(_POLL_INTERVAL_SECONDS)
    raise RodexRuntimeError("timed out waiting for the Codex app-server socket")


def _read_runtime_error_detail(log_path: Path) -> str:
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text[-1000:]


def _read_runtime_log_since(log: BinaryIO, offset: int) -> str:
    """Read only diagnostics emitted by one TUI launch attempt."""
    log.flush()
    log.seek(offset)
    detail = log.read().decode("utf-8", errors="replace")
    log.seek(0, os.SEEK_END)
    return detail[-1000:]


def _requested_exact_codex_resume(
    codex_arguments: Sequence[str],
) -> CodexSessionId | None:
    """Return the Codex session ID from the exact resume form Rodex launches."""
    if tuple(codex_arguments[: len(DETAILED_CODEX_ARGUMENTS)]) == DETAILED_CODEX_ARGUMENTS:
        codex_arguments = codex_arguments[len(DETAILED_CODEX_ARGUMENTS) :]
    if len(codex_arguments) != 2 or codex_arguments[0] != "resume":
        return None
    try:
        return parse_codex_session_id(codex_arguments[1])
    except ValueError:
        return None


def _codex_reports_missing_session(detail: str, requested_codex_session_id: CodexSessionId) -> bool:
    """Recognise Codex's exact-ID failure without weakening identity matching."""
    return f"No saved session found with ID {requested_codex_session_id}" in detail


def _codex_reports_active_writer(detail: str, requested_codex_session_id: CodexSessionId) -> bool:
    """Recognise the bounded shutdown handoff conflict for an exact thread."""
    return (
        "thread-store conflict" in detail
        and f"thread {requested_codex_session_id} already has an active writer" in detail
    )


def _active_writer_handoff_can_retry(
    detail: str,
    requested_codex_session_id: CodexSessionId,
    *,
    now: float,
    deadline: float,
) -> bool:
    """Bound retries to the exact writer and the startup handoff window."""
    return now < deadline and _codex_reports_active_writer(detail, requested_codex_session_id)
