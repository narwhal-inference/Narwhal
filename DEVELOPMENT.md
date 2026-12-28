# Development

## Common commands

| Command | Purpose |
| --- | --- |
| `make check` | Run all local CI checks |
| `make test TEST_ARGS='-k failover'` | Run a subset of unit tests |
| `make fix` | Apply Ruff lint fixes and format Python files |
| `make generate` | Update generated chart files, reference docs, and example layouts |
| `make chart-e2e` | Test the Helm chart on a local Kubernetes cluster |
| `make local-e2e` | Run end-to-end tests for a local CPU fleet |
| `make fleet-qualify` | Run qualification tests on a fleet over SSH |

Stage new files with `git add` before running `make check`.

CI runs on non-draft pull requests targeting `main` or `integration`, and skips draft pull requests. Run `gh pr ready --undo` to pause CI while making larger updates. If you change the base branch on a pull request from a fork, close and reopen the pull request to trigger CI.

To trigger CI manually on another branch:

```bash
gh workflow run ci.yml --ref <branch>
```

To check a PR description locally, sign in to the GitHub CLI and run `python3 tools/maintenance/check_pull_request.py <number>`. The script skips bot-opened PRs and PRs labeled `guide-exempt`. On GitHub, `pr-gate.yml` runs `check_pull_request.py --gate <number>` when an external PR opens or reopens to enforce the assignment and open-PR limits in [CONTRIBUTING.md](CONTRIBUTING.md#before-you-start).

To validate a pull request locally without contacting GitHub, provide its title, body file, and changed files:

```bash
python3 tools/maintenance/check_pull_request.py --title "fix: example change" --body-file /tmp/pr-body.md --files src/example.py
```

Alternatively, use `--base <base>` instead of `--files` to obtain changed files from `git diff --name-only <base>...HEAD`.

## Updating dependencies

To update a development dependency, change its `name==version` pin in `constraints-dev.txt` (and in `pyproject.toml`, if pinned there). To add a dependency, list it under the `dev` or `docs` extra in `pyproject.toml`. Then add unhashed `name==version` lines to `constraints-dev.txt` for the package and any new transitive dependencies, and run:

```bash
.venv/bin/python tools/maintenance/hash_constraints.py
make sync
make docs-setup
```

## Writing tests

- Place tests for `src/narwhal/<package>/` in `tests/<package>/`.
- Test public interfaces with real objects and files. Avoid asserting on private internals.
- Move shared setup into `conftest.py` fixtures.
- Use `pytest.mark.parametrize` for parallel test cases.
- Use `monkeypatch` instead of `unittest.mock`.
- Use short, direct test names such as `test_empty_chat_completion_returns_200`. Drop extra articles and `of_the` chains.
- Keep each test under 5 seconds, and mark tests that take up to 30 seconds as `slow`.

## Fuzzing

`tools/fuzzing/completion_body.py` sends arbitrary request bodies to the router's completion body parser. The parser must produce a JSON-encodable engine request or return a 4xx status. Any other outcome fails the fuzzer. Every night, `fuzz.yml` runs a 10-minute session and uploads failing inputs as the `fuzz-failures` artifact.

The fuzzer requires Atheris, which `make setup` doesn't install. Atheris 3.1.0 publishes wheels only for Python 3.12 to 3.14 on x86-64 Linux. On a matching `.venv`, install the pinned Atheris wheel and run a 10-minute session:

```bash
.venv/bin/python tools/maintenance/install_pinned.py atheris
mkdir -p runs/fuzz/corpus
.venv/bin/python tools/fuzzing/completion_body.py runs/fuzz/corpus tools/fuzzing/seeds/completion_body \
  -max_total_time=600 -artifact_prefix=runs/fuzz/
```

The fuzzer writes new corpus inputs under `runs/fuzz/corpus`. On failure, it prints a traceback and saves the crashing input to `runs/fuzz/crash-<hash>`. Pass a file path (such as an entry from `fuzz-failures`) to replay one input:

```bash
.venv/bin/python tools/fuzzing/completion_body.py runs/fuzz/crash-<hash>
```

When fixing a request-body parsing bug in the router, add the triggering input to `tools/fuzzing/seeds/completion_body/`. `tests/tools/test_fuzzing.py` runs every seed without Atheris.

## Live tests

Live tests run on GPUs. Each `test:` label sets the minimum GPU setup and pass criterion unless the issue specifies stricter requirements.

| Label | Changed paths | Minimum setup | Pass criterion |
| --- | --- | --- | --- |
| No label | Markdown files or files under `docs/` only | No GPU | `make check` passes |
| `test: CPU only` | `serving/`, `observability/`, `src/narwhal/redaction.py`, `src/narwhal/command_results.py`, `src/narwhal/cli_support.py`, and paths outside `src/`, `deploy/`, and `Dockerfile` | No GPU | `make check` passes |
| `test: local fleet on 1 GPU` | `dev/` | One GPU | A local fleet completes a request |
| `test: role switch under load` | `scheduling/` and `runtime/` | Three engines | Engines switch roles under load with zero failed requests |
| `test: deploy and split requests` | `deploy/`, `Dockerfile`, and other paths under `src/` | Two engines per backend on SSH hosts or Kubernetes | A fresh deployment passes its checks and returns valid output for split requests |
| `test: benchmark before and after` | Any path, set by a maintainer | Fleet and load from the issue | Head results meet the issue's target alongside the last recorded baseline for the same fleet and load |

For `test: benchmark before and after`, run the benchmark once on the PR head without re-running the base branch. Copy the baseline from `Live test results` on the latest merged PR for a matching fleet and load. Two fleets match when they share the same GPU model, GPU count, host count, backend, and engine image. They must also match on model, KV cache type, KV transfer connector, tensor-parallel size, and engine count. For a new fleet and load combination, report the head results alone.

Two areas require extra coverage:

- Run across two engine hosts when changing cross-host KV transfer.
- Stop an engine under load and check that it restarts and rejoins placement when changing engine recovery.

### Engine labels

Engine labels select which backends to test. When an issue has no engine label, test any single backend.

| Label | Changed paths | Backends to test |
| --- | --- | --- |
| `vLLM` | `backends/vllm/` | vLLM |
| `SGLang` | `backends/sglang/` | SGLang |
| `TensorRT-LLM` | `backends/trtllm/` | TensorRT-LLM |
| `llama.cpp` | `backends/llamacpp/` | llama.cpp |
| `all engines` | `backends/vllm/`, `backends/sglang/`, and `backends/trtllm/` | vLLM, SGLang, and TensorRT-LLM |

### Accept live test results

For pull requests that require a live test, the `Check PR description` check requires both:

- Test results and the tested commit SHA in the PR description.
- The `test: GPU results accepted` label added after the latest push.

The author, an agent, or a maintainer adds `test: GPU results accepted` once the description lists passing results and the tested commit SHA. After any later push, remove and re-add the label.

Only a maintainer may add `test: GPU test waived` to waive live test verification. When that label is present, `live-labels.yml` leaves the pull request's labels unchanged.

### Automatic labels

| Workflow | Labels | Source |
| --- | --- | --- |
| `live-labels.yml` | Test and engine labels on a pull request | Changed paths |
| `issue-labels.yml` | Test and engine labels on a new issue | `Package:` or `Packages:` line |
| `issue-labels.yml` | `triage` on an issue | Missing type label or `test:` label |

If an issue's `GPU fleet time` section doesn't start with `None`, `issue-labels.yml` skips adding `test: CPU only`. Issues labeled `documentation` don't require a `test:` label.

## Docstrings and comments

Write a single-line PEP 257 docstring ending with a period for every module, public class, function, and method. Do not add docstrings to `test_*` functions or repeat argument types from annotations.

| Target | Style | Example |
| --- | --- | --- |
| Module, class, or `@property` | Noun phrase | `"""Decode drift tracker with a health verdict for each engine."""` |
| Test module | Noun phrase starting with `Tests for` | `"""Tests for decode drift windows and health verdicts."""` |
| Function, method, or fixture | Imperative verb | `"""Eject an engine from placement."""` |
| Boolean check (predicate) | Imperative verb (`Return True when...`) | `"""Return True when the request fits within the TTFT budget."""` |

Reserve inline comments for context the code can't express directly, such as external system limits or non-obvious math invariants. Remove comments that restate adjacent code, constant names, test setup, or error messages.

## CLI help text

- Start command and flag descriptions with a verb.
- Write option descriptions as lowercase noun phrases, such as `number of engines, from 2 to 8`.

## Settings

Add every new operator setting to both `FleetConfig` and `config/fleet.example.json`. Read secrets from environment variables, never from config files.

## Documentation preview

Run `make docs-setup` once, then start the local preview server:

```bash
make docs-serve
```

Open `http://127.0.0.1:8000/Narwhal/` in your browser. Pass `DOCS_PORT=8001` to listen on another port.

## Updating images and packages

Dependabot and a weekly scheduled job update most dependencies automatically. Update these pins manually:

| Target | Files to update |
| --- | --- |
| Engine image tag | `tested_image` in `src/narwhal/backends/<engine>/__init__.py` and `images.engines` in `deploy/helm/narwhal/values.yaml` |
| HAProxy image tag | `HAPROXY_IMAGE` in `src/narwhal/deployment/spec/release_manifest.py` and `images.haproxy` in `deploy/helm/narwhal/values.yaml` |
| Monitoring image tag | `start/services.py` and `compose.yml` in `src/narwhal/observability/stack/`, plus `monitoring.prometheus.image` and `monitoring.grafana.image` in `deploy/helm/narwhal/values.yaml` |
| `pymdown-extensions` | Both version entries in `constraints-dev.txt`, followed by `.venv/bin/python tools/maintenance/hash_constraints.py` |

Run `make generate` after changing any image tag to refresh the reference pages.

## Generated files

After editing any source below, run `make generate` and commit the updated output:

| Source | Generated output |
| --- | --- |
| `src/narwhal/deployment/spec/fleet_resource/` | Helm chart CRD and templates |
| `src/narwhal/observability/stack/grafana-narwhal.json` | Helm chart Grafana dashboard |
| `tools/maintenance/reference_layouts.py` and `src/narwhal/deployment/spec/deploy_init.py` | Example fleet layouts in `deploy/layouts` |
| Command help, command results, configuration fields, HTTP routes, metrics, alert rules, backends, deployment stages, and `deploy/helm/narwhal/values.yaml` | Pages under `docs/reference/` with a `# Generated by` header |

`make check` fails when a generated file is out of sync with its source.

## Local and private files

Git ignores these local outputs and secret paths:

| Contents | Path |
| --- | --- |
| Profiles, journals, and test results | `runs/` |
| Deployment runs | `.narwhal/runs/` |
| Fleet config files | `narwhal-fleet.yaml`, `config/fleet.json`, `config/fleet.yaml`, `config/fleet.*.json`, `config/fleet.*.yaml`, `config/fleet-*.yaml`, and `config/fleet-control.*.json` |
| Secrets | `narwhal-fleet-secrets.yaml` and `config/*-secrets.*` |
| Local Helm values | `config/helm/` |

## Milestone delivery

1. Create a milestone and a tracking issue with a numbered task list.
2. Open an issue for each [milestone task](#milestone-tasks) and add it to the tracking list.
3. Update the `integration` branch from `main`.
4. Branch from `integration` for each task and target its pull request at `integration`.
5. Close each task issue and check it off in the tracking issue once it meets its definition of done.
6. Run the [milestone tests](#milestone-tests) on `integration`.
7. Open a pull request from `integration` into `main`.
8. Close the tracking issue and the milestone.

## Milestone tasks

Open each task using the [milestone task template](.github/ISSUE_TEMPLATE/milestone-task.md). List the task number, tracking issue, and prerequisite issues at the top, then fill in every section:

| Section | Contents |
| --- | --- |
| Description | Behavior changes and affected packages |
| Triage | Problem impact, supporting evidence, and major risks |
| Definition of done | Verifiable outcomes, including documentation updates and a `changelog.d/` fragment |
| Testing | Numbered verification steps, including a test that fails without the change |
| Regression tests | Existing behavior to preserve and the command that verifies it |
| GPU fleet time | Deployments to reserve, or `None` with a brief reason |
| Branch | `issue/<issue>-<name>`, targeting `integration` |

Follow the sanitization rules in [Pull requests](CONTRIBUTING.md#pull-requests) for all task issues and pull requests. Report suspected security vulnerabilities privately under the [security policy](SECURITY.md) instead of putting details in a task issue.

## Milestone tests

Run the Helm chart end-to-end workflow:

```bash
gh workflow run chart-e2e.yml --ref integration
```

Compare router performance against `main` on an idle machine:

```bash
.venv/bin/python -m tools.measurement.router_benchmark.cli compare --base-src <main>/src --branch-src src \
  --cpus <list> --rates <rates> --min-ratio <threshold> --out runs/router-benchmark/<name>
```

Point `<main>` to a local checkout of `main`. To choose `<threshold>`, run five self-comparisons on the same host with `--base-src src --branch-src src` and no `--min-ratio`. Keep all other flags identical across the five runs, with a fresh `--out` directory each time. From the five ratios, set `<threshold>` to `lowest - (highest - lowest)`. `compare` exits with status `3` if the ratio is missing or below `<threshold>`. It also exits `3` if any run fails requests, ejects an engine, or fails to drain. Run `.venv/bin/python -m tools.measurement.router_benchmark.cli compare --help` for the full option list.

Run fleet qualification tests for each engine backend:

```bash
make fleet-qualify FLEET=path/to/narwhal-fleet.yaml TRIAL=path/to/trial.json
```

During its `monitoring` check, `make fleet-qualify` fails if a dashboard query returns empty results. Panels expected to stay empty on a healthy fleet, such as **Fleet events**, are exempt. Without `spec.ssh.monitoring.gpuExporterPort`, `make fleet-qualify` also ignores empty results in the **GPUs** row and the **Engines** table's **GPU busy** and **GPU power** columns.
