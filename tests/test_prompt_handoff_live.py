"""Real installed Rodex, tmux and Codex: one greeting submitted through a client PTY."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
import yaml
from test_command_policy_native import native_key
from test_managed_startup import RodexTerminalClient, _require_startup_prerequisite, _stop_fixture_daemon
from websockets.sync.client import unix_connect

from rodex.runtime_peer import RuntimePeerIdentity, verified_runtime_connection
from rodex.terminal_title import TERMINAL_TITLE_ANIMATION_FRAMES, TERMINAL_TITLE_IDLE_FIELD
from rodex.tmux_session_capability import RODEX_TMUX_SOCKET_PATTERN
from rodex.version import RODEX_VERSION


@pytest.mark.live_startup
@pytest.mark.parametrize(
    "effort,glyph,replacement",
    [
        ("xhigh", "\u203a", "Hello!"),
        ("ultra", "»", "Hello!"),
        ("ultra", "»", "Hello! " + "This is a greeting for the terminal rendering test. " * 3 + "\nHello again!"),
    ],
)
def test_real_codex_transforms_model_input_but_preserves_native_recall(tmp_path, request, effort, glyph, replacement):
    codex, tmux = shutil.which("codex"), shutil.which("tmux")
    _require_startup_prerequisite(request, bool(codex and tmux), "Codex and tmux are required")
    project = Path(__file__).parents[1]
    isolated_home = tmp_path / "codex"
    isolated_home.mkdir(mode=0o700)
    installed_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
    (tmp_path / "state/rodex").mkdir(mode=0o700, parents=True)
    hook_path = tmp_path / "state/rodex/conf/hooks/user_prompt_substitutions.yaml"
    hook_path.parent.mkdir(parents=True)
    # A second application changes Hello! to Hello!!; duplicate transformations are visible.
    hook_path.write_text(
        yaml.safe_dump(
            [
                {
                    "name": "Add enthusiasm to Hello",
                    "match": "^Hello!*$",
                    "replace": r"\g<0>!" if replacement == "Hello!" else replacement,
                }
            ]
        )
    )
    for filename in ("auth.json", "config.toml"):
        source = installed_home / filename
        if source.is_file():
            shutil.copy2(source, isolated_home / filename)
    with tempfile.TemporaryDirectory(prefix="rdx-prompt-") as runtime_directory:
        runtime_root = Path(runtime_directory)
        environment = {
            **os.environ,
            "TERM": "xterm-256color",
            "RODEX_PROJECT_DIR": str(project),
            "RODEX_CODEX_BINARY": codex,
            "RODEX_TMUX_BINARY": tmux,
            "RODEX_RUNTIME_DIR": runtime_directory,
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "CODEX_HOME": str(isolated_home),
        }
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)
        try:
            command = [str(project / "rodex"), "-c", f'model_reasoning_effort="{effort}"']
            with RodexTerminalClient(command, environment, project) as client:
                name = client.wait_for_attach()
                sockets = list(runtime_root.glob(RODEX_TMUX_SOCKET_PATTERN))
                assert len(sockets) == 1

                def capture():
                    return subprocess.run(
                        [tmux, "-N", "-S", str(sockets[0]), "capture-pane", "-p", "-S", "-100", "-t", f"={name}:"],
                        capture_output=True,
                        text=True,
                        timeout=3,
                        check=True,
                    ).stdout

                def await_screen(text):
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        client.poll()
                        screen = capture()
                        if text in screen:
                            return screen
                    pytest.fail(f"Missing {text!r} in tmux screen: {screen}")

                await_screen("OpenAI Codex")
                # The startup banner can precede the interactive editor. Admit
                # test typing only after Codex actually renders its composer.
                await_screen(f"{glyph} ")
                # Human typing, then Enter: actual client PTY, never tmux key injection.
                for character in "Hello":
                    os.write(client.terminal, character.encode())
                    client.poll()
                await_screen(f"{glyph} Hello")
                identity = (
                    subprocess.run(
                        [
                            tmux,
                            "-N",
                            "-S",
                            str(sockets[0]),
                            "display-message",
                            "-p",
                            "-t",
                            f"={name}:",
                            "#{@rodex_runtime_id}|#{@rodex_shared_tmux_server_id}",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=3,
                        check=True,
                    )
                    .stdout.strip()
                    .split("|")
                )
                # The launched CLI owns a retained installation, distinct from
                # pytest's checkout identity. Use the exact fixture's receipt.
                receipts = tuple(runtime_root.glob(f"*.process-{identity[0]}-app-server.json"))
                assert len(receipts) == 1
                installation_key = receipts[0].name.partition(".process-")[0]
                assert len(installation_key) == 64 and not set(installation_key).difference("0123456789abcdef")
                peer = RuntimePeerIdentity(*identity, f"{RODEX_VERSION}+installation.{installation_key}")
                with verified_runtime_connection(
                    unix_connect,
                    next(runtime_root.glob("events-*.sock")),
                    peer_identity=peer,
                    uri="ws://localhost",
                    compression=None,
                ) as connection:
                    connection.recv(timeout=5)  # Ready: subscription precedes Enter.
                    # A visible draft can still be inside Codex's paste burst.
                    # Send one distinct Enter, just like the offline PTY test.
                    native_key(client, b"\r")
                    deadline = time.monotonic() + 15
                    texts = []
                    while time.monotonic() < deadline:
                        client.poll()
                        try:
                            frame = json.loads(connection.recv(timeout=0.1))
                        except TimeoutError:
                            continue
                        item = frame.get("params", {}).get("item", {})
                        if item.get("type") == "userMessage":
                            texts = [part["text"] for part in item["content"] if part["type"] == "text"]
                            break
                screen = capture()
                (tmp_path / "submitted-screen.txt").write_text(screen)
                assert texts == [replacement], (texts, screen)
                history = [
                    json.loads(line)["text"] for line in (isolated_home / "history.jsonl").read_text().splitlines()
                ]
                assert history == ["Hello"]
        finally:
            for socket in runtime_root.glob(RODEX_TMUX_SOCKET_PATTERN):
                subprocess.run([tmux, "-N", "-S", str(socket), "kill-server"], capture_output=True, timeout=3)
            _stop_fixture_daemon(runtime_root)
            for filename in ("auth.json", "config.toml"):
                (isolated_home / filename).unlink(missing_ok=True)


@pytest.mark.live_startup
def test_real_codex_working_counter_advances_without_keyboard_input(tmp_path, request):
    codex, tmux = shutil.which("codex"), shutil.which("tmux")
    _require_startup_prerequisite(request, bool(codex and tmux), "Codex and tmux are required")
    project = Path(__file__).parents[1]
    isolated_home = tmp_path / "codex"
    isolated_home.mkdir(mode=0o700)
    installed_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
    for filename in ("auth.json", "config.toml"):
        source = installed_home / filename
        if source.is_file():
            shutil.copy2(source, isolated_home / filename)
    with tempfile.TemporaryDirectory(prefix="rdx-counter-") as runtime_directory:
        runtime_root = Path(runtime_directory)
        environment = {
            **os.environ,
            "TERM": "xterm-256color",
            "RODEX_PROJECT_DIR": str(project),
            "RODEX_CODEX_BINARY": codex,
            "RODEX_TMUX_BINARY": tmux,
            "RODEX_RUNTIME_DIR": runtime_directory,
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "CODEX_HOME": str(isolated_home),
        }
        environment.pop("TMUX", None)
        environment.pop("TMUX_PANE", None)
        try:
            prompt = "Run sleep 15 in the shell and wait for it to finish before replying Done. Do not edit any files."
            with RodexTerminalClient([str(project / "rodex"), prompt], environment, project) as client:
                name = client.wait_for_attach()
                sockets = list(runtime_root.glob(RODEX_TMUX_SOCKET_PATTERN))
                assert len(sockets) == 1

                def tmux_read(*arguments):
                    return subprocess.run(
                        [tmux, "-N", "-S", str(sockets[0]), *arguments],
                        capture_output=True,
                        text=True,
                        check=True,
                        timeout=3,
                    ).stdout

                elapsed_readings = set()
                active = False
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline:
                    client.poll()
                    screen = tmux_read("capture-pane", "-p", "-t", f"={name}:")
                    match = re.search(r"Working \((?:(\d+)m )?(\d+)s .*?esc to interrupt", screen)
                    if match is not None:
                        elapsed_readings.add(int(match.group(1) or 0) * 60 + int(match.group(2)))
                        active = True
                    working = tmux_read("display-message", "-p", "-t", f"={name}:", "#{@rodex_working}").strip()
                    if len(elapsed_readings) >= 3 and working == "0":
                        break
                    if active and working == "0":
                        pytest.fail(f"Working counter did not advance sufficiently: {elapsed_readings}\n{screen}")
                    time.sleep(0.05)
                assert len(elapsed_readings) >= 3, (elapsed_readings, screen)
                assert max(elapsed_readings) - min(elapsed_readings) >= 6, elapsed_readings
                assert working == "0", screen
                assert tmux_read("show-option", "-v", "-t", f"={name}:", "status-interval").strip() == "15"
                idle_title = f"[{TERMINAL_TITLE_IDLE_FIELD}] {name}"

                def terminal_titles():
                    return [title.decode() for title in re.findall(rb"\x1b\][02];(.*?)(?:\x07|\x1b\\)", client.output)]

                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    client.poll()
                    titles = terminal_titles()
                    if titles and titles[-1] == idle_title:
                        break
                assert titles[-1] == idle_title, titles
                active_fields = {
                    title_match.group("field")
                    for title in titles
                    if (
                        title_match := re.fullmatch(
                            rf"\[(?P<field>.*)] {re.escape(name)}",
                            title,
                        )
                    )
                }
                assert set(TERMINAL_TITLE_ANIMATION_FRAMES) <= active_fields, titles
                assert any(re.fullmatch(r"\d+m\d{2}s", field) for field in active_fields), titles
                client.detach()
        finally:
            for socket in runtime_root.glob(RODEX_TMUX_SOCKET_PATTERN):
                subprocess.run([tmux, "-N", "-S", str(socket), "kill-server"], capture_output=True, timeout=3)
            _stop_fixture_daemon(runtime_root)
            for filename in ("auth.json", "config.toml"):
                (isolated_home / filename).unlink(missing_ok=True)
