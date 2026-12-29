---
description: Check standby takeover, restart primary or standby routers, resume from saved state, and recover fenced processes.
type: guide
---

# Recovering a router

Choose the recovery procedure that matches `narwhal fleet status` and `/ready`:

| Situation | Procedure |
| --- | --- |
| One router in a pair stopped | [Check router failover](#check-router-failover). The standby takes over automatically. |
| You want to restart a primary or standby router | [Restart a router](#restart-a-router) |
| A single router must keep roles and counters across a restart | [Resume a single router from its saved state](#resume-a-single-router-from-its-saved-state) |
| `/health` reports `fenced` and `/ready` returns HTTP 503 | [Recover a fenced router](#recover-a-fenced-router) |

For lease and takeover mechanics, see [Router lease and failover](../concepts/router-failover.md). For CLI flags, see [`narwhal-serve`](../reference/cli/narwhal-serve.md). For symptoms these procedures do not clear, see [Routers and failover](../troubleshooting/routers.md).

## Prerequisites

- Run commands from your fleet directory, or pass `--fleet FILE` (see [Commands and routes](index.md#commands-and-routes)).
- On SSH hosts, pass `--run RUN` when the default run directory is elsewhere.
- On Kubernetes, pass `--target kubernetes` to `narwhal` commands.
- Check router URLs and lease state with `narwhal fleet status` (see [Checking fleet state](state.md)).

<a id="verify-router-failover"></a>

## Check router failover

In a router pair, the standby takes over automatically when the primary stops responding. You do not need to run a command to trigger takeover.

While standing by, `/ready` reports `shadowing`. The standby polls the primary every 0.25 s and attempts takeover after four failed probes using handoffs up to 30 s old. Set those thresholds with `--standby-probe-interval`, `--standby-takeover-after`, and `--standby-max-handoff-age`.

Once the standby acquires the lease, it restores roles, ejections, lifecycle state, and counters from the handoff. Next, it checks each engine's process identity and logs `TAKEOVER: claimed epoch`.

### Check the new lease holder

1. Read the live router pair state:

    ```bash
    narwhal fleet status
    ```

    `status` shows the new primary as `holds the lease, ready` and increases the lease epoch by one. Until the former primary returns as standby, `status` exits with status `3` and prints `no router stands by to take over`.

### Recover the former lease holder

A router that fails to renew its lease fences itself, stops serving requests, and reports `lease renewal failed`. Once the standby acquires the lease, the fenced process exits with status `3`. On SSH hosts, Docker restarts the container automatically as standby for the new primary.

1. On SSH hosts, if the former primary container stayed stopped, start it again:

    ```bash
    narwhal deploy run
    ```

    `router-start` checks the lease first. When the peer holds the lease, `router-start` prints `router-start: the lease is held by <holder>`, and the recovered container shadows that primary.

2. Run `narwhal fleet status` to check both routers:

    ```bash
    narwhal fleet status
    ```

    The new primary reports `holds the lease, ready`, and the recovered peer reports `not ready (shadowing)`.

## Restart a router

On a stop signal, a router marks itself not ready, stops listening, saves its state handoff, and releases the lease. In-flight requests have the graceful shutdown timeout to finish. In a pair, the standby takes over as in [Check router failover](#check-router-failover).

On SSH hosts, upgrading the CLI can change router container mounts. When mounts change, the next `narwhal deploy run` restarts all routers. In a pair, the standby takes the lease during the restart and returns it afterward.

### Restart one router in a pair

In a router pair, `narwhal fleet restart --role` refuses with exit status `1` if the peer router is not ready.

1. Run `narwhal fleet restart` with `--role router` or `--role standby-router`:

    On SSH hosts:

    ```bash
    narwhal fleet restart --role router
    narwhal fleet restart --role standby-router
    ```

    On Kubernetes:

    ```bash
    narwhal fleet restart --role router --target kubernetes
    narwhal fleet restart --role standby-router --target kubernetes
    ```

2. Read the three step lines printed by the command: `stop`, `start`, and `verify`.

    - On SSH hosts, `restart` stops the container over SSH and runs the deployment stages that start it again.
    - On Kubernetes, the fleet controller removes pod `router-0` (`router`) or `router-1` (`standby-router`) and reconciles the pair.

3. Check the exit status:

    | Exit status | Meaning | Next action |
    | :---: | --- | --- |
    | `0` | One router holds the lease and is ready, and the peer shadows it. | None. |
    | `1` | Pre-stop check refused because the peer router is not ready. | Recover the peer router first. |
    | `4` | A step (`stop`, `start`, or `verify`) failed. | Run the recovery command printed after `Continue with:`. |

### Restart a single router

!!! warning

    A single router stops serving requests until its new container starts and passes readiness checks.

1. Pass `--allow-outage` with `--role router` to accept the serving interruption:

    ```bash
    narwhal fleet restart --role router --allow-outage
    ```

    `restart` prints an outage warning on standard error before stopping the container, then waits until the router is ready again. If Docker restarts a crashed container automatically, `narwhal deploy status` reports `restarted and checked`.

### Standby checks during `router-start` on SSH hosts

Before starting the primary on SSH hosts, `router-start` checks the standby container:

- When the standby uses different lease options, `router-start` removes the standby container.
- When the standby shares lease options and serves a different fleet file or engine set, `router-start` stops and retains the container. After primary startup passes, `router-start` removes the retained container.

If primary startup fails, `router-start` handles the retained standby based on the primary host state:

| Condition | Result |
| --- | --- |
| Primary host runs zero router containers | `router-start` starts the retained standby again. The standby acquires the lease once takeover checks pass. |
| `router-start` cannot reach the primary host | `router-start` starts the retained standby again and reports that it could not check the primary host. |
| Primary host still runs a router container | The standby stays stopped, and `router-start` prints its `docker start` command. |
| Docker removed, replaced, or already started the standby container | `router-start` names the standby host. Run `docker ps -a` on that host to check container state. |

When `router-start` sees zero routers on the primary host and starts the retained standby again, it prints:

```text
router-start: <primary>'s router did not start; started <standby>'s halted router again, which takes the lease and serves when its takeover checks pass
```

## Resume a single router from its saved state

A single-router fleet does not have a standby holding a live copy of state. By default, a restart reloads the fleet file and resets engine roles and request counters. With `recovery.resume`, the router restores roles, ejections, lifecycle state, and counters from `recovery.state_path`. Routers started with `--standby-of` ignore `recovery.resume` because they copy state from the primary.

### Turn resume on

1. Set `spec.recovery.resume` to `true` in `narwhal-fleet.yaml` (see [Engine recovery](../reference/configuration/recovery.md)):

    ```yaml
    spec:
      recovery:
        resume: true
    ```

2. Run `narwhal deploy run` to apply the configuration. For a manually started process, pass `--resume` to `narwhal-serve`.

### Check the resumed router

1. Check the router logs for `handoff applied:`. That line reports handoff age, restored role and ejection counts, and restored request counters.

!!! warning

    When a router rejects its saved handoff and the fleet defines an engine contract, the router keeps all engines out of placement. `/ready` reports `whole-wave restart required: handoff rejected: ...`. Follow [Restarting engines](restart-engines.md#restart-the-entire-fleet-under-whole_wave).

A router rejects any handoff that lists a different engine set, changes `recovery.engine_restart_policy`, or omits an available engine's process identity.

## Recover a fenced router

A fenced router reports `fenced` on `/health` and returns HTTP 503 on `/ready`. Read the `reason` field on `/ready` and run the matching action:

| `reason` | Action |
| --- | --- |
| `lease renewal failed` | Lease store contact dropped. Serving resumes if contact returns before takeover. Otherwise the process exits and restarts as standby. Restore the witness (SSH) or Lease (Kubernetes). |
| `lease unavailable: ...` | The router cannot reach the lease store to acquire the lease. Restore the lease store. |
| `no fresh handoff` | The latest handoff exceeds `--standby-max-handoff-age`. See [The standby does not take over](../troubleshooting/routers.md#the-standby-does-not-take-over). |
| `no fresh handoff: incompatible handoff version ...` | The primary and standby run incompatible handoff versions. Stop both and start both on one release (see [Upgrading a fleet](upgrade.md#upgrade-manually-started-routers)). |
| `lease held by another router` | A standalone router started while another process holds its lease. Stop the other process, or pass `--standby-of`. |

For other `/ready` reasons, see [Routers and failover](../troubleshooting/routers.md).

Recovery finishes once `/health` reports a status other than `fenced`. On the primary, `/ready` returns HTTP 200 unless another `reason` applies. On the standby, `/ready` returns HTTP 503 and sets `reason` to `"shadowing"`.
