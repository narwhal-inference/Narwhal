"""Shell completion generator and installer for bash, zsh, fish, and PowerShell."""

from __future__ import annotations

import argparse
import importlib
import os
import re
import shlex
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import command_results as results
from .cli_support import documentation, failure

SHELLS = ("bash", "zsh", "fish", "powershell")
TARGETS = (*SHELLS, "install")
SERVICE_PRESETS = ("router", "grafana", "prometheus", "witness", "all")
BASE_ROLES = ("router", "standby-router", "load-balancer", "witness")
LOG_GROUP_TARGETS = ("routers", "engines", "all")
RUN_OPTIONS = frozenset({"--run", "--reuse-from"})
ENGINE_OPTIONS = frozenset({"--only", "--pairs-with", "--from", "--to", "--copy-from"})
FILE_OPTIONS = frozenset(
    {
        "--fleet",
        "--left",
        "--right",
        "--trace",
        "--out",
        "--journal",
        "--workload",
        "--path",
        "--entry",
        "--known-hosts",
        "--release-manifest",
    }
)
ENGINE_ID_COMMANDS = (
    ("fleet", "drain"),
    ("fleet", "readmit"),
    ("fleet", "join"),
    ("fleet", "remove"),
    ("fleet", "restart"),
    ("fleet", "cordon"),
    ("fleet", "restore"),
    ("fleet", "logs"),
)
STANDALONE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("narwhal-serve", "narwhal.cli", "build_parser"),
    ("narwhal-check", "narwhal.diagnostics.check.cli", "build_parser"),
    ("narwhal-profile", "narwhal.profiling.probe.cli", "build_parser"),
    ("narwhal-engine", "narwhal.deployment.launch_engine.cli", "build_parser"),
    ("narwhal-attest", "narwhal.engines.attestation_server", "build_parser"),
    ("narwhal-witness", "narwhal.runtime.witness", "build_parser"),
)
DESCRIPTION = "Print or install shell completion scripts for bash, zsh, fish, or PowerShell."
_SENTENCE_RE = re.compile(r"(?<!\bvs\.)(?<!\be\.g\.)(?<!\bi\.e\.)(?<=[.!?])\s+")
_DEFAULT_SUFFIX_RE = re.compile(r"\s*\(default:.*\)\s*$")
_FISH_BARE_RE = re.compile(r"^[A-Za-z0-9_./:][A-Za-z0-9_./:-]*$")


@dataclass
class _Node:
    """Completion-tree node for one CLI command path."""

    description: str = ""
    options: list[str] = field(default_factory=list)
    option_help: dict[str, str] = field(default_factory=dict)
    choices: dict[str, list[str]] = field(default_factory=dict)
    path_options: set[str] = field(default_factory=set)
    positionals: list[list[str]] = field(default_factory=list)
    subcommands: dict[str, _Node] = field(default_factory=dict)
    subcommand_help: dict[str, str] = field(default_factory=dict)


def _brief(raw: str | None, params: Mapping[str, Any] | None = None) -> str:
    """Extract a concise single-line summary string from `raw` help text."""
    if not raw or raw is argparse.SUPPRESS:
        return ""
    expanded = raw
    if params is not None:
        try:
            expanded = raw % dict(params)
        except (KeyError, TypeError, ValueError):
            expanded = raw
    compact = "".join(ch for ch in " ".join(expanded.split()) if ch >= " ")
    if not compact:
        return ""
    compact = _DEFAULT_SUFFIX_RE.sub("", compact)
    first = _SENTENCE_RE.split(compact, maxsplit=1)[0].rstrip(".")
    if len(first) > 96:
        first = first[:93].rstrip() + "..."
    return first


def _action_summary(parser: argparse.ArgumentParser, action: argparse.Action) -> str:
    """Format a concise one-line description for an `argparse.Action`."""
    params: dict[str, Any] = {
        key: getattr(val, "__name__", val)
        for key, val in vars(action).items()
        if val is not argparse.SUPPRESS
    }
    params["prog"] = parser.prog
    if action.choices is not None:
        params["choices"] = ", ".join(str(choice) for choice in action.choices)
    return _brief(action.help, params)


def _walk(parser: argparse.ArgumentParser) -> _Node:
    """Extract a completion tree of options, descriptions, choices, and subcommands."""
    node = _Node(description=_brief(parser.description))
    for action in parser._actions:
        if action.help is argparse.SUPPRESS:
            continue
        if isinstance(action, argparse._SubParsersAction):
            pseudo_help = {
                choice_action.dest: _brief(choice_action.help)
                for choice_action in getattr(action, "_choices_actions", ())
            }
            for name, child in action.choices.items():
                if name not in node.subcommands:
                    child_node = _walk(child)
                    summary = pseudo_help.get(name) or child_node.description
                    child_node.description = summary
                    node.subcommands[name] = child_node
                    if summary:
                        node.subcommand_help[name] = summary
            continue
        if not action.option_strings:
            if action.choices is not None:
                node.positionals.append([str(choice) for choice in action.choices])
            continue
        summary = _action_summary(parser, action)
        for option in action.option_strings:
            if option not in node.options:
                node.options.append(option)
            if summary and option not in node.option_help:
                node.option_help[option] = summary
            if action.choices is not None:
                node.choices[option] = [str(choice) for choice in action.choices]
            if action.type is Path:
                node.path_options.add(option)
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
    except (ImportError, OSError, TypeError, ValueError):
        return []


def _dev_templates() -> list[str]:
    """Return bundled dev-template names discovered from `narwhal.dev` resources."""
    try:
        from importlib import resources

        found: set[str] = set()
        for entry in resources.files("narwhal.dev").iterdir():
            if entry.is_file() and entry.name.endswith(".json"):
                found.add(entry.name)
                found.add(entry.name.removesuffix(".json"))
        return sorted(found)
    except (ImportError, OSError, TypeError, ValueError):
        return []


def _deployment_stages() -> list[str]:
    """Return ordered stage names across SSH, Kubernetes, and local deployment graphs."""
    try:
        from .deployment.kubernetes.graph import KUBERNETES_GRAPH
        from .deployment.pipeline.deploy_graph import DEPLOY_GRAPH
        from .dev.graph import DIRECT_GRAPH, LAUNCHED_GRAPH

        ordered: list[str] = []
        for graph in (DEPLOY_GRAPH, KUBERNETES_GRAPH, LAUNCHED_GRAPH, DIRECT_GRAPH):
            for stage in graph.order():
                if stage not in ordered:
                    ordered.append(stage)
        return ordered
    except (ImportError, OSError, TypeError, ValueError):
        return []


def _enrich_dynamic_choices(
    node: _Node,
    *,
    cards: list[str],
    stages: list[str],
) -> None:
    """Populate static choice tables for cards, services, and deployment stages."""
    if (
        cards
        and "--card" in node.options
        and "--card" not in node.choices
        and "--card" not in node.path_options
    ):
        node.choices["--card"] = list(cards)
    if "--service" in node.options and "--service" not in node.choices:
        node.choices["--service"] = list(SERVICE_PRESETS)
    if stages:
        if "--stage" in node.options and "--stage" not in node.choices:
            node.choices["--stage"] = list(stages)
        if "--until" in node.options and "--until" not in node.choices:
            node.choices["--until"] = list(stages)
    for child in node.subcommands.values():
        _enrich_dynamic_choices(child, cards=cards, stages=stages)


def _command_trees(parser: argparse.ArgumentParser) -> list[tuple[str, _Node]]:
    """Build enriched completion trees for `parser` and standalone console commands."""
    cards = _card_slugs()
    stages = _deployment_stages()
    prog_name = Path(parser.prog or "narwhal").name or "narwhal"
    primary = _walk(parser)
    _enrich_dynamic_choices(primary, cards=cards, stages=stages)
    trees: list[tuple[str, _Node]] = [(prog_name, primary)]
    if prog_name != "narwhal":
        return trees
    seen = {prog_name}
    for name, module_path, builder_name in STANDALONE_SPECS:
        if name in seen:
            continue
        module = importlib.import_module(module_path)
        standalone_parser: argparse.ArgumentParser = getattr(module, builder_name)()
        tree = _walk(standalone_parser)
        _enrich_dynamic_choices(tree, cards=cards, stages=stages)
        trees.append((name, tree))
        seen.add(name)
    return trees


def _flatten(node: _Node, prefix: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], _Node]]:
    """Return `(path, node)` pairs across a completion tree in preorder."""
    items = [(prefix, node)]
    for name, child in sorted(node.subcommands.items()):
        items.extend(_flatten(child, (*prefix, name)))
    return items


def _workspace_helpers_bash(templates: list[str]) -> str:
    """Return bash functions that discover workspace engines, runs, roles, and templates."""
    bundled = " ".join(shlex.quote(item) for item in templates)
    static_roles = " ".join(BASE_ROLES)
    return (
        "_narwhal_reply_prefix() {\n"
        '  local cur="$1" data="$2" line\n'
        "  COMPREPLY=()\n"
        '  [[ -z "$data" ]] && return 0\n'
        "  while IFS= read -r line; do\n"
        '    if [[ -n "$line" && "$line" == "$cur"* ]]; then\n'
        '      COMPREPLY+=("$line")\n'
        "    fi\n"
        '  done <<< "$data"\n'
        "}\n"
        "_narwhal_reply_raw() {\n"
        '  local data="$1" line\n'
        "  COMPREPLY=()\n"
        '  [[ -z "$data" ]] && return 0\n'
        "  while IFS= read -r line; do\n"
        '    if [[ -n "$line" ]]; then\n'
        '      COMPREPLY+=("$line")\n'
        "    fi\n"
        '  done <<< "$data"\n'
        "}\n"
        "_narwhal_local_engines() {\n"
        "  local f\n"
        "  for f in runs/dev/run-*/fleet.json runs/*/run-*/fleet.json "
        "runs/*/stages/fleet-limits/*/fleet.json "
        ".narwhal/runs/*/stages/fleet-limits/*/fleet.json "
        "runs/*/fleet.json; do\n"
        '    [ -f "$f" ] || continue\n'
        "    tr '{},' '\\n\\n\\n' < \"$f\" | sed -n "
        '\'s/.*"iid"[[:space:]]*:[[:space:]]*"\\([A-Za-z0-9._:-][A-Za-z0-9._:-]*\\)".*/\\1/p\'\n'
        "  done\n"
        "}\n"
        "_narwhal_runs() {\n"
        "  local d\n"
        "  for d in runs/* .narwhal/runs/*; do\n"
        '    [ -d "$d" ] || continue\n'
        "    printf '%s\\n' \"$d\"\n"
        "  done\n"
        "}\n"
        "_narwhal_roles() {\n"
        f"  printf '%s\\n' {static_roles}\n"
        "  local f\n"
        "  for f in runs/*/run.json .narwhal/runs/*/run.json; do\n"
        '    [ -f "$f" ] || continue\n'
        "    tr '{}[],\"' '\\n\\n\\n\\n\\n\\n' < \"$f\" | sed -n "
        "'/^engine-[0-9][0-9]*$/p; /^router-[0-9][0-9]*$/p'\n"
        "  done\n"
        "}\n"
        "_narwhal_templates() {\n"
        + (f"  printf '%s\\n' {bundled}\n" if bundled else "")
        + "  local f\n"
        "  for f in *.json; do\n"
        '    [ -f "$f" ] || continue\n'
        "    printf '%s\\n' \"$f\"\n"
        "  done\n"
        "}\n"
    )


def _render_bash(trees: list[tuple[str, _Node]], templates: list[str]) -> str:
    """Render a self-contained bash completion script covering all `trees`."""
    cases: list[str] = []
    known_paths: list[str] = []
    command_names = [prog for prog, _ in trees]

    for prog, root in trees:
        for path, node in _flatten(root):
            key = ":".join((prog, *path))
            if path:
                known_paths.append(key)
            pos_words = [val for vals in node.positionals for val in vals]
            static_items = sorted({*node.subcommands.keys(), *node.options, *pos_words})
            words_lines = "\n".join(static_items)
            choice_lines: list[str] = []
            handled_opts: set[str] = set()

            if "--template" in node.options:
                handled_opts.add("--template")
                choice_lines.append(
                    "      --template)\n"
                    '        _narwhal_reply_prefix "$cur" "$(_narwhal_templates)"\n'
                    "        return 0\n"
                    "        ;;"
                )
            for option, values in sorted(node.choices.items()):
                if option in handled_opts:
                    continue
                handled_opts.add(option)
                joined_lines = "\n".join(values)
                choice_lines.append(
                    f"      {option})\n"
                    f'        _narwhal_reply_prefix "$cur" {shlex.quote(joined_lines)}\n'
                    "        return 0\n"
                    "        ;;"
                )
            for option in sorted(RUN_OPTIONS & set(node.options)):
                if option in handled_opts:
                    continue
                handled_opts.add(option)
                choice_lines.append(
                    f"      {option})\n"
                    '        _narwhal_reply_prefix "$cur" "$(_narwhal_runs)"\n'
                    "        if [[ ${#COMPREPLY[@]} -eq 0 ]]; then\n"
                    '          _narwhal_reply_raw "$(compgen -d -- "$cur")"\n'
                    "        fi\n"
                    "        return 0\n"
                    "        ;;"
                )
            if "--role" in node.options and "--role" not in handled_opts:
                handled_opts.add("--role")
                choice_lines.append(
                    "      --role)\n"
                    '        _narwhal_reply_prefix "$cur" "$(_narwhal_roles)"\n'
                    "        return 0\n"
                    "        ;;"
                )
            for option in sorted(ENGINE_OPTIONS & set(node.options)):
                if option in handled_opts:
                    continue
                handled_opts.add(option)
                choice_lines.append(
                    f"      {option})\n"
                    '        _narwhal_reply_prefix "$cur" "$(_narwhal_local_engines)"\n'
                    "        return 0\n"
                    "        ;;"
                )
            file_opts = sorted(
                ((FILE_OPTIONS | node.path_options) & set(node.options)) - handled_opts
            )
            if file_opts:
                pattern = " | ".join(file_opts)
                choice_lines.append(
                    f"      {pattern})\n"
                    '        _narwhal_reply_raw "$(compgen -f -- "$cur")"\n'
                    "        return 0\n"
                    "        ;;"
                )

            case_body: list[str] = []
            if choice_lines:
                case_body.append('      case "$prev" in')
                case_body.extend(choice_lines)
                case_body.append("      esac")

            if prog == "narwhal" and path in ENGINE_ID_COMMANDS:
                if path == ("fleet", "logs"):
                    groups = " ".join(LOG_GROUP_TARGETS)
                    case_body.append(
                        '      if [[ "$cur" != -* ]]; then\n'
                        f"        local combined=\"$(printf '%s\\n' {groups}; "
                        '_narwhal_roles; _narwhal_local_engines)"\n'
                        '        _narwhal_reply_prefix "$cur" "$combined"\n'
                        "        return 0\n"
                        "      fi"
                    )
                else:
                    case_body.append(
                        '      if [[ "$cur" != -* ]]; then\n'
                        '        local engines="$(_narwhal_local_engines)"\n'
                        '        if [[ -n "$engines" ]]; then\n'
                        '          _narwhal_reply_prefix "$cur" "$engines"\n'
                        "          return 0\n"
                        "        fi\n"
                        "      fi"
                    )

            case_body.append(f'      _narwhal_reply_prefix "$cur" {shlex.quote(words_lines)}')
            cases.append(f"    {shlex.quote(key)})\n" + "\n".join(case_body) + "\n      ;;")

    known_words = " ".join(sorted(known_paths))
    complete_targets = " ".join(command_names)
    return (
        "# bash completion for narwhal\n"
        + _workspace_helpers_bash(templates)
        + "_narwhal_completion() {\n"
        "  local cur prev prog key word candidate i\n"
        '  cur="${COMP_WORDS[COMP_CWORD]}"\n'
        '  prev="${COMP_WORDS[COMP_CWORD-1]}"\n'
        '  prog="${COMP_WORDS[0]##*/}"\n'
        '  [[ -z "$prog" ]] && prog="narwhal"\n'
        f"  local known={shlex.quote(known_words)}\n"
        '  key="$prog"\n'
        "  for ((i = 1; i < COMP_CWORD; i++)); do\n"
        '    word="${COMP_WORDS[i]}"\n'
        '    if [[ "$word" == -* ]]; then\n'
        '      if [[ "$word" == "--format" || "$word" == "--color" '
        '|| "$word" == "--theme" ]]; then\n'
        "        ((i++))\n"
        "      fi\n"
        "      continue\n"
        "    fi\n"
        '    candidate="${key}:${word}"\n'
        '    if [[ " $known " == *" $candidate "* ]]; then\n'
        '      key="$candidate"\n'
        "    else\n"
        "      break\n"
        "    fi\n"
        "  done\n"
        '  case "$key" in\n' + "\n".join(cases) + "\n  esac\n"
        "}\n"
        f"complete -F _narwhal_completion {complete_targets}\n"
    )


def _zsh_describe_entry(token: str, description: str) -> str:
    """Format and shell-quote a `token:description` entry for `zsh` `_describe`."""
    escaped_token = token.replace("\\", "\\\\").replace(":", "\\:")
    if not description:
        return shlex.quote(escaped_token)
    clean_desc = description.replace("\\", "\\\\")
    return shlex.quote(f"{escaped_token}:{clean_desc}")


def _workspace_helpers_zsh(templates: list[str]) -> str:
    """Return zsh helper functions that discover workspace engines, runs, roles, and templates."""
    bundled = " ".join(shlex.quote(item) for item in templates)
    static_roles = " ".join(shlex.quote(item) for item in BASE_ROLES)
    return (
        "_narwhal_local_engines() {\n"
        "  local -a engines\n"
        "  local f out\n"
        "  for f in runs/dev/run-*/fleet.json(N) runs/*/run-*/fleet.json(N) "
        "runs/*/stages/fleet-limits/*/fleet.json(N) "
        ".narwhal/runs/*/stages/fleet-limits/*/fleet.json(N) "
        "runs/*/fleet.json(N); do\n"
        "    out=\"$(tr '{},' '\\n\\n\\n' < \"$f\" | sed -n "
        '\'s/.*"iid"[[:space:]]*:[[:space:]]*"\\([A-Za-z0-9._:-][A-Za-z0-9._:-]*\\)".*/\\1/p\')"\n'
        '    [[ -n "$out" ]] && engines+=(${(f)out})\n'
        "  done\n"
        "  (( ${#engines} )) && compadd -a engines\n"
        "}\n"
        "_narwhal_runs() {\n"
        "  local -a runs\n"
        "  local d\n"
        "  for d in runs/*(N/) .narwhal/runs/*(N/); do\n"
        '    runs+=("$d")\n'
        "  done\n"
        "  if (( ${#runs} )); then\n"
        "    compadd -a runs\n"
        "  else\n"
        "    _files -/\n"
        "  fi\n"
        "}\n"
        "_narwhal_roles() {\n"
        f"  local -a roles=({static_roles})\n"
        "  local f out\n"
        "  for f in runs/*/run.json(N) .narwhal/runs/*/run.json(N); do\n"
        "    out=\"$(tr '{}[],\"' '\\n\\n\\n\\n\\n\\n' < \"$f\" | sed -n "
        "'/^engine-[0-9][0-9]*$/p; /^router-[0-9][0-9]*$/p')\"\n"
        '    [[ -n "$out" ]] && roles+=(${(f)out})\n'
        "  done\n"
        "  (( ${#roles} )) && compadd -a roles\n"
        "}\n"
        "_narwhal_templates() {\n"
        f"  local -a templates=({bundled})\n"
        "  local f\n"
        "  for f in *.json(N); do\n"
        '    templates+=("$f")\n'
        "  done\n"
        "  (( ${#templates} )) && compadd -a templates\n"
        "}\n"
    )


def _render_zsh(trees: list[tuple[str, _Node]], templates: list[str]) -> str:
    """Render a self-contained zsh completion script with `_describe` summaries."""
    cases: list[str] = []
    known_paths: list[str] = []
    command_names = [prog for prog, _ in trees]

    for prog, root in trees:
        for path, node in _flatten(root):
            key = ":".join((prog, *path))
            if path:
                known_paths.append(key)
            choice_lines: list[str] = []
            handled_opts: set[str] = set()

            if "--template" in node.options:
                handled_opts.add("--template")
                choice_lines.append("      --template) _narwhal_templates; return 0 ;;")
            for option, values in sorted(node.choices.items()):
                if option in handled_opts:
                    continue
                handled_opts.add(option)
                joined = " ".join(shlex.quote(v) for v in values)
                choice_lines.append(f"      {option}) compadd -- {joined}; return 0 ;;")
            for option in sorted(RUN_OPTIONS & set(node.options)):
                if option in handled_opts:
                    continue
                handled_opts.add(option)
                choice_lines.append(f"      {option}) _narwhal_runs; return 0 ;;")
            if "--role" in node.options and "--role" not in handled_opts:
                handled_opts.add("--role")
                choice_lines.append("      --role) _narwhal_roles; return 0 ;;")
            for option in sorted(ENGINE_OPTIONS & set(node.options)):
                if option in handled_opts:
                    continue
                handled_opts.add(option)
                choice_lines.append(f"      {option}) _narwhal_local_engines; return 0 ;;")
            file_opts = sorted(
                ((FILE_OPTIONS | node.path_options) & set(node.options)) - handled_opts
            )
            if file_opts:
                pattern = "|".join(file_opts)
                choice_lines.append(f"      {pattern}) _files; return 0 ;;")

            block: list[str] = []
            if choice_lines:
                block.append('      case "$prev" in')
                block.extend(choice_lines)
                block.append("      esac")

            if prog == "narwhal" and path in ENGINE_ID_COMMANDS:
                block.append('      if [[ "$cur" != -* ]]; then')
                if path == ("fleet", "logs"):
                    groups = " ".join(LOG_GROUP_TARGETS)
                    block.append(f"        compadd -- {groups}")
                    block.append("        _narwhal_roles")
                    block.append("        _narwhal_local_engines")
                    block.append("        return 0")
                else:
                    block.append("        _narwhal_local_engines && return 0")
                block.append("      fi")

            sub_entries = [
                _zsh_describe_entry(sub, node.subcommand_help.get(sub, ""))
                for sub in sorted(node.subcommands)
            ]
            opt_entries = [
                _zsh_describe_entry(opt, node.option_help.get(opt, ""))
                for opt in sorted(node.options)
            ]
            pos_words = sorted({val for vals in node.positionals for val in vals})

            if sub_entries:
                block.append(f"      local -a subcommands=({' '.join(sub_entries)})")
            if opt_entries:
                block.append(f"      local -a options=({' '.join(opt_entries)})")

            if sub_entries and opt_entries:
                block.append('      if [[ "$cur" == -* ]]; then')
                block.append("        _describe -t options 'option' options")
                block.append("      else")
                block.append("        _describe -t commands 'command' subcommands")
                if pos_words:
                    joined_pos = " ".join(shlex.quote(w) for w in pos_words)
                    block.append(f"        compadd -- {joined_pos}")
                block.append("      fi")
            elif sub_entries:
                block.append("      _describe -t commands 'command' subcommands")
                if pos_words:
                    joined_pos = " ".join(shlex.quote(w) for w in pos_words)
                    block.append(f"      compadd -- {joined_pos}")
            elif opt_entries:
                if pos_words:
                    joined_pos = " ".join(shlex.quote(w) for w in pos_words)
                    block.append('      if [[ "$cur" != -* ]]; then')
                    block.append(f"        compadd -- {joined_pos}")
                    block.append("      fi")
                block.append("      _describe -t options 'option' options")
            elif pos_words:
                joined_pos = " ".join(shlex.quote(w) for w in pos_words)
                block.append(f"      compadd -- {joined_pos}")
            else:
                block.append("      :")

            cases.append(f"    {shlex.quote(key)})\n" + "\n".join(block) + "\n      ;;")

    known_list = " ".join(shlex.quote(item) for item in sorted(known_paths))
    targets = " ".join(command_names)
    return (
        f"#compdef {targets}\n" + _workspace_helpers_zsh(templates) + "_narwhal() {\n"
        "  local cur prev prog key word candidate i\n"
        "  cur=$words[CURRENT]\n"
        "  prev=$words[CURRENT-1]\n"
        '  prog="${words[1]##*/}"\n'
        '  [[ -z "$prog" ]] && prog="narwhal"\n'
        f"  local -a known=({known_list})\n"
        '  key="$prog"\n'
        "  for ((i = 2; i < CURRENT; i++)); do\n"
        "    word=$words[i]\n"
        '    if [[ "$word" == -* ]]; then\n'
        '      if [[ "$word" == "--format" || "$word" == "--color" '
        '|| "$word" == "--theme" ]]; then\n'
        "        ((i++))\n"
        "      fi\n"
        "      continue\n"
        "    fi\n"
        '    candidate="${key}:${word}"\n'
        "    if (( ${known[(Ie)$candidate]} )); then\n"
        '      key="$candidate"\n'
        "    else\n"
        "      break\n"
        "    fi\n"
        "  done\n"
        '  case "$key" in\n' + "\n".join(cases) + "\n  esac\n"
        "}\n"
        f"compdef _narwhal {targets}\n"
    )


def _fish_quote(text: str) -> str:
    """Quote `text` safely for a fish shell single-quoted literal."""
    if text and _FISH_BARE_RE.fullmatch(text):
        return text
    escaped = text.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _fish_cond(
    path: tuple[str, ...], exclude: tuple[str, ...] = (), *, has_tree: bool = True
) -> str:
    """Build a fish `complete -n` guard expression for `path`."""
    if not path:
        return "__fish_use_subcommand" if has_tree else ""
    checks = [f"__fish_seen_subcommand_from {_fish_quote(part)}" for part in path]
    if exclude:
        joined = " ".join(_fish_quote(child) for child in sorted(exclude))
        checks.append(f"not __fish_seen_subcommand_from {joined}")
    return "; and ".join(checks)


def _render_fish(trees: list[tuple[str, _Node]], templates: list[str]) -> str:
    """Render a self-contained fish completion script covering all `trees`."""
    bundled = " ".join(_fish_quote(item) for item in templates)
    static_roles = " ".join(_fish_quote(item) for item in BASE_ROLES)
    lines = [
        "# fish completion for narwhal",
        "function __narwhal_local_engines",
        "    for f in runs/dev/run-*/fleet.json runs/*/run-*/fleet.json "
        "runs/*/stages/fleet-limits/*/fleet.json "
        ".narwhal/runs/*/stages/fleet-limits/*/fleet.json runs/*/fleet.json",
        '        if test -f "$f"',
        "            tr '{},' '\\n\\n\\n' < \"$f\" | sed -n "
        '\'s/.*"iid"[[:space:]]*:[[:space:]]*"\\([A-Za-z0-9._:-][A-Za-z0-9._:-]*\\)".*/\\1/p\'',
        "        end",
        "    end",
        "end",
        "function __narwhal_runs",
        "    for d in runs/* .narwhal/runs/*",
        '        if test -d "$d"',
        '            printf "%s\\n" "$d"',
        "        end",
        "    end",
        "end",
        "function __narwhal_roles",
        f"    printf '%s\\n' {static_roles}",
        "    for f in runs/*/run.json .narwhal/runs/*/run.json",
        '        if test -f "$f"',
        "            tr '{}[],\"' '\\n\\n\\n\\n\\n\\n' < \"$f\" | sed -n "
        "'/^engine-[0-9][0-9]*$/p; /^router-[0-9][0-9]*$/p'",
        "        end",
        "    end",
        "end",
        "function __narwhal_templates",
        *(["    printf '%s\\n' " + bundled] if bundled else []),
        "    for f in *.json",
        '        if test -f "$f"',
        '            printf "%s\\n" "$f"',
        "        end",
        "    end",
        "end",
    ]
    for prog, root in trees:
        has_tree = bool(root.subcommands)
        prog_q = _fish_quote(prog)
        for path, node in _flatten(root):
            cond = _fish_cond(path, exclude=tuple(node.subcommands), has_tree=has_tree)
            guard = f" -n {_fish_quote(cond)}" if cond else ""
            for sub in sorted(node.subcommands):
                desc = node.subcommand_help.get(sub, "")
                desc_part = f" -d {_fish_quote(desc)}" if desc else ""
                lines.append(f"complete -c {prog_q}{guard} -f -a {_fish_quote(sub)}{desc_part}")
            for choices in node.positionals:
                lines.extend(
                    f"complete -c {prog_q}{guard} -f -a {_fish_quote(val)}" for val in choices
                )
            for opt in sorted(node.options):
                desc = node.option_help.get(opt, "")
                desc_part = f" -d {_fish_quote(desc)}" if desc else ""
                if opt.startswith("--"):
                    flag = _fish_quote(opt.removeprefix("--"))
                    flag_spec = f"-l {flag}"
                elif opt.startswith("-") and len(opt) == 2:
                    flag_spec = f"-s {_fish_quote(opt[1])}"
                else:
                    continue
                if opt == "--template":
                    lines.append(
                        f"complete -c {prog_q}{guard} {flag_spec} "
                        f"-xa '(__narwhal_templates)'{desc_part}"
                    )
                elif opt in node.choices:
                    vals = " ".join(node.choices[opt])
                    lines.append(
                        f"complete -c {prog_q}{guard} {flag_spec} "
                        f"-xa {_fish_quote(vals)}{desc_part}"
                    )
                elif opt in RUN_OPTIONS:
                    lines.append(
                        f"complete -c {prog_q}{guard} {flag_spec} -xa '(__narwhal_runs)'{desc_part}"
                    )
                elif opt == "--role":
                    lines.append(
                        f"complete -c {prog_q}{guard} {flag_spec} "
                        f"-xa '(__narwhal_roles)'{desc_part}"
                    )
                elif opt in ENGINE_OPTIONS:
                    lines.append(
                        f"complete -c {prog_q}{guard} {flag_spec} "
                        f"-xa '(__narwhal_local_engines)'{desc_part}"
                    )
                elif opt in FILE_OPTIONS or opt in node.path_options:
                    lines.append(f"complete -c {prog_q}{guard} {flag_spec} -r -F{desc_part}")
                else:
                    lines.append(f"complete -c {prog_q}{guard} {flag_spec}{desc_part}")
            if prog == "narwhal" and path in ENGINE_ID_COMMANDS:
                if path == ("fleet", "logs"):
                    groups = " ".join(LOG_GROUP_TARGETS)
                    lines.append(f"complete -c {prog_q}{guard} -f -a {_fish_quote(groups)}")
                    lines.append(f"complete -c {prog_q}{guard} -f -a '(__narwhal_roles)'")
                lines.append(f"complete -c {prog_q}{guard} -f -a '(__narwhal_local_engines)'")
    return "\n".join(lines) + "\n"


def _ps_quote(text: str) -> str:
    """Quote `text` as a literal single-quoted PowerShell string."""
    return "'" + text.replace("'", "''") + "'"


def _render_powershell(trees: list[tuple[str, _Node]], templates: list[str]) -> str:
    """Render a self-contained PowerShell `Register-ArgumentCompleter` script."""
    command_names = ", ".join(_ps_quote(prog) for prog, _ in trees)
    bundled_templates = ", ".join(_ps_quote(item) for item in templates)
    base_roles = ", ".join(_ps_quote(item) for item in BASE_ROLES)
    log_groups = ", ".join(_ps_quote(item) for item in LOG_GROUP_TARGETS)
    known_paths: list[str] = []
    switch_cases: list[str] = []

    for prog, root in trees:
        for path, node in _flatten(root):
            key = ":".join((prog, *path))
            if path:
                known_paths.append(key)
            prev_arms: list[str] = []
            handled_opts: set[str] = set()

            if "--template" in node.options:
                handled_opts.add("--template")
                prev_arms.append(
                    "                '--template' { return (_NarwhalMatch (_NarwhalTemplates)) }"
                )
            for option, values in sorted(node.choices.items()):
                if option in handled_opts:
                    continue
                handled_opts.add(option)
                vals_ps = ", ".join(_ps_quote(v) for v in values)
                prev_arms.append(
                    f"                {_ps_quote(option)} {{ return (_NarwhalMatch @({vals_ps})) }}"
                )
            for option in sorted(RUN_OPTIONS & set(node.options)):
                if option in handled_opts:
                    continue
                handled_opts.add(option)
                opt_q = _ps_quote(option)
                prev_arms.append(
                    f"                {opt_q} {{ return (_NarwhalMatch (_NarwhalRuns)) }}"
                )
            if "--role" in node.options and "--role" not in handled_opts:
                handled_opts.add("--role")
                prev_arms.append(
                    "                '--role' { return (_NarwhalMatch (_NarwhalRoles)) }"
                )
            for option in sorted(ENGINE_OPTIONS & set(node.options)):
                if option in handled_opts:
                    continue
                handled_opts.add(option)
                opt_q = _ps_quote(option)
                prev_arms.append(
                    f"                {opt_q} {{ return (_NarwhalMatch (_NarwhalEngines)) }}"
                )
            for option in sorted(
                ((FILE_OPTIONS | node.path_options) & set(node.options)) - handled_opts
            ):
                handled_opts.add(option)
                prev_arms.append(f"                {_ps_quote(option)} {{ return }}")

            body_lines: list[str] = []
            if prev_arms:
                body_lines.append("            switch ($prev) {")
                body_lines.extend(prev_arms)
                body_lines.append("            }")

            if prog == "narwhal" and path in ENGINE_ID_COMMANDS:
                body_lines.append("            if (-not $wordToComplete.StartsWith('-')) {")
                if path == ("fleet", "logs"):
                    body_lines.append(
                        f"                $targets = @({log_groups}) + "
                        "(_NarwhalRoles) + (_NarwhalEngines)"
                    )
                    body_lines.append("                return (_NarwhalMatch $targets)")
                else:
                    body_lines.append("                $engines = @(_NarwhalEngines)")
                    body_lines.append(
                        "                if ($engines.Count -gt 0) "
                        "{ return (_NarwhalMatch $engines) }"
                    )
                body_lines.append("            }")

            entries: list[str] = []
            for sub in sorted(node.subcommands):
                tip = node.subcommand_help.get(sub, sub)
                entries.append(f"@({_ps_quote(sub)}, 'Command', {_ps_quote(tip)})")
            for vals in node.positionals:
                entries.extend(
                    f"@({_ps_quote(val)}, 'ParameterValue', {_ps_quote(val)})" for val in vals
                )
            for opt in sorted(node.options):
                tip = node.option_help.get(opt, opt)
                entries.append(f"@({_ps_quote(opt)}, 'ParameterName', {_ps_quote(tip)})")

            joined_entries = ", ".join(entries)
            body_lines.append(f"            return (_NarwhalItems @({joined_entries}))")
            switch_cases.append(
                f"        {_ps_quote(key)} {{\n" + "\n".join(body_lines) + "\n        }"
            )

    known_ps = ", ".join(_ps_quote(item) for item in sorted(known_paths))
    return (
        "# PowerShell completion for narwhal\n"
        f"Register-ArgumentCompleter -Native -CommandName @({command_names}) -ScriptBlock {{\n"
        "    param($wordToComplete, $commandAst, $cursorPosition)\n"
        "    function _NarwhalEngines {\n"
        "        $patterns = @(\n"
        "            'runs/dev/run-*/fleet.json',\n"
        "            'runs/*/run-*/fleet.json',\n"
        "            'runs/*/stages/fleet-limits/*/fleet.json',\n"
        "            '.narwhal/runs/*/stages/fleet-limits/*/fleet.json',\n"
        "            'runs/*/fleet.json'\n"
        "        )\n"
        "        foreach ($pat in $patterns) {\n"
        "            Get-Item -Path $pat -ErrorAction SilentlyContinue | ForEach-Object {\n"
        "                $raw = Get-Content -Raw -LiteralPath $_.FullName "
        "-ErrorAction SilentlyContinue\n"
        "                if ($raw) {\n"
        '                    [regex]::Matches($raw, \'"iid"\\s*:\\s*"([A-Za-z0-9._:-]+)"\') '
        "| ForEach-Object {\n"
        "                        $_.Groups[1].Value\n"
        "                    }\n"
        "                }\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "    function _NarwhalRuns {\n"
        "        foreach ($root in @('runs', '.narwhal/runs')) {\n"
        "            if (Test-Path -LiteralPath $root -PathType Container) {\n"
        "                Get-ChildItem -LiteralPath $root -Directory "
        "-ErrorAction SilentlyContinue | ForEach-Object {\n"
        '                    "$root/$($_.Name)"\n'
        "                }\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "    function _NarwhalRoles {\n"
        f"        @({base_roles})\n"
        "        foreach ($pat in @('runs/*/run.json', '.narwhal/runs/*/run.json')) {\n"
        "            Get-Item -Path $pat -ErrorAction SilentlyContinue | ForEach-Object {\n"
        "                $raw = Get-Content -Raw -LiteralPath $_.FullName "
        "-ErrorAction SilentlyContinue\n"
        "                if ($raw) {\n"
        "                    [regex]::Matches($raw, '\\b(?:engine|router)-[0-9]+\\b') "
        "| ForEach-Object {\n"
        "                        $_.Value\n"
        "                    }\n"
        "                }\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "    function _NarwhalTemplates {\n"
        f"        @({bundled_templates})\n"
        "        Get-ChildItem -Path '*.json' -File "
        "-ErrorAction SilentlyContinue | ForEach-Object {\n"
        "            $_.Name\n"
        "        }\n"
        "    }\n"
        "    function _NarwhalMatch($candidates) {\n"
        "        $seen = @{}\n"
        "        foreach ($item in $candidates) {\n"
        '            if ($null -ne $item -and $item -ne "" -and '
        "-not $seen.ContainsKey($item) -and "
        "$item.StartsWith($wordToComplete, [System.StringComparison]::OrdinalIgnoreCase)) {\n"
        "                $seen[$item] = $true\n"
        "                [System.Management.Automation.CompletionResult]::new("
        "$item, $item, 'ParameterValue', $item)\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "    function _NarwhalItems($items) {\n"
        "        foreach ($entry in $items) {\n"
        "            $val = $entry[0]\n"
        "            $kind = $entry[1]\n"
        "            $tip = $entry[2]\n"
        "            if ($val.StartsWith($wordToComplete, "
        "[System.StringComparison]::OrdinalIgnoreCase)) {\n"
        "                [System.Management.Automation.CompletionResult]::new("
        "$val, $val, $kind, $tip)\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "    $elements = @($commandAst.CommandElements)\n"
        "    $prog = if ($elements.Count -gt 0) {\n"
        "        [System.IO.Path]::GetFileNameWithoutExtension("
        "$elements[0].Extent.Text.Trim('\"', \"'\"))\n"
        "    } else { 'narwhal' }\n"
        "    $limit = $elements.Count\n"
        "    if ($wordToComplete -ne '' -and $limit -gt 1) { $limit -= 1 }\n"
        "    $preceding = @()\n"
        "    for ($idx = 1; $idx -lt $limit; $idx++) {\n"
        "        $preceding += $elements[$idx].Extent.Text\n"
        "    }\n"
        "    $prev = if ($preceding.Count -gt 0) { $preceding[$preceding.Count - 1] } else { '' }\n"
        f"    $known = @({known_ps})\n"
        "    $key = $prog\n"
        "    for ($i = 0; $i -lt $preceding.Count; $i++) {\n"
        "        $word = $preceding[$i]\n"
        "        if ($word.StartsWith('-')) {\n"
        "            if ($word -in @('--format', '--color', '--theme')) { $i++ }\n"
        "            continue\n"
        "        }\n"
        '        $candidate = "${key}:${word}"\n'
        "        if ($known -contains $candidate) {\n"
        "            $key = $candidate\n"
        "        } else {\n"
        "            break\n"
        "        }\n"
        "    }\n"
        "    switch ($key) {\n" + "\n".join(switch_cases) + "\n    }\n"
        "}\n"
    )


def generate(parser: argparse.ArgumentParser, shell: str) -> str:
    """Generate the completion script for `shell` (`bash`, `zsh`, `fish`, or `powershell`)."""
    if shell not in SHELLS:
        raise ValueError(f"unsupported shell {shell!r}; choose from {', '.join(SHELLS)}")
    trees = _command_trees(parser)
    templates = _dev_templates()
    if shell == "bash":
        return _render_bash(trees, templates)
    if shell == "zsh":
        return _render_zsh(trees, templates)
    if shell == "fish":
        return _render_fish(trees, templates)
    return _render_powershell(trees, templates)


def detect_shell(environ: Mapping[str, str] | None = None) -> str:
    """Infer the active shell name from `SHELL` or `PSModulePath`."""
    env = os.environ if environ is None else environ
    raw_shell = env.get("SHELL", "").strip()
    if raw_shell:
        name = Path(raw_shell).name.lower().removesuffix(".exe")
        if name in ("bash", "zsh", "fish"):
            return name
        if name in ("pwsh", "powershell"):
            return "powershell"
    if env.get("PSModulePath"):
        return "powershell"
    raise ValueError(
        "cannot detect active shell from SHELL; pass --shell {bash,zsh,fish,powershell}"
    )


def default_install_path(shell: str, environ: Mapping[str, str] | None = None) -> Path:
    """Return the user-scoped completion destination path for `shell`."""
    if shell not in SHELLS:
        raise ValueError(f"unsupported shell {shell!r}; choose from {', '.join(SHELLS)}")
    env = os.environ if environ is None else environ
    home = Path(env["HOME"]).expanduser() if env.get("HOME") else Path.home()
    if shell == "bash":
        data_home = (
            Path(env["XDG_DATA_HOME"]).expanduser()
            if env.get("XDG_DATA_HOME")
            else home / ".local" / "share"
        )
        return data_home / "bash-completion" / "completions" / "narwhal"
    if shell == "zsh":
        if env.get("ZDOTDIR"):
            return Path(env["ZDOTDIR"]).expanduser() / ".zfunc" / "_narwhal"
        if env.get("XDG_CONFIG_HOME"):
            return Path(env["XDG_CONFIG_HOME"]).expanduser() / "zsh" / "completions" / "_narwhal"
        return home / ".zfunc" / "_narwhal"
    config_home = (
        Path(env["XDG_CONFIG_HOME"]).expanduser()
        if env.get("XDG_CONFIG_HOME")
        else home / ".config"
    )
    if shell == "fish":
        return config_home / "fish" / "completions" / "narwhal.fish"
    return config_home / "powershell" / "narwhal-completion.ps1"


def _install_hint(shell: str, destination: Path, *, dry_run: bool) -> str:
    """Format a one-line activation hint for an installed or previewed completion script."""
    action = "Would install" if dry_run else "Installed"
    quoted = shlex.quote(str(destination))
    if shell == "bash":
        return f"{action} bash completions to {destination} (load now: source {quoted})"
    if shell == "zsh":
        parent = shlex.quote(str(destination.parent))
        return (
            f"{action} zsh completions to {destination} "
            f"(ensure {parent} is in fpath before compinit)"
        )
    if shell == "fish":
        return f"{action} fish completions to {destination} (load now: source {quoted})"
    ps_path = _ps_quote(str(destination))
    return f"{action} powershell completions to {destination} (add '. {ps_path}' to $PROFILE)"


def _uncollapsed_absolute(path: Path) -> Path:
    """Anchor `path` to the working directory without collapsing `..` segments."""
    raw = os.fspath(path)
    if not os.path.isabs(raw):
        raw = os.path.join(os.getcwd(), raw)
    return Path(raw)


def _trusted_ancestor_prefixes(home: Path) -> set[Path]:
    """Return uncollapsed directory prefixes of `home`, `cwd`, and the system temp root."""
    trusted: set[Path] = set()
    for root in (home, Path.cwd(), Path(tempfile.gettempdir())):
        anchored = _uncollapsed_absolute(root)
        parts = anchored.parts
        if not parts:
            continue
        prefix = Path(parts[0])
        trusted.add(prefix)
        for segment in parts[1:]:
            prefix = prefix / segment
            trusted.add(prefix)
    return trusted


def _check_no_symlink_components(destination: Path, home: Path) -> None:
    """Reject `destination` when it or an untrusted path component is a symbolic link."""
    anchored = _uncollapsed_absolute(destination)
    parts = anchored.parts
    if not parts:
        return
    trusted = _trusted_ancestor_prefixes(home)
    prefix = Path(parts[0])
    left_trusted = prefix not in trusted
    last_symlink: Path | None = (
        prefix if (os.path.lexists(prefix) and prefix.is_symlink()) else None
    )
    last_idx = len(parts) - 1
    for idx, segment in enumerate(parts[1:], start=1):
        if segment == "..":
            if last_symlink is not None:
                raise ValueError(f"refusing to write through symbolic link {last_symlink}")
            left_trusted = True
        prefix = prefix / segment
        is_link = os.path.lexists(prefix) and prefix.is_symlink()
        if is_link:
            last_symlink = prefix
        if idx == last_idx:
            if is_link:
                raise ValueError(f"refusing to write through symbolic link {prefix}")
            continue
        if prefix not in trusted:
            left_trusted = True
        if left_trusted and is_link:
            raise ValueError(f"refusing to write through symbolic link {prefix}")
    collapsed = Path(os.path.abspath(os.fspath(anchored)))
    if os.path.lexists(collapsed) and collapsed.is_symlink():
        raise ValueError(f"refusing to write through symbolic link {collapsed}")


def _validate_existing_target(destination: Path) -> None:
    """Reject `destination` when it exists as a symbolic link, directory, or special file."""
    try:
        meta = os.lstat(destination)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(meta.st_mode):
        raise ValueError(f"refusing to write through symbolic link {destination}")
    if stat.S_ISDIR(meta.st_mode):
        raise ValueError(f"destination {destination} is a directory")
    if not stat.S_ISREG(meta.st_mode):
        raise ValueError(f"destination {destination} is not a regular file")


def _write_completion_file(destination: Path, script: str, *, home: Path) -> None:
    """Write `script` to `destination` without following symbolic links."""
    _check_no_symlink_components(destination, home)
    _validate_existing_target(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_TRUNC
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(destination, flags, 0o644)
    except OSError as exc:
        if os.path.lexists(destination) and destination.is_symlink():
            raise ValueError(f"refusing to write through symbolic link {destination}") from None
        raise ValueError(f"cannot write {destination}: {exc}") from exc
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"destination {destination} is not a regular file")
        stream.write(script)


def install_completion(
    parser: argparse.ArgumentParser,
    *,
    shell: str | None = None,
    destination: Path | None = None,
    dry_run: bool = False,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, Path]:
    """Validate and optionally write the completion script for `shell` to `destination`."""
    env = os.environ if environ is None else environ
    home = Path(env["HOME"]).expanduser() if env.get("HOME") else Path.home()
    resolved_shell = detect_shell(env) if shell is None else shell
    target_path = (
        default_install_path(resolved_shell, env)
        if destination is None
        else destination.expanduser()
    )
    _check_no_symlink_components(target_path, home)
    _validate_existing_target(target_path)
    script = generate(parser, resolved_shell)
    if not dry_run:
        results.add_artifact("completion", target_path)
        _write_completion_file(target_path, script, home=home)
    return resolved_shell, target_path


def add_commands(commands: Any) -> None:
    """Register `narwhal completion` on the root parser."""
    parser = commands.add_parser(
        "completion",
        help="Print or install shell completion scripts for bash, zsh, fish, or PowerShell",
        description=DESCRIPTION,
        epilog=documentation("reference/cli/narwhal.md"),
    )
    parser.add_argument(
        "target",
        choices=TARGETS,
        help="shell name to print, or install to write a completion file",
    )
    parser.add_argument(
        "--shell",
        choices=SHELLS,
        default=None,
        help="target shell for install (default: active shell)",
    )
    parser.add_argument(
        "--path",
        type=Path,
        default=None,
        metavar="FILE",
        help="destination file path for install (default: shell completion directory)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview the install path without writing files",
    )
    results.add_format(parser)


def run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Print or install the completion script for the requested shell."""
    if args.target != "install":
        if args.shell is not None or args.path is not None or args.dry_run:
            parser.error("--shell, --path, and --dry-run apply to install only")
        results.set_operation("completion")
        script = generate(parser, args.target)
        results.set_data({"shell": args.target, "script": script})
        if not results.json_mode():
            print(script, end="")
        return 0

    results.set_operation("completion install")
    try:
        resolved_shell, dest = install_completion(
            parser,
            shell=args.shell,
            destination=args.path,
            dry_run=bool(args.dry_run),
        )
    except (OSError, ValueError) as exc:
        results.set_status("invalid_input")
        results.record_error("invalid_input", str(exc), stage="completion")
        if results.json_mode():
            return 2
        return failure("narwhal", "completion install", exc, 2)

    installed = not bool(args.dry_run)
    results.set_data(
        {
            "shell": resolved_shell,
            "path": str(dest),
            "installed": installed,
            "dry_run": bool(args.dry_run),
        }
    )
    if not results.json_mode():
        print(_install_hint(resolved_shell, dest, dry_run=bool(args.dry_run)))
    return 0
