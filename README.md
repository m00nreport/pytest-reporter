# m00nreport-pytest

[![PyPI](https://img.shields.io/pypi/v/m00nreport-pytest.svg)](https://pypi.org/project/m00nreport-pytest/)
[![CI](https://github.com/m00nreport/pytest-reporter/actions/workflows/ci.yml/badge.svg)](https://github.com/m00nreport/pytest-reporter/actions/workflows/ci.yml)
[![python](https://img.shields.io/pypi/pyversions/m00nreport-pytest.svg)](https://pypi.org/project/m00nreport-pytest/)
[![license](https://img.shields.io/pypi/l/m00nreport-pytest.svg)](https://github.com/m00nreport/pytest-reporter/blob/main/LICENSE)

Official pytest plugin for [M00N Report](https://m00nreport.com), an AI-native test management platform. Results, steps, attachments and retries land in M00N Report while the suite is still running, and each test can carry the manual test case it covers.

## Features

- **No wiring** - installing it is the whole setup; pytest discovers the plugin itself
- **Steps and attachments you author** - `with step(...)` and `attach(...)`, nested steps included
- **Links to your test cases** - one `@pytest.mark.m00n(case_id=...)` marker turns a run into coverage
- **Playwright, instrumented automatically** - every page action becomes a step, with a screenshot on failure
- **Parallel runs report as one** - `pytest-xdist` workers share a single run, no configuration
- **Never fails your suite** - a reporting problem is never a test failure

## Requirements

Python 3.9 or newer, and pytest 7.0 or newer. The Playwright layer additionally needs `pytest-playwright`, and retries need `pytest-rerunfailures`; both are optional.

## Installation

```bash
pip install m00nreport-pytest

# with the Playwright layer
pip install "m00nreport-pytest[playwright]"
```

The package registers itself through the standard `pytest11` entry point, so pytest loads it on every run once it is installed. There is no `conftest.py` wiring, no `-p` flag, no config block.

## Quick Start

### 1. Get your API key

In M00N Report, open **Project Settings -> API Keys** and copy the key. It starts with `m00n_` followed by 48 hex characters, and it identifies both the organization and the project.

Keep it out of the repository. In CI it belongs in a secret; locally, in an environment variable.

### 2. Point the plugin at your project

```bash
export M00N_SERVER_URL=https://m00nreport.com   # or your own instance, root origin, no /api, no trailing slash
export M00N_API_KEY=m00n_...
```

PowerShell:

```powershell
$env:M00N_SERVER_URL = "https://m00nreport.com"
$env:M00N_API_KEY = "m00n_..."
```

Anything you would rather keep in the repository goes in `pytest.ini` instead, but never the key.

### 3. Run your tests, and check it worked

```bash
pytest
```

The plugin is silent when it works, so the terminal will look exactly as it did before. The confirmation is in the app: open the project's **Launches** list and the run is there, filling in as tests finish.

If it is not, the plugin was inactive rather than failing. See [Troubleshooting](#troubleshooting).

## Configuration

Every option can be set three ways. Precedence, highest wins: **CLI flag > `pytest.ini` key > environment variable > default.**

| CLI flag | ini key | Env var | Default | Description |
|---|---|---|---|---|
| `--m00n-server-url` | `m00n_server_url` | `M00N_SERVER_URL` | required | Your M00N Report URL |
| `--m00n-api-key` | `m00n_api_key` | `M00N_API_KEY` | required | Project API key (`m00n_...`) |
| `--m00n-launch` | `m00n_launch` | `M00N_LAUNCH` | `Run <date>` | Title for this run |
| `--m00n-tags` | `m00n_tags` | `M00N_TAGS` | `[]` | Comma-separated tags |
| `--m00n-attributes` | `m00n_attributes` | `M00N_ATTRIBUTES` | `{}` | JSON object of custom run attributes. Malformed JSON is ignored rather than crashing the run. |
| `--m00n-debug` | `m00n_debug` | `M00N_DEBUG` | `false` | Print a `[m00nreport]` line for every HTTP retry and any final exhaustion. Silent when off. |
| `--m00n-disable` | | | `false` | Turn the plugin off for this invocation even when a URL and key are set. CLI only, by design. |

The plugin activates only once both the URL and the key resolve to a value.

## Steps

```python
from m00n_reporter import step

def test_checkout():
    with step("Add item to cart"):
        cart.add(sku="A-1")

    with step("Pay"):
        with step("Enter card"):
            checkout.enter_card(EXPIRED_CARD)
        checkout.submit()
```

Steps nest, and their timings are recorded. A step still open when the test fails is reported as skipped, so the step list shows how far the test got.

## Attachments

```python
from m00n_reporter import attach

def test_api_contract():
    response = client.get("/api/cart")

    attach(response.content, name="cart.json", content_type="application/json")
    attach("artifacts/screenshot.png")           # a path works too
```

Content type is guessed from the file extension when you do not pass one. A single file above the per-file cap is skipped with a warning, and each run has an attachment budget set by your plan; neither ever fails the test.

## Linking Tests to Cases

A `m00n` marker attaches the result to a manual test case, which is what turns a run into coverage rather than a list of green ticks.

```python
import pytest

@pytest.mark.m00n(case_id=42, tags=["payments", "smoke"])
def test_checkout_rejects_expired_card():
    ...
```

`case_id` is the case's internal id, not the `TC-42` number shown in the UI. Open the case in M00N Report and take the id from the address bar. Tags here are per test, on top of the run-level `--m00n-tags`.

## Playwright Integration

With `pytest-playwright` installed, the plugin instruments the `page` fixture on its own. Every page action becomes a step in the report, with its selector and timing, and a screenshot is captured and attached when a test fails. There is nothing to enable and no base class to inherit.

```bash
pip install "m00nreport-pytest[playwright]"
```

```python
def test_login(page):
    page.goto("https://example.com/login")   # each of these becomes a step
    page.fill("#email", "user@example.com")
    page.click("button[type=submit]")
```

## Retries

With `pytest-rerunfailures`, every attempt is reported, not only the final verdict, so a flaky test is visible as a flaky test rather than as a pass.

```bash
pytest --reruns 2
```

## CI Auto-Detection

Running in GitHub Actions, GitLab CI, Jenkins, Bitbucket Pipelines, Azure DevOps, CircleCI or Travis CI needs no configuration: branch, commit, pipeline, build number, build URL and who triggered it are detected and attached to the run. Anything you put in `--m00n-attributes` overrides a detected value.

```yaml
# .github/workflows/tests.yml
name: Tests
on: push

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      - run: pip install -r requirements.txt
      - run: pytest
        env:
          M00N_SERVER_URL: https://m00nreport.com
          M00N_API_KEY: ${{ secrets.M00N_API_KEY }}
```

## What Gets Sent

To your server URL over HTTPS: test node ids and file paths, step names and timings, outcomes, error messages and tracebacks, the CI attributes above, and whatever you pass to `attach()`.

Not sent: your source code, and no environment variables beyond the CI attributes listed above. The API key is never printed, including under `--m00n-debug`.

## Troubleshooting

The plugin writes to stderr, prefixed `[m00nreport]`, and the suite stays green in every case below.

| Symptom | Cause |
|---|---|
| `serverUrl and apiKey are required. Reporter disabled.` | Exactly one of the two resolved, which usually means a typo in an environment variable name. |
| No warning and no run in the app | Neither the URL nor the key resolved, so the plugin stayed silently inactive. This is the expected state on a developer machine with nothing configured. In CI it is most often a forked pull request: GitHub does not expose secrets to them, so `secrets.M00N_API_KEY` is an empty string. |
| A run appears, but with no steps from Playwright | `pytest-playwright` is not installed, so the layer stayed off. Install the `[playwright]` extra. |
| Retries appear as a single result | `pytest-rerunfailures` is not installed, so pytest never reran the test. |

`--m00n-debug` prints every HTTP retry and any final exhaustion, which distinguishes "never tried" from "tried and could not reach the server".

## Known Limitations

- **Nothing is printed on success.** Unlike the JavaScript reporters, the plugin prints no run id and no summary, so a working run and an inactive plugin look identical in the terminal. Check the Launches list, or run with `--m00n-debug`.
- **Teardown-phase failures are not reported.** If the test body passes but a fixture teardown raises afterwards, the test keeps the status it already reported at call time.
- **Runs are not linked to releases.** The plugin reports a launch; attaching launches to a release is done in the app or over [MCP](https://m00nreport.com/documentation/mcp/quick-start).

## Support

- 📦 [Package on PyPI](https://pypi.org/project/m00nreport-pytest/)
- 📖 [Documentation](https://m00nreport.com/documentation/reporters/pytest)
- 🐛 [Report Issues](https://github.com/m00nreport/pytest-reporter/issues)
- 💬 [Community Discord](https://discord.gg/hzZvyVWS3Q)

## License

MIT License. See [LICENSE](https://github.com/m00nreport/pytest-reporter/blob/main/LICENSE).
