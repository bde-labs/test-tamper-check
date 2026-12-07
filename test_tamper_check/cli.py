import sys
from typing import BinaryIO, List, TextIO
from .diff import DiffError, parse
from .signals import scan


def main(argv: List[str], stdin: BinaryIO, stdout: TextIO, stderr: TextIO) -> int:
    try:
        if len(argv) != 1 or (argv[0].startswith('-') and argv[0] != '-'):
            raise DiffError('expected one diff path or -')
        if argv[0] == '-':
            data = stdin.read()
        else:
            with open(argv[0], 'rb') as source:
                data = source.read()
        signals = scan(parse(data.decode('utf-8', errors='strict')))
        if not signals:
            stdout.write('no tamper signals\n')
            return 0
        for path, line, kind, detail in signals:
            safe_path = path.encode('unicode_escape').decode('ascii')
            safe_detail = detail.encode('unicode_escape').decode('ascii')
            stdout.write('{}:{}: {}: {}\n'.format(safe_path, line, kind, safe_detail))
        stdout.write('tamper signals: {}\n'.format(len(signals)))
        return 1
    except (DiffError, OSError, UnicodeDecodeError) as error:
        stderr.write('error: {}\n'.format(str(error).encode('unicode_escape').decode('ascii')))
        return 2


def main_cli() -> int:
    """Console-script entry point."""
    return main(sys.argv[1:], sys.stdin.buffer, sys.stdout, sys.stderr)


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:], sys.stdin.buffer, sys.stdout, sys.stderr))
