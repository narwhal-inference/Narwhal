---
description: Protect a fleet with control tokens, engine keys, attestation keys, media URL validation, redaction, and cluster policies.
type: concept
---

# Security model

Narwhal relies on an external ingress to authenticate clients, and uses three separate internal secrets for fleet control, engine APIs, and sidecar attestation. For credential settings, see [Environment variables](../reference/configuration/environment.md), [SSH target](../reference/configuration/ssh.md), and [NarwhalFleet](../reference/configuration/narwhalfleet.md).

| Credential | Presented by | Checked by | Authorizes |
| --- | --- | --- | --- |
| None | Client | External ingress (Narwhal does not authenticate clients) | `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, and `GET /ready`. |
| Control token | Operator tools such as `narwhal fleet`, and both routers | Router (control and inspection), witness (lease calls), standby (handoff signature) | Draining, readmitting, adding, and removing engines. Reading `/narwhal/*` and `/metrics`. Claiming, renewing, and releasing the witness lease. |
| Engine key | Router, sidecars, `narwhal-check`, and `narwhal-profile` | Each engine | Engine HTTP API calls. |
| Attestation key | Attestation sidecars (signing) | Router (verification) | Receiving the engine key and joining placement. |

Because every engine holds the engine key, the control token and engine key must differ. The router refuses to start if they match, `narwhal deploy` rejects duplicate values in the secrets file, and the NarwhalFleet schema rejects matching `spec.controlTokenSecret` and `spec.engines.apiKeySecret`.

Report vulnerabilities through a [GitHub security advisory](https://github.com/narwhal-inference/Narwhal/security/advisories/new).

## Client requests

Only `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, and `GET /ready` accept traffic without the control token. Place an ingress in front of the routers to perform three tasks:

- Terminate TLS and authenticate clients. HAProxy on SSH hosts and a Gateway on Kubernetes terminate TLS without authenticating clients (see [Serve over TLS](../deploy/ssh.md#serve-over-tls) and [Create the Gateway](../integrations/gateway.md#create-the-gateway)).
- Strip client-supplied credentials and internal request IDs, and set trusted values.
- Expose only completion routes publicly while keeping `/narwhal/*`, `/metrics`, engine ports, and attestation sidecars on private networks. HAProxy's TLS listener and the chart's HTTPRoute also forward `GET /v1/models`, `GET /health`, and `GET /ready`, so block those routes at your ingress if they must stay private.

## Media URLs

Engines download external image, video, and audio URLs from their own network, where a client could target private services. By default, the router accepts only `data:` URLs for images and audio, and only media types tested on the active backend. On vLLM, the router accepts only tested image types (see [Media types](../reference/backends.md#media-types)). The router always rejects `data:` URLs for video, and returns HTTP 400 for any disallowed URL or media type before contacting an engine.

### Allowing external hosts (vLLM only)

To let vLLM engines fetch media over HTTP or HTTPS, list trusted hostnames in `spec.serving.mediaDomains`. Each entry matches that exact hostname on any port, excludes subdomains, and does not check resolved IP addresses. List only hosts whose DNS records and content you trust.

`narwhal deploy` passes the host list to vLLM via `--allowed-media-domains` and sets `VLLM_MEDIA_URL_ALLOW_REDIRECTS=0` to block redirects. `narwhal deploy` rejects `mediaDomains` for SGLang and TensorRT-LLM.

### Inline payload checks

Some audio and video formats can reference external URLs that an engine decoder would fetch over the network. On every request, the router applies four payload checks:

- The router passes image `data:` URLs up to 178,956,970 pixels unchanged and rejects larger images with HTTP 400.
- Audio `data:` URLs in `audio_url` and `input_audio` parts must start with base64-encoded WAV, FLAC, Ogg, or MP3 magic bytes regardless of declared MIME type. A malformed payload can still reach a fallback decoder on an engine, so this check only catches spoofed container headers.
- The router accepts video parts only as HTTP or HTTPS URLs on hosts in `spec.serving.mediaDomains`, and rejects video `data:` URLs with HTTP 400.
- The router rejects requests that set `media_io_kwargs` with HTTP 400 so clients cannot pick a custom decoder on older vLLM builds.

### Network controls and manual vLLM launches

The router does not inspect files that engines download directly from allowed hosts. Restrict engine egress with `<release>-engines` on Kubernetes or host firewall rules on SSH hosts. Treat router checks as a second layer. See [Network policy](#network-policy) and [Limit outbound engine traffic](../deploy/ssh-hosts.md#limit-outbound-engine-traffic).

If you start vLLM manually, configure `serving.media_domains` in the router fleet file, pass the same hosts to `--allowed-media-domains`, and set `VLLM_MEDIA_URL_ALLOW_REDIRECTS=0`. The router cannot inspect engine CLI flags, and requests sent straight to an engine port bypass router validation.

## Control token

The control token requires at least 32 random bytes (64 hex digits or 43 base64url characters). The router reads `NARWHAL_ROUTER_TOKEN` at startup and refuses to start without a valid value.

Every route outside the completion routes, `/v1/models`, `/health`, and `/ready` requires `Authorization: Bearer <token>`, compared in constant time. Missing or invalid tokens return HTTP 401 with `router_token_required`. See [Authentication](../reference/http-api/control.md#authentication) for exempt routes.

In a router pair, the witness shares this token to authenticate signed lease calls and replies ([Router lease and failover](router-failover.md)). Each target loads the token from its own source:

- On SSH hosts, `narwhal deploy` reads `routerToken` from the secrets file.
- On Kubernetes, the fleet uses `spec.controlTokenSecret`, or a fleet-owned Secret created by the controller when omitted.
- For manual router launches, export `NARWHAL_ROUTER_TOKEN` for `narwhal-serve`, `narwhal-witness`, `narwhal fleet`, `narwhal diagnostics collect`, and `make observe`.

## Engine key

The engine key authenticates calls to each engine's HTTP API. When the router fleet file sets `engine.engine_api_key_env`, the router reads that variable and sends it as a bearer token:

- On SSH hosts, set `engineKey` in the secrets file (required for SGLang, optional for other backends).
- On Kubernetes, set `spec.engines.apiKeySecret`, or omit it so the controller creates a fleet-owned Secret.
- For manual router launches, export the variable named by `engine.engine_api_key_env` when engines require a key.

### Process check

If an engine exits and another process binds its port, sending the engine key on the next connection could leak the secret. Without `engine_contract`, the router trusts all configured engines and skips process checks. With `engine_contract`, the router trusts an engine only after attestation passes and records its attested process start time ([Engine attestation](attestation.md)).

On attested fleets, before sending the engine key over a new TCP connection, the router checks the live process start time against the trusted timestamp. On a mismatch, unreadable timestamp, or failed connection, the router closes the socket before sending data, revokes trust, and excludes the engine. Calls to untrusted engines omit the key until re-attestation passes.

`narwhal-check` and `narwhal-profile` apply the same guard by recording the first process start time observed per engine and aborting later connections if the process changes.

## Attestation key

Anyone holding the attestation key can sign `/v1/attestation` replies for any engine in the fleet. Valid signatures authorize the router to send the engine key and serving traffic ([Signed attestations](attestation.md#signed-attestations)), while failed attestation withholds both.

- On SSH hosts, `narwhal deploy` copies `attestationKey` only to router and engine hosts, so a witness can read it only when co-located on one of those hosts. When a host drops its router or engine role, the next `roles` stage removes the key and clears stopped credential directories. If you omit `attestationKey`, `narwhal deploy` derives it from `routerToken` via HMAC-SHA256, which lets the witness and any control-token holder sign attestations (`narwhal deploy plan` prints a note).
- On Kubernetes, the controller creates the fleet-owned Secret `narwhal-attestation-key` and mounts it only in router and sidecar containers.
- To rotate the key on SSH, update `attestationKey` (or `routerToken` if derived) and redeploy. On Kubernetes, remove Secret `narwhal-attestation-key` and restart router and engine pods once the controller recreates it.

## Credentials in containers

Narwhal mounts credentials as read-only files in `/narwhal-credentials`, so secret values stay out of `docker inspect`, pod specs, and runtime records. Each file takes the name of its environment variable. A `/bin/sh` entrypoint reads each file with `cat`, exports the variable, and execs the process. If a required file is missing or empty, the entrypoint prints `credential file <path> is missing or empty` and exits with status 1 (`discover` rejects engine images missing `/bin/sh` or `cat`).

| Target | Container | Credential files |
| --- | --- | --- |
| SSH | Router | Control token and engine key, from `runs/deployment/credentials/router/` in the run directory on the host |
| SSH | Witness | Control token, from `runs/deployment/credentials/witness/` |
| SSH | Attestation sidecar | Engine key, from `runs/deployment/credentials/sidecar-<n>/` |
| SSH | Engine | Engine key in the backend's variable, from `credentials/` in the engine launch directory |
| Kubernetes | Router | Control token and engine key, from their Secrets |
| Kubernetes | Engine and attestation sidecar | Engine key from `spec.engines.apiKeySecret`: in the backend's variable for the engine and in `NARWHAL_ENGINE_KEY` for the sidecar |
| Kubernetes | Gate Job | Credentials for its gate kind, from their Secrets |

On SSH hosts, credential files and directories remain private to the SSH user. Each router, witness, or sidecar container mounts only its own directory read-only at `/narwhal-credentials`. Empty read-only mounts mask three paths inside the shared run directory:

- `runs/deployment/env/`
- `runs/deployment/credentials/`
- Engine launch directories under `runs/deploy/<run id>/stages/engine-prepare/`

Sidecars also mount their engine's launch directory to read the engine key and write fence state. Router, witness, and sidecar containers mount the Docker socket, which grants host access.

On Kubernetes, a projected volume exposes Secret keys to each container mounting it.

## Secrets file

SSH fleets read credentials from `spec.ssh.secretsFile`. `narwhal deploy init` creates this file with mode `0600`, and `narwhal deploy` rejects paths that are not regular files, belong to another user, or grant group or other permissions. See [SSH target](../reference/configuration/ssh.md).

Local fleets store the control token in a mode-`0600` `router-token` file. Both commands refuse to overwrite existing paths, including symlinks.

## Redaction

Narwhal replaces credential values with `[REDACTED]` in command output, structured errors, `--format json` stderr, Kubernetes gate Job logs, and diagnostic bundles:

- Environment variables whose names contain a credential word such as `KEY`, `TOKEN`, or `SECRET` (see [Redaction](../reference/files/diagnostic-bundle.md#redaction) for the full list).
- Fields ending in a credential word (`password`, `token`, `api_key`, `secret`, and similar suffixes) wherever they appear.
- HTTP URL user and password fields, bearer and basic headers, query-string credentials, and `token=<value>` assignments.
- Values after CLI flags ending in a credential word.

Diagnostic bundles also omit request bodies unless you include them explicitly ([Diagnostic bundle](../reference/files/diagnostic-bundle.md)).

## Admission policy

The Helm chart installs a `ValidatingAdmissionPolicy` that rejects namespace resources violating fleet security rules across pods, ephemeral containers, Jobs, StatefulSets, Deployments, and ReplicaSets:

- Containers run unprivileged without host PID, host IPC, or host ports. Only engine pods and fabric or transfer-measure gate Jobs may use host networking or add capabilities. Non-AMD containers require confined seccomp profiles. All pods require AppArmor, allowed SELinux types, masked `/proc`, baseline Pod Security sysctls, and a RuntimeClass in `runtimeClassNames`.
- Container images must be pinned by registry digest. Only the controller and installer may change images on controller-owned pods, and the policy rejects ephemeral containers on those pods.
- Model volume sources must appear in `modelVolumeSources`, and every container except the model-fetch gate mounts the volume read-only.
- Only the controller Deployment uses the controller ServiceAccount, and only the router StatefulSet uses the router ServiceAccount. Only the controller Deployment and its gate Jobs mount the state claim. Only the controller may set annotations marking verified engine launches or attestation ports.

A second policy restricts controller-created Secrets to opaque, immutable, fleet-owned generated Secrets. The controller refuses to generate any Secret until that policy and its denying binding exist.

See [Helm chart values](../reference/configuration/helm-values.md) for policy settings and [Kubernetes controller](kubernetes-controller.md) for controller permissions.

## Network policy

When `networkPolicy.enabled` is `true` (default), the Helm chart installs two policies. `<release>-routers` restricts ingress on router TCP port 8000. Only HAProxy, gate Jobs, routers, the chart Prometheus, `networkPolicy.monitoring` peers, and `gateway.peers` (in `inferencePool` mode) can connect. It blocks every other pod from control-token routes even if the pod holds the token.

Unless `networkPolicy.engineEgress.enabled` is `false`, `<release>-engines` restricts outbound traffic from `engine` and `direct-engine` pods. It allows DNS on TCP and UDP port 53, fleet engines, routers, and configured extra peers. Set `networkPolicy.engineEgress.modelStore`, `mediaHosts`, `apiServer`, or `dns` to extend those rules.

On SSH hosts, `narwhal deploy` leaves host firewall tables unchanged because containers use `--network host` and deployment runs without `sudo`. Apply outbound rules as root using the example in [Limit outbound engine traffic](../deploy/ssh-hosts.md#limit-outbound-engine-traffic).

Your cluster's network plugin must enforce NetworkPolicy, and the engine egress limit does not cover five cases:

- Kubernetes NetworkPolicy matches pod selectors, namespace selectors, and IP CIDRs rather than DNS hostnames. List IP blocks or selectors in `modelStore` and `mediaHosts`, and refresh them when upstream IPs rotate. Other content served from the same allowed IP remains reachable.
- Controller-launched GPU engine pods set `hostNetwork: true` for RDMA and UCX transfers. Standard Kubernetes plugins enforce NetworkPolicy only on pod-networked interfaces such as `directEngines`. On `hostNetwork` nodes and `--network host` SSH hosts, apply host firewall rules or a CNI host-endpoint policy.
- If a CNI enforces NetworkPolicy on `component: engine` pods, allow the Kubernetes API server in `apiServer` so the attestation sidecar can read its pod.
- Clusters using `NodeLocal DNSCache` (such as `169.254.20.10/32`) must list that resolver in `dns`. `namespaceSelector: {}` matches only pod-networked DNS servers.
- Container image pulls run in the node runtime (`containerd` or `dockerd`). `model-fetch` downloads run in `component: gate` pods rather than engine pods.
