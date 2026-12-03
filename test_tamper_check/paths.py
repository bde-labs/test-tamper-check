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
