---
description: Schemas for engine attestation, directed KV evidence, cache-groups.json, fabric budgets, edge records, and KV transfer measurements.
type: reference
---

# Attestation and fabric evidence

Deployment stages record engine identity, KV cache geometry, and network qualification results in JSON evidence files:

| Question | File | Section |
| --- | --- | --- |
| Which engine version, image, model, and launch settings ran? | `engine-attestation.json` | [Attestation document](#attestation-document) |
| Which directed KV transfers succeeded during preflight? | `preflight-evidence.json` | [Directed KV evidence](#directed-kv-evidence) |
| How many bytes does one KV handoff transfer? | `cache-layout.json`, or `transfer/transfer.json` on backends with measured handoffs | [Cache layout](#cache-layout), [KV transfer measurement](#kv-transfer-measurement) |
| Which engines share cache geometry and a single fabric budget? | `cache-groups.json` | [`cache-groups.json`](#cache-groupsjson) |
| What bitrate does a cache group require, and did each host link reach it? | `budget/budget.json`, `edge-results.json` | [Fabric budget](#fabric-budget), [Fabric edge records](#fabric-edge-records) |

For file locations inside a run, see [Run directory](run-directory.md). For architecture details, see [Engine attestation](../../concepts/attestation.md) and [Fabric qualification](../../concepts/fabric-qualification.md).

Only `engine-attestation.json` uses a registered contract. The other files carry their own `schema` and `schema_version` fields, which their consumers validate directly.

## Attestation document

| | |
| --- | --- |
| Schema | `narwhal.attestation`, version 2 (`narwhal-attest` also loads version 1) |
| File | `engine-attestation.json` |
| Written by | The `attest-capture` stage via `python -m narwhal.deployment.attestation_contract.cli capture` on the engine host |
| Read by | `narwhal-attest`, which serves it over HTTP (see [Attestation sidecar routes](../http-api/sidecar.md)) |

`capture` builds the document from the engine's launch plan (`launch.json`), runtime check (`checked.json`), and files inspected from the running engine. It writes and validates the document in a new attempt directory under the engine's launch directory before publishing the attempt.

| Field | Type | Meaning |
| --- | --- | --- |
| `schema`, `schema_version` | string, integer | Document contract name and version. |
| `contract` | object | Engine contract fields that every engine in the fleet must match. |
| `sources` | object | Map from each populated `contract` key to `<absolute path> sha256:<digest>`. |
| `launch` | object | Optional engine launch record. |

Narwhal rejects unexpected top-level or `contract` fields, `sources` keys without a matching `contract` field, and populated `contract` fields missing from `sources`.

The sidecar's HTTP response uses the same schema and adds the running engine's live identity, digests, and the `signature` required by routers. See [Signed attestations](../../concepts/attestation.md#signed-attestations).

### Engine contract

These fields also appear under `engine_contract` in the [router fleet file](../configuration/router-fleet-file.md). Routers compare each sidecar's served contract against the fleet file.

| Field | Type | Meaning |
| --- | --- | --- |
| `engine_version` | string | Engine version reported over HTTP. Required. |
| `image_digest` | string | `sha256:` digest of the engine container image (empty for native engines). |
| `transfer_version` | string | Pinned KV transfer package version inside the image. |
| `connector_version` | integer | KV connector protocol version. |
| `model_architecture` | string | Model architecture name. |
| `model_dtype` | string | Model weight data type. |
| `kv_heads` | integer | KV attention head count. |
| `head_size` | integer | Attention head dimension. |
| `hidden_layers` | integer | Hidden layer count. |
| `attention_backend` | string | Engine attention backend. |
| `kv_cache_dtype` | string | KV cache data type. |
| `cross_layers_blocks` | boolean or null | True when KV cache blocks span layers. |
| `hybrid_kv_cache_manager` | boolean or null | True when the engine enables the hybrid KV cache manager. |
| `connector` | string | KV connector name. Required. |
| `kv_role` | string | KV role passed at engine startup. |
| `transfer_mode` | string | Transfer mode resolved by the connector. |
| `speculative_config` | string | Speculative decoding configuration. |
| `speculative_cache_compatible` | boolean or null | True when the active speculative configuration publishes complete KV cache events for every required cache group. |
| `enforce_handshake_compat` | boolean or null | True when the engine enforces the handshake compatibility hash (`false` is rejected). |

Integer fields are nonnegative, and `0`, `""`, and `null` all indicate an unset field. Each backend populates a subset of fields. See [Engine backends](../backends.md).

Other evidence files record `contract_fingerprint` as the first 16 hex digits of the contract's canonical JSON SHA-256 digest.

### Launch record

| Field | Type | Meaning |
| --- | --- | --- |
| `args` | list of strings | Launch arguments, excluding flags whose values vary across launches. |
| `image_id` | string | Engine container image ID. |
| `expected_packages` | object | Pinned package versions from the launch plan. |
| `model_config_sha256` | string | SHA-256 digest of the model configuration file. |
| `model_sha256` | string | SHA-256 digest of the single-file checkpoint, when present. |
| `model_tree_sha256` | string | SHA-256 digest of the checkpoint directory tree. |
| `model_revision` | string | Checkpoint revision. |
| `launch_sha256` | string | SHA-256 digest of the engine's launch settings. |
| `launcher_code_sha256` | string | SHA-256 digest of the launcher code. |
| `config_files` | object | Backend configuration files from the launch plan, when present. |
| `cache_capture_code_sha256` | string | SHA-256 digest of the cache capture code on backends that capture cache geometry. |

Backends may add backend-specific fields to `launch`.

## Directed KV evidence

| | |
| --- | --- |
| Schema | `narwhal.directed-kv-evidence`, version 1 |
| Written by | `narwhal-check --evidence-out PATH` after a full-mesh preflight (the `preflight` stage writes `preflight-evidence.json`) |
| Read by | `narwhal-check --verify-evidence PATH` |

See [Running preflight and calibration](../../measure/preflight.md).

| Field | Type | Meaning |
| --- | --- | --- |
| `captured_at_unix` | float | Unix timestamp when the file was written. |
| `fleet_sha256` | string | SHA-256 digest of the fleet file. |
| `profile_sha256` | string | SHA-256 digest of the profile store. |
| `model` | string | Served model name. |
| `contract_fingerprint` | string | Engine contract fingerprint. |
| `expected_pairs` | list | Eligible directed pairs, each as `[producer, consumer]`. |
| `repeats` | integer | Transfers executed per pair (at least 1). |
| `pairs` | list | One record per transfer attempt. |
| `failed`, `skipped` | list of strings | Preflight gates that failed or were skipped. |
| `hca_unchecked` | list of strings | Engines with a same-host peer whose host channel adapter (HCA) does not expose counter files for same-host KV traffic verification. |
| `status` | string | `passed` when both `failed` and `skipped` are empty, `failed` otherwise. |

Each `pairs` entry contains:

| Field | Type | Meaning |
| --- | --- | --- |
| `producer`, `consumer` | string | Producer and consumer engine IDs. |
| `producer_before`, `consumer_before`, `producer_after`, `consumer_after` | object | Process snapshots taken on each engine before and after the transfer. |
| `status` | string | `passed` or `failed`. |
| `connector` | string | KV connector used for the handoff. |
| `transfer_metric` | string | Engine metric series counting completed transfers. |
| `descriptor_sha256` | string | SHA-256 digest of the handoff descriptor. |
| `prefill_seconds`, `decode_seconds`, `first_token_seconds` | float | Prefill, decode, and first-token wait durations in seconds. |
| `transfer_count_delta` | float | Increase in the consumer's transfer counter (at least 1). |
| `transfer_seconds` | float | Increase in the consumer's cumulative transfer duration (above zero). |
| `output_tokens` | integer | Tokens generated by the consumer. |
| `hca_transmitted_bytes` | integer | Bytes transmitted from the producer's HCA port during a same-host transfer. |
| `failure_kind`, `error` | string | Failure category (`deadline_exceeded`, `request_deadline_exceeded`, or `transfer_failed`) and message. Failures outside the transfer itself set only `error`. |

Passing records also include diagnostic handoff parameters reported by the connector.

Each process snapshot records `iid`, `engine_version`, `process_start_time_seconds`, `attestation_digest`, `launch_digest` (when served by the sidecar), `contract_fingerprint`, `cache_layout_sources`, `connector_source`, `transfer_mode_source`, `transfer_count`, and `transfer_seconds_sum`. Two snapshots represent the same process generation when `engine_version`, `process_start_time_seconds`, and `attestation_digest` match.

`narwhal-check --verify-evidence` fails when:

- The fleet file, profile store, contract fingerprint, or eligible pairs changed.
- Any pair has fewer than `repeats` passing records.
- Any engine's current snapshot belongs to a different process generation than the saved snapshot.

## Cache layout

On backends that capture cache geometry, `narwhal-engine capture-cache` reads live cache dimensions from an engine into `cache-layout.json`, and the `cache-capture` stage copies the file into the run directory.

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | integer | `1`. |
| `sizing` | string | `runtime_padded_page_upper_bound`. |
| `image` | string | Engine image from the launch plan. |
| `expected_packages` | object | Pinned package versions from the launch plan. |
| `revision` | string | Deployment revision from the launch plan. |
| `model_config_sha256` | string | SHA-256 digest of the model configuration. |
| `launch_config_sha256` | string | SHA-256 digest of the engine's launch settings. |
| `plan_sha256` | string | SHA-256 digest of the launch plan. |
| `launcher_sha256` | string | SHA-256 digest of the launcher code. |
| `cache_capture_sha256` | string | SHA-256 digest of the cache capture hook (present when captured from a serving engine). |
| `ranks` | list | One entry per tensor-parallel rank (`rank`, `layers`, and `kv_cache_layout` when reported by the engine). |
| `ranks[].layers` | list | One entry per cache layer (`layer`, `block_tokens`, `page_bytes`, and `extra_blocks`). |

## `cache-groups.json`

| | |
| --- | --- |
| Schema | `narwhal.cache-groups`, version 1 |
| Written by | The `cache-groups` stage and `narwhal deploy cache-groups` |
| Read by | The `fabric-budget`, `fabric-edge`, and `attest-capture` stages |

Engines with identical static launch inputs and cache geometry belong to one cache group and share one fabric budget.

| Field | Type | Meaning |
| --- | --- | --- |
| `launch_config` | string | Path to the input engine launch file. |
| `launch_config_sha256` | string | SHA-256 digest of that launch file. |
| `package` | string | Directory holding the per-role files. |
| `groups` | list | Cache group entries. |
| `engines` | object | Per-engine entries keyed by engine role. |

| Field of `groups[]` | Type | Meaning |
| --- | --- | --- |
| `id` | string | First 16 hex digits of the combined static-inputs and geometry SHA-256 digest. |
| `signature` | string | Static-inputs signature. |
| `representative` | string | First engine role in the group, used as the instance name by cache-group-scoped stages. |
| `roles` | list of strings | Member engine roles. |
| `geometry` | object or null | Shared cache geometry across the group. |

| Field of `engines.<role>` | Type | Meaning |
| --- | --- | --- |
| `signature` | string | First 16 hex digits of the SHA-256 digest of `inputs`. |
| `inputs` | object | Static inputs (`image_id`, `model_config_sha256`, `accelerator`, `tensor_parallel_size`, `gpu_visibility_env`, `runtime`, and `transport`). |
| `runtime_source`, `runtime_source_sha256` | string | File path and SHA-256 digest of the engine's runtime check. |
| `launch`, `launch_sha256` | string | File path and SHA-256 digest of the role's launch file. |
| `geometry_source`, `geometry_source_sha256` | string | File path and SHA-256 digest of the cache layout or transfer record, when present. |
| `geometry` | object or null | Geometry object with `kind` set to `cache_layout` (carrying `ranks`) or `transfer_record` (carrying `series`, `prompt_tokens`, and `payload_bytes_per_handoff`). |
| `group` | string | Cache group ID for this engine. |

## KV transfer measurement

On backends whose KV handoffs are measured directly, the `transfer-measure` stage runs the backend's measurement tool on the engine host and writes three files in `transfer/`:

| File | Content |
| --- | --- |
| `before.prom`, `after.prom` | Engine Prometheus metrics sampled before and after the handoffs. |
| `transfer.json` | `narwhal.kv-transfer-measurement` record (version 1). |

| Field of `transfer.json` | Type | Meaning |
| --- | --- | --- |
| `series` | string | Measured metric series name. |
| `launch_config_sha256` | string | SHA-256 digest of the engine's launch settings. |
| `prompt_tokens` | integer | Prompt length used for the measured handoffs. |
| `payload_bytes_per_handoff` | integer | Measured payload per handoff in bytes. |
| `handoffs` | integer | Number of handoffs measured. |
| `metrics_sha256` | object | SHA-256 digests of `before.prom` and `after.prom`. |

`narwhal deploy transfer-measure` writes those three files per engine role plus a summary file `transfer-measure.json` (`narwhal.transfer-measurements`, version 1) containing `prompt_tokens` and `engines.<role>` entries (`peer`, `transfer_sha256`, and `payload_bytes_per_handoff`).

## Fabric budget

The `fabric-budget` stage writes `budget/budget.json` for each cache group alongside copies of its inputs (`model-config.json`, `engine-launch.json`, and either `cache-layout.json` or the three `transfer/` files).

| Field | Type | Meaning |
| --- | --- | --- |
| `payload_bytes_per_handoff` | integer | Payload size of one KV handoff in bytes. |
| `peak_handoffs_per_s` | float | Declared sustained handoff rate. |
| `burst_handoffs` | integer | Declared handoff burst size. |
| `transfer_budget_s` | float | Time budget in seconds to complete a burst. |
| `headroom` | float | Multiplier applied to required bandwidth (at least 1). |
| `required_gbps` | float | Required bitrate in Gbps across one directed host edge. |
| `scope` | string | `one directed host edge; all TP ranks; declared workload`. |
| `prompt_tokens` | integer | Prompt length of the declared workload. |
| `layout` | string | `runtime_padded_page_upper_bound` when computed from `cache-layout.json`, or `measured_transfer` when computed from `transfer.json`. |
| `tensor_parallel_size` | integer | Engine tensor-parallel size. |
| `model_config_sha256`, `launch_config_sha256` | string | SHA-256 digests of the model config and engine launch files. |
| `cache_group` | list of strings | Member engine roles of the cache group. |

A cache-layout budget includes `runtime_layout_sha256`, `image`, `plan_sha256`, and `kv_cache_layout` (when present). A transfer-record budget includes `measured_series`, `measured_handoffs`, `transfer_record_sha256`, and `transfer_metrics_sha256`.

`narwhal deploy` reads the declared workload from `spec.fabric` (see [Profiling, calibration and fabric](../configuration/measurement.md)) and computes `required_gbps` as:

```text
rate          = max(handoffs_per_s, burst / transfer_budget_s)
required_gbps = 8 * payload_bytes_per_handoff * rate * headroom / 1e9
```

For cache-layout budgets, `payload_bytes_per_handoff` is the sum across every rank and layer of:

```text
(ceil(prompt_tokens / block_tokens) + extra_blocks) * page_bytes
```

## Fabric edge records

The `fabric-edge` stage runs once per directed host pair (`<source host>-to-<destination host>`). It writes `edge-results.json` and one `edge/<sample>/` directory per sampled role pair (`<source role>-to-<destination role>`):

| File in `edge/<sample>/` | Content |
| --- | --- |
| `source.json`, `destination.json` | Endpoint host probe (`host`, `tool_version`, `route`, plus `gid` over remote direct memory access (RDMA)). |
| `link.json` | Link configuration and test parameters. |
| `sample.json` | `iperf3` report for a `ucx_tcp` measurement. |
| `sample.txt` | `perftest` report for a `ucx_rdma` measurement. |
| `<role>.evidence.json` | Verdict comparing a fresh measurement against `<role>`'s budget. |
| `retained/` | Sample and evidence files carried forward from a prior attempt on the same link. |
| `<role>.comparison.json` | Verdict comparing a retained sample against `<role>`'s current budget. |

The stage reuses a retained sample when `link.json` is unchanged and every prior verdict on that sample passed. Otherwise, it runs a new link measurement.

`link.json` contains:

| Field | Type | Meaning |
| --- | --- | --- |
| `source_host`, `destination_host` | string | Distinct source and destination host IDs. |
| `source_address`, `destination_address` | string | Fabric IP addresses. |
| `source_interface`, `destination_interface` | string | Fabric network interfaces. |
| `source_route`, `destination_route` | string | Each host's route to the peer, serialized as JSON text. |
| `transport` | string | `ucx_tcp` or `ucx_rdma`. |
| `tool_version` | string | Tool versions on source and destination joined by ` / `. |
| `test_parameters` | object | TCP: `port`, `parallel`, `omit_s`, and `duration_s`. RDMA: `port`, `source_device`, `source_port`, `source_gid_index`, `source_gid`, matching `destination_` fields, `roce_mode`, `message_bytes`, and `duration_s`. |

The link fingerprint (`link_sha256`) is the canonical JSON SHA-256 digest of `link.json`.

`<role>.evidence.json` uses schema `narwhal.fabric-edge-evidence` (version 2), and `<role>.comparison.json` uses `narwhal.fabric-edge-comparison` (version 2):

| Field | Type | Meaning |
| --- | --- | --- |
| `source_role` | string | Engine role whose budget is checked. |
| `link_sha256` | string | Link fingerprint. |
| `sample_sha256` | string | SHA-256 digest of the sample file. |
| `source_evidence_sha256` | string | Comparison files only: SHA-256 digest of the retained evidence file. |
| `budget_sha256` | string | SHA-256 digest of `budget.json`. |
| `measured_gbps` | float | Measured link bitrate in Gbps. |
| `required_gbps` | float | Required bitrate from `<source_role>`'s budget. |
| `passed` | boolean | True when `measured_gbps` is at least `required_gbps`. |

`edge-results.json` lists one summary object per sample:

| Field | Type | Meaning |
| --- | --- | --- |
| `edge`, `sample` | string | Directed host-pair and role-pair names. |
| `source_roles`, `destination_roles` | list of strings | Engine roles on the source and destination hosts. |
| `transport` | string | Sample transport (`ucx_tcp` or `ucx_rdma`). |
| `reused` | boolean | True when the verdict reused a retained sample. |
| `link_sha256` | string | Link fingerprint. |
| `measured_gbps` | float | Measured bitrate in Gbps. |
| `roles` | object | Map from each source role to `required_gbps` and `passed`. |

`narwhal deploy` populates the `fabric` rows of [deployment status](run-record.md#deployment-status) from `edge-results.json`.

`narwhal deploy fabric` writes the same budget and edge files under `fabric-budget/<representative>/` and `fabric-edge/<edge>/`. It also writes `fabric.json` (`narwhal.fabric-qualification`, version 1) with input digests in `inputs`, per-group `roles` and `required_gbps` in `budgets`, and sample results in `edges`. See [Qualifying the transfer fabric](../../deploy/fabric.md).
