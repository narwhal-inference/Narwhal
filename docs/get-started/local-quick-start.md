---
description: Run a four-engine local demo with narwhal dev demo, send a prompt, and clean up.
type: guide
---

# Local quick start

Start four llama.cpp engines and a router on one Linux, WSL2, or Apple silicon macOS machine. The demo shifts the workload halfway through so you can watch engines switch between processing prompts (prefill) and generating replies (decode).

Before you begin, [install Narwhal](index.md) and check the [local fleet requirements](../deploy/local.md). Run the commands below in the Python environment where you installed Narwhal.

<a id="start-the-fleet-under-load"></a>

## Watch the engines change roles

```bash
narwhal dev demo
```

The demo writes `runs/dev/fleet.yaml`, downloads the pinned engine build and model from the default template, and starts the fleet. It keeps eight requests in flight, asking for long replies for the first 30 seconds and sending long prompts for the next 30 seconds.

In the terminal, watch the role column as the workload shifts. When the demo finishes, the JSON summary reports per-phase request and failure counts, role switches, and the final engine split. If a request fails, the command exits with status 1. For the display fields, see [Reading the live view](../observe/live-view.md).

<a id="send-a-request"></a>

## Send your own request

```bash
narwhal dev ask "What is the capital of France?"
```

The JSON response includes the reply, the prefill and decode engine IDs, TTFT, and output tokens per second.

If you found Narwhal useful, [drop a star](https://github.com/narwhal-inference/Narwhal)!

## Remove the fleet

!!! warning

    Copy any logs you want to keep. This command stops the router and engines and deletes `runs/dev`, including the fleet file, downloads, and logs.

```bash
narwhal deploy down --target local --delete
```
