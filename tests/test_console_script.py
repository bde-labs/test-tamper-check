"""Smoke test for the packaged console script."""
import importlib
import inspect
import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Dict, List, Optional, Tuple

COMMAND = "test-tamper-check"
SPEC = "test_tamper_check.cli:main_cli"
ROOT = Path(__file__).resolve().parents[1]
CLEAN = "samples/clean-source-only.diff"
FLAGGED = "samples/add-skip.diff"
STDIN_SAMPLE = 'samples/add-skip.diff'


def project_scripts(path: Path) -> Dict[str, str]:
    found: Dict[str, str] = {}
    in_scripts = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_scripts = line == "[project.scripts]"
            continue
        if not in_scripts or not line or line.startswith("#"):
            continue
        script_name, value = line.split("=", 1)
        found[script_name.strip()] = value.strip().strip("\"'")
    return found


def invoke(func, argv: List[str], stdin_bytes: Optional[bytes] = None) -> Tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    saved_argv, saved_stdin = sys.argv, sys.stdin
    sys.argv = list(argv)
    if stdin_bytes is not None:
        sys.stdin = io.TextIOWrapper(io.BytesIO(stdin_bytes), encoding="utf-8")
    try:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = func()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
    finally:
        sys.argv, sys.stdin = saved_argv, saved_stdin
    return code, out.getvalue(), err.getvalue()


class ConsoleScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.assertEqual(project_scripts(ROOT / "pyproject.toml"), {COMMAND: SPEC})
        mod_name, fn_name = SPEC.split(":")
        self.func = getattr(importlib.import_module(mod_name), fn_name)

    def test_entry_point_takes_no_required_arguments(self) -> None:
        required = [
            p for p in inspect.signature(self.func).parameters.values()
            if p.default is inspect.Parameter.empty
            and p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        self.assertEqual(required, [])

    def test_clean_sample_exits_zero(self) -> None:
        code, out, err = invoke(self.func, [COMMAND, str(ROOT / CLEAN)])
        self.assertEqual(code, 0, err)
        self.assertTrue(out.strip())

    def test_flagged_sample_exits_one(self) -> None:
        code, out, err = invoke(self.func, [COMMAND, str(ROOT / FLAGGED)])
        self.assertEqual(code, 1, err)
        self.assertTrue(out.strip())

    def test_bad_arguments_exit_two(self) -> None:
        code, _, err = invoke(self.func, [COMMAND])
        self.assertEqual(code, 2)
        self.assertIn("error", err.lower())

    def test_stdin_dash_reads_standard_input_bytes(self) -> None:
        if STDIN_SAMPLE is None:
            self.skipTest("command does not read standard input")
        data = (ROOT / STDIN_SAMPLE).read_bytes()
        code, out, err = invoke(self.func, [COMMAND, "-"], stdin_bytes=data)
        self.assertEqual(code, 1, err)
        self.assertTrue(out.strip())


if __name__ == "__main__":
    unittest.main()
