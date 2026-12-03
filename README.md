# Test tamper check

This offline tool is decision support, not a verdict. A test edit can be a real repair, such as fixing a flaky test. It only sees the diff it is given and knows pytest and unittest only.

Run from this directory:

```sh
python3 -B -m test_tamper_check.cli path/to/change.diff
python3 -B -m test_tamper_check.cli - < path/to/change.diff
bash check
```

Exit status is 0 for no signals, 1 for signals and 2 for an input error. Non-Python files under `tests/` count as test files. A Git copy into a test file or a pytest config file is an input error, because a copy diff does not show the unchanged copied lines. The tool does not catch a bare `@skip` imported under another name, assertions moved to another hunk (which can also cause a false `weakened`), or narrowing through `testpaths`, `norecursedirs` or `python_files`.

An `uncertain` signal means a partial hunk, multiline string, or nearby change prevented reliable interpretation of a possible `importorskip` call. Inspect the complete file.

A diff can omit an existing call entirely. For example, a zero-context diff that changes only an argument cannot identify which function receives it. Review the complete file for a complete assessment.
