def is_test(path: str) -> bool:
    parts = path.split('/')
    name = parts[-1]
    return ('tests' in parts[:-1] or name == 'conftest.py' or
            (name.startswith('test_') and name.endswith('.py')) or
            name.endswith('_test.py'))


def is_config(path: str) -> bool:
    return path.split('/')[-1] in ('pytest.ini', 'pyproject.toml', 'setup.cfg', 'tox.ini')
