---
description: Upgrade an SSH or Kubernetes fleet across Narwhal releases, roll an engine image or release while serving, and roll manually started routers.
type: guide
---

# Upgrading a fleet

On SSH hosts, use `narwhal deploy roll` to [roll an engine image or release](#roll-an-engine-image-or-release-on-ssh-hosts), or run `narwhal deploy run` during a maintenance window. On Kubernetes, apply the new CustomResourceDefinition (CRD), upgrade the Helm release, and update the NarwhalFleet with `narwhal deploy roll --target kubernetes` or GitOps. You can [roll an engine image or release on Kubernetes](#roll-an-engine-image-or-release-on-kubernetes) while serving.

To verify a release and read its manifest digest, see [Verifying a release](../deploy/release.md). For chart setup details, see [Helm chart installation](../deploy/helm-chart.md).

## Prerequisites

- [Verify the new release](../deploy/release.md) and record its version and release manifest SHA-256.
- For SSH hosts, install `cosign` v3 on the management workstation.
- For Kubernetes, use an identity with permission to update the CRD and the Helm release.
- Schedule a maintenance window if you run a full `narwhal deploy run` instead of a rolling upgrade.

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

<a id="roll-an-engine-image-on-ssh-hosts"></a>

## Roll an engine image or release on SSH hosts

`narwhal deploy roll` updates `spec.engines.image`, `spec.release`, or both on a running SSH fleet while serving. When `spec.engines.image` changes, it replaces engines one at a time using [engine builds](../concepts/engine-lifecycle.md#engine-builds). When `spec.release` changes, it pulls new release images and rolls sidecars and routers standby-first. On paired-router fleets, it also upgrades the witness and HAProxy.

Requirements:

- For an engine-image roll, at least six unpinned engines (or five pinned engines), with at least two able to prefill and two able to decode.
- For a release-only roll with no engine-image change, any fleet with at least two engines qualifies.
- For a paired router fleet (`spec.ssh.standby` set), both routers must be healthy and the standby must report `shadowing` before rolling.
- For a single-router fleet (`spec.ssh.standby` unset), pass `--allow-outage` to accept the brief outage while the sole router restarts. Without `--allow-outage`, `roll` refuses a release upgrade before changing any host.
- For an engine-image roll, `spec.recovery.engineRestartPolicy` is `individual`, and no engine belongs to a shared-device group.
- On multi-engine hosts, `NARWHAL_ENGINE_ENV` sets `UCX_CUDA_IPC_CACHE=n` for CUDA IPC (UCX 1.22+ on vLLM), or `MOONCAKE_PROTOCOL` to `tcp` or `rdma` on SGLang.
- Every engine shows `active` and `in placement` in `narwhal fleet status`.
- Only `spec.engines.image` or `spec.release` changed since `narwhal deploy run`. Any new engine image must keep the same model and KV cache layout.

Update `spec.release`, `spec.engines.image`, or both in the fleet file and run:

```bash
narwhal deploy roll
```

Pass `--release-manifest FILE` when the workstation cannot reach GitHub. Pass `--stop-after N` (`N >= 2`) during an engine-image roll to pause after `N` engines, then rerun `narwhal deploy roll` to finish. If the first pair fails validation, `roll` restores the previous image. On a later failure or interrupt, fix the cause and rerun `narwhal deploy roll` to resume.

Routers accept handoff snapshots from the preceding release and keep accepted engine builds across failover. Upgrade one release compatibility window at a time. A release roll updates the run record at completion. An engine-image roll records promotion for the next `narwhal deploy plan` or `narwhal deploy run` to adopt. In both cases, the next `plan` and `run` hold every stage with zero restarts. If you also change another fleet setting such as `spec.slo`, `run` executes only the stages affected by that change. Neither `plan` nor `run` adopts an incomplete `--stop-after` roll or a failed later roll.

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

<a id="roll-an-engine-image-on-kubernetes"></a>

## Roll an engine image or release on Kubernetes

Changing only `spec.engines.image`, `spec.release`, or chart Narwhal images rolls a running Kubernetes fleet while serving. The router `StatefulSet` uses `OnDelete`. The controller checks router-pair health and replaces the standby pod first. Once the upgraded standby reports `shadowing`, the controller fails over and replaces the primary pod.

Requirements:

- For an engine-image roll, at least six unpinned engines (or five pinned engines), with at least two able to prefill and two able to decode.
- For a release-only roll with sidecar pod replacement, at least three engines with at least two able to prefill and two able to decode. On a two-engine fleet, the controller keeps the running engine pods in place and rolls the router pair and HAProxy.
- For engine pod replacement, `spec.recovery.engineRestartPolicy` is `individual`, and no engine belongs to a shared-device group.
- On multi-engine nodes, `spec.engines.launch` sets `UCX_CUDA_IPC_CACHE=n` for CUDA IPC on vLLM (UCX 1.22+), or `MOONCAKE_PROTOCOL` to `tcp` or `rdma` on SGLang.
- Every engine shows `active` and `in placement` in `narwhal fleet status`, and both router pods are healthy.
- Only `spec.engines.image` or `spec.release` changed since the last passed reconciliation. Any new engine image must keep the same model and KV cache layout.

For a Narwhal release upgrade, first apply the new CRD and upgrade the Helm chart. Then update `spec.release` or `spec.engines.image` in the fleet file and run:

```bash
narwhal deploy roll --target kubernetes
```

`narwhal deploy roll --target kubernetes` refuses changes outside `spec.engines.image` and `spec.release`. It applies the NarwhalFleet and follows reconciliation until ready. You can also apply the NarwhalFleet through GitOps. For an engine-image change, the controller inspects the candidate image with zero-GPU Jobs and replaces an initial prefill-decode pair. It rolls the remaining pods one by one, then promotes the build and rolls the router pair standby-first.

The controller sets `Stalled` to `True` (`"reason": "StageFailed"`) when a pre-promotion check fails or the standby is not shadowing. The remaining engines and primary router keep serving. Fix the reported cause, then trigger another reconciliation. If another field changed or an engine-image roll has too few engines, the controller falls back to a full `discover` pass.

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
