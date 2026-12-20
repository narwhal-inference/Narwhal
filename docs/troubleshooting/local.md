---
description: Diagnose and fix local fleets that fail to download, start, verify, or stop.
type: troubleshooting
---

# Local fleets

Match the error message from your local deployment command to the right section below. Keep the run directory while inspecting a failure. For the commands themselves, see [Running a local fleet](../deploy/local.md).

`run` reports failures in two forms. Pre-stage failures print `narwhal: deploy run: <message>`. Stage failures print `narwhal: deploy run: <stage> failed: <message>`, followed by `Recovery: repair the cause and run again; run resumes at that stage`. See [Deployment stages](../reference/stages.md).

Each stage writes its logs to `launch/stages/<stage>/attempt-<n>/` inside the fleet's run directory (such as `runs/dev/run-<id>`). `narwhal deploy status --target local` prints each stage's attempt directory.

| Message contains | Section |
| --- | --- |
| `download of <file> failed`, `SHA-256 <found> differs from the pinned <pinned>`, `cannot be unpacked` | [A download fails](#a-download-fails) |
| `pins no <build> engine build`, `the local target runs on Linux, macOS`, `the local target requires Python 3.11.4 or later` | [The template pins no engine build for the host](#the-template-pins-no-engine-build-for-the-host) |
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

`init` or `run` prints one of these messages:

- `download of <file> failed: <error>`
- `<file> SHA-256 <found> differs from the pinned <pinned>`
- `<archive> cannot be unpacked: <error>`
- An HTTP or connection error of `github.com` or `huggingface.co`

`init` and `run` keep every file matching its pinned SHA-256 and delete any mismatched file.

1. Check that the machine reaches `github.com` and `huggingface.co` over HTTPS.
2. Run the command again. It downloads only missing files.
3. If the SHA-256 error repeats, compare your template against the installed one. Any edited template must pin the digest of the file served at its URL. See [Local target and dev templates](../reference/configuration/local.md).

## The template pins no engine build for the host

`init` or `run` prints one of these messages:

- `the template pins no <build> engine build; it pins <builds>`
- `the template pins no <build> engine build for <machine>`
- `spec.local.accelerator: the template <template> pins no <accelerator> engine build; set auto or one of <builds>`
- `the local target runs on Linux, macOS, and Windows under WSL2`
- `the local target requires Python 3.11.4 or later`

1. Check the host against the prerequisites of [Running a local fleet](../deploy/local.md).
2. Set `spec.local.accelerator` in `fleet.yaml` to `auto` or one of the listed builds.
3. Run `narwhal deploy run --target local` again.

## The engine build cannot load a library

`run` or `narwhal dev demo` prints `<binary> cannot load the shared library <library>: install the library or check the library search path`. The dynamic loader couldn't find or read a required shared library.

1. If the library is `libgomp.so.1`, `libssl.so.3`, or `libcrypto.so.3`, install its system package. On Debian and Ubuntu, `libgomp1` provides the first and `libssl3` or `libssl3t64` provides the other two.
2. If the library starts with `libllama`, `libggml`, or `libmtmd`, it belongs to the engine build. Make sure `spec.local.engineBinary` sits beside its archive's sibling libraries, or remove that field to use the build in `runs/dev/assets`.
3. Run `narwhal deploy run --target local` again. Each run reports one missing library at a time.

<a id="the-run-directory-already-holds-a-different-fleet"></a>

## The run directory already has a different fleet

`init` prints `<fleet file> already holds a fleet whose spec.local differs in <fields>; edit it, or name another --run`. `init` never overwrites a fleet file, so no cleanup is needed.

1. Compare the listed `spec.local` fields against your `init` flags.
2. Run `narwhal deploy status --target local --run <run directory>` to see whether the existing fleet is up.
3. To change the existing fleet, edit the named fields under `spec.local` in the fleet file.
4. To keep the existing fleet and write a second one, pass another directory with `--run`.

`run` and `plan` print `the fleet file's settings differ from the <state> fleet's; stop it with narwhal deploy down --target local --run <run directory>, then run again` when the fleet file changed while its fleet is up.

1. Stop the fleet with the command in the message.
2. Run `narwhal deploy run --target local` again. `run` writes the instance again from the fleet file.

## Another fleet is up

`run` prints `a fleet is already up in <run directory>; stop it with narwhal deploy down --target local --run <run directory>, or pass --alongside to start this fleet beside it`.

1. To replace the other fleet, stop it with the command in the message, then run again.
2. To run both fleets, give this fleet its own ports and pass `--alongside`. See [Running a local fleet](../deploy/local.md).

## A port is unavailable

`run` prints `port <port> is unavailable on 127.0.0.1`, either before the first stage or during `engine-start` or `router-start`. Another process is already using it.

1. Find the process that listens on the port.
2. Stop that process, or set `spec.local.portBase` in `fleet.yaml` to a port whose following ports are free.
3. When you changed the fleet file, stop the fleet with `narwhal deploy down --target local`.
4. Run `narwhal deploy run --target local` again.

## The host memory check fails

`run` prints `host memory check failed: <available> MiB available, <required> MiB required` for CPU engines. The required amount equals the engine count times the template's per-engine memory requirement.

1. Free memory on the host, or lower `spec.local.engineCount` in `fleet.yaml`. A fleet needs at least two engines.
2. Run `narwhal deploy run --target local` again.

## The Python environment or a pinned file changed

`run` prints one of these messages. `status` and `down` also print the first one:

- `run this instance with the Python environment that prepared it with narwhal deploy run --target local`
- `engine binary changed after the instance was prepared`
- `model file SHA-256 differs from the pinned model revision`
- `model path must name a copy of <file>`

The instance records the Python interpreter that prepared it and the version of the engine binary. The template pins the SHA-256 of the model file.

1. For the first message, activate the virtual environment that ran the first `narwhal deploy run --target local` and run the command again.
2. For the other messages, restore the file in `spec.local.engineBinary` or `spec.local.model`. When `init` downloaded the files, copy the logs that you need out of the run directory, delete it with `narwhal deploy down --target local --delete`, then run `init` and `run` again. `--delete` removes the fleet file, the downloads and the logs.

## `engine-start` fails

`run` prints `engine-start failed:` with one of these messages:

- `process exited before <url> became healthy; inspect its log`
- `health deadline expired: <url>`

With a template that starts its engines directly, `engine-start` starts every engine and waits up to 180 s for each to return HTTP 200 on `/health`. When one fails, the stage stops all the engines that it started.

1. Open the log of the engine whose port is in the URL. The engines take consecutive ports in order, and the log of the first engine is `engine-1.log` in the `engine-start` attempt directory.
2. When the log has `CUDA error`, the NVIDIA driver does not support the CUDA version of the engine build. Set `spec.local.accelerator` in `fleet.yaml` to `cuda12` or to `none`, then run again.
3. Otherwise repair the cause in the log, then run `narwhal deploy run --target local` again.

With a template that launches its engines, an engine can exit before becoming ready. `engine-start` then fails with `<line>; inspect <engine log>; inspect <stage log>`:

- `<line>` is the engine's last log line.
- `<engine log>` is the engine's `startup.log`, which contains the full engine output.
- `<stage log>` is `native-start.log` or `native-start-shared.log` in the `engine-start` attempt directory.

1. Open `<engine log>` and locate the error. If `<line>` contains `See root cause above`, read the earlier traceback in that log.
2. Repair the cause in the configuration or environment.
3. Run `narwhal deploy run --target local` again.

`engine-start` fails with `the <backend> engines of this template take no API key: unset <variable> to run them without one` if the environment sets an unsupported engine API key. Unset it and rerun.

## `router-start` fails

`run` prints `router-start failed:` with `process exited before <url> became healthy; inspect its log` or `health deadline expired: <url>`. The stage waits up to 30 s for the router's `/health`. With a template that starts its engines directly, it then waits up to 60 s for `/ready`.

1. Open `router.log` in the `router-start` attempt directory.
2. When the URL ends in `/ready`, read the `reason` field of the response while the router runs. For the reasons, see [Routers and failover](routers.md).
3. Repair the cause and run `narwhal deploy run --target local` again.

`run` prints a message starting with `NARWHAL_ROUTER_TOKEN must hold at least 32 random bytes` before the first stage if the variable holds a shorter token (or starting with the path of `router-token` if the file does). Unset the variable or delete the file, then rerun. If both are absent, `run` generates a new token file.

## `verify` fails

`run` prints `verify failed:` and exits with status 1. With a template that starts its engines directly, `verify` sends one completion through the router, and the message is `the routed request returned no text` or the HTTP error of the router's `/ready` or `/v1/completions` route. With another template, `verify` runs the preflight check of the fleet and reads `/metrics` from the router and each engine.

1. Open `router.log` in the `router-start` attempt directory and the engine logs in the `engine-start` attempt directory.
2. Send one request with `narwhal dev ask "What is the capital of France?"` and read the error that it reports. For the error codes, see [Requests and latency](requests.md).
3. Run `narwhal deploy run --target local` again. `run` resumes at `verify`.

## `status` reports `degraded`

`narwhal deploy status --target local` prints `<run directory>: degraded`, lists the problems below it and exits with status 3, or with status 1 when a stage failed or timed out.

| Problem | Meaning |
| --- | --- |
| `<name> process identity expired` | The named engine, sidecar or router has stopped. |
| `owned process count differs from the configured engines` | Running process count doesn't match the fleet's engines and router. |
| `<name> health: <error>` | The process runs and its `/health` does not return HTTP 200. |
| `router readiness: <error>` | The router's `/ready` does not return HTTP 200. |
| `<name>: surviving group PIDs <pids> require operator inspection` | The process exited and left child processes. |
| `<stage record>: interrupted helper PIDs <pids>` | A stage command of an interrupted run still runs. |

`status` also lists the message of the last failed stage.

1. For a process that has stopped, read its log, then run `narwhal deploy run --target local`. `run` starts the stages again from the one whose process stopped.
2. For surviving or interrupted processes, stop the fleet with `narwhal deploy down --target local`. When `down` reports that a process survived, inspect the listed PIDs and stop them, then run `down` again.

## A command is refused or interrupted

`run` or `down` prints `another lifecycle command owns this instance` while another `run` or `down` works on the same run directory. Wait for that command to end.

`run` prints `interrupted; run narwhal deploy run --target local to resume, or narwhal deploy down --target local to stop the fleet` and exits with status 130 after Ctrl+C. Processes from completed stages stay up until you run either command.

`run` prints `the fleet is <phase>; stop it with narwhal deploy down --target local --run <run directory>` when an earlier `down` could not stop every process and left the fleet in the `degraded` phase. Run the `down` command in the message, then run again.

## `down` fails

`narwhal deploy down --target local` prints `narwhal: deploy down: <errors>` and exits with status 4 when it cannot stop a process. An entry of the form `<stage>: surviving helper PIDs <pids>` lists processes that outlived their stage.

1. Inspect each listed PID and stop it.
2. Run `narwhal deploy down --target local` again.

`down --delete` refuses with `<run directory> holds <names>, which narwhal deploy init --target local did not write; <run directory> was not deleted` when the directory contains unexpected files. Move those files away and rerun.
