---
description: Verify each engine's running process, launch settings, signed nonce, and fleet contract through its attestation sidecar.
type: concept
---

# Engine attestation

Through attestation, the router verifies that each engine matches the fleet's build, model, and KV transfer settings and runs the admitted process. For sidecar endpoints, see [Attestation sidecar routes](../reference/http-api/sidecar.md). For document fields, see [Attestation and fabric evidence](../reference/files/evidence.md).

## Attestation components

| Component | Role |
| --- | --- |
| Attestation document | `engine-attestation.json`, written once per engine launch with contract fields, source digests, and the launch record. |
| Attestation sidecar | One `narwhal-attest` process per engine that serves the attestation document and live process identity with HMAC signatures. |
| Attestation key | Shared secret that sidecars use to sign replies and routers use to verify them. See [Signed attestations](#signed-attestations). |
| Engine contract | The `engine_contract` section of the router fleet file listing required contract fields. See [Router fleet file](../reference/configuration/router-fleet-file.md). |

When you omit `engine_contract` from the fleet file, the router skips attestation and trusts every configured engine. Whole-wave restarts (`whole_wave`) and lifecycle drains require a complete `engine_contract`.

## Process generation

An engine's version and process start time together identify one running process generation at a URL. Suppose engine `n1` restarts with the same URL, image, model, arguments, engine ID, contract, and launch digest. Its new start time marks a new generation. The router ejects `n1` (`"reason": "process_identity"`) and requires fresh attestation before readmission.

vLLM reports its process start time over HTTP. SGLang, TensorRT-LLM, and llama.cpp do not, so `narwhal-attest` reads the start time locally and serves it at `/v1/process`. For those backends, `narwhal-attest` exits at startup unless you pass one of three flags:

- `--engine-container` reads the Docker container's `StartedAt` timestamp.
- `--engine-pid` adds host boot time to the process start ticks. The sidecar records host boot time once per boot so system clock adjustments do not shift the timestamp.
- `--engine-pod-container` reads the first process in the engine container of a Kubernetes pod through the pod's shared process namespace.

See [`narwhal-attest`](../reference/cli/narwhal-attest.md) for all flags.

## The attestation document

`python -m narwhal.deployment.attestation_contract.cli capture` writes `engine-attestation.json` for a running engine and refuses to overwrite an existing file. `capture` derives the contract from the launch plan, runtime check, startup log, model dimensions, and backend captures. Each populated contract field gets a `sources` entry with its source file path and SHA-256 digest.

The `launch` section records launch arguments (excluding per-launch variables), container image ID, pinned packages, model configuration and file digests, and the launcher code digest. See [Module commands](../reference/cli/modules.md) for command flags and [Running a router with existing engines](../deploy/manual.md) for manual steps.

### Sequence limit

The router and `narwhal-check` read each engine's sequence limit from its attested launch arguments: `--max-num-seqs` for vLLM, `--max-running-requests` for SGLang, `--max_batch_size` for TensorRT-LLM, and `--parallel` for llama.cpp. For SGLang and TensorRT-LLM, `narwhal-profile --limits` caps its sweep at that same limit.

SGLang may lower its active request limit below `--max-running-requests` to fit its KV cache into free GPU memory, potentially picking a different value on each restart:

- When `runtime.max_sequences` (`NARWHAL_MAX_SEQUENCES` in `spec.engines.launch`) is unset, `capture` reads every `max_running_requests` line in SGLang's startup log, stores the lowest value in `launch`, and fails if SGLang logs none. The router, `narwhal-check`, and `narwhal-profile --limits` use the lower of `--max-running-requests` and the logged limit. If a restart logs a different limit, the router ejects the engine until `narwhal deploy run` profiles it again.
- When you set `NARWHAL_MAX_SEQUENCES` and SGLang logs a lower limit, `capture` fails. Lower `NARWHAL_MAX_SEQUENCES` to match the lowest logged `max_running_requests` value, or free GPU memory for the KV cache.

## The sidecar

On startup, `narwhal-attest` loads `engine-attestation.json` and reads the live engine's identity. If the live version differs from `engine_version` in the file, the sidecar exits. Otherwise, it binds to that version and process start time for its lifetime.

Every request to `/v1/attestation`, `/health`, `/v1/hca`, or the residency routes re-reads the live engine identity. If the version or process start time differs from the bound identity, the sidecar returns HTTP 503 with `engine process changed; restart the attestation sidecar`. One sidecar attests one engine process, so a restarted engine requires a fresh `capture` run and a new sidecar.

`/v1/attestation` returns the contract, `sources`, live identity under `engine`, `launch` record, and two digests:

```text
launch_digest      = SHA-256 of the canonical JSON of {contract, launch}
attestation_digest = SHA-256 of the canonical JSON of the reply without attestation_digest
```

`launch_digest` stays constant across restarts with the same contract and launch record. `attestation_digest` includes the process start time, so it changes on every restart. Neither digest covers `signature`.

In Kubernetes engine pods, the sidecar requires `shareProcessNamespace: true`, reads its pod from the Kubernetes API, and verifies the pod UID and engine image digest. It runs `capture` once `/health` responds and exits when the engine process stops.

## Signed attestations

The sidecar signs every `/v1/attestation` reply with the fleet's attestation key under `signature`:

| Field | Meaning |
| --- | --- |
| `nonce` | The request's `nonce` query parameter, or `null` if omitted. |
| `attestation_url` | The sidecar's own URL from `--attestation-url`. |
| `engine_url` | The engine's URL from `--engine-url` or `--engine-base`, without a trailing slash. |
| `hmac_sha256` | Hex HMAC-SHA256 under the attestation key of canonical JSON (sorted keys, no spaces after separators) holding `purpose: "narwhal.attestation"`, `attestation_digest`, and the signature's `nonce`, `attestation_url`, and `engine_url`. |

On each read, the router sends a fresh 32-byte random `nonce` and verifies `hmac_sha256`, `nonce`, and `attestation_url`. The router accepts signed URLs either verbatim from the fleet file or normalized (lowercase scheme, empty query string and fragment stripped). Managed sidecars sign the normalized form.

The attestation key must contain at least 32 random bytes as 64 hex digits or 43 base64url characters. With `engine_contract` configured, the router loads `engine.attestation_key_path` and refuses to start without a valid file. SSH deployments write `runs/deployment/attestation.key`, Kubernetes mounts Secret `narwhal-attestation-key` at `/narwhal-attestation`, and local runs write `attestation-key` in the run directory. Manual deployments share a key file across routers and sidecars (see [Running a router with existing engines](../deploy/manual.md)). Engine containers never mount this key. See [Attestation key](security.md#attestation-key) for key distribution, `routerToken` derivation, and rotation.

Any reader whose fleet file points to an existing key file verifies the signature, including routers and `narwhal-check` or `narwhal-profile` on hosts carrying the key. `finalize-fleet`, and `narwhal-check` or `narwhal-profile` on hosts without the key file, omit `nonce` and verify only the contract and digests.

## Verification by the router

The router rejects a `/v1/attestation` reply if any check fails:

- `signature` is missing, or `signature.hmac_sha256` fails verification against `engine.attestation_key_path`.
- `signature.nonce`, `signature.attestation_url`, or `signature.engine_url` does not match the sent nonce or configured URLs.
- A required field is missing, an unknown field appears, or only one of `launch` and `launch_digest` is present.
- `launch_digest` or `attestation_digest` does not match the reply payload.
- Any contract field differs from `engine_contract`.
- `engine.version` or `engine.process_start_time_seconds` differs from the live engine.

When an SGLang or llama.cpp engine requires an API key, the router first verifies the sidecar's signed process start time against the attested version. If the router already trusts a start time for that engine, the sidecar must report the same value. Only after that passes does the router send the API key to read the live version from the engine. See [Security model](security.md#process-check).

The router attests active engines at four points:

- At startup, when holding fleet control.
- During standby takeover (see [Router lease and failover](router-failover.md)).
- On every liveness sweep for engines answering `/health` (see [Liveness sweep](engine-health.md#liveness-sweep) for `recovery.liveness_every: 0`).
- Before readmission (see [Engine lifecycle and membership](engine-lifecycle.md)).

When an attestation read fails, the router acts according to the error (see [Engine health](engine-health.md) for other ejection causes):

- On a verification error, unreachable sidecar, or changed process start time, the router ejects the engine (`"reason": "process_identity"`). It also logs `process_excluded` with the previous and observed timestamps. Under `whole_wave`, this blocks the fleet for a wave restart.
- On a refused engine connection, the router keeps the engine out of placement until it re-attests.
- On file-descriptor or memory exhaustion on the router, the router skips ejection and retries on the next pass.

After attestation passes, the router compares the reply's binding digest (`launch_digest`, or `attestation_digest` when `launch` is absent) against the engine profile's generation digest. If the profile is missing, nominal, or built from a different digest, the router ejects the engine with `process_identity`. On a match, the router trusts that process start time for the engine key and saves the launch record, sequence limit, and KV lease. See [Profiles and cost models](profiles.md).

## The engine contract

`finalize-fleet` reads every sidecar in the router fleet file and verifies each reply against its live engine. If two sidecars report different contracts or model digests, `finalize-fleet` fails and names the mismatching fields or first differing digest.

When all engines match and `engine_contract` is absent, `finalize-fleet` backs up the fleet file alongside the original and writes `engine_contract`. If `engine_contract` already exists, `finalize-fleet` verifies the sidecars against it without changing the file. See [Module commands](../reference/cli/modules.md).

Each backend attests a subset of contract fields. See [Router fleet file](../reference/configuration/router-fleet-file.md) for how the router enforces them.
