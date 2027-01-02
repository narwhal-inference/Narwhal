# Source layout

| Path | Contents |
| --- | --- |
| `src/narwhal/` | Python package and scheduling implementation |
| `tools/` | Operator commands and maintenance scripts |
| `config/` | Shipped configuration examples |
| `docs/` | Documentation and GitHub Pages source |
| `deploy/` | Deployment charts and layouts |
| `tests/` | Unit tests and shared fixtures |
| `overrides/` | Documentation site theme overrides |

## Packages

Paths below are relative to `src/narwhal/`:

| Path | Contents |
| --- | --- |
| `serving/` | HTTP routes, router construction, admission, request execution, and responses |
| `scheduling/` | Placement, role control, demand, cost scoring, and engine availability |
| `engines/` | Engine HTTP client, API dialects, KV connectors, role switching, fabric lifecycle, and attestation |
| `runtime/` | Engine lifecycle, health monitoring, persisted state, control token, leases, and failover |
| `profiling/` | Calibration probes, cost-model fitting, and profile storage |
| `diagnostics/` | Fleet preflight checks, diagnostic bundles, and KV transfer checks |
| `observability/` | Prometheus metrics, monitoring stack, and request journals |
| `config/` | Config models, JSON loading, validation, and serialization |
| `dev/` | Local dev templates, `narwhal deploy --target local`, and `narwhal dev ask`, `watch`, and `demo` |
| `deployment/` | Engine launch plans and checks, stage runner, process supervision, attestation capture, and `narwhal deploy` |
| `fleet/` | `narwhal fleet` and `narwhal fleets` commands, saved fleet names, router pair client, fleet actions, and action log |
| `app/` | Multi-fleet Ink terminal application (`narwhal` with no arguments), Node subprocess host, fleet polling board, and bundled `app.mjs` |
| `terminal/` | Shared Rich console, color mode, status chips, key reading, and Braille plotting helpers |
| `simulation/` | Counterfactual trace replay, profile cards, and `narwhal what-if` |
| `backends/`, `backends/<name>/` | Engine backend registry and backend implementations |
| `gateway/` | Gateway API Inference Extension endpoint picker |
| `command.py`, `completion.py`, `command_results.py`, `cli_support.py` | Root `narwhal` CLI, shell completion, command results, shared options, and error output |
| `redaction.py` | Credential redaction for command results, diagnostic bundles, and deploy messages |
| `processes.py`, `files.py` | `/proc` process identity, owner-only file writes, and SHA-256 file digests |
| `cli.py` | `narwhal-serve` router entry point |
| `contracts.py`, `provenance.py`, `types.py` | Versioned document contracts, Kubernetes API group, build identity, and shared types |
| `logo.py`, `fleet.example.json` | Terminal logo and shipped example fleet file |

## Import rules

- Keep engine-specific code inside `backends/`.
- Load backends through `narwhal.backends.load`.
- Import each name from the module that defines it.
- Use only the Python standard library in modules listed under `STANDALONE` in `tools/maintenance/check_boundary.py`.
- Do not move or rename any module invoked via `python -m` by a container image, the Helm chart, or a deploy stage. Released artifacts depend on those module paths, and `make boundary` doesn't check them, so reviewers enforce path stability.

`make boundary` checks these rules along with the package boundaries in `RULES` inside `tools/maintenance/check_boundary.py`, printing the broken rule on failure.

## Metrics

Update `tests/data/metric_series.json` whenever you add or remove a metric.
