---
description: Install the terminal app, navigate live fleet and deployment screens, save operator settings, and run headless commands without Node.js.
type: guide
---

# Using the terminal app

Use the Narwhal terminal app to deploy fleets, watch engine roles, stream chat prompts, browse request journals, and run measurements. Run the same `narwhal` commands with `--format json`, `--once`, `--no-interactive`, or pipes when scripting without Node.js.

For every keyboard shortcut across screens and live views, see [Reading the live view](../observe/live-view.md#use-interactive-keyboard-controls).

## Prerequisites

- `narwhal-inference` installed in a Python 3.11 or later virtual environment (see [Get started](index.md)).
- Node.js 22 or later, either installed through `narwhal-inference[app]` or available on `PATH`.
- An interactive terminal (`TERM` set to a terminal type other than `dumb`).

## Install the app runtime

Install the `[app]` extra to bundle a Node.js 22 runtime inside your Python virtual environment:

```bash
python -m pip install 'narwhal-inference[app]'
```

If `node` 22 or later is already on `PATH`, Narwhal uses that binary without requiring the `[app]` extra.

## Open the app

1. Run `narwhal` with no arguments to open the app at the top level:

    ```bash
    narwhal
    ```

    When local or saved fleets exist, Narwhal opens `Home` with one live row per fleet. When no fleet is configured, Narwhal opens `Start` with actions to configure a local fleet, connect an existing fleet, or run the role-switch demo.

2. Run an interactive command to jump straight to its matching screen:

    | Command | Screen opened |
    | --- | --- |
    | `narwhal` | `Home` multi-fleet table, or `Start` when no fleet is saved. |
    | `narwhal deploy init` | `Deploy` setup form across `local`, `ssh`, and `kubernetes` targets. |
    | `narwhal dev watch`, `narwhal fleet watch`, `narwhal fleet console` | `Fleet` live view for the selected run directory, manifest, or router URL. |
    | `narwhal dev ask`, `narwhal fleet ask` (with no prompt) | `Ask` streaming chat screen for the selected fleet. |
    | `narwhal dev demo` | `Ask` demo load tab for two-phase traffic generation. |
    | `narwhal what-if` (with no batch flags) | `Measure` simulation form preloaded with bundled and workspace profile cards. |

3. Press `/` from any screen outside text input to open `Find`. Type a fleet name, engine ID, or command name and press `Enter` to jump to that screen.

4. Press `?` to open the full keyboard reference, `Esc` to return to the previous screen, and `q` to exit and restore terminal settings.

## Deploy a fleet

Open `Deploy` from `Start`, press `/` and select `deploy init`, or run `narwhal deploy init`:

1. Choose a `target` (`local`, `ssh`, or `kubernetes`) with `Enter` or `Space`.
2. Fill in the target fields. Each option lists valid choices and previews the exact `narwhal deploy init` command at the bottom of the form.
3. Select `Plan stages` to inspect which stages will run or reuse previous artifacts. Narwhal starts zero processes during setup and planning.
4. Select `Start` and confirm the prompt (`Cancel` is selected by default) to execute `deploy run`.

The `Stages` tab streams each stage state as `deploy run` progresses. If a stage fails, Narwhal displays the failure cause, prints the tail of the stage log, and offers `Resume` from the failed stage. When a named deployment finishes, Narwhal adds the fleet to `Home`.

Switch to `Roll & SSH` (`3`) for `deploy roll`, `discover`, `access`, `transfer-measure`, `cache-groups`, and `fabric`. Switch to `Endpoint` (`4`) to manage saved fleet names and the local multi-fleet HAProxy endpoint (see [Managing multiple fleets](../operate/multiple-fleets.md)).

## Send prompts and inspect journals

Press `5` from `Home` or `Fleet` (or run `narwhal fleet ask` without a prompt) to open `Ask`:

- Type a message and press `Enter` to stream reasoning and reply tokens from the selected fleet or `@endpoint`.
- Press `Esc` during generation to cancel the active HTTP stream immediately.
- Press `Ctrl+O` to expand or collapse reasoning traces on completed turns. Each completed turn prints the prefill engine, decode engine, TTFT, throughput, and KV prefix-cache hit share.
- Press `Tab` to switch to `Demo load`, which previews and runs two-phase traffic (`narwhal dev demo`) after confirmation.

Press `J` from `Home` or `Fleet` to open `Requests`. Narwhal reads `journal.jsonl` and rotated `journal.jsonl.<N>` files across `recent`, `slow`, `failed`, and `retried` filters. Press `Enter` on any row to inspect phase timings and retry history. When a remote fleet's journal files are out of local reach, `Requests` reports that location and shows live router figures instead.

## Run measurements and configure settings

Open `Measure` or `Diagnose` through `Find` (`/`) to run forms for `what-if`, `trial`, `profile`, `card`, `check`, and `doctor` commands.

- Every form validates choices, explains the active control in one line, and displays the exact `narwhal` CLI command it executes.
- Commands that send traffic or live probes to a fleet prompt for confirmation with `Cancel` selected by default.
- Long jobs run in the background while you navigate other screens, and their results remain available when you return to the form.

Press `,` on `Home` or `Start` to open `Settings`:

| Setting | Choices | Environment override | CLI override |
| --- | --- | --- | --- |
| `theme` | `auto`, `dark`, `light` | `NARWHAL_THEME` | `--theme` |
| `density` | `auto`, `comfortable`, `compact` | `NARWHAL_DENSITY` | None |
| `window` | `10s`, `30s`, `5m` | `NARWHAL_WINDOW` | None |
| `default fleet` | Any saved fleet name or empty | `NARWHAL_FLEET` | `--fleet`, `--run` |

Narwhal writes saved settings to `$XDG_CONFIG_HOME/narwhal/settings.json` (`~/.config/narwhal/settings.json` when `XDG_CONFIG_HOME` is unset) with file mode `0600`. Explicit CLI flags override environment variables, and environment variables override saved settings.

## Run commands in scripts without Node.js

Every `narwhal` command runs in Python without Node.js on pipes or with headless flags:

```bash
narwhal fleet status --format json
narwhal dev watch --once --run runs/dev
narwhal what-if --card b200-tp1-vllm-qwen4-35b-a3b-fp8 --engines 8 --no-interactive
narwhal fleet ask "Summarize prefix residency in one sentence." --format json
```

Core `narwhal-inference` installations and Narwhal container images exclude Node.js and `[app]`. On an interactive workstation without Node.js 22+, Narwhal exits with status `2`. It prints `pip install 'narwhal-inference[app]'` and the headless flag for that command.
