---
description: Install Narwhal from PyPI, verify the CLI, and pick a quick start for your setup.
type: guide
---

# Get started

Install Narwhal in a Python virtual environment, then pick the quick start for a local machine, SSH hosts, or a Kubernetes cluster.

## Requirements

| Requirement | Supported |
| --- | --- |
| OS | Linux, Windows with WSL2, or macOS on Apple silicon for the local target |
| CPU architecture | x86-64 on Linux and WSL2, arm64 on macOS, for the local target |
| Python | 3.11 or newer, and 3.11.4 or newer for the local target |

## Install the package

Check that `python3` meets the Python requirement:

```bash
python3 --version
```

On macOS, Command Line Tools ships Python 3.9, which cannot install `narwhal-inference`. Install Python 3.11 or newer from python.org or Homebrew and use it to create the virtual environment. On Debian and Ubuntu, `python3 -m venv` needs the `python3-venv` package.

Create a virtual environment and install `narwhal-inference` in it:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install narwhal-inference
```

Activate the environment in every shell that runs a Narwhal command.

## Verify the installation

The wheel installs seven commands. Run `narwhal --help` to confirm they appear in the last section:

```bash
narwhal --help
```

## Start a first fleet

Pick the quick start that matches your hardware:

| Environment | Quick start | What runs |
| --- | --- | --- |
| One Linux or WSL2 machine with an NVIDIA GPU or only a CPU, or an Apple silicon Mac | [Local quick start](local-quick-start.md) | Four llama.cpp engines and a router running as local processes |
| GPU hosts reachable over SSH from a management workstation | [SSH quick start](ssh-quick-start.md) | A fleet deployed to those hosts with one command |
| A Kubernetes cluster with GPU nodes | [Kubernetes quick start](kubernetes-quick-start.md) | The `narwhal` Helm chart and a fleet defined by one NarwhalFleet resource |
