---
description: Start a local fleet with narwhal deploy --target local, send load through the router, and remove it.
type: guide
---

# Running a local fleet

Start two to eight engines and a router on one Linux, WSL2, or Apple silicon macOS machine with `narwhal deploy --target local`. Send test traffic through the router, then stop and remove the fleet.

For all CLI options and defaults, see [`narwhal deploy`](../reference/cli/deploy.md) and [`narwhal dev`](../reference/cli/dev.md).

## Prerequisites

- Install Narwhal in a Python virtual environment (see [Get started](../get-started/index.md)), and run every command below from that environment.
- Confirm your machine meets these requirements for the default four-engine template:

| Requirement | Value |
| --- | --- |
| OS | Ubuntu or a comparable Linux distribution, Windows with WSL2 (Ubuntu), or macOS on Apple silicon (Metal) |
| CPU architecture | x86-64 on Linux and WSL2, arm64 on macOS |
| Python | 3.11.4 or later |
| Network | HTTPS access to `github.com` and `huggingface.co` |
| Disk | 0.3 GB for the CPU build, or 2.2 GB for the CUDA 12 build |
| Memory | 1,800 MiB of available host memory on CPU (450 MiB per engine), or 4.4 GB of GPU memory for the CUDA 12 build |
| Ports | 18000 and 18101 to 18104 free on `127.0.0.1` |
| GPU | Optional. The `cuda12` build requires an NVIDIA driver with CUDA 12 support |
| System dependencies | On Linux, the CPU build requires GNU OpenMP and OpenSSL 3. Install `libgomp1` and `libssl3` on Debian or Ubuntu, or `libssl3t64` instead of `libssl3` on Debian 13 and Ubuntu 24.04. Minimal container images such as `python:3.12-slim` omit `libgomp1` |

## Start the fleet

### Choose a template

Select a llama.cpp dev template to pin the model, engine build, ports, and role-control settings:

| Template | Model | Engines | Available CPU memory |
| --- | --- | :---: | --- |
| `direct-ernie45-03b-v1.json` (default) | ERNIE-4.5-0.3B | 4 | 450 MiB per engine |
| `direct-qwen35-08b-v1.json` | Qwen3.5-0.8B | 4 | 700 MiB per engine |

Other bundled templates run vLLM, SGLang, or TensorRT-LLM engines on NVIDIA GPUs in the same Python environment as Narwhal. You must install the Python packages pinned in those templates first. For vLLM templates, start from the image in [Build an engine image for GGUF models](release.md#build-an-engine-image-for-gguf-models). Inside that container, run `python3 -m pip install narwhal-inference` so you keep the pinned dependencies intact. See [Local target and dev templates](../reference/configuration/local.md) for all templates and fields.

### Write the fleet file

`init` writes `runs/dev/fleet.yaml`, downloads the pinned engine build and model into `runs/dev/assets`, and verifies each download's SHA-256 digest.

By default, `init` selects `direct-ernie45-03b-v1.json`, four engines, and the engine build matching your host:

```bash
narwhal deploy init --target local
```

Override those defaults with these flags:

| Option | Effect |
| --- | --- |
| `--template NAME` | Dev template to run. |
| `--engine-count N` | Number of engines to start. |
| `--accelerator BUILD` | Engine build downloaded by `init`. |
| `--run RUN` | Fleet run directory. |

`--accelerator` accepts these values:

| Value | Engine build |
| --- | --- |
| `auto` (default) | Selects `cuda12` when an NVIDIA driver is present, `metal` on macOS Metal, and `none` otherwise. |
| `none` | Runs engines on the CPU. |
| `cuda12` | Runs engines on an NVIDIA GPU with a CUDA 12 driver. |
| `cuda` | Runs engines on an NVIDIA GPU with a CUDA 13.5 driver. `auto` never selects this build. |
| `metal` | Runs engines on an Apple silicon GPU via Metal. |

For example, initialize eight Qwen3.5-0.8B engines on the CPU (5,600 MiB available memory required):

```bash
narwhal deploy init --target local --template direct-qwen35-08b-v1.json --engine-count 8 --accelerator none
```

`init` records these settings under `spec.local` in `fleet.yaml`. Pass the same `--run` path to every later command. If the run directory already contains a `fleet.yaml` with different settings, `init` exits with an error without modifying the file. To change settings later, edit `spec.local`, stop the fleet with `narwhal deploy down --target local`, and start it again. See [Local target and dev templates](../reference/configuration/local.md).

### Preview the run

`plan` reads `fleet.yaml` and prints which stages `run` will execute and why, without starting processes:

```bash
narwhal deploy plan --target local
```

Before the first run, `plan` lists the five stages for a llama.cpp fleet: `package`, `engine-start`, `profile`, `router-start`, and `verify`.

### Run the fleet

```bash
narwhal deploy run --target local
```

`run` downloads any missing pinned files, starts the engines and router, and sends one verification completion through the router. On its final line, `run` prints the router URL (`http://127.0.0.1:18000` with default ports).

With the default template and four engines, the first `run` after `init` takes about 2 s on the CPU and about 24 s on an NVIDIA GPU.

If a stage fails, `run` reports the failed stage and stops. Fix the cause and rerun the command to resume at that stage. See [Local fleets](../troubleshooting/local.md) for common failures.

### Check the fleet

```bash
narwhal deploy status --target local
```

`status` prints the fleet state, each stage's recorded state, and whether each engine and router process is running. When the fleet is healthy, the first line ends with `ready`.

### Send a request

```bash
narwhal dev ask "What is the capital of France?"
```

`ask` sends the prompt through the router and prints JSON with the reply, TTFT, output tokens per second, prefill engine, and decode engine.

## Send load

### Send a batch of prompts

With `--repeat` and no prompt argument, `ask` cycles through 12 built-in prompts. Send 200 requests with 8 in flight at once:

```bash
narwhal dev ask --repeat 200 --concurrency 8
```

`ask` prints request and failure counts, wall time, request and output-token throughput, and median and 95th-percentile TTFT and TPOT. If any request fails, `ask` exits with status 1.

To watch engine roles and in-flight counts during the batch, run `narwhal dev watch` in a second terminal. See [Reading the live view](../observe/live-view.md).

### Run the role change demo

`demo` runs two 30 s phases with 8 requests in flight and renders the live view in your terminal. Phase one sends short prompts requesting long replies. Phase two sends long prompts requesting short replies.

```bash
narwhal dev demo
```

When finished, `demo` prints a JSON summary with per-phase request and failure counts, role switches, and the final role split. On an eight-engine CPU fleet, `demo` served 134 requests in phase one and 355 in phase two (all 489 succeeded). The role controller made 10 switches and finished with 6 prefill engines and 2 decode engines. See [Role control](../concepts/role-control.md) for switching logic.

## Remove the fleet

### Stop the fleet

```bash
narwhal deploy down --target local
```

`down` stops the router and engines and prints each stopped process. Because `down` keeps `fleet.yaml`, downloaded assets, and logs, a later `narwhal deploy run --target local` restarts the fleet without downloading files again.

### Delete the run directory

!!! warning

    `down --delete` deletes the run directory, including its fleet file, downloads, and logs. Copy any logs you want to keep first.

```bash
narwhal deploy down --target local --delete
```

`down --delete` stops any running fleet processes and deletes `runs/dev`.

## Run a second fleet beside the first

By default, `run` refuses to start while another local fleet is active and prints the active fleet's run directory. To run a second fleet concurrently, give it a separate `--run` directory, a free `--port-base`, and `--alongside`. Each fleet keeps separate assets and memory.

### Write the second fleet file

Choose a run directory and port range distinct from the first fleet:

| Setting | First fleet (defaults) | Second fleet |
| --- | --- | --- |
| Run directory (`--run`) | `runs/dev` | `runs/dev-b` |
| Router port (`--port-base`) | 18000 | 19000 |
| Engine ports | 18101 to 18104 | 19001 to 19004 |

With `--port-base` on a llama.cpp template, engines bind the ports immediately above the router port. Pick a base port where that entire block is free.

Initialize the second fleet in `runs/dev-b`:

```bash
narwhal deploy init --target local --run runs/dev-b --port-base 19000
```

### Start the second fleet

```bash
narwhal deploy run --target local --run runs/dev-b --alongside
```

Pass `--run runs/dev-b` to every `narwhal deploy` and `narwhal dev` command for the second fleet, including `down` and `down --delete`.
