---
description: Upgrade an SSH or Kubernetes fleet to a new release, roll an engine image on SSH hosts, and roll manually started routers.
type: guide
---

# Upgrading a fleet

On SSH hosts, pin the new release in the fleet file and rerun the deployment. For a zero-downtime image update, see [Roll an engine image on SSH hosts](#roll-an-engine-image-on-ssh-hosts). On Kubernetes, apply the new custom resource definition (CRD), upgrade the chart, and update the NarwhalFleet.

For how to verify a release and read its manifest digest, see [Verifying a release](../deploy/release.md). For the chart values, see [Helm chart installation](../deploy/helm-chart.md).

## Prerequisites

- Verify the new release as [Verifying a release](../deploy/release.md) describes, and note its version and release manifest SHA-256.
- For SSH hosts, install cosign v3 on the workstation.
- For Kubernetes, use an account with permission to update the CRD and the Helm release.
- Schedule a maintenance window for a full release upgrade. Engines and routers restart together during `narwhal deploy run`.

## Upgrade a fleet on SSH hosts

### Install the release on the workstation

Install the new release package in the Python environment that runs `narwhal deploy`:

```bash
python -m pip install narwhal-inference==<version>
```

### Pin the release

Set `spec.release` in the fleet file to the new release's version and manifest digest:

```yaml
spec:
  release:
    version: "<version>"
    manifestSha256: "<sha256 of narwhal-release-manifest.json>"
```

For the fields, see [NarwhalFleet](../reference/configuration/narwhalfleet.md).

### Preview deployment changes

Run `narwhal deploy plan` to see which stages will rerun. On SSH hosts, `narwhal deploy run` reruns `images` and later stages after a release upgrade. `profile` and `calibrate` reuse existing measurements when the profiling method, calibration method, engine image, and launch settings stay the same. Both stages rerun in these upgrades:

- From 0.54.0 or earlier
- From 0.59.0 or earlier, for a fleet of SGLang engines

If your fleet file overrides `spec.calibration.samples`, `narwhal deploy` keeps that value instead of switching to the default of 10, so lower it if you want faster calibration.

```bash
narwhal deploy plan
```

`narwhal deploy plan` and `narwhal deploy run` normally inspect engine hosts inside a container using the release's host image. Before the `images` stage pulls that image, if `spec.slo.ttftS` is set, both commands run `nvidia-smi` directly on each host to check GPUs and NVLink. They use those results for the [first-token budget estimate](../concepts/profiles.md#first-token-budget-estimate) and default any unset multi-host transport to `ucx_tcp`. Both commands also print a note when a host doesn't have the release image yet.

### Run the deployment

!!! warning

    This command restarts routers and engines. Client requests fail until both finish restarting.

```bash
narwhal deploy run
```

`run` retrieves the pinned release manifest from GitHub, checks its digest against `spec.release.manifestSha256` and verifies its signature with `cosign`. The `images` stage pulls the release images on each host. Later stages use those images to start the engines and routers.

If the workstation cannot access GitHub, download the release manifest and signature bundle into one directory and specify the manifest using `--release-manifest FILE`. See [Verifying a release](../deploy/release.md).

### Check the fleet

```bash
narwhal deploy status
narwhal fleet status
```

Every stage shows `passed`, and `narwhal fleet status` prints `Every engine matches the fleet file.`

## Roll an engine image on SSH hosts

`narwhal deploy roll` upgrades a running SSH fleet to a new `spec.engines.image` one engine at a time. While two builds run together, the router pairs prefill and decode engines within each build. It also isolates prefix cache keys and decode slot waits per build.

### Rolling prerequisites

- `narwhal deploy run` deployed the fleet with at least six unpinned engines, or five role-pinned engines.
- At least two engines can prefill, and at least two can decode.
- `spec.ssh.standby` is unset, and `spec.recovery.engineRestartPolicy` is `individual`.
- Engines don't belong to a shared-device group.
- On hosts running multiple engines, set `UCX_CUDA_IPC_CACHE` to `n` in `NARWHAL_ENGINE_ENV` for CUDA IPC (UCX 1.22+ on vLLM). On SGLang, set `MOONCAKE_PROTOCOL` to `tcp` or `rdma`.
- Every engine shows `active` and `in placement` in `narwhal fleet status`.
- Only `spec.engines.image` changed since the deployment ran, and the new image keeps the same model and KV cache geometry.

### Run the rollout

Pin the new engine image digest in `spec.engines.image`, then run:

```bash
narwhal deploy roll
```

`roll` pulls the candidate image on each host and runs `narwhal-engine check` before draining any engine. Next, it drains and replaces one prefill and one decode engine while the rest of the fleet keeps serving. After profiling and calibrating that pair, `roll` registers the next build on the router and joins both engines. It then replaces each remaining engine in turn and promotes the build when finished.

Running `narwhal deploy run` after changing `spec.engines.image` still reruns from `discover` and restarts the entire fleet.

### Stop or recover a rollout

Pass `--stop-after N` (at least `2`) to pause after `N` engines join the next build:

```bash
narwhal deploy roll --stop-after 2
```

Both builds serve side by side, and `narwhal fleet status` marks upgraded engines with `next build`. Run `narwhal deploy roll` again without `--stop-after` to replace the remaining engines and promote the build.

Press `Ctrl-C` to interrupt an active step. Run `narwhal fleet status` afterward to check for a drained calibration peer or a stopped engine outside placement. Rerunning `narwhal deploy roll` resumes from that state and finishes the rollout.

If the first pair fails a compatibility, calibration, or join check, `roll` restores the previous image and withdraws the next build. If a later engine fails, `roll` halts while the remaining engines keep serving. If a current-build peer is still running, `roll` restores the failed engine to the previous image.

## Upgrade a fleet on Kubernetes

Upgrade in this order:

1. [Apply the CRD of the new release](#apply-the-crd-of-the-new-release).
2. [Upgrade the chart](#upgrade-the-chart).
3. [Pin the release in the NarwhalFleet](#pin-the-release-in-the-narwhalfleet) and apply the fleet.

Helm installs CRDs but does not upgrade existing ones. Apply the new CRD before upgrading the chart. Until the installed CRD matches the new controller's schema, the fleet reports `Stalled` with reason `SchemaStale`.

### Apply the CRD of the new release

```bash
helm show crds oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  | kubectl apply --server-side --force-conflicts -f -
```

!!! warning

    Do not delete the CRD to replace it. Deleting the CRD deletes every NarwhalFleet in every namespace.

### Upgrade the chart

`--reset-then-reuse-values` loads the new chart's defaults (including updated image digests) and reapplies your installed values:

```bash
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace <namespace> --reset-then-reuse-values
```

`--reuse-values` keeps your current image digests. Omitting both flags drops your custom settings.

Update the chart's `releaseManifest` value when upgrading a fleet that pins `spec.release`: add `--set-file releaseManifest=narwhal-release-manifest.json` with the new release's manifest.

### Pin the release in the NarwhalFleet

When the fleet file sets `spec.release`, update its `version` and `manifestSha256` as in [Pin the release](#pin-the-release). Then apply the fleet and follow it until ready:

```bash
narwhal deploy run --target kubernetes
```

When `spec.release.version` differs from the last reconciled release, `narwhal deploy plan --target kubernetes` lists every stage after `access` with `runs: release changed`. Without `spec.release`, `plan` can't detect a chart upgrade and reports stages as held.

The controller refuses a fleet whose pinned release specifies images that don't match the chart, reporting the image and chart value in `Stalled`.

### Check the fleet

```bash
narwhal deploy status --target kubernetes
```

`status` prints the conditions of the NarwhalFleet. The fleet is upgraded when `Ready` is `True` and no `Stalled:` line follows.

## Upgrade across the control token on read routes

!!! note "Upgrading from before 0.52.0"

    Routers from 0.52.0 onward require the control token on `GET /narwhal/targets` and report `controls_fleet` on `/ready`. Older HAProxy instances probe `/narwhal/targets` without a token, and older routers omit `controls_fleet`. While the two versions differ during an upgrade, HAProxy removes the active router from rotation. `narwhal deploy` replaces both in one run, so client requests wait briefly.

For other breaking changes, see the [changelog](https://github.com/narwhal-inference/Narwhal/blob/main/CHANGELOG.md).

## Give an SSH fleet its own attestation key

Secrets files from earlier releases omit `attestationKey`, so the fleet derives its attestation key from `routerToken`. Add `attestationKey` (64 hex digits from `python -c 'import secrets; print(secrets.token_hex(32))'`) and run `narwhal deploy run`. The run restarts from `discover` and restarts the engines.

## Upgrade manually started routers

This release writes handoff version 3 and reads version 2, so it interoperates with routers from the previous release. To upgrade a pair one router at a time, upgrade the standby first:

1. Stop the standby through its supervisor, install the new release, and restart it as the standby. Its `/ready` reports `shadowing`. While the primary still writes version 2, the standby logs a warning that the primary runs an earlier release.
2. Stop the primary through its supervisor. The upgraded standby takes over as in [Verify router failover](routers.md#verify-router-failover).
3. Install the new release on the former primary's host and start it as the new lease holder's standby. Its `/ready` reports `shadowing`.

Between steps 1 and 2, the routers exchange handoff version 2, which omits a nonce. For replay protection across combinations, see [Handoff compatibility between releases](../concepts/router-failover.md#handoff-compatibility-between-releases).

This release routes SGLang role changes through engine sidecars, which refuse stale lease epochs. A sidecar from the previous release doesn't enforce lease fencing, so the router sends those changes directly to the engine and logs `the sidecar <url> has no lease fence`. A previous-release router also sends role changes directly to the engine. Sidecar fencing activates once both routers and sidecars run this release. See [Engine-side fence](../concepts/router-failover.md#engine-side-fence).

If a standby can't read the lease holder's handoff version, it refuses the handoff and reports `no fresh handoff: incompatible handoff version` on `/ready`, preventing takeover. This occurs when the two releases share no handoff version. Upgrade such a pair together:

1. Stop the ingress of the fleet.
2. Stop both routers through their supervisor. After a `SIGKILL`, wait `--lease-ttl` seconds for the lease to expire.
3. Install the same release on both router hosts.
4. Start the first router, then the second.
5. Restore the ingress.

For the state of each router after the start, see [Checking fleet state](state.md#read-the-state-of-a-router).

### Attestation sidecars

A router refuses an attestation that isn't signed with its attestation key, and a previous-release router refuses signed attestations. For a fleet with `engine_contract` and manually started sidecars:

1. Stop the routers.
2. Confirm an attestation key file exists and `engine.attestation_key_path` in the fleet file specifies it, as in [Set the credentials](../deploy/manual.md#set-the-credentials).
3. Restart each sidecar on the new release with `--key-file` and `--attestation-url`. The sidecar loads attestation documents of schema version 1 and 2, so the engines keep running.
4. Start the routers of the new release.

`narwhal deploy` does both on SSH hosts and on Kubernetes.
