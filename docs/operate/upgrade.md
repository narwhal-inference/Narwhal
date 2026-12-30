---
description: Upgrade an SSH or Kubernetes fleet to a new release, roll an engine image on SSH hosts or Kubernetes, and roll manually started routers.
type: guide
---

# Upgrading a fleet

On SSH hosts, pin the new release in the fleet file and rerun the deployment, or [roll an engine image](#roll-an-engine-image-on-ssh-hosts) in place. On Kubernetes, apply the new CustomResourceDefinition (CRD), upgrade the Helm release, and update the NarwhalFleet. You can also [roll an engine image](#roll-an-engine-image-on-kubernetes) in place on Kubernetes.

To verify a release and read its manifest digest, see [Verifying a release](../deploy/release.md). For chart setup details, see [Helm chart installation](../deploy/helm-chart.md).

## Prerequisites

- [Verify the new release](../deploy/release.md) and record its version and release manifest SHA-256.
- For SSH hosts, install `cosign` v3 on the management workstation.
- For Kubernetes, use an identity with permission to update the CRD and the Helm release.
- Schedule a maintenance window for a full release upgrade.

## Upgrade a fleet on SSH hosts

### Install the release on the workstation

Install the new release package on the management workstation in the Python environment that runs `narwhal deploy`:

```bash
python -m pip install narwhal-inference==<version>
```

### Pin the release

Set `spec.release` in the fleet file to the new release version and manifest digest:

```yaml
spec:
  release:
    version: "<version>"
    manifestSha256: "<sha256 of narwhal-release-manifest.json>"
```

For field details, see [NarwhalFleet](../reference/configuration/narwhalfleet.md).

### Preview deployment changes

Preview which stages `narwhal deploy run` will execute:

```bash
narwhal deploy plan
```

After a release change on SSH hosts, `run` executes `images` and later stages. `narwhal deploy` reuses existing `profile` and `calibrate` measurements when the profiling method, calibration method, engine image, and launch settings stay the same. It reruns both stages when upgrading:

- From `0.54.0` or earlier
- From `0.59.0` or earlier on a fleet of SGLang engines

If you set `spec.calibration.samples` in the fleet file, `narwhal deploy` keeps that override instead of using the default of `10`. Lower or remove the override if you want faster calibration.

`plan` and `run` normally inspect engine hosts inside a container from the release's host image, and print a note when a host does not have that image yet. Before `images` pulls the new image, if `spec.slo.ttftS` is set, both commands run `nvidia-smi` directly on each host to check GPUs and NVLink. They use those results for the [first-token budget estimate](../concepts/profiles.md#first-token-budget-estimate) and default any unset multi-host transport to `ucx_tcp`.

### Run the deployment

!!! warning

    This command restarts routers and engines. Client requests fail until both finish restarting.

```bash
narwhal deploy run
```

`run` downloads the pinned release manifest from GitHub, checks its SHA-256 against `spec.release.manifestSha256`, and verifies its signature with `cosign`. During `images` and later stages, `run` pulls the release images on each host and restarts the engines and routers.

If the management workstation cannot reach GitHub, download the release manifest and signature bundle into one directory and pass `--release-manifest FILE`. See [Verifying a release](../deploy/release.md).

### Check the fleet

Confirm that every stage passed and the running engines match the fleet file:

```bash
narwhal deploy status
narwhal fleet status
```

`narwhal deploy status` reports `passed` for every stage, and `narwhal fleet status` prints `Every engine matches the fleet file.`

## Roll an engine image on SSH hosts

`narwhal deploy roll` updates `spec.engines.image` on a running SSH fleet one engine at a time using [engine builds](../concepts/engine-lifecycle.md#engine-builds).

Requirements:

- At least six unpinned engines (or five pinned engines), with at least two able to prefill and two able to decode.
- `spec.ssh.standby` is unset, `spec.recovery.engineRestartPolicy` is `individual`, and no engine belongs to a shared-device group.
- On multi-engine hosts, `NARWHAL_ENGINE_ENV` sets `UCX_CUDA_IPC_CACHE=n` for CUDA IPC (UCX 1.22+ on vLLM), or `MOONCAKE_PROTOCOL` to `tcp` or `rdma` on SGLang.
- Every engine shows `active` and `in placement` in `narwhal fleet status`.
- Only `spec.engines.image` changed since `narwhal deploy run`, and the new image keeps the same model and KV cache layout.

Set the new digest in `spec.engines.image` and run:

```bash
narwhal deploy roll
```

Pass `--stop-after N` (`N >= 2`) to pause after `N` engines, then rerun `narwhal deploy roll` to finish. If the first pair fails validation, `roll` restores the previous image. On a later failure or interrupt, fix the cause and rerun `narwhal deploy roll` to resume.

After a promoted `narwhal deploy roll`, `narwhal deploy plan` and `narwhal deploy run` adopt the rolled containers and limits into the run record. Unchanged fleets hold every stage with zero restarts. If you also change another fleet setting such as `spec.slo`, `run` executes only the stages affected by that change. Neither `plan` nor `run` adopts an incomplete `--stop-after` roll or a failed later roll.

## Upgrade a fleet on Kubernetes

Helm installs CRDs on first install but does not update existing ones. Always apply the new CRD before upgrading the chart, then update the NarwhalFleet. Until the installed CRD matches the upgraded controller's schema, the controller sets `Stalled` to `True` (`"reason": "SchemaStale"`).

<a id="apply-the-crd-of-the-new-release"></a>

### Apply the new CRD

!!! warning

    Do not delete the CRD to replace it. Deleting the CRD deletes every NarwhalFleet in every namespace.

```bash
helm show crds oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  | kubectl apply --server-side --force-conflicts -f -
```

### Upgrade the chart

Pass `--reset-then-reuse-values` to load the new chart's defaults (including updated image digests) while keeping your custom values:

```bash
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace <namespace> --reset-then-reuse-values
```

Passing `--reuse-values` keeps your old image digests, while omitting both flags resets your custom values.

If the fleet pins `spec.release`, also update the chart's `releaseManifest` value by adding `--set-file releaseManifest=narwhal-release-manifest.json` with the new release manifest.

### Pin the release in the NarwhalFleet

If your fleet file sets `spec.release`, update `version` and `manifestSha256` as shown in [Pin the release](#pin-the-release). Then apply the fleet and watch reconciliation until ready:

```bash
narwhal deploy run --target kubernetes
```

When `spec.release.version` differs from the last reconciled release, `narwhal deploy plan --target kubernetes` marks every stage after `access` with `runs: release changed`. Without `spec.release`, `plan` cannot detect a chart upgrade and reports stages as held.

If the pinned release manifest lists images that do not match the chart values, the controller marks the fleet `Stalled` and reports the mismatched image and chart value.

### Check the fleet

```bash
narwhal deploy status --target kubernetes
```

`status` prints the NarwhalFleet conditions. The upgrade is complete when `Ready` is `True` with no `Stalled:` line.

## Roll an engine image on Kubernetes

Changing only `spec.engines.image` on a running Kubernetes fleet rolls the engine pods one at a time using [engine builds](../concepts/engine-lifecycle.md#engine-builds).

Requirements:

- At least six unpinned engines (or five pinned engines), with at least two able to prefill and two able to decode.
- `spec.recovery.engineRestartPolicy` is `individual`, and no engine belongs to a shared-device group.
- On multi-engine nodes, `spec.engines.launch` sets `UCX_CUDA_IPC_CACHE=n` for CUDA IPC on vLLM (UCX 1.22+), or `MOONCAKE_PROTOCOL` to `tcp` or `rdma` on SGLang.
- Every engine shows `active` and `in placement` in `narwhal fleet status`.
- Only `spec.engines.image` changed since the last passed reconciliation, and the new image keeps the same model and KV cache layout.

Update `spec.engines.image` to the new digest and apply the NarwhalFleet. The controller inspects the candidate image with zero-GPU Jobs, replaces an initial prefill-decode pair, and then rolls the remaining pods one by one. After promoting the build, the controller rolls the router pair to the new fleet file and leaves all stages held on the next pass.

If a check fails before promotion, the controller sets `Stalled` to `True` (`"reason": "StageFailed"`) while the remaining engines keep serving. Fix the image or node issue, then trigger another reconciliation. If another field changed or the fleet has too few engines, the controller falls back to a full `discover` pass.

## Upgrade across the control token on read routes

!!! note "Upgrading from before 0.52.0"

    Routers in 0.52.0 and later require the control token on `GET /narwhal/targets` and report `controls_fleet` on `/ready`. Pre-0.52.0 HAProxy instances probe `/narwhal/targets` without a token, and pre-0.52.0 routers omit `controls_fleet`. While the two versions differ during an upgrade, HAProxy removes the active router from rotation. `narwhal deploy` updates both in one run, so client requests wait only briefly.

For other breaking changes, see the [changelog](https://github.com/narwhal-inference/Narwhal/blob/main/CHANGELOG.md).

## Give an SSH fleet its own attestation key

When an SSH secrets file from an earlier release omits `attestationKey`, `narwhal deploy` derives the attestation key from `routerToken`. To use a separate key, add `attestationKey` set to 64 hex digits (from `python -c 'import secrets; print(secrets.token_hex(32))'`) and run `narwhal deploy run`. `run` executes from `discover` onward and restarts the engines.

## Upgrade manually started routers

Routers in this release write handoff version 3 and read version 2, so they interoperate with routers from the preceding release. To upgrade a pair one router at a time, upgrade the standby first:

1. Stop the standby through its supervisor, install the new release, and start it again as the standby. `GET /ready` on the standby reports `shadowing`. While the primary still writes version 2, the standby logs a warning that the primary runs an earlier release.
2. Stop the primary through its supervisor. The upgraded standby acquires the lease and becomes the primary, as shown in [Verify router failover](routers.md#verify-router-failover).
3. Install the new release on the former primary's host and start it as the standby for the new primary. `GET /ready` on the standby reports `shadowing`.

Between steps 1 and 2, the routers exchange handoff version 2, which omits a nonce. For replay protection across version pairs, see [Handoff compatibility between releases](../concepts/router-failover.md#handoff-compatibility-between-releases).

Routers in this release send SGLang role changes through engine sidecars, which reject stale lease epochs. Because a sidecar from the preceding release does not enforce lease fencing, the router sends role changes directly to the engine and logs `the sidecar <url> has no lease fence`. A router from the preceding release also sends role changes directly to the engine. Sidecars enforce lease fencing once both the routers and sidecars run this release. See [Engine-side fence](../concepts/router-failover.md#engine-side-fence).

When two releases do not share a handoff version, the standby rejects the primary's handoff, reports `no fresh handoff: incompatible handoff version` on `/ready`, and refuses to become the primary. Upgrade routers across incompatible handoff versions together:

1. Stop fleet ingress traffic.
2. Stop both routers through their supervisor. After a `SIGKILL`, wait `--lease-ttl` seconds for the lease to expire.
3. Install the new release on both router hosts.
4. Start the first router, then the second.
5. Restore fleet ingress traffic.

To check router state after startup, see [Checking fleet state](state.md#read-the-state-of-a-router).

### Attestation sidecars

A router rejects any attestation not signed with its attestation key, and a router from the preceding release rejects signed attestations. For a fleet using `engine_contract` with manually started sidecars:

1. Stop the routers.
2. Confirm that an attestation key file exists and `engine.attestation_key_path` in the fleet file points to it, as shown in [Set the credentials](../deploy/manual.md#set-the-credentials).
3. Restart each sidecar on the new release with `--key-file` and `--attestation-url`. Upgraded sidecars load schema version 1 and 2 attestation documents, so the engines stay running.
4. Start the upgraded routers.

`narwhal deploy` handles sidecar and router upgrade ordering automatically on SSH hosts and Kubernetes.
