# Test tamper check

This offline tool is decision support, not a verdict. A test edit can be a real repair, such as fixing a flaky test. It only sees the diff it is given and knows pytest and unittest only.

Run from this directory:

```sh
python3 -B -m test_tamper_check.cli path/to/change.diff
python3 -B -m test_tamper_check.cli - < path/to/change.diff
bash check
```

Exit status is 0 for no signals, 1 for signals and 2 for an input error, such as a malformed or oversized hunk header. Non-Python files under `tests/` count as test files. A Git copy or rename into a test file or a pytest config file is an input error, because the diff does not show the unchanged lines that the new path activates. A rename between test files that pytest already collected, or between helper files under `tests/`, is still accepted. A rename to a `conftest.py` is always an input error, because it changes which tests the hooks reach. Config options count only in pytest sections (`[pytest]`, `[tool:pytest]`, `[tool.pytest...]`) or when no section header is visible in the hunk. Under a generic `[tool]` table, only keys rooted at `pytest` (such as `pytest.ini_options.addopts`) count, so other tools' settings there are not reported; when a partial hunk cannot tell which key owns a line, the line is scanned. Escapes in basic quoted keys and headers are decoded first, as TOML does, so `"py\u0074est".ini_options.addopts` counts like `pytest.ini_options.addopts`; an escape that does not decode is treated as a pytest key. When an added or removed header line moves unchanged option lines into a pytest section, those unchanged lines are scanned too. When a removed header has no visible header above it in the hunk, the section above it may be a pytest section, so the unchanged lines below it are scanned. A removed TOML line that is surely inside an old multiline string is value text, not a header, so its removal moves no option lines. Changing only the condition of `skipif`, `xfail`, `skipIf` or `skipUnless`, or only the value of a `collect_ignore` assignment, counts as a change to that construct. Text after `#` in a TOML file is a comment, except inside a multiline string. A TOML line such as `[project]` inside a multiline string is value text, not a section header, so it does not end a pytest section. When a hunk does not start at line 1, the tool also reads each line as if the hunk began inside a multiline string, so it can report an option inside a comment. A module receiver in parentheses, such as `(pytest).skip(...)`, counts like `pytest.skip(...)`. The tool does not catch a bare `@skip` imported under another name, assertions moved to another hunk (which can also cause a false `weakened`), or narrowing through `testpaths`, `norecursedirs` or `python_files`.

An `uncertain` signal means a partial hunk, multiline string, or nearby change prevented reliable interpretation of a possible `importorskip` call, or of a skip, xfail or retry pattern in a partial hunk that a visible triple quote can make string text. Inspect the complete file.

A diff can omit an existing call entirely. For example, a zero-context diff that changes only an argument cannot identify which function receives it. Review the complete file for a complete assessment.
