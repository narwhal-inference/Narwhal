"""Tests that the app covers every command."""

from __future__ import annotations

import argparse

from narwhal import command
from narwhal.app import areas, host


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


def parses(parser, argv):
    """Whether `parser.parse_args(argv)` succeeds without exiting."""
    try:
        parser.parse_args(argv)
    except SystemExit:
        return False
    return True


def test_the_app_runs_every_command_that_needs_no_option(capsys):
    parser = command.build_parser()

    assert {name for name in leaves(parser) if parses(parser, name.split())} == set(areas.PLAIN)
    assert all(parses(parser, list(argv)) for argvs in areas.RUNS.values() for argv in argvs)
    assert set(areas.PLAIN) >= areas.CHANGES


def test_every_listed_command_has_a_whole_sentence_as_its_summary():
    described = areas.describe(host.summaries())
    commands = [one for area in described for one in area["commands"]]

    assert all(one["summary"] for one in commands)
    assert not [one["name"] for one in commands if one["summary"].endswith(" vs")]
