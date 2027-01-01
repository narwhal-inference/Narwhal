"""Tests that the app covers every command."""

from __future__ import annotations

import argparse

from narwhal import command
from narwhal.app import areas, host


def leaves(parser, path=()):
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


def test_every_command_the_app_runs_parses():
    parser = command.build_parser()

    for argvs in areas.RUNS.values():
        for argv in argvs:
            parser.parse_args(list(argv))


def test_every_listed_command_has_a_whole_sentence_as_its_summary():
    described = areas.describe(host.summaries())
    commands = [one for area in described for one in area["commands"]]

    assert all(one["summary"] for one in commands)
    assert not [one["name"] for one in commands if one["summary"].endswith(" vs")]
