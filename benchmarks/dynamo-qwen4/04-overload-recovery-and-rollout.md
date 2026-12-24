# Track 4: Overload Protection, Worker `SIGKILL` Recovery, and Live Rolling Upgrades

Status: **Pending execution** (Task 5, `#1370`).

## 15-minute open-loop overload step (`0.7x -> 1.4x -> 0.7x` capacity)

| Configuration | `1.4x` spike SLO goodput (`req/s`) | Admitted `p99` TTFT (ms) | HTTP `429` count | Timeout / `5xx` count | Recovery time to `< 2.1 s` TTFT (s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Narwhal (predictive admission) | TBD | TBD | TBD | TBD | TBD |
| Dynamo `8x` Aggregated | TBD | TBD | TBD | TBD | TBD |
| Dynamo `4/4` Disaggregated | TBD | TBD | TBD | TBD | TBD |

## Worker `SIGKILL` recovery under steady `0.7x` load

| Configuration | Killed worker role | HTTP `5xx` count | Time to eject (s) | Time to readmit after restart (s) |
| --- | --- | ---: | ---: | ---: |
| Narwhal | Prefill (`1` of `4`) | TBD | TBD | TBD |
| Narwhal | Decode (`1` of `4`) | TBD | TBD | TBD |
| Dynamo `4/4` Disaggregated | Prefill (`1` of `4`) | TBD | TBD | TBD |
| Dynamo `4/4` Disaggregated | Decode (`1` of `4`) | TBD | TBD | TBD |

## Live rolling engine upgrade (`narwhal deploy roll` across 8 engines at `0.7x` load)

| Operation | Engines rolled | Offered requests | HTTP `200` | HTTP `5xx` | Total rollout wall time (s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `narwhal deploy roll` (SSH hosts) | 8 | TBD | TBD | TBD | TBD |

## Control-plane operational footprint (single-node / SSH multi-host)

| Stack | External coordination daemons required | Live P/D role change mechanism | Live engine image upgrade without Kubernetes |
| --- | --- | --- | --- |
| Narwhal | `0` (in-router state + engine attestation sidecar) | In-place HTTP role flip (`0` weight reloads) | `narwhal deploy roll` (`1` engine at a time, dual-build fencing) |
| NVIDIA Dynamo | `etcd` + `NATS` | Static at launch (or Kubernetes Planner pod restart + weight reload) | Not built-in outside Kubernetes rolling deployments |
