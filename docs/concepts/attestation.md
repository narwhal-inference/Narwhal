---
description: Verify each engine's running process, launch settings, signed nonce, and fleet contract through its attestation sidecar.
type: concept
---

# Engine attestation

Engine attestation lets the router confirm that each engine matches the fleet's build, model, and KV transfer configuration and hasn't restarted since admission. For sidecar endpoints, see [Attestation sidecar routes](../reference/http-api/sidecar.md). For document fields, see [Attestation and fabric evidence](../reference/files/evidence.md).

## Attestation components

Attestation uses four components:

- **Attestation document**: A JSON file (`engine-attestation.json`) generated for each engine launch. It records contract fields, each field's source, and the launch record.
- **Attestation sidecar**: One `narwhal-attest` process per engine. It serves the attestation document and live process identity, signing every reply.
- **Attestation key**: A shared fleet secret that sidecars use to sign attestations and routers use to verify them. See [Signed attestations](#signed-attestations).
- **Engine contract**: The `engine_contract` section of the router fleet file, listing the fields every engine must attest. See [Router fleet file](../reference/configuration/router-fleet-file.md).

When `engine_contract` is omitted from the fleet file, the router skips attestation and trusts every configured engine. Both `whole_wave` restarts and lifecycle drains require a complete contract.

## Process generation

Engine version and process start time together identify a running engine process. Each new process served at the same URL creates a new generation.

Suppose engine `n1` stops and restarts with the same URL, image, model, launch arguments, engine ID, contract, and launch digest. Its new process start time tells the router it's a different process, so the router ejects `n1` with reason `process_identity` and requires fresh attestation before readmission.

vLLM reports its process start time over HTTP. SGLang, TensorRT-LLM, and llama.cpp don't, so their sidecar reads the start time on the host and serves it at `/v1/process`. For those backends, `narwhal-attest` refuses to start unless you pass one of these options:

- **`--engine-container`**: Reads the Docker container's `StartedAt` timestamp.
- **`--engine-pid`**: Adds host boot time to the process start ticks. The sidecar records host boot time once per boot, keeping the computed start time stable across system clock adjustments.
- **`--engine-pod-container`**: Reads the first process in the engine container of a Kubernetes pod via the pod's shared process namespace.

See [`narwhal-attest`](../reference/cli/narwhal-attest.md) for all flags.

## The attestation document

`python -m narwhal.deployment.attestation_contract.cli capture` writes `engine-attestation.json` for a running engine. It derives the contract from the launch plan, runtime check, and attempt captures (startup log, model dimensions, and backend captures). Each populated contract field gets a `sources` entry containing its source file path and SHA-256 digest.

The `launch` section captures how the engine started: launch arguments (excluding per-launch variables), image ID, pinned packages, model configuration and file digests, and launcher code digest.

`capture` writes one attestation per engine launch and refuses to overwrite an existing one. See [Module commands](../reference/cli/modules.md) for command details and [Running a router with existing engines](../deploy/manual.md) for manual steps.

### Sequence limit

The router and `narwhal-check` read each engine's sequence limit from its attested launch arguments: `--max-num-seqs` for vLLM, `--max-running-requests` for SGLang, `--max_batch_size` for TensorRT-LLM, and `--parallel` for llama.cpp. For SGLang and TensorRT-LLM, `narwhal-profile --limits` caps its sweep at the same limit.

SGLang may lower its running request limit below `--max-running-requests` to fit its KV cache into free GPU memory, potentially picking a different limit on each launch.

- When `runtime.max_sequences` (the `NARWHAL_MAX_SEQUENCES` entry in `spec.engines.launch`) is unset, `capture` reads every `max_running_requests` line in SGLang's startup log and stores the lowest in `launch`. If SGLang logs none, `capture` fails. The router, `narwhal-check`, and `narwhal-profile --limits` use the lower of `--max-running-requests` and the logged limit. If the logged limit changes, the router ejects the engine until `narwhal deploy run` profiles it again.
- When you set `NARWHAL_MAX_SEQUENCES` and SGLang logs a lower limit, `capture` fails. Lower `NARWHAL_MAX_SEQUENCES` to match the lowest logged `max_running_requests` value, or free more GPU memory for the KV cache.

## The sidecar

On startup, the sidecar loads the attestation document and reads the engine's identity. If the live engine version differs from `engine_version` in the document, the sidecar exits. Otherwise, it binds to that process identity for its lifetime.

Every request to `/v1/attestation` re-reads the engine's identity. If either version or process start time differs from the bound identity, the sidecar returns HTTP 503 with `engine process changed; restart the attestation sidecar`. `/health`, `/v1/hca`, and residency routes perform the same check. One sidecar attests one engine process, so a restarted engine requires a fresh capture and a new sidecar.

Responses from `/v1/attestation` include the contract, sources, live identity under `engine`, launch record, and two digests:

```text
launch_digest      = SHA-256 of the canonical JSON of {contract, launch}
attestation_digest = SHA-256 of the canonical JSON of the reply without attestation_digest
```

The launch digest stays identical across restarts that keep the same contract and launch record. The attestation digest covers the process start time, so it changes with every process. Neither digest covers `signature`.

In Kubernetes engine pods, the sidecar runs alongside the engine container. It reads its pod from the Kubernetes API, verifies the pod UID and engine container image digest, and requires `shareProcessNamespace: true`. It captures the attestation once `/health` responds, and exits when the engine process ends.

## Signed attestations

The sidecar signs every `/v1/attestation` reply with the fleet's attestation key and stores the signature under `signature`:

| Field | Meaning |
| --- | --- |
| `nonce` | The request's `nonce` query parameter, or `null` if omitted. |
| `attestation_url` | The sidecar's own URL from `--attestation-url`. |
| `engine_url` | The engine's URL from `--engine-url` or `--engine-base`, without a trailing slash. |
| `hmac_sha256` | Hex HMAC-SHA256 under the attestation key of canonical JSON holding `purpose: "narwhal.attestation"`, `attestation_digest`, and the signature's `nonce`, `attestation_url`, and `engine_url`. Keys are sorted with no spaces after separators. |

The router sends a fresh 32-byte random nonce on each read. It verifies the HMAC with its copy of the key, matching its sent nonce and the engine's configured `attestation_url`. It accepts each signed URL either verbatim from the fleet file or normalized (lowercase scheme, empty query string and fragment stripped). Deployment-managed sidecars sign the normalized form.

The router loads the key from `engine.attestation_key_path` (at least 32 random bytes as 64 hex digits or 43 base64url characters). With `engine_contract` set, the router refuses to start without a valid key. Each target supplies it differently:

- **SSH**: `narwhal deploy` reads `attestationKey` from the secrets file (or derives it from `routerToken` via HMAC-SHA256 if unset) and copies it to `runs/deployment/attestation.key` on every engine and router host.
- **Kubernetes**: The controller creates the fleet-owned Secret `narwhal-attestation-key`. Routers and sidecars mount it at `/narwhal-attestation`, while engine containers do not.
- **Local**: `narwhal deploy --target local` writes `attestation-key` inside the run directory.
- **Manual deployment**: Create a key file shared by routers and sidecars, as described in [Running a router with existing engines](../deploy/manual.md).

The attestation key is separate from the engine key, and engine containers never mount it. See [Attestation key](security.md#attestation-key) for rotation steps.

Readers verify the signature whenever their fleet file points to an existing key file. That covers routers, plus `narwhal-check` and `narwhal-profile` on hosts carrying the key. `finalize-fleet`, and those two tools on hosts without the key, read attestations without a nonce and check only contract and digests.

## Verification by the router

The router validates each reply against its attestation key, `engine_contract`, and the live engine's reported identity. Verification fails if any of these happen:

- `signature` is missing.
- `signature.nonce` doesn't match the read's nonce, `signature.attestation_url` doesn't match the engine's `attestation_url`, or `signature.engine_url` doesn't match its `url`.
- `signature.hmac_sha256` fails verification, or the router can't load a valid key from `engine.attestation_key_path`.
- A required field is missing or an unknown field appears.
- Only one of `launch` and `launch_digest` is present.
- `launch_digest` doesn't match the contract and launch record.
- `attestation_digest` doesn't match the reply.
- Any contract field differs from `engine_contract`.
- `engine.version` differs from the live engine's version.
- `engine.process_start_time_seconds` differs from the live process start time.

For SGLang or llama.cpp engines requiring an API key, the router first fetches the process start time from the sidecar and verifies the signed reply using the attested version. Only after that check passes does it send the API key and fetch the live version from the engine. If the router already trusts a process start time for that engine, the sidecar must report the same one. See [Security model](security.md).

The router attests active engines at four points:

- On startup, when holding fleet control.
- During standby takeover. See [Router lease and failover](router-failover.md).
- On every liveness sweep for engines answering `/health`. For `recovery.liveness_every: 0`, see [Liveness sweep](engine-health.md#liveness-sweep).
- Before readmission. See [Engine lifecycle and membership](engine-lifecycle.md).

If attestation fails, the sidecar is unreachable, or the process start time changed, the router ejects the engine with reason `process_identity` and logs a `process_excluded` event with previous and observed start times. Under `whole_wave` restarts, that ejection triggers a restart wave. When an engine refuses a connection, the router keeps it out of placement until it re-attests. If reading the attestation fails because the router ran out of file descriptors or memory, the router skips ejection and retries on the next pass. See [Engine health](engine-health.md) for other ejection causes.

When an active engine passes attestation, the router compares the reply's binding digest with the engine profile's generation digest. It ejects the engine with `process_identity` if the digests differ, the profile is missing, or the profile is nominal. On a match, the router marks that process start time trusted for the engine key and saves the launch record (including sequence limit and KV lease). The binding digest is `launch_digest`, or `attestation_digest` when no launch record is present. See [Profiles and cost models](profiles.md).

## The engine contract

`finalize-fleet` reads every engine's sidecar in the router fleet file and verifies each reply against its live engine. If two sidecars report different contracts or model digests, it fails and names the mismatching fields or first differing digest. Otherwise, it backs up the fleet file beside the original and writes the shared contract as `engine_contract`. If `engine_contract` already exists, `finalize-fleet` verifies it against the sidecars without modifying the file. See [Module commands](../reference/cli/modules.md).

Each backend attests a subset of contract fields. See [Router fleet file](../reference/configuration/router-fleet-file.md) for how the router enforces them.
