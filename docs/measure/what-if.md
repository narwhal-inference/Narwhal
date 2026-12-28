---
description: Replay traces or workload shapes against profile cards on CPU, compare adaptive role switching with fixed splits, and export a NarwhalFleet manifest.
type: guide
---

# Simulating fleets with what-if

`narwhal what-if` replays request traces or synthetic workload shapes against sample-verified profile cards on CPU. Use it to size a GPU pool, compare adaptive role switching against fixed prefill and decode splits, and write a starter `narwhal-fleet.yaml` before reserving hardware.

| Task | Select with | Output |
| --- | --- | --- |
| [Explore in the terminal studio](#explore-workloads-in-the-interactive-studio) | `narwhal what-if` in an interactive terminal | Live Braille load charts, role ribbon, and strategy scorecard |
| [Replay a trace headlessly](#replay-traces-and-synthetic-shapes-headlessly) | `--no-interactive` or `--format json` | Markdown summary on stdout or a `narwhal.command-result` JSON document |
| [Find the smallest passing pool](#size-a-fleet-and-compare-hardware-or-models) | `--find-min-engines` | Smallest engine count meeting `--target-attainment` |
| [Find the arrival-rate cliff](#size-a-fleet-and-compare-hardware-or-models) | `--cliff` | Highest passing request rate for each strategy |
| [Compare cards on equal GPUs](#size-a-fleet-and-compare-hardware-or-models) | `--compare` | Ranked hardware, backend, or tensor-parallel options |

For every command option and validation rule, see [`narwhal what-if`](../reference/cli/what-if.md). To export a profile card from your own hardware, see [Exporting and sharing profile cards](profile-cards.md).

## Prerequisites

- `narwhal-inference` installed on a workstation or CI runner. `narwhal what-if` runs on CPU and never contacts a GPU or live engine.
- A bundled profile card slug from `narwhal what-if --list-cards`, or a `.card.json` file exported by `narwhal-profile --export-card`.
- Optional: a recorded trace file in a supported JSONL or CSV format when replaying production traffic.

## Explore workloads in the interactive studio

1. List the bundled profile cards to pick a hardware, backend, and model combination:

    ```bash
    narwhal what-if --list-cards
    ```

    The command prints each card's slug, GPU SKU, tensor-parallel size, backend, and model name.

2. Start `narwhal what-if` in an interactive terminal:

    ```bash
    narwhal what-if
    ```

    Running `narwhal what-if` with no arguments opens the card and workload picker, scanning up to three directory levels for local `.card.json` files, router journals, and fleet manifests while skipping credential files. Type to filter cards by slug, model, or backend, press `Tab` to cycle synthetic presets, and press `Enter` to open the flight deck.

    To open the flight deck directly on a specific card and trace, pass `--card` and `--trace`:

    ```bash
    narwhal what-if --card b200-tp1-vllm-qwen4-35b-a3b-fp8 --trace router-journal.jsonl
    ```

3. Adjust fleet parameters with single-key shortcuts while watching SLO attainment, role switches, and `2x4` Unicode Braille load curves update in place:

    | Key | Action |
    | --- | --- |
    | `Up` / `Down` | Increase or decrease `--engines` between `2` and `64` |
    | `+` / `-` | Scale offered request arrival rates up or down by `1.25x` |
    | `t` | Toggle KV handoff transport between `ucx_rdma` and `ucx_tcp` |
    | `v` | Switch between the phase-load timeline and the arrival-rate cliff chart |
    | `c` | Compare cards across an equal total GPU budget |
    | `f` | Write the winning strategy to `narwhal-fleet.yaml` |
    | `m` | Copy the Markdown scorecard to your terminal clipboard via OSC-52 |
    | `/` | Open the slash-command bar with `Tab` completion |
    | `q` | Quit the studio and restore terminal settings |

4. Press `/` to run multi-argument studio commands without restarting:

    | Command | Effect |
    | --- | --- |
    | `/card [<slug-or-path>]` | Load a bundled card slug or `.card.json` path, or reopen the picker |
    | `/trace [<shape-or-path>]` | Cycle presets, load a trace file, or parse an inline `--shape` spec |
    | `/slo <ttft_s> <tpot_s>` | Set new TTFT and TPOT targets in seconds |
    | `/cost <usd_per_gpu_hour>` | Set hourly cost per GPU in USD and show USD per million goodput tokens |
    | `/cliff` | Run a five-point arrival-rate sweep on the active workload |
    | `/compare` | Rank compatible catalog cards on equal total GPUs |
    | `/fleet [<path>] [kubernetes\|ssh]` | Write a validated `NarwhalFleet` file for Kubernetes or SSH hosts |
    | `/html [<path>]` | Write a self-contained offline HTML report with inline SVG charts |
    | `/copy` | Copy the Markdown scorecard to the clipboard via OSC-52 |

    Set `NO_COLOR=1` in the environment to disable ANSI color codes and render plain `P` and `D` role markers on the role ribbon.

## Replay traces and synthetic shapes headlessly

Pass `--no-interactive` for plain text summaries in scripts, or `--format json` to emit a single `narwhal.command-result` document on stdout whose `data` payload matches the `narwhal.simulation-report` schema.

### Replay a recorded trace

Pass `--trace` with a path to a recorded workload. By default, `--trace-format auto` inspects the file extension and first non-empty record to select one of five formats:

| Format | Expected input | Prefix-cache keys |
| --- | --- | --- |
| `journal` | Router request journal JSONL (`arrived`, `input_len`, `output_len`) | `prefix_hashes` or `session_id` when present |
| `block-trace` | Block-hash trace JSONL (`timestamp`, `input_length`, `output_length`, `hash_ids`) | `hash_ids` block sequence |
| `usage-jsonl` | OpenAI completion log JSONL (`usage.prompt_tokens`, `usage.completion_tokens`) | Synthetic unique blocks |
| `azure-csv` | Azure LLM inference CSV (`TIMESTAMP`, `ContextTokens`, `GeneratedTokens`) | Synthetic unique blocks |
| `burst-csv` | BurstGPT CSV (`Timestamp`, `Request tokens`, `Response tokens`) | Synthetic unique blocks |

Use `--window` to clip a slice of a long recording and `--rate-scale` to test higher traffic multipliers. Substitute `<journal-path>` with your router journal path:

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

When `--trace` is unset, `--shape` selects a built-in preset (`phase-shift`, `steady`, `prefill-heavy`, `decode-heavy`, `agentic`, or `burst`), a JSON shape file, or a semicolon-separated inline phase specification:

```bash
narwhal what-if \
  --card b200-tp2-vllm-qwen3-235b-a22b-fp8 \
  --shape "name=ingest,duration=120s,rps=24,in=8192,out=256,arrival=poisson;name=chat,duration=120s,rps=8,in=1024,out=2048,arrival=poisson" \
  --engines 4 \
  --gpu-hour-usd 6.25 \
  --no-interactive
```

Add `prefix=<tokens>,sessions=<count>` to any inline phase to simulate shared system prompts or multi-turn agent sessions across the virtual LRU prefix caches.

## Size a fleet and compare hardware or models

1. Find the smallest engine pool that meets your target SLO attainment (`0.95` by default) across `2` to `--max-engines` engines:

    ```bash
    narwhal what-if \
      --card b200-tp1-vllm-qwen4-35b-a3b-fp8 \
      --shape phase-shift \
      --find-min-engines \
      --max-engines 16 \
      --target-attainment 0.95
    ```

    `narwhal what-if` prints the minimum passing engine count and total GPU count, or reports that no pool up to `--max-engines` reached the target.

2. Sweep arrival-rate multipliers with `--cliff` to see where each fixed split saturates compared with adaptive role switching:

    ```bash
    narwhal what-if \
      --card b200-tp1-vllm-qwen4-35b-a3b-fp8 \
      --engines 8 \
      --cliff
    ```

3. Compare multiple cards across a fixed total GPU pool with `--compare`. Pass comma-separated card slugs or `.card.json` paths, or pass `all` to rank every compatible bundled card:

    ```bash
    narwhal what-if \
      --compare b200-tp1-vllm-qwen4-35b-a3b-fp8,b200-tp2-vllm-qwen3-235b-a22b-fp8,b200-tp2-sglang-qwen3-235b-a22b-fp8 \
      --total-gpus 8 \
      --gpu-hour-usd 6.25
    ```

    For each card, `narwhal what-if` divides `--total-gpus` by `tp_size` (requiring at least two engines per pool) and ranks candidates by winning SLO attainment and goodput tokens per GPU-second.

## Interpret split comparisons and domain warnings

Each counterfactual run replays identical request arrivals against up to four strategy classes:

- **`Narwhal Adaptive`**: Runs Narwhal's live role controller, predictive admission gate, and prefix-aware placement over virtual engine clocks.
- **`Fixed Split (predictive)`**: Pins static prefill and decode engine counts (such as `2P+6D` or `4P+4D`) while keeping predictive admission enabled.
- **`Fixed Split (unbounded)`**: Pins the same static engine splits without predictive admission refusals, showing queue buildup under phase shifts.
- **`Aggregated`**: Runs every engine as a combined prefill-and-decode server when the card includes measured `decode_prefill_slowdown` and `decode_prefill_max_share` interference bounds.

Check two diagnostic fields in the summary before acting on a sizing result:

- **`dominant_bottleneck`**: Names the primary cause of missed SLOs: `none`, `prefill_saturation` (TTFT breaches), `decode_tpot_saturation` (TPOT breaches), `kv_capacity_eviction` (KV cache pressure), `handoff_bandwidth` (KV transfer delay), `slot_wait` (concurrency queueing), or `out_of_domain`.
- **Domain warnings (`domain.out_of_domain_requests` and `above_measured_requests`)**: Flag prompts outside `[prefill_min_tokens, prefill_max_tokens]` or decode batches above `decode_max_requests`. Extrapolating far outside the card's measured sweep reduces accuracy. Reprofile the engine with wider `--prefill-lens` or `--decode-concurrency` bounds when your workload triggers domain warnings.

## Export a NarwhalFleet manifest and HTML report

Write a schema-validated `NarwhalFleet` file for the winning strategy alongside a self-contained offline HTML report:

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

Pass `--target ssh` instead of `--target kubernetes` to emit an SSH `NarwhalFleet` template with `192.0.2.0/24` example host placeholders.

`what-if-report.html` embeds inline SVG charts for strategy attainment, arrival-rate cliffs, adaptive split timelines, and TTFT/TPOT percentiles with zero external network requests.

Before deploying `narwhal-fleet.yaml`, replace any placeholder model checkpoint paths, container image digests, or SSH host entries with your cluster values, then run `narwhal deploy plan` and `narwhal deploy run`. `narwhal deploy run` still profiles and calibrates the live engines on your target hardware before serving client traffic. See [Deploying to Kubernetes](../deploy/kubernetes.md) and [Deploying to SSH hosts](../deploy/ssh.md).
