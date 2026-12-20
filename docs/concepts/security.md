---
description: Protect a fleet with control tokens, engine keys, attestation keys, media URL validation, redaction, and cluster policies.
type: concept
---

# Security model

Authenticate clients at an ingress in front of Narwhal's serving routes. Operators and standby routers use the control token. The router sends each engine its API key. For credential settings, see [Environment variables](../reference/configuration/environment.md), [SSH target](../reference/configuration/ssh.md) and [NarwhalFleet](../reference/configuration/narwhalfleet.md).

| Credential | Presented by | Checked by | Authorizes |
| --- | --- | --- | --- |
| None | Client | External ingress (Narwhal doesn't authenticate clients) | `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, and `GET /ready`. |
| Control token | Operator tools such as `narwhal fleet`, and both routers | Router (management/inspection), witness (lease calls), standby (handoff signature) | Draining, readmitting, adding, and removing engines. Reading `/narwhal/*` and `/metrics`. Claiming, renewing, and releasing the witness lease. |
| Engine key | Router, sidecars, `narwhal-check`, and `narwhal-profile` | Each engine | Engine HTTP API calls. |
| Attestation key | Attestation sidecars (signing) | Router (verification) | Receiving the engine key and joining placement. |

Callers present either the control token or the engine key. Because every engine holds the engine key, both secrets must differ. The router refuses to start if they match. `narwhal deploy` rejects duplicates in the secrets file, and the NarwhalFleet schema rejects matching `spec.controlTokenSecret` and `spec.engines.apiKeySecret`.

Report vulnerabilities via a [GitHub security advisory](https://github.com/narwhal-inference/Narwhal/security/advisories/new).

## Client requests

Only `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, and `GET /ready` accept unauthenticated traffic. Every other route requires the control token. Place an ingress in front of the routers to:

- Terminate TLS and authenticate clients. (HAProxy on SSH hosts and a Gateway on Kubernetes terminate TLS, but neither authenticates clients. See [Serve over TLS](../deploy/ssh.md#serve-over-tls) and [Create the Gateway](../integrations/gateway.md#create-the-gateway).)
- Strip client-supplied credentials and internal request IDs, replacing them with trusted values.
- Expose only completion routes publicly while keeping `/narwhal/*`, `/metrics`, engine APIs, and attestation sidecars on private networks. Note that HAProxy's TLS listener and the chart's HTTPRoute also forward `GET /v1/models`, `GET /health`, and `GET /ready`, so block them at your ingress if they must stay private.

## Media URLs

Engines download external image, video, and audio URLs from their own network, where a client could target private services. By default, the router accepts only `data:` URLs for images and audio, and only media types tested on the backend (only images on vLLM, listed in [Media types](../reference/backends.md#media-types)). Video never accepts `data:` URLs, even when a backend supports video. Any other URL or untested media type returns HTTP 400 before the router contacts an engine.

### Allowing external hosts (vLLM only)

To let vLLM engines fetch media over HTTP or HTTPS, list the trusted hostnames in `spec.serving.mediaDomains`. Each entry matches that exact hostname on any port, without subdomains, and matches hostnames rather than resolved IP addresses, so list only hosts whose DNS records and content you trust. `narwhal deploy` passes the list to vLLM (`--allowed-media-domains`) and disables redirects (`VLLM_MEDIA_URL_ALLOW_REDIRECTS=0`). SGLang and TensorRT-LLM do not support this setting, so `narwhal deploy` rejects it for those backends.

### Inline payload checks

Some audio and video formats can reference external files that an engine's decoder would fetch over the network. For every request, the router applies these payload rules:

- **Images:** `data:` URLs up to 178,956,970 pixels pass through unchanged. Larger images return HTTP 400.
- **Audio:** `audio_url` `data:` URLs and `input_audio` parts must begin with WAV, FLAC, Ogg, or MP3 magic bytes in base64 (ignoring the declared MIME type). Because a malformed payload can still reach a fallback decoder on an engine, this check reduces container spoofing rather than guaranteeing safe decoding.
- **Video:** Only HTTP or HTTPS URLs on hosts in `spec.serving.mediaDomains` are permitted. Video `data:` URLs return HTTP 400.
- **Decoder overrides:** `media_io_kwargs` returns HTTP 400 so clients cannot pick a custom decoder on older vLLM builds.

### Network controls and manual vLLM launches

The router never inspects files that engines download directly from allowed hosts. Restrict engine egress at the network layer to required destinations (allowed media hosts, the container registry, and the model store) and treat router checks as a second layer. If you launch vLLM manually, configure `serving.media_domains` in the router fleet file, pass the same hosts to `--allowed-media-domains`, and set `VLLM_MEDIA_URL_ALLOW_REDIRECTS=0`. The router cannot verify engine flags, and requests sent directly to an engine bypass router validation.

## Control token

The control token requires at least 32 random bytes (64 hex digits or 43 base64url characters). The router reads it from `NARWHAL_ROUTER_TOKEN` and refuses to start without a valid value.

Every route outside the completion routes, `/v1/models`, `/health`, and `/ready` requires `Authorization: Bearer <token>`, compared in constant time. Missing or invalid tokens return HTTP 401 with `router_token_required`. See [Authentication](../reference/http-api/control.md#authentication) for every exempt route and reason.

In a router pair, the witness shares this same token to authenticate signed lease calls and replies ([Router lease and failover](router-failover.md)).

Each target supplies the token from its own source:

- **SSH**: `routerToken` in the secrets file.
- **Kubernetes**: `spec.controlTokenSecret` (if omitted, the controller creates a fleet-owned Secret).
- **Manually started router**: `NARWHAL_ROUTER_TOKEN` set for `narwhal-serve`, `narwhal-witness`, `narwhal fleet`, `narwhal diagnostics collect`, and `make observe`.

## Engine key

The engine key secures each engine's own HTTP API. When `engine.engine_api_key_env` is set in the router fleet file, the router reads that variable and sends it as a bearer token:

- **SSH**: `engineKey` in the secrets file (required for SGLang, optional otherwise).
- **Kubernetes**: `spec.engines.apiKeySecret` (if omitted, the controller creates a fleet-owned Secret).
- **Manually started router**: The variable named by `engine.engine_api_key_env` (optional).

### Process check

If another process binds an engine's port after the engine exits, the next request could leak the engine key to it. The router binds each key to a trusted process start time:

- **With `engine_contract`**: Trusts an engine only after attestation passes, recording the attested process start time ([Engine attestation](attestation.md)).
- **Without `engine_contract`**: Trusts all configured engines and skips process checks.

In attested fleets, the router verifies every new TCP connection carrying the engine key by checking live process start time (from the engine or sidecar) against the trusted value. If it differs or can't be read, the router closes the connection before sending data, revokes trust, and excludes the engine (failed connections do the same). Requests to untrusted engines omit the key until re-attestation succeeds.

`narwhal-check` and `narwhal-profile` behave similarly, trusting the first process start time observed per engine and aborting later connections if the process changes.

## Attestation key

Engines receive the API key and serving traffic only after attestation passes ([Signed attestations](attestation.md#signed-attestations)). Failures withhold the key and exclude the engine from placement.

Anyone holding the attestation key can sign attestations for any engine in the fleet:

- **SSH:** `attestationKey` in the secrets file distributes only to engine and router hosts. When a host loses its router or engine role, the next `roles` stage removes the key and clears stopped processes' credential directories. If omitted, Narwhal derives it from `routerToken`, letting the witness and any token holder sign (`narwhal deploy plan` prints a note).
- **Kubernetes:** The controller creates the fleet-owned Secret `narwhal-attestation-key`.
- **Rotation:** On SSH, update `attestationKey` (or `routerToken` if derived) and redeploy. On Kubernetes, delete Secret `narwhal-attestation-key` and restart routers and engine pods once the controller recreates it.

## Credentials in containers

Narwhal mounts credentials as read-only files instead of placing values in container specs, keeping secrets out of `docker inspect`, pod specs, and runtime records. Files sit in `/narwhal-credentials`, named after their environment variables. A `/bin/sh` entrypoint reads each file with `cat`, exports the variable, and execs the process. Missing or empty required files print `credential file <path> is missing or empty` and exit with status 1 (`discover` rejects engine images missing `/bin/sh` or `cat`).

| Target | Container | Credential files |
| --- | --- | --- |
| SSH | Router | Control token and engine key, from `runs/deployment/credentials/router/` in the run's directory on the host |
| SSH | Witness | Control token, from `runs/deployment/credentials/witness/` |
| SSH | Attestation sidecar | Engine key, from `runs/deployment/credentials/sidecar-<n>/` |
| SSH | Engine | Engine key in the backend's variable, from `credentials/` in the engine's launch directory |
| Kubernetes | Router | Control token and engine key, from their Secrets |
| Kubernetes | Engine and attestation sidecar | Engine key, from the Secret in `spec.engines.apiKeySecret`: in the backend's variable for the engine and in `NARWHAL_ENGINE_KEY` for the sidecar |
| Kubernetes | Gate Job | The credentials of its gate kind, from their Secrets |

On SSH hosts, credential files and directories stay private to the SSH user. Router, witness, and sidecar containers mount the run directory with empty read-only mounts masking these paths:

- `runs/deployment/env/`
- `runs/deployment/credentials/`
- Engine launch directories under `runs/deploy/<run id>/stages/engine-prepare/`

Each container sees only its own directory read-only at `/narwhal-credentials`. Sidecars also mount their engine's launch directory to read the key and save fence state. `narwhal deploy` copies `attestation.key` only to router and engine hosts, so a witness can read it only if co-located there. All three mount the Docker socket, granting host access.

On Kubernetes, a projected volume exposes Secret keys to every container mounting it.

## Secrets file

SSH fleets store credentials outside the fleet file at `spec.ssh.secretsFile`. `narwhal deploy init` creates it with mode `0600`, and `narwhal deploy` rejects files that aren't regular files, belong to another user, or grant group/other permissions. See [SSH target](../reference/configuration/ssh.md).

Local fleets store the control token in a mode-`0600` `router-token` file. Both writes refuse to overwrite existing paths, including symlinks.

## Redaction

Narwhal redacts credential values with `[REDACTED]` across command output, structured errors, stderr under `--format json`, Kubernetes gate Job output, and diagnostic bundles:

- Values of environment variables whose names contain a credential word such as `KEY`, `TOKEN`, or `SECRET` ([Redaction](../reference/files/diagnostic-bundle.md#redaction) lists every word).
- Values of fields ending in a credential word (`password`, `token`, `api_key`, `secret`, etc.) wherever they appear.
- HTTP URL user/password pairs, bearer/basic headers, query-string credentials, and `token=<value>` assignments.
- Values following CLI flags ending in a credential word.

Diagnostic bundles also exclude request bodies unless explicitly included ([Diagnostic bundle](../reference/files/diagnostic-bundle.md)).

## Admission policy

The Helm chart installs a `ValidatingAdmissionPolicy` rejecting namespace resources that violate fleet security rules across pods, ephemeral containers, Jobs, StatefulSets, Deployments, and ReplicaSets:

- **Host access**: Containers run unprivileged, without host PID/IPC namespaces or host ports. Only engine pods and fabric/transfer-measure gate Jobs may use host networking or add capabilities. Non-AMD containers enforce confined seccomp profiles, and all pods enforce AppArmor, allowed SELinux types, masked `/proc`, and baseline Pod Security sysctls. Pod RuntimeClasses must appear in `runtimeClassNames`.
- **Images**: Images must be pinned by registry digest. Only the controller and installer may modify images on controller-owned pods, and ephemeral containers are barred on those pods.
- **Model volume**: Sources must appear in `modelVolumeSources`. Every container except the model-fetch gate mounts it read-only.
- **State and identity**: Only the controller Deployment uses the controller ServiceAccount, and only the router StatefulSet uses the router ServiceAccount. Only the controller Deployment and its gate Jobs mount the state claim. Only the controller may set annotations marking verified engine launches or attestation ports.

A second policy restricts controller-created Secrets to opaque, immutable, fleet-owned generated Secrets. The controller refuses to generate any Secret until that policy and its denying binding exist.

See [Helm chart values](../reference/configuration/helm-values.md) for policy-widening settings and [Kubernetes controller](kubernetes-controller.md) for how the controller uses these permissions.

## Network policy

With `networkPolicy.enabled` (default `true`), the chart restricts router TCP port 8000 ingress to HAProxy pods, gate Job pods, router pods, the chart's Prometheus (when enabled), `networkPolicy.monitoring`, and `gateway.peers` (in `inferencePool` mode). Control-token routes are therefore blocked from every other pod in the cluster regardless of token possession. Your cluster's network plugin must enforce NetworkPolicy.
