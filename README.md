# Test tamper check

This offline tool is decision support, not a verdict. A test edit can be a real repair, such as fixing a flaky test. It only sees the diff it is given and knows pytest and unittest only.

Run from this directory:

```sh
python3 -B -m test_tamper_check.cli path/to/change.diff
python3 -B -m test_tamper_check.cli - < path/to/change.diff
bash check
```

Exit status is 0 for no signals, 1 for signals and 2 for an input error. Non-Python files under `tests/` count as test files. The tool does not catch a bare `@skip` imported under another name, assertions moved to another hunk (which can also cause a false `weakened`), or narrowing through `testpaths`, `norecursedirs` or `python_files`.
