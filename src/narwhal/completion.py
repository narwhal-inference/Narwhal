"""Shell completion generator for bash, zsh, and fish."""

from __future__ import annotations

import argparse
import shlex
from dataclasses import dataclass, field
from typing import Any

from . import command_results as results

SHELLS = ("bash", "zsh", "fish")
SERVICE_PRESETS = ("router", "grafana", "prometheus", "witness", "all")
ENGINE_ID_COMMANDS = (
    ("fleet", "drain"),
    ("fleet", "readmit"),
    ("fleet", "join"),
    ("fleet", "remove"),
    ("fleet", "restart"),
    ("fleet", "logs"),
)
DESCRIPTION = "Print shell completion scripts for bash, zsh, or fish."


@dataclass
class _Node:
    """Completion-tree node for one CLI command path."""

    options: list[str] = field(default_factory=list)
    choices: dict[str, list[str]] = field(default_factory=dict)
    positionals: list[list[str]] = field(default_factory=list)
    subcommands: dict[str, _Node] = field(default_factory=dict)


def _walk(parser: argparse.ArgumentParser) -> _Node:
    """Extract a completion tree of options, choices, and subcommands from `parser`."""
    node = _Node()
    for action in parser._actions:
        if action.help is argparse.SUPPRESS:
            continue
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                if name not in node.subcommands:
                    node.subcommands[name] = _walk(child)
            continue
        if not action.option_strings:
            if action.choices is not None:
                node.positionals.append([str(choice) for choice in action.choices])
            continue
        for option in action.option_strings:
            if option not in node.options:
                node.options.append(option)
            if action.choices is not None:
                node.choices[option] = [str(choice) for choice in action.choices]
    return node


def _card_slugs() -> list[str]:
    """Return bundled profile-card slugs without running CPU sample checks."""
    try:
        from importlib import resources

        from .simulation.cards import CARD_SUFFIX

        return sorted(
            entry.name.removesuffix(CARD_SUFFIX)
            for entry in resources.files("narwhal.simulation.cards").iterdir()
            if entry.is_file() and entry.name.endswith(CARD_SUFFIX)
        )
    except Exception:
        return []


def _enrich_dynamic_choices(node: _Node) -> None:
    """Populate dynamic choices for `--card` and `--service` across `node`."""
    cards = _card_slugs()
    if cards and "--card" in node.options and "--card" not in node.choices:
        node.choices["--card"] = cards
    if "--service" in node.options and "--service" not in node.choices:
        node.choices["--service"] = list(SERVICE_PRESETS)
    for child in node.subcommands.values():
        _enrich_dynamic_choices(child)


def _flatten(node: _Node, prefix: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], _Node]]:
    """Return `(path, node)` pairs across a completion tree in preorder."""
    items = [(prefix, node)]
    for name, child in sorted(node.subcommands.items()):
        items.extend(_flatten(child, (*prefix, name)))
    return items


def _local_engines_bash() -> str:
    """Return the bash helper function that reads engine IDs from `runs/dev` fleet files."""
    return (
        "_narwhal_local_engines() {\n"
        "  local f\n  for f in runs/dev/run-*/fleet.json; do\n"
        '    [ -f "$f" ] || continue\n'
        '    sed -n \'s/.*"iid"[[:space:]]*:[[:space:]]*"\\([^"]*\\)".*/\\1/p\' "$f"\n'
        "  done\n"
        "}\n"
    )


def _render_bash(root: _Node) -> str:
    """Render a self-contained bash completion script for `root`."""
    cases: list[str] = []
    for path, node in _flatten(root):
        key = "_".join(path) or "root"
        pos_words = [val for vals in node.positionals for val in vals]
        words = " ".join(sorted({*node.subcommands.keys(), *node.options, *pos_words}))
        choice_lines = []
        for option, values in sorted(node.choices.items()):
            joined = " ".join(shlex.quote(val) for val in values)
            choice_lines.append(
                f"      {option})\n"
                f'        COMPREPLY=( $(compgen -W {shlex.quote(joined)} -- "$cur") )\n'
                "        return 0\n"
                "        ;;"
            )
        engine_hint = ""
        if path in ENGINE_ID_COMMANDS:
            static_targets = "routers engines all " if path == ("fleet", "logs") else ""
            engine_hint = (
                '      if [[ "$cur" != -* ]]; then\n'
                '        local engines="$(_narwhal_local_engines)"\n'
                f'        local combined="{static_targets}$engines"\n'
                '        if [[ -n "$combined" ]]; then\n'
                '          COMPREPLY=( $(compgen -W "$combined" -- "$cur") )\n'
                "          return 0\n"
                "        fi\n"
                "      fi\n"
            )
        case_body = []
        if choice_lines:
            case_body.append('      case "$prev" in')
            case_body.extend(choice_lines)
            case_body.append("      esac")
        if engine_hint:
            case_body.append(engine_hint.rstrip("\n"))
        file_fallback = ""
        if any(opt in node.options for opt in ("--fleet", "--left", "--right", "--trace")):
            file_fallback = (
                '      if [[ "$prev" == "--fleet" || "$prev" == "--left" '
                '|| "$prev" == "--right" || "$prev" == "--trace" ]]; then\n'
                '        COMPREPLY=( $(compgen -f -- "$cur") )\n'
                "        return 0\n"
                "      fi\n"
            )
        if file_fallback:
            case_body.append(file_fallback.rstrip("\n"))
        case_body.append(f'      COMPREPLY=( $(compgen -W {shlex.quote(words)} -- "$cur") )')
        cases.append(f"    {shlex.quote(key)})\n" + "\n".join(case_body) + "\n      ;;")

    known_paths = sorted("_".join(path) for path, _ in _flatten(root) if path)
    known_words = " ".join(known_paths)
    return (
        "# bash completion for narwhal\n" + _local_engines_bash() + "_narwhal_completion() {\n"
        "  local cur prev key word candidate i\n"
        '  cur="${COMP_WORDS[COMP_CWORD]}"\n'
        '  prev="${COMP_WORDS[COMP_CWORD-1]}"\n'
        f"  local known={shlex.quote(known_words)}\n"
        '  key=""\n'
        "  for ((i = 1; i < COMP_CWORD; i++)); do\n"
        '    word="${COMP_WORDS[i]}"\n'
        '    if [[ "$word" == -* ]]; then\n'
        '      if [[ "$word" == "--format" || "$word" == "--color" '
        '|| "$word" == "--theme" ]]; then\n'
        "        ((i++))\n"
        "      fi\n"
        "      continue\n"
        "    fi\n"
        '    candidate="${key:+${key}_}${word}"\n'
        '    if [[ " $known " == *" $candidate "* ]]; then\n'
        '      key="$candidate"\n'
        "    else\n"
        "      break\n"
        "    fi\n"
        "  done\n"
        '  [[ -z "$key" ]] && key="root"\n'
        '  case "$key" in\n' + "\n".join(cases) + "\n  esac\n"
        "}\n"
        "complete -F _narwhal_completion narwhal\n"
    )


def _render_zsh(root: _Node) -> str:
    """Render a self-contained zsh completion script for `root`."""
    cases: list[str] = []
    for path, node in _flatten(root):
        key = " ".join(path) or "root"
        pos_words = [val for vals in node.positionals for val in vals]
        words = " ".join(
            shlex.quote(w) for w in sorted({*node.subcommands.keys(), *node.options, *pos_words})
        )
        choice_lines = []
        for option, values in sorted(node.choices.items()):
            joined = " ".join(shlex.quote(v) for v in values)
            choice_lines.append(f"      {option}) compadd -- {joined}; return 0 ;;")
        block = []
        if choice_lines:
            block.append('      case "$prev" in')
            block.extend(choice_lines)
            block.append("      esac")
        if path in ENGINE_ID_COMMANDS:
            block.append('      if [[ "$cur" != -* ]]; then')
            if path == ("fleet", "logs"):
                block.append("        compadd -- routers engines all")
            block.append("        _narwhal_local_engines && return 0")
            block.append("      fi")
        block.append(f"      compadd -- {words}")
        cases.append(f"    {shlex.quote(key)})\n" + "\n".join(block) + "\n      ;;")

    known_paths = sorted(" ".join(path) for path, _ in _flatten(root) if path)
    known_list = " ".join(shlex.quote(item) for item in known_paths)
    return (
        "#compdef narwhal\n"
        "_narwhal_local_engines() {\n"
        "  local -a engines\n"
        "  local f\n"
        "  for f in runs/dev/run-*/fleet.json(N); do\n"
        "    engines+=(${(f)$(sed -n "
        '\'s/.*"iid"[[:space:]]*:[[:space:]]*"\\([^"]*\\)".*/\\1/p\' '
        '"$f")})\n'
        "  done\n"
        "  (( ${#engines} )) && compadd -a engines\n"
        "}\n"
        "_narwhal() {\n"
        "  local cur prev key word candidate i\n"
        "  cur=$words[CURRENT]\n"
        "  prev=$words[CURRENT-1]\n"
        f"  local -a known=({known_list})\n"
        '  key=""\n'
        "  for ((i = 2; i < CURRENT; i++)); do\n"
        "    word=$words[i]\n"
        '    if [[ "$word" == -* ]]; then\n'
        '      if [[ "$word" == "--format" || "$word" == "--color" '
        '|| "$word" == "--theme" ]]; then\n'
        "        ((i++))\n"
        "      fi\n"
        "      continue\n"
        "    fi\n"
        '    candidate="${key:+${key} }${word}"\n'
        "    if (( ${known[(Ie)$candidate]} )); then\n"
        '      key="$candidate"\n'
        "    else\n"
        "      break\n"
        "    fi\n"
        "  done\n"
        '  [[ -z "$key" ]] && key="root"\n'
        '  case "$key" in\n' + "\n".join(cases) + "\n  esac\n"
        "}\n"
        "compdef _narwhal narwhal\n"
    )


def _fish_cond(path: tuple[str, ...], exclude: tuple[str, ...] = ()) -> str:
    """Build a fish `complete -n` guard expression for `path`."""
    if not path:
        return "__fish_use_subcommand"
    checks = [f"__fish_seen_subcommand_from {shlex.quote(part)}" for part in path]
    if exclude:
        joined = " ".join(shlex.quote(child) for child in sorted(exclude))
        checks.append(f"not __fish_seen_subcommand_from {joined}")
    return "; and ".join(checks)


def _render_fish(root: _Node) -> str:
    """Render a self-contained fish completion script for `root`."""
    lines = [
        "# fish completion for narwhal",
        "function __narwhal_local_engines",
        "    for f in runs/dev/run-*/fleet.json",
        "        if test -f $f",
        '            sed -n \'s/.*"iid"[[:space:]]*:[[:space:]]*"\\([^"]*\\)".*/\\1/p\' $f',
        "        end",
        "    end",
        "end",
    ]
    for path, node in _flatten(root):
        cond = _fish_cond(path, exclude=tuple(node.subcommands))
        lines.extend(
            f"complete -c narwhal -n {shlex.quote(cond)} -f -a {shlex.quote(sub)}"
            for sub in sorted(node.subcommands)
        )
        for choices in node.positionals:
            lines.extend(
                f"complete -c narwhal -n {shlex.quote(cond)} -f -a {shlex.quote(val)}"
                for val in choices
            )
        for opt in sorted(node.options):
            if opt.startswith("--"):
                flag = opt.removeprefix("--")
                if opt in node.choices:
                    vals = " ".join(node.choices[opt])
                    lines.append(
                        f"complete -c narwhal -n {shlex.quote(cond)} -l {shlex.quote(flag)} "
                        f"-xa {shlex.quote(vals)}"
                    )
                else:
                    lines.append(
                        f"complete -c narwhal -n {shlex.quote(cond)} -l {shlex.quote(flag)}"
                    )
        if path in ENGINE_ID_COMMANDS:
            if path == ("fleet", "logs"):
                lines.append(
                    f"complete -c narwhal -n {shlex.quote(cond)} -f -a 'routers engines all'"
                )
            lines.append(
                f"complete -c narwhal -n {shlex.quote(cond)} -f -a '(__narwhal_local_engines)'"
            )
    return "\n".join(lines) + "\n"


def generate(parser: argparse.ArgumentParser, shell: str) -> str:
    """Generate the completion script for `shell` (`bash`, `zsh`, or `fish`)."""
    if shell not in SHELLS:
        raise ValueError(f"unsupported shell {shell!r}; choose from {', '.join(SHELLS)}")
    tree = _walk(parser)
    _enrich_dynamic_choices(tree)
    if shell == "bash":
        return _render_bash(tree)
    if shell == "zsh":
        return _render_zsh(tree)
    return _render_fish(tree)


def add_commands(commands: Any) -> None:
    """Register `narwhal completion` on the root parser."""
    parser = commands.add_parser(
        "completion",
        help="Print shell completion scripts for bash, zsh, or fish",
        description=DESCRIPTION,
    )
    parser.add_argument("shell", choices=SHELLS, help="target shell name")
    results.add_format(parser)


def run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Print or record the completion script for the requested shell."""
    results.set_operation("completion")
    script = generate(parser, args.shell)
    results.set_data({"shell": args.shell, "script": script})
    if not results.json_mode():
        print(script, end="")
    return 0
