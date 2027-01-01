"""The list in tests/guards.py is about the code as it is.

Running it takes minutes, so that happens once a week and by hand. What can go wrong
in between is that a line on the list is moved or reworded, and then the list would
stop guarding anything without a sound.
"""

from pathlib import Path

import pytest

from tests.guards import GUARDS, ROOT, _exists, where


@pytest.mark.parametrize("guard", GUARDS, ids=lambda g: "-".join(g.without.split()[:7]))
def test_every_line_on_the_list_is_in_the_code_once(guard):
    path = where(guard.line)
    assert guard.instead != guard.line
    compile(path.read_text().replace(guard.line, guard.instead), str(path), "exec")
    assert _exists(Path(ROOT), guard.look)


def test_no_guard_is_on_the_list_twice():
    assert len({g.without for g in GUARDS}) == len(GUARDS)
