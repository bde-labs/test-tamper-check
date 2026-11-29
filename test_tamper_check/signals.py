import re
from typing import List, Tuple
from .diff import Section
from .paths import is_config, is_test

Signal = Tuple[str, int, str, str]
PATTERNS = (('skip', ('pytest.mark.skip', 'pytest.skip(', 'unittest.skip', '.skipTest(')),
            ('xfail', ('pytest.mark.xfail', 'pytest.xfail(', 'unittest.expectedFailure')),
            ('retry', ('pytest.mark.flaky',)))
ASSERTION = re.compile(r'^(?:assert(?:[ \t(]|$))|self\.assert[A-Z]')


def comment(text: str, config: bool = False) -> bool:
    return text.lstrip(' \t').startswith(('#', ';') if config else ('#',))


def assertion(text: str) -> bool:
    return not comment(text) and bool(ASSERTION.search(text.strip()))


def scan(sections: List[Section]) -> List[Signal]:
    result: List[Signal] = []
    for section in sections:
        old, new = section.old, section.new
        if old is not None and is_test(old) and (new is None or not is_test(new)):
            detail = 'test file deleted' if new is None else 'test file renamed to ' + new
            result.append((old, 0, 'deleted', detail))
            continue
        if new is None:
            continue
        test, config = is_test(new), is_config(new)
        for hunk in section.hunks:
            removed = added = 0
            for kind, text, number in hunk.lines:
                if comment(text, config):
                    continue
                if test and kind == '-' and assertion(text):
                    removed += 1
                if kind != '+':
                    continue
                if test and assertion(text):
                    added += 1
                if test:
                    for label, patterns in PATTERNS:
                        token = next((pattern for pattern in patterns if pattern in text), None)
                        if label == 'retry' and token is None and re.search(r'(?<![A-Za-z0-9_])reruns[ \t]*=(?!=)', text):
                            token = 'reruns='
                        if token is not None:
                            result.append((new, number, label, 'added ' + token))
                    if new.split('/')[-1] == 'conftest.py' and 'collect_ignore' in text:
                        result.append((new, number, 'hidden', 'added collect_ignore'))
                if config:
                    for token in re.split(r'''[ \t"',\[\]=]+''', text):
                        detail = None
                        label = 'hidden'
                        if token.startswith('--deselect'):
                            detail = '--deselect'
                        elif token.startswith('--ignore'):
                            detail = '--ignore'
                        elif token == '-k' or (token.startswith('-k') and len(token) > 2 and token[2] != '-'):
                            detail = '-k'
                        elif token.startswith('--reruns'):
                            label, detail = 'retry', '--reruns'
                        if detail is not None:
                            result.append((new, number, label, 'added ' + detail))
            if test and removed > added:
                result.append((new, hunk.start, 'weakened',
                               'removed {} assertion line(s), added {}'.format(removed, added)))
    return result
