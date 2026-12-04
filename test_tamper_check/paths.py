from fnmatch import fnmatchcase


def is_test_module_name(name: str) -> bool:
    # pytest's default python_files (test_*.py, *_test.py) and unittest
    # discover's default pattern (test*.py, such as test.py or testExample.py).
    return fnmatchcase(name, 'test*.py') or fnmatchcase(name, '*_test.py')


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
    return fnmatchcase(name, 'test_*.py') or fnmatchcase(name, '*_test.py')


def _under(parts: list, patterns: tuple) -> bool:
    return any(fnmatchcase(part, pattern) for part in parts for pattern in patterns)


def is_collected(path: str) -> bool:
    # Names pytest or unittest discover collects or loads by default; other
    # files under tests/ only count as test files. pytest skips its default
    # norecursedirs. A unittest-only name (test*.py, such as testExample.py,
    # that pytest does not collect) is loaded by unittest discover, which does
    # not read norecursedirs, so only directories that cannot be imported, such
    # as dot dirs, keep it out of the run; build/, dist/ or venv/ do not.
    parts = path.split('/')
    name = parts[-1]
    dirs = parts[:-1]
    if name == 'conftest.py' or is_pytest_module_name(name):
        return not _under(dirs, DEFAULT_NORECURSEDIRS)
    if is_test_module_name(name):
        return not _under(dirs, UNITTEST_UNIMPORTABLE_DIRS)
    return False
