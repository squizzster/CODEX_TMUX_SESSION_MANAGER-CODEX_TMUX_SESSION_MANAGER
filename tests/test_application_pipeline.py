from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import rodex.application_pipeline as pipeline_module
from rodex.application_pipeline import (
    ROUTE_PREPARATIONS,
    PipelinePreparation,
    UnifiedRodexApplicationPipeline,
    select_rodex_invocation,
)
from rodex.command_contract import (
    COMMAND_SPECS,
    WAIT_COMMAND,
    ClassifiedRodexCommand,
    CommandRoute,
)
from rodex.errors import RodexExecutableNotFoundError
from rodex.managed_session_lifecycle import (
    OwnedSessionSelection,
    SelectorExecution,
    SessionSelection,
    UnregisteredCodexSessionSelection,
)
from rodex_registry import CodexSessionId, parse_codex_session_id


@pytest.mark.parametrize(
    ("arguments", "normalized", "route", "preparation"),
    [
        ([], ("_create",), CommandRoute.LAUNCH, PipelinePreparation.RUNTIME),
        (["_help"], ("_help",), CommandRoute.HELP, PipelinePreparation.DIRECT),
        (["_version"], ("_version",), CommandRoute.VERSION, PipelinePreparation.DIRECT),
        (["_stats"], ("_stats",), CommandRoute.STATISTICS, PipelinePreparation.DIRECT),
        (["_cat"], ("_cat",), CommandRoute.SESSION, PipelinePreparation.RUNTIME),
        (["_tail"], ("_tail",), CommandRoute.SESSION, PipelinePreparation.RUNTIME),
        (
            ["_wait", "worker"],
            ("_wait", "worker"),
            CommandRoute.SESSION,
            PipelinePreparation.RUNTIME,
        ),
        (
            ["_wait", "worker", "--turn", "turn-1", "--json"],
            ("_wait", "worker", "--turn", "turn-1", "--json"),
            CommandRoute.MACHINE,
            PipelinePreparation.RUNTIME,
        ),
        (["_inspect"], ("_inspect",), CommandRoute.MACHINE, PipelinePreparation.RUNTIME),
        (
            ["worker"],
            ("worker",),
            CommandRoute.SELECTOR,
            PipelinePreparation.SELECTOR,
        ),
        (
            ["_head", "worker"],
            ("_head", "worker"),
            CommandRoute.CODEX,
            PipelinePreparation.DIRECT,
        ),
        (["--version"], ("--version",), CommandRoute.CODEX, PipelinePreparation.DIRECT),
        (
            ["--model", "example", "initial prompt"],
            ("--model", "example", "initial prompt"),
            CommandRoute.MANAGED_CODEX,
            PipelinePreparation.RUNTIME,
        ),
        (["exec"], ("exec",), CommandRoute.CODEX, PipelinePreparation.DIRECT),
        (["migrate-nfs-db"], ("migrate-nfs-db",), CommandRoute.CODEX, PipelinePreparation.DIRECT),
        (
            ["resume", "01a081ed-0a6e-7a13-a3e9-062e70df918e"],
            ("resume", "01a081ed-0a6e-7a13-a3e9-062e70df918e"),
            CommandRoute.SELECTOR,
            PipelinePreparation.SELECTOR,
        ),
        (
            ["--future-codex-option"],
            ("--future-codex-option",),
            CommandRoute.CODEX,
            PipelinePreparation.DIRECT,
        ),
    ],
)
def test_invocation_selection_is_single_typed_and_exhaustive(
    arguments: list[str],
    normalized: tuple[str, ...],
    route: CommandRoute,
    preparation: PipelinePreparation,
) -> None:
    invocation = select_rodex_invocation(arguments)

    assert invocation.arguments == normalized
    assert invocation.route is route
    assert invocation.preparation is preparation


def test_every_declared_route_has_one_preparation_and_every_command_uses_it() -> None:
    assert set(ROUTE_PREPARATIONS) == set(CommandRoute)

    for spec in COMMAND_SPECS:
        invocation = select_rodex_invocation([spec.token])
        assert invocation.route is spec.route
        assert invocation.preparation is ROUTE_PREPARATIONS[spec.route]

    exact_wait = select_rodex_invocation([WAIT_COMMAND, "worker", "--turn", "turn-1", "--json"])
    assert exact_wait.route is CommandRoute.MACHINE
    assert exact_wait.preparation is PipelinePreparation.RUNTIME


def test_policy_setup_delegates_only_the_stable_hook_definition(tmp_path):
    from rodex.command_policy_configuration import policy_hook_override

    trace = []
    _pipeline(tmp_path, trace).execute(["_policy-setup"])
    assert trace == [
        ("resolve_executable", "codex"),
        ("codex", "/bin/codex", ("--config", policy_hook_override())),
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        ["worker", "--force-old"],
        ["--force-old", "worker"],
        ["resume", "worker", "--force-old"],
        ["resume", "--force-old", "worker"],
        ["--force-old", "resume", "worker"],
    ],
)
def test_force_old_is_consumed_only_after_an_owned_resume_is_recognized(tmp_path, arguments):
    trace: list[object] = []
    selection = OwnedSessionSelection("worker", 41)
    assert _pipeline(tmp_path, trace, selected_session=selection).execute(arguments) == 0
    assert trace[-1] == (
        "selector",
        OwnedSessionSelection("worker", 41, force_old=True),
        tmp_path / "rodex.sqlite3",
        "launcher",
        True,
        "codex",
    )


@pytest.mark.parametrize(
    "selection",
    [None, UnregisteredCodexSessionSelection("worker", parse_codex_session_id("01a081ed-0a6e-7a13-a3e9-062e70df918e"))],
)
@pytest.mark.parametrize("arguments", [["worker", "--force-old"], ["resume", "worker", "--force-old"]])
def test_unmatched_force_old_invocation_passes_unchanged_without_runtime_or_history_probe(tmp_path, selection, arguments):
    trace: list[object] = []
    assert _pipeline(tmp_path, trace, selected_session=selection).execute(arguments) == 17
    assert trace == [
        ("selector_resolver", "worker", tmp_path / "rodex.sqlite3"),
        ("resolve_executable", "codex"),
        ("codex", "/bin/codex", tuple(arguments)),
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        ["exec", "--force-old", "worker"],
        ["resume", "worker", "extra prompt", "--force-old"],
        ["--model", "worker", "--force-old"],
        ["--config", "--force-old", "worker"],
        ["--image", "--force-old", "worker"],
        ["worker", "--force-old", "--force-old"],
        ["--force-old"],
        ["--force-old=worker"],
        ["--", "worker", "--force-old"],
        ["worker --force-old"],
    ],
)
def test_force_old_does_not_intercept_codex_commands_options_values_or_literal_prompts(arguments):
    invocation = select_rodex_invocation(arguments)
    assert not invocation.force_old
    assert invocation.arguments == tuple(arguments)
    assert invocation.codex_invocation is not None
    assert invocation.codex_invocation.arguments == tuple(arguments)


@pytest.mark.parametrize("prefix", [[], ["resume"]])
def test_detailed_only_consumes_the_suffix_of_an_owned_selector(tmp_path, prefix):
    trace = []
    arguments = [*prefix, "worker", "--detailed"]
    assert _pipeline(tmp_path, trace, selected_session=OwnedSessionSelection("worker", 41)).execute(arguments) == 0
    assert trace[-1][1] == OwnedSessionSelection("worker", 41, detailed=True)
    trace.clear()
    assert _pipeline(tmp_path, trace).execute(arguments) == 17
    assert trace[-1] == ("codex", "/bin/codex", tuple(arguments))


@pytest.mark.parametrize(
    "arguments",
    [
        ["exec", "--detailed"],
        ["review", "worker", "--detailed"],
        ["resume", "worker", "prompt", "--detailed"],
        ["resume", "--last", "--detailed"],
        ["--remote", "unix:///tmp/no.sock", "--detailed"],
        ["--model", "--detailed"],
        ["--config", "--detailed"],
        ["--config", "x=true", "worker", "--detailed"],
        ["--image", "worker", "--detailed"],
        ["--unknown", "worker", "--detailed"],
        ["--detailed=true"],
        ["worker", "--force-old", "--detailed"],
        ["worker", "--detailed", "--detailed"],
        ["--detailed", "exec"],
    ],
)
def test_detailed_preserves_native_argv_without_selector_lookup(tmp_path, arguments):
    trace = []
    assert _pipeline(tmp_path, trace, selected_session=OwnedSessionSelection("worker", 41)).execute(arguments) == 17
    assert trace == [("resolve_executable", "codex"), ("codex", "/bin/codex", tuple(arguments))]


@pytest.mark.parametrize(
    "arguments,expected",
    [
        (["--detailed"], ("--config", 'model_reasoning_summary="detailed"')),
        (["--", "--detailed"], ("--", "--detailed")),
        (["--model=--detailed"], ("--model=--detailed",)),
        (["explain --detailed"], ("explain --detailed",)),
    ],
)
def test_detailed_launch_preserves_literals(tmp_path, arguments, expected):
    trace = []
    assert _pipeline(tmp_path, trace).execute(arguments) == 29
    assert trace[-1][:2] == ("managed_codex", expected)


def _pipeline(
    tmp_path: Path,
    trace: list[object],
    *,
    selected_session: SessionSelection | None = None,
    selector_outcome: SelectorExecution = SelectorExecution.OPENED,
    available: dict[str, str | None] | None = None,
    codex_session_persisted: bool = True,
) -> UnifiedRodexApplicationPipeline:
    executables = {"codex": "/bin/codex", "tmux": "/bin/tmux"} if available is None else available

    def resolve_executable(name: str) -> str | None:
        trace.append(("resolve_executable", name))
        return executables.get(name)

    def delegate(binary: str, arguments: list[str] | tuple[str, ...]) -> int:
        trace.append(("codex", binary, tuple(arguments)))
        return 17

    class ProbeLauncher(str):
        """Retain the trace's launcher label while recording persistence lookup."""

        def codex_session_is_persisted(self, codex_session_id: CodexSessionId) -> bool:
            trace.append(("persistence_probe", codex_session_id))
            return codex_session_persisted

    class FakeSessionLifecycle:
        def resolve_selector(self, selector: str, database_path: Path) -> SessionSelection | None:
            trace.append(("selector_resolver", selector, database_path))
            return selected_session

        def execute_selector(
            self,
            selection: SessionSelection,
            database_path: Path,
            launcher: Any,
            *,
            codex_available: bool,
            configured_codex: str,
        ) -> SelectorExecution:
            trace.append(
                (
                    "selector",
                    selection,
                    database_path,
                    launcher,
                    codex_available,
                    configured_codex,
                )
            )
            return selector_outcome

        def execute_launch(
            self,
            arguments: list[str],
            database_path: Path,
            launcher: Any,
            *,
            codex_binary: str | None,
            configured_codex: str,
        ) -> int:
            trace.append(
                (
                    "launch",
                    tuple(arguments),
                    database_path,
                    launcher,
                    codex_binary,
                    configured_codex,
                )
            )
            return 19

        def execute_managed_interactive(
            self,
            codex_arguments: tuple[str, ...],
            database_path: Path,
            launcher: Any,
            *,
            codex_binary: str | None,
            configured_codex: str,
        ) -> int:
            trace.append(
                (
                    "managed_codex",
                    codex_arguments,
                    database_path,
                    launcher,
                    codex_binary,
                    configured_codex,
                )
            )
            return 29

    return UnifiedRodexApplicationPipeline(
        database_path=tmp_path / "rodex.sqlite3",
        configured_codex="codex",
        configured_tmux="tmux",
        launcher=ProbeLauncher("launcher"),  # type: ignore[arg-type]
        control_client="control",  # type: ignore[arg-type]
        codex_delegator=delegate,
        resolve_executable=resolve_executable,
        runtime_launcher_factory=lambda _codex, _tmux: "new launcher",  # type: ignore[return-value]
        session_lifecycle=FakeSessionLifecycle(),
    )


def test_statistics_route_uses_database_context_without_acquiring_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace: list[object] = []
    monkeypatch.setattr(
        pipeline_module,
        "execute_statistics_command",
        lambda arguments, database: trace.append(("statistics", tuple(arguments), database)),
    )

    assert _pipeline(tmp_path, trace).execute(["_stats", "worker"]) == 0
    assert trace == [("statistics", ("_stats", "worker"), tmp_path / "rodex.sqlite3")]


@pytest.mark.parametrize(
    ("arguments", "executor_name", "exit_code"),
    [
        (["_cat", "worker"], "session", 0),
        (["_inspect", "worker", "--json"], "machine", 23),
        (["_create"], "launch", 19),
        (["--model", "example", "initial prompt"], "managed_codex", 29),
    ],
)
def test_runtime_routes_acquire_once_and_execute_exactly_one_domain(
    arguments: list[str],
    executor_name: str,
    exit_code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace: list[object] = []

    def execute_session(*values: object) -> None:
        trace.append(("session", *values))

    def execute_machine(*values: object) -> int:
        trace.append(("machine", *values))
        return 23

    monkeypatch.setattr(pipeline_module, "execute_session_command", execute_session)
    monkeypatch.setattr(pipeline_module, "execute_machine_command", execute_machine)

    assert _pipeline(tmp_path, trace).execute(arguments) == exit_code
    assert trace[:2] == [
        ("resolve_executable", "tmux"),
        ("resolve_executable", "codex"),
    ]
    assert len([entry for entry in trace if entry[0] == executor_name]) == 1  # type: ignore[index]
    assert (
        not {
            entry[0]  # type: ignore[index]
            for entry in trace[2:]
            if entry[0]  # type: ignore[index]
            in {
                "session",
                "machine",
                "launch",
                "managed_codex",
                "statistics",
                "codex",
            }
        }
        - {executor_name}
    )


def test_selector_resolves_before_runtime_and_never_probes_another_domain(
    tmp_path: Path,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    database.touch()
    trace: list[object] = []

    selection = OwnedSessionSelection("worker", 41)

    assert _pipeline(tmp_path, trace, selected_session=selection).execute(["worker"]) == 0
    assert trace == [
        ("selector_resolver", "worker", database),
        ("resolve_executable", "tmux"),
        ("resolve_executable", "codex"),
        (
            "selector",
            selection,
            database,
            "launcher",
            True,
            "codex",
        ),
    ]


def test_unmatched_selector_becomes_one_managed_initial_prompt(
    tmp_path: Path,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    database.touch()
    trace: list[object] = []

    assert _pipeline(tmp_path, trace).execute(["worker"]) == 29
    assert trace == [
        ("selector_resolver", "worker", database),
        ("resolve_executable", "tmux"),
        ("resolve_executable", "codex"),
        (
            "managed_codex",
            ("worker",),
            database,
            "launcher",
            "/bin/codex",
            "codex",
        ),
    ]


def test_unregistered_codex_uuid_can_become_a_managed_prompt_after_runtime_probe(
    tmp_path: Path,
) -> None:
    database = tmp_path / "rodex.sqlite3"
    trace: list[object] = []
    selector = "01a015f4-f27c-7592-8060-d12313e8d0ce"
    selection = UnregisteredCodexSessionSelection(selector, parse_codex_session_id(selector))

    assert (
        _pipeline(
            tmp_path,
            trace,
            selected_session=selection,
            selector_outcome=SelectorExecution.NOT_FOUND,
        ).execute([selector])
        == 29
    )

    assert trace == [
        ("selector_resolver", selector, database),
        ("resolve_executable", "codex"),
        ("persistence_probe", parse_codex_session_id(selector)),
        ("resolve_executable", "tmux"),
        ("resolve_executable", "codex"),
        (
            "selector",
            selection,
            database,
            "launcher",
            True,
            "codex",
        ),
        (
            "managed_codex",
            (selector,),
            database,
            "launcher",
            "/bin/codex",
            "codex",
        ),
    ]


@pytest.mark.parametrize("selector", ["01a081ed-0a6e-7a13-a3e9-062e70df918e", "automatic-beluga", "preferred_alias"])
def test_explicit_resume_uses_the_existing_selector_owner(tmp_path: Path, selector: str) -> None:
    trace: list[object] = []
    selection = OwnedSessionSelection(selector, 7)

    assert _pipeline(tmp_path, trace, selected_session=selection).execute(["resume", selector]) == 0
    assert trace == [
        ("selector_resolver", selector, tmp_path / "rodex.sqlite3"),
        ("resolve_executable", "tmux"),
        ("resolve_executable", "codex"),
        ("selector", selection, tmp_path / "rodex.sqlite3", "launcher", True, "codex"),
    ]


@pytest.mark.parametrize("has_selection", [False, True])
@pytest.mark.parametrize("selector", ["01a081ed-0a6e-7a13-a3e9-062e70df918e", "unknown-session"])
def test_unmatched_explicit_resume_falls_back_to_codex_with_original_arguments(
    tmp_path: Path, has_selection: bool, selector: str
) -> None:
    trace: list[object] = []
    selection = OwnedSessionSelection(selector, 7) if has_selection else None
    assert (
        _pipeline(tmp_path, trace, selected_session=selection, selector_outcome=SelectorExecution.NOT_FOUND).execute(
            ["resume", selector]
        )
        == 17
    )
    assert trace[-1] == ("codex", "/bin/codex", ("resume", selector))
    assert not any(event[0] in {"managed_codex", "launch"} for event in trace)


def test_unmatched_resume_name_does_not_require_tmux(tmp_path: Path) -> None:
    trace: list[object] = []
    assert _pipeline(tmp_path, trace, available={"codex": "/bin/codex"}).execute(["resume", "unknown-name"]) == 17
    assert trace == [
        ("selector_resolver", "unknown-name", tmp_path / "rodex.sqlite3"),
        ("resolve_executable", "codex"),
        ("codex", "/bin/codex", ("resume", "unknown-name")),
    ]


def test_unmatched_resume_uuid_does_not_require_tmux(tmp_path: Path) -> None:
    trace: list[object] = []
    selector = "01a081ed-0a6e-7a13-a3e9-062e70df918e"
    codex_id = parse_codex_session_id(selector)
    assert (
        _pipeline(
            tmp_path,
            trace,
            selected_session=UnregisteredCodexSessionSelection(selector, codex_id),
            available={"codex": "/bin/codex"},
            codex_session_persisted=False,
        ).execute(["resume", selector])
        == 17
    )
    assert trace == [
        ("selector_resolver", selector, tmp_path / "rodex.sqlite3"),
        ("resolve_executable", "codex"),
        ("persistence_probe", codex_id),
        ("resolve_executable", "codex"),
        ("codex", "/bin/codex", ("resume", selector)),
    ]


def test_codex_passthrough_never_touches_database_or_tmux(tmp_path: Path) -> None:
    trace: list[object] = []

    assert _pipeline(tmp_path, trace).execute(["--version"]) == 17
    assert trace == [
        ("resolve_executable", "codex"),
        ("codex", "/bin/codex", ("--version",)),
    ]


def test_missing_tmux_is_rendered_as_a_machine_outcome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    trace: list[object] = []

    def print_error(*arguments: object, **fields: object) -> None:
        trace.append(("machine_error", arguments, fields))

    monkeypatch.setattr(pipeline_module, "print_machine_error", print_error)

    status = _pipeline(
        tmp_path,
        trace,
        available={"codex": "/bin/codex"},
    ).execute(["_inspect", "worker", "--json"])

    assert status == 3
    assert trace[0] == ("resolve_executable", "tmux")
    assert trace[1][0] == "machine_error"  # type: ignore[index]
    assert trace[1][1][:3] == (  # type: ignore[index]
        "thread.inspect",
        "runtime_unavailable",
        "tmux executable was not found: tmux",
    )


def test_missing_codex_fails_passthrough_without_consulting_tmux(tmp_path: Path) -> None:
    trace: list[object] = []

    with pytest.raises(
        RodexExecutableNotFoundError,
        match="Codex executable was not found: codex",
    ):
        _pipeline(tmp_path, trace, available={"tmux": "/bin/tmux"}).execute(["--version"])

    assert trace == [
        ("resolve_executable", "codex"),
    ]


def test_machine_execution_receives_the_single_classified_spec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    trace: list[object] = []
    classifications: list[ClassifiedRodexCommand | None] = []
    executed_specs: list[object] = []
    real_classifier = pipeline_module.classify_rodex_command

    def classify(arguments: tuple[str, ...]) -> ClassifiedRodexCommand | None:
        result = real_classifier(arguments)
        classifications.append(result)
        return result

    def execute_machine(
        arguments: list[str],
        spec: object,
        database_path: Path,
        launcher: object,
        control_client: object,
    ) -> int:
        executed_specs.append(spec)
        return 0

    monkeypatch.setattr(pipeline_module, "classify_rodex_command", classify)
    monkeypatch.setattr(pipeline_module, "execute_machine_command", execute_machine)

    assert _pipeline(tmp_path, trace).execute(["_inspect", "worker", "--json"]) == 0
    assert len(classifications) == 1
    classification = classifications[0]
    assert classification is not None
    assert executed_specs == [classification.machine_spec]
