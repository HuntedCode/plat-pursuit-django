"""Run single methods of the sync worker for real, without importing its module.

Importing `trophies.token_keeper` starts a live worker: PSN logins, health loops, job threads. So a method under test
is compiled from the source instead, with the module's own imports around it. What the method reaches on `self` or in
Redis is the test's to supply.
"""

import ast
import logging
from pathlib import Path

SOURCE = Path('trophies/token_keeper.py')


def worker(*methods, **scope):
    """An instance of a `TokenKeeper` that has only these `methods`. `scope` replaces names of the module."""
    module = ast.parse(SOURCE.read_text(encoding='utf-8'))
    keeper = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == 'TokenKeeper')
    keeper.body = [node for node in keeper.body if isinstance(node, ast.FunctionDef) and node.name in methods]
    missing = set(methods) - {node.name for node in keeper.body}
    assert not missing, f'TokenKeeper has no {missing}'

    kept = [node for node in module.body if isinstance(node, (ast.Import, ast.ImportFrom))
            or isinstance(node, ast.ClassDef) and node.name == 'PSNOutageError' or _is_constant(node)]
    names = {'__package__': 'trophies', '__name__': 'trophies.worker_under_test', 'logger': logging.getLogger('worker')}
    exec(compile(ast.Module([*kept, keeper], []), str(SOURCE), 'exec'), names)
    names.update(scope)
    return names['TokenKeeper']()


def _is_constant(node):
    """A module-level `NAME = <literal>`. Never an expression that could start something."""
    if not (isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)):
        return False
    try:
        ast.literal_eval(node.value)
    except ValueError:
        return False
    return True
