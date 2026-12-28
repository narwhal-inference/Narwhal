# Source layout

| Path           | Contents                                         |
| -------------- | ------------------------------------------------ |
| `src/narwhal/` | Python package and scheduling implementation     |
| `tools/`       | Operator commands and support scripts            |
| `config/`      | Shipped configuration examples                   |
| `docs/`        | Repository documentation and GitHub Pages source |
| `deploy/`      | Optional deployment infrastructure               |
| `tests/`       | Unit tests and shared fixtures                   |
| `overrides/`   | Documentation site theme template                |

## Packages

| Area                                                                                | Package                                               |
| ----------------------------------------------------------------------------------- | ----------------------------------------------------- |
| HTTP routes, router construction, admission, request execution, and responses       | `serving/`                                            |
| Placement, role control, demand, cost scoring, and engine availability              | `scheduling/`                                         |
| Engine HTTP client, API dialects, KV connectors, role switching, fabric lifecycle, and attestation | `engines/`                               |
| Engine lifecycle, engine monitoring, persisted state, control token, leases, and failover | `runtime/`                                 |
| Calibration probes, cost-model fitting, and profile storage                         | `profiling/`                                          |
| Fleet preflight and KV transfer checks                                              | `diagnostics/`                                        |
| Prometheus metrics and request journals                                             | `observability/`                                      |
| Config models, JSON loading, validation, and serialization                          | `config/`                                             |
| Dev templates, the `narwhal deploy --target local` fleet, and `narwhal dev ask`, `watch`, and `demo` | `dev/` |
| Engine launch plans and checks, stage runs, process supervision, attestation capture, and `narwhal deploy` | `deployment/` |
| `narwhal fleet`: router pair client, fleet actions, and action log                  | `fleet/`                                              |
| Shared Rich console, color mode, chip, key-reading, and Braille plotting helpers    | `terminal/`                                           |
| Counterfactual trace replay, profile cards, and `narwhal what-if`                   | `simulation/`                                         |
| Engine backend registry and backend implementations                                 | `backends/`, `backends/<name>/`                       |
| Gateway API Inference Extension endpoint picker                                     | `gateway/`                                            |
| `narwhal` root command, completion, command results, shared options, and failure messages | `command.py`, `completion.py`, `command_results.py`, `cli_support.py` |
| Credential redaction for command results, diagnostic bundles, and deploy messages   | `redaction.py`                                        |
| Process identity from `/proc`, owner-only file writes, and file digests             | `processes.py`, `files.py`                            |
| Serving entry point, versioned document contracts, Kubernetes API group, installed version and build identity, logo, example fleet file, and shared types | `cli.py`, `contracts.py`, `provenance.py`, `logo.py`, `fleet.example.json`, `types.py` |

Paths are relative to `src/narwhal/`.

## Import rules

- Keep engine-specific code in `backends/`.
- Load a backend with `narwhal.backends.load`.
- Import a name from the module that defines it.
- Use only the standard library in the modules listed under `STANDALONE` in `tools/maintenance/check_boundary.py`.
- Do not move or rename any module invoked via `python -m` by a container image, the Helm chart, or a deploy stage. Released artifacts depend on those import paths, and reviewers enforce stability because `make boundary` does not check CLI module paths.

`make boundary` also enforces the package rules listed under `RULES` in `tools/maintenance/check_boundary.py`. Each failure names the rule it breaks.

## Metrics

When you add or remove a metric, update `tests/data/metric_series.json`.
