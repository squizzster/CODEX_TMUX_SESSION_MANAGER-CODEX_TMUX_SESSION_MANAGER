# Rodex test strategy

**During development, run the smallest test that proves the change. Reserve the
full suite for a push to the remote or an explicit request.**

- For a bug, reproduce it with one test, fix it and rerun that test.
- For a feature, run the relevant files below. If the change crosses a boundary,
  add one test that exercises the handoff. Widen the selection if a failure
  points elsewhere.
- For Markdown alone, check the changed links, examples and `git diff --check`.

## Pick the closest tests

Run `uv run pytest -q` with the paths you need. Use `-k` or `::test_name` to narrow them.

| Change | Start with |
| --- | --- |
| CLI flags and pass-through | `tests/test_command_contract.py tests/test_application_pipeline.py` |
| Session selection or resume | `tests/test_rodex_cli.py -k resume` |
| Display and history | `tests/test_presentation_policy.py tests/test_runtime_presentation.py` |
| Trace or summary reports | `tests/test_rodex_agent_trace.py` |

For example, `--detailed` needed the affected checks above plus
`tests/test_detailed_native.py` once the paths worked together. That test runs real
Codex and tmux against a local model fixture. Repeat it when that path changes.
See [test selection](docs/DEVELOPMENT.md#test-selection) for other areas.

## Before pushing code

Run the [full validation gates](docs/DEVELOPMENT.md#validation-gates), including
coverage, live startup and the build. Live prompt tests can consume model quota.
Use `--durations=20` to record where pytest spent time.

Even `-m 'not live_startup'` runs thousands of tests, including real processes.
On this checkout that coverage run took **7m 02s**. A focused set of 190
contract, routing, display and trace checks took **3.44s**.
