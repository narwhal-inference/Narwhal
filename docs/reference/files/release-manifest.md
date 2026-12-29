---
description: Fields, validation checks, and Sigstore signature verification for narwhal.release-manifest.
type: reference
---

# Release manifest

A release manifest pins the container images and Helm chart for one Narwhal release by digest. `narwhal deploy` reads the manifest to pull and verify fleet images. For manual verification procedures, see [Verifying a release](../../deploy/release.md).

| | |
| --- | --- |
| Schema | `narwhal.release-manifest`, version 1 |
| File name | `narwhal-release-manifest.json` |
| Signature bundle | `narwhal-release-manifest.json.sigstore.json` |
| Published at | `https://github.com/narwhal-inference/Narwhal/releases/download/v<version>/` |
| Size limit | 1 MiB for the manifest and 1 MiB for the bundle |

`narwhal deploy plan` and `narwhal deploy run` fetch the manifest over HTTPS from the GitHub release matching `spec.release.version`, or read a local file passed to `--release-manifest`. `narwhal deploy` rejects redirects to non-HTTPS URLs. On Kubernetes, the controller reads the manifest from the `releaseManifest` chart value.

<a id="from-a-digest-to-its-checks"></a>

## Verification chain

Each image entry records an index or manifest digest plus per-platform digests and image IDs:

```json
"narwhal": {
  "reference": "ghcr.io/narwhal-inference/narwhal@sha256:<digest>",
  "digest": "sha256:<digest>",
  "platforms": {
    "linux/amd64": {
      "manifest": "sha256:<platform manifest>",
      "image_id": "sha256:<image ID>"
    }
  }
}
```

Narwhal and operators verify four values from the manifest file down to the pulled image on each host:

| Value | Checked against | Verified by |
| --- | --- | --- |
| Manifest file SHA-256 | `spec.release.manifestSha256` on the fleet | `narwhal deploy plan`, `narwhal deploy run`, and the controller. See [Checks](#checks). |
| Manifest file | Sigstore signature bundle | `cosign verify-blob`. See [Signature](#signature). |
| `reference` | Registry image signature | `cosign verify`, run manually. See [Verify the images and the chart](../../deploy/release.md#verify-the-images-and-the-chart). |
| `digest` or platform `image_id` | Local pulled image ID from `docker image inspect` | The `images` stage on SSH hosts. |

## Fields

| Field | Required | Type | Meaning |
| --- | --- | --- | --- |
| `schema` | yes | string | `narwhal.release-manifest`. |
| `schema_version` | yes | integer | `1`. |
| `version` | yes | string | Release version (`MAJOR.MINOR.PATCH`). |
| `images` | yes | object | The six release images, keyed by name. |
| `engines` | no | object | Tested engine image per backend, keyed by backend name. |
| `charts` | yes | object | Release charts, keyed by name (`narwhal` is the only allowed key). |

Readers reject any unknown top-level field.

`images` must contain exactly these six keys:

| Name | Image |
| --- | --- |
| `narwhal` | Narwhal image used by the Helm chart. |
| `narwhal-host` | Host tooling image that runs deployment stages on SSH hosts. |
| `haproxy` | HAProxy load balancer. |
| `prometheus` | Prometheus. |
| `grafana` | Grafana. |
| `grafana-image-renderer` | Grafana image renderer. |

Each entry in `images` and `engines` contains only these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `reference` | string | `<repository>@sha256:<64 hex digits>`, where the digest equals `digest`. |
| `digest` | string | `sha256:` digest of the image index or manifest. |
| `platforms` | object | At least one platform entry, keyed by `<os>/<arch>` or `<os>/<arch>/<variant>`. |
| `platforms.<platform>.manifest` | string | `sha256:` digest of that platform's image manifest. |
| `platforms.<platform>.image_id` | string | `sha256:` image ID for that platform. |

A host satisfies an image pin when its local image ID matches `digest` or the host platform's `image_id`.

Each key in `engines` is a backend name starting with a lowercase letter followed by up to 62 lowercase letters, digits, or hyphens.

Each entry in `charts` contains only these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `reference` | string | `oci://<registry>/<name>:<tag>`, where `<name>` matches the key and `<tag>` matches `version`. |
| `digest` | string | `sha256:` digest of the chart artifact. |

## Checks

A `NarwhalFleet` pins its release manifest in `spec.release` (see [NarwhalFleet](../configuration/narwhalfleet.md)). `narwhal deploy plan` and `narwhal deploy run` run five checks in order and stop at the first failure:

1. If `--release` is set, it equals `spec.release.version`.
2. The manifest's SHA-256 digest equals `spec.release.manifestSha256`.
3. The JSON parses and satisfies the field schema above.
4. `version` equals `spec.release.version`.
5. On the SSH target only, Cosign verifies the Sigstore signature.

If `spec.release` is unset when you pass a manifest on the command line, the command stops and prints the `version` and `manifestSha256` values to configure.

For SSH hosts, `narwhal deploy init` loads the manifest for `--release` (or the installed Narwhal version) and fails if that version differs from the installed package. It then verifies the signature and writes `spec.release` into the fleet file.

On Kubernetes, the controller runs checks 2 through 4 against `releaseManifest`. For controller image checks, see [Verifying a release](../../deploy/release.md).

## Signature

When you pass `--release-manifest FILE`, `narwhal deploy` reads the Sigstore bundle from `FILE.sigstore.json` next to `FILE`. Otherwise it downloads the bundle from the same GitHub release.

The command copies both files to a private temporary directory and runs `cosign` from `PATH` with a 120-second timeout:

```bash
cosign verify-blob narwhal-release-manifest.json \
  --bundle narwhal-release-manifest.json.sigstore.json \
  --certificate-identity-regexp '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Verification passes when `cosign` exits with status `0`. The signing certificate must come from the GitHub Actions OpenID Connect (OIDC) issuer for the `release.yml` workflow on `main` in the Narwhal repository.

`--skip-signature-check` applies only to the SSH target and requires `--release-manifest`. When set, `init`, `plan`, and `run` skip Cosign verification and print a notice. The `spec.release.manifestSha256` digest check still applies.
