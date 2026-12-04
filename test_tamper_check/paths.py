from fnmatch import fnmatchcase


def is_test(path: str) -> bool:
    parts = path.split('/')
    name = parts[-1]
    return ('tests' in parts[:-1] or name == 'conftest.py' or
            (name.startswith('test_') and name.endswith('.py')) or
            name.endswith('_test.py'))


def is_config(path: str) -> bool:
    # Every pytest config filename: rootdir/inifile search order, including the
    # pytest 9 TOML names (pytest.toml, .pytest.toml) and the hidden .pytest.ini.
    return path.split('/')[-1] in ('pytest.toml', '.pytest.toml', 'pytest.ini', '.pytest.ini',
                                   'pyproject.toml', 'setup.cfg', 'tox.ini')


# pytest's default norecursedirs. Recursive collection skips a directory whose
# basename matches one of these patterns, so a module below it is not run.
DEFAULT_NORECURSEDIRS = ('*.egg', '.*', '_darcs', 'build', 'CVS', 'dist', 'node_modules', 'venv', '{arch}')


def is_collected(path: str) -> bool:
    # Names pytest collects or loads by default, outside directories that
    # default recursive collection skips; other files under tests/ only count
    # as test files.
    parts = path.split('/')
    name = parts[-1]
    if any(fnmatchcase(part, pattern) for part in parts[:-1] for pattern in DEFAULT_NORECURSEDIRS):
        return False
    return (name == 'conftest.py' or (name.startswith('test_') and name.endswith('.py')) or
            name.endswith('_test.py'))
