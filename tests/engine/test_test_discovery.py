"""Every test module in the repository is one CI actually collects.

CI runs a bare `pytest -n 4`, and with no paths given pytest collects ONLY the `testpaths` listed in
pyproject.toml. That list is written by hand, and it had missed four apps (gamelists, challenges,
art_reveal, milestones): a test placed in one of them, where docs/guides/testing.md says app tests go,
would never have run, and CI would have stayed green over it.

So this discovers the set instead of trusting the list: every Python file pytest would treat as a test
module (its name matches `python_files` and it defines a test function or class), anywhere in our source
tree, must sit under a configured testpath and outside every `norecursedirs` pattern. The next new app,
or a test dropped in a folder nobody listed, fails here instead of silently. Everything is read from the
live pytest configuration, so the check follows pyproject.toml rather than restating it.
"""
import ast
import fnmatch
import pathlib
import textwrap
import warnings

import pytest

from tests.engine._tree import ROOT, source_files

THIS_FILE = pathlib.Path(__file__).resolve().relative_to(ROOT).as_posix()


def _matches(name, patterns):
    """pytest's rule for python_classes/python_functions: a glob if it has glob characters, else a prefix."""
    return any(fnmatch.fnmatch(name, p) if any(c in p for c in '*?[') else name.startswith(p) for p in patterns)


def _module_level(body):
    """Statements pytest would see at module level, including those inside a top-level if/try."""
    for node in body:
        yield node
        if isinstance(node, ast.If):
            yield from _module_level(node.body + node.orelse)
        elif isinstance(node, (ast.Try, ast.TryStar)):
            handlers = [stmt for handler in node.handlers for stmt in handler.body]
            yield from _module_level(node.body + handlers + node.orelse + node.finalbody)


def _is_test_class(node, class_patterns):
    if _matches(node.name, class_patterns):
        return True
    # pytest's unittest plugin collects ANY TestCase subclass, whatever its name: Django's own
    # convention, `class GameListViews(TestCase)`, would otherwise slip past this guard silently.
    for base in node.bases:
        name = base.attr if isinstance(base, ast.Attribute) else getattr(base, 'id', '')
        if name.endswith('TestCase'):
            return True
    return False


def _defines_tests(path, function_patterns, class_patterns):
    with warnings.catch_warnings():
        # Other files' invalid escapes are their own business, not noise for this test.
        warnings.simplefilter('ignore', SyntaxWarning)
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    for node in _module_level(tree.body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _matches(node.name, function_patterns):
            return True
        if isinstance(node, ast.ClassDef) and _is_test_class(node, class_patterns):
            return True
        if isinstance(node, ast.ImportFrom):
            # pytest collects test functions and classes a module imports, too. A bare TestCase base
            # (`from django.test import TestCase`, the startapp stub) holds no tests: its subclasses
            # are what count, and the class rule above already catches them.
            for alias in node.names:
                name = alias.asname or alias.name
                if name.endswith('TestCase'):
                    continue
                if _matches(name, function_patterns) or _matches(name, class_patterns):
                    return True
    return False


def _excluded_by_norecurse(rel, patterns):
    """True if any folder on the way to `rel` matches a norecursedirs pattern, as pytest matches them:
    a pattern with a slash against the folder's path, one without against its name."""
    parts = rel.split('/')[:-1]
    for depth in range(1, len(parts) + 1):
        folder = '/'.join(parts[:depth])
        for pattern in patterns:
            if '/' in pattern:
                if fnmatch.fnmatch(folder, pattern) or fnmatch.fnmatch(folder, '*/' + pattern):
                    return True
            elif fnmatch.fnmatch(parts[depth - 1], pattern):
                return True
    return False


def _test_modules(config):
    file_patterns = config.getini('python_files')
    function_patterns = config.getini('python_functions')
    class_patterns = config.getini('python_classes')
    return sorted(
        rel for path, rel in source_files('*.py')
        if any(fnmatch.fnmatch(path.name, p) for p in file_patterns)
        and _defines_tests(path, function_patterns, class_patterns)
    )


#: Every shape of module pytest collects tests from. Each must be recognised, or a module written that
#: way in an unlisted folder would be silently skipped by CI and by this guard alike.
COLLECTED_SHAPES = {
    'a test function': 'def test_it():\n    pass\n',
    'a Test class': 'class TestThing:\n    def test_it(self):\n        pass\n',
    'a TestCase named anything': (
        'from django.test import TestCase\n\nclass GameListViews(TestCase):\n    def test_it(self):\n        pass\n'
    ),
    'a TestCase via its module': (
        'import unittest\n\nclass Views(unittest.TestCase):\n    def test_it(self):\n        pass\n'
    ),
    'an imported test function': 'from shared_checks import test_shared\n',
    'a test inside a top-level if': 'import sys\n\nif sys.platform:\n    def test_it():\n        pass\n',
    'a test inside a top-level try': 'try:\n    import x\nexcept ImportError:\n    def test_it():\n        pass\n',
}
#: Files that match `python_files` but hold no tests (settings_test.py is the real one).
NOT_TESTS = {
    'settings': 'DEBUG = False\nDATABASES = {}\n',
    'helpers only': 'def make_thing():\n    return 1\n\nclass Builder:\n    pass\n',
    'the startapp stub': 'from django.test import TestCase\n\n# Create your tests here.\n',
}


def _shape_defines_tests(tmp_path, pytestconfig, source):
    path = tmp_path / 'test_shape.py'
    path.write_text(textwrap.dedent(source), encoding='utf-8')
    return _defines_tests(path, pytestconfig.getini('python_functions'), pytestconfig.getini('python_classes'))


@pytest.mark.parametrize('shape', COLLECTED_SHAPES)
def test_every_collected_shape_counts_as_a_test_module(shape, tmp_path, pytestconfig):
    assert _shape_defines_tests(tmp_path, pytestconfig, COLLECTED_SHAPES[shape])


@pytest.mark.parametrize('shape', NOT_TESTS)
def test_a_module_without_tests_does_not(shape, tmp_path, pytestconfig):
    assert not _shape_defines_tests(tmp_path, pytestconfig, NOT_TESTS[shape])


def test_every_configured_testpath_exists(pytestconfig):
    """A misspelt testpath would drop its folder from CI without an error."""
    testpaths = pytestconfig.getini('testpaths')
    assert testpaths, 'pyproject.toml lists no testpaths'
    missing = [p for p in testpaths if not (ROOT / p).is_dir()]
    assert not missing, f'testpaths that do not exist: {missing}'


def test_every_test_module_is_one_ci_collects(pytestconfig):
    testpaths = [p.rstrip('/') for p in pytestconfig.getini('testpaths')]
    norecurse = pytestconfig.getini('norecursedirs')
    modules = _test_modules(pytestconfig)
    # The sweep must find real tests, this file among them, or a broken sweep would pass vacuously.
    assert THIS_FILE in modules, f'the sweep did not find {THIS_FILE}; it is not seeing the test tree'

    unreached = [
        rel for rel in modules
        if not any(rel == p or rel.startswith(p + '/') for p in testpaths)
        or _excluded_by_norecurse(rel, norecurse)
    ]
    assert not unreached, (
        f'CI never collects these test modules: {unreached}. Add their folder to `testpaths` in '
        'pyproject.toml (or move them under one), and keep them out of `norecursedirs`.'
    )
