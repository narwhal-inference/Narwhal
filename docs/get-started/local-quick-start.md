---
description: Run a four-engine local demo with narwhal dev demo, send a prompt, and clean up.
type: guide
---

# Local quick start

Start four llama.cpp engines and a router locally, watch them switch roles under shifting load, send a prompt, and delete the fleet.

## Prerequisites

- [Install Narwhal](index.md) and activate its Python virtual environment.
- Check your machine against the [local fleet requirements](../deploy/local.md).

<a id="start-the-fleet-under-load"></a>

## Watch the engines change roles

```bash
narwhal dev demo
```

`demo` writes `runs/dev/fleet.yaml`, downloads the pinned engine build and model from the default template, and starts the fleet. It keeps eight requests in flight: 30 seconds of long replies followed by 30 seconds of long prompts.

Watch the role column in the terminal as the workload shifts. At the end, `demo` prints a JSON summary with per-phase request and failure counts, role switches, and the final split. `demo` exits with status 1 if any request fails. See [Reading the live view](../observe/live-view.md) for the live columns.

<a id="send-a-request"></a>

## Send your own request

`demo` leaves the fleet running. Send a prompt through the router:

```bash
narwhal dev ask "What is the capital of France?"
```

`ask` prints a JSON object with the reply, the prefill and decode engine IDs, TTFT, and output tokens per second.

If you found Narwhal useful, [drop a star](https://github.com/narwhal-inference/Narwhal)!

<a id="remove-the-fleet"></a>

## Stop and delete the fleet

!!! warning

    Copy any logs you want to keep first. `down --delete` stops the router and engines and deletes `runs/dev`, including its fleet file, downloads, and logs.

```bash
narwhal deploy down --target local --delete
```
