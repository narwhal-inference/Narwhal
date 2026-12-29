---
description: Diagnose and fix local fleets that fail to download, start, verify, or stop.
type: troubleshooting
---

# Local fleets

Keep the run directory intact while diagnosing a local failure. Pre-stage errors print `narwhal: deploy run: <message>`. Stage errors print `narwhal: deploy run: <stage> failed: <message>` followed by `Recovery: repair the cause and run again; run resumes at that stage`. Each stage writes logs to `launch/stages/<stage>/attempt-<n>/` inside the run directory (such as `runs/dev/run-<id>`), which `narwhal deploy status --target local` lists.

For local deployment commands, see [Running a local fleet](../deploy/local.md). For stage order, see [Deployment stages](../reference/stages.md).

| Message contains | Section |
| --- | --- |
| `download of <file> failed`, `SHA-256 <found> differs from the pinned <pinned>`, `cannot be unpacked` | [A download fails](#a-download-fails) |
| `pins no <build> engine build`, `the local target runs on Linux, macOS`, `the local target requires Python 3.11.4 or later` | [The template does not support the host or accelerator](#the-template-does-not-support-the-host-or-accelerator) |
| `cannot load the shared library` | [The engine build cannot load a library](#the-engine-build-cannot-load-a-library) |
| `already holds a fleet whose spec.local differs in`, `the fleet file's settings differ from the` | [The run directory already has a different fleet](#the-run-directory-already-has-a-different-fleet) |
| `a fleet is already up in` | [Another fleet is up](#another-fleet-is-up) |
| `port <port> is unavailable on 127.0.0.1` | [A port is unavailable](#a-port-is-unavailable) |
| `host memory check failed` | [The host memory check fails](#the-host-memory-check-fails) |
| `run this instance with the Python environment that prepared it`, `engine binary changed`, `model file SHA-256 differs`, `model path must name a copy of` | [The Python environment or a pinned file changed](#the-python-environment-or-a-pinned-file-changed) |
| `engine-start failed:` | [`engine-start` fails](#engine-start-fails) |
| `router-start failed:`, `NARWHAL_ROUTER_TOKEN must hold at least 32 random bytes` | [`router-start` fails](#router-start-fails) |
| `verify failed:` | [`verify` fails](#verify-fails) |
| `<run directory>: degraded` | [`status` reports `degraded`](#status-reports-degraded) |
| `another lifecycle command owns this instance`, `interrupted; run narwhal deploy run --target local to resume`, `the fleet is <phase>` | [A command is refused or interrupted](#a-command-is-refused-or-interrupted) |
| `narwhal: deploy down:`, `was not deleted` | [`down` fails](#down-fails) |

## A download fails

`init` or `run` prints one of these errors:

- `download of <file> failed: <error>`
- `<file> SHA-256 <found> differs from the pinned <pinned>`
- `<archive> cannot be unpacked: <error>`
- An HTTP or connection error from `github.com` or `huggingface.co`

`init` and `run` keep downloaded files that match their pinned SHA-256 digests and delete mismatched files.

1. Check that the host reaches `github.com` and `huggingface.co` over HTTPS.
2. Run the command again to download only the missing files.
3. If a SHA-256 mismatch repeats, compare your template against the installed template. Custom templates must pin the digest of the exact file served at each URL. See [Local target and dev templates](../reference/configuration/local.md).

<a id="the-template-pins-no-engine-build-for-the-host"></a>

## The template does not support the host or accelerator

`init` or `run` prints one of these errors:

- `the template pins no <build> engine build; it pins <builds>`
- `the template pins no <build> engine build for <machine>`
- `spec.local.accelerator: the template <template> pins no <accelerator> engine build; set auto or one of <builds>`
- `the local target runs on Linux, macOS, and Windows under WSL2`
- `the local target requires Python 3.11.4 or later`

1. Check the host against the OS and Python prerequisites in [Running a local fleet](../deploy/local.md).
2. Set `spec.local.accelerator` in `fleet.yaml` to `auto` or one of the builds listed in the error.
3. Run `narwhal deploy run --target local` again.

## The engine build cannot load a library

`run` or `narwhal dev demo` fails with `<binary> cannot load the shared library <library>: install the library or check the library search path` when the dynamic loader cannot find or read a required shared library.

1. For `libgomp.so.1`, `libssl.so.3`, or `libcrypto.so.3`, install the matching system package. On Debian and Ubuntu, `libgomp1` provides `libgomp.so.1` and `libssl3` or `libssl3t64` provides the OpenSSL libraries.
2. For libraries starting with `libllama`, `libggml`, or `libmtmd`, keep the binary at `spec.local.engineBinary` alongside the sibling libraries from its archive. Alternatively, omit `spec.local.engineBinary` to use the managed build in `runs/dev/assets`.
3. Run `narwhal deploy run --target local` again. Repeat if the loader reports another missing library.

<a id="the-run-directory-already-holds-a-different-fleet"></a>

## The run directory already has a different fleet

When `init` prints `<fleet file> already holds a fleet whose spec.local differs in <fields>; edit it, or name another --run`, `init` leaves the existing file untouched:

1. Run `narwhal deploy status --target local --run <run directory>` to check whether the existing fleet is running.
2. Edit the named `spec.local` fields in `<fleet file>` to change that fleet, or pass a new directory with `--run` to create a separate fleet.

When `run` or `plan` prints `the fleet file's settings differ from the <state> fleet's; stop it with narwhal deploy down --target local --run <run directory>, then run again`, the fleet file changed while the fleet was running:

1. Stop the fleet with `narwhal deploy down --target local --run <run directory>`.
2. Run `narwhal deploy run --target local` again so `run` regenerates the instance from the updated fleet file.

## Another fleet is up

`run` prints `a fleet is already up in <run directory>; stop it with narwhal deploy down --target local --run <run directory>, or pass --alongside to start this fleet beside it`.

1. To replace the running fleet, stop it with `narwhal deploy down --target local --run <run directory>` and rerun `run`.
2. To run both fleets together, give this fleet separate ports and pass `--alongside`. See [Running a local fleet](../deploy/local.md).

## A port is unavailable

`run` prints `port <port> is unavailable on 127.0.0.1` before the first stage or during `engine-start` or `router-start` when another process listens on `<port>`.

1. Stop the process holding `<port>`, or set `spec.local.portBase` in `fleet.yaml` to a port with a free contiguous range above it.
2. If you edited `fleet.yaml`, stop the existing instance with `narwhal deploy down --target local`.
3. Run `narwhal deploy run --target local` again.

## The host memory check fails

For CPU engines, `run` prints `host memory check failed: <available> MiB available, <required> MiB required` when available memory is below `spec.local.engineCount` multiplied by the template's per-engine memory requirement.

1. Free host memory, or lower `spec.local.engineCount` in `fleet.yaml` (a fleet requires at least `2` engines).
2. Run `narwhal deploy run --target local` again.

## The Python environment or a pinned file changed

A prepared local instance records its Python interpreter and engine binary version, and the template pins the model file's SHA-256 digest.

| Message | Reported by | Action |
| --- | --- | --- |
| `run this instance with the Python environment that prepared it with narwhal deploy run --target local` | `run`, `status`, `down` | Activate the virtual environment that ran the initial `narwhal deploy run --target local` and rerun the command. |
| `engine binary changed after the instance was prepared` | `run` | Restore the original binary at `spec.local.engineBinary`, or recreate the run directory below. |
| `model file SHA-256 differs from the pinned model revision` or `model path must name a copy of <file>` | `run` | Restore the pinned model file at `spec.local.model`, or recreate the run directory below. |

If `init` downloaded the modified files, copy out any logs you want to keep first. Run `narwhal deploy down --target local --delete` (which deletes the fleet file, downloads, and logs), then run `init` and `run` again.

## `engine-start` fails

### Health timeout or early process exit

Templates that start engine binaries directly wait up to 180 seconds for each engine to return HTTP 200 on `/health`. If any engine fails, `engine-start` stops all engines it started and prints `process exited before <url> became healthy; inspect its log` or `health deadline expired: <url>`.

1. Open the engine log for the port in `<url>` inside the `engine-start` attempt directory. Engines bind consecutive ports starting with `engine-1.log`.
2. If the log contains `CUDA error`, the host NVIDIA driver does not support the engine build's CUDA version. Set `spec.local.accelerator` in `fleet.yaml` to `cuda12` or `none`, then rerun.
3. For any other error, fix the cause reported in the log and run `narwhal deploy run --target local` again.

### Engine exit through the native starter

On templates using the native engine starter, an early exit prints `<line>; inspect <engine log>; inspect <stage log>`. Here `<line>` is the engine's last output line, `<engine log>` is its `startup.log`, and `<stage log>` is `native-start.log` or `native-start-shared.log` in the `engine-start` attempt directory.

1. Open `<engine log>` (`startup.log`). If `<line>` contains `See root cause above`, read the preceding traceback.
2. Fix the configuration or environment error and run `narwhal deploy run --target local` again.

### Unsupported engine API key

If `engine-start` fails with `the <backend> engines of this template take no API key: unset <variable> to run them without one`, unset `<variable>` in your environment and rerun.

## `router-start` fails

`router-start` waits up to 30 seconds for `/health` (and up to 60 seconds for `/ready` on templates that start engines directly), failing with `process exited before <url> became healthy; inspect its log` or `health deadline expired: <url>`.

1. Open `router.log` in the `router-start` attempt directory.
2. If `<url>` ends with `/ready`, inspect the `reason` field returned by `/ready` while the router runs and follow [Routers and failover](routers.md#ready-returns-http-503).
3. Fix the cause and run `narwhal deploy run --target local` again.

If `run` stops before the first stage with `NARWHAL_ROUTER_TOKEN must hold at least 32 random bytes` (or a message starting with the `router-token` path), unset `NARWHAL_ROUTER_TOKEN` or delete `router-token` and rerun. When both are absent, `run` generates a fresh token file.

## `verify` fails

`run` prints `verify failed:` and exits with status 1. On templates that start engines directly, `verify` sends one completion through the router and reports `the routed request returned no text` or the HTTP error from `/ready` or `/v1/completions`. On other templates, `verify` runs fleet preflight and reads `/metrics` from the router and each engine.

1. Inspect `router.log` in the `router-start` attempt directory and the engine logs in the `engine-start` attempt directory.
2. Send a test prompt with `narwhal dev ask "What is the capital of France?"` and match any HTTP error in [Requests and latency](requests.md).
3. Fix the cause and run `narwhal deploy run --target local` again to resume at `verify`.

## `status` reports `degraded`

`narwhal deploy status --target local` prints `<run directory>: degraded`, lists each detected problem, and exits with status 3. When a stage failed or timed out, `status` also prints the last failed stage message and exits with status 1.

| Problem | Meaning |
| --- | --- |
| `<name> process identity expired` | The named engine, sidecar, or router process exited. |
| `owned process count differs from the configured engines` | The running process count does not match the configured engines and router. |
| `<name> health: <error>` | The process is running, and `/health` did not return HTTP 200. |
| `router readiness: <error>` | The router's `/ready` endpoint did not return HTTP 200. |
| `<name>: surviving group PIDs <pids> require operator inspection` | The parent process exited and left child processes running. |
| `<stage record>: interrupted helper PIDs <pids>` | A helper command from an interrupted stage is still running. |

1. For a stopped process, inspect its log and run `narwhal deploy run --target local` to restart from that stage.
2. For surviving or interrupted helper PIDs, run `narwhal deploy down --target local`. If `down` reports surviving PIDs, inspect and stop those PIDs manually, then run `down` again.

## A command is refused or interrupted

| Message | Cause and action |
| --- | --- |
| `another lifecycle command owns this instance` | Another `run` or `down` command holds the run directory. Wait for that command to finish. |
| `interrupted; run narwhal deploy run --target local to resume, or narwhal deploy down --target local to stop the fleet` | `run` exited with status 130 after Ctrl+C. Processes from completed stages stay running until you resume with `run` or stop them with `down`. |
| `the fleet is <phase>; stop it with narwhal deploy down --target local --run <run directory>` | An earlier `down` failed to stop every process and left the fleet in `degraded`. Run the `down` command in the error, then run `narwhal deploy run --target local` again. |

## `down` fails

`narwhal deploy down --target local` prints `narwhal: deploy down: <errors>` and exits with status 4 when a process does not stop, listing outlived helpers as `<stage>: surviving helper PIDs <pids>`. Inspect and stop each listed PID, then rerun `narwhal deploy down --target local`.

If `down --delete` refuses with `<run directory> holds <names>, which narwhal deploy init --target local did not write; <run directory> was not deleted`, move those extra files out of `<run directory>` and rerun `down --delete`.
