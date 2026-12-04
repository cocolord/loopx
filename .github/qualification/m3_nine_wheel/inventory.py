import argparse
from importlib import metadata
import json
from pathlib import Path
import sys

from loopx import __version__
from loopx.cli import build_parser
import loopx.cli

parser = build_parser()

def visible_flags(action):
    return [opt for opt in action.option_strings if action.help != argparse.SUPPRESS]

def describe(parent, path=()):
    routes = {}
    flags = {
        flag: {
            "dest": a.dest, "nargs": a.nargs,
            "required": a.required,
            "choices": [str(choice) for choice in a.choices] if a.choices is not None else None,
        }
        for a in parent._actions if not isinstance(a, argparse._SubParsersAction)
        for flag in visible_flags(a)
    }
    children = {}
    for action in parent._actions:
        if isinstance(action, argparse._SubParsersAction):
            for key, command in action.choices.items():
                assert key not in children
                children[key] = command
    if path:
        routes[" ".join(path)] = {
            "flags": flags,
            "children": sorted(children),
            "required_positionals": [
                a.dest for a in parent._actions
                if not isinstance(a, argparse._SubParsersAction) and not a.option_strings and a.required
            ],
        }
    for word, command in sorted(children.items()):
        routes.update(describe(command, (*path, word)))
    return routes

print(json.dumps({
    "python": sys.version.split()[0],
    "version": __version__,
    "owner": metadata.distribution("loopx").metadata["Name"],
    "parser": str(Path(loopx.cli.__file__).resolve()),
    "routes": describe(parser),
}, indent=2))
