---
description: Installed commands, configuration files, and links to every CLI, configuration, HTTP API, telemetry, and file reference page.
type: reference
---

# Reference

Use these pages to look up CLI flags, configuration fields, HTTP routes, Prometheus metrics, and file schemas. For step-by-step procedures, see [Deploy](../deploy/index.md) and [Operate](../operate/index.md).

## Installed commands

The `narwhal-inference` package installs seven commands:

| Command | Purpose | `--format` |
| --- | --- | --- |
| [`narwhal`](cli/narwhal.md) | Deploy and manage fleets, validate configs, simulate workloads on profile cards, test local fleets, and collect diagnostics. | Yes |
| [`narwhal-serve`](cli/narwhal-serve.md) | Run a router. | No |
| [`narwhal-engine`](cli/narwhal-engine.md) | Prepare and launch engine processes after checks pass. | Yes |
| [`narwhal-check`](cli/narwhal-check.md) | Run deployment preflight gates. | Yes |
| [`narwhal-profile`](cli/narwhal-profile.md) | Measure engine service curves and write router profiles. | Yes |
| [`narwhal-attest`](cli/narwhal-attest.md) | Serve one engine's identity and attestation. | No |
| [`narwhal-witness`](cli/narwhal-witness.md) | Hold the primary-election lease for a router pair on SSH hosts. | No |

Every command accepts `--version`, which prints `narwhal-inference` and the installed distribution version.

Commands that support `--format` accept `text` (default) or `json`. With `--format json`, the command writes one result document to stdout and sends all other output to stderr. For the result schema, see [Command results and contract versions](files/command-results.md).

`narwhal` groups its subcommands into three areas:

| Area | Subcommands |
| --- | --- |
| Deployment and fleet control | [`deploy`](cli/deploy.md), [`fleet`](cli/fleet.md), [`dev`](cli/dev.md), `config`, `doctor`, and `completion` |
| Measurement and simulation | [`profile`](cli/profile.md), `card`, [`check`](cli/check.md), [`trial`](cli/trial.md), and [`what-if`](cli/what-if.md) |
| Observability and support | `observe`, [`journal`](cli/journal.md), and `diagnostics` |

For internal and operator commands invoked with `python -m`, see [Module commands](cli/modules.md).

## Configuration files

| File | Purpose | Reference |
| --- | --- | --- |
| NarwhalFleet | Fleet specification for `narwhal deploy` (`narwhal deploy init` writes `narwhal-fleet.yaml`). Covers engines, model, target, SLO, role control, serving, recovery, and measurements. | [NarwhalFleet](configuration/narwhalfleet.md) |
| Secrets file | Control token, engine API key, SSH passwords, and model token for SSH fleets (`spec.ssh.secretsFile`). | [SSH target](configuration/ssh.md) |
| Dev template | Model, engine build, ports, and role control settings for a local fleet (`spec.local.template`). | [Local target and dev templates](configuration/local.md) |
| Router fleet file | Engine endpoints and runtime settings read by `narwhal-serve --fleet`. | [Router fleet file](configuration/router-fleet-file.md) |
| Engine launch document | Per-engine GPUs, transfer devices, and backend runtime settings. | [Engine launch settings](configuration/engine-launch.md) |
| Environment | Tokens, timeouts, and target overrides read from process environment variables. | [Environment variables](configuration/environment.md) |
| Helm values | Configuration values for the Narwhal Helm chart. | [Helm chart values](configuration/helm-values.md) |

## CLI

<div class="grid cards" markdown>

-   [`narwhal`](cli/narwhal.md)

    ---

    Root options, `narwhal config {validate,inspect,diff}`, `card`, `observe`, `doctor`, `completion`, and `diagnostics collect`.

-   [`narwhal deploy`](cli/deploy.md)

    ---

    Subcommands and options for `narwhal deploy`, grouped by target.

-   [`narwhal fleet`](cli/fleet.md)

    ---

    `status`, `drain`, `readmit`, `join`, `remove`, `restart`, `reset`, `watch`, `explain`, `logs`, and `ask` subcommands.

-   [`narwhal dev`](cli/dev.md)

    ---

    `ask`, `watch`, and `demo` subcommands for local fleets.

-   [`narwhal profile`](cli/profile.md)

    ---

    `sweep`, `refit`, `merge`, and `copy` subcommands for engine profiles.

-   [`narwhal check`](cli/check.md)

    ---

    `preflight`, `calibrate`, `output`, and `verify-evidence` subcommands.

-   [`narwhal trial`](cli/trial.md)

    ---

    `prepare` and `run` subcommands, with `--fleet` and `--run` auto-wiring.

-   [`narwhal journal`](cli/journal.md)

    ---

    `summary` and `tail` subcommands for router request journals.

-   [`narwhal what-if`](cli/what-if.md)

    ---

    Counterfactual trace replay, workload shapes, rate-cliff and sizing sweeps, and `NarwhalFleet` export options.

-   [`narwhal-serve`](cli/narwhal-serve.md)

    ---

    Router options for listener binding, journaling, standby mode, leases, and state resume.

-   [`narwhal-engine`](cli/narwhal-engine.md)

    ---

    Subcommands and options for the engine launcher.

-   [`narwhal-check`](cli/narwhal-check.md)

    ---

    Preflight check options and gate names.

-   [`narwhal-profile`](cli/narwhal-profile.md)

    ---

    Profiling options and mutually exclusive flag rules.

-   [`narwhal-attest`](cli/narwhal-attest.md)

    ---

    Options for the attestation sidecar.

-   [`narwhal-witness`](cli/narwhal-witness.md)

    ---

    Options for the lease witness.

-   [Module commands](cli/modules.md)

    ---

    Commands run with `python -m`, including the capacity trial client and monitoring stack.

</div>

## Configuration

<div class="grid cards" markdown>

-   [NarwhalFleet](configuration/narwhalfleet.md)

    ---

    Top-level fields, `spec` section links, cross-field rules, and timeouts.

-   [Engines and model](configuration/engines.md)

    ---

    `spec.engines` fields for images, checkpoints, ports, and hardware.

-   [SSH target](configuration/ssh.md)

    ---

    `spec.ssh` fields and the SSH secrets file.

-   [Local target and dev templates](configuration/local.md)

    ---

    `spec.local`, dev template fields, and bundled local templates.

-   [SLO and role control](configuration/role-control.md)

    ---

    `spec.slo` and `spec.controller`, mapped from NarwhalFleet fields to router fleet file keys.

-   [Serving](configuration/serving.md)

    ---

    `spec.serving` settings for admission, limits, queuing, retries, and timeouts.

-   [Engine recovery](configuration/recovery.md)

    ---

    `spec.recovery` and `spec.recovery.health` thresholds.

-   [Profiling, calibration and fabric](configuration/measurement.md)

    ---

    `spec.profiling`, `spec.calibration`, `spec.fabric`, and `spec.firstTokenMarginS`.

-   [NarwhalFleet status](configuration/status.md)

    ---

    `status` fields, condition types, reasons, and printer columns.

-   [Router fleet file](configuration/router-fleet-file.md)

    ---

    The `narwhal.fleet` document and effective configuration output from `narwhal config inspect`.

-   [Engine launch settings](configuration/engine-launch.md)

    ---

    `spec.engines.launch` inputs and the `narwhal.engine-launch` document, by backend.

-   [Environment variables](configuration/environment.md)

    ---

    Environment variables read by Narwhal commands and processes.

-   [Helm chart values](configuration/helm-values.md)

    ---

    Helm chart values and the Kubernetes resources each value renders.

</div>

## HTTP API

<div class="grid cards" markdown>

-   [Completion routes](http-api/completions.md)

    ---

    `POST /v1/completions` and `POST /v1/chat/completions`, including status codes and error types.

-   [Inspection routes](http-api/inspection.md)

    ---

    `GET /v1/models`, `/health`, `/ready`, and `/metrics`.

-   [State route](http-api/state.md)

    ---

    Response fields for `GET /narwhal/state`.

-   [Control routes](http-api/control.md)

    ---

    Lifecycle, engine, target, and handoff routes and their authentication.

-   [Attestation sidecar routes](http-api/sidecar.md)

    ---

    `narwhal-attest` HTTP routes.

-   [Witness routes](http-api/witness.md)

    ---

    `narwhal-witness` lease routes and signed headers.

</div>

## Telemetry

<div class="grid cards" markdown>

-   [Traffic metrics](telemetry/traffic-metrics.md)

    ---

    Request totals, admission, refusals, outcomes, latency histograms, and SLO budget metrics.

-   [Role control metrics](telemetry/control-metrics.md)

    ---

    Role change, controller decision, demand evidence, and decode floor metrics.

-   [Engine and runtime metrics](telemetry/engine-metrics.md)

    ---

    Engine role, pool, health, availability, readiness, lifecycle, and membership metrics.

-   [Deployment and process metrics](telemetry/process-metrics.md)

    ---

    Deployment status, restart counts, witness, endpoint picker, and tool metrics.

-   [Alert rules](telemetry/alerts.md)

    ---

    Shipped alert rules with expressions, durations, severities, and descriptions.

</div>

## Files

<div class="grid cards" markdown>

-   [Run directory](files/run-directory.md)

    ---

    Run directory layout per target and the evidence each stage writes.

-   [Run record and deployment status](files/run-record.md)

    ---

    The `narwhal.deployment-run` and `narwhal.deployment-status` documents.

-   [Request journal](files/journal.md)

    ---

    Fields of a `narwhal.journal` row.

-   [Profile and calibration files](files/profiles.md)

    ---

    Profile store, sample sidecar, first-token calibration, and profiling limits.

-   [Router state files](files/router-state.md)

    ---

    State handoff, lease file, witness state file, and lifecycle and membership documents.

-   [Command results and contract versions](files/command-results.md)

    ---

    The `narwhal.command-result` document and versioned schemas.

-   [Diagnostic bundle](files/diagnostic-bundle.md)

    ---

    Bundle files, manifest schema, and redaction rules.

-   [Attestation and fabric evidence](files/evidence.md)

    ---

    Attestation document, engine contract, and fabric evidence files.

-   [Release manifest](files/release-manifest.md)

    ---

    Release manifest fields and signature verification rules.

-   [Capacity trial files](files/capacity-trial.md)

    ---

    Capacity trial workload file, thresholds, and result files.

</div>

## Stages and backends

<div class="grid cards" markdown>

-   [Deployment stages](stages.md)

    ---

    Stages for each target with scope, execution order, and timeout key.

-   [Engine backends](backends.md)

    ---

    Capabilities, defaults, and request limits for `vllm`, `sglang`, `trtllm`, and `llamacpp`.

</div>
