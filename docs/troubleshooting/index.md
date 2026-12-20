---
description: Match fleet symptoms to the right troubleshooting guide, organized by deployment, router, engine, and request failures.
type: troubleshooting
hide:
  - toc
---

# Troubleshooting

Use these pages when a fleet fails to deploy or doesn't serve as expected. Before making repairs, save logs, state, and configuration with [Collecting diagnostics](../operate/diagnostics.md).

Find the first symptom you see and follow its link. Stopped deployments and finished deployments with unready routers have different causes, so they appear in separate sections below.

| Symptom | Reported by |
| --- | --- |
| **Deployment stopped** | |
| [`narwhal: deploy run: <host>: <problem>` before the first stage](deploy.md#run-stops-before-the-first-stage) | `narwhal deploy run` on SSH hosts |
| [A stage ends `failed` or `timeout`](deploy.md#a-stage-stops-the-run) | `narwhal deploy run` and `narwhal deploy status` on SSH hosts |
| [`Stalled` is `True`, or the fleet has no status](kubernetes.md#read-the-fleets-conditions) | NarwhalFleet conditions |
| [`<stage> failed:`](local.md) | `narwhal deploy run --target local` |
| **Deployment finished, fleet isn't serving** | |
| [HTTP 503 with `"status": "not_ready"` and a `reason`](routers.md#ready-returns-http-503) | Router `/ready` |
| [`"status": "fenced"`](routers.md#the-router-is-fenced) | Router `/health` |
| [`Ready` is `False` with reason `EngineNodeNotReady`](kubernetes.md#an-engine-node-is-not-ready) | NarwhalFleet conditions |
| [`Ready` is `False` with reason `EnginesHeld`](kubernetes.md#the-routers-keep-engines-out-of-placement) | NarwhalFleet conditions |
| [A live check is `changed`, `gone`, `restarted, not checked`, or `unreadable`, and `status` exits with status 3](deploy.md#status-reports-a-degraded-fleet) | `narwhal deploy status` on SSH hosts |
| [`<run directory>: degraded`](local.md#status-reports-degraded) | `narwhal deploy status --target local` |
| **Router** | |
| [`narwhal-serve` exits with `configure router from`, `load fleet`, or `a startup check failed`](routers.md#router-startup-failures) | `narwhal-serve` stderr |
| [`no router stands by to take over`](routers.md#the-primary-has-no-standby) | `narwhal fleet status` |
| [Two routers report `narwhal_router_ready` 1, and `NarwhalMultipleRoutersReady` fires](routers.md#two-routers-are-ready) | Router metrics and alerts |
| **Engine** | |
| [An engine is `out of placement` with flag `ejected`](engines.md#an-engine-is-ejected) | `narwhal fleet status` |
| [An engine is `out of placement` with flag `quarantined`](engines.md#an-engine-is-quarantined) | `narwhal fleet status` |
| [An engine appears under `Differs from the fleet file:` as `blocked`](engines.md#an-ejected-engine-does-not-return) | `narwhal fleet status` |
| [`readmit <engine> at <router>: refused: <reason>`](engines.md#a-readmission-request-is-refused) | `narwhal fleet readmit` |
| [An engine appears under `probation`](engines.md#an-engine-is-on-probation) | `/narwhal/state` |
| **Completion request** | |
| [HTTP 429 with error type `server_overloaded_error`](requests.md#http-429-with-a-projected-ttft) | Completion response |
| [HTTP 503 with error type `not_ready` or `standby`](requests.md#http-503-with-router-is-not-ready) | Completion response |
| [HTTP 503 with error type `backend_unavailable` or `no_schedulable_engines`](requests.md#http-503-with-no-engines-are-available-or-engine-capacity-is-unavailable) | Completion response |
| [HTTP 504](requests.md#http-504) | Completion response |
| [HTTP 502](requests.md#http-502) | Completion response |
| [`narwhal_slo_met_total` rises more slowly than `narwhal_served_total`](requests.md#requests-complete-outside-the-slo) | Router metrics |

<div class="grid cards" markdown>

-   [Deployment stages](deploy.md)

    ---

    A stage of `narwhal deploy run` fails on SSH hosts.

-   [Kubernetes fleets](kubernetes.md)

    ---

    A NarwhalFleet doesn't reach `Ready`.

-   [Local fleets](local.md)

    ---

    A single-machine fleet fails to download, start, or verify.

-   [Engines](engines.md)

    ---

    The router ejects, quarantines, probates, or refuses to readmit an engine.

-   [Routers and failover](routers.md)

    ---

    A router fails to start, isn't ready, is fenced, won't take over, or shares readiness with another router.

-   [Requests and latency](requests.md)

    ---

    Completion requests return HTTP 400, 404, 413, 429, 502, 503, or 504, or miss the SLO.

</div>
