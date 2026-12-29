---
description: Fetch and verify model checkpoints from Hugging Face Hub, S3-compatible object storage, pre-staged host directories, and Kubernetes volumes.
type: guide
---

# Model storage

Narwhal verifies every checkpoint against SHA-256 digests before starting engines. Deployments can fetch checkpoints from Hugging Face Hub or S3-compatible object storage, or read pre-staged files on SSH hosts and Kubernetes volumes.

See [Engines and model](../reference/configuration/engines.md) for all schema fields and validation rules.

## Choose a model source

| Source | Supported targets | Fetching behavior |
| --- | --- | --- |
| `hf://<owner>/<name>` | SSH, Kubernetes | Downloads a pinned 40-character Git commit from Hugging Face Hub or a Hub mirror |
| `s3://<bucket>/<prefix>` | SSH, Kubernetes | Downloads every object under a bucket prefix from AWS S3 or an S3-compatible endpoint |
| Pre-staged directory | SSH, Kubernetes (`modelVolume`) | Reads files already present on engine hosts or mounted volumes |
| Workstation path or `host:<path>` (`spec.engines.model.fetch.source`) | SSH | Copies a local directory from the management workstation or stages files from an engine host path |
| Single `.gguf` file | vLLM (SSH, Kubernetes), llama.cpp (local) | Verifies `spec.engines.model.file` against `fileSha256` alongside a tokenizer directory |

## Integrity and digest pinning

| Field or variable | When required |
| --- | --- |
| `spec.engines.model.treeSha256` | Required on SSH fleets and whenever `spec.engines.model.fetch` is set. On Kubernetes without `fetch`, omitting `treeSha256` lets the first successful `discover` Job pin the mounted tree in `status.model.treeSha256`. |
| `spec.engines.model.fileSha256` | Required with `spec.engines.model.file` for single-file `.gguf` models. |
| `NARWHAL_MODEL_CONFIG_SHA256` | Optional launch input that verifies the SHA-256 digest of `config.json` during discovery. |

For `hf://` fetches, `revision` must be a full 40-character hexadecimal commit hash. Narwhal rejects branch and tag names.

## Hugging Face Hub (`hf://`)

### Automated fetch on SSH hosts

Pass an `hf://` URI to `narwhal deploy init`. For gated or private repositories, export your Hub token and pass the variable name to `--model-token-env`:

```bash
export HF_TOKEN=<your-hub-token>
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model hf://<owner>/<name> \
  --model-token-env HF_TOKEN
```

`narwhal deploy init` resolves the `main` commit SHA and downloads the checkpoint once to `runs/models` on the management workstation. It computes `treeSha256` and writes `modelToken` to the secrets file. During `narwhal deploy run`, the `model` stage copies files to `~/narwhal/models/<name>` on each engine host and skips hosts that already match.

### Automated fetch on Kubernetes

Set `spec.engines.model.fetch` with a 40-character `revision` and `treeSha256`. Add `tokenSecret` for private repositories and `endpoint` for an internal Hub mirror:

```yaml
spec:
  engines:
    model:
      name: served-model
      treeSha256: <64-hex-sha256>
      fetch:
        source: hf://<owner>/<name>
        revision: <40-hex-commit>
        endpoint: https://huggingface.co
        tokenSecret:
          name: model-token
          key: token
```

Only the `model` stage Job mounts the model volume read-write and reads `tokenSecret`. Engine pods mount the volume read-only at `/model`.

### Manual Hub download caveat

When pre-staging a Hugging Face repository onto hosts or a PersistentVolumeClaim manually, download directly into a real directory (`hf download <repo> --revision <commit> --local-dir <dir>`). Do not point Narwhal at a Hugging Face cache `snapshots/<revision>` directory, because its symlinks resolve outside the model directory.

## S3-compatible object storage (`s3://`)

Use `s3://<bucket>/<prefix>` for AWS S3 or an S3-compatible store such as MinIO, Ceph RGW, or Cloudflare R2.

### Credential format

Format S3 credentials as a colon-delimited string:

```text
<access key ID>:<secret access key>
```

Append `:<session token>` for temporary Security Token Service (STS) credentials. Store that string in the `--model-token-env` variable on SSH fleets or in `fetch.tokenSecret` on Kubernetes.

### Custom endpoints and regions

Set `fetch.endpoint` to an `https://` URL for non-AWS stores, and set `fetch.region` (default `us-east-1`) to the bucket's signing region:

```yaml
spec:
  engines:
    model:
      name: served-model
      treeSha256: <64-hex-sha256>
      fetch:
        source: s3://models-bucket/served-model/v1
        endpoint: https://s3.example.com
        region: us-east-1
        tokenSecret:
          name: s3-model-creds
          key: token
```

## Kubernetes model volumes

Every Kubernetes NarwhalFleet declares one volume source in `spec.engines.modelVolume`. The Helm chart allows only `persistentVolumeClaim` by default.

A cluster administrator can enable additional volume types in the chart values:

| Volume type | Helm chart values to enable | Behavior |
| --- | --- | --- |
| `persistentVolumeClaim` | Enabled by default | Claim in the fleet namespace, mounted read-only on engine pods |
| `hostPath` | `modelVolumeSources`, `modelHostPathPrefixes` | Existing node directory outside system, kubelet, and runtime paths. Runs one fetch Job per node when `fetch` is set |
| `nfs` | `modelVolumeSources`, `modelNfsServers`, `modelNfsPathPrefixes` | Exported NFS directory mounted across engine pods |
| `csi` | `modelVolumeSources`, `modelCsiDrivers` | Ephemeral Container Storage Interface (CSI) volume with optional `volumeAttributes` |

Never allow an NFS export that overlaps or contains `narwhal-state`, or a CSI driver that can reach `narwhal-state` storage, because `narwhal-state` stores every run's salt. See [Allow the model volume source](../deploy/helm-chart.md#allow-the-model-volume-source) for blocked `hostPath` system directories and Helm flags.

## Pre-staged directories on SSH hosts

To avoid copying weights over slow links from the management workstation, stage the checkpoint or mount shared storage at the same absolute path on every engine host. Keep `config.json` at the directory root, omit `:` and `,` from the path, and pass `--model <path>` to `narwhal deploy init`. See [Configure the checkpoint source](../deploy/ssh.md#configure-the-checkpoint-source).
