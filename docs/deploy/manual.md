---
description: Configure a router fleet file for existing engines, attest and profile them, run preflight, and start narwhal-serve manually.
type: guide
---

# Running a router with existing engines

This guide starts a Narwhal router in front of existing engines without running `narwhal deploy`. It walks through the router fleet file, engine attestation, profiling, preflight checks, and router startup.

`narwhal deploy` automates these same commands as stages (see [Deploying to SSH hosts](ssh.md) or [Deploying to Kubernetes](kubernetes.md)). For the full key reference, see [Router fleet file](../reference/configuration/router-fleet-file.md).

## Prerequisites

- **Engines**: Start all engines with the same model and engine build so every sidecar reports an identical engine contract (see [Engine backends](../reference/backends.md)). Keep client traffic off the engines until the router is ready, and keep them idle during profiling and preflight.
- **Attestation sidecars**: Complete [Get started](../get-started/index.md) on each engine host to install `narwhal-attest`. You will start one sidecar beside each engine in [Attest the engines](#attest-the-engines).
- **Router fleet file**: Complete [Get started](../get-started/index.md) on the router host, where you will write the file in [Write the router fleet file](#write-the-router-fleet-file).
- **Network**: Ensure the router host can reach every engine's HTTP port and attestation sidecar port.

## Write the router fleet file

### Start from the example

`narwhal-check --print-example-config` prints an annotated example router fleet file:

```bash
narwhal-check --print-example-config > fleet.json
```

The router ignores configuration keys beginning with `_`, so the example's notes can remain in the file.

### List the engines

Set `model` to the served model name and `hardware` to the accelerator shape of one engine. Give each engine one entry in `engines`:

| Key | Value |
| --- | --- |
| `iid` | Engine ID, unique in the file |
| `url` | Base URL of the engine's HTTP API |
| `attestation_url` | URL of the engine's sidecar, ending in `/v1/attestation` |
| `role` | Initial engine role: `prefill` or `decode` |

Set `profiles.path` to where `narwhal-profile` writes the profile store. For `slo`, `controller`, and other sections, see [SLO and role control](../reference/configuration/role-control.md) and [Serving](../reference/configuration/serving.md).

### Set the credentials

The router reads its control token from `NARWHAL_ROUTER_TOKEN` and refuses to start without it. Use at least 32 random bytes (64 hex digits or 43 base64url characters). Generate one and export it in the shell that starts the router:

```bash
export NARWHAL_ROUTER_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
```

If engines require an API key, set `engine.engine_api_key_env` in the fleet file to that environment variable name and export it in every shell running these commands. See [Security model](../concepts/security.md) for how Narwhal uses both credentials.

Sidecars sign each attestation with an attestation key, and the router rejects any attestation it cannot verify. Generate the key with restricted permissions, copy it to every engine host and the router host, and set `engine.attestation_key_path` to its path on the router host:

```bash
(umask 077 && python -c 'import secrets; print(secrets.token_hex(32))' > attestation.key)
```

### Validate the file

```bash
narwhal config validate --fleet fleet.json
```

`validate` checks schema version, fields, endpoint references, and cross-field limits, then prints the engine count. `narwhal config inspect --fleet fleet.json` prints the resolved settings and defaults as JSON.

## Attest the engines

Each sidecar exposes its engine's contract and process start time. See [Engine attestation](../concepts/attestation.md) for how the router uses them.

### Write the attestation document

Download [`config/engine-attestation.example.json`](https://github.com/narwhal-inference/Narwhal/blob/main/config/engine-attestation.example.json) and copy it once per engine. Fill `contract` with the running engine's values and `sources` with where each value came from. See [Attestation and fabric evidence](../reference/files/evidence.md).

### Start a sidecar beside each engine

Start `narwhal-attest` on each engine host. `--host` and `--port` set the address in `attestation_url`, and `--engine-pid` is the engine process PID:

```bash
narwhal-attest --document engine-attestation.json --engine-base http://127.0.0.1:8000 \
  --engine-url http://<engine-host-address>:8000 \
  --key-file attestation.key --attestation-url http://<engine-host-address>:8010/v1/attestation \
  --backend vllm --host <engine-host-address> --port 8010 --engine-pid <pid>
```

Match `--attestation-url` to the engine's `attestation_url` in the fleet file. Signatures cover that exact URL (or its normalized form with a lowercase scheme and no empty query string), and the router rejects mismatches. Signatures also cover the engine URL read from `--engine-base`. If the fleet file lists a different URL for the engine, pass it via `--engine-url`.

For containerized engines, pass `--engine-container` instead of `--engine-pid`. If engines require an API key, add `--engine-key-env` with the variable name holding it.

`narwhal-attest` checks the live engine version at startup and exits on mismatch with `contract.engine_version`. See [`narwhal-attest`](../reference/cli/narwhal-attest.md) for all options.

### Write the engine contract to the fleet file

`finalize-fleet` reads each engine's attestation and verifies it against the live engine:

```bash
python -m narwhal.deployment.attestation_contract.cli finalize-fleet --fleet fleet.json
```

If every sidecar reports the same contract, `finalize-fleet` writes it to `engine_contract` and saves a backup as `fleet.before-attestation-<id>.json`. The final line reads `Router fleet contract verified across live sidecars: <fingerprint>`. If the file already defines a contract, `finalize-fleet` verifies it without editing the file.

`fleet.json` must be a regular file. `finalize-fleet` rejects symbolic links.

## Measure the engines

### Profile the engines

`narwhal-profile` measures each engine's prefill and decode curves and writes the profile store to `profiles.path`:

```bash
narwhal-profile --fleet fleet.json
```

The router refuses to start if any engine in the fleet file is missing from the profile store. See [Profiling engines](../measure/profiling.md) for sweep options.

### Run preflight

`narwhal-check` runs preflight gates against the live engines and profiles. With `--evidence-out`, it also saves the KV handoff result for every directed engine pair to a new file:

```bash
narwhal-check --fleet fleet.json --evidence-out preflight-evidence.json
```

When all gates pass, the last line starts with `all gates pass` and exit status is 0. Failed gates exit with status 1, as do skipped gates when `--evidence-out` is set. `--evidence-out` requires `engine_contract` in the fleet file.

### Calibrate the first-token deadline

Without a calibration file, the router starts and logs that the first-token deadline is uncalibrated. To calibrate and set `engine.first_token_calibration_path` and `engine.first_token_timeout_s`, see [Running preflight and calibration](../measure/preflight.md).

## Start the router

`narwhal-serve` binds `127.0.0.1` by default. Use `--host` to expose an address clients can reach:

!!! warning

    Any client that can reach this address can send completion requests to the router. Bind a private network address, or place an authenticating proxy in front of the router. See [Security model](../concepts/security.md#client-requests).

```bash
narwhal-serve --fleet fleet.json --host <router-address> --port 8000
```

The router appends its request journal to `journal.jsonl` beside the profile store unless `--journal` specifies another path. If a startup check fails, `narwhal-serve` prints `narwhal-serve: start router: a startup check failed; the log above names it` and exits.

For a standby router and lease setup, see [Router lease and failover](../concepts/router-failover.md). See [`narwhal-serve`](../reference/cli/narwhal-serve.md) for all flags.

### Check the router

`/ready` returns HTTP 200 with `status: ready` once the router starts accepting requests:

```bash
curl -fsS http://<router-address>:8000/ready
```

Until then, `/ready` returns HTTP 503 with the reason in `reason`. See [Checking fleet state](../operate/state.md) for states.

## Launch the engines with narwhal-engine

`narwhal-engine` starts an engine from a checked launch plan, just like `narwhal deploy` stages do. Each command reads or writes one launch directory. `prepare` reads inputs from the launch record in `NARWHAL_ENGINE_LAUNCH_CONFIG` and `NARWHAL_*` environment variables. See [Engine launch settings](../reference/configuration/engine-launch.md) and [Environment variables](../reference/configuration/environment.md).

Run these commands in order on the engine host:

| Step | Command | Result |
| :---: | --- | --- |
| 1 | `narwhal-engine inspect-host --out <dir>` | Checks the host against the launch record and writes `host-inspection.json` |
| 2 | `narwhal-engine prepare --out <launch>` | Creates a new launch directory containing the launch plan |
| 3 | `narwhal-engine check --run <launch>` | Runs the plan's runtime check and writes `checked.json` |
| 4 | `narwhal-engine start --run <launch> --ready-seconds <n>` | Starts the engine container and waits for its health endpoint |
| 5 | `narwhal-engine probe --run <launch> --out <dir>` | Checks the live engine over HTTP and writes `probe.json` |

`start` handles container plans. For native plans, use `narwhal-engine start-native`. See [`narwhal-engine`](../reference/cli/narwhal-engine.md) for all subcommands.

When an engine already has a launch directory, these two commands replace the manual attestation document and `narwhal-attest` invocation:

```bash
python -m narwhal.deployment.attestation_contract.cli capture --run <launch>
python -m narwhal.deployment.attestation_contract.cli serve --run <launch>
```

`capture` generates the attestation document from the started engine's evidence. `serve` runs the sidecar on the launch plan's attestation address once the document matches live evidence. See [Module commands](../reference/cli/modules.md).
