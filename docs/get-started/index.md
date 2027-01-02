---
description: Install Narwhal from PyPI, verify the CLI, and pick a quick start for your setup.
type: guide
---

# Get started

Install `narwhal-inference` in a Python virtual environment, then choose the quick start for a local machine, SSH hosts, or Kubernetes.

## Requirements

| Requirement | Supported |
| --- | --- |
| OS | Linux or Windows with WSL2 (plus macOS on Apple silicon for `--target local`) |
| CPU architecture (`--target local`) | x86-64 on Linux and WSL2, arm64 on macOS |
| Python | 3.11 or later (3.11.4 or later for `--target local`) |

## Install the package

Verify your Python version:

```bash
python3 --version
```

Platform notes:

- On macOS, Command Line Tools includes Python 3.9. Install Python 3.11 or later from python.org or Homebrew before creating the virtual environment.
- On Debian and Ubuntu, install `python3-venv` so `python3 -m venv` works.

Create a virtual environment and install `narwhal-inference`. Add `[app]` to include the Node.js 22 runtime for the [terminal app](app.md):

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install 'narwhal-inference[app]'
```

Activate `.venv` in every shell where you run Narwhal commands.

## Verify the installation

The package installs seven commands. Run `narwhal --help` to verify they appear under `Installed commands`:

```bash
narwhal --help
```

## Start a first fleet

Choose the quick start for your environment:

| Environment | Quick start | What runs |
| --- | --- | --- |
| One Linux or WSL2 machine (NVIDIA GPU or CPU), or an Apple silicon Mac | [Local quick start](local-quick-start.md) | Four llama.cpp engines and a router as local processes |
| GPU hosts reachable over SSH from a management workstation | [SSH quick start](ssh-quick-start.md) | Engines, a router, and monitoring deployed over SSH |
| A Kubernetes cluster with GPU nodes | [Kubernetes quick start](kubernetes-quick-start.md) | The `narwhal` Helm chart and one NarwhalFleet resource |
