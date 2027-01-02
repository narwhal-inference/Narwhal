"""Tests for zero-exception app screen coverage across all CLI commands."""

from __future__ import annotations

import argparse

from narwhal import command
from narwhal.app import areas, host

KNOWN_PAGES = frozenset(
    {
        "home",
        "fleet",
        "add",
        "tools",
        "deploy",
        "ask",
        "requests",
        "measure",
        "diagnose",
        "settings",
        "help",
    }
)


def leaves(parser, path=()):
    """Leaf subcommand names reachable from `parser`."""
    found = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not found:
        return [" ".join(path)]
    return [
        leaf
        for action in found
        for name, child in action.choices.items()
        for leaf in leaves(child, (*path, name))
    ]


def test_every_command_belongs_to_one_area():
    listed = [name for area in areas.AREAS for name in area.commands]

    assert sorted(listed) == sorted(leaves(command.build_parser()))


def test_every_command_maps_to_an_app_screen_with_zero_exceptions():
    all_leaves = sorted(leaves(command.build_parser()))
    unmapped = [name for name in all_leaves if name not in areas.SCREEN_OF_COMMAND]
    extra = [name for name in areas.SCREEN_OF_COMMAND if name not in all_leaves]

    assert unmapped == []
    assert extra == []
    for name in all_leaves:
        place = areas.screen_for(name)
        assert place.get("page") in KNOWN_PAGES, f"{name} -> {place}"

    described = areas.describe(host.summaries())
    for area in described:
        assert area["place"]["page"] in KNOWN_PAGES
        for cmd in area["commands"]:
            assert cmd["place"]["page"] in KNOWN_PAGES


def parses(parser, argv):
    """Whether `parser.parse_args(argv)` succeeds without exiting."""
    try:
        parser.parse_args(argv)
    except SystemExit:
        return False
    return True


def test_the_app_runs_every_command_that_needs_no_option():
    parser = command.build_parser()

    assert {name for name in leaves(parser) if parses(parser, name.split())} == set(areas.PLAIN)
    assert all(parses(parser, list(argv)) for argvs in areas.RUNS.values() for argv in argvs)
    assert set(areas.PLAIN) >= areas.CHANGES


def test_every_listed_command_has_a_whole_sentence_as_its_summary():
    described = areas.describe(host.summaries())
    commands = [one for area in described for one in area["commands"]]

    assert all(one["summary"] for one in commands)
    assert not [one["name"] for one in commands if one["summary"].endswith(" vs")]
