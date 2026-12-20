---
description: Start a local fleet with narwhal deploy --target local, send load through the router, and remove it.
type: guide
---

# Running a local fleet

Start two to eight engines and a router on one Linux, WSL2, or Apple silicon macOS machine with `narwhal deploy --target local`. Then send load through the router, stop the fleet, and delete its files.

For the complete option reference with defaults, see [`narwhal deploy`](../reference/cli/deploy.md) and [`narwhal dev`](../reference/cli/dev.md).

## Prerequisites

- Complete [Get started](../get-started/index.md) on the machine, and run every command in this guide from that Python environment.
- Check the machine against this table. The values are for the default template with four engines.

| Requirement | Value |
| --- | --- |
| OS | Ubuntu or a comparable Linux, Windows with WSL2 and an Ubuntu distribution, or macOS on Apple silicon (Metal) |
| CPU architecture | x86-64 on Linux and WSL2, arm64 on macOS |
| Python | 3.11.4 or later |
| Network | HTTPS access to `github.com` and `huggingface.co` for the downloads |
| Disk | 0.3 GB with the CPU build, 2.2 GB with the CUDA 12 build |
| Memory | 1,800 MiB of available host memory on the CPU (450 MiB per engine), or 4.4 GB of GPU memory with the CUDA 12 build |
| Ports | 18000 and 18101 to 18104 free on `127.0.0.1` |
| GPU | Optional. The `cuda12` build needs an NVIDIA driver with CUDA 12 support |
| System dependencies | On Linux, the CPU build requires GNU OpenMP and OpenSSL 3. On Debian and Ubuntu, install `libgomp1` and `libssl3`. On Debian 13 and Ubuntu 24.04, install `libssl3t64` instead of `libssl3`. A minimal container image such as `python:3.12-slim` does not include `libgomp1` |

## Start the fleet

### Choose a template

A dev template pins the model, engine build, ports, and role control settings for a fleet. Pick one of the two llama.cpp templates:

| Template | Model | Engines | Memory check on the CPU |
| --- | --- | :---: | --- |
| `direct-ernie45-03b-v1.json` (default) | ERNIE-4.5-0.3B | 4 | 450 MiB available for each engine |
| `direct-qwen35-08b-v1.json` | Qwen3.5-0.8B | 4 | 700 MiB available for each engine |

The remaining installed templates launch vLLM, SGLang, or TensorRT-LLM engines on NVIDIA GPUs and require the engine packages they pin. See [Local target and dev templates](../reference/configuration/local.md) for template details and fields.

Narwhal and these template engines share one Python environment. For vLLM templates, use a container from [Build an engine image for GGUF models](release.md#build-an-engine-image-for-gguf-models), which already includes the pinned packages. Run `python3 -m pip install narwhal-inference` inside that container to install Narwhal without altering existing versions.

### Write the fleet file

`init` writes `runs/dev/fleet.yaml` and downloads the pinned engine build and model into `runs/dev/assets`, verifying each download against its SHA-256 in the template.

By default, `init` picks the default template, four engines, and the matching engine build for your host:

```bash
narwhal deploy init --target local
```

Override defaults with these flags:

| Option | Effect |
| --- | --- |
| `--template NAME` | Dev template to run. |
| `--engine-count N` | Number of engines to start. |
| `--accelerator BUILD` | Engine build downloaded by `init`. |
| `--run RUN` | Fleet run directory. |

`--accelerator` accepts:

- **`auto`**: Downloads `cuda12` when an NVIDIA driver is present, `metal` on macOS Metal, and `none` otherwise.
- **`none`**: Runs engines on CPU.
- **`cuda12`**: Runs engines on an NVIDIA GPU with a CUDA 12 driver.
- **`cuda`**: Runs engines on an NVIDIA GPU with a CUDA 13.5 driver. `auto` never selects this build.
- **`metal`**: Runs engines on Apple silicon GPU via Metal.

For eight Qwen3.5-0.8B engines on CPU (5,600 MiB available memory required), run this instead:

```bash
narwhal deploy init --target local --template direct-qwen35-08b-v1.json --engine-count 8 --accelerator none
```

`init` saves these options under `spec.local` in `fleet.yaml`. Pass the same `--run` to every subsequent command. If the run directory already holds a fleet file with different settings, `init` errors out without modifying it. To change settings later, edit `spec.local`, stop the fleet with `narwhal deploy down --target local`, and start it again. See [Local target and dev templates](../reference/configuration/local.md).

### Preview the run

`plan` reads the fleet file and shows which stages `run` would execute and why, without starting any processes.

```bash
narwhal deploy plan --target local
```

Before the first run, `plan` lists the five stages of a llama.cpp fleet: `package`, `engine-start`, `profile`, `router-start` and `verify`.

### Run the fleet

```bash
narwhal deploy run --target local
```

`run` downloads any missing pinned file, starts the engines and the router, and sends one completion through the router to verify the fleet. Its last line prints the router URL, `http://127.0.0.1:18000` with the default ports.

With the default template and four engines, the first `run` after `init` takes about 2 s on the CPU and about 24 s on an NVIDIA GPU.

When a stage fails, `run` reports the stage. After you repair the cause, the next `run` starts at the failed stage. For the causes, see [Local fleets](../troubleshooting/local.md).

### Check the fleet

```bash
narwhal deploy status --target local
```

`status` prints the fleet state, each stage's state from the run record, and whether each engine and router process is still up. A running fleet's first line ends in `ready`.

### Send a request

```bash
narwhal dev ask "What is the capital of France?"
```

`ask` sends the prompt through the router and prints a JSON object. It reports the reply, TTFT, output tokens per second, and the prefill and decode engines.

## Send load

### Send a batch of prompts

With `--repeat` and no prompt, `ask` cycles through 12 built-in prompts. This command sends 200 requests with 8 in flight at once:

```bash
narwhal dev ask --repeat 200 --concurrency 8
```

`ask` prints the request and failure counts, wall time, and request and output token throughput. It also reports median and 95th-percentile TTFT and TPOT. It exits with status 1 when a request fails.

To watch each engine's role and requests in flight during the batch, run `narwhal dev watch` in a second terminal. See [Reading the live view](../observe/live-view.md).

### Run the role change demo

`demo` runs two phases of 30 s each with 8 requests in flight. The first phase sends short prompts that ask for long replies, and the second sends long prompts that ask for short replies. In a terminal, `demo` shows the live view while the load runs.

```bash
narwhal dev demo
```

`demo` prints a JSON summary with per-phase sent and failed counts, role switches, and the final split. On an eight-engine CPU-only fleet, `demo` served 134 requests in phase one and 355 in phase two (all 489 succeeded). The role controller made 10 switches, ending with 6 prefill and 2 decode engines.

See [Role control](../concepts/role-control.md) for switching logic.

## Remove the fleet

### Stop the fleet

```bash
narwhal deploy down --target local
```

`down` stops the router and engines and prints each as stopped. It keeps the fleet file, downloads, and logs, so a later `narwhal deploy run --target local` restarts the fleet without re-downloading.

### Delete the run directory

!!! warning

    `down --delete` deletes the run directory, including its fleet file, downloads, and logs. Copy any logs you want to keep first.

```bash
narwhal deploy down --target local --delete
```

`down --delete` stops the fleet if running, then deletes `runs/dev`.

## Run a second fleet beside the first

`run` refuses to start while another local fleet is running and prints that fleet's run directory. To run a second fleet, give it its own run directory, unique ports, and `--alongside`. Each fleet downloads its own assets and uses its own memory.

### Write the second fleet file

Use a different run directory and port range from the first fleet:

| Value | First fleet, with the defaults | Second fleet in this example |
| --- | --- | --- |
| Run directory, set by `--run` | `runs/dev` | `runs/dev-b` |
| Router port, set by `--port-base` | 18000 | 19000 |
| Engine ports | 18101 to 18104 | 19001 to 19004 |

With `--port-base` and a llama.cpp template, engines claim the ports immediately above the router port, so pick a block where those ports are free.

Write the second fleet file to `runs/dev-b`:

```bash
narwhal deploy init --target local --run runs/dev-b --port-base 19000
```

### Start the second fleet

```bash
narwhal deploy run --target local --run runs/dev-b --alongside
```

Pass `--run runs/dev-b` to every `narwhal deploy` and `narwhal dev` command targeting the second fleet, including `down` and `down --delete`.
