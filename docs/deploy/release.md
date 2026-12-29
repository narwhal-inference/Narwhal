---
description: Verify release manifest, image, chart, and package signatures, pin a release in a fleet, and deploy custom images.
type: guide
---

# Verifying a release

Verify the release manifest against its Sigstore signature bundle, then verify container images and the Helm chart against the manifest digests. Pin the verified manifest SHA-256 in your fleet file. To deploy self-built images, skip to [Deploy custom images](#deploy-custom-images).

See [Release manifest](../reference/files/release-manifest.md) for manifest fields, [`narwhal deploy`](../reference/cli/deploy.md) for CLI flags, and [Upgrading a fleet](../operate/upgrade.md) for fleet upgrades.

## Prerequisites

- Install the target Narwhal version on the management workstation (see [Get started](../get-started/index.md)).
- Install cosign v3 on the workstation and allow HTTPS access to Sigstore's trusted root. On SSH hosts, `narwhal deploy` runs `cosign verify-blob` and exits if `cosign` is missing from `PATH`.
- Install the GitHub CLI (`gh`) to download release assets and verify build provenance.

## Release artifacts

Each GitHub release publishes the Python wheel, source archive, release manifest (`narwhal-release-manifest.json`), signature bundle (`narwhal-release-manifest.json.sigstore.json`), and build provenance bundle (`narwhal-inference.intoto.jsonl`). The manifest pins every release image and chart by digest:

| Entry | Image or chart |
| --- | --- |
| `images.narwhal` | Narwhal image, `ghcr.io/narwhal-inference/narwhal` |
| `images.narwhal-host` | Host image, `ghcr.io/narwhal-inference/narwhal-host` |
| `images.haproxy`, `images.prometheus`, `images.grafana`, `images.grafana-image-renderer` | Upstream images used by the release |
| `engines.<backend>` | Tested engine image for each supported backend |
| `charts.narwhal` | Helm chart, `oci://ghcr.io/narwhal-inference/charts/narwhal` at the release version |

The release workflow signs both Narwhal images, the Helm chart, and the manifest with keyless `cosign`. It attaches an SPDX SBOM and build provenance attestation to each Narwhal image. It also publishes build provenance and SPDX SBOM attestations for the wheel and source archive on GitHub and PyPI.

## Verify the release manually

### Download the manifest and its bundle

Download both files into one directory. Replace `<version>` with the release version:

```bash
gh release download v<version> --repo narwhal-inference/Narwhal --pattern 'narwhal-release-manifest.json*'
```

### Verify the manifest

Verify the manifest against its bundle and the release workflow identity:

```bash
cosign verify-blob narwhal-release-manifest.json \
  --bundle narwhal-release-manifest.json.sigstore.json \
  --certificate-identity-regexp '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

After verification succeeds, compute the manifest SHA-256 for [Pin the release in a fleet](#pin-the-release-in-a-fleet):

```bash
sha256sum narwhal-release-manifest.json
```

### Verify the images and the chart

Read each image or chart digest from the verified manifest and check its signature with the same identity flags. For the Narwhal image:

```bash
cosign verify ghcr.io/narwhal-inference/narwhal@sha256:<digest> \
  --certificate-identity-regexp '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Repeat for `ghcr.io/narwhal-inference/narwhal-host@sha256:<digest>` and `ghcr.io/narwhal-inference/charts/narwhal@sha256:<digest>`.

Verify a Narwhal image's SPDX SBOM with `cosign verify-attestation`:

```bash
cosign verify-attestation --type spdxjson ghcr.io/narwhal-inference/narwhal@sha256:<digest> \
  --certificate-identity-regexp '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Verify build provenance with `gh attestation verify`:

```bash
gh attestation verify oci://ghcr.io/narwhal-inference/narwhal@sha256:<digest> --repo narwhal-inference/Narwhal \
  --cert-identity-regex '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$'
```

### Verify the wheel and the source archive

The distribution SBOM records packages resolved with `constraints-dev.txt` on CPython 3.12, so an unconstrained `pip install` may resolve different dependency versions. Download both Python distributions from the GitHub release:

```bash
gh release download v<version> --repo narwhal-inference/Narwhal --pattern 'narwhal_inference-*'
```

Verify the wheel's build provenance and SBOM:

```bash
gh attestation verify narwhal_inference-<version>-py3-none-any.whl --repo narwhal-inference/Narwhal \
  --cert-identity-regex '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$'
gh attestation verify narwhal_inference-<version>-py3-none-any.whl --repo narwhal-inference/Narwhal \
  --cert-identity-regex '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --predicate-type https://spdx.dev/Document/v2.3
```

Repeat both commands for `narwhal_inference-<version>.tar.gz`. PyPI publishes its own attestation for each file at `https://pypi.org/integrity/narwhal-inference/<version>/<file>/provenance`.

### Verify the distributions against the provenance file

To verify distribution build provenance against a local Sigstore bundle instead of querying GitHub, download `narwhal-inference.intoto.jsonl`:

```bash
gh release download v<version> --repo narwhal-inference/Narwhal --pattern narwhal-inference.intoto.jsonl
```

Pass `--bundle` to verify the wheel against the local file:

```bash
gh attestation verify narwhal_inference-<version>-py3-none-any.whl --repo narwhal-inference/Narwhal \
  --cert-identity-regex '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --bundle narwhal-inference.intoto.jsonl
```

Repeat for `narwhal_inference-<version>.tar.gz`. `gh attestation verify` fails if the artifact's SHA-256 is absent from the bundle.

## Pin the release in a fleet

Set `spec.release.version` and `spec.release.manifestSha256` in your fleet file using the verified version and manifest digest from [Verify the manifest](#verify-the-manifest). `narwhal deploy` and the Kubernetes controller validate both fields against the release manifest. See [NarwhalFleet](../reference/configuration/narwhalfleet.md).

```yaml
spec:
  release:
    version: <version>
    manifestSha256: <sha256 of the manifest>
```

### On SSH hosts

By default, `narwhal deploy init` downloads the manifest and bundle matching your installed Narwhal version from GitHub, verifies the signature with `cosign`, and writes `spec.release`. The manifest version must match the installed Narwhal version.

To use your verified local copy instead, pass `--release-manifest` with `narwhal-release-manifest.json.sigstore.json` in the same directory:

```bash
narwhal deploy init --hosts deploy@host-a,deploy@host-b --known-hosts ssh.known_hosts --model /srv/models/checkpoint --release-manifest narwhal-release-manifest.json
```

See [Deploying to SSH hosts](ssh.md) for the remaining `init` flags.

`plan` and `run` re-verify the manifest signature and exit if the manifest version or SHA-256 differs from `spec.release`. Pass `--release-manifest` to `plan` and `run` to reuse your local file:

```bash
narwhal deploy plan --release-manifest narwhal-release-manifest.json
```

On each host, Narwhal pulls missing release images by manifest digest and compares Docker's local image ID against the platform image ID in the manifest. If a host already holds a different image under that reference, remove the conflicting image and rerun. If `spec.images.haproxy` differs from the manifest's HAProxy image, `plan` and `run` report the mismatch and exit.

### On Kubernetes

Pass the verified manifest to the controller via the `releaseManifest` Helm value during `helm install` or `helm upgrade` (see [Helm chart installation](helm-chart.md)):

```bash
--set-file releaseManifest=narwhal-release-manifest.json
```

The controller rejects any fleet setting `spec.release` until `releaseManifest` matches `spec.release.manifestSha256`. It also rejects mismatched digests on the chart's Narwhal, Prometheus, or Grafana images. When a fleet omits an image override, the controller uses the HAProxy, host, and engine images from the manifest.

`plan` and `run` do not verify manifest signatures for `--target kubernetes`, so run `cosign verify-blob` manually before installing the chart.

## Deploy custom images

Custom manifests are not signed by the release workflow. On SSH hosts, pass `--skip-signature-check` with `--release-manifest`. `narwhal deploy` still checks `spec.release.version` and `spec.release.manifestSha256`.

### Build and push the images

Build both images from a repository checkout matching your workstation's Narwhal version. Target `narwhal` (the default) builds the Narwhal image, and `host` builds the host image:

```bash
docker build --target narwhal --tag <registry>/narwhal:<version> .
docker build --target host --tag <registry>/narwhal-host:<version> .
docker push <registry>/narwhal:<version>
docker push <registry>/narwhal-host:<version>
```

Every SSH host or Kubernetes node must be able to pull from `<registry>`.

### Write the manifest

Start from the published manifest for your version (see [Download the manifest and its bundle](#download-the-manifest-and-its-bundle)). Keep its upstream images, tested engine images, and Helm chart entry. Update `images.narwhal` and `images.narwhal-host` with your pushed image references and platform image IDs. See [Release manifest](../reference/files/release-manifest.md).

Inspect each pushed image manifest using the digest printed by `docker push`:

```bash
docker buildx imagetools inspect <registry>/narwhal@sha256:<digest> --raw
```

For a single-platform manifest, `config.digest` is the image ID for its `<os>/<architecture>` platform. For a multi-platform image index, rerun the command with each entry's digest under `manifests` to read its platform `config.digest`.

Compute the edited manifest's SHA-256 for `spec.release.manifestSha256`:

```bash
sha256sum narwhal-release-manifest.json
```

### Deploy with the manifest

Pass `--release-manifest` and `--skip-signature-check` to `init`, `plan`, and `run`:

!!! warning

    `--skip-signature-check` disables the only check tying the manifest to the release workflow. Use it only for manifests you built from your own images.

```bash
narwhal deploy run --release-manifest narwhal-release-manifest.json --skip-signature-check
```

Each command logs that `--skip-signature-check` bypassed signature verification, and `init` includes both flags in the generated fleet file's header comment.

On Kubernetes, set `images.narwhal` and `images.host` to your images by registry digest and pass `--set-file releaseManifest=narwhal-release-manifest.json`. See [Helm chart values](../reference/configuration/helm-values.md).

### Build an engine image for GGUF models

`deploy/vllm-gguf` builds a vLLM 0.30.0 engine image with the vLLM GGUF plugin. Build it on x86-64 Linux with Docker and network access:

```bash
docker build --progress=plain -t narwhal-vllm-gguf:0.30.0 deploy/vllm-gguf
```

The Docker build fails if any installed package or plugin source differs from the `Dockerfile` pins.

Load the image onto every SSH engine host and print its image ID. Replace `<engine-host>` with each SSH destination:

```bash
docker save narwhal-vllm-gguf:0.30.0 | ssh <engine-host> docker load
ssh <engine-host> "docker image inspect --format '{{.Id}}' narwhal-vllm-gguf:0.30.0"
```

Confirm every host prints the same image ID, then set `spec.engines.image` to that ID. See [Engines and model](../reference/configuration/engines.md).
