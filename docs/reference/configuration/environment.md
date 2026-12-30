---
description: Environment variables read by Narwhal commands and processes, including defaults and corresponding fleet fields.
type: reference
---

# Environment variables

`narwhal deploy` derives most `NARWHAL_` variables from the [NarwhalFleet](narwhalfleet.md) configuration, so operators normally set only the variables under [Operator variables](#variables-that-the-operator-sets). For `spec.engines.launch` entries, see [Engine launch settings](engine-launch.md).

<a id="variables-that-the-operator-sets"></a>

## Operator variables

| Variable | Read by | Default | Meaning |
| --- | --- | --- | --- |
| `NARWHAL_ROUTER_TOKEN` | `narwhal-serve`, `narwhal-witness` | None (required) | Router control token: at least 64 hex digits or 43 base64url characters. |
| `NARWHAL_ROUTER_TOKEN` | `narwhal fleet` on SSH hosts | None | Fallback control token when no fleet file sets one. Every fleet action requires a token. |
| `NARWHAL_ROUTER_TOKEN` | `narwhal diagnostics collect`, the monitoring stack command, and `narwhal-check` or `narwhal-profile` with `--router-url` | None (required) | Control token sent to router read routes. The monitoring stack stages this token for Prometheus. |
| `NARWHAL_ROUTER_TOKEN` | `narwhal deploy --target local` | Token written to `router-token` in the run directory | Control token for the local router. |
| `NARWHAL_ENGINE_API_KEY` | `narwhal deploy --target local` | Unset | Engine API key for a local fleet when the fleet file omits a key variable. |
| `NARWHAL_TOOL_METRICS_URL` | `narwhal-check`, `narwhal-profile` | Unset (disabled) | Default for `--metrics-url` (`http://host:port`), also scraped by the monitoring stack. |
| `NARWHAL_NOTIFY` | `narwhal deploy roll`, `narwhal fleet`, `narwhal check`, `narwhal diagnostics collect` | Unset (disabled) | Terminal completion alert mode: `bell`, `osc9`, `auto`, `1`, `true`, `yes`, or `on`. Suppressed on non-TTY streams, `TERM=dumb`, or `NO_COLOR`. |
| `NARWHAL_KUBECTL` | `narwhal deploy` and `narwhal fleet` with `--target kubernetes` | `kubectl` | Path to the `kubectl` binary. |
| `NARWHAL_KUBERNETES_CONTEXT` | `narwhal deploy` and `narwhal fleet` with `--target kubernetes` | Unset (current context) | Kubernetes context passed to `kubectl`. |
| `NARWHAL_KUBERNETES_STATE_CLAIM` | `narwhal deploy` with `--target kubernetes` | `narwhal-state` | State PersistentVolumeClaim name assumed during workstation fleet validation. |
| `NARWHAL_STAGE_CLEANUP_GRACE_SECONDS` | `narwhal deploy`, `narwhal-engine` | `10` | Seconds between SIGTERM and SIGKILL when stopping a stage command. |
| `NARWHAL_STAGE_KILL_GRACE_SECONDS` | `narwhal deploy`, `narwhal-engine` | `5` | Seconds to wait after SIGKILL. |
| `NARWHAL_STAGE_TIMEOUT_SECONDS` | `narwhal-engine` | `300` | Default timeout in seconds per `narwhal-engine` command. `narwhal deploy` sets this from `spec.timeouts.defaultSeconds`. |
| `NARWHAL_STAGE_<STAGE>_TIMEOUT_SECONDS` | `narwhal-engine` | `NARWHAL_STAGE_TIMEOUT_SECONDS` | Per-stage timeout in seconds. `<STAGE>` is the uppercase stage name with non-alphanumeric characters replaced by `_`. `narwhal deploy` sets this from `spec.timeouts.stages`. |
| `NARWHAL_DOCKER_RECONCILE_SECONDS` | `narwhal-engine` | `30` | Time budget in seconds to inspect and remove containers in a launch directory. |
| `NARWHAL_SUPERVISOR_CONTAINER` | `narwhal-serve`, `narwhal-attest` | Unset (restart count disabled) | Docker container name queried for process restart counts. `narwhal deploy` sets this on containers it starts. |
| `NARWHAL_FLEET` | Router app created without explicit configuration | None (required in that mode) | Router fleet file path. `narwhal-serve` takes `--fleet` instead. |

Every timeout or grace duration must be a finite number above zero.

On SSH and Kubernetes targets, `narwhal deploy` strips inherited `NARWHAL_` variables from stage environments before applying fleet-derived values. It preserves `NARWHAL_KUBECTL`, `NARWHAL_KUBERNETES_CONTEXT`, `NARWHAL_KUBERNETES_STATE_CLAIM`, `NARWHAL_STAGE_CLEANUP_GRACE_SECONDS`, and `NARWHAL_STAGE_KILL_GRACE_SECONDS`.

<a id="variables-that-a-setting-names"></a>

### Variables referenced by a setting

Several flags and configuration fields accept an environment variable name and read the secret or URL from that variable at startup:

| Setting | Read by | Meaning |
| --- | --- | --- |
| `engine.engine_api_key_env` in the [router fleet file](router-fleet-file.md) | `narwhal-serve` | Variable holding the API key sent to engines. Startup fails if the variable is unset or matches the control token. |
| `${VARIABLE}` in `engines[].url` or `engines[].attestation_url` | Commands loading the router fleet file | Engine or sidecar endpoint URL. The reference must be the entire string. Loading fails if the variable is unset, empty, or nested. |
| `--engine-key-env` | `narwhal-attest` | Variable holding the engine API key the sidecar sends to its engine. |
| `--model-token-env` | `narwhal deploy init` and `narwhal deploy run` | Variable holding the access token for a private `hf://` or `s3://` checkpoint source. |
| `--api-key-env` | `python -m narwhal.deployment.load_trial` | Variable holding the Bearer token for trial requests. |
| `--router-token-env` | `python -m narwhal.deployment.load_trial` | Variable holding the router control token for `/narwhal/state` requests. |

### Monitoring stack

`python -m narwhal.observability.stack.start.cli` reads the variables below (see [Module commands](../cli/modules.md)). On SSH hosts, `narwhal deploy` sets `NARWHAL_FLEET_NAME`, `NARWHAL_ALERTMANAGER_URL`, `NARWHAL_PROMETHEUS_LISTEN_ADDRESS`, and `NARWHAL_GRAFANA_BIND_ADDRESS` from `spec.ssh.monitoring`. It passes router, sidecar, and witness URLs plus engine GPUs as CLI flags. See [SSH target](#ssh-target).

| Variable | Default | Meaning |
| --- | --- | --- |
| `NARWHAL_ROUTER_URL` | None (required without `--router-url`) | Comma-separated router origins for Prometheus to scrape. |
| `NARWHAL_TARGETS_URL` | Router URL | Default for `--targets-url`. Required for a router pair. |
| `NARWHAL_SIDECAR_URLS` | Unset | Comma-separated attestation sidecar origins for Prometheus to scrape. |
| `NARWHAL_WITNESS_URL` | Unset | Default for `--witness-url`. |
| `NARWHAL_FLEET_NAME` | `default` | Default for `--fleet-name`. |
| `NARWHAL_ALERTMANAGER_URL` | Unset | Default for `--alertmanager-url`. |
| `NARWHAL_PROMETHEUS_LISTEN_ADDRESS` | `127.0.0.1:9090` | Prometheus listen address. |
| `NARWHAL_GRAFANA_BIND_ADDRESS` | `127.0.0.1` | Grafana bind address (host only, without a port). |
| `NARWHAL_TOOL_METRICS_URL` | Unset | Metrics listener of a Narwhal tool, added as a scrape target. |
| `NARWHAL_ENGINE_GPUS` | Unset | Default for `--engine-gpu`. Comma-separated `IID=UUID@ORIGIN` entries scraped from NVIDIA Data Center GPU Manager (DCGM) exporters (`IID` such as `n1`, `nvidia-smi -L` `UUID`, and `http://HOST:PORT`). |

The command exports `NARWHAL_PROMETHEUS_URL`, `NARWHAL_GRAFANA_URL`, `NARWHAL_GRAFANA_ANONYMOUS`, `NARWHAL_RENDERER_ADDRESS`, `NARWHAL_RENDERER_TOKEN`, and `NARWHAL_PROMETHEUS_CONFIG_DIGEST` for the stack's Compose file.

## Engine role environment

`narwhal-engine inspect-host` and `narwhal-engine prepare` read per-engine settings from the environment. `narwhal deploy` populates these variables from the fleet file, so edit the corresponding field under [Fleet-derived variables](#variables-that-the-fleet-file-sets) to change them. Operators running `narwhal-engine` manually set them directly, as shown in [Running a router with existing engines](../../deploy/manual.md). `<n>` is the engine number in `engine-<n>`.

| Variable | Required | Meaning |
| --- | --- | --- |
| `NARWHAL_ENGINE_LAUNCH_CONFIG` | Yes | Path to the engine's [launch record](engine-launch.md#launch-record-of-one-engine). |
| `NARWHAL_ENGINE_IMAGE` | Container and Kubernetes plans | Engine image. Container plans accept an image ID or registry digest. Kubernetes plans require a registry digest. |
| `NARWHAL_ENGINE_MODEL_NAME` | Yes | Served model name. |
| `NARWHAL_ENGINE_PORT` | Yes | Engine HTTP TCP port. |
| `NARWHAL_ATTEST_PORT` | Yes | Attestation sidecar TCP port. |
| `NARWHAL_KV_SIDE_CHANNEL_PORT` | Yes | KV side-channel TCP port. Must differ from `NARWHAL_ENGINE_PORT` and `NARWHAL_ATTEST_PORT`. |
| `NARWHAL_NCCL_PORT` | SGLang engines | Port passed to SGLang as `--nccl-port` for NCCL setup. Must differ from the engine's other ports. `--nccl-port` in engine arguments overrides this value. |
| `NARWHAL_UCX_TCP_PORT_RANGE` | Yes | Engine `UCX_TCP_PORT_RANGE` value. |
| `NARWHAL_NODE_<n>_URL` | Yes | Engine `http` URL on port `NARWHAL_ENGINE_PORT`. |
| `NARWHAL_NODE_<n>_IP` | `inspect-host`, container, and native plans | Engine address on the transfer fabric. `inspect-host` requires an IP address. |
| `NARWHAL_NODE_<n>_ATTESTATION_URL` | `inspect-host` and Kubernetes plans | Sidecar attestation URL. Kubernetes plans require path `/v1/attestation` on port `NARWHAL_ATTEST_PORT`. |
| `NARWHAL_MODEL_DIR` | Yes | Model directory path. |
| `NARWHAL_MODEL_CONFIG_SHA256` | Yes | SHA-256 digest of `config.json` in `NARWHAL_MODEL_DIR`. |
| `NARWHAL_MODEL_TREE_SHA256` | No | Expected SHA-256 digest of the model directory files. |
| `NARWHAL_MODEL_PATH` | No | Single-file checkpoint path. Container plans require a regular file inside `NARWHAL_MODEL_DIR`. |
| `NARWHAL_MODEL_SHA256` | With `NARWHAL_MODEL_PATH` in container plans | SHA-256 digest of the model file. |
| `NARWHAL_MODEL_REVISION` | Native plans | Model revision: 40-character commit hash, or `sha256:` followed by 64 hex digits. |
| `NARWHAL_DEPLOYMENT_REVISION` | Yes | Deployment revision recorded in the plan. |
| `NARWHAL_ENGINE_API_KEY` | No | Engine API key. Kubernetes plans reject this variable and read the Secret in `NARWHAL_KUBERNETES_API_KEY_SECRET` instead. |
| `NARWHAL_CACHE_CAPTURE_HOOK`, `NARWHAL_CACHE_CAPTURE_HOOK_SHA256` | vLLM and TensorRT-LLM | File path and SHA-256 digest of the cache capture hook. |
| `NARWHAL_FABRIC_INTERFACE`, `NARWHAL_RUN_DIR` | `inspect-host` | Fabric network interface and run directory verified during host inspection. |

For SGLang engines, `narwhal deploy` also sets `NARWHAL_TRANSFER_MEASURE_TOOL` and `NARWHAL_TRANSFER_MEASURE_SHA256` to the path and SHA-256 digest of the transfer measurement tool. The `transfer-measure` stage verifies the digest before running the tool, and the tool reads `NARWHAL_ENGINE_API_KEY`.

`narwhal-engine prepare --backend kubernetes` also reads the Kubernetes variables below. For the fleet fields controlling the GPU resource, remote direct memory access (RDMA) resource, model volume, API key Secret, and RuntimeClass, see [Kubernetes target](#kubernetes-target). The controller sets the remaining variables outside the fleet file.

| Variable | Default | Meaning |
| --- | --- | --- |
| `NARWHAL_KUBERNETES_GPU_RESOURCE` | None (required) | Extended resource name for GPUs. |
| `NARWHAL_KUBERNETES_RDMA_RESOURCE` | None (required for `ucx_rdma`) | Extended resource name for RDMA devices. Must differ from `NARWHAL_KUBERNETES_GPU_RESOURCE`. |
| `NARWHAL_KUBERNETES_MODEL_VOLUME` | None (required) | Model volume source serialized as JSON. |
| `NARWHAL_KUBERNETES_SERVICE_ACCOUNT` | None (required) | Service account the attestation sidecar uses to read its pod. |
| `NARWHAL_KUBERNETES_SIDECAR_IMAGE` | None (required) | Registry digest of the Narwhal image for the sidecar. |
| `NARWHAL_KUBERNETES_API_KEY_SECRET` | Unset | Engine API key Secret as `<secret name>/<key>`. |
| `NARWHAL_KUBERNETES_RUNTIME_CLASS` | Unset | Engine pod RuntimeClass. |
| `NARWHAL_KUBERNETES_RUN_AS_USER`, `NARWHAL_KUBERNETES_RUN_AS_GROUP` | `10001` | Non-root user and group IDs for Narwhal containers. |
| `NARWHAL_KUBERNETES_SIDECAR_USER` | `10002` | Non-root user ID for the attestation sidecar. Must differ from `NARWHAL_KUBERNETES_RUN_AS_USER` and `10001`. |

<a id="variables-that-the-fleet-file-sets"></a>

## Fleet-derived variables

`narwhal deploy` builds stage environments from the fleet file, and the `discover` stage writes derived values to `deployment.env` in the `--config` directory. Edit the corresponding fleet field below to change a value. Validation errors naming these variables refer to the same fields. `<n>` is the engine number, counted from 1.

| Variable | Fleet field |
| --- | --- |
| `NARWHAL_ROUTER_TOKEN` | `routerToken` in the secrets file, or `spec.controlTokenSecret` on Kubernetes |
| `NARWHAL_ENGINE_KEY` | `engineKey` in the secrets file, or `spec.engines.apiKeySecret` on Kubernetes |
| `NARWHAL_ENGINE_IMAGE` | `spec.engines.image` |
| `NARWHAL_ENGINE_MODEL_NAME` | `spec.engines.model.name` |
| `NARWHAL_MODEL_TREE_SHA256` | `spec.engines.model.treeSha256` |
| `NARWHAL_MODEL_PATH` | `spec.engines.model.file`, under `spec.ssh.modelDir` or the model volume |
| `NARWHAL_MODEL_SHA256` | `spec.engines.model.fileSha256` |
| `NARWHAL_MODEL_SOURCE` | `spec.engines.model.fetch.source` |
| `NARWHAL_MODEL_SOURCE_REVISION` | `spec.engines.model.fetch.revision` |
| `NARWHAL_MODEL_SOURCE_ENDPOINT` | `spec.engines.model.fetch.endpoint` |
| `NARWHAL_MODEL_SOURCE_REGION` | `spec.engines.model.fetch.region` |
| `NARWHAL_ENGINE_PORT`, `NARWHAL_NODE_<n>_ENGINE_PORT` | `spec.engines.ports.engine`, `spec.engines.nodes[<n-1>].ports.engine` |
| `NARWHAL_ATTEST_PORT`, `NARWHAL_NODE_<n>_ATTEST_PORT` | `spec.engines.ports.attestation`, `spec.engines.nodes[<n-1>].ports.attestation` |
| `NARWHAL_KV_SIDE_CHANNEL_PORT`, `NARWHAL_NODE_<n>_KV_SIDE_CHANNEL_PORT` | `spec.engines.ports.sideChannel`, `spec.engines.nodes[<n-1>].ports.sideChannel` |
| `NARWHAL_NCCL_PORT`, `NARWHAL_NODE_<n>_NCCL_PORT` | `spec.engines.ports.nccl`, `spec.engines.nodes[<n-1>].ports.nccl` |
| `NARWHAL_UCX_TCP_PORT_RANGE`, `NARWHAL_NODE_<n>_UCX_TCP_PORT_RANGE` | `spec.engines.ports.ucxTcpPortRange`, `spec.engines.nodes[<n-1>].ports.ucxTcpPortRange` |
| `NARWHAL_FABRIC_INTERFACE`, `NARWHAL_NODE_<n>_FABRIC_INTERFACE` | `spec.engines.fabricInterface`, `spec.engines.nodes[<n-1>].fabricInterface` |
| `NARWHAL_RDMA_GID_INDEX`, `NARWHAL_NODE_<n>_RDMA_GID_INDEX` | `spec.engines.rdma.gidIndex`, `spec.engines.nodes[<n-1>].rdma.gidIndex` |
| `NARWHAL_RDMA_ROCE_MODE`, `NARWHAL_NODE_<n>_RDMA_ROCE_MODE` | `spec.engines.rdma.roceMode`, `spec.engines.nodes[<n-1>].rdma.roceMode` |
| `NARWHAL_GPUS_PER_ENGINE` | `spec.engines.gpusPerEngine` |
| `NARWHAL_TTFT_S` | `spec.slo.ttftS` |
| `NARWHAL_TPOT_S` | `spec.slo.tpotS` |
| `NARWHAL_ROUTER_OVERHEAD_S` | `spec.slo.routerOverheadS` |
| `NARWHAL_FIRST_TOKEN_MARGIN_S` | `spec.firstTokenMarginS` |
| `NARWHAL_FLEET_SETTINGS` | `spec.controller`, `spec.serving`, and `spec.recovery` serialized as one JSON object |
| `NARWHAL_MEDIA_DOMAINS` | `spec.serving.mediaDomains` as a JSON array |
| `NARWHAL_PROFILE_LIMITS` | `spec.profiles` as one JSON object |
| `NARWHAL_PROFILE_PREFILL_ON_DECODE` | `spec.serving.prefillOnDecode` (set to `true` only when the field is `true`) |
| `NARWHAL_PROFILE_PREFILL_LENS` | `spec.profiling.prefillLens` |
| `NARWHAL_PROFILE_DECODE_INPUT_LENS` | `spec.profiling.decodeInputLens` |
| `NARWHAL_PROFILE_DECODE_CONCURRENCY` | `spec.profiling.decodeConcurrency` |
| `NARWHAL_PROFILE_WARMUP_REQUESTS` | `spec.profiling.warmupRequests` |
| `NARWHAL_PROFILE_DECODE_REPEATS` | `spec.profiling.decodeRepeats` |
| `NARWHAL_CALIBRATION_INPUT_TOKENS` | `spec.calibration.inputTokens` |
| `NARWHAL_CALIBRATION_SAMPLES` | `spec.calibration.samples` |
| `NARWHAL_CALIBRATION_OBSERVATION_TIMEOUT_S` | `spec.calibration.observationTimeoutS` |
| `NARWHAL_FABRIC_PROMPT_TOKENS` | `spec.fabric.workload.promptTokens` |
| `NARWHAL_FABRIC_HANDOFFS_PER_S` | `spec.fabric.workload.handoffsPerS` |
| `NARWHAL_FABRIC_BURST` | `spec.fabric.workload.burst` |
| `NARWHAL_FABRIC_TRANSFER_BUDGET_S` | `spec.fabric.workload.transferBudgetS` |
| `NARWHAL_FABRIC_HEADROOM` | `spec.fabric.workload.headroom` |
| `NARWHAL_FABRIC_TEST_PORT` | `spec.fabric.testPort` |
| `NARWHAL_STAGE_TIMEOUT_SECONDS` | `spec.timeouts.defaultSeconds` |
| `NARWHAL_STAGE_<STAGE>_TIMEOUT_SECONDS` | `spec.timeouts.stages.<stage>` |
| Launch input such as `NARWHAL_ENGINE_BACKEND` or `NARWHAL_NODE_<n>_GPU_IDS` | Matching entry in `spec.engines.launch` |

When a fleet omits ports for engine `<n>`, `narwhal deploy` assigns these defaults:

- Engine HTTP port: `8000 + n`
- Attestation port: `9000 + n`
- Side-channel port: `5600 + n`
- NCCL port (SGLang only): `5700 + n`
- UCX TCP port range: 100 ports starting at `20000 + 100 × (n - 1)`

### SSH target

| Variable | Fleet field |
| --- | --- |
| `NARWHAL_SSH_KNOWN_HOSTS` | `spec.ssh.knownHosts` |
| `NARWHAL_SSH_JUMP` | `spec.ssh.jump` |
| `NARWHAL_SSH_HOST_NAMES` | `spec.ssh.hosts[].name` |
| `NARWHAL_NODE_<n>_SSH` | `spec.ssh.hosts[].destination` for the host in `spec.engines.nodes[<n-1>].node` |
| `NARWHAL_ROUTER_SSH`, `NARWHAL_ROUTER_URL` | `spec.ssh.router.host`, `spec.ssh.router.url` |
| `NARWHAL_STANDBY_ROUTER_SSH`, `NARWHAL_STANDBY_ROUTER_URL` | `spec.ssh.standby.host`, `spec.ssh.standby.url` |
| `NARWHAL_LOAD_BALANCER_SSH`, `NARWHAL_LOAD_BALANCER_URL` | `spec.ssh.loadBalancer.host`, `spec.ssh.loadBalancer.url` |
| `NARWHAL_LOAD_BALANCER_TLS_URL`, `NARWHAL_LOAD_BALANCER_TLS_BIND`, `NARWHAL_LOAD_BALANCER_TLS_CERTIFICATE` | `spec.ssh.loadBalancer.tls.url`, `spec.ssh.loadBalancer.tls.bind`, `spec.ssh.loadBalancer.tls.certificate` |
| `NARWHAL_WITNESS_SSH` | `spec.ssh.lease.witnessHost` |
| `NARWHAL_WITNESS_URL` | Address of `spec.ssh.lease.witnessHost` on port 8470 |
| `NARWHAL_NODE_<n>_SSH_PASSWORD`, `NARWHAL_ROUTER_SSH_PASSWORD`, `NARWHAL_STANDBY_ROUTER_SSH_PASSWORD`, `NARWHAL_LOAD_BALANCER_SSH_PASSWORD`, `NARWHAL_WITNESS_SSH_PASSWORD` | `sshPasswords.<host>` in the secrets file |
| `NARWHAL_ATTESTATION_KEY` | `attestationKey` in the secrets file |
| `NARWHAL_MODEL_DIR`, `NARWHAL_NODE_<n>_MODEL_DIR` | `spec.ssh.modelDir`, `spec.ssh.engines[engine=<n>].modelDir` |
| `NARWHAL_NODE_<n>_MODEL_PATH` | `spec.engines.model.file`, under `spec.ssh.engines[engine=<n>].modelDir` when it differs from `spec.ssh.modelDir` |
| `NARWHAL_MODEL_SOURCE_TOKEN_ENV`, `FLEET_MODEL_TOKEN` | `modelToken` in the secrets file (`NARWHAL_MODEL_SOURCE_TOKEN_ENV` is set to `FLEET_MODEL_TOKEN`, and `FLEET_MODEL_TOKEN` holds the token) |
| `NARWHAL_RUN_DIR`, `NARWHAL_NODE_<n>_RUN_DIR` | `spec.ssh.runDir`, `spec.ssh.engines[engine=<n>].runDir` |
| `NARWHAL_NODE_<n>_IP` | `spec.ssh.engines[engine=<n>].address` |
| `NARWHAL_NODE_<n>_URL` | `spec.ssh.engines[engine=<n>].url` |
| `NARWHAL_NODE_<n>_ATTESTATION_URL` | `spec.ssh.engines[engine=<n>].attestationUrl` |
| `NARWHAL_MODEL_SOURCE_CACHE` | `spec.ssh.modelCache` |
| `NARWHAL_HAPROXY_IMAGE` | `spec.images.haproxy` |
| `NARWHAL_RELEASE_VERSION` | `spec.release.version` |
| `NARWHAL_RELEASE_MANIFEST_SHA256` | `spec.release.manifestSha256` |
| `NARWHAL_FLEET_NAME` | `spec.ssh.monitoring.fleetName` |
| `NARWHAL_ALERTMANAGER_URL` | `spec.ssh.monitoring.alertmanagerUrl` |
| `NARWHAL_GRAFANA_BIND_ADDRESS` | `spec.ssh.monitoring.grafanaBindAddress` |
| `NARWHAL_PROMETHEUS_LISTEN_ADDRESS` | `spec.ssh.monitoring.prometheusListenAddress` |
| `NARWHAL_TARGETS_URL` | `spec.ssh.monitoring.targetsUrl` |
| `NARWHAL_GPU_EXPORTER_PORT` | `spec.ssh.monitoring.gpuExporterPort` |
| `NARWHAL_HOSTS` | `hosts.local.json` in the `--config` directory |
| `NARWHAL_FLEET` | `fleet.json` in the `--config` directory |
| `NARWHAL_LAUNCH_CONFIG` | `engine-launch.local.json` in the `--config` directory |

### Kubernetes target

| Variable | Fleet field |
| --- | --- |
| `NARWHAL_KUBERNETES_NAMESPACE` | `metadata.namespace` |
| `NARWHAL_KUBERNETES_FLEET_UID` | `metadata.uid` |
| `NARWHAL_KUBERNETES_STATE_CLAIM` | No fleet field (uses workstation `NARWHAL_KUBERNETES_STATE_CLAIM`, or `narwhal-state`) |
| `NARWHAL_NODE_<n>_KUBERNETES_NODE` | `spec.engines.nodes[<n-1>].node` |
| `NARWHAL_KUBERNETES_NODE_COUNT` | `spec.engines.nodeCount` |
| `NARWHAL_KUBERNETES_NODE_SELECTOR` | `spec.engines.nodeSelector` |
| `NARWHAL_KUBERNETES_TOLERATIONS` | `spec.engines.tolerations` |
| `NARWHAL_KUBERNETES_MODEL_VOLUME` | `spec.engines.modelVolume` |
| `NARWHAL_KUBERNETES_GPU_RESOURCE` | `spec.engines.resources.gpu` |
| `NARWHAL_KUBERNETES_RDMA_RESOURCE` | `spec.engines.resources.rdma` |
| `NARWHAL_KUBERNETES_RUNTIME_CLASS` | `spec.engines.resources.runtimeClassName` |
| `NARWHAL_KUBERNETES_API_KEY_SECRET` | `spec.engines.apiKeySecret` |
| `NARWHAL_KUBERNETES_CONTROL_TOKEN_SECRET` | `spec.controlTokenSecret` |
| `NARWHAL_KUBERNETES_MODEL_TOKEN_SECRET` | `spec.engines.model.fetch.tokenSecret` |
| `NARWHAL_KUBERNETES_HAPROXY_IMAGE` | `spec.images.haproxy` |
| `NARWHAL_KUBERNETES_FABRIC_IMAGE` | `spec.images.host` |
| `NARWHAL_KUBERNETES_ROUTERS` | `spec.routers` |
| `NARWHAL_KUBERNETES_HAPROXY` | `spec.haproxy` |

On Kubernetes, `NARWHAL_NODE_<n>_URL` and `NARWHAL_NODE_<n>_ATTESTATION_URL` target engine `<n>`'s Service host on its engine and attestation ports.

<a id="variables-that-narwhal-sets-in-its-own-processes"></a>

## Internal process variables

Narwhal sets these variables inside the containers, pods, and engine processes it starts. Do not set them directly.

| Variable | Set in | Meaning |
| --- | --- | --- |
| `NARWHAL_POD_IP` | Engine, sidecar, and router pods | Pod IP address from `status.podIP`. |
| `NARWHAL_POD_NAME` | Sidecar, router, and controller pods | Pod name from `metadata.name`. |
| `NARWHAL_POD_UID`, `NARWHAL_NODE_NAME` | Engine and sidecar pods | Pod UID and node name from `metadata.uid` and `spec.nodeName`. |
| `NARWHAL_ROUTERS_DOMAIN` | Router pods | DNS domain used by a router to resolve its peer. |
| `NARWHAL_ROLE` | Engine pod containers | Engine role from `metadata.name`. The container launcher verifies its launch file against the SHA-256 pinned for this role. |
| `NARWHAL_EXPORT_ATTEMPTS`, `NARWHAL_EXPORT_AFTER`, `NARWHAL_EXPORT_CAPPED`, `NARWHAL_EXPORT_BYTES` | Job exporting run files from the state volume | Export attempt count, resume cursor, cap flag (`1`), and export log byte budget. |
| `NARWHAL_ENGINE_KEY` | Sidecar pods | Engine API key loaded from `spec.engines.apiKeySecret` before the sidecar starts. |
| `NARWHAL_MODEL_TOKEN` | Job staging the checkpoint in the model volume | Checkpoint source access token loaded from its Secret. |
| `NARWHAL_GATE_KEEP` | Gate Jobs | Directory where the gate retains returned files. |
| `NARWHAL_HOST_DEV` | Host container on an SSH host | Host `/dev` device number. |
| `NARWHAL_CAPTURE_CACHE`, `NARWHAL_CACHE_PLAN`, `NARWHAL_CACHE_OUTPUT` | vLLM and TensorRT-LLM engine processes | Enable flag (`1`), plan path, and output path for the cache capture hook. |
| `NARWHAL_SGLANG_BOOTSTRAP_HOST`, `NARWHAL_SGLANG_BOOTSTRAP_PORT`, `NARWHAL_SGLANG_API_KEY` | SGLang engine processes | Disaggregation bootstrap address and API key read by the SGLang launcher. |
| `NARWHAL_TRTLLM_TRANSFER_HOST`, `NARWHAL_TRTLLM_TRANSFER_PORT`, `NARWHAL_TRTLLM_API_KEY` | TensorRT-LLM engine processes | KV transfer address and API key read by the TensorRT-LLM launcher. |

## Other variables

| Variable | Read by | Meaning |
| --- | --- | --- |
| `KUBERNETES_SERVICE_HOST`, `KUBERNETES_SERVICE_PORT` | Narwhal processes in a pod | Kubernetes API server address and port. |
| `LD_LIBRARY_PATH` | `narwhal deploy --target local` with a llama.cpp template | Dynamic library search path. Narwhal prepends the `llama-server` binary directory. |
| `PATH`, `HOME`, `TERM`, `SSH_AUTH_SOCK`, `XDG_RUNTIME_DIR` | `narwhal deploy` on SSH hosts | Workstation shell variables forwarded to the SSH client. |
| Any variable whose name contains `KEY`, `TOKEN`, `PASSWORD`, `PASSWD`, `SECRET`, `CREDENTIAL`, or `AUTHORIZATION` (case-insensitive) | `narwhal diagnostics collect` and commands run with `--format json` | Values redacted from diagnostic bundles and JSON command results. |
