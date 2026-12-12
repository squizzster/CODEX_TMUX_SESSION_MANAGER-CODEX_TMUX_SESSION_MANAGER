"""Exercise a saved thread through real Codex/tmux and a local Responses endpoint."""

import json
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
from command_policy_native_fixture import native_policy_fixture
from test_command_policy_native import await_screen, native_key
from test_managed_startup import RodexTerminalClient, _stop_fixture_daemon


def test_saved_session_survives_resume_from_another_codex_home():
    if not shutil.which("codex") or not shutil.which("tmux"):
        pytest.skip("installed Codex and tmux are required")
    rodex = str(Path(__file__).parents[1] / "rodex")
    with native_policy_fixture() as native:
        runtime = Path(native.environment["RODEX_RUNTIME_DIR"])
        native.model.tool_input = {"cmd": "true"}

        def inspect_thread():
            return json.loads(
                subprocess.check_output(
                    [rodex, "_inspect", name, "--json"],
                    env=native.environment,
                    timeout=15,
                )
            )["codex"]["thread_id"]

        try:
            with RodexTerminalClient([rodex], native.environment, native.workspace) as client:
                name = client.wait_for_attach()
                await_screen(client, "OpenAI Codex")
                original = inspect_thread()
                native_key(client, b"Save a fixture turn")
                native_key(client, b"\r")
                await_screen(client, native.model.completion_text)
                client.detach()
            _stop_fixture_daemon(runtime)
            other = native.root / "empty-home"
            other.mkdir(mode=0o700)
            (other / "config.toml").write_text(native.configuration)
            wrong_home = {**native.environment, "CODEX_HOME": str(other)}
            for args in (["resume", original], [name, "--detailed"], ["_recover-empty", name]):
                attempt = subprocess.run(
                    [rodex, *args],
                    env=wrong_home,
                    cwd=native.workspace,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    stdin=subprocess.DEVNULL,
                )
                assert attempt.returncode == 1, attempt
                assert original in attempt.stderr and "recorded history" in attempt.stderr, attempt
            _stop_fixture_daemon(runtime)
            with RodexTerminalClient([rodex, name], native.environment, native.workspace) as client:
                assert client.wait_for_attach() == name
                assert inspect_thread() == original
                client.detach()
        finally:
            _stop_fixture_daemon(runtime)


def test_detailed_resume_uses_same_thread_and_requests_public_summaries():
    if not shutil.which("codex") or not shutil.which("tmux"):
        pytest.skip("installed Codex and tmux are required")
    rodex = str(Path(__file__).parents[1] / "rodex")
    with native_policy_fixture() as native:
        runtime = Path(native.environment["RODEX_RUNTIME_DIR"])
        native.model.tool_input = {"cmd": "true"}
        config = native.codex_home / "config.toml"
        config.write_text('model_reasoning_summary="none"\n' + config.read_text())
        thread_id = None
        name = None
        try:
            for resumed in (False, True):
                command = [rodex, name, "--detailed"] if resumed else [rodex]
                with RodexTerminalClient(command, native.environment, native.workspace) as client:
                    name = client.wait_for_attach()
                    await_screen(client, "OpenAI Codex")
                    current = json.loads(
                        subprocess.check_output(
                            [rodex, "_inspect", name, "--json"],
                            env=native.environment,
                            timeout=15,
                        )
                    )["codex"]["thread_id"]
                    if resumed:
                        assert current == thread_id
                        native.model.summary = "Checking fixture files"
                    thread_id = current
                    prompt = "Second fixture task" if resumed else "First fixture task"
                    native.model.completion_text = f"{prompt} finished."
                    native_key(client, prompt.encode())
                    native_key(client, b"\r")
                    await_screen(client, native.model.completion_text)
                    requests = [
                        req
                        for req in native.model.requests
                        if any(
                            block.get("text") == prompt
                            for item in req.get("input", [])
                            if item.get("role") == "user"
                            for block in item.get("content", [])
                        )
                    ]
                    assert requests, (resumed, [req.get("reasoning") for req in native.model.requests])
                    assert requests[0]["reasoning"].get("summary") == ("detailed" if resumed else None)
                    if resumed:
                        assert native.model.summary.encode() in client.output
                        native_key(client, b"/rodex light\r")
                        await_screen(client, "Reasoning summary · Checking fixture files")
                    client.detach()
                _stop_fixture_daemon(runtime)
            settings = tomllib.loads(config.read_text())
            assert settings["model_reasoning_summary"] == "none"
            assert settings["model_reasoning_effort"] == "low"
            report = json.loads(
                subprocess.check_output(
                    [rodex, "_trace", name, "--summaries", "--limit", "1"],
                    env=native.environment,
                    timeout=15,
                )
            )
            assert report["codex_thread_id"] == thread_id
            (turn,) = report["turns"]
            assert turn["applied_reasoning_summary"] == "detailed"
            assert turn["items_with_summary"] == 1
            assert turn["summaries"] == [native.model.summary]
            with RodexTerminalClient([rodex, name], native.environment, native.workspace) as client:
                assert client.wait_for_attach() == name
                await_screen(client, native.model.completion_text)
                native_key(client, b"/rodex light\r")
                await_screen(client, "Reasoning summary · Checking fixture files")
                client.detach()
        finally:
            _stop_fixture_daemon(runtime)
