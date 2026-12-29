---
description: Configure a router fleet file for existing engines, attest and profile them, run preflight, and start narwhal-serve manually.
type: guide
---

# Running a router with existing engines

Start `narwhal-serve` in front of engines managed by your own tooling instead of `narwhal deploy`. Write a router fleet file, run an attestation sidecar beside each engine, profile and check the engines, and start the router.

`narwhal deploy` runs these same commands as deployment stages (see [Deploying to SSH hosts](ssh.md) and [Deploying to Kubernetes](kubernetes.md)). For all configuration keys, see [Router fleet file](../reference/configuration/router-fleet-file.md).

## Prerequisites

- Start all engines with the same model and engine build so every sidecar reports an identical engine contract (see [Engine backends](../reference/backends.md)). Keep client traffic off the engines and keep them idle until profiling and preflight finish.
- Install Narwhal on the router host and on every engine host (see [Get started](../get-started/index.md)).
- Allow TCP connections from the router host to every engine's HTTP port and attestation sidecar port.

## Write the router fleet file

### Start from the example

Print an annotated example router fleet file with `narwhal-check`:

```bash
narwhal-check --print-example-config > fleet.json
```

The router ignores configuration keys beginning with `_`, so you can leave the example comments in `fleet.json`.

### List the engines

Set `model` to the served model name and `hardware` to the accelerator shape of a single engine. Add one entry per engine under `engines`:

| Key | Value |
| --- | --- |
| `iid` | Engine ID, unique in the file |
| `url` | Base URL of the engine's HTTP API |
| `attestation_url` | URL of the engine's sidecar, ending in `/v1/attestation` |
| `role` | Initial engine role: `prefill` or `decode` |

Set `profiles.path` to the output path for `narwhal-profile`. For `slo`, `controller`, and serving sections, see [SLO and role control](../reference/configuration/role-control.md) and [Serving](../reference/configuration/serving.md).

### Set the credentials

The router reads its control token from `NARWHAL_ROUTER_TOKEN` and refuses to start without it. Generate at least 32 random bytes (64 hex digits or 43 base64url characters) and export the variable in the router's shell:

```bash
export NARWHAL_ROUTER_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
```

If your engines require an API key, set `engine.engine_api_key_env` in `fleet.json` to that environment variable name and export it before running the commands below. See [Security model](../concepts/security.md) for credential scope.

Each sidecar signs attestations with a shared key, and the router rejects any attestation it cannot verify. Generate the key with restricted permissions, copy it to the router host and every engine host, and set `engine.attestation_key_path` on the router host:

```bash
(umask 077 && python -c 'import secrets; print(secrets.token_hex(32))' > attestation.key)
```

### Validate the file

```bash
narwhal config validate --fleet fleet.json
```

`validate` checks the schema version, fields, endpoint references, and cross-field limits, then prints the engine count. Run `narwhal config inspect --fleet fleet.json` to print resolved settings and defaults as JSON.

## Attest the engines

Each sidecar serves its engine's contract and process start time to the router. See [Engine attestation](../concepts/attestation.md).

### Write the attestation document

Download [`config/engine-attestation.example.json`](https://github.com/narwhal-inference/Narwhal/blob/main/config/engine-attestation.example.json) and create one copy per engine. Populate `contract` with the live engine's values and `sources` with the origin of each value. See [Attestation and fabric evidence](../reference/files/evidence.md).

### Start a sidecar beside each engine

Start `narwhal-attest` on each engine host. Set `--host` and `--port` to the bind address for `attestation_url`, and pass the engine PID to `--engine-pid`:

```bash
narwhal-attest --document engine-attestation.json --engine-base http://127.0.0.1:8000 \
  --engine-url http://<engine-host-address>:8000 \
  --key-file attestation.key --attestation-url http://<engine-host-address>:8010/v1/attestation \
  --backend vllm --host <engine-host-address> --port 8010 --engine-pid <pid>
```

The sidecar signs both `--attestation-url` and the engine URL, and the router rejects any mismatch with `fleet.json`. Match `--attestation-url` to `attestation_url` (or its normalized form with a lowercase scheme and no empty query string). By default, the sidecar signs `--engine-base` as the engine URL. When `fleet.json` lists a different address for the engine, pass that address to `--engine-url`.

For containerized engines, pass `--engine-container` instead of `--engine-pid`. When engines require an API key, pass its environment variable name to `--engine-key-env`.

At startup, `narwhal-attest` checks the live engine version and exits if it differs from `contract.engine_version`. See [`narwhal-attest`](../reference/cli/narwhal-attest.md) for all options.

### Write the engine contract to the fleet file

Run `finalize-fleet` to read each sidecar's attestation and verify it against the live engine:

```bash
python -m narwhal.deployment.attestation_contract.cli finalize-fleet --fleet fleet.json
```

When every sidecar reports the same contract, `finalize-fleet` writes it to `engine_contract` and saves a backup at `fleet.before-attestation-<id>.json`. On success, `finalize-fleet` prints `Router fleet contract verified across live sidecars: <fingerprint>`. If `fleet.json` already defines `engine_contract`, `finalize-fleet` verifies it without editing the file.

Pass a regular file to `--fleet`. `finalize-fleet` rejects symbolic links.

## Measure the engines

### Profile the engines

`narwhal-profile` measures each engine's prefill and decode curves and writes the profile store to `profiles.path`:

```bash
narwhal-profile --fleet fleet.json
```

The router refuses to start if any engine in `fleet.json` is absent from the profile store. See [Profiling engines](../measure/profiling.md) for sweep options.

### Run preflight

Run `narwhal-check` to test preflight gates against the live engines and profile store. Pass `--evidence-out` (which requires `engine_contract` in `fleet.json`) to save KV handoff results for every directed engine pair to a new file:

```bash
narwhal-check --fleet fleet.json --evidence-out preflight-evidence.json
```

When all gates pass, `narwhal-check` prints `all gates pass` on the last line and exits with status 0. It exits with status 1 when a gate fails, or when you pass `--evidence-out` and `narwhal-check` skips a gate.

### Calibrate the first-token deadline

Without a calibration file, the router starts and logs an uncalibrated first-token deadline. To calibrate the fleet and set `engine.first_token_calibration_path` and `engine.first_token_timeout_s`, see [Running preflight and calibration](../measure/preflight.md).

## Start the router

`narwhal-serve` binds `127.0.0.1` by default. Pass `--host` to bind an address reachable by clients:

!!! warning

    Any client that can reach this address can send completion requests to the router. Bind a private network address, or place an authenticating proxy in front of the router. See [Security model](../concepts/security.md#client-requests).

```bash
narwhal-serve --fleet fleet.json --host <router-address> --port 8000
```

The router appends its request journal to `journal.jsonl` beside the profile store unless you pass `--journal`. If a startup check fails, `narwhal-serve` prints `narwhal-serve: start router: a startup check failed; the log above names it` and exits.

For a standby router and lease configuration, see [Router lease and failover](../concepts/router-failover.md). See [`narwhal-serve`](../reference/cli/narwhal-serve.md) for all flags.

### Check the router

Query `/ready` to confirm the router is accepting traffic:

```bash
curl -fsS http://<router-address>:8000/ready
```

The router returns HTTP 200 with `status: ready` once ready, or HTTP 503 with the blocking reason in `reason`. See [Checking fleet state](../operate/state.md).

## Launch the engines with narwhal-engine

To launch engines from a checked plan without running `narwhal deploy`, use `narwhal-engine` on each engine host. `prepare` reads inputs from the launch record in `NARWHAL_ENGINE_LAUNCH_CONFIG` and `NARWHAL_*` environment variables. See [Engine launch settings](../reference/configuration/engine-launch.md) and [Environment variables](../reference/configuration/environment.md).

Run these subcommands in order on the engine host:

| Step | Command | Result |
| :---: | --- | --- |
| 1 | `narwhal-engine inspect-host --out <dir>` | Checks the host against the launch record and writes `host-inspection.json` |
| 2 | `narwhal-engine prepare --out <launch>` | Creates a new launch directory containing the launch plan |
| 3 | `narwhal-engine check --run <launch>` | Runs the plan's runtime check and writes `checked.json` |
| 4 | `narwhal-engine start --run <launch> --ready-seconds <n>` | Starts the engine container and waits for its health endpoint |
| 5 | `narwhal-engine probe --run <launch> --out <dir>` | Checks the live engine over HTTP and writes `probe.json` |

`start` launches container plans. For native process plans, run `narwhal-engine start-native` instead. See [`narwhal-engine`](../reference/cli/narwhal-engine.md) for all subcommands.

Once an engine has a launch directory, generate its attestation document and run the sidecar directly from `<launch>` instead of writing `engine-attestation.json` by hand:

```bash
python -m narwhal.deployment.attestation_contract.cli capture --run <launch>
python -m narwhal.deployment.attestation_contract.cli serve --run <launch>
```

`capture` builds the attestation document from the running engine's evidence. `serve` starts the sidecar on the launch plan's attestation address after verifying the document against the live engine. See [Module commands](../reference/cli/modules.md).
