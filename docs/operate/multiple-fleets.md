---
description: Save names for local, SSH, and Kubernetes fleets, watch and operate them together, and balance requests behind one local HAProxy endpoint.
type: guide
---

# Managing multiple fleets

Register short names for fleets across local run directories, remote workstations, SSH hosts, and Kubernetes namespaces. You can then watch them together, run multi-fleet commands, and balance client traffic behind `narwhal fleets endpoint`.

For full CLI option tables, see [`narwhal fleets`](../reference/cli/narwhal.md#narwhal-fleets-add) and [`narwhal fleet`](../reference/cli/fleet.md).

## Prerequisites

- `narwhal-inference` installed on your workstation.
- One or more deployed fleets (local run directories, SSH `narwhal-fleet.yaml` files, or Kubernetes `NarwhalFleet` resources).
- For `narwhal fleets endpoint up`: HAProxy 3.4 or later on `PATH`, or Docker / Podman able to run the pinned HAProxy image.

## Name and list fleets

Narwhal stores saved fleet names in `$XDG_CONFIG_HOME/narwhal/fleets.json` (`~/.config/narwhal/fleets.json` by default) with file mode `0600`.

1. Register each fleet with `narwhal fleets add <name> [<location>]`:

    ```bash
    narwhal fleets add local-dev runs/dev
    narwhal fleets add lab-box ops@192.0.2.20:runs/dev
    narwhal fleets add prod-ssh ~/fleets/prod/narwhal-fleet.yaml --url http://192.0.2.30:8000
    narwhal fleets add prod-k8s ~/fleets/k8s/narwhal-fleet.yaml --namespace narwhal --url https://narwhal.example.com
    ```

    Pass `--url` for SSH or Kubernetes fleets when clients reach the fleet through an external load balancer or tunnel URL.

2. Verify the registered targets and locations:

    ```bash
    narwhal fleets list
    ```

    `narwhal fleets list` prints each saved name alongside its target (`local`, `ssh`, or `kubernetes`) and resolved path, `HOST:DIR`, or namespace. You can also add or remove saved names in the terminal app from `Home` (`a`) or the `Endpoint` tab (`4`) in `Deploy`.

3. Remove a saved name without stopping its processes when you finish working with it:

    ```bash
    narwhal fleets forget lab-box
    ```

## Watch and inspect multiple fleets together

1. Run `narwhal` on an interactive terminal to watch all local and saved fleets side by side on `Home`:

    ```bash
    narwhal
    ```

    `Home` polls each fleet independently, aggregates reachable counts and role splits in the top bar, and highlights fleets with degraded engines or unreachable routers. Press `n` to jump to the next fleet needing attention, or press `Enter` to open one fleet.

2. Pass comma-separated saved names to `--fleet` on read-only commands to inspect several fleets in one call:

    ```bash
    narwhal fleet status --fleet local-dev,prod-ssh
    narwhal fleet explain --fleet local-dev,prod-ssh --format json
    ```

    In `--format json` mode, multi-fleet commands return per-fleet outcomes under `data.fleets`.

## Balance traffic across fleets with a local endpoint

`narwhal fleets endpoint` supervises a local HAProxy frontend that routes `/v1/models`, `/v1/completions`, and `/v1/chat/completions` across two or more saved fleets weighted by slot capacity. HAProxy balances requests across fleets that serve the same model. When fleets serve distinct models, HAProxy routes each request by its `model` field.

!!! warning

    Binding `narwhal fleets endpoint up` beyond `127.0.0.1:8080` exposes unauthenticated model routes to any host that can reach the port. Keep the default loopback bind so only local processes can connect. Place an authenticating proxy in front of HAProxy before exposing it on a LAN or public interface.

1. Start the local endpoint across all saved fleets, or list specific fleet names:

    ```bash
    narwhal fleets endpoint up local-dev prod-ssh
    ```

    For `HOST:DIR` workstation fleets without a direct `--url`, Narwhal opens and supervises local SSH Unix-socket forwards automatically. Override a fleet's client URL at startup with `--url <fleet>=<http-url>`, or change the listen port with `--bind 127.0.0.1:18080`.

2. Check the endpoint state, bind URL, served models, and computed HAProxy weights:

    ```bash
    narwhal fleets endpoint status
    ```

    Wait until `status` reports `running` and lists each upstream fleet with its slot count and weight.

## Send load across fleets

Send prompts or two-phase demo traffic through multiple saved fleets or the active local endpoint:

1. Stream a single prompt or run a concurrent burst across named fleets:

    ```bash
    narwhal fleet ask "Give two reasons to separate prefill from decode." --fleet local-dev,prod-ssh
    narwhal fleet ask --repeat 16 --concurrency 4 --fleet local-dev,prod-ssh
    ```

    With multiple fleet names, Narwhal routes requests through the active or ephemeral loopback endpoint. The output reports combined and per-fleet latency and throughput.

2. In the terminal app, press `5` (`Ask`) and press `[` or `]` to select `multi-fleet endpoint (127.0.0.1:8080)` as the chat target. Each completed turn reports which upstream fleet and engines served the reply.

3. Drive two-phase role-switch load across local or `HOST:DIR` workstation fleets:

    ```bash
    narwhal dev demo --fleet local-dev,lab-box --phase-seconds 30 --concurrency 8
    ```

## Stop the endpoint and fleets

1. Stop the local HAProxy endpoint and close its supervised SSH forwards:

    ```bash
    narwhal fleets endpoint down
    ```

2. Stop multiple saved fleets in one command by passing comma-separated names to `narwhal deploy down`:

    ```bash
    narwhal deploy down --fleet local-dev,lab-box
    ```

    Add `--delete` (and confirm, or pass `--yes` in scripts) only when you want to delete local run directories from disk.
