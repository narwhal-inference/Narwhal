---
description: Verify release manifest, image, chart, and package signatures, pin a release in a fleet, and deploy custom images.
type: guide
---

# Verifying a release

Before deploying, verify the release manifest against its signature bundle, then verify images and the Helm chart against the digests listed in the manifest. Pin the verified manifest's SHA-256 in your fleet file. To run self-built images, skip to [Deploy custom images](#deploy-custom-images).

See [Release manifest](../reference/files/release-manifest.md) for manifest fields, [`narwhal deploy`](../reference/cli/deploy.md) for CLI flags, and [Upgrading a fleet](../operate/upgrade.md) for upgrading running fleets.

## Prerequisites

- Complete [Get started](../get-started/index.md) on the workstation with the Narwhal version you plan to deploy.
- Install cosign v3 on the workstation. On SSH hosts, `narwhal deploy` runs `cosign verify-blob` and stops if `cosign` is missing from `PATH`.
- Install the GitHub CLI `gh` to download release artifacts and verify build provenance.

## Release artifacts

Each GitHub release ships the Python wheel, source archive, release manifest (`narwhal-release-manifest.json`), signature bundle (`narwhal-release-manifest.json.sigstore.json`), and build provenance bundle (`narwhal-inference.intoto.jsonl`). The manifest lists every release image by digest:

| Entry | Image |
| --- | --- |
| `images.narwhal` | The Narwhal image, `ghcr.io/narwhal-inference/narwhal` |
| `images.narwhal-host` | The host image, `ghcr.io/narwhal-inference/narwhal-host` |
| `images.haproxy`, `images.prometheus`, `images.grafana`, `images.grafana-image-renderer` | Upstream images used by the release |
| `engines.<backend>` | Tested engine image for each supported backend |
| `charts.narwhal` | The Helm chart, `oci://ghcr.io/narwhal-inference/charts/narwhal` at the release version |

The release workflow signs both Narwhal images, the chart, and the manifest with keyless `cosign`, and attaches an SPDX SBOM and build provenance attestation to each Narwhal image. It also publishes build provenance and SPDX SBOM attestations for both Python distributions on GitHub and PyPI.

## Verify the release manually

### Download the manifest and its bundle

Download both files into one directory, replacing `<version>` with the release version:

```bash
gh release download v<version> --repo narwhal-inference/Narwhal --pattern 'narwhal-release-manifest.json*'
```

### Verify the manifest

`cosign verify-blob` checks the manifest against its bundle and against the identity of the release workflow:

```bash
cosign verify-blob narwhal-release-manifest.json \
  --bundle narwhal-release-manifest.json.sigstore.json \
  --certificate-identity-regexp '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

`narwhal deploy` runs the same check on SSH hosts. `cosign` fetches Sigstore's trusted root over HTTPS.

Once verification succeeds, print the manifest's SHA-256:

```bash
sha256sum narwhal-release-manifest.json
```

Set `spec.release.version` and `spec.release.manifestSha256` to the verified release version and manifest digest. The deployment commands and the Kubernetes controller validate both values against the release manifest:

```yaml
spec:
  release:
    version: <version>
    manifestSha256: <sha256 of the manifest>
```

On SSH hosts, `narwhal deploy init` writes both fields from the manifest. See [Pin the release in a fleet](#pin-the-release-in-a-fleet).

### Verify the images and the chart

Read an image or chart digest from the verified manifest and verify its signature with the same identity flags. For the Narwhal image:

```bash
cosign verify ghcr.io/narwhal-inference/narwhal@sha256:<digest> \
  --certificate-identity-regexp '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Repeat for `ghcr.io/narwhal-inference/narwhal-host@sha256:<digest>` and `ghcr.io/narwhal-inference/charts/narwhal@sha256:<digest>`.

Use `cosign verify-attestation` with the same identity flags to check a Narwhal image's SBOM:

```bash
cosign verify-attestation --type spdxjson ghcr.io/narwhal-inference/narwhal@sha256:<digest> \
  --certificate-identity-regexp '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Use `gh attestation verify` to check build provenance against the release workflow identity:

```bash
gh attestation verify oci://ghcr.io/narwhal-inference/narwhal@sha256:<digest> --repo narwhal-inference/Narwhal \
  --cert-identity-regex '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$'
```

### Verify the wheel and the source archive

Both the wheel and source archive include SLSA build provenance and an SPDX SBOM. The SBOM records packages installed with `constraints-dev.txt` on CPython 3.12, so a plain `pip install` may resolve different versions. Download both artifacts from the GitHub release:

```bash
gh release download v<version> --repo narwhal-inference/Narwhal --pattern 'narwhal_inference-*'
```

Check the build provenance and the SBOM of the wheel:

```bash
gh attestation verify narwhal_inference-<version>-py3-none-any.whl --repo narwhal-inference/Narwhal \
  --cert-identity-regex '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$'
gh attestation verify narwhal_inference-<version>-py3-none-any.whl --repo narwhal-inference/Narwhal \
  --cert-identity-regex '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --predicate-type https://spdx.dev/Document/v2.3
```

Repeat both commands for `narwhal_inference-<version>.tar.gz`. PyPI publishes its own publish attestation for each file at `https://pypi.org/integrity/narwhal-inference/<version>/<file>/provenance`.

### Verify the distributions against the provenance file

`narwhal-inference.intoto.jsonl` bundles the signed build provenance for both the wheel and source archive into one Sigstore bundle. Passing `--bundle` tells `gh attestation verify` to read this local file instead of querying GitHub. Download it alongside the distributions:

```bash
gh release download v<version> --repo narwhal-inference/Narwhal --pattern narwhal-inference.intoto.jsonl
```

Check the wheel against the file:

```bash
gh attestation verify narwhal_inference-<version>-py3-none-any.whl --repo narwhal-inference/Narwhal \
  --cert-identity-regex '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --bundle narwhal-inference.intoto.jsonl
```

Repeat the command for `narwhal_inference-<version>.tar.gz`. The command fails if the file's SHA-256 is missing from the provenance bundle.

## Pin the release in a fleet

Pin a release under `spec.release` using its `version` and the manifest SHA-256 from [Verify the manifest](#verify-the-manifest). See [NarwhalFleet](../reference/configuration/narwhalfleet.md) for both fields.

### On SSH hosts

`narwhal deploy init` reads and verifies the manifest signature. Without a release flag, it downloads the manifest and bundle matching the installed Narwhal version from GitHub. The manifest version must match the installed version.

Pass your verified local copy with `--release-manifest`:

```bash
narwhal deploy init --hosts deploy@host-a,deploy@host-b --known-hosts ssh.known_hosts --model /srv/models/checkpoint --release-manifest narwhal-release-manifest.json
```

`init` expects the bundle at `narwhal-release-manifest.json.sigstore.json` next to the manifest and exits if it is missing. See [Deploying to SSH hosts](ssh.md) for other flags.

`plan` and `run` re-verify the manifest, stopping if its SHA-256 differs from `spec.release.manifestSha256`, its version differs from `spec.release.version`, or `cosign` rejects its signature. Pass `--release-manifest` to both commands to avoid downloading it again:

```bash
narwhal deploy plan --release-manifest narwhal-release-manifest.json
```

On each host, deployment pulls every release image needed for that host's roles by manifest reference and compares Docker's reported image ID against the manifest ID for that platform. If a host already has a different image under that reference, the check fails. Remove that image and rerun.

If `spec.images.haproxy` differs from the manifest's HAProxy image, `plan` and `run` report the mismatch and exit.

### On Kubernetes

The controller reads the manifest from the chart value `releaseManifest`. Add this flag to `helm install` or `helm upgrade` in [Helm chart installation](helm-chart.md):

```bash
--set-file releaseManifest=narwhal-release-manifest.json
```

The controller rejects a fleet setting `spec.release` until `releaseManifest`'s SHA-256 matches `spec.release.manifestSha256`. It also rejects mismatched digests on the chart's Narwhal, Prometheus, or Grafana images. When a fleet omits an image override, the controller uses the manifest's HAProxy, host, and engine images.

`plan` and `run` skip manifest signature checks on Kubernetes, so verify the manifest manually before installing.

## Deploy custom images

Self-written manifests aren't signed by the release workflow. Pass `--skip-signature-check` with `--release-manifest` on SSH hosts. SHA-256 and version checks still run.

### Build and push the images

Build both images from a repo checkout matching your workstation's version. The default `Dockerfile` target builds the Narwhal image, and `host` builds the host image:

```bash
docker build --target narwhal --tag <registry>/narwhal:<version> .
docker build --target host --tag <registry>/narwhal-host:<version> .
docker push <registry>/narwhal:<version>
docker push <registry>/narwhal-host:<version>
```

Every engine host and cluster node must be able to pull from `<registry>`.

### Write the manifest

Start from the published manifest matching your workstation version (see [Download the manifest and its bundle](#download-the-manifest-and-its-bundle)) to keep upstream images, tested engine images, and the chart. Replace `images.narwhal` and `images.narwhal-host` with your images. See [Release manifest](../reference/files/release-manifest.md).

Inspect the pushed image manifest using the digest printed by `docker push`:

```bash
docker buildx imagetools inspect <registry>/narwhal@sha256:<digest> --raw
```

For an image index, each `manifests` entry lists a platform and manifest digest. Re-run the command with that digest to read the platform's image ID from `config.digest`. For a single-platform manifest, `config.digest` is the image ID for its `<os>/<architecture>` platform.

Print the edited manifest's SHA-256 to use as `spec.release.manifestSha256`:

```bash
sha256sum narwhal-release-manifest.json
```

### Deploy with the manifest

Pass the manifest and `--skip-signature-check` to `init`, `plan`, and `run`:

!!! warning

    `--skip-signature-check` disables the only check tying the manifest to the release workflow. Use it only for manifests you built from your own images.

```bash
narwhal deploy run --release-manifest narwhal-release-manifest.json --skip-signature-check
```

Each command logs that signature verification is disabled. When `init` generates a fleet file from such a manifest, its header includes the `plan` command with both flags.

On Kubernetes, set `images.narwhal` and `images.host` to your images by registry digest and pass `--set-file releaseManifest=`. See [Helm chart values](../reference/configuration/helm-values.md).

### Build an engine image for GGUF models

`deploy/vllm-gguf` builds a vLLM 0.30.0 engine image with the vLLM GGUF plugin. Build it on Linux x86-64 with Docker and network access:

```bash
docker build --progress=plain -t narwhal-vllm-gguf:0.30.0 deploy/vllm-gguf
```

The build fails if installed packages or plugin sources differ from the pins in the `Dockerfile`.

Copy the image to every engine host and print its ID, replacing `<engine-host>` with each SSH destination:

```bash
docker save narwhal-vllm-gguf:0.30.0 | ssh <engine-host> docker load
ssh <engine-host> "docker image inspect --format '{{.Id}}' narwhal-vllm-gguf:0.30.0"
```

Every host must print the same image ID. On SSH hosts, set `spec.engines.image` to that ID. See [Engines and model](../reference/configuration/engines.md).
