from fnmatch import fnmatch


def _runner_match(name: str, pattern: str) -> bool:
    """Match a file name the way pytest and unittest discover do.

    Both call fnmatch.fnmatch. On Windows, os.path.normcase folds case, so
    Test_api.py matches test_*.py. fnmatchcase never folds case.
    """
    return fnmatch(name, pattern)


def is_test_module_name(name: str) -> bool:
    # pytest's default python_files (test_*.py, *_test.py) and unittest
    # discover's default pattern (test*.py, such as test.py or testExample.py).
    return _runner_match(name, 'test*.py') or _runner_match(name, '*_test.py')


def is_test(path: str) -> bool:
    parts = path.split('/')
    name = parts[-1]
    return 'tests' in parts[:-1] or name == 'conftest.py' or is_test_module_name(name)


def is_config(path: str) -> bool:
    # Every pytest config filename: rootdir/inifile search order, including the
    # pytest 9 TOML names (pytest.toml, .pytest.toml) and the hidden .pytest.ini.
    return path.split('/')[-1] in ('pytest.toml', '.pytest.toml', 'pytest.ini', '.pytest.ini',
                                   'pyproject.toml', 'setup.cfg', 'tox.ini')


# pytest's default norecursedirs. Recursive collection skips a directory whose
# basename matches one of these patterns, so a module below it is not run.
DEFAULT_NORECURSEDIRS = ('*.egg', '.*', '_darcs', 'build', 'CVS', 'dist', 'node_modules', 'venv', '{arch}')


# Of those patterns, the ones whose names cannot be an importable package name.
# unittest discover only recurses into importable packages, so these are the
# only ones that also keep unittest from loading a module below them.
UNITTEST_UNIMPORTABLE_DIRS = ('*.egg', '.*', '{arch}')


def is_pytest_module_name(name: str) -> bool:
    return _runner_match(name, 'test_*.py') or _runner_match(name, '*_test.py')


def _under(parts: list, patterns: tuple) -> bool:
    # pytest's norecursedirs uses the same fnmatch.fnmatch case rule as
    # python_files. On Windows, Build matches build.
    return any(_runner_match(part, pattern) for part in parts for pattern in patterns)


def is_collected(path: str) -> bool:
    # Names pytest or unittest discover collects or loads by default; other
    # files under tests/ only count as test files. pytest skips its default
    # norecursedirs. A unittest-only name (test*.py, such as testExample.py,
    # that pytest does not collect) is loaded by unittest discover only when
    # every parent directory is a package. A diff does not show an unchanged
    # __init__.py, so a nested unittest-only module is not collected. A
    # root-level name still is. unittest discover does not read norecursedirs.
    parts = path.split('/')
    name = parts[-1]
    dirs = parts[:-1]
    if name == 'conftest.py' or is_pytest_module_name(name):
        # pytest skips a directory named __pycache__ before norecursedirs.
        # That name is not in the default norecursedirs list.
        if '__pycache__' in dirs:
            return False
        return not _under(dirs, DEFAULT_NORECURSEDIRS)
    if is_test_module_name(name):
        if dirs:
            return False
        return True
    return False


def unittest_moved_under_unimportable(old: str, new: str) -> bool:
    """A unittest-only module moved into a directory unittest cannot import.

    The old directory need not be a proven package. A dot dir, ``*.egg`` or
    ``{arch}`` cannot be entered, so the module leaves the run.
    """
    old_parts = old.split('/')
    new_parts = new.split('/')
    old_name = old_parts[-1]
    if not is_test_module_name(old_name) or is_pytest_module_name(old_name):
        return False
    if _under(old_parts[:-1], UNITTEST_UNIMPORTABLE_DIRS):
        return False
    return _under(new_parts[:-1], UNITTEST_UNIMPORTABLE_DIRS)
