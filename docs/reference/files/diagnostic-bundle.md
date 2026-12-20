---
description: Files, manifest schema, source selection rules, and redaction policy for narwhal.diagnostic-bundle.
type: reference
---

# Diagnostic bundle

`narwhal diagnostics collect` saves redacted router responses and run files into a new directory. Start with `manifest.json`: `status` indicates whether every source was collected, and each `sources` entry lists the source, outcome, and saved redacted filename. For usage steps, see [Collecting diagnostics](../../operate/diagnostics.md). For flags, see [`narwhal`](../cli/narwhal.md).

## Files

The command creates the `--out` directory with mode `0700`. The directory must not exist and its parent must. Every file in it has mode `0600`.

| File | Content |
| --- | --- |
| `manifest.json` | The `narwhal.diagnostic-bundle` document. See [Manifest](#manifest). |
| `<nnnn>-artifact.json` | Redacted copy of a source file whose name ends in `.json`. |
| `<nnnn>-artifact.txt` | Redacted copy of any other source file. |
| `<nnnn>-health.json`, `<nnnn>-ready.json`, `<nnnn>-state.json`, `<nnnn>-lifecycle.json` | Redacted responses of `/health`, `/ready`, `/narwhal/state` and `/narwhal/lifecycle`. |
| `<nnnn>-metrics.txt` | Redacted response of `/metrics`. |

`<nnnn>` is the four-digit index of the source in the manifest's `sources` list. Files come first, in selection order, then the five router responses.

Every saved file is redacted, along with the manifest's `source`, `error`, and `content_type` fields. Redaction always strips credentials, and also strips request and response content unless `policy.include_request_content` is `true`. Credential files are never copied. Before sharing a bundle, check that policy flag and review the saved files against [Redaction](#redaction), since rules only match known secrets and credential patterns. `collect` does not redact host names, addresses, or commands, so inspect for those too.

The command sends each router request with `x-narwhal-diagnostic: true` so standby routers still return their own documents. It does not follow redirects or read proxy environment variables.

## Manifest

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | string | `narwhal.diagnostic-bundle`. |
| `schema_version` | integer | `1`. |
| `started_at`, `finished_at` | string | Start and end of the collection, ISO 8601 in UTC. |
| `elapsed_s` | float | Duration of the collection in seconds. |
| `status` | string | `success` when every source has status `ok`, `partial` otherwise. |
| `package.name` | string | `narwhal-inference`. |
| `package.version` | string | Narwhal version that collected the bundle. |
| `package.source` | string | `sha256:` digest of the package source. |
| `policy.include_request_content` | boolean | Value of `--include-request-content`. |
| `policy.credential_files` | string | `excluded`. |
| `policy.max_source_bytes` | integer | Value of `--max-source-bytes`. |
| `policy.source_timeout_s` | float | Value of `--source-timeout`. |
| `policy.overall_timeout_s` | float | Value of `--timeout`. |
| `sources` | list | One row for each source. |

Each row of `sources` has these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `source` | string | Redacted absolute file path or router route URL. |
| `kind` | string | `artifact` for a file, `http` for a router response, or `selection` for a failed read of `lifecycle.json` under `--instance`. |
| `collected_at` | string | Read timestamp, ISO 8601 in UTC. |
| `status` | string | Outcome. See the `status` values table below. |
| `error` | string | Redacted failure cause, when recorded. |
| `file` | string | Saved filename inside the bundle. |
| `bytes` | integer | Size of the saved redacted file. |
| `sha256` | string | SHA-256 of the saved redacted file. |
| `source_bytes` | integer | Bytes read from the source. |
| `source_mtime_ns` | integer | Source file modification time in nanoseconds. |
| `source_sha256` | string | Source file SHA-256 before redaction. Omitted for truncated files. |
| `http_status` | integer | HTTP status code from a router response. |
| `content_type` | string | Content type from a router response. |

| `status` | Meaning |
| --- | --- |
| `ok` | The source was read in full and saved. |
| `truncated` | The source passed the byte limit. The bundle has its first bytes. |
| `excluded` | The inclusion policy excludes the file. |
| `timeout` | The source or the whole collection passed its time limit. |
| `http_error` | The router returned a status outside 2xx. The bundle has the body. |
| `error` | The read failed. |
| `write_error` | The bundle file could not be written. |

The command exits with status 0 for a `success` bundle and 3 for a `partial` one. It exits with status 2 without writing a manifest when an option is invalid, `--out` exists, or its parent is missing. It exits with status 4 on other file system errors.

## Selected files

| Option | Files |
| --- | --- |
| `--fleet` | The fleet file. |
| `--instance` | `instance.json`, `lifecycle.json`, and `fleet.json` from the directory, plus files from the run named in `lifecycle.json`'s `run` field. That run must sit inside the directory. |
| `--run` | The files of the run directory in the next list. |
| `--artifact` | The named file. |

From a run directory, the command collects `fleet.json`, `profiles.json`, `teardown.json` and `router-state.json` when they exist, and the files that match these patterns:

```text
*.log  *.stdout  *.stderr  *.command.json  *.stage.json
engine-*/*.json  engine-*/*.log  engine-*/*.stdout  engine-*/*.stderr
verify-*/*.json  verify-*/*.log  verify-*/*.stdout  verify-*/*.stderr
deployment-status.json  run.json  launch/run.json
stages/**/*.json  stages/**/*.log  stages/**/*.stdout  stages/**/*.stderr
launch/stages/**/*.json  launch/stages/**/*.log  launch/stages/**/*.stdout  launch/stages/**/*.stderr
```

Pass `--include-request-content` to also collect `journal.jsonl` and its rotated copy `journal.jsonl.1`.

The command reads only regular files and does not follow symbolic links. It reads at most `--max-source-bytes` per source, keeping the leading bytes of larger files.

It skips credential files matching any of these names:

- A name whose stem ends in `-secrets`
- `.env`, a name that starts with `.env.`, or a name with the suffix `.env`, `.pem`, `.key`, `.p12` or `.pfx`
- `id_rsa`, `id_ed25519`, `authorized_keys`, `credentials`, `credentials.json` or `credential.json`

By default (without `--include-request-content`), `collect` excludes `journal.jsonl`, `journal.jsonl.1`, and `completion.json`.

## Redaction

Redaction replaces each removed value with `[REDACTED]`. It runs on every saved file and on the manifest's `source`, `error`, and `content_type` fields.

`collect` gathers known secrets first:

- Values of environment variables containing `KEY`, `TOKEN`, `PASSWORD`, `PASSWD`, `SECRET`, `CREDENTIAL`, or `AUTHORIZATION`.
- In each selected JSON file, string values of credential fields and values of environment variables referenced by fields ending in `_env`.

A credential field is named, or ends after `_` or `-` in, `password`, `passwords`, `passwd`, `secret`, `token`, `api_key`, `authorization`, `private_key`, `credential`, `credentials`, `access_key`, or `engine_key`. Camel-case names match on their last word.

In a JSON source, the command then:

- Replaces the value of every credential field
- Keeps a string field that ends in `_env`, whose value is a variable name
- Replaces the list item that follows a `--<credential field>` option
- Applies the text rules to every other string

In text, it removes:

- Each known secret
- The user and password of an `http` or `https` URL
- The value after `Bearer` and after `Basic`
- The value of an `api_key`, `api-key`, `apikey`, `token`, `password`, `secret` or `credential` query parameter
- The value of an assignment whose name ends in `key`, `token`, `password`, `passwd`, `secret`, `credential` or `authorization`, except a decimal number
- Everything from the first credential word followed by `:` or `=` to the end of the string

A source that is not one JSON document is redacted line by line. Lines that parse as JSON follow the JSON rules. For any other line, `collect` cuts the line and drops the rest of the source at the first credential word followed by `:` or `=`. `collect` applies the same cutoff to excluded request content.

### Request content

Without `--include-request-content`, the command also removes request and response content:

- The value of every field named `messages`, `prompt`, `content`, `completion`, `request_body`, `response_body`, `text`, `input` or `output`
- In text, everything from one of those names followed by `:` or `=` to the end of the string

For how Narwhal handles credentials elsewhere, see [Security model](../../concepts/security.md).
