import io
import pathlib
import subprocess
import tempfile
import unittest
from typing import List, Optional, Tuple
from test_tamper_check.cli import main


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

    def test_pytest_mark_skip(self) -> None: self.signal('@pytest.mark.skip', 'skip', 'pytest.mark.skip')
    def test_pytest_skip(self) -> None: self.signal('pytest.skip(', 'skip', 'pytest.skip(')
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
            data = subprocess.check_output(['git', '-C', root, 'diff', '--no-ext-diff'])
            code, out, err = run(data)
            self.assertEqual((code, err), (1, ''))
            self.assertIn('tests/fixture.bin:0: deleted:', out)
            self.assertIn('tests/empty.txt:0: deleted:', out)
    def deleted(self, header: str) -> None:
        data = 'diff --git a/tests/x.py b/tests/x.py\n' + header + '--- a/tests/x.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-assert x\n'
        self.assertEqual(run(data.encode())[1], 'tests/x.py:0: deleted: test file deleted\ntamper signals: 1\n')
    def test_rename_away(self) -> None:
        data = 'diff --git a/tests/x.py b/src/x.py\nrename from tests/x.py\nrename to src/x.py\n'
        self.assertEqual(run(data.encode())[1], 'tests/x.py:0: deleted: test file renamed to src/x.py\ntamper signals: 1\n')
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
        data = ('diff --git a/tests/x b/src/y\nrename from "tests/x\\n\\033.py"\n'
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
    def test_rename_test(self) -> None: self.clean('diff --git a/tests/x.py b/tests/y.py\nrename from tests/x.py\nrename to tests/y.py\n')
    def test_deleted_source(self) -> None: self.clean('diff --git a/x.py b/x.py\n--- a/x.py\n+++ /dev/null\n')
    def test_deleted_no_weakened(self) -> None: self.deleted('')
    def test_deselect(self) -> None: self.signal('--deselect', 'hidden', '--deselect', 'pytest.ini')
    def test_deselect_value(self) -> None: self.signal('--deselect=x', 'hidden', '--deselect', 'pytest.ini')
    def test_ignore(self) -> None: self.signal('--ignore', 'hidden', '--ignore', 'pytest.ini')
    def test_ignore_glob(self) -> None: self.signal('--ignore-glob=x', 'hidden', '--ignore', 'pytest.ini')
    def test_k(self) -> None: self.signal('-k', 'hidden', '-k', 'pytest.ini')
    def test_k_value(self) -> None: self.signal('-kfoo', 'hidden', '-k', 'pytest.ini')
    def test_k_followed_by_hyphen_is_excluded(self) -> None:
        self.clean(diff('pytest.ini', '+-k--'))
    def test_config_reruns(self) -> None: self.signal('--reruns', 'retry', '--reruns', 'pytest.ini')
    def test_config_reruns_value(self) -> None: self.signal('--reruns=2', 'retry', '--reruns', 'pytest.ini')
    def test_pyproject(self) -> None: self.signal('addopts = ["-k", "x"]', 'hidden', '-k', 'pyproject.toml')
    def test_setup_cfg(self) -> None: self.signal('--ignore=x', 'hidden', '--ignore', 'setup.cfg')
    def test_tox(self) -> None: self.signal('--deselect=x', 'hidden', '--deselect', 'tox.ini')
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
        self.error(args=['samples/missing\nfile'])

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
    def test_quoted_path(self) -> None: self.error(b'diff --git a/x b/x\n--- "a/x"\n+++ b/x\n')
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
    def test_trailing_tab(self) -> None: self.clean('diff --git a/a b b/a b\n--- a/a b\t\n+++ b/a b\t\n')
    def test_no_newline_marker(self) -> None: self.clean(diff('x', '+hello\n\\ No newline at end of file'))
    def test_pure_rename(self) -> None: self.clean('diff --git a/x b/y\nrename from x\nrename to y\n')
    def test_mode_change(self) -> None: self.clean('diff --git a/x b/x\nold mode 100644\nnew mode 100755\n')
    def test_binary(self) -> None: self.clean('diff --git a/x b/x\nBinary files a/x and b/x differ\n')
    def test_stdin(self) -> None: self.clean(diff('x', '+hello'))
    def test_line_numbers(self) -> None:
        data = diff('tests/x.py', ' context\n-old\n+new\n+pytest.skip(', '3,2', '8,3')
        self.assertIn('tests/x.py:10: skip:', run(data.encode())[1])
