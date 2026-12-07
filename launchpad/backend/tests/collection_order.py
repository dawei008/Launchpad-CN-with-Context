"""The arguments of one directory tree are collected together, whatever order they came in.

pytest (9.1) collects the directory of a FILE argument again for every such argument, and
that gives the directory's subdirectories new nodes. The fixtures of a subdirectory's
`conftest.py` are bound to the node that subdirectory was FIRST collected as. So

    tests/coa_delegation/test_a.py  tests/test_config.py  tests/coa_delegation/test_b.py

puts `test_b.py` under a second node of `tests/coa_delegation`, where the fixtures of
`tests/coa_delegation/conftest.py` are not found: every test of the file is a setup error,
`fixture 'provider' not found`. It needs no parallel run and no import order — only a file
of a directory named between two arguments of one of its subdirectories, which any list
that is not sorted can do (a search's output, a hand-picked set). Under xdist every worker
collects the same way and the errors show on the workers that were handed those tests.

`grouped` keeps the arguments in the order given except for this: an argument is moved up
to the earlier arguments of the same directory, at every level. The arguments under any
directory are then one unbroken run, so no directory is collected again between two
arguments of one of its subdirectories. A list whose directories are already unbroken runs
— a sorted one, a single directory, `b.py a.py` — comes back unchanged.
"""

import os
from collections.abc import Sequence
from pathlib import Path


class _Tree:
    def __init__(self) -> None:
        self.arguments: list[str] = []          # the ones naming exactly this path
        self.children: dict[str, _Tree] = {}    # in the order first named

    def flat(self) -> list[str]:
        return [*self.arguments, *(a for child in self.children.values() for a in child.flat())]


def grouped(arguments: Sequence[str], base: Path) -> list[str]:
    """`arguments` (paths, or `path::name…`, relative to `base` or absolute) with every
    directory's arguments next to each other, otherwise in the order given."""
    root = _Tree()
    for argument in arguments:
        path = os.path.normpath(os.path.join(base, argument.split("::", 1)[0]))
        node = root
        for part in Path(path).parts:
            node = node.children.setdefault(part, _Tree())
        node.arguments.append(argument)
    return root.flat()
