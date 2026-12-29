---
description: Files, manifest schema, source selection rules, and redaction policy for narwhal.diagnostic-bundle.
type: reference
---

# Diagnostic bundle

`narwhal diagnostics collect` gathers router responses and local deployment files, redacts credentials and request content, and writes the bundle into `--out`. Inspect `manifest.json` first: `status` reports whether every source succeeded, and `sources` maps each input path or URL to its outcome and saved filename. For usage steps, see [Collecting diagnostics](../../operate/diagnostics.md). For CLI flags, see [`narwhal`](../cli/narwhal.md).

## Files

`collect` creates `--out` with mode `0700` (`--out` must not exist, and its parent directory must exist) and writes every file inside with mode `0600`.

| File | Content |
| --- | --- |
| `manifest.json` | The `narwhal.diagnostic-bundle` manifest. See [Manifest](#manifest). |
| `<nnnn>-artifact.json` | Redacted copy of a source file ending in `.json`. |
| `<nnnn>-artifact.txt` | Redacted copy of any non-JSON source file. |
| `<nnnn>-health.json`, `<nnnn>-ready.json`, `<nnnn>-state.json`, `<nnnn>-lifecycle.json` | Redacted responses from `/health`, `/ready`, `/narwhal/state`, and `/narwhal/lifecycle`. |
| `<nnnn>-metrics.txt` | Redacted response from `/metrics`. |

`<nnnn>` is the zero-padded four-digit index into `sources` in `manifest.json`. Selected local files come first in selection order, followed by the five router responses.

`collect` sends `x-narwhal-diagnostic: true` on router requests so standby routers return their own documents. It ignores proxy environment variables and does not follow redirects.

Before sharing a bundle, check `policy.include_request_content` in `manifest.json` and review the saved files against [Redaction](#redaction). Pattern rules only match known secret formats, and `collect` does not redact hostnames, IP addresses, or command lines.

## Manifest

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | string | `narwhal.diagnostic-bundle`. |
| `schema_version` | integer | `1`. |
| `started_at`, `finished_at` | string | Collection start and end timestamps (ISO 8601 UTC). |
| `elapsed_s` | float | Collection duration in seconds. |
| `status` | string | `success` when every source has status `ok`, `partial` otherwise. |
| `package.name` | string | `narwhal-inference`. |
| `package.version` | string | Narwhal version that collected the bundle. |
| `package.source` | string | `sha256:` digest of the package source. |
| `policy.include_request_content` | boolean | Value of `--include-request-content`. |
| `policy.credential_files` | string | `excluded`. |
| `policy.max_source_bytes` | integer | Value of `--max-source-bytes`. |
| `policy.source_timeout_s` | float | Value of `--source-timeout`. |
| `policy.overall_timeout_s` | float | Value of `--timeout`. |
| `sources` | list | One entry per selected file or router route. |

Each `sources` entry contains:

| Field | Type | Meaning |
| --- | --- | --- |
| `source` | string | Redacted absolute file path or router route URL. |
| `kind` | string | `artifact` for a file, `http` for a router response, or `selection` when reading `lifecycle.json` under `--instance` fails. |
| `collected_at` | string | Read timestamp (ISO 8601 UTC). |
| `status` | string | Collection outcome from the table below. |
| `error` | string | Redacted failure cause, when present. |
| `file` | string | Saved filename inside the bundle. |
| `bytes` | integer | Size of the saved redacted file in bytes. |
| `sha256` | string | SHA-256 digest of the saved redacted file. |
| `source_bytes` | integer | Bytes read from the original source. |
| `source_mtime_ns` | integer | Source file modification time in nanoseconds. |
| `source_sha256` | string | Source file SHA-256 digest before redaction (omitted when truncated). |
| `http_status` | integer | HTTP status code from a router response. |
| `content_type` | string | Content-Type header from a router response. |

| `status` | Meaning |
| --- | --- |
| `ok` | Read in full and saved. |
| `truncated` | Source exceeded `--max-source-bytes`. Only the leading bytes were saved. |
| `excluded` | Skipped by the credential-file or request-content exclusion policy. |
| `timeout` | Source read or overall collection exceeded its timeout. |
| `http_error` | Router returned a status outside 2xx. Response body was saved. |
| `error` | Source read failed. |
| `write_error` | Bundle file write failed. |

`collect` exits with status `0` for a `success` bundle and `3` for a `partial` bundle. It exits with `2` without writing a manifest on invalid options, or when `--out` already exists or lacks a parent directory. It exits with `4` on other filesystem errors.

## Selected files

| Option | Files collected |
| --- | --- |
| `--fleet` | The named fleet file. |
| `--instance` | `instance.json`, `lifecycle.json`, and `fleet.json` in the directory, plus run files from the `run` subdirectory named in `lifecycle.json` (which must stay inside the instance directory). |
| `--run` | Run directory files matching the patterns below. |
| `--artifact` | The named single file. |

From a run directory, `collect` selects `fleet.json`, `profiles.json`, `teardown.json`, and `router-state.json` when present, plus files matching:

```text
*.log  *.stdout  *.stderr  *.command.json  *.stage.json
engine-*/*.json  engine-*/*.log  engine-*/*.stdout  engine-*/*.stderr
verify-*/*.json  verify-*/*.log  verify-*/*.stdout  verify-*/*.stderr
deployment-status.json  run.json  launch/run.json
stages/**/*.json  stages/**/*.log  stages/**/*.stdout  stages/**/*.stderr
launch/stages/**/*.json  launch/stages/**/*.log  launch/stages/**/*.stdout  launch/stages/**/*.stderr
```

`collect` reads only regular files, skips symbolic links, and reads at most `--max-source-bytes` per source (keeping the leading bytes of larger files).

In a run directory, `--include-request-content` adds `journal.jsonl` and `journal.jsonl.1` to the selection. Without `--include-request-content`, `collect` excludes `journal.jsonl`, `journal.jsonl.1`, and `completion.json`.

`collect` never copies credential files matching any of these names:

- Stems ending in `-secrets`
- `.env`, names starting with `.env.`, or names ending in `.env`, `.pem`, `.key`, `.p12`, or `.pfx`
- `id_rsa`, `id_ed25519`, `authorized_keys`, `credentials`, `credentials.json`, or `credential.json`

## Redaction

`collect` replaces removed values with `[REDACTED]` across every saved file and in the manifest's `source`, `error`, and `content_type` fields.

Before redacting content, `collect` builds a list of known secrets from:

- Environment variables whose names contain `KEY`, `TOKEN`, `PASSWORD`, `PASSWD`, `SECRET`, `CREDENTIAL`, or `AUTHORIZATION` (case-insensitive).
- String values of credential fields in selected JSON files, plus environment variables named by JSON fields ending in `_env`.

A field counts as a credential field when its name equals, or ends after `_` or `-` in, `password`, `passwords`, `passwd`, `secret`, `token`, `api_key`, `authorization`, `private_key`, `credential`, `credentials`, `access_key`, or `engine_key`. CamelCase names match on their trailing word.

When redacting a JSON document, `collect`:

- Replaces the value of every credential field.
- Preserves string fields ending in `_env`, which hold environment variable names.
- Replaces any list element immediately following a `--<credential field>` CLI flag.
- Applies the plain-text rules below to every remaining string.

When redacting plain text, `collect` replaces:

- Every known secret value gathered earlier.
- Usernames and passwords in `http` and `https` URLs.
- Tokens following `Bearer` or `Basic`.
- Values of `api_key`, `api-key`, `apikey`, `token`, `password`, `secret`, or `credential` URL query parameters.
- Non-numeric values in assignments whose key ends in `key`, `token`, `password`, `passwd`, `secret`, `credential`, or `authorization`.
- Everything from the first credential word followed by `:` or `=` through the end of the string.

Sources that are not a single JSON document are processed line by line. Lines that parse as JSON follow the JSON rules. On any non-JSON line where a credential word (or an excluded request-content field) is followed by `:` or `=`, `collect` truncates that line at the match and drops all remaining lines in the file.

### Request content

Unless `--include-request-content` is set, `collect` also strips prompt and completion text:

- In JSON, values of fields named `messages`, `prompt`, `content`, `completion`, `request_body`, `response_body`, `text`, `input`, or `output`.
- In plain text, everything from one of those field names followed by `:` or `=` through the end of the string.

For credential handling across the rest of Narwhal, see [Security model](../../concepts/security.md).
