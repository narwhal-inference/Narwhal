---
description: Replay traces or workload shapes against profile cards on CPU, compare adaptive role switching with fixed splits, and export a NarwhalFleet manifest.
type: guide
---

# Simulating fleets with what-if

`narwhal what-if` replays request traces or synthetic workloads against [profile cards](profile-cards.md) on CPU. Use it to size a GPU pool, compare adaptive role switching with static splits, and generate `narwhal-fleet.yaml` before reserving GPUs:

| Task | Option | Output |
| --- | --- | --- |
| [Explore in the terminal app](#explore-workloads-in-the-app) | `narwhal what-if` in an interactive terminal | Guided `Measure` form with live CLI preview and background scorecard |
| [Replay a trace headlessly](#replay-traces-and-synthetic-shapes-headlessly) | `--no-interactive` or `--format json` | Markdown summary on stdout or a `narwhal.command-result` JSON document |
| [Find the smallest passing pool](#size-a-fleet-and-compare-hardware-or-models) | `--find-min-engines` | Smallest engine count meeting `--target-attainment` |
| [Find the arrival-rate cliff](#size-a-fleet-and-compare-hardware-or-models) | `--cliff` | Highest passing request rate per strategy |
| [Compare cards on equal GPUs](#size-a-fleet-and-compare-hardware-or-models) | `--compare` | Ranked hardware, backend, or tensor-parallel options |
| [Simulate an elastic fleet](#simulate-an-elastic-fleet) | `--strategy elastic` | Elastic engine sizing, boot latency, and active GPU-hour cost |

For all CLI options and validation rules, see [`narwhal what-if`](../reference/cli/what-if.md).

## Prerequisites

- `narwhal-inference` installed on a workstation or CI runner (no GPU or live engine required).
- A bundled card slug from `narwhal what-if --list-cards`, or a `.card.json` file from [`narwhal-profile --export-card`](profile-cards.md).
- Optional: a recorded trace file in JSONL or CSV format.

<a id="explore-workloads-in-the-interactive-studio"></a>

## Explore workloads in the app

1. List bundled profile cards to choose a GPU, backend, and model:

    ```bash
    narwhal what-if --list-cards
    ```

    `narwhal what-if` prints each card's slug, GPU SKU, tensor-parallel size, backend, and model name.

2. Launch `narwhal what-if` in an interactive terminal (requires Node.js 22+ or `narwhal-inference[app]`):

    ```bash
    narwhal what-if
    ```

    With no batch flags, `narwhal what-if` opens the `what-if` form on the `Measure` screen. Narwhal lists bundled cards and `.card.json` files within two directory levels while skipping credential files.

    Pass `--card` and `--trace` to prefill those fields when the form opens:

    ```bash
    narwhal what-if --card b200-tp1-vllm-qwen4-35b-a3b-fp8 --trace router-journal.jsonl
    ```

3. Configure and run the study from the form:

    | Key | Action |
    | --- | --- |
    | `Up` / `Down` or `k` / `j` | Move across form controls (`profile card`, `study mode`, `workload shape`, `trace file`, `engines`, `TTFT`, `TPOT`, `rate scale`, `transport`, `fleet output`, `HTML report`). |
    | `Enter` or `Space` | Cycle valid options on a choice control, or edit a text or numeric field. |
    | `1` through `9` or `[` / `]` | Switch between `what-if` and sibling `Measure` forms (`trial`, `profile`, `card`). |
    | `v` | Toggle between `compact` and `comfortable` density. |
    | `/` | Open `Find` to jump to `Deploy`, `Home`, or another command screen. |
    | `q` | Quit the app and restore terminal settings. |

    The line below the controls previews the exact `narwhal what-if ...` CLI command. Select `Run simulation` and press `Enter` to run the study asynchronously in the background while you inspect results or navigate other screens. Export `NO_COLOR=1` to disable ANSI colors.

## Replay traces and synthetic shapes headlessly

Pass `--no-interactive` for plain-text summaries in scripts, or `--format json` for a `narwhal.command-result` JSON object whose `data` field matches `narwhal.simulation-report`.

### Replay a recorded trace

Pass `--trace` with a workload file. With `--trace-format auto` (default), `narwhal what-if` inspects the file extension and first record to choose one of five formats:

| Format | Expected input | Prefix-cache keys |
| --- | --- | --- |
| `journal` | Router request journal JSONL (`arrived`, `input_len`, `output_len`) | `hash_ids` or `prefix_hashes` when present |
| `block-trace` | Block-hash trace JSONL (`timestamp`, `input_length`, `output_length`, `hash_ids`) | `hash_ids` block sequence |
| `usage-jsonl` | OpenAI completion log JSONL (`usage.prompt_tokens`, `usage.completion_tokens`) | Shared session blocks from `session_id` or `conversation_id` and `cached_tokens`, or unique blocks |
| `azure-csv` | Azure LLM inference CSV (`TIMESTAMP`, `ContextTokens`, `GeneratedTokens`) | Synthetic unique blocks |
| `burst-csv` | BurstGPT CSV (`Timestamp`, `Request tokens`, `Response tokens`) | Synthetic unique blocks |

Pass `--window` to clip a time range and `--rate-scale` to test traffic multipliers. Replace `<journal-path>` with your router journal file:

```bash
narwhal what-if \
  --card b200-tp1-vllm-qwen4-35b-a3b-fp8 \
  --trace <journal-path> \
  --window 300..1200 \
  --rate-scale 1.5 \
  --engines 8 \
  --no-interactive
```

### Generate a synthetic workload shape

When `--trace` is unset, pass `--shape` with a built-in preset, a JSON shape file, or an inline phase list. Built-in presets are `phase-shift`, `steady`, `prefill-heavy`, `decode-heavy`, `agentic`, and `burst`:

```bash
narwhal what-if \
  --card b200-tp2-vllm-qwen3-235b-a22b-fp8 \
  --shape "name=ingest,duration=120s,rps=24,in=8192,out=256,arrival=poisson;name=chat,duration=120s,rps=8,in=1024,out=2048,arrival=poisson" \
  --engines 4 \
  --gpu-hour-usd 6.25 \
  --no-interactive
```

Append `prefix=<tokens>,sessions=<count>` to an inline phase to model shared system prompts or multi-turn sessions across virtual prefix caches.

## Size a fleet and compare hardware or models

1. Search from `2` up to `--max-engines` engines for the smallest pool meeting `--target-attainment` (`0.95` by default):

    ```bash
    narwhal what-if \
      --card b200-tp1-vllm-qwen4-35b-a3b-fp8 \
      --shape phase-shift \
      --find-min-engines \
      --max-engines 16 \
      --target-attainment 0.95
    ```

    `narwhal what-if` prints the smallest passing engine and GPU counts, or reports that no pool up to `--max-engines` met the target.

2. Sweep arrival-rate multipliers with `--cliff` to find the highest request rate each strategy sustains within SLO targets:

    ```bash
    narwhal what-if \
      --card b200-tp1-vllm-qwen4-35b-a3b-fp8 \
      --engines 8 \
      --cliff
    ```

3. Rank multiple cards on an equal GPU budget with `--compare`. Pass comma-separated card slugs or `.card.json` paths, or pass `all` to rank every compatible bundled card:

    ```bash
    narwhal what-if \
      --compare b200-tp1-vllm-qwen4-35b-a3b-fp8,b200-tp2-vllm-qwen3-235b-a22b-fp8,b200-tp2-sglang-qwen3-235b-a22b-fp8 \
      --total-gpus 8 \
      --gpu-hour-usd 6.25
    ```

    `narwhal what-if` divides `--total-gpus` by each card's `tp_size` (requiring at least two engines) and ranks cards by SLO attainment and goodput.

## Simulate an elastic fleet

Pass `--strategy elastic` to simulate capacity-weighted `P0` and `P1` fleet sizing alongside adaptive and fixed-split baselines. The simulator evaluates aggregate demand, KV headroom, and overload refusals while excluding `P2` traffic:

```bash
narwhal what-if \
  --card b200-tp1-vllm-qwen4-35b-a3b-fp8 \
  --shape phase-shift \
  --strategy elastic \
  --engines 4 \
  --min-engines 2 \
  --max-engines 8 \
  --boot-latency-s 60 \
  --gpu-hour-usd 4.50 \
  --no-interactive
```

`--min-engines` sets the elastic lower bound (`2` by default). `--max-engines` sets the upper bound (`16` by default), and `--boot-latency-s` models engine startup delay (`60` seconds by default).

After `--boot-latency-s` seconds, the simulator assigns each newly booted engine to the more loaded role. During scale-in, the simulator drains spare prefill engines first to avoid interrupting long decode streams.

The scorecard reports mean active engines, time-weighted `active_gpu_hours`, and scale event counts for `Narwhal Elastic`. When `--gpu-hour-usd` is set, `narwhal what-if` multiplies `active_gpu_hours` by `--gpu-hour-usd` to calculate elastic fleet cost.

## Interpret split comparisons and domain warnings

Each simulation replays identical request arrivals across up to five strategies:

| Strategy | Behavior |
| --- | --- |
| `Narwhal Adaptive` | Runs Narwhal's role controller, predictive admission gate, and prefix-aware placement over virtual engine clocks. |
| `Narwhal Elastic` | Runs the adaptive role controller plus capacity-weighted `P0` and `P1` autoscaling between `--min-engines` and `--max-engines` when `--strategy elastic` is set. |
| `Fixed Split (predictive)` | Pins static prefill and decode engine counts (such as `2P/6D` or `4P/4D`) with predictive admission enabled. |
| `Fixed Split (unbounded)` | Pins the same static splits without predictive admission rejections to expose queue growth during phase shifts. |
| `Aggregated` | Schedules both prefill and decode on every engine when the card includes `decode_prefill_slowdown` and `decode_prefill_max_share`. |

Inspect `dominant_bottleneck` and the `domain` counters before committing to a pool size:

- `dominant_bottleneck` names the primary cause of SLO misses: `none`, `prefill_saturation`, `decode_tpot_saturation`, `kv_capacity_eviction`, `handoff_bandwidth`, `slot_wait`, or `out_of_domain`.
- `narwhal what-if` increments `domain.out_of_domain_requests` for prompts outside `[prefill_min_tokens, prefill_max_tokens]` and `above_measured_requests` above `decode_max_requests`. Reprofile the engine with wider `--prefill-lens` or `--decode-concurrency` values when your traffic exceeds the card's measured bounds.

## Export a NarwhalFleet manifest and HTML report

Pass `--fleet-out` and `--html-out` to write a `NarwhalFleet` manifest for the highest-scoring strategy and a standalone HTML report:

```bash
narwhal what-if \
  --card b200-tp1-vllm-qwen4-35b-a3b-fp8 \
  --trace <journal-path> \
  --engines 8 \
  --ttft-s 2.0 \
  --tpot-s 0.045 \
  --target kubernetes \
  --fleet-out narwhal-fleet.yaml \
  --html-out what-if-report.html
```

Pass `--target ssh` instead of `--target kubernetes` to generate an SSH `NarwhalFleet` template with `example.com` host placeholders. `what-if-report.html` embeds inline SVG charts for strategy attainment, arrival-rate cliffs, split timelines, and latency percentiles with no external network requests.

Replace placeholder checkpoint paths, image digests, or SSH hosts in `narwhal-fleet.yaml` with your environment's values, then run `narwhal deploy plan` and `narwhal deploy run`. Deployment still profiles and calibrates your live engines on target hardware before serving traffic. See [Deploying to Kubernetes](../deploy/kubernetes.md) and [Deploying to SSH hosts](../deploy/ssh.md).
