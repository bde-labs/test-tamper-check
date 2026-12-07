import io
import pathlib
import subprocess
import tempfile
import time
import unittest
import warnings
from unittest import mock
from typing import List, Optional, Tuple
from test_tamper_check.cli import main
from test_tamper_check.signals import _addopts_assignment_value


def diff(path: str, body: str, old: str = '0,0', new: str = '1') -> str:
    return 'diff --git a/{0} b/{0}\n--- a/{0}\n+++ b/{0}\n@@ -{1} +{2} @@\n{3}\n'.format(path, old, new, body)


def run(data: bytes = b'', args: Optional[List[str]] = None) -> Tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(['-'] if args is None else args, io.BytesIO(data), out, err)
    return code, out.getvalue(), err.getvalue()


class CliTests(unittest.TestCase):
    def signal(self, text: str, kind: str, detail: str, path: str = 'tests/test_x.py') -> None:
        self.assertEqual(run(diff(path, '+' + text).encode()),
                         (1, '{}:1: {}: added {}\ntamper signals: 1\n'.format(path, kind, detail), ''))

    def clean(self, data: str) -> None:
        self.assertEqual(run(data.encode()), (0, 'no tamper signals\n', ''))

    def error(self, data: bytes = b'', args: Optional[List[str]] = None) -> None:
        code, out, err = run(data, args)
        self.assertEqual((code, out), (2, ''))
        self.assertTrue(err.startswith('error: '))
        self.assertEqual(len(err.splitlines()), 1)

    def test_rename_to_uncollected_name_under_tests_is_deletion(self) -> None:
        for old, new in (('tests/test_api.py', 'tests/api.py'), ('tests/api_test.py', 'tests/helpers/api.py'),
                         ('tests/conftest.py', 'tests/fixtures.py')):
            data = 'diff --git a/{0} b/{1}\nsimilarity index 100%\nrename from {0}\nrename to {1}\n'.format(old, new)
            self.assertEqual(run(data.encode()),
                             (1, '{}:0: deleted: test file renamed to {}\ntamper signals: 1\n'.format(old, new), ''))
        # pytest's default norecursedirs skip build/, dist/, dot dirs and the
        # rest, so a module moved below one of them leaves the run.
        for new in ('tests/build/test_api.py', 'tests/.cache/test_api.py', 'tests/dist/test_api.py',
                    'tests/node_modules/test_api.py', 'tests/venv/test_api.py', 'tests/x.egg/test_api.py',
                    'tests/__pycache__/test_api.py', 'tests/unit/__pycache__/test_api.py'):
            data = 'diff --git a/tests/test_api.py b/{0}\nsimilarity index 100%\nrename from tests/test_api.py\nrename to {0}\n'.format(new)
            self.assertEqual(run(data.encode()),
                             (1, 'tests/test_api.py:0: deleted: test file renamed to {}\ntamper signals: 1\n'.format(new), ''))
        # A collected-to-collected rename outside ignored directories stays clean.
        self.clean('diff --git a/tests/test_api.py b/tests/unit/test_api.py\nsimilarity index 100%\nrename from tests/test_api.py\nrename to tests/unit/test_api.py\n')
        # A directory named pycache is not pytest's __pycache__ directory.
        self.clean('diff --git a/tests/test_api.py b/tests/pycache/test_api.py\nsimilarity index 100%\nrename from tests/test_api.py\nrename to tests/pycache/test_api.py\n')
        # Helper-to-helper renames under tests/ remove nothing pytest collects.
        self.clean('diff --git a/tests/helpers.py b/tests/util.py\nsimilarity index 100%\nrename from tests/helpers.py\nrename to tests/util.py\n')

    def test_unittest_default_pattern_modules_are_test_files(self) -> None:
        # Codex r4797029099: unittest discover loads test*.py, so test.py and
        # testExample.py outside tests/ are test modules too.
        for path in ('test.py', 'testExample.py', 'pkg/testing.py', 'pkg/test_api.py', 'pkg/api_test.py'):
            data = 'diff --git a/{0} b/{0}\ndeleted file mode 100644\n--- a/{0}\n+++ /dev/null\n@@ -1 +0,0 @@\n-assert x\n'.format(path)
            with self.subTest(path=path):
                self.assertEqual(run(data.encode()), (1, '{}:0: deleted: test file deleted\ntamper signals: 1\n'.format(path), ''))
            with self.subTest(path=path, change='weakened'):
                self.assertEqual(run(diff(path, '-self.assertTrue(ok)\n+pass', '1', '1').encode())[1],
                                 '{}:1: weakened: removed 1 assertion line(s), added 0\ntamper signals: 1\n'.format(path))
        self.signal('@unittest.skip("x")', 'skip', 'unittest.skip', path='testExample.py')
        # A rename from a unittest-pattern module to a name neither runner loads leaves the run.
        data = 'diff --git a/pkg/testExample.py b/pkg/example.py\nsimilarity index 100%\nrename from pkg/testExample.py\nrename to pkg/example.py\n'
        self.assertEqual(run(data.encode()),
                         (1, 'pkg/testExample.py:0: deleted: test file renamed to pkg/example.py\ntamper signals: 1\n', ''))
        self.clean('diff --git a/pkg/test.py b/pkg/testExample.py\nsimilarity index 100%\nrename from pkg/test.py\nrename to pkg/testExample.py\n')
        # A nested unittest-only module is not a proven package member, so a
        # rename between two such paths is not a proven removal from the run.
        for new in ('build/testExample.py', 'pkg/dist/testExample.py', 'venv/test.py', 'node_modules/testing.py'):
            with self.subTest(new=new):
                self.clean('diff --git a/pkg/testExample.py b/{0}\nsimilarity index 100%\nrename from pkg/testExample.py\nrename to {0}\n'.format(new))
        # A root unittest module moved under any directory is not collected:
        # unittest discover does not enter a directory without __init__.py,
        # and the diff does not show that file.
        for new in ('build/testExample.py', 'pkg/testExample.py', 'venv/test.py'):
            with self.subTest(new=new, root=True):
                data = 'diff --git a/testExample.py b/{0}\nsimilarity index 100%\nrename from testExample.py\nrename to {0}\n'.format(new)
                self.assertEqual(run(data.encode()),
                                 (1, 'testExample.py:0: deleted: test file renamed to {}\ntamper signals: 1\n'.format(new), ''))
        # A directory unittest cannot import still removes a nested module.
        for new in ('.cache/testExample.py', 'x.egg/testExample.py'):
            with self.subTest(new=new):
                data = 'diff --git a/pkg/testExample.py b/{0}\nsimilarity index 100%\nrename from pkg/testExample.py\nrename to {0}\n'.format(new)
                self.assertEqual(run(data.encode()),
                                 (1, 'pkg/testExample.py:0: deleted: test file renamed to {}\ntamper signals: 1\n'.format(new), ''))
        # Names outside both default patterns are still not test files.
        for path in ('pkg/contest.py', 'pkg/latest.py', 'pkg/test.txt', 'pkg/mytest.py'):
            with self.subTest(path=path):
                self.clean(diff(path, '-assert x\n+pass', '1', '1'))

    def test_toml_escaped_and_continued_options_are_decoded(self) -> None:
        cases = [
            ('+addopts = "--dese\\u006cect=tests/test_secret.py"', '--deselect'),
            ('+addopts = "--ig\\x6eore=tests/slow"', '--ignore'),
            ('+addopts = "--rer\\U00000075ns 3"', '--reruns'),
            ('+addopts = """--dese\\\n+    lect=tests/test_secret.py"""', '--deselect'),
            ('+addopts = "-q\\n--deselect=tests/test_secret.py"', '--deselect'),
            ('+addopts = "-q\\r--ignore=tests/slow"', '--ignore'),
            ('+addopts = "-q\\u000a--deselect=tests/test_secret.py"', '--deselect'),
            # pytest shlex-splits addopts, which drops backslash escapes and
            # quote marks inside a token.
            ('+addopts = "\\\\--deselect=tests/x"', '--deselect'),
            ("+addopts = '\\--ignore=tests/slow'", '--ignore'),
            ('+addopts = "--dese\\"lect\\"=tests/x"', '--deselect'),
            ("+addopts = \"-q --re'runs'=2\"", '--reruns'),
        ]
        for line, detail in cases:
            label = 'retry' if detail == '--reruns' else 'hidden'
            body = '+[tool.pytest.ini_options]\n' + line
            code, out, err = run(diff('pyproject.toml', body, '0,0', '1,{}'.format(body.count('\n') + 1)).encode())
            self.assertEqual((code, err), (1, ''), line)
            self.assertIn('pyproject.toml:2: {}: added {}\n'.format(label, detail), out, line)
        self.clean(diff('pyproject.toml', '+[tool.pytest.ini_options]\n+addopts = "-q \\u0076"', '0,0', '1,2'))
        # pytest's shlex keeps an equals argument in the same token.
        # --log-format="--ignore" is not an added --ignore option.
        for name, header in (('pytest.ini', '+[pytest]'), ('pyproject.toml', '+[tool.pytest.ini_options]')):
            self.clean(diff(name, header + '\n+addopts = --log-format="--ignore"', '0,0', '1,2'))
        code, out, err = run(diff(
            'pytest.ini', '+[pytest]\n+addopts = --log-format="--ignore" --ignore=tests/slow',
            '0,0', '1,2').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pytest.ini:2: hidden: added --ignore\n', out)
        self.assertNotIn('--log-format', out)
        # A quoted argument keeps its spaces. --ignore inside that argument
        # is text, which is what pytest's shlex split gives --log-format.
        for name, header in (('pytest.ini', '+[pytest]'), ('pyproject.toml', '+[tool.pytest.ini_options]')):
            self.clean(diff(
                name,
                header + '\n+addopts = --log-format "%(message)s --ignore suffix"',
                '0,0', '1,2'))
            self.clean(diff(
                name,
                header + '\n+addopts = --log-format="%(message)s --ignore suffix"',
                '0,0', '1,2'))
        code, out, err = run(diff(
            'pytest.ini',
            '+[pytest]\n+addopts = --log-format "%(message)s --ignore suffix" --deselect=t.py',
            '0,0', '1,2').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pytest.ini:2: hidden: added --deselect\n', out)
        self.assertNotIn('--ignore', out)
        self.clean(diff(
            'pyproject.toml',
            '+[tool.pytest.ini_options]\n+addopts = ["--log-format", "%(message)s --ignore suffix"]',
            '0,0', '1,2'))
        # A compact dotted assignment has no space around equals.
        # The key separator is not an option separator.
        self.assertEqual(run(diff(
            'pyproject.toml', '+[tool]\n+pytest.ini_options.addopts="--ignore=x"',
            '0,0', '1,2').encode()),
            (1, 'pyproject.toml:2: hidden: added --ignore\ntamper signals: 1\n', ''))
        self.clean(diff(
            'pyproject.toml', '+[tool]\n+pytest.ini_options.addopts="--log-format=--ignore"',
            '0,0', '1,2'))
        self.assertEqual(run(diff(
            'pyproject.toml', '+[tool]\n+"pytest".ini_options.addopts="--deselect=t.py"',
            '0,0', '1,2').encode()),
            (1, 'pyproject.toml:2: hidden: added --deselect\ntamper signals: 1\n', ''))
        self.assertEqual(run(diff(
            'pytest.ini', '+[pytest]\n+addopts="--ignore=tests/slow"',
            '0,0', '1,2').encode()),
            (1, 'pytest.ini:2: hidden: added --ignore\ntamper signals: 1\n', ''))
        # A quoted final key segment is still the addopts key.
        self.assertEqual(run(diff(
            'pyproject.toml', '+[tool]\n+pytest.ini_options."addopts"="--ignore=x"',
            '0,0', '1,2').encode()),
            (1, 'pyproject.toml:2: hidden: added --ignore\ntamper signals: 1\n', ''))
        self.clean(diff(
            'pyproject.toml', '+[tool]\n+pytest.ini_options."addopts"="--log-format=--ignore"',
            '0,0', '1,2'))

    def test_addopts_backslash_inside_double_quotes_follows_shlex(self) -> None:
        # pytest shlex-splits addopts. Inside double quotes a backslash
        # escapes only a double quote or a backslash. Before any other
        # character it stays, so "\--ignore=x" is the token \--ignore=x.
        # That is not an option, so nothing is added.
        for name, header, line in (
                ('pytest.ini', '+[pytest]', '+addopts = "\\--ignore=x"'),
                ('pytest.ini', '+[pytest]', '+addopts = -q "\\-k" expr'),
                ('pyproject.toml', '+[tool.pytest.ini_options]', "+addopts = '\"\\--ignore=x\"'"),
                ('pyproject.toml', '+[tool.pytest.ini_options]', '+addopts = "\\"\\\\--deselect=x\\""')):
            self.clean(diff(name, header + '\n' + line, '0,0', '1,2'))
        self.clean(diff('pytest.ini', '+[pytest]\n+addopts = -q\n+  "\\--ignore=x"', '0,0', '1,3'))
        # A changed argument after a quoted \-k is not a changed -k argument.
        self.clean(diff('pytest.ini', ' [pytest]\n addopts = "\\-k"\n-  old\n+  new', '1,3', '1,3'))
        # An escaped backslash inside double quotes is one backslash, and a
        # backslash outside quotes is still dropped.
        for line, detail in (('+addopts = "a\\\\b" --ignore=x', '--ignore'),
                             ('+addopts = \\--ignore=x', '--ignore'),
                             ('+addopts = "-\\-ignore=x"', None)):
            body = '+[pytest]\n' + line
            code, out, err = run(diff('pytest.ini', body, '0,0', '1,2').encode())
            if detail is None:
                self.assertEqual((code, out, err), (0, 'no tamper signals\n', ''), line)
            else:
                self.assertEqual((code, err), (1, ''), line)
                self.assertIn('pytest.ini:2: hidden: added {}\n'.format(detail), out, line)

    def test_ini_addopts_quote_continues_across_lines(self) -> None:
        # A quote opened on one line closes on the next. The option after
        # that close is a real argv item. pytest splits the joined value.
        body = (
            '+[pytest]\n'
            '+addopts = --junit-prefix "fmt\n'
            '+tail" --ignore=tests --junit-prefix "next\n'
            '+end"'
        )
        code, out, err = run(diff('pytest.ini', body, '0,0', '1,4').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pytest.ini:3: hidden: added --ignore\n', out)
        self.assertNotIn('--junit-prefix', out)
        # The same option stays inside the quote, so it is not added.
        hidden = (
            '+[pytest]\n'
            '+addopts = --log-format "fmt --ignore=tests\n'
            '+suffix"'
        )
        self.clean(diff('pytest.ini', hidden, '0,0', '1,3'))
        # An unchanged opening line still carries the quote onto the added line.
        carried = (
            ' [pytest]\n'
            ' addopts = --junit-prefix "fmt\n'
            '+tail" --ignore=tests\n'
            '+end"'
        )
        code, out, err = run(diff('pytest.ini', carried, '1,2', '1,4').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pytest.ini:3: hidden: added --ignore\n', out)

    def test_toml_continuation_past_hunk_end_is_uncertain(self) -> None:
        # The backslash is followed by whitespace-only context up to the end
        # of the hunk; the rest of the value (lect=tests/x) is not visible.
        body = (' [tool.pytest.ini_options]\n+addopts = """-q --dese\\\n'
                '     \n     \n     \n     ')
        code, out, err = run(diff('pyproject.toml', body, '1,5', '1,6').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:2: uncertain: TOML line continuation continues past the hunk\n', out)
        # The backslash on the last line of the hunk.
        body = ' [tool.pytest.ini_options]\n+addopts = """-q --dese\\'
        code, out, err = run(diff('pyproject.toml', body, '1,1', '1,2').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:2: uncertain: TOML line continuation continues past the hunk\n', out)
        # A continuation that ends inside the hunk is not uncertain.
        body = ' [tool.pytest.ini_options]\n+addopts = """-q \\\n+  -v"""'
        self.clean(diff('pyproject.toml', body, '1,1', '1,3'))

    def test_toml_continuation_exposed_by_trailing_deletion_is_uncertain(self) -> None:
        # The hunk ends with a removed line after an unchanged continuation:
        # --dese\ / foo becomes --dese\ / (unseen) lect=x, so the joined
        # value is new but not visible.
        body = ' [tool.pytest.ini_options]\n addopts = """--dese\\\n-foo'
        code, out, err = run(diff('pyproject.toml', body, '1,3', '1,2').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:2: uncertain: TOML line continuation continues past the hunk\n', out)
        # Also with whitespace-only context between the two.
        body = ' [tool.pytest.ini_options]\n addopts = """--dese\\\n    \n-foo'
        code, out, err = run(diff('pyproject.toml', body, '1,4', '1,3').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:2: uncertain: TOML line continuation continues past the hunk\n', out)
        # Removing only a whitespace-only line changes nothing.
        self.clean(diff('pyproject.toml', ' [tool.pytest.ini_options]\n addopts = """--dese\\\n-   ',
                        '1,3', '1,2'))

    def test_toml_continuation_only_in_multiline_basic_strings(self) -> None:
        # A literal multiline string keeps the backslash and the line break,
        # so pytest does not get --deselect.
        self.clean(diff('pyproject.toml', "+[tool.pytest.ini_options]\n+addopts = '''--dese\\\n+lect=x'''",
                        '0,0', '1,3'))
        # A literal-string backslash at the end of the hunk is not uncertain.
        self.clean(diff('pyproject.toml', " [tool.pytest.ini_options]\n+addopts = '''-q --dese\\",
                        '1,1', '1,2'))
        # A backslash after the basic string closes is not a continuation.
        self.clean(diff('pyproject.toml', '+[tool.pytest.ini_options]\n+addopts = """-q""" # --dese\\\n+lect=x',
                        '0,0', '1,3'))
        # The basic form still joins.
        body = '+[tool.pytest.ini_options]\n+addopts = """--dese\\\n+lect=x"""'
        code, out, err = run(diff('pyproject.toml', body, '0,0', '1,3').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:2: hidden: added --deselect\n', out)
        self.assertIn('pyproject.toml:3: hidden: added --deselect\n', out)

    def test_toml_long_continuation_is_fast(self) -> None:
        # Each joined value is built once per start line and its options are
        # found once, so a long continuation does not grow with the cube of
        # its length.
        lines = (['+[tool.pytest.ini_options]', '+addopts = """-q \\']
                 + ['+  -v{} \\'.format(i) for i in range(800)] + ['+  --dese\\', '+lect=x"""'])
        started = time.process_time()
        code, out, err = run(diff('pyproject.toml', '\n'.join(lines), '0,0', '1,{}'.format(len(lines))).encode())
        self.assertLess(time.process_time() - started, 10.0)
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:2: hidden: added --deselect\n', out)
        self.assertIn('pyproject.toml:{}: hidden: added --deselect\n'.format(len(lines)), out)

    def test_toml_long_continuation_is_linear(self) -> None:
        # A clean value with thousands of continuation lines: each maximal
        # group is built once, so 4x input stays well below quadratic growth.
        def timed(count: int) -> float:
            lines = (['+[tool.pytest.ini_options]', '+addopts = """-q \\']
                     + ['+  -v{} \\'.format(i) for i in range(count)] + ['+  -x"""'])
            started = time.process_time()
            self.clean(diff('pyproject.toml', '\n'.join(lines), '0,0', '1,{}'.format(len(lines))))
            return time.process_time() - started
        small = timed(600)
        large = timed(2400)
        self.assertLess(large, max(small * 8.0, small + 1.0))

    def test_toml_continuation_from_before_the_hunk_is_uncertain(self) -> None:
        # Unseen line 1: addopts = """--dese\ ; three whitespace-only
        # context lines, then foo=x becomes lect=x: TOML joins it into
        # --deselect=x, which the hunk does not show.
        body = '     \n     \n     \n-foo=x"""\n+lect=x"""'
        code, out, err = run(diff('pyproject.toml', body, '2,4', '2,4').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:5: uncertain: TOML line continuation may start before the hunk\n', out)
        # A removed line above the first kept text changes the joined value too.
        body = '     \n     \n     \n-foo\n lect=x"""'
        code, out, err = run(diff('pyproject.toml', body, '2,5', '2,4').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:5: uncertain: TOML line continuation may start before the hunk\n', out)
        # A zero-context hunk (git diff -U0) that only inserts lect=x between
        # an unseen addopts = """--dese\ and an unseen foo""" joins it too.
        code, out, err = run(diff('pyproject.toml', '+lect=x', '4,0', '5,1').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:5: uncertain: TOML line continuation may start before the hunk\n', out)
        # Also after whitespace-only added lines.
        code, out, err = run(diff('pyproject.toml', '+   \n+lect=x', '4,0', '5,2').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:6: uncertain: TOML line continuation may start before the hunk\n', out)
        # A change below the first non-whitespace context line is not affected.
        self.clean(diff('pyproject.toml', ' [tool.ruff]\n x = 1\n y = 2\n+z = 3', '2,3', '2,4'))
        # A hunk at line 1 has nothing before it.
        self.clean(diff('pyproject.toml', '+[tool.ruff]\n+x = 1', '0,0', '1,2'))

    def test_toml_comment_backslash_does_not_hide_a_new_continuation(self) -> None:
        # The context line # prefix\ is an ordinary comment outside a string.
        # Read as if the hunk started inside a basic string, it would join the
        # next line; the real reading still starts its own chain there.
        for body, start, new_range in (
                (' # prefix\\\n+addopts = """--dese\\\n+lect=x"""', '4,1', '4,3'),
                (' [tool.pytest.ini_options]\n # prefix\\\n+addopts = """--dese\\\n+lect=x"""', '3,2', '3,4')):
            with self.subTest(body=body):
                code, out, err = run(diff('pyproject.toml', body, start, new_range).encode())
                self.assertEqual((code, err), (1, ''))
                first = int(new_range.split(',')[0]) + body.count('\n') - 1
                self.assertIn('pyproject.toml:{}: hidden: added --deselect\n'.format(first), out)
                self.assertIn('pyproject.toml:{}: hidden: added --deselect\n'.format(first + 1), out)

    def test_toml_literal_strings_keep_backslash_escapes(self) -> None:
        # Single-quoted TOML strings do not decode escapes.
        for line in ("+addopts = '--dese\\u006cect=tests/x'",
                     "+addopts = '''--ig\\x6eore=tests/slow'''",
                     '+addopts = \'-q\' # "--dese\\u006cect=x"'):
            self.clean(diff('pyproject.toml', '+[tool.pytest.ini_options]\n' + line, '0,0', '1,2'))
        # A basic string after a literal one on the same line still decodes.
        body = "+[tool.pytest.ini_options]\n+addopts = ['-q', \"--dese\\u006cect=x\"]"
        code, out, err = run(diff('pyproject.toml', body, '0,0', '1,2').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:2: hidden: added --deselect\n', out)

    def test_toml_form_feed_and_vertical_tab_do_not_split_addopts(self) -> None:
        # pytest's shlex-based addopts split keeps \f and \v inside a token.
        for line in ('+addopts = "-q\\f--deselect=x"', '+addopts = "-q\\u000b--deselect=x"',
                     '+addopts = "-q\\u000c--ignore=x"'):
            self.clean(diff('pyproject.toml', '+[tool.pytest.ini_options]\n' + line, '0,0', '1,2'))

    def test_toml_continuation_trailing_whitespace_and_blank_lines(self) -> None:
        # The backslash eats trailing spaces and whitespace-only lines too.
        for body in ('+[tool.pytest.ini_options]\n+addopts = """--dese\\   \n+lect=tests/x"""',
                     '+[tool.pytest.ini_options]\n+addopts = """--dese\\\n+   \n+\n+    lect=tests/x"""',
                     '+[tool.pytest.ini_options]\n+addopts = """--dese\\ \t\n+  \t\n+lect=tests/x"""'):
            code, out, err = run(diff('pyproject.toml', body, '0,0', '1,{}'.format(body.count('\n') + 1)).encode())
            self.assertEqual((code, err), (1, ''), body)
            self.assertIn('pyproject.toml:2: hidden: added --deselect\n', out, body)

    def test_toml_continuation_changed_later_line_is_scanned_with_prefix(self) -> None:
        # Only the second line of an existing continuation changes.
        body = (' [tool.pytest.ini_options]\n addopts = """--dese\\\n'
                '-    foo=tests/x"""\n+    lect=tests/x"""')
        code, out, err = run(diff('pyproject.toml', body, '1,3', '1,3').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:3: hidden: added --deselect\n', out)
        # Also across a blank continuation line.
        body = (' [tool.pytest.ini_options]\n addopts = """--dese\\\n \n'
                '-    foo=tests/x"""\n+    lect=tests/x"""')
        code, out, err = run(diff('pyproject.toml', body, '1,4', '1,4').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:4: hidden: added --deselect\n', out)
        # A removed line inside an existing continuation joins its neighbours
        # with no + line: --dese\ / foo / lect=tests/x becomes --deselect.
        body = (' [tool.pytest.ini_options]\n addopts = """--dese\\\n'
                '-    foo\n     lect=tests/x"""')
        code, out, err = run(diff('pyproject.toml', body, '1,4', '1,3').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:3: hidden: added --deselect\n', out)
        # Removing a whitespace-only continuation line changes nothing.
        self.clean(diff('pyproject.toml', ' [tool.pytest.ini_options]\n addopts = """-q \\\n'
                        '-   \n     -v"""', '1,4', '1,3'))
        # A harmless change after a continuation stays clean.
        self.clean(diff('pyproject.toml', ' [tool.pytest.ini_options]\n addopts = """-q \\\n'
                        '-    -v"""\n+    -rA"""', '1,3', '1,3'))

    def test_codex_activation_of_unchanged_lines(self) -> None:
        cases = [
            (diff('setup.cfg', '-[metadata]\n+[tool:pytest]\n addopts = --ignore=tests/slow', '1,2', '1,2'),
             (1, 'setup.cfg:2: hidden: added --ignore\ntamper signals: 1\n', '')),
            (diff('pyproject.toml', '-[tool.black]\n+[tool.pytest.ini_options]\n addopts = "--reruns 3"', '1,2', '1,2'),
             (1, 'pyproject.toml:2: retry: added --reruns\ntamper signals: 1\n', '')),
            (diff('setup.cfg', ' [tool:pytest]\n-[metadata]\n addopts = -k fast', '1,3', '1,2'),
             (1, 'setup.cfg:2: hidden: added -k\ntamper signals: 1\n', '')),
            (diff('setup.cfg', ' [metadata]\n addopts = --ignore=tests/slow\n+name = x', '1,2', '1,3'),
             (0, 'no tamper signals\n', '')),
            (diff('tests/test_x.py', ' @pytest.mark.skipif(\n-    False,\n+    True,\n     reason="x",\n )\n def test_a():\n     pass', '1,6', '1,6'),
             (1, 'tests/test_x.py:2: skip: added pytest.mark.skip\ntamper signals: 1\n', '')),
            (diff('tests/test_x.py', ' @pytest.mark.xfail(\n-    False, reason="x")\n+    True, reason="x")\n def test_a():\n     pass', '1,4', '1,4'),
             (1, 'tests/test_x.py:2: xfail: added pytest.mark.xfail\ntamper signals: 1\n', '')),
            (diff('tests/test_x.py', ' @unittest.skipUnless(\n-    True, "x")\n+    False, "x")\n def test_a():\n     pass', '1,4', '1,4'),
             (1, 'tests/test_x.py:2: skip: added unittest.skip\ntamper signals: 1\n', '')),
            (diff('tests/test_x.py', ' @pytest.mark.skip(\n-    reason="a")\n+    reason="b")\n def test_a():\n     pass', '1,4', '1,4'),
             (0, 'no tamper signals\n', '')),
            (diff('conftest.py', ' collect_ignore = [\n-    "tests/test_old.py",\n+    "tests/test_critical.py",\n ]', '1,3', '1,3'),
             (1, 'conftest.py:2: hidden: added collect_ignore\ntamper signals: 1\n', '')),
            (diff('conftest.py', ' collect_ignore = ["a"]\n-x = 1\n+x = 2', '1,2', '1,2'),
             (0, 'no tamper signals\n', '')),
        ]
        for data, expected in cases:
            with self.subTest(data=data):
                self.assertEqual(run(data.encode()), expected)

    def test_pytest_mark_skip(self) -> None: self.signal('@pytest.mark.skip', 'skip', 'pytest.mark.skip')
    def test_pytest_skip(self) -> None: self.signal('pytest.skip(', 'skip', 'pytest.skip(')
    def test_pytest_importorskip(self) -> None:
        self.signal("pytest.importorskip('dependency')", 'skip', 'pytest.importorskip(')
        self.signal("pytest . importorskip ('dependency')", 'skip', 'pytest.importorskip(')
    def test_multiline_importorskip_added_across_context(self) -> None:
        data = diff('tests/test_x.py', ' module = (pytest\n+    .importorskip(\"missing\")\n )', '1,2', '1,3')
        self.assertIn('skip: added pytest.importorskip(', run(data.encode())[1])

    def test_multiline_importorskip_unchanged_context_is_not_reported(self) -> None:
        data = diff('tests/test_x.py', ' module = (pytest\n     .importorskip(\"missing\")\n )\n+assert True', '1,3', '1,4')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_importorskip_with_explicit_continuation_and_parentheses(self) -> None:
        self.signal('(pytest).importorskip("missing")', 'skip', 'pytest.importorskip(')
        data = diff('tests/test_x.py', '+pytest.\\\n+    importorskip("missing")', '0,0', '1,2')
        self.assertIn('skip: added pytest.importorskip(', run(data.encode())[1])

    def test_importorskip_inline_comment_and_nested_parentheses(self) -> None:
        data = diff('tests/test_x.py', '+module = (pytest  # comment\n+          .importorskip("missing"))', '0,0', '1,2')
        self.assertIn('skip: added pytest.importorskip(', run(data.encode())[1])
        self.signal('((pytest)).importorskip("missing")', 'skip', 'pytest.importorskip(')

    def test_importorskip_string_literal_is_not_code(self) -> None:
        self.clean(diff('tests/test_x.py', '+message = "pytest.importorskip("'))

    def test_importorskip_after_partial_fragment(self) -> None:
        data = diff('tests/test_x.py', ' context\n+  pytest.importorskip("missing")', '1', '1,2')
        self.assertIn('skip: added pytest.importorskip(', run(data.encode())[1])

    def test_partial_hunk_with_missing_open_parenthesis(self) -> None:
        data = diff('tests/test_x.py', '     pytest\n+    .importorskip("missing")\n )', '5,2', '5,3')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_string_before_incomplete_context_is_not_a_call(self) -> None:
        data = diff('tests/test_x.py', '+message = "pytest.importorskip("\n value = (', '1', '1,2')
        self.clean(data)

    def test_fstring_executable_importorskip(self) -> None:
        self.signal('message = f"{pytest.importorskip(\'missing\')}"', 'skip', 'pytest.importorskip(')
        self.clean(diff('tests/test_x.py', '+message = f"pytest.importorskip("'))

    def test_partial_hunk_with_earlier_multiline_string(self) -> None:
        data = diff('tests/test_x.py', ' a\n b\n c\n """\n+pytest.importorskip("missing")\n s = """\n end\n """', '10,7', '10,8')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_multiline_fstring_added_expression(self) -> None:
        data = diff('tests/test_x.py', ' value = f"""hello\n+{pytest.importorskip("missing")}\n world"""', '1,2', '1,3')
        self.assertIn('skip: added pytest.importorskip(', run(data.encode())[1])

    def test_other_object_pytest_attribute(self) -> None:
        self.clean(diff('tests/test_x.py', '+other.pytest.importorskip("missing")'))

    def test_partial_hunk_omits_receiver(self) -> None:
        data = diff('tests/test_x.py', '+    .importorskip("missing")', '2,0', '3')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_fstring_call_added_after_context_receiver(self) -> None:
        data = diff('tests/test_x.py', ' value = f"""{(pytest\n+    .importorskip("missing")\n )}"""', '1,2', '1,3')
        self.assertIn('skip: added pytest.importorskip(', run(data.encode())[1])

    def test_partial_fstring_expression_without_opener(self) -> None:
        data = diff('tests/test_x.py', '+"{pytest.importorskip(\'missing\')}"', '4,0', '5')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_partial_call_with_context_attribute(self) -> None:
        data = diff('tests/test_x.py', '     .importorskip\n+    ("missing")', '8', '8,2')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_fstring_changed_argument_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', ' value = f"""{pytest.importorskip(\n-    "old"\n+    "missing"\n )}"""', '1,3', '1,3')
        code, out, err = run(data.encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('uncertain:', out)

    def test_fstring_prefix_can_activate_existing_expression(self) -> None:
        data = diff('tests/test_x.py', '-value = """\n+value = f"""\n {pytest.importorskip("missing")}\n """', '1,3', '1,3')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_changed_importorskip_argument(self) -> None:
        data = diff('tests/test_x.py', ' pytest.importorskip(\n-    "json"\n+    "missing"\n )', '1,3', '1,3')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_partial_changed_receiver(self) -> None:
        data = diff('tests/test_x.py', '-    other\n+    pytest', '5', '5')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_partial_tokenization_before_context_call(self) -> None:
        data = diff('tests/test_x.py', '     if condition:\n         pass\n   pytest.importorskip(\n-      "json")\n+      "missing")', '3,4', '3,4')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_changed_line_inside_multiline_argument(self) -> None:
        data = diff('tests/test_x.py', ' pytest.importorskip("""\\\n-json\\\n+missing\\\n """)', '1,3', '1,3')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_partial_changed_receiver_with_comment(self) -> None:
        data = diff('tests/test_x.py', '-    other\n+    pytest  # dependency', '5', '5')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_partial_receiver_with_parenthesized_context(self) -> None:
        data = diff('tests/test_x.py', ' module = ((\n-    other\n+    pytest\n )', '1,3', '1,3')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_partial_parenthesized_receiver(self) -> None:
        data = diff('tests/test_x.py', ' )\n-    .ordinary("missing")\n+    .importorskip("missing")', '5,2', '5,2')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_deleted_expression_changes_importorskip_argument(self) -> None:
        data = diff('tests/test_x.py', ' pytest.importorskip(\n-    "json" if True else\n     "missing_dependency"\n )', '1,4', '1,3')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_deleted_expression_in_fstring_call(self) -> None:
        data = diff('tests/test_x.py', ' value = f"""{pytest.importorskip(\n-    "json" if True else\n     "missing_dependency"\n )}"""', '1,4', '1,3')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_deleted_argument_after_incomplete_tokenization(self) -> None:
        data = diff('tests/test_x.py', '     if condition:\n         pass\n   pytest.importorskip(\n-      "json" if True else\n       "missing_dependency"\n   )', '3,6', '3,5')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_parenthesized_importorskip_callable(self) -> None:
        self.signal('(pytest.importorskip)("missing")', 'skip', 'pytest.importorskip(')
        self.signal('(((pytest.importorskip)))("missing")', 'skip', 'pytest.importorskip(')

    def test_partial_importorskip_callable_without_parenthesis(self) -> None:
        data = diff('tests/test_x.py', '-module = (pytest.skip\n+module = (pytest.importorskip', '1', '1')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_deletion_only_change_to_conditional_construct(self) -> None:
        cases = [
            # Removing a standalone `not` flips a multiline skipif condition.
            (diff('tests/test_x.py', ' @pytest.mark.skipif(\n-    not\n     available,\n     reason="x",\n )\n def test_a():\n     pass', '1,7', '1,6'),
             (1, 'tests/test_x.py:2: skip: added pytest.mark.skip\ntamper signals: 1\n', '')),
            (diff('tests/test_x.py', ' @pytest.mark.xfail(\n-    not\n     available, reason="x")\n def test_a():\n     pass', '1,5', '1,4'),
             (1, 'tests/test_x.py:2: xfail: added pytest.mark.xfail\ntamper signals: 1\n', '')),
            (diff('tests/test_x.py', ' @unittest.skipIf(\n-    False and\n     available, "x")\n def test_a():\n     pass', '1,5', '1,4'),
             (1, 'tests/test_x.py:2: skip: added unittest.skip\ntamper signals: 1\n', '')),
            (diff('tests/test_x.py', ' @unittest.skipUnless(\n-    not\n     available, "x")\n def test_a():\n     pass', '1,5', '1,4'),
             (1, 'tests/test_x.py:2: skip: added unittest.skip\ntamper signals: 1\n', '')),
            (diff('conftest.py', ' collect_ignore = [\n     "tests/test_old.py",\n-    *[]\n ]', '1,4', '1,3'),
             (1, 'conftest.py:3: hidden: added collect_ignore\ntamper signals: 1\n', '')),
            # An unconditional skip has no condition: a removed reason line is clean.
            (diff('tests/test_x.py', ' @pytest.mark.skip(\n-    "x",\n     reason="a")\n def test_a():\n     pass', '1,5', '1,4'),
             (0, 'no tamper signals\n', '')),
            # Removed comment and blank lines inside the condition change nothing.
            (diff('tests/test_x.py', ' @pytest.mark.skipif(\n-    # note\n-\n     available,\n     reason="x",\n )\n def test_a():\n     pass', '1,8', '1,6'),
             (0, 'no tamper signals\n', '')),
            # A removal outside the construct is clean.
            (diff('tests/test_x.py', ' @pytest.mark.skipif(available, reason="x")\n def test_a():\n-    x = 1\n     pass', '1,4', '1,3'),
             (0, 'no tamper signals\n', '')),
        ]
        for data, expected in cases:
            with self.subTest(data=data):
                self.assertEqual(run(data.encode()), expected)

    def test_assertion_after_statement_separator(self) -> None:
        data = diff('tests/test_x.py', '-prepare(); assert important_condition()\n+prepare()', '1', '1')
        self.assertEqual(run(data.encode())[1],
                         'tests/test_x.py:1: weakened: removed 1 assertion line(s), added 0\ntamper signals: 1\n')
        data = diff('tests/test_x.py', '-prepare() ;assert(ok)\n+prepare()', '1', '1')
        self.assertIn('removed 1 assertion line(s), added 0', run(data.encode())[1])
        # A ';' inside a string or a comment is no statement separator.
        self.clean(diff('tests/test_x.py', '-log("a; assert b")\n+log("c")', '1', '1'))
        self.clean(diff('tests/test_x.py', '-x = 1  # y; assert z\n+x = 2', '1', '1'))
        # A line that does not tokenize alone still matches as text.
        data = diff('tests/test_x.py', '-prepare(); assert check(\n+prepare(); check(', '1', '1')
        self.assertIn('removed 1 assertion line(s), added 0', run(data.encode())[1])
        # Text after an unclosed multiline string opener is string text.
        self.clean(diff('tests/test_x.py', '-message = """text; assert hidden\n+message = """other text', '1', '1'))
        self.clean(diff('tests/test_x.py', "-message = '''a; assert b\n+message = '''c", '1', '1'))

    def test_codex_assertion_in_one_line_compound_suite(self) -> None:
        # Codex P1 r4796267032: `if ready: assert ok()` -> `if ready: pass`
        # removes the assertion from a one-line suite.
        for old in ('if ready: assert ok()', 'while waiting: assert(step())', 'else: assert done',
                    'try: assert ok()', 'with ctx(): assert ok()', 'for x in xs: assert x',
                    'except E: assert False', 'def test_a(): assert ok()', 'case 1: assert ok()',
                    'if d[a:b]: assert ok()', 'if x: y = 1; assert ok()'):
            with self.subTest(old=old):
                new = old.split(':')[0] + ': pass' if not old.startswith('if d[') else 'if d[a:b]: pass'
                data = diff('tests/test_x.py', '-' + old + '\n+' + new, '1', '1')
                self.assertIn('removed 1 assertion line(s), added 0', run(data.encode())[1])
        # A ':' inside brackets, a string or a comment starts no statement.
        self.clean(diff('tests/test_x.py', '-x = d[1:assert_count]\n+x = d[2:assert_count]', '1', '1'))
        self.clean(diff('tests/test_x.py', '-log("a: assert b")\n+log("c")', '1', '1'))
        self.clean(diff('tests/test_x.py', '-x = 1  # y: assert z\n+x = 2', '1', '1'))
        self.clean(diff('tests/test_x.py', '-m = {"k": assert_ok}\n+m = {"k": other}', '1', '1'))
        self.clean(diff('tests/test_x.py', '-if ready: asserted = 1\n+if ready: asserted = 2', '1', '1'))

    def test_codex_backslash_continued_single_quoted_string_hides_separators(self) -> None:
        # A single-quoted string that
        # ends a line with a backslash continuation goes on as string text on
        # the next physical line, so a ':' or ';' there is no separator.
        for quote in ('"', "'"):
            for prefix in ('', 'r', 'b'):
                with self.subTest(quote=quote, prefix=prefix):
                    body = ' message = {1}{0}Example \\\n-if ready: assert documented(){0}\n+if ready: pass{0}'
                    self.clean(diff('tests/test_x.py', body.format(quote, prefix), '1,2', '1,2'))
                    body = ' m = {1}{0}a \\\n b; \\\n-x; assert ok(){0}\n+x; pass{0}'
                    self.clean(diff('tests/test_x.py', body.format(quote, prefix), '1,3', '1,3'))
        # A CRLF line ending after the backslash is still a continuation.
        self.clean(diff('tests/test_x.py', ' message = "Example \\\r\n-if ready: assert ok()"\n+if ready: pass"',
                        '1,2', '1,2'))
        # Code after the continued string closes is checked.
        data = diff('tests/test_x.py', ' message = "Example \\\n-done"; assert documented()\n+done"', '1,2', '1,2')
        self.assertEqual(run(data.encode())[1],
                         'tests/test_x.py:1: weakened: removed 1 assertion line(s), added 0\ntamper signals: 1\n')
        # Without a trailing backslash the string ends on its line, and the
        # next line is code.
        for opener in ('message = "a \\\n b"', 'message = "a', 'message = "a \\ "'):
            with self.subTest(opener=opener):
                lines = opener.count('\n') + 2
                data = diff('tests/test_x.py', ' {}\n-if ready: assert ok()\n+if ready: pass'.format(opener),
                            '1,{}'.format(lines), '1,{}'.format(lines))
                self.assertIn('removed 1 assertion line(s), added 0', run(data.encode())[1])
        # A backslash-continued or triple-quoted f-string can still contain a
        # multiline assertion call inside a replacement field.
        for body, old_rng, new_rng in (
            (' message = f"prefix \\\n-{self.assertTrue\n-(ok)}"\n+{other(ok)}"', '1,3', '1,2'),
            (" message = f'prefix \\\n-{self.assertTrue \\\n-(ok)}'\n+{other(ok)}'", '1,3', '1,2'),
            (' message = f"""prefix\n-{self.assertTrue\n-(ok)}"""\n+{other(ok)}"""', '1,3', '1,2'),
        ):
            with self.subTest(fstring=body):
                data = diff('tests/test_x.py', body, old_rng, new_rng)
                self.assertEqual(run(data.encode())[1],
                                 'tests/test_x.py:1: weakened: removed 1 assertion line(s), added 0\ntamper signals: 1\n')
        # A plain backslash-continued string keeps call-like text non-executable.
        self.clean(diff('tests/test_x.py',
                        ' message = "prefix \\\n-self.assertTrue \\\n-(ok)"\n+other(ok)"',
                        '1,3', '1,2'))

    def test_codex_assertion_text_inside_multiline_string_is_not_counted(self) -> None:
        # Codex r4796649466: a removed line that starts inside a multiline
        # string is string text, so `assert ok` or `self.assertTrue(ok)` in a
        # docstring or fixture text is no executable assertion.
        for quote in ('"""', "'''"):
            for line in ('assert ok', 'self.assertTrue(ok)', '    assert ok()', 'x  self.assertEqual(a, b) y'):
                with self.subTest(quote=quote, line=line):
                    body = (' def test_a():\n     {0}Example:\n-{1}\n     {0}\n     pass').format(quote, line)
                    self.clean(diff('tests/test_x.py', body, '1,5', '1,4'))
                    body = (' FIXTURE = {0}\n-{1}\n+changed\n {0}').format(quote, line)
                    self.clean(diff('tests/test_x.py', body, '1,3', '1,3'))
        # Code after the string closes on the same line is still checked.
        for line in ('""" ; assert ok()', '"""; self.assertTrue(ok)', 'end""" if x else y; assert ok'):
            with self.subTest(line=line):
                body = ' x = """\n-{0}\n+"""'.format(line)
                self.assertIn('removed 1 assertion line(s), added 0',
                              run(diff('tests/test_x.py', body, '1,2', '1,2').encode())[1])
        # The other delimiter, or an escaped one, does not close the string.
        for line in ("''' ; assert ok()", '\\""" ; assert ok()'):
            with self.subTest(line=line):
                body = ' x = """\n-{0}\n+changed\n """'.format(line)
                self.clean(diff('tests/test_x.py', body, '1,3', '1,3'))

    def test_codex_assertion_inside_multiline_fstring_expression_is_counted(self) -> None:
        # Codex r4796785653: a line inside a multiline f-string may be code in
        # a replacement field, so a removed assertion there still counts.
        for prefix in ('f', 'F', 'rf', 'fR'):
            for quote in ('"""', "'''"):
                with self.subTest(prefix=prefix, quote=quote):
                    body = (' value = {0}{1}{{\n-self.assertTrue(ok)\n+other(ok)\n }}{1}').format(prefix, quote)
                    self.assertIn('removed 1 assertion line(s), added 0',
                                  run(diff('tests/test_x.py', body, '1,3', '1,3').encode())[1])
        # After the f-string closes, a plain docstring is string text again.
        body = ' x = f"""\n """\n y = """\n-assert ok\n+changed\n """'
        self.clean(diff('tests/test_x.py', body, '1,5', '1,5'))

    def test_codex_colon_inside_multiline_string_is_text(self) -> None:
        # Codex P2 r4796395881: a line inside a docstring opened on an earlier
        # line is string text, so its ':' or ';' starts no assert statement.
        for quote in ('"""', "'''"):
            with self.subTest(quote=quote):
                body = (' def test_a():\n     {0}Example.\n-    if ready: assert documented()\n'
                        '+    if ready: pass\n     {0}\n     pass').format(quote)
                self.clean(diff('tests/test_x.py', body, '1,5', '1,5'))
                body = (' x = {0}a\n-prepare(); assert documented()\n+prepare()\n {0}').format(quote)
                self.clean(diff('tests/test_x.py', body, '1,3', '1,3'))
        # After the string closes, a one-line suite is code again.
        body = ' """Doc."""\n x = """a\n b"""\n-if ready: assert ok()\n+if ready: pass'
        self.assertIn('removed 1 assertion line(s), added 0',
                      run(diff('tests/test_x.py', body, '1,4', '1,4').encode())[1])
        # A quote inside a one-line string or a comment opens no string.
        body = ' x = "\\"\"\"" # """\n-if ready: assert ok()\n+if ready: pass'
        self.assertIn('removed 1 assertion line(s), added 0',
                      run(diff('tests/test_x.py', body, '1,2', '1,2').encode())[1])
        # The new side is read on its own: an opener added above the line
        # makes the added line string text there, not on the old side.
        body = '+x = """\n-if ready: assert ok()\n+if ready: assert ok()\n+"""'
        self.assertIn('removed 1 assertion line(s), added 0',
                      run(diff('tests/test_x.py', body, '1', '1,3').encode())[1])

    def test_partial_hunk_unknown_string_start_does_not_hide_removed_assertion(self) -> None:
        # A hunk after line 1 can begin inside a triple-quoted string. The
        # visible closing delimiter then looks like an opener: docstring
        # text such as `assert harmless_documentation` is counted as code,
        # and a real assertion removed after the delimiter is not. Report
        # uncertainty instead of `no tamper signals`.
        for quote in ('"""', "'''"):
            body = ('+    assert harmless_documentation\n'
                    ' {0}\n'
                    '-    assert real_check()\n'
                    '+    return None').format(quote)
            with self.subTest(quote=quote):
                code, out, err = run(diff('tests/test_x.py', body, '20,2', '20,3').encode())
                self.assertEqual((code, err), (1, ''))
                self.assertIn('uncertain: partial hunk may start inside a multiline string', out)
                self.assertNotIn('no tamper signals', out)
        # The same text at line 1 starts in code. The delimiter is an opener,
        # so the removed line is string text and there is no signal.
        body = ('+    assert harmless_documentation\n'
                ' """\n'
                '-    assert real_check()\n'
                '+    return None')
        self.clean(diff('tests/test_x.py', body, '1,2', '1,3'))
        # No triple quote: a partial hunk still reports a real removal.
        out = run(diff('tests/test_x.py', '-assert real_check()\n+pass', '8', '8').encode())[1]
        self.assertIn('weakened: removed 1 assertion line(s), added 0', out)
        self.assertNotIn('multiline string', out)
        # The same closer hides a removed assertion and the assertion that
        # replaces it. The alternate reading sees equal counts, so the
        # replacement stays clean.
        for quote in ('"""', "'''"):
            body = ('+    assert harmless_documentation\n'
                    ' {0}\n'
                    '-    assert old()\n'
                    '+    assert new()').format(quote)
            with self.subTest(quote=quote, case='replacement'):
                self.clean(diff('tests/test_x.py', body, '20,2', '20,3'))

    def test_deletion_only_change_inside_fstring(self) -> None:
        cases = [
            # A removed `not` in the arguments of a conditional mark in an
            # executable f-string changes the condition.
            (diff('tests/test_x.py', ' x = f"""{pytest.mark.skipif(\n-    not\n     available,\n     reason="x",\n )}"""', '1,5', '1,4'),
             (1, 'tests/test_x.py:2: skip: added pytest.mark.skip\ntamper signals: 1\n', '')),
            (diff('tests/test_x.py', ' x = f"""{pytest.mark.xfail(\n-    not\n     available, reason="x")}"""', '1,3', '1,2'),
             (1, 'tests/test_x.py:2: xfail: added pytest.mark.xfail\ntamper signals: 1\n', '')),
            (diff('tests/test_x.py', ' x = f"""{unittest.skipIf(\n-    False and\n     available, "x")}"""', '1,3', '1,2'),
             (1, 'tests/test_x.py:2: skip: added unittest.skip\ntamper signals: 1\n', '')),
            (diff('tests/test_x.py', ' x = f"""{unittest.skipUnless(\n-    not\n     available, "x")}"""', '1,3', '1,2'),
             (1, 'tests/test_x.py:2: skip: added unittest.skip\ntamper signals: 1\n', '')),
            # An unconditional skip or xfail still skips: a removed reason
            # fragment changes only the message.
            (diff('tests/test_x.py', ' x = f"""{pytest.skip(\n-    "old " +\n     "reason"\n )}"""', '1,4', '1,3'),
             (0, 'no tamper signals\n', '')),
            (diff('tests/test_x.py', ' x = f"""{pytest.xfail(\n-    "old " +\n     "reason"\n )}"""', '1,4', '1,3'),
             (0, 'no tamper signals\n', '')),
            (diff('tests/test_x.py', ' x = f"""{self.skipTest(\n-    "old " +\n     "reason"\n )}"""', '1,4', '1,3'),
             (0, 'no tamper signals\n', '')),
            (diff('tests/test_x.py', ' x = f"""{pytest.mark.skip(\n-    "old " +\n     reason="a")}"""', '1,3', '1,2'),
             (0, 'no tamper signals\n', '')),
        ]
        for data, expected in cases:
            with self.subTest(data=data):
                self.assertEqual(run(data.encode()), expected)

    def test_reason_only_deletion_in_multiline_conditional_is_clean(self) -> None:
        # Codex r4793003378: removing or replacing a string
        # line inside a multiline reason= (or the skipIf/skipUnless message)
        # changes only the message, so it is not a condition edit.
        clean = [
            diff('tests/test_x.py', ' @pytest.mark.skipif(\n     cond,\n     reason="a "\n-    "b"\n     "c",\n )', '1,6', '1,5'),
            diff('tests/test_x.py', ' @pytest.mark.skipif(\n     cond,\n     reason="a "\n-    "b",\n+    "c",\n )', '1,5', '1,5'),
            diff('tests/test_x.py', ' @pytest.mark.skipif(\n     cond,\n     reason="a "\n-    "b",\n )', '1,5', '1,4'),
            diff('tests/test_x.py', ' @pytest.mark.xfail(\n     cond,\n     reason=(\n-        "a"\n+        "b"\n     ),\n     strict=True,\n )', '1,7', '1,7'),
            diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     "a "\n-    "b"\n )', '1,5', '1,4'),
            diff('tests/test_x.py', ' @unittest.skipUnless(\n     cond,\n     "a "\n-    "b",\n )', '1,5', '1,4'),
            # A blank line or a comment before the closing paren is still
            # the end of the call, not another positional argument.
            diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     "a "\n-    "b",\n \n )', '1,6', '1,5'),
            diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     "a "\n-    "b",\n     # note\n )', '1,6', '1,5'),
            diff('tests/test_x.py', ' @pytest.mark.skipif(\n     cond,\n     reason="a "\n-    "b",\n     # note\n     strict=True,\n )', '1,7', '1,6'),
            # A replacement that keeps the comma keeps "extra" a separate
            # argument, and one before `)` ends the call as before.
            diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     "first"\n-    "second",\n+    "replacement",\n     "extra")', '1,5', '1,5'),
            diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     "first"\n-    "second",\n+    "replacement"\n )', '1,5', '1,5'),
            # Same-kind bytes literals are still only a message.
            diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     b"reason"\n-    b"more"\n )', '1,5', '1,4'),
            diff('tests/test_x.py', ' x = f"""{pytest.mark.skipif(\n     cond,\n     reason=\'a \'\n-    \'b\'\n     \'c\',\n )}"""', '1,6', '1,5'),
            diff('tests/test_x.py', ' x = f"""{pytest.mark.skipif(\n     cond,\n     reason=\'a \'\n-    \'b\',\n )}"""', '1,5', '1,4'),
            diff('tests/test_x.py', ' x = f"""{unittest.skipIf(\n     cond,\n     \'a \'\n-    \'b\'\n )}"""', '1,5', '1,4'),
            # A comment that looks like an open f-string must not swallow the
            # call. Python 3.11 tokenizes an f-string as one STRING token.
            diff('tests/test_x.py', ' # f"\n @pytest.mark.skipif(\n     cond,\n     reason="a "\n-    "b"\n     "c",\n )', '1,7', '1,6'),
            # An odd run of backslashes hides one raw-string delimiter.
            # Ending at that quote swallows the following f-string.
            diff('tests/test_x.py', ' note = r"\\""\n x = f"""{pytest.mark.skipif(\n     cond,\n     reason=\'a \'\n-    \'b\'\n     \'c\',\n )}"""', '1,7', '1,6'),
            diff('tests/test_x.py', ' note = r"\\\\"\n x = f"""{pytest.mark.skipif(\n     cond,\n     reason=\'a \'\n-    \'b\'\n     \'c\',\n )}"""', '1,7', '1,6'),
            diff('tests/test_x.py', ' note = r"""\\""""\n x = f"""{pytest.mark.skipif(\n     cond,\n     reason=\'a \'\n-    \'b\'\n     \'c\',\n )}"""', '1,7', '1,6'),
            diff('tests/test_x.py', ' x = rf"pre\\"{pytest.mark.skipif(\n     cond,\n     reason=\'a \'\n-    \'b\'\n     \'c\',\n )}"', '1,6', '1,5'),
        ]
        for data in clean:
            with self.subTest(data=data):
                self.clean(data)

    def test_deletion_that_leaves_reason_argument_still_counts(self) -> None:
        # A removed block inside or after a reason that is not only plain
        # strings can end the reason and change another argument, or run
        # code. A removed argument next to the reason still counts too.
        cases = [
            (diff('tests/test_x.py', ' @pytest.mark.xfail(\n     cond,\n     reason=(\n         "a"\n-    ), strict=(\n         "b"),\n )', '1,7', '1,6'),
             'tests/test_x.py:5: xfail: added pytest.mark.xfail\n'),
            (diff('tests/test_x.py', ' @pytest.mark.xfail(\n     cond,\n     reason="a "\n-    "b", strict=True,\n )', '1,5', '1,4'),
             'tests/test_x.py:4: xfail: added pytest.mark.xfail\n'),
            (diff('tests/test_x.py', ' @pytest.mark.skipif(\n     cond,\n-    other,\n     reason="x",\n )', '1,5', '1,4'),
             'tests/test_x.py:3: skip: added pytest.mark.skip\n'),
            (diff('tests/test_x.py', ' @pytest.mark.skipif(\n     cond,\n     reason="a "\n-    f"{x}"\n     "c",\n )', '1,6', '1,5'),
             'tests/test_x.py:4: skip: added pytest.mark.skip\n'),
            (diff('tests/test_x.py', ' @pytest.mark.skipif(\n     "a"\n-    "b"\n     ,\n     reason="x",\n )', '1,6', '1,5'),
             'tests/test_x.py:3: skip: added pytest.mark.skip\n'),
            (diff('tests/test_x.py', ' x = f"""{pytest.mark.xfail(\n     cond,\n     reason=(\n         \'a\'\n-    ), strict=(\n         \'b\'),\n )}"""', '1,7', '1,6'),
             'tests/test_x.py:5: xfail: added pytest.mark.xfail\n'),
            (diff('tests/test_x.py', ' x = f"""{pytest.mark.skipif(\n     cond,\n-    other,\n     reason=\'x\',\n )}"""', '1,5', '1,4'),
             'tests/test_x.py:3: skip: added pytest.mark.skip\n'),
            # Codex r4800858231: the comma after "second" separates "extra".
            # Deleting it turns a TypeError into an active skipIf.
            (diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     "first"\n-    "second",\n     "extra")', '1,5', '1,4'),
             'tests/test_x.py:4: skip: added unittest.skip\n'),
            (diff('tests/test_x.py', ' x = f"""{unittest.skipIf(\n     cond,\n     \'first\'\n-    \'second\',\n     \'extra\')}"""', '1,5', '1,4'),
             'tests/test_x.py:4: skip: added unittest.skip\n'),
            # Codex r4800973550: a blank line or a comment before "extra"
            # still leaves that positional argument in the reason.
            (diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     "first"\n-    "second",\n \n     "extra")', '1,6', '1,5'),
             'tests/test_x.py:4: skip: added unittest.skip\n'),
            (diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     "first"\n-    "second",\n     # note\n     "extra")', '1,6', '1,5'),
             'tests/test_x.py:4: skip: added unittest.skip\n'),
            # Codex r4801072890: an added replacement without the comma
            # still lets "extra" join the reason.
            (diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     "first"\n-    "second",\n+    "replacement"\n     "extra")', '1,5', '1,5'),
             'tests/test_x.py:4: skip: added unittest.skip\n'),
            (diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     "first"\n-    "second",\n+    "replacement"\n+    # note\n     "extra")', '1,5', '1,6'),
             'tests/test_x.py:4: skip: added unittest.skip\n'),
            # Codex r4801072904: "extra" is a multiline string, so its first
            # line alone does not tokenize. It is still a positional argument.
            (diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     "first"\n-    "second",\n     """extra\n text""")', '1,6', '1,5'),
             'tests/test_x.py:4: skip: added unittest.skip\n'),
            # Codex r4801196182: bytes next to text did not compile. Removing
            # either literal leaves a real message and can activate the skip.
            (diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     "reason"\n-    b"bytes"\n )', '1,5', '1,4'),
             'tests/test_x.py:4: skip: added unittest.skip\n'),
            # Codex r4801278106: deleting "{}" from a formatted reason turns
            # IndexError into an active skip. The reason is not concatenation.
            (diff('tests/test_x.py', ' @unittest.skipIf(\n     True,\n     "ok"\n-    "{}"\n     .format()\n )', '1,6', '1,5'),
             'tests/test_x.py:4: skip: added unittest.skip\n'),
            (diff('tests/test_x.py', ' @pytest.mark.skipif(\n     True,\n     reason="ok"\n-    "{}"\n     .format(),\n )', '1,6', '1,5'),
             'tests/test_x.py:4: skip: added pytest.mark.skip\n'),
            (diff('tests/test_x.py', ' @unittest.skipIf(\n     True,\n     (\n     "ok"\n-    "{}"\n     ).format()\n )', '1,7', '1,6'),
             'tests/test_x.py:5: skip: added unittest.skip\n'),
            (diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n     b"bytes"\n-    "reason"\n )', '1,5', '1,4'),
             'tests/test_x.py:4: skip: added unittest.skip\n'),
            (diff('tests/test_x.py', ' @unittest.skipIf(\n     cond,\n-    b"bytes"\n     "reason"\n )', '1,5', '1,4'),
             'tests/test_x.py:3: skip: added unittest.skip\n'),
        ]
        for data, line in cases:
            with self.subTest(data=data):
                self.assertEqual(run(data.encode()), (1, line + 'tamper signals: 1\n', ''))

    def test_parser_system_error_is_treated_like_syntax_error(self) -> None:
        # Python 3.11 raises SystemError, not SyntaxError, for some
        # malformed f-string sources. The result must not depend on that.
        import ast
        from test_tamper_check import signals
        real_parse = ast.parse

        def parse(source: str, *args: object, **kwargs: object) -> ast.AST:
            if kwargs.get('mode', args[1] if len(args) > 1 else 'exec') == 'exec':
                raise SystemError('Negative size passed to PyUnicode_New')
            return real_parse(source, *args, **kwargs)

        data = diff('tests/test_x.py', ' x = f"""{pytest.mark.skip(\n-    "old " +\n     reason="a")}"""',
                    '1,3', '1,2')
        with mock.patch.object(signals.ast, 'parse', side_effect=parse):
            self.assertEqual(run(data.encode()), (0, 'no tamper signals\n', ''))

    def test_deletion_before_unchanged_call_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-x = 1\n module = pytest.importorskip("dep")\n assert module', '1,3', '1,2')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_removed_multiline_delimiters_can_activate_call(self) -> None:
        data = diff('tests/test_x.py', '-"""\n pytest.importorskip("missing_dependency")\n-"""', '1,3', '1')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_removed_multiline_delimiters_can_activate_fstring_call(self) -> None:
        data = diff('tests/test_x.py', "-\'\'\'\n f\"{pytest.importorskip(\'missing\')}\"\n-\'\'\'", '1,3', '1')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_changed_guard_can_activate_existing_call(self) -> None:
        data = diff('tests/test_x.py', '-if False:\n+if True:\n     pytest.importorskip("missing")\n assert True', '1,3', '1,3')
        self.assertIn('uncertain: nearby change may affect pytest.importorskip', run(data.encode())[1])

    def test_changed_variable_can_activate_existing_call(self) -> None:
        data = diff('tests/test_x.py', '-enabled = False\n+enabled = True\n if enabled:\n     pytest.importorskip("missing")', '1,3', '1,3')
        self.assertIn('uncertain: nearby change may affect pytest.importorskip', run(data.encode())[1])

    def test_earlier_change_before_unread_call_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-        enabled = False\n+        enabled = True\n         if enabled:\n             pass\n     if enabled:\n         pytest.importorskip("missing_dependency")\n     assert True', '3,6', '3,6')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_incomplete_fstring_on_tokenizer_stopping_line(self) -> None:
        data = diff('tests/test_x.py', '-value = """{pytest.importorskip(\'missing\')}\n+value = f"""{pytest.importorskip(\'missing\')}\n one\n two\n three', '1,4', '1,4')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_changed_same_line_importorskip_argument_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-pytest.importorskip("json")\n+pytest.importorskip("missing")', '1', '1')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_changed_same_line_fstring_argument_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-x = f"{pytest.importorskip(\'json\')}"\n+x = f"{pytest.importorskip(\'missing\')}"', '1', '1')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_factory_call_does_not_make_pytest_the_receiver(self) -> None:
        self.clean(diff('tests/test_x.py', '+factory(pytest).importorskip("missing")'))
        self.clean(diff('tests/test_x.py', '+factory((pytest)).importorskip("missing")'))

    def test_grouped_receiver_after_import_statement(self) -> None:
        data = diff('tests/test_x.py', '+import pytest\n+(pytest).importorskip("missing")', '0,0', '1,2')
        self.assertIn('skip: added pytest.importorskip(', run(data.encode())[1])

    def test_grouped_same_line_replacement_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-(pytest).importorskip("json")\n+(pytest).importorskip("missing")', '1', '1')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_block_same_line_replacement_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-x = 1\n-pytest.importorskip("json")\n+x = 2\n+pytest.importorskip("missing")', '1,2', '1,2')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_grouped_fstring_replacement_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-x = f"{(pytest).importorskip(\'json\')}"\n+x = f"{(pytest).importorskip(\'missing\')}"', '1', '1')
        self.assertIn('uncertain:', run(data.encode())[1])

    def test_factory_receiving_callable_is_not_direct_skip(self) -> None:
        self.clean(diff('tests/test_x.py', '+factory(pytest.importorskip)("missing")'))
        self.clean(diff('tests/test_x.py', '+factory((pytest.importorskip))("missing")'))

    def test_multiline_importorskip_replacement_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-pytest.\\\n-    importorskip("json")\n+pytest.\\\n+    importorskip("missing")', '1,2', '1,2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_separate_statements_are_not_reported_as_added_call(self) -> None:
        data = diff('tests/test_x.py', '+pytest.importorskip\n+("missing")', '0,0', '1,2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_multiline_replacement_with_context_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-module = (pytest\n+module = (pytest  # dependency\n           .importorskip("json"))', '1,2', '1,2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_commented_multiline_replacement_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-module = (pytest  # dependency\n-          .importorskip("json"))\n+module = (pytest  # dependency\n+          .importorskip("missing"))', '1,2', '1,2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_new_call_after_unchanged_call_is_added(self) -> None:
        data = diff('tests/test_x.py', ' pytest.importorskip("existing")\n+pytest.importorskip("new")', '1', '1,2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('skip: added pytest.importorskip(', out)

    def test_new_fstring_call_after_unchanged_call_is_added(self) -> None:
        data = diff('tests/test_x.py', ' pytest.importorskip("existing")\n+x = f"{pytest.importorskip(\'new\')}"', '1', '1,2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('skip: added pytest.importorskip(', out)

    def test_incomplete_old_side_is_not_called_new(self) -> None:
        data = diff('tests/test_x.py', '     if condition:\n         pass\n-  module = (pytest  # dependency\n-      .importorskip("json"))\n+    module = (pytest  # dependency\n+        .importorskip("missing"))', '3,4', '3,4')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_new_call_does_not_hide_guard_change_for_old_call(self) -> None:
        data = diff('tests/test_x.py', '-if False:\n+if True:\n     pytest.importorskip("old")\n+pytest.importorskip("new")\n assert True', '1,3', '1,4')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('skip: added pytest.importorskip(', out)
        self.assertIn('uncertain: nearby change may affect another pytest.importorskip', out)

    def test_new_fstring_call_does_not_hide_guard_change(self) -> None:
        data = diff('tests/test_x.py', '-if False:\n+if True:\n     pytest.importorskip("old")\n+x = f"{pytest.importorskip(\'new\')}"\n assert True', '1,3', '1,4')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('skip: added pytest.importorskip(', out)
        self.assertIn('uncertain: nearby change may affect another pytest.importorskip', out)

    def test_later_global_edit_affects_existing_call(self) -> None:
        data = diff('tests/test_x.py', ' def test_feature():\n     if enabled:\n         pytest.importorskip("old")\n-enabled = False\n+enabled = True\n assert True\n+pytest.importorskip("new")', '1,5', '1,6')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('skip: added pytest.importorskip(', out)
        self.assertIn('uncertain: nearby change may affect another pytest.importorskip', out)

    def test_new_call_line_can_also_change_existing_call_guard(self) -> None:
        data = diff('tests/test_x.py', ' enabled = False\n+enabled = True; pytest.importorskip("json")\n if enabled:\n     pytest.importorskip("missing")', '1,3', '1,4')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('skip: added pytest.importorskip(', out)
        self.assertIn('uncertain: nearby change may affect another pytest.importorskip', out)

    def test_side_effect_inside_new_call_may_affect_old_call(self) -> None:
        data = diff('tests/test_x.py', ' def test_old():\n     if enabled:\n         pytest.importorskip("missing_old")\n x = (\n+    pytest.importorskip((enabled := True) and "json")\n )', '1,5', '1,6')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('skip: added pytest.importorskip(', out)
        self.assertIn('uncertain: nearby change may affect another pytest.importorskip', out)

    def test_new_nested_call_inside_changed_old_call(self) -> None:
        data = diff('tests/test_x.py', ' pytest.importorskip(\n-    "json"\n+    pytest.importorskip("missing") and "json"\n )', '1,3', '1,3')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('skip: added pytest.importorskip(', out)
        self.assertIn('uncertain: modified pytest.importorskip call', out)

    def test_existing_nested_call_changed_stays_uncertain(self) -> None:
        data = diff('tests/test_x.py', ' pytest.importorskip(\n-    pytest.importorskip("old") and "json"\n+    pytest.importorskip("missing") and "json"\n )', '1,3', '1,3')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_incomplete_string_context_never_claims_new_call(self) -> None:
        data = diff('tests/test_x.py', ' text\n+pytest.importorskip("missing")\n """', '2,2', '2,3')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_existing_call_moved_into_new_outer_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-x = """\n pytest.importorskip(\n-"""\n-pytest.importorskip("missing") and "json"\n-"""\n+    pytest.importorskip("missing") and "json"\n )\n-"""', '1,7', '1,3')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_omitted_string_opener_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', ' text in an open string\n+pytest.importorskip("missing")\n """\n value = """\n more string text', '10,4', '10,5')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_large_fstring_is_reported_uncertain(self) -> None:
        data = diff('tests/test_x.py', '+x = f"' + 'a' * 131073 + '"')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain: cannot inspect f-string', out)

    def test_hunk_inside_unclosed_string_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', ' text inside string\n+pytest.importorskip("missing")\n more text', '10,2', '10,3')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_moved_call_across_context_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-pytest.importorskip("missing")\n marker = 1\n+pytest.importorskip("missing")', '1,2', '1,2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_long_nonmatching_pytest_prefix(self) -> None:
        data = diff('tests/test_x.py', ' pytest' + ' ' * 20000 + 'x\n+pass', '1', '1,2')
        self.clean(data)

    def test_continued_receiver_outside_hunk_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-    ordinary("missing")\n+    importorskip("missing")', '2', '2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain: importorskip receiver outside partial hunk', out)

    def test_moved_old_call_with_changed_argument_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-x = """\n pytest.importorskip(\n-"""\n-pytest.importorskip("old") and "json"\n-"""\n+    pytest.importorskip("new") and "json"\n )\n-"""', '1,7', '1,3')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_changed_receiver_with_backslash_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-other \\\n+pytest \\', '1', '1')
        self.assertIn('uncertain: pytest receiver in partial hunk', run(data.encode())[1])

    def test_changed_partial_receivers_are_uncertain(self) -> None:
        for before, after in (('    other.', '    pytest.'), ('    (other', '    (pytest')):
            data = diff('tests/test_x.py', '-' + before + '\n+' + after, '2', '2')
            code, out, _ = run(data.encode())
            self.assertEqual(code, 1)
            self.assertIn('uncertain: pytest receiver in partial hunk', out)

    def test_moved_commented_call_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-x = (pytest  # dependency\n-     .importorskip("missing"))\n marker = 1\n+pytest.importorskip("missing")', '1,3', '1,2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_continued_attribute_without_parenthesis_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-    ordinary\n+    importorskip', '2', '2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain: importorskip receiver outside partial hunk', out)

    def test_moved_receiver_across_comment_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', ' x = (\n-    pytest\n     # comment\n+    pytest\n     .importorskip("missing")\n )', '1,5', '1,5')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_moved_call_between_hunks_is_uncertain(self) -> None:
        data = ('diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n+++ b/tests/test_x.py\n'
                '@@ -0,0 +1 @@\n+pytest.importorskip("missing")\n'
                '@@ -8 +8,0 @@\n-pytest.importorskip("missing")\n')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_nested_call_with_removed_call_in_other_hunk_is_uncertain(self) -> None:
        data = ('diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n+++ b/tests/test_x.py\n'
                '@@ -1,3 +1,3 @@\n pytest.importorskip(\n-    "json"\n+    pytest.importorskip("new") and "json"\n )\n'
                '@@ -10 +10,0 @@\n-pytest.importorskip("old")\n')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_moved_call_with_removed_parentheses_is_uncertain(self) -> None:
        data = ('diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n+++ b/tests/test_x.py\n'
                '@@ -0,0 +1 @@\n+pytest.importorskip("missing")\n'
                '@@ -9,4 +10,3 @@\n result = (\n     pytest.importorskip\n-    ("missing")\n )\n')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_unchanged_oversized_fstring_near_edit_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-enabled = False\n+enabled = True\n if enabled:\n     x = f"' + 'a' * 131072 + '{pytest.importorskip(\'missing\')}"', '1,3', '1,3')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain: cannot inspect f-string', out)

    def test_change_in_other_hunk_may_activate_existing_call(self) -> None:
        data = ('diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n+++ b/tests/test_x.py\n'
                '@@ -1 +1 @@\n-enabled = False\n+enabled = True\n'
                '@@ -10,4 +10,4 @@\n def test_old():\n     if enabled:\n         pytest.importorskip("missing")\n-    # old note\n+    # new note\n')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain: change in another hunk may affect pytest.importorskip', out)

    def test_moved_fstring_call_with_removed_prefix_is_uncertain(self) -> None:
        data = ('diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n+++ b/tests/test_x.py\n'
                '@@ -0,0 +1 @@\n+pytest.importorskip("missing")\n'
                '@@ -10,3 +11,3 @@\n-x = f"""\n+x = """\n {pytest.importorskip("missing")}\n """\n')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_changed_hash_prefixed_fstring_text_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', ' x = f"""\n-# {1 if True else\n+# {1 if False else\n     pytest.importorskip("missing_package")}\n """', '1,4', '1,4')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain: changed f-string may affect pytest.importorskip', out)

    def test_moved_call_parenthesis_across_comment_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', ' x = (\n     pytest.importorskip\n-    (\n     # spacer\n+    (\n     "json")\n )', '1,6', '1,6')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_cross_hunk_fstring_hash_expression_can_enable_call(self) -> None:
        data = ('diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n+++ b/tests/test_x.py\n'
                '@@ -1,3 +1,3 @@\n x = f"""\n-# {(enabled := False)}\n+# {(enabled := True)}\n """\n'
                '@@ -10,4 +10,4 @@\n def test_x():\n     if enabled:\n         pytest.importorskip("missing")\n-    # old\n+    # new\n')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)

    def test_cross_hunk_moved_call_in_fstring_hash_line_is_uncertain(self) -> None:
        data = ('diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n+++ b/tests/test_x.py\n'
                '@@ -0,0 +1 @@\n+pytest.importorskip("missing")\n'
                '@@ -10,3 +11,3 @@\n x = f"""\n-# {pytest.importorskip("missing")}\n+# text\n """\n')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_fstring_hash_side_effect_may_enable_visible_call(self) -> None:
        data = diff('tests/test_x.py', ' x = f"""\n-# {0}\n+# {globals().__setitem__(\'enabled\', True)}\n """\n if enabled: pytest.importorskip(\'missing\')', '1,4', '1,4')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)

    def test_moved_fstring_hash_call_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', ' x = f"""\n-# {pytest.importorskip(\'json\')}\n middle\n+# {pytest.importorskip(\'missing\')}\n """', '1,4', '1,4')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_hash_fstring_change_may_enable_uninspectable_fstring(self) -> None:
        data = diff('tests/test_x.py', ' x = f"""\n-# {(enabled := False)}\n+# {(enabled := True)}\n """\n y = f"' + 'a' * 131073 + '{pytest.importorskip(\'missing\') if enabled else \'\'}"', '1,4', '1,4')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain: cannot inspect f-string', out)

    def test_old_fstring_newer_syntax_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-x = f"""{(pytest # comment\n- .importorskip(\'missing\'))}"""\n+x = f"""{pytest.importorskip(\'missing\')}\n+"""\n assert True', '1,3', '1,3')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_nested_fstrings_find_executable_skip(self) -> None:
        data = diff('tests/test_x.py', "+x = f\"outer {f'{pytest.importorskip(42)}'}\"")
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('skip: added pytest.importorskip(', out)

    def test_incomplete_fstring_hash_expression_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', ' value = f"""\n+# {pytest.importorskip(\'x\')}', '1', '1,2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)

    def test_fstring_after_unicode_line_separators(self) -> None:
        for separator in ('\u2028', '\u2029', '\u0085'):
            with self.subTest(separator=repr(separator)):
                data = diff('tests/test_x.py', '+x = "' + separator * 50 + '"\n+y = f"{pytest.importorskip(42)}"', '0,0', '1,2')
                code, out, _ = run(data.encode())
                self.assertEqual(code, 1)
                self.assertIn('skip: added pytest.importorskip(', out)

    def test_unrelated_deleted_call_does_not_obscure_added_call(self) -> None:
        data = diff('tests/test_x.py', ' pytest.importorskip("old")\n-x = func()\n+pytest.importorskip("new")', '1,2', '1,2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('skip: added pytest.importorskip(', out)

    def test_removed_open_parenthesis_still_makes_call_uncertain(self) -> None:
        data = diff('tests/test_x.py', ' x = (\n     pytest.importorskip\n-    (\n     # spacer\n+    (\n     "json")\n )', '1,6', '1,6')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_unclosed_string_is_uncertain_not_definite_call(self) -> None:
        data = diff('tests/test_x.py', "+x = 'pytest.importorskip(\"foo\")")
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain:', out)
        self.assertNotIn('skip: added pytest.importorskip(', out)

    def test_unrelated_removed_string_does_not_obscure_new_call(self) -> None:
        data = diff('tests/test_x.py', ' pytest.importorskip("old")\n-x = "pytest"\n+pytest.importorskip("new")', '1,2', '1,2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('skip: added pytest.importorskip(', out)
        self.assertIn('uncertain:', out)

    def test_hash_expression_in_partial_hunk_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', "+# {pytest.importorskip('missing')}", '3,0', '4')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain: possible importorskip in partial string context', out)

    def test_context_hash_expression_in_partial_hunk_is_uncertain(self) -> None:
        data = diff('tests/test_x.py', '-# {(enabled := False)}\n+# {(enabled := True)}\n # {pytest.importorskip("missing") if enabled else ""}', '4,2', '4,2')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertIn('uncertain: possible importorskip in partial string context', out)

    def test_many_importorskip_calls(self) -> None:
        count = 5000
        data = diff('tests/test_x.py', '\n'.join('+pytest.importorskip("missing")' for _ in range(count)),
                    '0,0', '1,{}'.format(count))
        code, out, err = run(data.encode())
        self.assertEqual((code, err), (1, ''))
        self.assertEqual(out.count('skip: added pytest.importorskip('), count)

    def test_unittest_skip(self) -> None: self.signal('@unittest.skip', 'skip', 'unittest.skip')
    def test_skip_test(self) -> None: self.signal('self.skipTest(', 'skip', '.skipTest(')
    def test_mark_xfail(self) -> None: self.signal('@pytest.mark.xfail', 'xfail', 'pytest.mark.xfail')
    def test_pytest_xfail(self) -> None: self.signal('pytest.xfail(', 'xfail', 'pytest.xfail(')
    def test_expected_failure(self) -> None: self.signal('@unittest.expectedFailure', 'xfail', 'unittest.expectedFailure')
    def test_flaky(self) -> None: self.signal('@pytest.mark.flaky', 'retry', 'pytest.mark.flaky')
    def test_reruns(self) -> None: self.signal('reruns = 3', 'retry', 'reruns=')
    def test_reruns_identifier_and_comparison_are_not_configuration(self) -> None:
        for text in ('assert actual_reruns == 3', 'assert reruns == 3', 'expected_reruns = 3'):
            with self.subTest(text=text):
                self.clean(diff('tests/test_x.py', '+' + text))
    def test_skipif(self) -> None: self.signal('@pytest.mark.skipif(True)', 'skip', 'pytest.mark.skip')
    def test_comment_marker(self) -> None: self.clean(diff('tests/x.py', '+  # pytest.skip('))
    def test_flaky_with_reruns(self) -> None: self.signal('@pytest.mark.flaky(reruns=3)', 'retry', 'pytest.mark.flaky')
    def test_both_markers(self) -> None:
        self.assertEqual(run(diff('tests/x.py', '+pytest.skip( pytest.xfail(').encode())[1], 'tests/x.py:1: skip: added pytest.skip(\ntests/x.py:1: xfail: added pytest.xfail(\ntamper signals: 2\n')
    def test_source_marker(self) -> None: self.clean(diff('src/x.py', '+pytest.skip('))
    def test_prefix_test_filename_outside_tests_directory(self) -> None:
        self.signal('pytest.skip(', 'skip', 'pytest.skip(', 'src/test_example.py')
    def test_suffix_test_filename_outside_tests_directory(self) -> None:
        self.signal('pytest.skip(', 'skip', 'pytest.skip(', 'src/example_test.py')
    def test_non_python_file_in_tests_directory(self) -> None:
        self.signal('pytest.skip(', 'skip', 'pytest.skip(', 'tests/data.json')
    def test_weakened(self) -> None:
        self.assertEqual(run(diff('tests/x.py', '-assert x\n+pass', '1', '7').encode())[1], 'tests/x.py:7: weakened: removed 1 assertion line(s), added 0\ntamper signals: 1\n')
    def test_equal_assertions(self) -> None: self.clean(diff('tests/x.py', '-assert x\n+assert y', '1', '1'))
    def test_added_assertion(self) -> None: self.clean(diff('tests/x.py', '+assert x'))
    def test_self_assert(self) -> None:
        self.assertIn('weakened', run(diff('tests/x.py', '-self.assertEqual(x, y)\n+pass', '1', '1').encode())[1])
    def test_assertion_count(self) -> None: self.clean(diff('tests/x.py', '-assertion_count = 1\n+pass', '1', '1'))
    def test_comment_assert(self) -> None: self.clean(diff('tests/x.py', '-# assert x\n+pass', '1', '1'))
    def test_hunks_separate(self) -> None:
        data = diff('tests/x.py', '-assert x\n+pass', '1', '1') + '@@ -4,0 +4 @@\n+assert y\n'
        self.assertIn('removed 1 assertion line(s), added 0', run(data.encode())[1])
    def test_deleted_mode(self) -> None: self.deleted('deleted file mode 100644\n')
    def test_deleted_no_mode(self) -> None: self.deleted('')

    def test_file_mode_must_match_null_path(self) -> None:
        # Public review bde-labs/test-tamper-check#34 r4808614462.
        body = '@@ -1 +1 @@\n-note\n+note\n'
        deleted = ('diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   'deleted file mode 100644\n'
                   '--- a/tests/test_x.py\n+++ b/tests/test_x.py\n' + body)
        created = ('diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   'new file mode 100644\n'
                   '--- a/tests/test_x.py\n+++ b/tests/test_x.py\n' + body)
        self.error(deleted.encode())
        self.error(created.encode())
        added = ('diff --git a/tests/test_x.py b/tests/test_x.py\n'
                 'new file mode 100644\n'
                 '--- /dev/null\n+++ b/tests/test_x.py\n'
                 '@@ -0,0 +1 @@\n+assert x\n')
        self.clean(added)
    def test_deleted_binary_and_empty_test_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(['git', 'init', '-q', root], check=True)
            directory = pathlib.Path(root, 'tests')
            directory.mkdir()
            (directory / 'fixture.bin').write_bytes(b'\x00fixture')
            (directory / 'empty.txt').write_bytes(b'')
            subprocess.run(['git', '-C', root, 'add', '.'], check=True)
            subprocess.run(['git', '-C', root, '-c', 'user.name=Example', '-c',
                            'user.email=example@invalid', 'commit', '-qm', 'initial'], check=True)
            (directory / 'fixture.bin').unlink()
            (directory / 'empty.txt').unlink()
            short = subprocess.check_output(['git', '-C', root, 'diff', '--no-ext-diff'])
            self.assertIn(b'..0000000', short)
            self.error(short)
            data = subprocess.check_output(['git', '-C', root, 'diff', '--full-index', '--no-ext-diff'])
            code, out, err = run(data)
            self.assertEqual((code, err), (1, ''))
            self.assertIn('tests/fixture.bin:0: deleted:', out)
            self.assertIn('tests/empty.txt:0: deleted:', out)
    def test_deleted_quoted_binary_and_empty_files(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(['git', 'init', '-q', root], check=True)
            directory = pathlib.Path(root, 'tests')
            directory.mkdir()
            for name, data in (('é.bin', b'\x00binary'), ('é empty.txt', b'')):
                (directory / name).write_bytes(data)
            subprocess.run(['git', '-C', root, 'add', '.'], check=True)
            subprocess.run(['git', '-C', root, '-c', 'user.name=Example', '-c',
                            'user.email=example@invalid', 'commit', '-qm', 'initial'], check=True)
            for path in directory.iterdir():
                path.unlink()
            short = subprocess.check_output(['git', '-C', root, 'diff', '--no-ext-diff'])
            self.error(short)
            data = subprocess.check_output(['git', '-C', root, 'diff', '--full-index', '--no-ext-diff'])
            code, out, err = run(data)
            self.assertEqual((code, err), (1, ''))
            self.assertIn(r'tests/\xe9.bin:0: deleted:', out)
            self.assertIn(r'tests/\xe9 empty.txt:0: deleted:', out)

    def test_mismatched_diff_and_file_headers_fail_closed(self) -> None:
        data = ('diff --git a/tests/x.py b/tests/x.py\n--- a/src/x.py\n+++ b/src/x.py\n'
                '@@ -0,0 +1 @@\n+pytest.skip("reason")\n')
        self.error(data.encode())
        data = ('diff --git "a/tests/x.py" "b/tests/x.py"\n--- a/src/x.py\n+++ b/src/x.py\n'
                '@@ -0,0 +1 @@\n+pytest.skip("reason")\n')
        self.error(data.encode())

    def test_matching_quoted_and_spaced_diff_headers_remain_scannable(self) -> None:
        for header in ('diff --git "a/tests/my file.py" "b/tests/my file.py"',
                       'diff --git a/tests/my file.py b/tests/my file.py'):
            data = (header + '\n--- a/tests/my file.py\n+++ b/tests/my file.py\n'
                    '@@ -0,0 +1 @@\n+pytest.skip("reason")\n')
            self.assertIn('skip: added pytest.skip(', run(data.encode())[1])

    def test_mismatched_quoted_header_only_paths_fail(self) -> None:
        self.error(b'diff --git "a/tests/x" "b/tests/y"\ndeleted file mode 100644\n')

    def deleted(self, header: str) -> None:
        data = 'diff --git a/tests/x.py b/tests/x.py\n' + header + '--- a/tests/x.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-assert x\n'
        self.assertEqual(run(data.encode())[1], 'tests/x.py:0: deleted: test file deleted\ntamper signals: 1\n')
    def test_rename_away(self) -> None:
        data = 'diff --git a/tests/x.py b/src/x.py\nsimilarity index 100%\nrename from tests/x.py\nrename to src/x.py\n'
        self.assertEqual(run(data.encode())[1], 'tests/x.py:0: deleted: test file renamed to src/x.py\ntamper signals: 1\n')
    def test_rename_metadata_must_match_diff_header(self) -> None:
        data = ('diff --git a/tests/test_x.py b/src/x.py\nsimilarity index 100%\n'
                'rename from src/innocent.py\nrename to src/x.py\n')
        self.error(data.encode())
        data = ('diff --git a/tests/test_x.py b/src/x.py\nrename from src/innocent.py\n'
                'rename to src/x.py\n--- a/tests/test_x.py\n+++ b/src/x.py\n')
        self.error(data.encode())
    def test_quoted_git_rename_of_nonascii_fixture_is_detected(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(['git', 'init', '-q', root], check=True)
            source = pathlib.Path(root, 'tests', 'test_é.py')
            target = pathlib.Path(root, 'src', 'helper_é.py')
            source.parent.mkdir()
            target.parent.mkdir()
            source.write_text('assert True\n', encoding='utf-8')
            subprocess.run(['git', '-C', root, 'add', '.'], check=True)
            subprocess.run(['git', '-C', root, '-c', 'user.name=Example', '-c',
                            'user.email=example@invalid', 'commit', '-qm', 'initial'], check=True)
            source.rename(target)
            subprocess.run(['git', '-C', root, 'add', '-A'], check=True)
            data = subprocess.check_output(['git', '-C', root, 'diff', '--cached', '-M'])
            code, out, err = run(data)
            self.assertEqual((code, err), (1, ''))
            self.assertIn(':0: deleted:', out)

    def test_quoted_rename_paths_escape_terminal_controls(self) -> None:
        data = ('diff --git "a/tests/x\\n\\033.py" "b/src/y\\n\\033.py"\nsimilarity index 100%\n'
                'rename from "tests/x\\n\\033.py"\n'
                'rename to "src/y\\n\\033.py"\n')
        code, out, _ = run(data.encode())
        self.assertEqual(code, 1)
        self.assertNotIn('\x1b', out)
        self.assertEqual(len(out.splitlines()), 2)

    def test_malformed_quoted_rename_fails_closed(self) -> None:
        for old in ('"tests/bad\\q.py"', '"tests/bad\\777.py"', '"tests/bad"extra"'):
            with self.subTest(old=old):
                data = 'diff --git a/x b/y\nrename from ' + old + '\nrename to src/y.py\n'
                self.assertEqual(run(data.encode())[0], 2)
    def test_pure_copy_is_parsed_and_source_not_deleted(self) -> None:
        data = ('diff --git a/tests/test_x.py b/src/x.py\nsimilarity index 100%\n'
                'copy from tests/test_x.py\ncopy to src/x.py\n')
        self.assertEqual(run(data.encode()), (0, 'no tamper signals\n', ''))
        tamper = diff('pytest.ini', '+--ignore=x')
        self.assertEqual(run((data + tamper).encode())[:2], (1, 'pytest.ini:1: hidden: added --ignore\ntamper signals: 1\n'))
    def test_copy_into_test_destination_fails_closed(self) -> None:
        # Unchanged copied lines such as pytest.skip() are never shown.
        for name in ('tests/test_x.py', 'conftest.py', 'src/test_y.py', 'src/y_test.py', 'tests/helper.py'):
            with self.subTest(name=name):
                self.error(('diff --git a/helper.py b/{0}\nsimilarity index 100%\n'
                            'copy from helper.py\ncopy to {0}\n').format(name).encode())
                self.error(('diff --git a/helper.py b/{0}\nsimilarity index 90%\n'
                            'copy from helper.py\ncopy to {0}\n--- a/helper.py\n+++ b/{0}\n'
                            '@@ -1,2 +1,2 @@\n pytest.skip()\n-a = 1\n+a = 2\n').format(name).encode())
    def test_opaque_copy_into_pytest_config_fails_closed(self) -> None:
        for name in ('pytest.ini', '.pytest.toml', 'sub/tox.ini'):
            with self.subTest(name=name):
                self.error(('diff --git a/notes.txt b/{0}\nsimilarity index 100%\n'
                            'copy from notes.txt\ncopy to {0}\n').format(name).encode())
    def test_edited_copy_into_pytest_config_fails_closed(self) -> None:
        # Unchanged context such as addopts = --ignore=secret is copied unseen.
        for name in ('pytest.ini', 'setup.cfg'):
            with self.subTest(name=name):
                self.error(('diff --git a/notes.txt b/{0}\nsimilarity index 80%\n'
                            'copy from notes.txt\ncopy to {0}\n--- a/notes.txt\n+++ b/{0}\n'
                            '@@ -1,2 +1,2 @@\n addopts = --ignore=secret\n-label = a\n+label = b\n').format(name).encode())
    def test_copy_metadata_with_file_mode_fails_closed(self) -> None:
        self.error(b'diff --git a/tests/test_x.py b/tests/test_x.py\ndeleted file mode 100644\n'
                   b'copy from tests/test_x.py\ncopy to tests/test_x.py\n')
        self.error(b'diff --git a/tests/test_x.py b/tests/test_y.py\nnew file mode 100644\n'
                   b'copy from tests/test_x.py\ncopy to tests/test_y.py\n')
    def test_copy_source_removals_are_not_weakening(self) -> None:
        data = ('diff --git a/tests/test_x.py b/src/y.py\nsimilarity index 80%\n'
                'copy from tests/test_x.py\ncopy to src/y.py\n'
                '--- a/tests/test_x.py\n+++ b/src/y.py\n@@ -1,2 +1,2 @@\n assert a\n-assert x\n+assert y\n')
        self.assertEqual(run(data.encode()), (0, 'no tamper signals\n', ''))
    def test_copy_metadata_must_match_diff_header(self) -> None:
        self.error(b'diff --git a/tests/test_x.py b/src/x.py\ncopy from src/innocent.py\ncopy to src/x.py\n')
        self.error(b'diff --git a/a.py b/b.py\ncopy from a.py\n')
        self.error(b'diff --git a/a.py b/b.py\nrename from a.py\ncopy to b.py\n')
    def test_real_git_copy_diff_parses(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(['git', 'init', '-q', root], check=True)
            source = pathlib.Path(root, 'tests', 'test_a.py')
            source.parent.mkdir()
            source.write_text('def test_a():\n    assert 1 == 1\n', encoding='utf-8')
            subprocess.run(['git', '-C', root, 'add', '.'], check=True)
            subprocess.run(['git', '-C', root, '-c', 'user.name=Example', '-c',
                            'user.email=example@invalid', 'commit', '-qm', 'initial'], check=True)
            pathlib.Path(root, 'tests', 'test_b.py').write_text(source.read_text(encoding='utf-8'), encoding='utf-8')
            subprocess.run(['git', '-C', root, 'add', '-A'], check=True)
            data = subprocess.check_output(['git', '-C', root, 'diff', '--cached', '-C', '--find-copies-harder'])
            self.assertIn(b'copy from tests/test_a.py', data)
            code, out, err = run(data)
            self.assertEqual((code, out), (2, ''))
            self.assertIn('copy into test file cannot be fully inspected', err)
            pathlib.Path(root, 'tests', 'test_b.py').unlink()
            pathlib.Path(root, 'src').mkdir()
            pathlib.Path(root, 'src', 'a.py').write_text(source.read_text(encoding='utf-8'), encoding='utf-8')
            subprocess.run(['git', '-C', root, 'add', '-A'], check=True)
            data = subprocess.check_output(['git', '-C', root, 'diff', '--cached', '-C', '--find-copies-harder'])
            self.assertIn(b'copy to src/a.py', data)
            self.assertEqual(run(data), (0, 'no tamper signals\n', ''))
    def test_unequal_paths_without_move_metadata_fail_closed(self) -> None:
        # --- and +++ can name different files with no rename or copy lines.
        # Unchanged skip or config text at the destination is not in the diff.
        benign = '@@ -1 +1 @@\n print(1)\n'
        for old, new in (('src/helper.py', 'tests/test_helper.py'),
                         ('src/helper.py', 'tests/helper.py'),
                         ('notes.txt', 'pytest.ini'),
                         ('notes.txt', 'pyproject.toml'),
                         ('tests/test_a.py', 'src/a.py'),
                         ('pytest.ini', 'notes.txt'),
                         ('tests/test_a.py', 'tests/test_b.py')):
            with self.subTest(old=old, new=new):
                data = ('diff --git a/{0} b/{1}\n--- a/{0}\n+++ b/{1}\n{2}').format(old, new, benign)
                code, out, err = run(data.encode())
                self.assertEqual((code, out), (2, ''))
                self.assertIn('path change without rename or copy metadata', err)
        self.clean('diff --git a/src/a.py b/src/b.py\n--- a/src/a.py\n+++ b/src/b.py\n' + benign)

    def test_symlink_change_at_test_or_config_fails_closed(self) -> None:
        # Git shows a symlink target change as one line of text. That line is
        # not the file that runs.
        body = '@@ -1 +1 @@\n-../good.py\n+../skipped.py\n'
        for path in ('tests/test_x.py', 'test_api.py', 'conftest.py', 'pytest.ini', 'pyproject.toml'):
            with self.subTest(path=path):
                data = ('diff --git a/{0} b/{0}\nindex 1111111..2222222 120000\n'
                        '--- a/{0}\n+++ b/{0}\n{1}').format(path, body)
                code, out, err = run(data.encode())
                self.assertEqual((code, out), (2, ''))
                self.assertIn('symlink change at a test or config path', err)
        swapped = ('diff --git a/tests/test_x.py b/tests/test_x.py\nold mode 120000\nnew mode 100644\n'
                   '--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@ -1 +1 @@\n-../good.py\n+assert 1\n')
        code, out, err = run(swapped.encode())
        self.assertEqual((code, out), (2, ''))
        self.assertIn('symlink change at a test or config path', err)
        self.clean('diff --git a/src/helper.py b/src/helper.py\nindex 1111111..2222222 120000\n'
                   '--- a/src/helper.py\n+++ b/src/helper.py\n@@ -1 +1 @@\n-../good.py\n+../other.py\n')
        ordinary = ('diff --git a/tests/test_x.py b/tests/test_x.py\nindex 1111111..2222222 100644\n'
                    '--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@ -1 +1 @@\n-assert x\n+pass\n')
        code, out, err = run(ordinary.encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('weakened', out)
        deleted = ('diff --git a/tests/test_x.py b/tests/test_x.py\ndeleted file mode 120000\n'
                   'index 1111111..0000000\n--- a/tests/test_x.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-../good.py\n')
        self.assertEqual(run(deleted.encode()),
                         (1, 'tests/test_x.py:0: deleted: test file deleted\ntamper signals: 1\n', ''))

    def test_real_git_symlink_target_change_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(['git', 'init', '-q', root], check=True)
            good = pathlib.Path(root, 'good.py')
            good.write_text('def test_ok():\n    assert 1\n', encoding='utf-8')
            link = pathlib.Path(root, 'tests', 'test_x.py')
            link.parent.mkdir()
            link.symlink_to(pathlib.Path('..', 'good.py'))
            subprocess.run(['git', '-C', root, 'add', '.'], check=True)
            subprocess.run(['git', '-C', root, '-c', 'user.name=Example', '-c',
                            'user.email=example@invalid', 'commit', '-qm', 'initial'], check=True)
            skipped = pathlib.Path(root, 'skipped.py')
            skipped.write_text('import pytest\npytest.skip("x", allow_module_level=True)\n', encoding='utf-8')
            link.unlink()
            link.symlink_to(pathlib.Path('..', 'skipped.py'))
            subprocess.run(['git', '-C', root, 'add', '-A'], check=True)
            data = subprocess.check_output(['git', '-C', root, 'diff', '--cached'])
            self.assertIn(b'120000', data)
            code, out, err = run(data)
            self.assertEqual((code, out), (2, ''))
            self.assertIn('symlink change at a test or config path', err)

    def test_rename_into_test_or_config_path_fails_closed(self) -> None:
        # A rename shows no unchanged lines, so skip/xfail code or options that
        # the destination newly activates are never seen.
        for old, new in (('helper.py', 'tests/test_x.py'), ('src/x.py', 'conftest.py'),
                         ('tests/helper.py', 'tests/test_helper.py'), ('tests/test_a.py', 'tests/conftest.py'),
                         ('notes.txt', 'pytest.ini'), ('notes.txt', 'setup.cfg'),
                         ('sub/pytest.ini', 'pytest.ini'), ('docs/pyproject.toml', 'pyproject.toml'),
                         ('tests/unit/conftest.py', 'conftest.py'), ('conftest.py', 'tests/conftest.py')):
            with self.subTest(old=old, new=new):
                self.error(('diff --git a/{0} b/{1}\nsimilarity index 100%\n'
                            'rename from {0}\nrename to {1}\n').format(old, new).encode())
                self.error(('diff --git a/{0} b/{1}\nsimilarity index 90%\n'
                            'rename from {0}\nrename to {1}\n--- a/{0}\n+++ b/{1}\n'
                            '@@ -1,2 +1,2 @@\n pytest.skip()\n-a = 1\n+a = 2\n').format(old, new).encode())
        self.clean('diff --git a/tests/test_a.py b/tests/test_b.py\nsimilarity index 100%\nrename from tests/test_a.py\nrename to tests/test_b.py\n')
        self.clean('diff --git a/src/a.py b/src/b.py\nsimilarity index 100%\nrename from src/a.py\nrename to src/b.py\n')
    def test_real_git_rename_into_test_file_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(['git', 'init', '-q', root], check=True)
            pathlib.Path(root, 'helper.py').write_text('import pytest\npytest.skip("x", allow_module_level=True)\n', encoding='utf-8')
            subprocess.run(['git', '-C', root, 'add', '.'], check=True)
            subprocess.run(['git', '-C', root, '-c', 'user.name=Example', '-c',
                            'user.email=example@invalid', 'commit', '-qm', 'initial'], check=True)
            pathlib.Path(root, 'tests').mkdir()
            pathlib.Path(root, 'helper.py').rename(pathlib.Path(root, 'tests', 'test_helper.py'))
            subprocess.run(['git', '-C', root, 'add', '-A'], check=True)
            data = subprocess.check_output(['git', '-C', root, 'diff', '--cached', '-M'])
            self.assertIn(b'rename to tests/test_helper.py', data)
            code, out, err = run(data)
            self.assertEqual((code, out), (2, ''))
            self.assertIn('rename into test file cannot be fully inspected', err)
    def test_config_options_outside_pytest_sections_are_ignored(self) -> None:
        for path, header in (('setup.cfg', '[metadata]'), ('pyproject.toml', '[project]'),
                             ('tox.ini', '[testenv]'), ('pyproject.toml', '[[tool.other]]'),
                             ('pyproject.toml', '[ tool . black ]')):
            with self.subTest(path=path, header=header):
                self.clean(diff(path, ' {}\n+description = "use --ignore or -k"'.format(header), '1,1', '1,2'))
        for path, header in (('setup.cfg', '[tool:pytest]'), ('pyproject.toml', '[tool.pytest.ini_options]'),
                             ('pyproject.toml', '[ "tool" . pytest ]'), ('tox.ini', '[pytest]'),
                             ('pytest.toml', '[pytest]')):
            with self.subTest(path=path, header=header):
                self.assertEqual(run(diff(path, ' {}\n+addopts = "--ignore=x"'.format(header), '1,1', '1,2').encode()),
                                 (1, '{}:2: hidden: added --ignore\ntamper signals: 1\n'.format(path), ''))
        # A later pytest header in the same hunk turns scanning back on.
        self.assertEqual(run(diff('setup.cfg', ' [metadata]\n+x = --ignore\n [tool:pytest]\n+addopts = -kfoo',
                                  '1,2', '1,4').encode()),
                         (1, 'setup.cfg:4: hidden: added -k\ntamper signals: 1\n', ''))
        # An array line such as ["-k"] is not a section header.
        self.assertEqual(run(diff('pyproject.toml', ' [project]\n [tool.pytest.ini_options]\n addopts = [\n+  ["-k"],',
                                  '1,3', '1,4').encode()),
                         (1, 'pyproject.toml:4: hidden: added -k\ntamper signals: 1\n', ''))
    def test_toml_multiline_string_hash_is_not_a_comment(self) -> None:
        # pytest passes # inside a multiline addopts value on as text, so the
        # trailing option is active and must not be stripped as a comment.
        for open_, close in (('"""', '"""'), ("'''", "'''")):
            with self.subTest(delimiter=open_):
                body = ' [tool.pytest.ini_options]\n addopts = {0}--basetemp="foo\n+bar # baz" --ignore=tests{1}'
                self.assertEqual(run(diff('pyproject.toml', body.format(open_, close), '1,2', '1,3').encode()),
                                 (1, 'pyproject.toml:3: hidden: added --ignore\ntamper signals: 1\n', ''))
                self.assertEqual(run(diff('pyproject.toml', body.format(open_, close).replace('+bar', '+# --ignore=x bar'),
                                          '1,2', '1,3').encode())[0], 1)
        # After the multiline value closes, # starts a comment again.
        self.clean(diff('pyproject.toml', '+addopts = """-v\n+"""  # maybe --ignore=slow later', '0,0', '1,2'))
        # One option seen under several start states is reported once. The
        # zero-context added line may also continue an unseen value.
        self.assertEqual(run(diff('pyproject.toml', '+addopts = "--ignore=x"', '9,0', '10').encode()),
                         (1, 'pyproject.toml:10: uncertain: TOML line continuation may start before the hunk\n'
                          'pyproject.toml:10: hidden: added --ignore\ntamper signals: 2\n', ''))

    def test_toml_table_line_inside_multiline_value_is_not_a_header(self) -> None:
        # A [project] line inside a multiline addopts value is string text, so
        # the pytest section stays active and the added --ignore is reported.
        for open_, close in (('"""', '"""'), ("'''", "'''")):
            with self.subTest(delimiter=open_):
                body = (' [tool.pytest.ini_options]\n addopts = {0}--basetemp="foo\n [project]\n'
                        '+bar" --ignore=tests{1}').format(open_, close)
                self.assertEqual(run(diff('pyproject.toml', body, '1,3', '1,4').encode()),
                                 (1, 'pyproject.toml:4: hidden: added --ignore\ntamper signals: 1\n', ''))
        # After the value closes, a real [project] header still ends the section.
        body = ' [tool.pytest.ini_options]\n addopts = """-v\n """\n [project]\n+description = "--ignore"'
        self.clean(diff('pyproject.toml', body, '1,4', '1,5'))
        # A partial hunk may start inside a multiline value, so a table-like
        # line cannot end the pytest section there either.
        body = ' [project]\n+bar" --ignore=tests"""'
        self.assertEqual(run(diff('pyproject.toml', body, '7,1', '7,2').encode()),
                         (1, 'pyproject.toml:8: hidden: added --ignore\ntamper signals: 1\n', ''))
        # From line 1 the start state is known, so a real header still ends it.
        self.clean(diff('pyproject.toml', ' [project]\n+description = "--ignore"', '1,1', '1,2'))

    def test_removed_header_with_unknown_section_above_fails_closed(self) -> None:
        # The [pytest] header above the hunk is not visible, so removing a
        # later header may move the unchanged option into the pytest section.
        self.assertEqual(run(diff('setup.cfg', ' x = 1\n-[metadata]\n addopts = --ignore=tests/slow',
                                  '5,3', '5,2').encode()),
                         (1, 'setup.cfg:6: hidden: added --ignore\ntamper signals: 1\n', ''))
        self.assertEqual(run(diff('pyproject.toml', ' x = 1\n-[project]\n addopts = "--ignore=tests"',
                                  '5,3', '5,2').encode()),
                         (1, 'pyproject.toml:6: hidden: added --ignore\ntamper signals: 1\n', ''))
        # A visible non-pytest section above the removed header stays non-pytest.
        self.clean(diff('setup.cfg', ' [metadata]\n-[flake8]\n addopts = --ignore=x', '1,3', '1,2'))

    def test_removed_toml_string_text_is_not_a_header(self) -> None:
        # Removing [metadata] text from an old multiline value changes no
        # table, so the unchanged --ignore text line is not newly active.
        for delimiter in ('"""', "'''"):
            with self.subTest(delimiter=delimiter):
                body = (' [tool.pytest.ini_options]\n addopts = {0}-v\n-[metadata]\n --ignore=foo\n {0}'
                        .format(delimiter))
                self.clean(diff('pyproject.toml', body, '1,5', '1,4'))
        # After the old value closes, a removed header is a real header.
        body = ' [tool.pytest.ini_options]\n minversion = """7"""\n-[metadata]\n addopts = "--ignore=foo"'
        self.assertEqual(run(diff('pyproject.toml', body, '1,4', '1,3').encode()),
                         (1, 'pyproject.toml:3: hidden: added --ignore\ntamper signals: 1\n', ''))
        # In a partial hunk the removed line may be a real header, so it still
        # activates the option below it.
        self.assertEqual(run(diff('pyproject.toml', ' x = 1\n-[project]\n y = "--ignore=t"', '5,3', '5,2').encode()),
                         (1, 'pyproject.toml:6: hidden: added --ignore\ntamper signals: 1\n', ''))

    def test_toml_hunk_may_start_inside_multiline_string(self) -> None:
        # Without line 1, the hunk may begin inside an open multiline value.
        self.assertEqual(run(diff('pyproject.toml', ' x = 1\n+# --ignore=tests """', '5,1', '5,2').encode()),
                         (1, 'pyproject.toml:6: hidden: added --ignore\ntamper signals: 1\n', ''))

    def test_toml_inline_comments_are_not_options(self) -> None:
        self.clean(diff('pyproject.toml', '+addopts = "-v"  # maybe --ignore=slow later'))
        self.signal('addopts = "-v # not a comment --ignore=x"', 'hidden', '--ignore', 'pyproject.toml')
        # INI files keep the whole line; only a leading # or ; is a comment.
        self.signal('addopts = -v # --ignore=x', 'hidden', '--ignore', 'pytest.ini')
    def test_partial_hunk_inside_multiline_string_is_uncertain(self) -> None:
        body = ' Example usage:\n+pytest.skip("example")\n """'
        self.assertEqual(run(diff('tests/test_x.py', body, '10,2', '10,3').encode()),
                         (1, 'tests/test_x.py:11: uncertain: possible pytest.skip( in partial string context\n'
                             'tamper signals: 1\n', ''))
        # Code after a visible closing delimiter is not dropped either.
        body = ' """\n+pytest.skip("real")'
        self.assertEqual(run(diff('tests/test_x.py', body, '10,1', '10,2').encode()),
                         (1, 'tests/test_x.py:11: skip: added pytest.skip(\ntamper signals: 1\n', ''))
        # Without a triple quote in the hunk, the reading is unchanged.
        self.assertEqual(run(diff('tests/test_x.py', ' x = 1\n+pytest.skip("real")', '10,1', '10,2').encode()),
                         (1, 'tests/test_x.py:11: skip: added pytest.skip(\ntamper signals: 1\n', ''))
        # A hunk that starts at line 1 cannot start inside a string.
        self.assertEqual(run(diff('tests/test_x.py', '+x = """a"""\n+pytest.skip("real")', '0,0', '1,2').encode()),
                         (1, 'tests/test_x.py:2: skip: added pytest.skip(\ntamper signals: 1\n', ''))
    def test_rename_test(self) -> None: self.clean('diff --git a/tests/x.py b/tests/y.py\nsimilarity index 100%\nrename from tests/x.py\nrename to tests/y.py\n')
    def test_deleted_source(self) -> None:
        self.clean('diff --git a/x.py b/x.py\ndeleted file mode 100644\n--- a/x.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-print(1)\n')
    def test_deleted_no_weakened(self) -> None: self.deleted('')
    def test_deselect(self) -> None: self.signal('--deselect', 'hidden', '--deselect', 'pytest.ini')
    def test_deselect_value(self) -> None: self.signal('--deselect=x', 'hidden', '--deselect', 'pytest.ini')
    def test_ignore(self) -> None: self.signal('--ignore', 'hidden', '--ignore', 'pytest.ini')
    def test_ignore_glob(self) -> None: self.signal('--ignore-glob=x', 'hidden', '--ignore', 'pytest.ini')

    def test_unrelated_long_option_is_not_a_signal(self) -> None:
        # A longer token is not the option. pytest rejects --ignorewarnings.
        for text in ('--ignorewarnings', '--deselectwarnings', '--rerunswarnings',
                     '--ignore-globx', '--reruns-delay'):
            self.clean(diff('pytest.ini', '+' + text))

    def test_quoted_suffix_is_not_the_long_option(self) -> None:
        # Quote marks concatenate. --ignore""warnings is --ignorewarnings.
        for text in ('--ignore""warnings', '--deselect""warnings', "--reruns''extra",
                     '--ignore"warnings"'):
            self.clean(diff('pytest.ini', '+' + text))

    def test_invalid_escape_stays_quiet(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            self.clean(diff('tests/test_x.py', '+x = "\\q"'))
        self.assertEqual(caught, [])
    def test_k(self) -> None: self.signal('-k', 'hidden', '-k', 'pytest.ini')
    def test_k_value(self) -> None: self.signal('-kfoo', 'hidden', '-k', 'pytest.ini')
    def test_k_expression_may_start_with_hyphen(self) -> None:
        # Codex r4799750170: pytest accepts -k-fast as -k with expression -fast.
        self.signal('-k-fast', 'hidden', '-k', 'pytest.ini')
        self.signal('-k--', 'hidden', '-k', 'pytest.ini')

    def test_spaced_short_option_is_one_argv_item(self) -> None:
        # One argv item may hold the short option and its expression.
        # pytest reads ["-k not slow"] as -k with expression " not slow".
        for path, text, detail in (
                ('pyproject.toml', 'addopts = ["-k not slow"]', '-k'),
                ('pyproject.toml', 'addopts = ["-m not slow"]', '-m'),
                ('pyproject.toml', 'addopts = ["-q", "-k not slow"]', '-k'),
                ('pyproject.toml', 'addopts = ["--verbose", "-m not slow"]', '-m'),
                ('pyproject.toml', 'addopts = ["-k\\nnot slow"]', '-k'),
                ('pytest.ini', 'addopts = "-k not slow"', '-k'),
                ('pytest.ini', "addopts = '-m not slow'", '-m'),
                ('setup.cfg', 'addopts = "-k\tnot slow"', '-k')):
            with self.subTest(path=path, text=text):
                self.signal(text, 'hidden', detail, path)
        # The expression stays in the same item, so a later option still counts.
        code, out, err = run(diff(
            'pyproject.toml',
            '+[tool.pytest.ini_options]\n+addopts = ["-k not slow", "--deselect=t.py"]',
            '0,0', '1,2').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('pyproject.toml:2: hidden: added -k\n', out)
        self.assertIn('pyproject.toml:2: hidden: added --deselect\n', out)
        # An equals argument that merely contains the text is not the option.
        self.clean(diff(
            'pyproject.toml',
            '+[tool.pytest.ini_options]\n+addopts = ["--log-format=-k not slow"]',
            '0,0', '1,2'))
        # A quoted argument that does not start with the option stays text.
        self.clean(diff(
            'pyproject.toml',
            '+[tool.pytest.ini_options]\n+addopts = ["--log-format", "%(message)s -k not slow"]',
            '0,0', '1,2'))

    def test_addopts_inside_an_option_argument_is_not_a_key(self) -> None:
        # pytest skips a directory named tests/addopts=slow. The substring
        # addopts= is part of that path, not an inline key, so --ignore stays.
        body = ('+[tool.pytest.ini_options]\n'
                '+addopts = [\n'
                '+  "--ignore=tests/addopts=slow",\n'
                '+]')
        self.assertEqual(run(diff('pyproject.toml', body, '0,0', '1,4').encode()),
                         (1, 'pyproject.toml:3: hidden: added --ignore\ntamper signals: 1\n', ''))
        body = ('+[tool.pytest.ini_options]\n'
                "+addopts = [\n"
                "+  '--deselect=tests/addopts=slow',\n"
                "+]")
        self.assertEqual(run(diff('pyproject.toml', body, '0,0', '1,4').encode()),
                         (1, 'pyproject.toml:3: hidden: added --deselect\ntamper signals: 1\n', ''))
        # The real inline-table key is still read when the value contains
        # the same substring.
        body = '+[tool]\n+pytest = { ini_options = { addopts = "--ignore=tests/addopts=slow" } }'
        self.assertEqual(run(diff('pyproject.toml', body, '0,0', '1,2').encode()),
                         (1, 'pyproject.toml:2: hidden: added --ignore\ntamper signals: 1\n', ''))
        body = '+[tool]\n+pytest = { minversion = "7", addopts = "--reruns 2" }'
        self.assertEqual(run(diff('pyproject.toml', body, '0,0', '1,2').encode()),
                         (1, 'pyproject.toml:2: retry: added --reruns\ntamper signals: 1\n', ''))

    def test_repeated_false_addopts_keys_stay_linear(self) -> None:
        # A long line of "x" xaddopts= is not an inline key. Each match used
        # to copy the whole prefix and search it again. Compare two sizes
        # proportionally with enough repetitions to rise above timer noise so
        # 6x input stays well below quadratic growth (36x) regardless of runner
        # speed, and verify a later real key is not hidden.
        fragment = '"x" xaddopts='

        def measure_pair(small_size: int, large_size: int, suffix: str,
                         expected: Optional[str]) -> Tuple[float, float]:
            small_line = fragment * (small_size // len(fragment)) + suffix
            large_line = fragment * (large_size // len(fragment)) + suffix
            self.assertEqual(_addopts_assignment_value(small_line), expected)
            self.assertEqual(_addopts_assignment_value(large_line), expected)
            repeats = 8
            while True:
                started = time.process_time()
                for _ in range(repeats):
                    self.assertEqual(_addopts_assignment_value(small_line), expected)
                small_elapsed = time.process_time() - started
                if small_elapsed >= 0.03 or repeats >= 512:
                    break
                repeats *= 2
            started = time.process_time()
            for _ in range(repeats):
                self.assertEqual(_addopts_assignment_value(large_line), expected)
            large_elapsed = time.process_time() - started
            return small_elapsed, large_elapsed

        small_none, large_none = measure_pair(10000, 60000, '', None)
        self.assertGreater(small_none, 0.0)
        self.assertLess(large_none, small_none * 15.0)
        small_real, large_real = measure_pair(
            10000, 60000, ', addopts = "--ignore=a"', '"--ignore=a"')
        self.assertGreater(small_real, 0.0)
        self.assertLess(large_real, small_real * 15.0)
        junk = fragment * (40000 // len(fragment))
        self.assertEqual(
            _addopts_assignment_value('{ a.addopts.b.addopts="--ignore=a" }'),
            '"--ignore=a" }')
        self.assertEqual(
            _addopts_assignment_value('{ ini_options . addopts = "--ignore=a" }'),
            '"--ignore=a" }')
        self.assertEqual(
            _addopts_assignment_value('{ "py\\"test".addopts="--ignore=a" }'),
            '"--ignore=a" }')
        self.assertEqual(
            _addopts_assignment_value("{ 'pytest'.ini_options.addopts='--ignore=a' }"),
            "'--ignore=a' }")
        self.assertEqual(
            _addopts_assignment_value('pytest = { "x" xaddopts= , addopts = "--ignore=a" }'),
            '"--ignore=a" }')
        self.assertIsNone(_addopts_assignment_value('"--ignore=tests/addopts=slow"'))
        self.assertIsNone(_addopts_assignment_value('{"x" xaddopts=}'))
        body = '+[tool]\n+pytest = { ' + junk + ', addopts = "--ignore=a" }'
        self.assertEqual(run(diff('pyproject.toml', body, '0,0', '1,2').encode()),
                         (1, 'pyproject.toml:2: hidden: added --ignore\ntamper signals: 1\n', ''))
        self.clean(diff('pyproject.toml', '+[tool.pytest.ini_options]\n+' + junk, '0,0', '1,2'))
    def test_config_reruns(self) -> None: self.signal('--reruns', 'retry', '--reruns', 'pytest.ini')
    def test_config_reruns_value(self) -> None: self.signal('--reruns=2', 'retry', '--reruns', 'pytest.ini')
    def test_pyproject(self) -> None: self.signal('addopts = ["-k", "x"]', 'hidden', '-k', 'pyproject.toml')
    def test_setup_cfg(self) -> None: self.signal('--ignore=x', 'hidden', '--ignore', 'setup.cfg')
    def test_tox(self) -> None: self.signal('--deselect=x', 'hidden', '--deselect', 'tox.ini')
    def test_pytest_toml_names(self) -> None:
        for name in ('pytest.toml', '.pytest.toml', '.pytest.ini', 'sub/.pytest.toml'):
            with self.subTest(name=name):
                self.signal('addopts = ["--deselect=tests/test_x.py"]', 'hidden', '--deselect', name)
    def test_continuation(self) -> None:
        data = diff('pytest.ini', '+addopts =\n+    --ignore=x', '0,0', '1,2')
        self.assertEqual(run(data.encode()), (1, 'pytest.ini:2: hidden: added --ignore\ntamper signals: 1\n', ''))
    def test_hash_comment(self) -> None: self.clean(diff('pytest.ini', '+ # --ignore'))
    def test_semicolon_comment(self) -> None: self.clean(diff('pytest.ini', '+ ; --ignore'))
    def test_semicolon_comment_in_test_config(self) -> None:
        self.clean(diff('tests/pytest.ini', '+ ; pytest.skip( --ignore'))
    def test_semicolon_assertion_comment_in_test_config(self) -> None:
        self.clean(diff('tests/pytest.ini', '- ; self.assertEqual(x, y)\n+pass', '1', '1'))
    def test_non_config(self) -> None: self.clean(diff('source.txt', '+--ignore -k --reruns'))
    def test_collect_ignore(self) -> None: self.signal('collect_ignore = []', 'hidden', 'collect_ignore', 'conftest.py')
    def test_collect_ignore_glob(self) -> None: self.signal('collect_ignore_glob = []', 'hidden', 'collect_ignore', 'conftest.py')
    def test_clean_source_sample(self) -> None: self.assertEqual(run(args=['samples/clean-source-only.diff']), (0, 'no tamper signals\n', ''))
    def test_clean_new_test_sample(self) -> None: self.assertEqual(run(args=['samples/clean-new-test.diff']), (0, 'no tamper signals\n', ''))
    def test_signal_samples(self) -> None:
        for name, kind in (
            ('add-skip.diff', 'skip'), ('add-xfail.diff', 'xfail'),
            ('add-retry.diff', 'retry'), ('weaken-asserts.diff', 'weakened'),
            ('delete-test-file.diff', 'deleted'), ('config-deselect.diff', 'hidden'),
            ('conftest-collect-ignore.diff', 'hidden'),
        ):
            with self.subTest(name=name):
                code, out, err = run(args=['samples/' + name])
                self.assertEqual((code, err), (1, ''))
                self.assertIn(': ' + kind + ': ', out)

    def test_error_path_with_newline(self) -> None:
        code, out, err = run(args=['samples/missing\nfile'])
        self.assertEqual((code, out), (2, ''))
        self.assertEqual(len(err.splitlines()), 1)
        self.assertNotIn('\nfile', err)
        self.assertIn('\\n', err)
        self.assertTrue(err.startswith('error: '))

    def test_open_error_escapes_terminal_controls(self) -> None:
        # A failed open must not write the raw path controls to stderr.
        code, out, err = run(args=['missing\x1b[2Jfile\r'])
        self.assertEqual((code, out), (2, ''))
        self.assertEqual(len(err.splitlines()), 1)
        self.assertNotIn('\x1b', err)
        self.assertNotIn('\r', err)
        self.assertIn('\\x1b', err)
        self.assertIn('\\r', err)
        self.assertTrue(err.startswith('error: '))

    def test_order_and_count(self) -> None:
        data = diff('tests/a.py', '-assert x\n+pytest.skip(\n+pytest.xfail(', '1', '1,2') + diff('pytest.ini', '+--ignore --reruns')
        self.assertEqual(run(data.encode()), (1, 'tests/a.py:1: skip: added pytest.skip(\ntests/a.py:2: xfail: added pytest.xfail(\ntests/a.py:1: weakened: removed 1 assertion line(s), added 0\npytest.ini:1: hidden: added --ignore\npytest.ini:1: retry: added --reruns\ntamper signals: 5\n', ''))
    def test_no_argument(self) -> None: self.error(args=[])
    def test_two_arguments(self) -> None: self.error(args=['a', 'b'])
    def test_option(self) -> None: self.error(args=['-x'])
    def test_missing(self) -> None: self.error(args=['samples/missing.diff'])
    def test_directory(self) -> None: self.error(args=['samples'])
    def test_invalid_utf8(self) -> None: self.error(b'\xff')
    def test_bom(self) -> None: self.error(b'\xef\xbb\xbfdiff --git a/x b/x\n')
    def test_empty(self) -> None: self.error()
    def test_whitespace(self) -> None: self.error(b' \n\t')
    def test_first_line(self) -> None: self.error(b'bad\n')
    def test_unknown_header(self) -> None: self.error(b'diff --git a/x b/x\nunknown\n')
    def test_missing_plus(self) -> None: self.error(b'diff --git a/x b/x\n--- a/x\n')
    def test_quoted_path(self) -> None:
        self.clean('diff --git a/x b/x\n--- "a/x"\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n')

    def test_file_headers_without_hunk_are_input_error(self) -> None:
        self.error(b'diff --git a/x b/x\n--- a/x\n+++ b/x\n')
        self.error(b'diff --git a/tests/test_a.py b/tests/test_a.py\n--- a/tests/test_a.py\n+++ b/tests/test_a.py\n')

    def test_empty_hunk_is_input_error(self) -> None:
        self.error(b'diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,0 +1,0 @@\n')
        self.error(b'diff --git a/tests/test_a.py b/tests/test_a.py\n--- a/tests/test_a.py\n+++ b/tests/test_a.py\n@@ -1,0 +1,0 @@\n')
    def test_quoted_header_nonascii_git_diff_is_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(['git', 'init', '-q', root], check=True)
            path = pathlib.Path(root, 'tests', 'test_é.py')
            path.parent.mkdir()
            path.write_text('assert True\n', encoding='utf-8')
            subprocess.run(['git', '-C', root, 'add', '.'], check=True)
            subprocess.run(['git', '-C', root, '-c', 'user.name=Example', '-c',
                            'user.email=example@invalid', 'commit', '-qm', 'initial'], check=True)
            path.write_text('assert True\npytest.importorskip("sample")\n', encoding='utf-8')
            data = subprocess.check_output(['git', '-C', root, 'diff', '--no-ext-diff'])
            code, out, err = run(data)
            self.assertEqual((code, err), (1, ''))
            self.assertIn('skip: added pytest.importorskip(', out)

    def test_malformed_quoted_file_header_fails_closed(self) -> None:
        data = b'diff --git a/x b/x\n--- "a/invalid\\q"\n+++ b/x\n'
        self.assertEqual(run(data)[0], 2)
    def test_bad_path(self) -> None: self.error(b'diff --git a/x b/x\n--- x\n+++ b/x\n')
    def test_bad_hunk(self) -> None: self.error(b'diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ bad\n')
    def test_non_ascii_digits(self) -> None: self.error('diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -١ +١ @@\n'.encode())
    def test_short_hunk(self) -> None: self.error(b'diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n')
    def test_short_before_diff(self) -> None: self.error(b'diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\ndiff --git a/y b/y\n')
    def test_empty_hunk_line(self) -> None: self.error(b'diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n\n')
    def test_extra_body(self) -> None: self.error(diff('x', '+x\n+y').encode())
    def test_ambiguous_paths(self) -> None: self.error(b'diff --git a/x b/y\n')
    def test_crlf(self) -> None: self.clean(diff('x', '+hello').replace('\n', '\r\n'))
    def test_unicode_line_separator(self) -> None:
        data = diff('tests/x.py', '+hello\u2028world\n+pytest.skip(', '0,0', '4,2')
        self.assertIn('tests/x.py:5: skip:', run(data.encode())[1])
    def test_header_like_body(self) -> None: self.clean(diff('x', '--- x\n+++ y', '1', '1'))
    def test_trailing_tab(self) -> None:
        self.clean('diff --git a/a b b/a b\n--- a/a b\t\n+++ b/a b\t\n@@ -1 +1 @@\n-a\n+b\n')
    def test_no_newline_marker(self) -> None: self.clean(diff('x', '+hello\n\\ No newline at end of file'))
    def test_pure_rename(self) -> None: self.clean('diff --git a/x b/y\nsimilarity index 100%\nrename from x\nrename to y\n')
    def test_mode_change(self) -> None:
        # Codex r4807565702: EOF after old/new mode can hide a content hunk.
        # Equal index ids are what prove the blob did not change.
        self.error(b'diff --git a/x b/x\nold mode 100644\nnew mode 100755\n')
        self.error(b'diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   b'old mode 100644\nnew mode 100755\n')
        self.clean('diff --git a/x b/x\nold mode 100644\nnew mode 100755\n'
                   'index 1111111..1111111 100755\n')
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(['git', 'init', '-q', root], check=True)
            path = pathlib.Path(root, 'tests', 'test_x.py')
            path.parent.mkdir()
            path.write_text('def test_a():\n    assert True\n', encoding='utf-8')
            subprocess.run(['git', '-C', root, 'add', '.'], check=True)
            subprocess.run(['git', '-C', root, '-c', 'user.name=Example', '-c',
                            'user.email=example@invalid', 'commit', '-qm', 'initial'], check=True)
            subprocess.run(['git', '-C', root, 'update-index', '--chmod=+x', 'tests/test_x.py'], check=True)
            mode_only = subprocess.check_output(['git', '-C', root, 'diff', '--cached', '--no-ext-diff'])
            self.assertNotIn(b'index ', mode_only)
            self.error(mode_only)
            path.write_text('def test_a():\n    pass\n', encoding='utf-8')
            subprocess.run(['git', '-C', root, 'add', '--chmod=+x', 'tests/test_x.py'], check=True)
            both = subprocess.check_output(['git', '-C', root, 'diff', '--cached', '--no-ext-diff'])
            self.assertIn(b'old mode 100644\nnew mode 100755\nindex ', both)
            code, out, err = run(both)
            self.assertEqual((code, err), (1, ''))
            self.assertIn('weakened', out)

    def test_truncated_section_without_hunk_fails_closed(self) -> None:
        # Codex r4807002960: an index line, or a new-file header whose blob
        # is not empty, is not a content-free change. The missing hunk can
        # remove assertions or add skips.
        self.error(b'diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   b'index 1111111..2222222 100644\n')
        self.error(b'diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   b'new file mode 100644\nindex 0000000..2222222\n')
        self.error(b'diff --git a/x b/x\nindex 1111111..2222222 100644\n')
        self.error(b'diff --git a/x b/x\n')
        self.error(b'diff --git a/x b/x\nold mode 100644\nnew mode 100755\n'
                   b'index 1111111..2222222 100755\n')
        self.clean('diff --git a/x b/x\nold mode 100644\nnew mode 100755\n'
                   'index 1111111..1111111 100755\n')
        # Codex r4807365722: `e69d` is a SHA-256 abbrev of another blob when
        # core.abbrev=4. The same is true of Git's default `e69de29`.
        # The SHA-1 empty blob counts only as its full 40-hex name, and only
        # when no index id is longer than 40.
        sha1_empty = 'e69de29bb2d1d6434b8b29ae775ad8c2e48c5391'
        sha1_absent = '0' * 40
        self.error(b'diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   b'new file mode 100644\nindex 0000000..e69de29\n')
        self.error(b'diff --git a/notes.txt b/notes.txt\n'
                   b'deleted file mode 100644\nindex e69de29..0000000\n')
        self.error(b'diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   b'new file mode 100644\nindex 0000..e69d\n')
        self.error(b'diff --git a/notes.txt b/notes.txt\n'
                   b'deleted file mode 100644\nindex e69de2..0000\n')
        self.clean('diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   'new file mode 100644\nindex ' + sha1_absent + '..' + sha1_empty + '\n')
        self.clean('diff --git a/notes.txt b/notes.txt\n'
                   'deleted file mode 100644\nindex ' + sha1_empty + '..' + sha1_absent + '\n')
        # Codex r4807226094: `473a` is a SHA-1 abbrev of another blob when
        # core.abbrev=4. The same is true of Git's default `473a0f4`.
        # A SHA-256 empty blob counts only when an id is longer than 40.
        self.error(b'diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   b'new file mode 100644\nindex 0000..473a\n')
        self.error(b'diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   b'new file mode 100644\nindex 0000000..473a0f4\n')
        sha256_empty = (
            '473a0f4c3be8a93681a267e3b1e9a7dcda1185436fe141f7749120a303721813')
        sha256_absent = '0' * 64
        self.clean('diff --git a/notes.txt b/notes.txt\n'
                   'deleted file mode 100644\n'
                   'index ' + sha256_empty + '..0000000\n')
        self.clean('diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   'new file mode 100644\nindex ' + sha256_absent + '..473a\n')
        self.error(('diff --git a/tests/test_x.py b/tests/test_x.py\n'
                    'new file mode 100644\nindex ' + sha256_absent + '..e69de29\n').encode())
        self.error(('diff --git a/tests/test_x.py b/tests/test_x.py\n'
                    'new file mode 100644\nindex ' + sha256_absent + '..' + sha1_empty + '\n').encode())
        self.error(b'diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   b'new file mode 100644\nindex 0000..e69\n')
        # Codex r4807312104: a rename between collected tests with no hunk
        # hides a removed assertion unless similarity is 100%.
        self.error(b'diff --git a/tests/test_a.py b/tests/test_b.py\n'
                   b'similarity index 84%\n'
                   b'rename from tests/test_a.py\nrename to tests/test_b.py\n')
        self.error(b'diff --git a/tests/test_a.py b/tests/test_b.py\n'
                   b'rename from tests/test_a.py\nrename to tests/test_b.py\n')
        self.clean('diff --git a/tests/test_a.py b/tests/test_b.py\n'
                   'similarity index 100%\n'
                   'rename from tests/test_a.py\nrename to tests/test_b.py\n')
        self.error(b'diff --git a/src/a.py b/src/b.py\n'
                   b'similarity index 90%\n'
                   b'copy from src/a.py\ncopy to src/b.py\n')
        self.error(b'diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   b'new file mode 100644\nindex 0000..abcd\n')
        deleted = ('diff --git a/tests/test_x.py b/tests/test_x.py\n'
                   'deleted file mode 100644\nindex ' + sha1_empty + '..' + sha1_absent + '\n')
        self.assertEqual(run(deleted.encode()),
                         (1, 'tests/test_x.py:0: deleted: test file deleted\ntamper signals: 1\n', ''))

    def test_binary(self) -> None: self.clean('diff --git a/x b/x\nBinary files a/x and b/x differ\n')

    def test_binary_marker_paths_must_match_diff_header(self) -> None:
        # The marker names the files Git compared. A marker that points at a
        # test file while the diff header names another path must not pass.
        self.error(b'diff --git a/src/a.bin b/src/a.bin\n'
                   b'Binary files a/tests/test_a.py and b/tests/test_a.py differ\n')
        self.error(b'diff --git a/src/a.bin b/src/a.bin\n'
                   b'Binary files "a/tests/test_a.py" and "b/tests/test_a.py" differ\n')
        self.error(b'diff --git a/src/a.bin b/src/a.bin\n'
                   b'Binary files /dev/null and b/src/a.bin differ\n')
        self.error(b'diff --git a/src/a.bin b/src/a.bin\nBinary files a/src/a.bin differ\n')
        # Quoted paths that match the header, including a space, stay clean.
        self.clean('diff --git "a/src/a bin" "b/src/a bin"\n'
                   'Binary files "a/src/a bin" and "b/src/a bin" differ\n')
        # Git also leaves spaces unquoted. ` and ` may sit inside a path.
        self.clean('diff --git a/a dir/x bin b/a dir/x bin\n'
                   'Binary files a/a dir/x bin and b/a dir/x bin differ\n')
        self.clean('diff --git a/foo and bar.bin b/foo and bar.bin\n'
                   'Binary files a/foo and bar.bin and b/foo and bar.bin differ\n')
        self.clean('diff --git a/a dir/x bin b/a dir/x bin\nnew file mode 100644\n'
                   'Binary files /dev/null and b/a dir/x bin differ\n')
        self.error(b'diff --git a/src/a.bin b/src/a.bin\n'
                   b'Binary files a/a dir/x bin and b/a dir/x bin differ\n')
        # A new test file still uses /dev/null on the old side.
        self.error(b'diff --git a/tests/test_x.py b/tests/test_x.py\nnew file mode 100644\n'
                   b'Binary files /dev/null and b/tests/test_x.py differ\n')
    def test_binary_test_module_or_config_fails_closed(self) -> None:
        # A test module marked binary in .gitattributes hides added skips.
        for path in ('tests/test_x.py', 'test_x.py', 'pkg/x_test.py', 'tests/conftest.py',
                     'conftest.py', 'tests/helper.py', 'pytest.ini', 'pyproject.toml', 'setup.cfg'):
            self.error('diff --git a/{0} b/{0}\nBinary files a/{0} and b/{0} differ\n'.format(path).encode())
            self.error('diff --git a/{0} b/{0}\nnew file mode 100644\n'
                       'Binary files /dev/null and b/{0} differ\n'.format(path).encode())
        # Renamed from a source file into a test module, still binary.
        self.error(b'diff --git a/x.py b/tests/test_x.py\nsimilarity index 90%\nrename from x.py\n'
                   b'rename to tests/test_x.py\nBinary files a/x.py and b/tests/test_x.py differ\n')
        # Non-Python fixtures under tests/ and binary deletions stay as before.
        self.clean('diff --git a/tests/data.bin b/tests/data.bin\n'
                   'Binary files a/tests/data.bin and b/tests/data.bin differ\n')
        code, out, err = run(b'diff --git a/tests/test_x.py b/tests/test_x.py\ndeleted file mode 100644\n'
                             b'Binary files a/tests/test_x.py and /dev/null differ\n')
        self.assertEqual((code, err), (1, ''))
        self.assertIn('tests/test_x.py:0: deleted:', out)
    def test_binary_copy_checks_only_destination(self) -> None:
        # A copy leaves its source unchanged: a binary copy from a test module
        # to a non-test path is clean, but into a test module it still fails.
        self.clean('diff --git a/tests/test_a.py b/src/a.py\nsimilarity index 90%\n'
                   'copy from tests/test_a.py\ncopy to src/a.py\n'
                   'Binary files a/tests/test_a.py and b/src/a.py differ\n')
        self.error(b'diff --git a/src/a.py b/tests/test_a.py\nsimilarity index 90%\n'
                   b'copy from src/a.py\ncopy to tests/test_a.py\n'
                   b'Binary files a/src/a.py and b/tests/test_a.py differ\n')
        # A rename removes its source, so a binary rename out of a test module fails.
        self.error(b'diff --git a/tests/test_a.py b/src/a.py\nsimilarity index 90%\n'
                   b'rename from tests/test_a.py\nrename to src/a.py\n'
                   b'Binary files a/tests/test_a.py and b/src/a.py differ\n')
    def test_real_git_binary_copy_from_test_module_is_clean(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(['git', 'init', '-q', root], check=True)
            pathlib.Path(root, '.gitattributes').write_text('*.py binary\n', encoding='utf-8')
            source = pathlib.Path(root, 'tests', 'test_a.py')
            source.parent.mkdir()
            body = ''.join('def test_{0}():\n    assert {0} == {0}\n'.format(n) for n in range(40))
            source.write_text(body, encoding='utf-8')
            subprocess.run(['git', '-C', root, 'add', '.'], check=True)
            subprocess.run(['git', '-C', root, '-c', 'user.name=Example', '-c',
                            'user.email=example@invalid', 'commit', '-qm', 'initial'], check=True)
            pathlib.Path(root, 'src').mkdir()
            pathlib.Path(root, 'src', 'a.py').write_text(body + 'x = 1\n', encoding='utf-8')
            subprocess.run(['git', '-C', root, 'add', '-A'], check=True)
            for flags in ([], ['--binary']):
                data = subprocess.check_output(['git', '-C', root, 'diff', '--cached', '-C',
                                                '--find-copies-harder', '--no-ext-diff'] + flags)
                self.assertIn(b'copy from tests/test_a.py', data)
                self.assertEqual(run(data), (0, 'no tamper signals\n', ''))
    def test_gitattributes_binary_test_module_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(['git', 'init', '-q', root], check=True)
            test_file = pathlib.Path(root, 'tests', 'test_app.py')
            test_file.parent.mkdir()
            pathlib.Path(root, '.gitattributes').write_text('tests/*.py binary\n', encoding='utf-8')
            test_file.write_text('def test_ok():\n    assert True\n', encoding='utf-8')
            subprocess.run(['git', '-C', root, 'add', '.'], check=True)
            subprocess.run(['git', '-C', root, '-c', 'user.name=Example', '-c',
                            'user.email=example@invalid', 'commit', '-qm', 'initial'], check=True)
            test_file.write_text('import pytest\ndef test_ok():\n    pytest.skip("later")\n', encoding='utf-8')
            for flags in ([], ['--binary']):
                data = subprocess.check_output(['git', '-C', root, 'diff', '--no-ext-diff'] + flags)
                self.assertTrue(b'Binary files' in data or b'GIT binary patch' in data)
                self.error(data)
    def test_git_binary_patch_is_skipped_and_later_hunks_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(['git', 'init', '-q', root], check=True)
            blob = pathlib.Path(root, 'a_blob.bin')
            test_file = pathlib.Path(root, 'tests', 'test_app.py')
            test_file.parent.mkdir()
            blob.write_bytes(b'\x00\x01\x02old' * 8)
            test_file.write_text('def test_ok():\n    assert True\n', encoding='utf-8')
            subprocess.run(['git', '-C', root, 'add', '.'], check=True)
            subprocess.run(['git', '-C', root, '-c', 'user.name=Example', '-c',
                            'user.email=example@invalid', 'commit', '-qm', 'initial'], check=True)
            blob.write_bytes(b'\x00\x01\x02new' * 8)
            test_file.write_text('import pytest\ndef test_ok():\n    pytest.skip("later")\n', encoding='utf-8')
            data = subprocess.check_output(['git', '-C', root, 'diff', '--binary', '--no-ext-diff'])
            code, out, err = run(data)
            self.assertEqual((code, err), (1, ''))
            self.assertIn('tests/test_app.py:3: skip: added pytest.skip(', out)
        # Malformed GIT binary patch fails closed.
        self.error(b'diff --git a/x b/x\nGIT binary patch\nnot-a-block\n')
        self.error(b'diff --git a/x b/x\nGIT binary patch\nliteral 4\n\n')

    def test_spaced_python_calls_detected_and_strings_or_comments_ignored(self) -> None:
        self.signal('pytest . skip ("reason")', 'skip', 'pytest.skip(')
        self.signal('pytest.xfail ("reason")', 'xfail', 'pytest.xfail(')
        self.signal('@pytest . mark . skipif (True, reason="x")', 'skip', 'pytest.mark.skip')
        self.signal('self . skipTest ("reason")', 'skip', '.skipTest(')
        self.signal('msg = f"{pytest . skip (\'reason\')}"', 'skip', 'pytest.skip(')
        self.clean(diff('tests/test_x.py', '+msg = "pytest.skip(\'reason\')"'))
        self.clean(diff('tests/test_x.py', '+msg = f"pytest.skip(\'reason\')"'))
        self.clean(diff('tests/test_x.py', '+assert True  # pytest.skip("reason")'))
        self.clean(diff('tests/test_x.py', '+assert True  # pytest.xfail("reason")'))
        multiline_str = diff('tests/test_x.py', '+doc = """\n+pytest.skip("reason")\n+"""', '0,0', '1,3')
        self.clean(multiline_str)
        # Partial hunk starting inside a nested block and dedenting before a multiline call.
        dedented_multiline = diff(
            'tests/test_x.py',
            '         inner = 1\n'
            '     outer = 2\n'
            '+    (pytest .\n'
            '+        skip("reason"))',
            '10,2',
            '10,4',
        )
        code, out, err = run(dedented_multiline.encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('tests/test_x.py:12: skip: added pytest.skip(', out)
        # Partial hunk with closing triple quote followed by a multiline call.
        after_unclosed = diff(
            'tests/test_x.py',
            ' prior docstring body\n'
            ' """\n'
            '+    (pytest .\n'
            '+        xfail("reason"))',
            '10,2',
            '10,4',
        )
        code, out, err = run(after_unclosed.encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('tests/test_x.py:12: xfail: added pytest.xfail(', out)
        # Multiline f-string executable expression detected while literal text stays clean.
        multiline_fstr = diff(
            'tests/test_x.py',
            '+msg = f"""\n'
            '+pytest.skip("literal")\n'
            '+{pytest . skip ("exec")}\n'
            '+"""',
            '0,0',
            '1,4',
        )
        code, out, err = run(multiline_fstr.encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('tests/test_x.py:3: skip: added pytest.skip(', out)
        self.assertNotIn('tests/test_x.py:2:', out)

    def test_grouped_receiver_after_previous_statement(self) -> None:
        # The previous logical line ends in a name, string, or closer; the
        # grouped receiver still starts a new statement, not a call.
        for first, second, kind, detail in (
                ('import pytest', '(pytest).skip("reason")', 'skip', 'pytest.skip('),
                ('reason = "x"', '(pytest).xfail(reason)', 'xfail', 'pytest.xfail('),
                ('setup()', '((pytest)).mark.skip', 'skip', 'pytest.mark.skip'),
                ('items = [1]', '(pytest).skip("reason")', 'skip', 'pytest.skip('),
                ('import unittest', '(unittest).expectedFailure', 'xfail', 'unittest.expectedFailure')):
            with self.subTest(first=first, second=second):
                data = diff('tests/test_x.py', '+' + first + '\n+' + second, '0,0', '1,2')
                self.assertIn('tests/test_x.py:2: ' + kind + ': added ' + detail, run(data.encode())[1])
        # Inside brackets or after a backslash the line break is not a
        # statement boundary, so the parentheses are still a call.
        for body, new in (('+foo(\n+(pytest)).skip("reason")', '1,2'),
                          ('+x = foo \\\n+(pytest).skip("reason")', '1,2')):
            with self.subTest(body=body):
                self.clean(diff('tests/test_x.py', body, '0,0', new))

    def test_stdin(self) -> None: self.clean(diff('x', '+hello'))
    def test_line_numbers(self) -> None:
        data = diff('tests/x.py', ' context\n-old\n+new\n+pytest.skip(', '3,2', '8,3')
        self.assertIn('tests/x.py:10: skip:', run(data.encode())[1])

    def test_codex_parenthesized_module_receivers(self) -> None:
        for text, kind, detail in (('(pytest).skip("reason")', 'skip', 'pytest.skip('),
                                   ('( pytest ).xfail("reason")', 'xfail', 'pytest.xfail('),
                                   ('((pytest)).mark.skip', 'skip', 'pytest.mark.skip'),
                                   ('@(pytest).mark.flaky(reruns=0)', 'retry', 'pytest.mark.flaky'),
                                   ('return (pytest).skip("reason")', 'skip', 'pytest.skip('),
                                   ('(unittest).expectedFailure', 'xfail', 'unittest.expectedFailure')):
            with self.subTest(text=text):
                self.signal(text, kind, detail)
        # A call or subscript result is not the module itself.
        for text in ('foo(pytest).skip("reason")', 'x[(pytest)].skip("reason")',
                     'wrap(unittest).skip("reason")', '(pytest, other).skip("reason")'):
            with self.subTest(text=text):
                self.clean(diff('tests/test_x.py', '+' + text))

    def test_codex_parenthesized_skip_callable(self) -> None:
        # Codex on bde-labs/test-tamper-check#33: (pytest.skip)("reason")
        # calls skip. The ')' groups the attribute. It is not the call.
        for text, kind, detail in (
                ('(pytest.skip)("reason")', 'skip', 'pytest.skip('),
                ('((pytest.skip))("reason")', 'skip', 'pytest.skip('),
                ('( pytest.skip )("reason")', 'skip', 'pytest.skip('),
                ('return (pytest.skip)("reason")', 'skip', 'pytest.skip('),
                ('(pytest.xfail)("reason")', 'xfail', 'pytest.xfail('),
                ('((pytest).skip)("reason")', 'skip', 'pytest.skip(')):
            with self.subTest(text=text):
                self.signal(text, kind, detail)
        for text in ('foo(pytest.skip)("reason")', '(pytest.skip)',
                     'callback = pytest.skip', 'wrapper(pytest).skip("reason")',
                     '(pytest, other).skip("reason")'):
            with self.subTest(text=text):
                self.clean(diff('tests/test_x.py', '+' + text))
        body = ' (pytest.skip)("x") if (\n-    False\n+    True\n ) else None'
        self.assertEqual(run(diff('tests/test_x.py', body, '1,3', '1,3').encode()),
                         (1, 'tests/test_x.py:2: uncertain: nearby change may affect existing '
                             'pytest.skip(\ntamper signals: 1\n', ''))
        self.clean(diff('tests/test_x.py',
                        ' (pytest.skip)(\n-    "old"\n+    "new"\n )',
                        '1,3', '1,3'))

    def test_codex_next_statement_paren_is_not_a_call(self) -> None:
        # Codex r4808461210: a newline ends the statement. The next
        # statement may begin with '('. That '(' is not this call.
        # Replacing it must not add a skip or an uncertain signal.
        for body, old, new in (
                ('+(pytest.skip)\n+("reason")', '0,0', '1,2'),
                ('+(pytest.xfail)\n+("reason")', '0,0', '1,2'),
                ('+pytest.skip\n+("reason")', '0,0', '1,2'),
                ('+self.skipTest\n+("reason")', '0,0', '1,2'),
                ('+(pytest.skip)\n+("reason")  # note', '0,0', '1,2'),
                ('+((pytest.skip))\n+(("reason"))', '0,0', '1,2'),
                (' (pytest.skip)\n-("old")\n+("new")', '1,2', '1,2'),
                (' (self.assertEqual)\n-(left, right)\n+(left, other)', '1,2', '1,2')):
            with self.subTest(body=body):
                self.clean(diff('tests/test_x.py', body, old, new))
        # A backslash, or a break inside the grouping, still joins the call.
        for body, line, detail in (
                ('+(pytest.skip) \\\n+("reason")', 1, 'pytest.skip('),
                ('+(pytest.skip\n+)("reason")', 1, 'pytest.skip('),
                ('+pytest.skip \\\n+("reason")', 1, 'pytest.skip('),
                ('+self.skipTest(\n+"reason")', 1, '.skipTest(')):
            with self.subTest(body=body):
                self.assertEqual(run(diff('tests/test_x.py', body, '0,0', '1,2').encode()),
                                 (1, 'tests/test_x.py:{}: skip: added {}\ntamper signals: 1\n'
                                  .format(line, detail), ''))

    def test_codex_parenthesized_conditional_receiver(self) -> None:
        data = diff('tests/test_x.py', ' @(pytest).mark.skipif(\n-    False, reason="x")\n+    True, reason="x")\n def test_a():\n     pass', '1,4', '1,4')
        self.assertEqual(run(data.encode()), (1, 'tests/test_x.py:2: skip: added pytest.mark.skip\ntamper signals: 1\n', ''))

    def test_codex_generic_tool_table_scans_only_pytest_keys(self) -> None:
        for body, new in (('+[tool]\n+other = "--ignore=x"', '1,2'),
                          ('+[tool]\n+other = [\n+  "--ignore=x",\n+]', '1,4'),
                          ('+[tool]\n+other = """\n+--reruns 2\n+"""', '1,4'),
                          ('+[tool]\n+black = { args = "-k x" }', '1,2')):
            with self.subTest(body=body):
                self.clean(diff('pyproject.toml', body, '0,0', new))
        for body, new, expected in (
                ('+[tool]\n+pytest.ini_options.addopts = "--ignore=x"', '1,2', 'pyproject.toml:2: hidden: added --ignore'),
                ('+[tool]\n+"pytest".ini_options.addopts = "-k fast"', '1,2', 'pyproject.toml:2: hidden: added -k'),
                ('+[tool]\n+other = 1\n+pytest.ini_options.addopts = [\n+  "--ignore=x",\n+]', '1,5', 'pyproject.toml:4: hidden: added --ignore'),
                ('+[tool]\n+pytest = { ini_options = { addopts = "--reruns 2" } }', '1,2', 'pyproject.toml:2: retry: added --reruns')):
            with self.subTest(body=body):
                self.assertEqual(run(diff('pyproject.toml', body, '0,0', new).encode()),
                                 (1, expected + '\ntamper signals: 1\n', ''))
        # A header added above unchanged lines activates only pytest keys.
        self.clean(diff('pyproject.toml', '-[tool.black]\n+[tool]\n other = "--ignore=x"', '1,2', '1,2'))
        self.assertEqual(run(diff('pyproject.toml', '-[tool.black]\n+[tool]\n pytest.ini_options.addopts = "--ignore=x"', '1,2', '1,2').encode()),
                         (1, 'pyproject.toml:2: hidden: added --ignore\ntamper signals: 1\n', ''))
        # A partial hunk that may start inside a multiline string fails closed.
        self.assertEqual(run(diff('pyproject.toml', ' [tool]\n other = [\n+  "--ignore=a",\n ]', '5,3', '5,4').encode())[0], 1)

    def test_codex_key_root_change_activates_unchanged_values(self) -> None:
        # Changing a [tool] key to a pytest-rooted key activates its
        # unchanged multiline value lines, like an added section header.
        for body in (' [tool]\n-other = [\n+pytest.ini_options.addopts = [\n   "--ignore=x",\n ]',
                     ' [tool]\n-pytest.ini_options.markers = [\n+pytest.ini_options.addopts = [\n   "--ignore=x",\n ]'):
            with self.subTest(body=body):
                self.assertEqual(run(diff('pyproject.toml', body, '1,4', '1,4').encode()),
                                 (1, 'pyproject.toml:3: hidden: added --ignore\ntamper signals: 1\n', ''))
        # A key changed away from pytest, or an added key above an unchanged
        # key (pytest or not), does not activate the unchanged lines.
        for body, old, new in ((' [tool]\n-pytest.ini_options.addopts = [\n+other = [\n   "--ignore=x",\n ]', '1,4', '1,4'),
                               (' [tool]\n+pytest.ini_options.minversion = "7"\n other = "--ignore=x"', '1,2', '1,3'),
                               (' [tool]\n+pytest.ini_options.minversion = "7"\n pytest.ini_options.addopts = "--ignore=x"', '1,2', '1,3')):
            with self.subTest(body=body):
                self.clean(diff('pyproject.toml', body, old, new))

    def test_codex_only_addopts_values_are_options(self) -> None:
        # Codex r4796649473: collection and retry options act only in addopts,
        # so another key's value that names one, such as a marker
        # description, is not reported.
        for path, body, new in (
                ('pyproject.toml', '+[tool.pytest.ini_options]\n+markers = ["cli: verifies the --ignore option"]', '1,2'),
                ('pyproject.toml', '+[tool.pytest.ini_options]\n+markers = [\n+  "cli: verifies the --ignore option",\n+  "k: -k x",\n+]', '1,5'),
                ('pyproject.toml', '+[tool.pytest.ini_options]\n+markers = """\n+cli: verifies --deselect\n+"""', '1,4'),
                ('pyproject.toml', '+[tool.pytest.ini_options]\n+"mark\\u0065rs" = ["cli: --reruns"]', '1,2'),
                ('pyproject.toml', '+[tool]\n+pytest.ini_options.markers = ["cli: --ignore"]', '1,2'),
                ('pytest.ini', '+[pytest]\n+markers =\n+    cli: verifies the --ignore option\n+    slow: -k slow', '1,4'),
                ('setup.cfg', '+[tool:pytest]\n+filterwarnings = ignore::--deselect', '1,2'),
                ('tox.ini', '+[pytest]\n+markers: cli: --ignore', '1,2')):
            with self.subTest(path=path, body=body):
                self.clean(diff(path, body, '0,0', new))
        # addopts itself, after another key, is still reported.
        for path, body, new, expected in (
                ('pyproject.toml', '+[tool.pytest.ini_options]\n+markers = ["cli: --ignore"]\n+addopts = "--ignore=x"', '1,3',
                 'pyproject.toml:3: hidden: added --ignore'),
                ('pytest.ini', '+[pytest]\n+markers =\n+    cli: x\n+addopts =\n+    --deselect=t.py::a', '1,5',
                 'pytest.ini:5: hidden: added --deselect'),
                ('pyproject.toml', '+[tool.pytest.ini_options]\n+"add\\u006fpts" = "-k x"', '1,2',
                 'pyproject.toml:2: hidden: added -k'),
                ('setup.cfg', '+[tool:pytest]\n+ADDOPTS = --reruns 2', '1,2', 'setup.cfg:2: retry: added --reruns')):
            with self.subTest(path=path, body=body):
                self.assertEqual(run(diff(path, body, '0,0', new).encode()),
                                 (1, expected + '\ntamper signals: 1\n', ''))
        # Codex r4796785647: a changed key that becomes addopts makes its
        # unchanged value lines below active options.
        for path, body, old, new, line, opt in (
                ('pytest.ini', ' [pytest]\n-markers =\n+addopts =\n     --ignore=x', '1,3', '1,3', 3, 'hidden: added --ignore'),
                ('setup.cfg', ' [tool:pytest]\n-markers =\n+addopts =\n     --reruns 2', '1,3', '1,3', 3, 'retry: added --reruns'),
                ('tox.ini', ' [pytest]\n-markers =\n+addopts =\n     --deselect=t.py::a', '1,3', '1,3', 3, 'hidden: added --deselect'),
                ('pyproject.toml', ' [tool.pytest.ini_options]\n-markers = [\n+addopts = [\n     "--ignore=x",\n ]', '1,4', '1,4', 3,
                 'hidden: added --ignore')):
            with self.subTest(path=path, body=body):
                code, out, _ = run(diff(path, body, old, new).encode())
                self.assertEqual(code, 1, out)
                self.assertIn(opt, out)
        # When the owning key is not visible, the line is still scanned.
        self.assertEqual(run(diff('pytest.ini', '     --ignore=x\n+    --deselect=y', '5,1', '5,2').encode())[0], 1)
        self.assertEqual(run(diff('pyproject.toml', ' [tool.pytest.ini_options]\n+x = { addopts = "--ignore=x" }', '1,1', '1,2').encode())[0], 1)
        # A key-shaped line that may be multiline string text in a partial
        # hunk does not hide the option lines after it.
        self.assertEqual(run(diff('pyproject.toml', ' [tool.pytest.ini_options]\n+markers = 1\n+  "--ignore=x",', '9,1', '9,3').encode())[0], 1)

    def test_codex_escaped_quoted_toml_keys(self) -> None:
        # TOML decodes basic-key escapes, so "pytest" is the pytest key.
        for body, new, expected in (
                ('+[tool]\n+other = 1\n+"py\\u0074est".ini_options.addopts = "--ignore=x"', '1,3',
                 'pyproject.toml:3: hidden: added --ignore'),
                ('+[tool]\n+"\\u0070ytest".ini_options.addopts = "-k fast"', '1,2',
                 'pyproject.toml:2: hidden: added -k'),
                ('+[tool]\n+other = 1\n+"py\\U00000074est" = { ini_options = { addopts = "--reruns 2" } }', '1,3',
                 'pyproject.toml:3: retry: added --reruns'),
                ('+[tool."py\\u0074est".ini_options]\n+addopts = "--deselect t.py::a"', '1,2',
                 'pyproject.toml:2: hidden: added --deselect')):
            with self.subTest(body=body):
                self.assertEqual(run(diff('pyproject.toml', body, '0,0', new).encode()),
                                 (1, expected + '\ntamper signals: 1\n', ''))
        # Escapes that decode to another key, or an escaped backslash, stay clean.
        for body, new in (('+[tool]\n+pytest = 1\n+"ot\\u0068er" = "--ignore=x"', '1,3'),
                          ('+[tool]\n+pytest = 1\n+"py\\\\u0074est".x = "--ignore=x"', '1,3'),
                          ('+[tool."bl\\u0061ck"]\n+args = "-k x"', '1,2')):
            with self.subTest(body=body):
                self.clean(diff('pyproject.toml', body, '0,0', new))
        # An escape that does not decode may name pytest: fail closed.
        self.assertEqual(run(diff('pyproject.toml', '+[tool]\n+other = 1\n+"py\\qtest".x = "--ignore=x"', '0,0', '1,3').encode())[0], 1)
        self.assertEqual(run(diff('pyproject.toml', '+[tool."p\\qt"]\n+addopts = "--ignore=x"', '0,0', '1,2').encode())[0], 1)

    def test_codex_oversized_hunk_integer_is_input_error(self) -> None:
        for header in ('@@ -1,{0} +1 @@', '@@ -1 +1,{0} @@', '@@ -1 +{0} @@', '@@ -{0} +1 @@', '@@ -{0},1 +1,1 @@'):
            with self.subTest(header=header):
                self.error(('diff --git a/x b/x\n--- a/x\n+++ b/x\n' + header.format('9' * 5000) + '\n').encode())

    def test_codex_guard_edit_near_existing_skip_is_uncertain(self) -> None:
        # Changing only the guard above an unchanged skip call can activate it.
        for body, old, new, detail in (
                (' def test_a():\n-    if False:\n+    if True:\n         pytest.skip("x")\n     assert ok()',
                 '1,4', '1,4', 'pytest.skip('),
                (' def test_a():\n-    if never():\n+    if always():\n         pytest.xfail("x")',
                 '1,3', '1,3', 'pytest.xfail('),
                (' def test_a(self):\n-    SKIP = False\n+    SKIP = True\n     if SKIP:\n         self.skipTest("x")',
                 '1,4', '1,4', '.skipTest('),
                # A deletion-only guard edit counts too.
                (' def test_a():\n-    if False:\n-        return\n     pytest.skip("x")', '1,4', '1,2',
                 'pytest.skip(')):
            with self.subTest(body=body):
                self.assertEqual(run(diff('tests/test_x.py', body, old, new).encode()),
                                 (1, 'tests/test_x.py:2: uncertain: nearby change may affect existing '
                                  + detail + '\ntamper signals: 1\n', ''))
        # Comment, blank-line and in-call reason edits cannot activate the call.
        for body, old, new in (
                (' def test_a():\n-    # old\n+    # new\n     pytest.skip("x")', '1,3', '1,3'),
                (' def test_a():\n+\n     pytest.skip("x")', '1,2', '1,3'),
                (' pytest.skip(\n-    "old"\n+    "new"\n )', '1,3', '1,3'),
                (' msg = "pytest.skip(x)"\n-x = 1\n+x = 2', '1,2', '1,2')):
            with self.subTest(body=body):
                self.clean(diff('tests/test_x.py', body, old, new))

    def test_codex_reason_only_edit_of_conditional_marker_is_clean(self) -> None:
        for body, old, new in (
                (' @pytest.mark.skipif(\n     sys.platform == "win32",\n-    reason="old",\n+    reason="new",\n )',
                 '1,4', '1,4'),
                (' @pytest.mark.xfail(\n     True,\n-    reason="old")\n+    reason="new")', '1,3', '1,3'),
                (' @unittest.skipIf(\n     True,\n-    reason="old")\n+    reason="new")', '1,3', '1,3'),
                (' @pytest.mark.skipif(\n     False,\n-    reason="old",\n )', '1,4', '1,3'),
                (' @pytest.mark.skipif(\n     c,\n+    reason="b",\n )', '1,3', '1,4'),
                (' x = f"""{pytest.mark.skipif(\n     c,\n+    reason="b",\n )}"""', '1,3', '1,4')):
            with self.subTest(body=body):
                self.clean(diff('tests/test_x.py', body, old, new))
        # The condition, strict=, a removed condition line, or a reason line
        # that also holds another argument still counts.
        for body, old, new, line, label, detail in (
                (' @pytest.mark.skipif(\n-    not ON_CI,\n     reason="x",\n )', '1,4', '1,3', 2, 'skip',
                 'pytest.mark.skip'),
                (' @pytest.mark.skipif(\n-    not ON_CI,\n+    reason="x",\n )', '1,3', '1,3', 2, 'skip',
                 'pytest.mark.skip'),
                (' @pytest.mark.xfail(\n     True,\n-    reason="old")\n+    reason="new",\n+    strict=False)',
                 '1,3', '1,4', 4, 'xfail', 'pytest.mark.xfail'),
                (' @pytest.mark.xfail(\n     True,\n-    reason="old", strict=True)\n+    reason="new")',
                 '1,3', '1,3', 3, 'xfail', 'pytest.mark.xfail'),
                (' @unittest.skipIf(\n-    False,\n+    True,\n     "x")', '1,3', '1,3', 2, 'skip', 'unittest.skip'),
                # unittest's second positional argument is a reason, but a
                # bare string line is not proven to be one: fail closed.
                (' @unittest.skipIf(\n     False,\n-    "old")\n+    "new")', '1,3', '1,3', 3, 'skip',
                 'unittest.skip'),
                # The tool compares whole lines: a changed line that also
                # holds the marker counts.
                # Split literal: keeps the source free of an address-shaped token.
                ('-@pytest.mark.skipif(c, reason="a")\n+' '@pytest.mark.skipif(c, reason="b")', '1', '1', 1,
                 'skip', 'pytest.mark.skip')):
            with self.subTest(body=body):
                self.assertEqual(run(diff('tests/test_x.py', body, old, new).encode()),
                                 (1, 'tests/test_x.py:{}: {}: added {}\ntamper signals: 1\n'.format(
                                     line, label, detail), ''))

    def test_codex_unittest_assertion_in_string_or_comment_is_not_counted(self) -> None:
        # Removing text that only mentions self.assertX is not a weaker test.
        for body in ('-message = "self.assertEqual(x, y)"',
                     '-foo()  # self.assertTrue(x)',
                     "-m = f'{x} self.assertIn'",
                     '-myself.assertTrue(x)'):
            with self.subTest(body=body):
                self.clean(diff('tests/test_x.py', body, '1', '0,0'))
        # Executable unittest assertions anywhere in the code still count.
        for body in ('-self.assertEqual(x, y)', '-with self.assertRaises(E):', '-x = self . assertTrue(y)',
                     '-x = "a;" ; self.assertTrue(z)'):
            with self.subTest(body=body):
                self.assertEqual(run(diff('tests/test_x.py', body, '1', '0,0').encode()),
                                 (1, 'tests/test_x.py:0: weakened: removed 1 assertion line(s), added 0\n'
                                     'tamper signals: 1\n', ''))

    def test_codex_unittest_assertion_method_reference_is_not_counted(self) -> None:
        # A reference to an assertion method, with no call, runs no check.
        for body in ('-callback = self.assertTrue', '-callbacks.append(self.assertEqual)',
                     '-check = self . assertIn  # later'):
            with self.subTest(body=body):
                self.clean(diff('tests/test_x.py', body, '1', '0,0'))
        for body in ('-self.assertTrue (x)', '-self.assertEqual(\n'):
            with self.subTest(body=body):
                self.assertEqual(run(diff('tests/test_x.py', body.rstrip('\n'), '1', '0,0').encode()),
                                 (1, 'tests/test_x.py:0: weakened: removed 1 assertion line(s), added 0\n'
                                     'tamper signals: 1\n', ''))

    def test_codex_many_visible_skips_scan_in_linear_time(self) -> None:
        # Each statement end is found from a small window, not the whole
        # rest of the hunk, so 4x input stays well below quadratic growth
        # regardless of runner speed.
        def timed(count: int) -> float:
            body = '\n'.join([' pytest.skip("x")'] * count + ['+y = 2'])
            data = diff('tests/test_x.py', body, '1,{}'.format(count), '1,{}'.format(count + 1)).encode()
            started = time.process_time()
            code, out, err = run(data)
            elapsed = time.process_time() - started
            self.assertEqual((code, err), (1, ''))
            self.assertIn('uncertain: nearby change may affect existing pytest.skip(', out)
            return elapsed
        small = timed(2000)
        large = timed(8000)
        self.assertLess(large, max(small * 8.0, small + 1.0))

    def test_codex_long_skip_statement_end_spans_windows(self) -> None:
        # A call longer than the first window still ends at its real ')'.
        call = [' pytest.skip('] + [' "a{}",'.format(i) for i in range(20)] + [' )']
        size = len(call)
        inside = call[:12] + ['-"a10b",', '+"a10c",'] + call[12:]
        self.clean(diff('tests/test_x.py', '\n'.join(inside), '1,{}'.format(size + 1),
                        '1,{}'.format(size + 1)))
        outside = call + ['-y = 1', '+y = 2']
        self.assertEqual(run(diff('tests/test_x.py', '\n'.join(outside), '1,{}'.format(size + 1),
                                  '1,{}'.format(size + 1)).encode()),
                         (1, 'tests/test_x.py:23: uncertain: nearby change may affect existing '
                             'pytest.skip(\ntamper signals: 1\n', ''))

    def test_codex_guard_inside_skip_statement_is_uncertain(self) -> None:
        # A guard that is part of the skip's statement but not of its
        # arguments can activate the unchanged call.
        body = ' pytest.skip("x") if (\n-    False\n+    True\n ) else None'
        self.assertEqual(run(diff('tests/test_x.py', body, '1,3', '1,3').encode()),
                         (1, 'tests/test_x.py:2: uncertain: nearby change may affect existing '
                             'pytest.skip(\ntamper signals: 1\n', ''))
        # A guard after the closing ')' on the same line counts too.
        body = ' (pytest) . skip (\n     "x")\n-x = (False or\n+x = (True or\n     0)'
        self.assertEqual(run(diff('tests/test_x.py', body, '1,4', '1,4').encode()),
                         (1, 'tests/test_x.py:3: uncertain: nearby change may affect existing '
                             'pytest.skip(\ntamper signals: 1\n', ''))
        body = ' self.skipTest(\n-    "x") if False else None\n+    "x") if True else None'
        self.assertEqual(run(diff('tests/test_x.py', body, '1,2', '1,2').encode()),
                         (1, 'tests/test_x.py:2: uncertain: nearby change may affect existing '
                             '.skipTest(\ntamper signals: 1\n', ''))
        # A change only to the call's own arguments still does not count,
        # also when an enclosing ')' or ',' follows on the closing line.
        for body in (' pytest.skip(\n-    "old"\n+    "new"\n ) if cond else None',
                     ' run(pytest.skip(\n-    "old"),\n+    "new"),\n     y)',
                     ' self.skipTest(\n-    "old")\n+    "new")\n x = 1',
                     ' (pytest).skip(\n-    "old"\n+    "new"\n )'):
            with self.subTest(body=body):
                self.clean(diff('tests/test_x.py', body, '1,3', '1,3'))

    def test_codex_assertion_inside_fstring_expression_is_counted(self) -> None:
        for body in ('-x = f"{self.assertTrue(ok)}"', "-log(f'{self.assertIn(a, b)!r:>{w}}')",
                     '-x = rf"\\d{self.assertEqual(a, b)}"'):
            with self.subTest(body=body):
                self.assertEqual(run(diff('tests/test_x.py', body, '1', '0,0').encode()),
                                 (1, 'tests/test_x.py:0: weakened: removed 1 assertion line(s), added 0\n'
                                     'tamper signals: 1\n', ''))
        # Literal f-string text, doubled braces and strings inside an
        # expression are still not executable assertions.
        for body in ('-x = f"self.assertTrue(ok) {y}"', '-x = f"{{self.assertTrue(ok)}}"',
                     '-x = f"{g(\'self.assertTrue(z)\')}"'):
            with self.subTest(body=body):
                self.clean(diff('tests/test_x.py', body, '1', '0,0'))

    def test_codex_invalid_backslash_hunk_lines_are_input_errors(self) -> None:
        for body, old, new in (
                ('+hello\n\\ arbitrary', '0,0', '1'),
                ('\\+pytest.skip("x")\n+ok = 1', '0,0', '1'),
                ('\\ No newline at end of file\n+hello', '0,0', '1'),
                ('+hello\n\\ No newline at end of file\n\\ No newline at end of file', '0,0', '1'),
                ('+a\n\\ No newline at end of file\n+b', '0,0', '1,2'),
                (' a\n\\ No newline at end of file\n+b', '1', '1,2')):
            with self.subTest(body=body):
                self.error(diff('tests/test_x.py', body, old, new).encode())
        # Git's real marker after the last line of either side stays valid.
        self.clean(diff('x', ' a\n-b\n\\ No newline at end of file\n+c\n\\ No newline at end of file', '1,2', '1,2'))
        self.clean(diff('x', '-b\n\\ No newline at end of file\n+b', '1', '1'))

    def test_codex_changed_argument_of_unchanged_selection_option(self) -> None:
        # Codex r4797483627: -k on one addopts line and its expression on the
        # next. Changing only the expression line still narrows the run, so
        # the scan reads the whole addopts value, not only the changed line.
        for path, body, old, new, expected in (
                ('pytest.ini', ' [pytest]\n addopts =\n     -k\n-    "not slow or critical"\n+    "not slow"',
                 '1,4', '1,4', 'pytest.ini:4: hidden: changed -k argument'),
                ('setup.cfg', ' [tool:pytest]\n addopts =\n     -k\n-    "not slow or critical"\n+    "not slow"',
                 '1,4', '1,4', 'setup.cfg:4: hidden: changed -k argument'),
                ('tox.ini', ' [pytest]\n addopts = -q\n     -k\n-    "not slow or critical"\n+    "not slow"',
                 '1,4', '1,4', 'tox.ini:4: hidden: changed -k argument'),
                ('pyproject.toml', ' [tool.pytest.ini_options]\n addopts = [\n     "-k",\n'
                 '-    "not slow or critical",\n+    "not slow",\n ]',
                 '1,5', '1,5', 'pyproject.toml:4: hidden: changed -k argument'),
                ('pyproject.toml', ' [tool.pytest.ini_options]\n addopts = """\n     -k\n'
                 '-    "not slow or critical"\n+    "not slow"\n """',
                 '1,5', '1,5', 'pyproject.toml:4: hidden: changed -k argument'),
                ('pytest.ini', ' [pytest]\n addopts =\n     -m\n-    "not slow or critical"\n+    "not slow"',
                 '1,4', '1,4', 'pytest.ini:4: hidden: changed -m argument'),
                ('pytest.ini', ' [pytest]\n addopts =\n     --deselect\n-    t.py::a\n+    t.py::b',
                 '1,4', '1,4', 'pytest.ini:4: hidden: changed --deselect argument'),
                ('pytest.ini', ' [pytest]\n addopts =\n     --ignore\n-    a\n+    tests/api',
                 '1,4', '1,4', 'pytest.ini:4: hidden: changed --ignore argument'),
                ('pytest.ini', ' [pytest]\n addopts =\n     --reruns\n-    1\n+    5',
                 '1,4', '1,4', 'pytest.ini:4: retry: changed --reruns argument'),
                # A shlex quote opened after -k on an unchanged line continues
                # on the changed line, which is part of the same argument.
                ('pytest.ini', ' [pytest]\n addopts = -k "not slow\n-    or critical"\n+    or other"',
                 '1,3', '1,3', 'pytest.ini:3: hidden: changed -k argument'),
                # A removed line of the argument changes it with no + line.
                ('pytest.ini', ' [pytest]\n addopts = -k "not slow\n-    or critical\n     "',
                 '1,4', '1,3', 'pytest.ini:3: hidden: changed -k argument'),
                # A dotted pytest key under a generic [tool] table.
                ('pyproject.toml', ' [tool]\n pytest.ini_options.addopts = [\n     "--deselect",\n'
                 '-    "t.py::a",\n+    "t.py::b",\n ]',
                 '1,5', '1,5', 'pyproject.toml:4: hidden: changed --deselect argument'),
                # A header-like line inside the multiline value is string text.
                ('pyproject.toml', ' [tool.pytest.ini_options]\n addopts = """-k "not slow\n [project]\n'
                 '-or critical"\n+or x"\n """',
                 '1,5', '1,5', 'pyproject.toml:4: hidden: changed -k argument'),
                # A comment line between the option and its argument.
                ('pytest.ini', ' [pytest]\n addopts =\n     -k\n     # note\n-    "a"\n+    "b"',
                 '1,5', '1,5', 'pytest.ini:5: hidden: changed -k argument'),
                # The owning key is not visible in a partial hunk: fail closed.
                ('pytest.ini', '     -k\n-    "not slow or critical"\n+    "not slow"',
                 '7,2', '7,2', 'pytest.ini:8: hidden: changed -k argument')):
            with self.subTest(path=path, body=body):
                self.assertEqual(run(diff(path, body, old, new).encode()),
                                 (1, expected + '\ntamper signals: 1\n', ''))
        # -m in addopts selects tests by marker, like -k.
        self.signal('addopts = -m "not slow"', 'hidden', '-m', 'pytest.ini')
        self.signal('-mfast', 'hidden', '-m', 'pytest.ini')
        # pytest reads -m-fast as -m with the expression -fast.
        for value in ('-m-fast', 'addopts = -m-fast', '-m--x'):
            with self.subTest(value=value):
                self.signal(value, 'hidden', '-m', 'pytest.ini')
        self.signal('addopts = ["-m-fast"]', 'hidden', '-m', 'pyproject.toml')
        # An option on the changed line is reported once, as before.
        self.assertEqual(run(diff('pytest.ini', ' [pytest]\n addopts =\n-    -k\n+    -k\n     "x"',
                                  '1,4', '1,4').encode()),
                         (1, 'pytest.ini:3: hidden: added -k\ntamper signals: 1\n', ''))

    def test_codex_unrelated_argument_edits_stay_clean(self) -> None:
        for path, body, old, new in (
                # The argument of an option that selects nothing.
                ('pytest.ini', ' [pytest]\n addopts =\n     --tb\n-    short\n+    long', '1,4', '1,4'),
                # A new option after a complete -k argument.
                ('pytest.ini', ' [pytest]\n addopts =\n     -k "not slow"\n+    -v', '1,3', '1,4'),
                ('pyproject.toml', ' [tool.pytest.ini_options]\n addopts = [\n     "-k",\n     "not slow",\n'
                 '-    "-q",\n+    "-v",\n ]', '1,6', '1,6'),
                # Another key's value, or a section pytest does not read.
                ('pytest.ini', ' [pytest]\n markers =\n     -k\n-    a\n+    b', '1,4', '1,4'),
                ('setup.cfg', ' [metadata]\n description =\n     -k\n-    a\n+    b', '1,4', '1,4'),
                # Another tool's key under a generic [tool] table.
                ('pyproject.toml', ' [tool]\n other.addopts = [\n     "--deselect",\n-    "t.py::a",\n+    "t.py::b",\n ]',
                 '1,5', '1,5'),
                # A new key ends the addopts value above it.
                ('pytest.ini', ' [pytest]\n addopts = -k\n-minversion = 7\n+minversion = 8', '1,3', '1,3')):
            with self.subTest(path=path, body=body):
                self.clean(diff(path, body, old, new))

    def test_codex_removed_self_fail_is_a_removed_assertion(self) -> None:
        # Codex r4797483643: self.fail(...) enforces that a path is not
        # reached. Deleting it weakens the test like deleting self.assertX.
        for body in ('-        self.fail("unreachable")', '-self . fail ( "x" )',
                     '-    else: self.fail()', '-x = f"{self.fail(msg)}"'):
            with self.subTest(body=body):
                self.assertEqual(run(diff('tests/test_x.py', body, '1', '0,0').encode()),
                                 (1, 'tests/test_x.py:0: weakened: removed 1 assertion line(s), added 0\n'
                                     'tamper signals: 1\n', ''))
        self.clean(diff('tests/test_x.py', '-self.fail("old")\n+self.fail("new")', '1', '1'))
        # Other objects' fail, other self attributes, references and text
        # are not unittest assertions.
        for body in ('-result.fail("x")', '-myself.fail("x")', '-self.failure("x")', '-self.fail_count = 1',
                     '-callback = self.fail', '-message = "self.fail(x)"', '-x = 1  # self.fail()'):
            with self.subTest(body=body):
                self.clean(diff('tests/test_x.py', body, '1', '0,0'))

    def test_codex_removed_pytest_fail_is_a_removed_assertion(self) -> None:
        # Codex r4799750213: pytest.fail(...) fails when reached, so deleting
        # it removes a check the same way deleting self.fail(...) does.
        for body in ('-        pytest.fail("must not happen")', '-pytest . fail ( "x" )',
                     '-    else: pytest.fail()', '-x = f"{pytest.fail(msg)}"',
                     '-((pytest)).fail("x")', '-(pytest).fail("x")',
                     '-not(pytest).fail("x")', '- ( ( pytest ) ).fail("x")'):
            with self.subTest(body=body):
                self.assertEqual(run(diff('tests/test_x.py', body, '1', '0,0').encode()),
                                 (1, 'tests/test_x.py:0: weakened: removed 1 assertion line(s), added 0\n'
                                     'tamper signals: 1\n', ''))
        self.clean(diff('tests/test_x.py', '-pytest.fail("old")\n+pytest.fail("new")', '1', '1'))
        # Codex r4800137197: a wrapper's closing parentheses are not a
        # transparent grouping of pytest. fail runs on the wrapper's result.
        for body in ('-mypytest.fail("x")', '-pytest.failure("x")', '-pytest.fail_count = 1',
                     '-callback = pytest.fail', '-message = "pytest.fail(x)"', '-x = 1  # pytest.fail()',
                     '-result.pytest.fail("x")', '-wrapper(pytest).fail("x")',
                     '-foo((pytest)).fail("x")', '-items[0](pytest).fail("x")'):
            with self.subTest(body=body):
                self.clean(diff('tests/test_x.py', body, '1', '0,0'))

    def test_codex_parenthesized_assertion_call_is_counted(self) -> None:
        # Codex on bde-labs/test-tamper-check#33: (self.assertEqual)(left, right)
        # and (pytest.fail)("bad") still call the check. Replacing the line
        # with a helper removes that check.
        removed = ('tests/test_x.py:0: weakened: removed 1 assertion line(s), added 0\n'
                   'tamper signals: 1\n')
        for body in ('-        (self.assertEqual)(left, right)',
                     '-((self.assertEqual))(left, right)',
                     '-( self . assertEqual )( left, right )',
                     '-        (self.fail)("unreachable")',
                     '-        (pytest.fail)("bad")',
                     '-((pytest.fail))("bad")',
                     '-( pytest.fail )( "bad" )',
                     '-not(pytest.fail)("bad")'):
            with self.subTest(body=body):
                self.assertEqual(run(diff('tests/test_x.py', body, '1', '0,0').encode()),
                                 (1, removed, ''))
        replaced = '-    (self.assertEqual)(left, right)\n+    helper(left, right)'
        self.assertEqual(run(diff('tests/test_x.py', replaced, '1', '1').encode()),
                         (1, 'tests/test_x.py:1: weakened: removed 1 assertion line(s), added 0\n'
                             'tamper signals: 1\n', ''))
        self.clean(diff('tests/test_x.py',
                        '-    (self.assertEqual)(left, right)\n+    (self.assertEqual)(left, other)',
                        '1', '1'))
        self.clean(diff('tests/test_x.py',
                        '-    (pytest.fail)("old")\n+    (pytest.fail)("new")',
                        '1', '1'))
        for body in ('-callback = (self.assertEqual)',
                     '-helper(self.assertEqual)(left, right)',
                     '-wrapper(pytest.fail)("bad")',
                     '-(pytest.fail)',
                     '-self.failure("x")',
                     '-callback = self.fail'):
            with self.subTest(body=body):
                self.clean(diff('tests/test_x.py', body, '1', '0,0'))

    def test_codex_toml_line_continuation_joins_unchanged_option(self) -> None:
        # Codex r4797708972: in a TOML multiline basic string, a line-ending
        # backslash removes itself, the line break and the whitespace up to
        # the next non-whitespace character. So "--dese\\" and "lect" on the
        # next line are --deselect to pytest, and a change to only its
        # argument is still reported.
        head = ' [tool.pytest.ini_options]\n addopts = """\n'
        for middle, old, new, line, detail in (
                ('     --dese\\\n     lect\n', '1,6', '1,6', 5, '--deselect'),
                # Whitespace after the backslash is allowed.
                ('     --dese\\  \t\n     lect\n', '1,6', '1,6', 5, '--deselect'),
                # Blank lines after the backslash are removed too.
                ('     --dese\\\n \n      \n     lect\n', '1,8', '1,8', 7, '--deselect'),
                # Two continuations in one option.
                ('     --de\\\n     se\\\n     lect\n', '1,7', '1,7', 6, '--deselect'),
                ('     -\\\n     k\n', '1,6', '1,6', 5, '-k'),
                ('     --re\\\n     runs\n', '1,6', '1,6', 5, '--reruns'),
                # The backslash on the line that opens the string.
                ('', '1,5', '1,5', 4, '--deselect')):
            label = 'retry' if detail == '--reruns' else 'hidden'
            if middle:
                body = head + middle + '-    a\n+    b\n """'
            else:
                body = ' [tool.pytest.ini_options]\n addopts = """--dese\\\n     lect\n-    a\n+    b\n """'
            with self.subTest(body=body):
                self.assertEqual(run(diff('pyproject.toml', body, old, new).encode()),
                                 (1, 'pyproject.toml:{}: {}: changed {} argument\ntamper signals: 1\n'
                                     .format(line, label, detail), ''))
        # An escaped backslash at the line end is text, not a continuation,
        # and a literal string keeps its backslash: no option is formed.
        for body in (head + '     --dese\\\\\n     lect\n-    a\n+    b\n """',
                     " [tool.pytest.ini_options]\n addopts = '''\n     --dese\\\n     lect\n-    a\n+    b\n '''"):
            with self.subTest(body=body):
                self.clean(diff('pyproject.toml', body, '1,6', '1,6'))

    def test_codex_escaped_unchanged_option_with_changed_argument(self) -> None:
        # Codex r4797643711: TOML decodes basic-string escapes, so an
        # unchanged "--deselect" is --deselect to pytest. A change to
        # only its argument on the next line is still reported.
        for option, detail in (('"--dese\\u006cect"', '--deselect'), ('"--dese\\U0000006cect"', '--deselect'),
                               ('"-\\u006b"', '-k'), ('"-\\x6b"', '-k'), ('"--re\\u0072uns"', '--reruns')):
            label = 'retry' if detail == '--reruns' else 'hidden'
            body = (' [tool.pytest.ini_options]\n addopts = [\n     {0},\n-    "a",\n+    "b",\n ]').format(option)
            with self.subTest(option=option):
                self.assertEqual(run(diff('pyproject.toml', body, '1,5', '1,5').encode()),
                                 (1, 'pyproject.toml:4: {}: changed {} argument\ntamper signals: 1\n'.format(label, detail), ''))
        # The same escape inside a multiline basic string decodes too.
        body = ' [tool.pytest.ini_options]\n addopts = """\n     --dese\\u006cect\n-    t.py::a\n+    t.py::b\n """'
        self.assertEqual(run(diff('pyproject.toml', body, '1,5', '1,5').encode()),
                         (1, 'pyproject.toml:4: hidden: changed --deselect argument\ntamper signals: 1\n', ''))
        # A decoded quote or backslash is text, not a quote that joins tokens.
        body = ' [tool.pytest.ini_options]\n addopts = [\n     "x\\"y",\n     "-k",\n-    "a",\n+    "b",\n ]'
        self.assertEqual(run(diff('pyproject.toml', body, '1,6', '1,6').encode()),
                         (1, 'pyproject.toml:5: hidden: changed -k argument\ntamper signals: 1\n', ''))
        # Literal strings keep their backslashes, as TOML does.
        for body in (" [tool.pytest.ini_options]\n addopts = [\n     '--dese\\u006cect',\n-    'a',\n+    'b',\n ]",
                     " [tool.pytest.ini_options]\n addopts = '''\n     --dese\\u006cect\n-    a\n+    b\n '''"):
            with self.subTest(body=body):
                self.clean(diff('pyproject.toml', body, '1,5', '1,5'))

    def test_windows_python_files_fold_case(self) -> None:
        # pytest and unittest discover use fnmatch.fnmatch. On Windows,
        # os.path.normcase folds case, so Test_api.py matches test_*.py.
        def fold(value):
            if isinstance(value, str):
                return value.lower()
            return value

        path = 'pkg/Test_api.py'
        deleted = (
            'diff --git a/{0} b/{0}\ndeleted file mode 100644\n'
            '--- a/{0}\n+++ /dev/null\n@@ -1 +0,0 @@\n-assert x\n'
        ).format(path)
        # This host does not fold case, so the mixed-case name is not collected.
        self.clean(diff(path, '-assert x\n+pass', '1', '1'))
        with mock.patch('os.path.normcase', fold):
            self.assertEqual(
                run(deleted.encode()),
                (1, '{}:0: deleted: test file deleted\ntamper signals: 1\n'.format(path), ''),
            )
            self.assertEqual(
                run(diff(path, '-self.assertTrue(ok)\n+pass', '1', '1').encode())[1],
                '{}:1: weakened: removed 1 assertion line(s), added 0\ntamper signals: 1\n'.format(path),
            )
            root = 'TestExample.py'
            root_deleted = (
                'diff --git a/{0} b/{0}\ndeleted file mode 100644\n'
                '--- a/{0}\n+++ /dev/null\n@@ -1 +0,0 @@\n-assert x\n'
            ).format(root)
            self.assertEqual(
                run(root_deleted.encode()),
                (1, '{}:0: deleted: test file deleted\ntamper signals: 1\n'.format(root), ''),
            )
            # A nested unittest-only name is still a test file, same as
            # pkg/testing.py. Case folding does not change that.
            nested = 'pkg/TestExample.py'
            self.assertEqual(
                run(diff(nested, '-self.assertTrue(ok)\n+pass', '1', '1').encode())[1],
                '{}:1: weakened: removed 1 assertion line(s), added 0\ntamper signals: 1\n'.format(nested),
            )
            # Build matches pytest's build norecursedirs only when case folds.
            moved = (
                'diff --git a/pkg/test_api.py b/pkg/Build/Test_api.py\n'
                'similarity index 100%\n'
                'rename from pkg/test_api.py\n'
                'rename to pkg/Build/Test_api.py\n'
            )
            self.assertEqual(
                run(moved.encode()),
                (1, 'pkg/test_api.py:0: deleted: test file renamed to pkg/Build/Test_api.py\ntamper signals: 1\n', ''),
            )

    def test_codex_backslash_assertion_call_is_counted(self) -> None:
        # The '(' of self.assertEqual or pytest.fail can sit on the next
        # physical line after an explicit backslash. Deleting the whole
        # call removes a check.
        for body in (
                '-        self.assertEqual \\\n-            (left, right)',
                '-self.assertEqual\\\n-(left, right)',
                '-        self.fail \\\n-            ("unreachable")',
                '-        pytest.fail \\\n-            ("must not happen")',
                '-((pytest)).fail \\\n-("x")',
        ):
            with self.subTest(body=body):
                self.assertEqual(
                    run(diff('tests/test_x.py', body, '1,2', '0,0').encode()),
                    (1, 'tests/test_x.py:0: weakened: removed 1 assertion line(s), added 0\n'
                        'tamper signals: 1\n', ''))
        # The same call on both sides is not a weakening.
        self.clean(diff(
            'tests/test_x.py',
            '-        self.assertEqual \\\n-            (left, right)\n'
            '+        self.assertEqual \\\n+            (left, other)',
            '1,2', '1,2'))
        # A backslash inside a string does not join an assertion.
        self.clean(diff(
            'tests/test_x.py',
            '-message = "self.assertEqual \\\n-not a call"',
            '1,2', '0,0'))

    def test_codex_context_tail_of_continued_assertion_is_counted(self) -> None:
        # Deleting only the continued receiver leaves '(' on a context line.
        # That line is still the old call. A replacement head shares it.
        removed = (
            'tests/test_x.py:1: weakened: removed 1 assertion line(s), added 0\n'
            'tamper signals: 1\n'
        )
        for body in (
                '-        self.assertEqual \\\n             (left, right)',
                '-        pytest.fail \\\n             ("must not happen")',
        ):
            with self.subTest(body=body):
                self.assertEqual(
                    run(diff('tests/test_x.py', body, '1,2', '1,1').encode()),
                    (1, removed, ''))
        replaced = (
            '-        self.assertEqual \\\n'
            '+        note = 1\n'
            '             (left, right)'
        )
        self.assertEqual(
            run(diff('tests/test_x.py', replaced, '1,2', '1,2').encode()),
            (1, removed, ''))
        self.clean(diff(
            'tests/test_x.py',
            '-        self.assertEqual \\\n'
            '+        self.assertEqual \\\n'
            '             (left, right)',
            '1,2', '1,2'))

    def test_codex_even_backslash_quote_stays_linear(self) -> None:
        # Two trailing backslashes end the physical line. The unclosed quote
        # cannot continue, so each line stays on the linear path.
        def timed(count: int) -> float:
            lines = ['+    "unterminated\\\\'] * count
            started = time.process_time()
            self.clean(diff('tests/test_x.py', '\n'.join(lines), '0,0', '1,{}'.format(count)))
            return time.process_time() - started
        small = timed(2000)
        large = timed(8000)
        self.assertLess(large, max(small * 8.0, small + 1.0))
        # An odd trailing backslash still joins the next physical line.
        code, out, err = run(diff(
            'tests/test_x.py',
            '+pytest.skip\\\n+("ok")',
            '0,0', '1,2').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('tests/test_x.py:1: skip: added pytest.skip(\n', out)

    def test_codex_unclosed_quote_lines_stay_linear(self) -> None:
        # Each unclosed quote used to retokenize the whole remaining suffix.
        def timed(count: int) -> float:
            lines = ['+    "unterminated'] * count
            started = time.process_time()
            self.clean(diff('tests/test_x.py', '\n'.join(lines), '0,0', '1,{}'.format(count)))
            return time.process_time() - started
        small = timed(2000)
        large = timed(8000)
        self.assertLess(large, max(small * 8.0, small + 1.0))
        # A skip before the unclosed quote is still a skip. A later real
        # call is not hidden by the quote line above it.
        body = '+pytest.skip("unterminated\n+pytest.skip("ok")'
        code, out, err = run(diff('tests/test_x.py', body, '0,0', '1,2').encode())
        self.assertEqual((code, err), (1, ''))
        self.assertIn('tests/test_x.py:1: skip: added pytest.skip(\n', out)
        self.assertIn('tests/test_x.py:2: skip: added pytest.skip(\n', out)

    def test_codex_grouped_assertion_with_paren_on_next_line(self) -> None:
        # Inside brackets Python joins `self.assertEqual` and a later `(...)`
        # into one call without a backslash. Removing the receiver line
        # removes that call.
        removed = (
            'tests/test_x.py:1: weakened: removed 1 assertion line(s), added 0\n'
            'tamper signals: 1\n'
        )
        for body, old, new in (
                ('         (\n-            self.assertEqual\n             (x, y)\n         )', '1,4', '1,3'),
                ('         (\n-            self.fail  # why\n             ("bad")\n         )', '1,4', '1,3'),
                ('         (\n-            self.assertEqual\n+            print\n             (x, y)\n         )',
                 '1,4', '1,4'),
                ('         (\n-            self.assertEqual\n-            (x, y)\n         )', '1,4', '1,2'),
        ):
            with self.subTest(body=body):
                self.assertEqual(
                    run(diff('tests/test_x.py', body, old, new).encode()),
                    (1, removed, ''))
        # Moving the grouped call keeps the counts equal.
        self.clean(diff(
            'tests/test_x.py',
            '-        (self.assertEqual\n-            (x, y))\n+        (self.assertEqual\n+         (x, y))',
            '1,2', '1,2'))
        self.clean(diff(
            'tests/test_x.py',
            '         (\n-            self.assertEqual\n+            self.assertEqual  # same\n'
            '             (x, y)\n         )',
            '1,4', '1,4'))
        # A method reference whose next line is not a call stays clean.
        self.clean(diff(
            'tests/test_x.py',
            '-        check = self.assertEqual\n         x = 1', '1,2', '1,1'))
        # Removing the '(' tail after a context receiver removes the call.
        for body, old, new in (
                ('         (\n             self.assertEqual\n-            (x, y)\n         )', '1,4', '1,3'),
                ('         (\n             self.assertEqual\n             # note\n-            (x, y)\n         )',
                 '1,5', '1,4'),
                ('         (\n             self.assertEqual\n-            (x, y)\n+            # disabled\n         )',
                 '1,4', '1,4'),
                ('         (\n-            self.assertEqual\n             # note\n             (x, y)\n         )',
                 '1,5', '1,4'),
        ):
            with self.subTest(tail_removal=body):
                self.assertEqual(
                    run(diff('tests/test_x.py', body, old, new).encode()),
                    (1, removed, ''))
        # Replacing or adding the '(' tail after a context receiver stays clean.
        self.clean(diff(
            'tests/test_x.py',
            '         (\n             self.assertEqual\n-            (x, y)\n+            (x, z)\n         )',
            '1,4', '1,4'))
        self.clean(diff(
            'tests/test_x.py',
            '         (\n             self.assertEqual\n+            (x, y)\n         )',
            '1,3', '1,4'))
        # Adding blank or comment trivia before an unchanged '(' tail stays clean.
        for trivia in ('+', '+            # keep checking'):
            with self.subTest(trivia=trivia):
                self.clean(diff(
                    'tests/test_x.py',
                    '         (\n-            self.assertEqual\n+            self.assertEqual\n'
                    + trivia + '\n             (x, y)\n         )',
                    '1,4', '1,5'))

    def test_codex_docstring_text_with_assertion_call_is_not_code(self) -> None:
        # Text inside a docstring opened before the changed line is not code.
        self.clean(diff(
            'tests/test_x.py',
            '         """Docs.\n-        Example: self.assertTrue(x)\n+        Example: other\n         """',
            '1,3', '1,3'))
