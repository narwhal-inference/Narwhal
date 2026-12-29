---
description: Diagnose and recover engines that are ejected, quarantined, on probation, or refused readmission.
type: troubleshooting
---

# Engines

Check the engine's placement state first to separate out-of-placement engines from slow decode engines still serving traffic. For background on failure detection and membership transitions, see [Engine health](../concepts/engine-health.md) and [Engine lifecycle and membership](../concepts/engine-lifecycle.md).

## Finding the state of an engine

`narwhal fleet status` prints one line per engine as `<engine>: <role>, <state>, in placement` or `out of placement`, followed by any `ejected`, `draining`, `quarantined`, or `leaving` flags. Under `Differs from the fleet file:`, `status` lists each out-of-service engine as `<engine>: <difference>: <error>` and exits with status 3 while any engine differs.

| Symptom | Traffic status | Section |
| --- | --- | --- |
| `out of placement` with flag `ejected` | Receives no new requests | [An engine is ejected](#an-engine-is-ejected) |
| `<engine>: blocked: <error>` under `Differs from the fleet file:` | Fails automatic readmission checks | [An ejected engine does not return](#an-ejected-engine-does-not-return) |
| `readmit <engine> at <router>: refused: <reason>` | Refused manual readmission | [A readmission request is refused](#a-readmission-request-is-refused) |
| `out of placement` with flag `quarantined` | Held out pending probe or timer | [An engine is quarantined](#an-engine-is-quarantined) |
| Listed under `probation` in `/narwhal/state` | Stays in placement with reduced traffic | [An engine is on probation](#an-engine-is-on-probation) |

You can also inspect engine health directly through HTTP routes, metrics, and journal events:

- [`/narwhal/state`](../reference/http-api/state.md): `ejected`, `quarantined`, and `probation` engine lists, `holds`, `breaker.ejections`, `breaker.failures`, `breaker.verifying`, `breaker.probes`, and `health.<engine>`.
- [`/narwhal/lifecycle`](../reference/http-api/control.md): `engines.<engine>.state`, `error` (failed checks), and `checks` (passed checks).
- [Engine and runtime metrics](../reference/telemetry/engine-metrics.md): `narwhal_engine_ejections_total` (by `cause`) and `narwhal_engine_breaker_streak` (consecutive failures by class).
- [Request journal](../reference/files/journal.md): `engine_ejected`, `engine_hold_started`, `engine_hold_ended`, `engine_probe`, and `engine_readmitted` events with timestamps and causes.

## An engine is ejected

When the router ejects an engine, `narwhal fleet status` reports `out of placement, ejected`, `narwhal_ejected{iid="<engine>"}` equals 1, and remaining engines absorb new requests. The router logs the ejection (for example, `ejected <engine>: /health silent on <n> consecutive sweeps, no traffic needed` or `ejected <engine>: inference probe failed (<leg> leg failed <class>)`).

Read the `cause` label on `narwhal_engine_ejections_total` or the `engine_ejected` journal event and apply the matching fix:

| `cause` | Trigger | Action |
| --- | --- | --- |
| `connection` | `recovery.eject_after` consecutive requests could not connect to the engine. | Check that the engine process runs and is reachable from the router host. Save its log before restarting. |
| `liveness` | `/health` did not respond on `recovery.liveness_misses` consecutive liveness sweeps. | Check that the engine process runs and is reachable from the router host. Save its log before restarting. |
| `health_probe` | `recovery.eject_after` consecutive requests timed out or returned overload errors, and `/health` then failed to respond. | Check that the engine process runs and is reachable from the router host. Save its log before restarting. |
| `inference_probe` | `recovery.eject_after` consecutive requests failed, and the router's own probe request through the engine also failed. | Inspect the engine log for the failing request. |
| `drift` | Decode token intervals stayed above the profiled band while on probation. | Diagnose slow decoding in [An engine is on probation](#an-engine-is-on-probation). |
| `process_identity` | The attested process changed, the router could not read its attestation, or the attestation mismatched `engine_contract`. | If the engine restarted outside `narwhal deploy`, follow [Restarting engines](../operate/restart-engines.md). |
| `profile_generation` | The stored profile does not match the running engine. | Reprofile the engine. See [Profiling engines](../measure/profiling.md). |
| `role_switch` | The engine failed to finish a role change ordered by the role controller. | Inspect the engine log for the failed role-switch request. |

For threshold settings, see [Engine recovery](../reference/configuration/recovery.md).

Under the default `individual` policy, the router probes `/health` on each ejected engine every `recovery.readmit_every` monitoring intervals and runs readmission checks on any engine that responds. Run `narwhal fleet status` afterward to check that the engine returns to `active, in placement`.

When `recovery.engine_restart_policy` is `whole_wave`, the router does not readmit a single ejected engine. Instead, the router blocks every engine with `an engine was excluded` until you restart the entire wave. See [Restarting engines](../operate/restart-engines.md).

## An ejected engine does not return

When an ejected engine fails readmission checks, `narwhal fleet status` lists `<engine>: blocked: <error>` under `Differs from the fleet file:`, and the router logs `held <engine> out: recovery validation failed: <error>; trying again in <n>s`. The router retries after 5, 10, 20, and 40 seconds, then every 60 seconds.

`engines.<engine>.error` in `/narwhal/lifecycle` joins all failed checks with semicolons, while `checks` lists checks that passed prior to the failure:

| Error | Cause |
| --- | --- |
| `health did not answer 200` | The engine's `/health` endpoint did not return HTTP 200. |
| `attestation_url is not configured` | The engine entry omits `attestation_url`. |
| `attestation unreadable: <error class>` | The attestation sidecar did not return valid JSON. |
| `process identity unreadable: <error class>` | The router could not read the attested process identity. |
| `attestation: <failures>` | The attestation does not match `engine_contract` in the router fleet file. |
| `<engine> has no loaded profile; reprofile before admission` | The profile store omits this engine. |
| `engine is not attested for its current process` | No attestation matches the engine's running process. |
| `model list unreadable: <error class>` | The engine's `/v1/models` endpoint did not respond. |
| `serves <names>, expected <model>` | The engine serves a model name that does not match the fleet. |
| `model identity: <disagreement>` | The engine loaded different model weights or metadata than in-service engines. |
| `role switch failed: <error>` | The engine did not switch to the requested role. |
| `engine process did not restart after drain` | You drained the engine for a restart, and the pre-drain process is still running. |
| `generation failed: <error class>` | A one-token completion probe to the engine failed. |
| `fabric validation requires an eligible peer` or `fabric validation requires a peer in the opposite role` | No in-service peer engine is available to test a KV handoff with this engine. |
| `fabric <source>-><target>: <error class>: <error>` | A KV handoff probe between this engine and a peer failed. |
| `final health failed after fabric validation` | `/health` stopped responding during readmission checks. |
| `identity changed or unavailable during validation: <error class>` | The engine process or its attestation changed mid-check. |
| `readmission requires a complete engine_contract` | The router fleet file does not define a complete `engine_contract`. |

1. Read `engines.<engine>.error` in `/narwhal/lifecycle` or the `narwhal fleet status` output, and fix each reported cause. For attestation details, see [Engine attestation](../concepts/attestation.md).
2. If `narwhal fleet status` prints `<engine> needs a relaunch: its peers' KV transfers to its process fail, as after a long freeze.`, every failure was a KV fabric error and the engine process must restart. On SSH hosts, stop the engine container on its host and run `narwhal deploy run --run <run>`. On Kubernetes, delete the engine pod.
3. Wait for the next retry or run `narwhal fleet readmit <engine>`.
4. Run `narwhal fleet status` to check that the engine reports `active, in placement`.

## A readmission request is refused

`narwhal fleet readmit <engine>` fails with `readmit <engine> at <router>: refused: <reason>`.

| Reason | Cause and action |
| --- | --- |
| `<engine> is <state>, expected drained or blocked` | Manual readmission applies only to `drained` or `blocked` engines. For `draining`, wait or run `narwhal fleet drain --wait`. Active ejected engines return automatically. |
| `<engine> has no recorded pre-restart process identity` | The drain could not record the pre-restart process. Read `engines.<engine>.error` in `/narwhal/lifecycle`, fix the attestation sidecar, and drain the engine again. |
| `readmission must name exactly one engine` | A request named multiple engines outside a whole-wave restart. `narwhal fleet readmit` sends one request per engine. |
| `an active whole wave must be validated and readmitted as one engine set` | A whole-wave restart is active on the router. Pass every engine in the wave to a single `narwhal fleet readmit` command. |
| `whole-wave readmission must name the active wave's complete engine set` | The listed engines do not match the active wave's engine set. |
| `readmission validation failed; <error>; passed checks: <checks>` | One or more readmission checks failed. Match `<error>` in [An ejected engine does not return](#an-ejected-engine-does-not-return). |
| `router <url> no longer controls the fleet (<reason>); the request was sent to no other router, so run the command again` | The router lost its lease during the request. Rerun the command. See [Routers and failover](routers.md). |
| `<reason>; the fleet's engines are <engines>` | The command named an unknown engine ID. Use one of the listed IDs. |

If you pass only a subset of an active whole wave to `narwhal fleet readmit`, the CLI exits without sending a request and prints `the router holds a whole-wave restart whose members <engines> this readmission does not name`.

For the full drain and readmission workflow, see [Draining and readmitting engines](../operate/drain.md).

## An engine is quarantined

When the router quarantines an engine, `narwhal fleet status` reports `out of placement, quarantined` and `narwhal_engine_quarantined{iid="<engine>"}` equals 1. `holds` in `/narwhal/state` and the `kind` label of `narwhal_engine_held` classify the hold:

| `kind` | Trigger and release |
| --- | --- |
| `inference` | `recovery.eject_after` consecutive requests failed with an engine error, failed KV handoff, or broken stream. The router holds the engine out until its verification probe passes (retrying every `recovery.readmit_every` monitoring intervals). A failed probe ejects the engine with cause `inference_probe`. |
| `timed` | A single request leg failed on the engine. The router holds the engine out for `recovery.failure_quarantine_s` seconds (`remaining_s` shows time left). The default of `0` disables timed holds. |

If an engine is the sole live engine in its role, the router keeps it in placement during inference verification and logs `<engine> stays live during inference verification: it alone serves its role`.

1. Inspect `breaker.verifying` and `breaker.probes` in `/narwhal/state`, or `narwhal_engine_probes_total`, for probe outcomes (`passed`, `failed`, `inconclusive`, `unavailable`, `producer_failed`, or `consumer_failed`).
2. If the `engine_probe` journal event records `inconclusive` with `no_producer` or `no_consumer`, return an engine in the missing peer role to service so the handoff probe can run.
3. For `producer_failed` or `consumer_failed`, the peer leg of the probe failed. Check the peer engine log alongside this engine's log.
4. Inspect the engine log for the original request failures.
5. Check `narwhal fleet status` and `narwhal_engine_hold_ends_total` (`cause` is `verification` after a passed probe, `expired` after a timed hold, or `ejected` after an ejection) to see that the hold ended.

## An engine is on probation

An engine on probation appears under `probation` in `/narwhal/state` and sets `narwhal_probation_instances{iid="<engine>"}` to 1. The engine stays in placement, and the scheduler reduces traffic routed to it.

The router logs `health: probation <engine> - drift <score>x over its own <band>x band, <n> windows`, where `<score>` is the observed decode token interval divided by the profiled interval:

- An engine enters probation after `recovery.health.probation_windows` consecutive windows above its drift band.
- An engine leaves probation after `recovery.health.recovery_windows` consecutive windows within the band (`health: <engine> recovered`), or after its last decode stream finishes following a switch to prefill (`health: <engine> left probation in the prefill role`).
- The router ejects the engine with cause `drift` after `recovery.health.evict_windows` consecutive windows above the band.

1. Compare the engine against other decode engines. When most engines drift together, the router does not single out one engine because fleet-wide load or profiling is the cause.
2. Check the engine host for another process sharing the GPU.
3. Inspect `health.<engine>` in `/narwhal/state`. Rising `undersampled` counts with a flat `scored` count mean windows have too few decode samples for a verdict. The engine stays on probation until it decodes more traffic.
4. If the engine configuration or host changed after profiling, reprofile the engine. See [Profiling engines](../measure/profiling.md).

If a drifting engine is the only live engine in its role, the router keeps it on probation and logs `health: <engine> drifts past the band but alone serves its role; probation stands, eviction refused`. Eviction waits until another engine joins that role.
