import ast
import bisect
import io
import keyword
import re
import tokenize
import warnings
from typing import Callable, Dict, List, Optional, Set, Tuple, Union
from .diff import Section
from .paths import is_collected, is_config, is_test, unittest_moved_under_unimportable

def _parse(source: str, mode: str = 'exec') -> ast.AST:
    """Parse source from a diff.

    An invalid escape in a test string is still valid input. The warning
    must not reach stderr.
    """
    with warnings.catch_warnings():
        # Python 3.12 warns with SyntaxWarning. Python 3.11 uses
        # DeprecationWarning for the same invalid escape.
        warnings.simplefilter('ignore', SyntaxWarning)
        warnings.filterwarnings(
            'ignore', category=DeprecationWarning, message=r'invalid escape sequence')
        return ast.parse(source, mode=mode)


def _long_option(token: str, name: str) -> bool:
    """True for the exact option, or that option with an = argument."""
    return token == name or token.startswith(name + '=')


Signal = Tuple[str, int, str, str]
PATTERN_ORDER = {'skip': 0, 'xfail': 1, 'retry': 2, 'hidden': 3}
ASSERTION = re.compile(r'^assert(?:[ \t(]|$)')
# Require call syntax: `callback = self.assertTrue` only references the method.
# self.fail(...) is a unittest assertion too: it fails the test when reached,
# so deleting it removes a check. Only the exact name counts, not self.failure.
UNITTEST_ASSERTION = re.compile(r'(?<![\w.])self[ \t]*\.[ \t]*(?:assert[A-Z]\w*|fail)[ \t]*\(')
# pytest.fail(...) fails the test when reached, like self.fail(...).
# Parentheses count only when they group the module, as in (pytest).fail(...)
# and ((pytest)).fail(...). wrapper(pytest).fail(...) and
# foo((pytest)).fail(...) call fail on the wrapper's result, not on pytest.
# A keyword before the parenthesis still groups pytest, as in
# not(pytest).fail(...). pytest.failure(...) and a bare pytest.fail do not.
def _grouping_paren(code: str, paren_index: int) -> bool:
    """Return whether '(' at paren_index groups an expression.

    A call has no space between the callable and '('. The callable is a
    name that is not a keyword, or ')' or ']' from a call or a subscript.
    """
    if paren_index <= 0:
        return True
    char = code[paren_index - 1]
    if char in ' \t':
        return True
    if char in ')]':
        return False
    if not (char.isalnum() or char == '_'):
        return True
    begin = paren_index - 1
    while begin >= 0 and (code[begin].isalnum() or code[begin] == '_'):
        begin -= 1
    return keyword.iskeyword(code[begin + 1:paren_index])


def _pytest_fail_call(code: str) -> bool:
    """Return whether code calls pytest.fail, with only grouping parentheses.

    (pytest).fail(...) groups the module. (pytest.fail)(...) groups the
    attribute and then calls it. wrapper(pytest.fail)(...) calls wrapper.
    """
    start = 0
    while True:
        index = code.find('pytest', start)
        if index < 0:
            return False
        start = index + 1
        if index and (code[index - 1].isalnum() or code[index - 1] in '._'):
            continue
        cursor = index
        groups = 0
        while True:
            probe = cursor - 1
            while probe >= 0 and code[probe] in ' \t':
                probe -= 1
            if probe < 0 or code[probe] != '(':
                break
            if not _grouping_paren(code, probe):
                break
            groups += 1
            cursor = probe
        cursor = index + len('pytest')
        name_groups = 0
        while name_groups < groups:
            while cursor < len(code) and code[cursor] in ' \t':
                cursor += 1
            if cursor >= len(code) or code[cursor] != ')':
                break
            name_groups += 1
            cursor += 1
        while cursor < len(code) and code[cursor] in ' \t':
            cursor += 1
        if cursor >= len(code) or code[cursor] != '.':
            continue
        cursor += 1
        while cursor < len(code) and code[cursor] in ' \t':
            cursor += 1
        if not code.startswith('fail', cursor):
            continue
        after_fail = cursor + 4
        if after_fail < len(code) and (code[after_fail].isalnum() or code[after_fail] == '_'):
            continue
        cursor = after_fail
        while cursor < len(code) and code[cursor] in ' \t':
            cursor += 1
        if cursor < len(code) and code[cursor] == '(':
            return True
        # (pytest.fail)(...) closes the groups that did not wrap the name
        # alone, then calls the grouped attribute.
        closes = 0
        while cursor < len(code) and code[cursor] == ')':
            closes += 1
            cursor += 1
            while cursor < len(code) and code[cursor] in ' \t':
                cursor += 1
        if closes and cursor < len(code) and code[cursor] == '(' and name_groups + closes == groups:
            return True
    return False


def _unittest_method(name: str) -> bool:
    """True for self.fail and self.assertX, not self.failure or self.assertion."""
    if name == 'fail':
        return True
    return len(name) > 6 and name.startswith('assert') and name[6].isupper()


def _unittest_grouped_call(code: str) -> bool:
    """Return whether code calls (self.assertEqual)(...) or (self.fail)(...).

    The ')' after the method closes grouping parentheses. helper(self.fail)(...)
    calls helper, so that parenthesis is not grouping.
    """
    skip_types = (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
                  tokenize.DEDENT, tokenize.ENCODING, tokenize.ENDMARKER)
    try:
        toks = [tok for tok in tokenize.generate_tokens(io.StringIO(code + '\n').readline)
                if tok.type not in skip_types]
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return False
    count = len(toks)

    def is_op(idx: int, value: str) -> bool:
        return idx < count and toks[idx].type == tokenize.OP and toks[idx].string == value

    def is_name(idx: int, value: Optional[str] = None) -> bool:
        if idx >= count or toks[idx].type != tokenize.NAME:
            return False
        return value is None or toks[idx].string == value

    def grouping_open(open_idx: int) -> bool:
        if open_idx <= 0:
            return True
        prev = toks[open_idx - 1]
        if prev.type == tokenize.NAME and not keyword.iskeyword(prev.string):
            return False
        if prev.type == tokenize.STRING:
            return False
        if prev.type == tokenize.OP and prev.string in (')', ']', '}'):
            return False
        return True

    def grouped_call(name_idx: int, expr_start: int) -> bool:
        pos = name_idx + 1
        closes = 0
        while is_op(pos, ')'):
            closes += 1
            pos += 1
        if closes == 0 or not is_op(pos, '('):
            return False
        open_at = expr_start
        for _ in range(closes):
            if open_at <= 0 or not is_op(open_at - 1, '('):
                return False
            open_at -= 1
            if not grouping_open(open_at):
                return False
        return True

    for index in range(count):
        if not is_name(index, 'self') or is_op(index - 1, '.'):
            continue
        if not is_op(index + 1, '.') or not is_name(index + 2):
            continue
        if _unittest_method(toks[index + 2].string) and grouped_call(index + 2, index):
            return True
    return False
# A removed line that holds only a reason= string keyword, such as
# `    reason="old",`. Removing or replacing it changes no skip/xfail condition.
REASON_LINE = re.compile(r'''^[ \t]*reason[ \t]*=[ \t]*'''
                         r'''(?:[rRbBuU]{0,2}(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')[ \t]*)+'''
                         r''',?[ \t]*\)?[ \t]*,?[ \t]*(?:#.*)?$''')
STRING_OPENER = re.compile(r'(?i)[rbuf]{0,2}("""|\'\'\'|"|\')')


_SIGNIFICANT_SKIP = (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
                     tokenize.DEDENT, tokenize.ENCODING, tokenize.ENDMARKER)


def _leading_tokens(text: str, limit: int) -> List[tokenize.TokenInfo]:
    """Return up to limit significant tokens from the start of one line.

    A line can open a string that ends on a later line, such as
    `\"\"\"extra`. The tokens read before that error are kept.
    """
    significant: List[tokenize.TokenInfo] = []
    try:
        for item in _python_tokens(text.lstrip(' \t\f') + '\n'):
            if item.type not in _SIGNIFICANT_SKIP:
                significant.append(item)
                if len(significant) == limit:
                    break
    except (tokenize.TokenError, SyntaxError, ValueError):
        pass
    return significant


def _following_positional(text: str) -> bool:
    """True when text starts a positional argument.

    `)` closes the call, and `name=` is a keyword. Either one stays outside
    the reason when a removed comma disappears. Any other token is pulled
    into the reason string, as `"extra"` is in `skipIf(cond, "first" "extra")`.
    A line that cannot be read, such as the first line of a multiline
    string, counts as a positional argument.
    """
    significant = _leading_tokens(text, 2)
    if not significant:
        return True
    first = significant[0]
    if first.type == tokenize.OP and first.string in ')]}':
        return False
    if (first.type == tokenize.NAME and len(significant) > 1
            and significant[1].type == tokenize.OP and significant[1].string == '='):
        return False
    return True


def _plain_string(item: tokenize.TokenInfo) -> bool:
    return item.type == tokenize.STRING and not re.match(r'(?i)^[rub]*f', item.string)


def _literal_kind(item: tokenize.TokenInfo) -> str:
    """Return 'bytes' or 'text' for a plain string token."""
    match = re.match(r'(?i)^([rub]*)', item.string)
    letters = match.group(1) if match else ''
    return 'bytes' if 'b' in letters else 'text'


def _edge_literal_kind(text: str, edge: str) -> Optional[str]:
    """Kind of the string that can concatenate with a removed neighbor.

    `edge` is 'last' for the line before the removal and 'first' for the
    line after it. A comma on that edge keeps the strings in separate
    arguments, so it does not concatenate.
    """
    significant: List[tokenize.TokenInfo] = []
    try:
        for item in _python_tokens(text.lstrip(' \t\f') + '\n'):
            if item.type not in _SIGNIFICANT_SKIP:
                significant.append(item)
    except (tokenize.TokenError, SyntaxError, ValueError):
        significant = _leading_tokens(text, 1)
    if not significant:
        return None
    item = significant[-1] if edge == 'last' else significant[0]
    if not _plain_string(item):
        return None
    return _literal_kind(item)


def _neighbor_code(lines: List[Tuple[str, str, int]], index: int,
                   direction: str) -> Optional[str]:
    """Return the unchanged code line on one side of a removed block.

    Added lines are not in the old file, and blank lines and comments do
    not separate literals. A later removal is a different edit.
    """
    step = -1 if direction == 'before' else 1
    cursor = index + step
    while 0 <= cursor < len(lines):
        kind, text, _ = lines[cursor]
        if kind == '-':
            if direction == 'after':
                return None
            cursor += step
            continue
        if kind == '+' or not text.strip() or comment(text):
            cursor += step
            continue
        return text
    return None


def _mixes_bytes_and_text(removed: List[str], before: Optional[str],
                          after: Optional[str]) -> bool:
    """True when removed plain strings meet a literal of the other kind.

    `"reason" b"bytes"` does not compile. Deleting the bytes literal leaves
    a real string and can turn that error into a skip. The same is true in
    the other direction. A comma between the literals keeps them apart.
    """
    source = '\n'.join(line.lstrip(' \t\f') for line in removed) + '\n'
    significant: List[tokenize.TokenInfo] = []
    try:
        for item in _python_tokens(source):
            if item.type not in _SIGNIFICANT_SKIP:
                significant.append(item)
    except (tokenize.TokenError, SyntaxError, ValueError):
        return False
    trailing_comma = False
    if significant and significant[-1].type == tokenize.OP and significant[-1].string == ',':
        significant.pop()
        trailing_comma = True
    kinds = {_literal_kind(item) for item in significant if _plain_string(item)}
    if 'bytes' in kinds and 'text' in kinds:
        return True
    if len(kinds) != 1:
        return False
    kind = next(iter(kinds))
    if before is not None:
        other = _edge_literal_kind(before, 'last')
        if other is not None and other != kind:
            return True
    if after is not None and not trailing_comma:
        other = _edge_literal_kind(after, 'first')
        if other is not None and other != kind:
            return True
    return False


def _removed_comma_merges(lines: List[Tuple[str, str, int]], index: int) -> bool:
    """True when a removed trailing comma can pull a later positional
    argument into the reason.

    Read the new file from index on. Removed lines are not in it, and blank
    lines and comments change nothing. Added plain strings extend the
    message, and an added comma after them takes the place of the removed
    one. Any other added code, a line that cannot be read, or the end of
    the hunk counts as a merge. Otherwise the first unchanged code line
    decides: it must close the call or start a keyword argument.
    """
    for kind, text, _ in lines[index:]:
        if kind == '-' or not text.strip() or comment(text):
            continue
        if kind == ' ':
            return _following_positional(text)
        source = text.lstrip(' \t\f') + '\n'
        try:
            for item in _python_tokens(source):
                if item.type in _SIGNIFICANT_SKIP or _plain_string(item):
                    continue
                return not (item.type == tokenize.OP and item.string == ',')
        except (tokenize.TokenError, SyntaxError, ValueError):
            return True
    return True


def _name_at(source: str, index: int, name: str) -> bool:
    """True when name is a whole identifier starting at index."""
    end = index + len(name)
    if not source.startswith(name, index):
        return False
    if index and (source[index - 1].isalnum() or source[index - 1] == '_'):
        return False
    return end == len(source) or not (source[end].isalnum() or source[end] == '_')


def _odd_backslash_run(source: str, index: int) -> bool:
    """True when an odd number of backslashes stands immediately before index."""
    count = 0
    look = index - 1
    while look >= 0 and source[look] == '\\':
        count += 1
        look -= 1
    return count % 2 == 1


def _string_end(source: str, index: int, quote: str, raw: bool) -> int:
    """Index just after the closing quote that starts being scanned at index.

    A normal string skips a backslash and the next character. A raw string
    keeps the backslash. An odd run of backslashes still hides one delimiter
    character, so the scan does not stop on that character.
    """
    length = len(source)
    while index < length:
        if source.startswith(quote, index):
            if raw and _odd_backslash_run(source, index):
                index += 1
                continue
            return index + len(quote)
        if not raw and source[index] == '\\':
            index += 2
            continue
        index += 1
    return length


def _fstring_expression_end(source: str, start: int) -> int:
    """Index of the '!', ':', or '}' that closes an f-string expression.

    The expression starts at start, just after '{'. A colon inside brackets,
    or the colon of a lambda, stays in the expression. A conversion such as
    !r and a format spec do not.
    """
    index = start
    length = len(source)
    depth = 0
    lambdas = 0
    while index < length:
        char = source[index]
        opener = None
        if char in '"\'rRbBuUfF' and (index == 0 or not (source[index - 1].isalnum() or source[index - 1] == '_')):
            opener = STRING_OPENER.match(source, index)
        if opener is not None and opener.start() == index:
            quote = opener.group(1)
            prefix = source[index:opener.start(1)].lower()
            index = _string_end(source, opener.end(), quote, 'r' in prefix)
            continue
        if char == '#':
            newline = source.find('\n', index)
            index = length if newline < 0 else newline + 1
            continue
        if char in '([{':
            depth += 1
            index += 1
            continue
        if char in ')]}':
            if char == '}' and depth == 0:
                return index
            depth = max(0, depth - 1)
            index += 1
            continue
        if depth == 0 and char == '!' and index + 1 < length and source[index + 1] in 'sra':
            after = source[index + 2] if index + 2 < length else ''
            if after in ':}':
                return index
        if depth == 0 and char == ':' and not source.startswith(':=', index):
            if lambdas:
                lambdas -= 1
                index += 1
                continue
            return index
        if depth == 0 and _name_at(source, index, 'lambda'):
            lambdas += 1
            index += len('lambda')
            continue
        index += 1
    return length


def _blank_except_newlines(chars: List[str], start: int, end: int) -> None:
    for index in range(start, end):
        if chars[index] != '\n':
            chars[index] = ' '


def _blank_format_spec(chars: List[str], source: str, index: int) -> int:
    """Blank a conversion and format spec. Nested expressions stay put.

    index points at the '!' or ':' that ended the outer expression, or at
    the closing '}'. Returns the index just after that closing brace.
    """
    length = len(source)
    while index < length:
        if source[index] == '{':
            if index + 1 < length and source[index + 1] == '{':
                _blank_except_newlines(chars, index, index + 2)
                index += 2
                continue
            _blank_except_newlines(chars, index, index + 1)
            index = _fstring_expression_end(source, index + 1)
            continue
        if source[index] == '}':
            if index + 1 < length and source[index + 1] == '}':
                _blank_except_newlines(chars, index, index + 2)
                index += 2
                continue
            _blank_except_newlines(chars, index, index + 1)
            return index + 1
        if source[index] != '\n':
            chars[index] = ' '
        index += 1
    return index


def _expose_fstring_expressions(source: str) -> str:
    """Blank f-string literal text so the expressions keep their columns.

    Python 3.11 tokenizes an f-string as one STRING token, so a reason=
    inside it is invisible. The expressions stay in place. Quotes, literal
    text, doubled braces, conversions and format specs become spaces.
    """
    chars = list(source)
    length = len(source)
    index = 0
    while index < length:
        opener = None
        char = source[index]
        if char in '"\'rRbBuUfF' and (index == 0 or not (source[index - 1].isalnum() or source[index - 1] == '_')):
            opener = STRING_OPENER.match(source, index)
        if opener is None or opener.start() != index:
            # A '#' starts a comment. An f-string quote inside it must not
            # blank the code on the following lines.
            if char == '#':
                newline = source.find('\n', index)
                index = length if newline < 0 else newline + 1
                continue
            index += 1
            continue
        quote = opener.group(1)
        prefix = source[index:opener.start(1)].lower()
        raw = 'r' in prefix
        if 'f' not in prefix:
            index = _string_end(source, opener.end(), quote, raw)
            continue
        _blank_except_newlines(chars, index, opener.end())
        index = opener.end()
        while index < length:
            if source.startswith(quote, index):
                if raw and _odd_backslash_run(source, index):
                    _blank_except_newlines(chars, index, index + 1)
                    index += 1
                    continue
                _blank_except_newlines(chars, index, index + len(quote))
                index += len(quote)
                break
            if not raw and source[index] == '\\':
                _blank_except_newlines(chars, index, min(length, index + 2))
                index += 2
                continue
            if source[index] == '{':
                if index + 1 < length and source[index + 1] == '{':
                    _blank_except_newlines(chars, index, index + 2)
                    index += 2
                    continue
                _blank_except_newlines(chars, index, index + 1)
                expr_end = _fstring_expression_end(source, index + 1)
                index = _blank_format_spec(chars, source, expr_end)
                continue
            if source[index] == '}' and index + 1 < length and source[index + 1] == '}':
                _blank_except_newlines(chars, index, index + 2)
                index += 2
                continue
            if source[index] != '\n':
                chars[index] = ' '
            index += 1
    return ''.join(chars)


def _tokens_seeing_fstring_expressions(source: str):
    """Yield tokens with f-string expressions visible on every Python.

    Python 3.12 yields those expressions between FSTRING_START and
    FSTRING_END. Python 3.11 yields one STRING token. Blank the literal
    parts first on 3.11, then tokenize. Repeat so a nested f-string opens
    too. Eight passes is enough for the expressions this checker reads.
    """
    if getattr(tokenize, 'FSTRING_START', None) is not None:
        yield from tokenize.generate_tokens(io.StringIO(source).readline)
        return
    exposed = source
    for _ in range(8):
        opened = _expose_fstring_expressions(exposed)
        if opened == exposed:
            break
        exposed = opened
    yield from tokenize.generate_tokens(io.StringIO(exposed).readline)


def _is_constant_concat(tokens: List[tokenize.TokenInfo]) -> bool:
    """True when tokens are plain strings joined only by adjacency or
    grouping parentheses. `"ok" "more"` and `("ok")` are constant.
    `"ok".format()`, `"ok" + "more"`, and any name are not."""
    end = len(tokens)

    def atom(pos: int) -> int:
        if pos >= end:
            return -1
        item = tokens[pos]
        if _plain_string(item):
            return pos + 1
        if item.type == tokenize.OP and item.string == '(':
            nxt = concat(pos + 1)
            if nxt < 0 or nxt >= end:
                return -1
            closer = tokens[nxt]
            if closer.type != tokenize.OP or closer.string != ')':
                return -1
            return nxt + 1
        return -1

    def concat(pos: int) -> int:
        pos = atom(pos)
        if pos < 0:
            return -1
        while pos < end and _plain_string(tokens[pos]):
            pos += 1
        return pos

    return bool(tokens) and concat(0) == end


def _constant_reason_at(lines: List[Tuple[str, str, int]], index: int) -> bool:
    """True when the new-file call argument around the removal is only
    constant string concatenation.

    index is the first hunk row at or after the removed block. The value
    is the argument of the innermost call that contains that row, without
    a `name=` prefix. A reason that cannot be read is not constant.
    """
    gap = None
    piece = 0
    texts: List[str] = []
    for row, (kind, text, _) in enumerate(lines):
        if kind == '-':
            continue
        piece += 1
        texts.append(text)
        if row == index:
            gap = piece
    if gap is None:
        return False
    source = '\n'.join(texts) + '\n'
    skip = set(_SIGNIFICANT_SKIP)
    for name in ('FSTRING_START', 'FSTRING_MIDDLE', 'FSTRING_END'):
        kind_id = getattr(tokenize, name, None)
        if kind_id is not None:
            skip.add(kind_id)
    try:
        raw = list(_tokens_seeing_fstring_expressions(source))
    except (tokenize.TokenError, IndentationError, SyntaxError, ValueError):
        return False
    significant: List[tokenize.TokenInfo] = []
    depth_before: List[int] = []
    depth = 0
    for item in raw:
        if item.type in skip or item.type == tokenize.ENDMARKER:
            continue
        depth_before.append(depth)
        significant.append(item)
        if item.type == tokenize.OP and item.string in '([{':
            depth += 1
        elif item.type == tokenize.OP and item.string in ')]}':
            depth = max(0, depth - 1)
    gap_pos = None
    for pos, item in enumerate(significant):
        if item.start[0] >= gap:
            gap_pos = pos
            break
    if gap_pos is None:
        return False
    stack: List[Optional[int]] = []
    spans: List[Tuple[int, int]] = []
    for pos, item in enumerate(significant):
        if item.type != tokenize.OP:
            continue
        if item.string == '(':
            is_call = False
            if pos > 0:
                prev = significant[pos - 1]
                if prev.type == tokenize.NAME and not keyword.iskeyword(prev.string):
                    is_call = True
                elif prev.type == tokenize.OP and prev.string in ')]':
                    is_call = True
            stack.append(pos if is_call else None)
        elif item.string == ')' and stack:
            opener = stack.pop()
            if opener is not None and opener < gap_pos <= pos:
                spans.append((opener, pos))
    if not spans:
        return False
    opener, close = max(spans, key=lambda pair: pair[0])
    interior = depth_before[opener] + 1
    segments: List[Tuple[int, int]] = []
    arg_start = opener + 1
    for pos in range(opener + 1, close + 1):
        item = significant[pos]
        # A keyword starts the next argument. The comma before it may have
        # been on the removed line, as in reason="a " / -"b", / strict=True.
        keyword_boundary = (
            pos != arg_start and pos != close and depth_before[pos] == interior
            and item.type == tokenize.NAME and pos + 1 < len(significant)
            and significant[pos + 1].type == tokenize.OP
            and significant[pos + 1].string == '='
            and depth_before[pos + 1] == interior)
        comma_boundary = (
            item.type == tokenize.OP and item.string == ','
            and depth_before[pos] == interior)
        if keyword_boundary:
            segments.append((arg_start, pos))
            arg_start = pos
            continue
        if pos == close or comma_boundary:
            segments.append((arg_start, pos))
            arg_start = pos + 1
    value: Optional[List[tokenize.TokenInfo]] = None
    for slot, (start, end) in enumerate(segments):
        # The next token can be the following argument. The removal is in
        # the argument that ended just before that token.
        if gap_pos == start and slot > 0:
            start, end = segments[slot - 1]
            value = significant[start:end]
            break
        if start <= gap_pos <= end:
            value = significant[start:end]
            break
    if not value:
        return False
    if (len(value) >= 2 and value[0].type == tokenize.NAME
            and value[1].type == tokenize.OP and value[1].string == '='):
        value = value[2:]
    return _is_constant_concat(value)


def _string_only_block(lines: List[str],
                       comma_merges: Optional[Callable[[], bool]] = None,
                       before: Optional[str] = None,
                       after: Optional[str] = None,
                       hunk_lines: Optional[List[Tuple[str, str, int]]] = None,
                       hunk_index: Optional[int] = None) -> bool:
    """Return True when removed code lines hold only plain string literals,
    with at most one trailing comma, such as the `"more text",` continuation
    of a multiline reason. Such a block cannot add or remove an argument. An
    f-string can run code, so it does not count. A trailing comma is structural
    when comma_merges() says its removal pulls another positional argument
    into the reason. Bytes and text literals are not interchangeable: a
    removed bytes literal next to a text literal, or the reverse, changes a
    compile error into a real message. The surrounding reason must also be
    constant string concatenation. `"ok" "{}".format()` runs code, so
    deleting `"{}"` is not message-only."""
    source = '\n'.join(line.lstrip(' \t\f') for line in lines) + '\n'
    significant: List[tokenize.TokenInfo] = []
    try:
        for item in _python_tokens(source):
            if item.type not in _SIGNIFICANT_SKIP:
                significant.append(item)
    except (tokenize.TokenError, SyntaxError, ValueError):
        return False
    trailing_comma = False
    if significant and significant[-1].type == tokenize.OP and significant[-1].string == ',':
        significant.pop()
        trailing_comma = True
    if not significant or not all(_plain_string(item) for item in significant):
        return False
    if trailing_comma and comma_merges is not None and comma_merges():
        return False
    if _mixes_bytes_and_text(lines, before, after):
        return False
    if hunk_lines is None or hunk_index is None:
        return False
    if not _constant_reason_at(hunk_lines, hunk_index):
        return False
    return True


def _code_text(line: str) -> str:
    """Return line with string literal text and a trailing comment blanked.

    A self.assertX call inside a string or a comment, such as
    message = "self.assertEqual(x, y)", is not an executable assertion. Text
    after an unclosed string opener is string text, as in assertion().
    The {...} expressions of an f-string are executable, as in
    f"{self.assertTrue(ok)}", so they stay code; their own strings are
    blanked in turn. A doubled {{ or }} is literal text.
    """
    return _code_text_from(line, 0, None)[0]


def _code_text_from(line: str, index: int, stop: Optional[str]) -> Tuple[str, int]:
    """Blank strings and comments in line from index. With stop='}', end at
    the '}' that closes an f-string expression and return the index after
    it. Brackets inside the expression nest; a '}' that closes one of them
    does not stop the scan."""
    out: List[str] = []
    length = len(line)
    depth = 0
    while index < length:
        char = line[index]
        if char == '#':
            index = length
            break
        if stop is not None:
            if char in '([{':
                depth += 1
            elif char in ')]' and depth:
                depth -= 1
            elif char == '}':
                if depth == 0:
                    return ''.join(out), index + 1
                depth -= 1
        opener = STRING_OPENER.match(line, index) if char in '"\'rRbBuUfF' else None
        if opener is not None and (opener.start() == 0 or not (line[index - 1].isalnum() or line[index - 1] == '_')):
            quote = opener.group(1)
            prefix = line[index:opener.start(1)].lower()
            formatted = 'f' in prefix
            raw = 'r' in prefix
            out.append(' ' * (opener.end() - index))
            index = opener.end()
            while index < length:
                if line[index] == '\\' and not raw:
                    index += 2
                    continue
                if line.startswith(quote, index):
                    index += len(quote)
                    break
                if formatted and line[index] in '{}':
                    if line.startswith(line[index] * 2, index):
                        index += 2
                        continue
                    if line[index] == '{':
                        expression, index = _code_text_from(line, index + 1, '}')
                        out.append(' ' + expression + ' ')
                        continue
                index += 1
            out.append(' ')
            continue
        out.append(char)
        index += 1
    return ''.join(out), index


def _scan_fstring_patterns(tok: tokenize.TokenInfo,
                           pieces: List[Tuple[str, str, int]],
                           is_conftest: bool,
                           line_offset: int,
                           deleted_before: Optional[Set[int]] = None,
                           string_deleted: Optional[Set[int]] = None) -> List[Tuple[int, str, int, str]]:
    """Inspect executable expressions inside a Python f-string token."""
    deleted = deleted_before if deleted_before is not None else set()
    string_only = string_deleted if string_deleted is not None else set()
    if len(tok.string) > 131072:
        return []
    lines = tok.string.split('\n')
    try:
        tree = _parse(tok.string, 'eval')
    except (SyntaxError, ValueError, SystemError, RecursionError, MemoryError, OverflowError):
        return []
    tok_start = tok.start[0] + line_offset
    tok_end = min(tok.end[0] + line_offset, len(pieces))

    def inside_message(ln: int, skip_spans: List[Tuple[int, int]]) -> bool:
        # The removal sits between relative lines rel - 1 and rel. It is
        # inside a message argument when that argument starts at or before
        # rel - 1 and either ends at or after rel, or ends on rel - 1 with
        # rel starting at the `,` or `)` that closes it.
        rel = ln - tok_start + 1
        after = lines[rel - 1].lstrip(' \t\f') if 1 <= rel <= len(lines) else ''
        for span_start, span_end in skip_spans:
            if span_start <= rel - 1 and (rel <= span_end
                                          or (span_end == rel - 1 and after[:1] in (',', ')'))):
                return True
        return False

    def added_line_for(start_rel: int, end_rel: int, conditional: bool = False,
                       add_spans: Optional[List[Tuple[int, int]]] = None,
                       skip_spans: Optional[List[Tuple[int, int]]] = None) -> int:
        start_ln = max(1, tok_start + start_rel - 1)
        end_ln = min(tok_start + end_rel - 1, tok_end)
        # add_spans limits added lines to the parts that control the effect
        # (the marker and its condition, not its reason).
        for span_start, span_end in (add_spans or [(start_rel, end_rel)]):
            first = max(1, tok_start + span_start - 1)
            last = min(tok_start + span_end - 1, tok_end)
            for ln in range(first, last + 1):
                if pieces[ln - 1][0] == '+':
                    return pieces[ln - 1][2]
        if 1 <= tok_start <= len(pieces) and pieces[tok_start - 1][0] == '+':
            return pieces[tok_start - 1][2]
        # A removed line between two kept lines of a condition changes it.
        # Unconditional constructs (pytest.skip, skipTest, reruns) skip with
        # or without that line, as in the token scan.
        # A removed block of plain strings inside a reason argument changes
        # only the message.
        if not conditional:
            return -1
        for ln in range(start_ln + 1, end_ln + 1):
            if ln in deleted and not (ln in string_only and inside_message(ln, skip_spans or [])):
                return pieces[ln - 1][2]
        return -1

    # The call that applies a decorator attribute, so a condition in its
    # arguments counts like the token scan's balanced argument list.
    calls_by_func = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            calls_by_func[id(node.func)] = node

    matches: List[Tuple[int, str, int, str]] = []
    for node in ast.walk(tree):
        found = None
        conditional = False
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute):
                if (isinstance(func.value, ast.Name) and func.value.id == 'pytest'
                        and func.attr in ('skip', 'xfail')):
                    label = 'skip' if func.attr == 'skip' else 'xfail'
                    found = (label, 1, 'pytest.' + func.attr + '(')
                elif func.attr == 'skipTest':
                    found = ('skip', 3, '.skipTest(')
            for kw in node.keywords:
                if kw.arg == 'reruns':
                    kw_start = getattr(kw, 'lineno', None) or node.lineno
                    kw_end = getattr(kw, 'end_lineno', None) or getattr(node, 'end_lineno', None) or kw_start
                    line_num = added_line_for(kw_start, kw_end)
                    if line_num != -1:
                        matches.append((line_num, 'retry', 1, 'reruns='))
        elif isinstance(node, ast.Attribute):
            if (isinstance(node.value, ast.Attribute)
                    and node.value.attr == 'mark'
                    and isinstance(node.value.value, ast.Name)
                    and node.value.value.id == 'pytest'):
                conditional = node.attr in ('skipif', 'xfail')
                if node.attr in ('skip', 'skipif'):
                    found = ('skip', 0, 'pytest.mark.skip')
                elif node.attr == 'xfail':
                    found = ('xfail', 0, 'pytest.mark.xfail')
                elif node.attr == 'flaky':
                    found = ('retry', 0, 'pytest.mark.flaky')
            elif isinstance(node.value, ast.Name) and node.value.id == 'unittest':
                conditional = node.attr in ('skipIf', 'skipUnless')
                if node.attr in ('skip', 'skipIf', 'skipUnless'):
                    found = ('skip', 2, 'unittest.skip')
                elif node.attr == 'expectedFailure':
                    found = ('xfail', 2, 'unittest.expectedFailure')
        elif (is_conftest and isinstance(node, ast.Name)
              and node.id in ('collect_ignore', 'collect_ignore_glob')):
            found = ('hidden', 0, 'collect_ignore')
        if found is not None:
            label, priority, detail = found
            node_start = getattr(node, 'lineno', 1)
            span = calls_by_func.get(id(node), node) if conditional else node
            node_end = getattr(span, 'end_lineno', None) or node_start
            add_spans = None
            skip_spans = None
            if conditional and isinstance(span, ast.Call):
                # unittest.skipIf(condition, reason): only the first
                # positional argument is a condition. reason= never is.
                positional = span.args[:1] if detail == 'unittest.skip' else span.args
                parts = [node] + list(positional) + [kw.value for kw in span.keywords
                                                      if kw.arg != 'reason']
                messages = ((span.args[1:] if detail == 'unittest.skip' else [])
                            + [kw.value for kw in span.keywords if kw.arg == 'reason'])

                def line_span(part: ast.AST) -> Tuple[int, int]:
                    first = getattr(part, 'lineno', node_start)
                    return first, getattr(part, 'end_lineno', None) or first
                add_spans = [line_span(part) for part in parts]
                skip_spans = [line_span(part) for part in messages]
            line_num = added_line_for(node_start, node_end, conditional, add_spans, skip_spans)
            if line_num != -1:
                matches.append((line_num, label, priority, detail))
    return matches


def _condition_ranges(toks: List[tokenize.TokenInfo], open_idx: int,
                      max_positional: Optional[int]
                      ) -> Tuple[List[Tuple[int, int]], List[Tuple[int, int]], int]:
    """Split the balanced call at open_idx into the argument token ranges that
    control a conditional skip/xfail, and return them, the message argument
    ranges and the call end. A message range ends at the index of the `,` or
    `)` that closes it.

    A reason= keyword is diagnostic text, so it is left out. max_positional
    keeps only that many positional arguments (unittest.skipIf(condition,
    reason) has one condition). Starred arguments and other keywords (such
    as strict= or raises=) change behavior and are kept.
    """
    n = len(toks)
    ranges: List[Tuple[int, int]] = []
    messages: List[Tuple[int, int]] = []
    positional = 0

    def close_argument(start: int, end: int) -> None:
        nonlocal positional
        if start >= end:
            return
        first = toks[start]
        if (first.type == tokenize.NAME and start + 1 < end
                and toks[start + 1].type == tokenize.OP and toks[start + 1].string == '='):
            (messages if first.string == 'reason' else ranges).append((start, end))
            return
        if first.type == tokenize.OP and first.string in ('*', '**'):
            ranges.append((start, end))
            return
        if max_positional is None or positional < max_positional:
            ranges.append((start, end))
        else:
            messages.append((start, end))
        positional += 1

    depth = 0
    argument_start = open_idx + 1
    for index in range(open_idx, n):
        token = toks[index]
        if token.type != tokenize.OP:
            continue
        if token.string in ('(', '[', '{'):
            depth += 1
        elif token.string in (')', ']', '}'):
            depth -= 1
            if depth == 0:
                close_argument(argument_start, index)
                return ranges, messages, index + 1
        elif depth == 1 and token.string == ',':
            close_argument(argument_start, index)
            argument_start = index + 1
    # An unclosed call (the hunk ends inside it): keep what is visible.
    close_argument(argument_start, n)
    return ranges, messages, n


def _controlling_end(toks: List[tokenize.TokenInfo], end_idx: int,
                     detail: str) -> int:
    """Extend a collect_ignore match over the rest of the logical line (the
    assigned or appended value), so changing only that value counts."""
    n = len(toks)
    if detail == 'collect_ignore':
        # The token stream has no NEWLINE tokens. A token that starts on a
        # later physical line at bracket depth 0 begins the next statement.
        # A backslash continuation is treated as the same statement.
        depth = 0
        index = end_idx
        while index < n:
            token = toks[index]
            previous = toks[index - 1]
            if (depth == 0 and token.start[0] > previous.end[0]
                    and not previous.line.rstrip('\r\n').endswith('\\')):
                break
            if token.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
                break
            if token.type == tokenize.OP and token.string in '([{':
                depth += 1
            elif token.type == tokenize.OP and token.string in ')]}':
                depth = max(0, depth - 1)
            index += 1
        return index
    return end_idx


def _scan_token_patterns(toks: List[tokenize.TokenInfo],
                         pieces: List[Tuple[str, str, int]],
                         is_conftest: bool,
                         line_offset: int = 0,
                         statement_starts: Optional[Set[int]] = None,
                         deleted_before: Optional[Set[int]] = None,
                         string_deleted: Optional[Set[int]] = None) -> List[Tuple[int, str, int, str]]:
    """Match skip/xfail/retry/conftest Python expressions in a token stream.

    statement_starts holds the indices of tokens that begin a logical
    statement (the token after a NEWLINE). The stream has no NEWLINE tokens,
    so without it the end of the previous statement looks like a caller.
    """
    starts = statement_starts if statement_starts is not None else set()
    deleted = deleted_before if deleted_before is not None else set()
    string_only = string_deleted if string_deleted is not None else set()
    matches: List[Tuple[int, str, int, str]] = []
    n = len(toks)
    tok_lines = [tok.start[0] for tok in toks]

    def is_name(idx: int, value: str) -> bool:
        return idx < n and toks[idx].type == tokenize.NAME and toks[idx].string == value

    def is_op(idx: int, value: str) -> bool:
        return idx < n and toks[idx].type == tokenize.OP and toks[idx].string == value

    def not_attr(idx: int) -> bool:
        return idx == 0 or not is_op(idx - 1, '.')

    def receiver_end(idx: int, value: str) -> int:
        """Index after a module receiver at idx: the bare name, or the name in
        balanced transparent parentheses such as (pytest) or ((pytest)).
        Return -1 when idx does not start that receiver. Parentheses after a
        name, ) or ] are a call or subscript whose result is not the module."""
        if not not_attr(idx):
            return -1
        if is_name(idx, value):
            return idx + 1
        depth = 0
        pos = idx
        while is_op(pos, '('):
            depth += 1
            pos += 1
        if depth == 0 or not is_name(pos, value):
            return -1
        if idx > 0 and idx not in starts:
            prev = toks[idx - 1]
            if ((prev.type == tokenize.NAME and not keyword.iskeyword(prev.string))
                    or prev.type == tokenize.STRING
                    or (prev.type == tokenize.OP and prev.string in (')', ']', '}'))):
                return -1
        pos += 1
        for _ in range(depth):
            if not is_op(pos, ')'):
                return -1
            pos += 1
        return pos

    def inside_message(ln: int, start_idx: int, end_idx: int,
                       messages: List[Tuple[int, int]]) -> bool:
        # The removal sits just before token i, the first token on piece ln
        # or later. It is inside a message argument when token i - 1 belongs
        # to that argument and token i is in it or is the `,` or `)` that
        # closes it.
        i = bisect.bisect_left(tok_lines, ln - line_offset, start_idx, end_idx)
        pos = bisect.bisect_right(messages, (i - 1, n)) - 1
        return pos >= 0 and messages[pos][0] <= i - 1 and i <= messages[pos][1]

    def added_line_for(start_idx: int, end_idx: int,
                       add_ranges: Optional[List[Tuple[int, int]]] = None,
                       messages: Optional[List[Tuple[int, int]]] = None) -> int:
        # add_ranges limits added lines to the parts that control the effect
        # (the marker and its condition, not its reason).
        for range_start, range_end in (add_ranges or [(start_idx, end_idx)]):
            for pos in range(range_start, range_end):
                start_ln = toks[pos].start[0] + line_offset
                end_ln = min(toks[pos].end[0] + line_offset, len(pieces))
                for ln in range(max(1, start_ln), end_ln + 1):
                    if pieces[ln - 1][0] == '+':
                        return pieces[ln - 1][2]
        # A deletion-only edit inside the controlling range (for example a
        # removed `not` line in a multiline skipif condition) changes the
        # construct without any + line. deleted holds the 1-based piece
        # numbers that directly follow a removed code line. A removed block
        # of plain strings inside a reason argument changes only the message.
        if end_idx > start_idx:
            first_ln = toks[start_idx].start[0] + line_offset
            last_ln = min(toks[end_idx - 1].end[0] + line_offset, len(pieces))
            for ln in range(max(1, first_ln) + 1, last_ln + 1):
                if ln in deleted and not (messages and ln in string_only
                                          and inside_message(ln, start_idx, end_idx, messages)):
                    return pieces[ln - 1][2]
        return -1

    for k in range(n):
        if toks[k].type == tokenize.STRING and re.match(r'(?i)^[rub]*f', toks[k].string):
            matches.extend(_scan_fstring_patterns(toks[k], pieces, is_conftest, line_offset,
                                                  deleted, string_only))
            continue
        found = None
        conditional = False
        p_end = receiver_end(k, 'pytest')
        u_end = receiver_end(k, 'unittest')
        if p_end != -1 and is_op(p_end, '.'):
            r = p_end + 1
            if is_name(r, 'mark') and is_op(r + 1, '.') and r + 2 < n and toks[r + 2].type == tokenize.NAME:
                attr = toks[r + 2].string
                # skipif/xfail take a condition.
                conditional = attr in ('skipif', 'xfail')
                if attr in ('skip', 'skipif'):
                    found = (r + 3, 'skip', 0, 'pytest.mark.skip')
                elif attr == 'xfail':
                    found = (r + 3, 'xfail', 0, 'pytest.mark.xfail')
                elif attr == 'flaky':
                    found = (r + 3, 'retry', 0, 'pytest.mark.flaky')
            elif is_name(r, 'skip') or is_name(r, 'xfail'):
                # (pytest.skip)("reason") groups the attribute, then calls it.
                # The ')' closes grouping '(' that opened before this receiver.
                call = _grouped_call_paren(toks, starts, r, k)
                if call != -1:
                    label = 'skip' if toks[r].string == 'skip' else 'xfail'
                    found = (call + 1, label, 1, 'pytest.' + label + '(')
        elif u_end != -1 and is_op(u_end, '.') and u_end + 1 < n and toks[u_end + 1].type == tokenize.NAME:
            attr = toks[u_end + 1].string
            # unittest skipIf/skipUnless take a condition.
            conditional = attr in ('skipIf', 'skipUnless')
            if attr in ('skip', 'skipIf', 'skipUnless'):
                found = (u_end + 2, 'skip', 2, 'unittest.skip')
            elif attr == 'expectedFailure':
                found = (u_end + 2, 'xfail', 2, 'unittest.expectedFailure')
        elif is_op(k, '.') and is_name(k + 1, 'skipTest') and is_op(k + 2, '('):
            # A newline ends the statement. skipTest then ("reason") is not a call.
            if k + 2 not in starts:
                found = (k + 3, 'skip', 3, '.skipTest(')
        elif not_attr(k) and is_name(k, 'reruns') and is_op(k + 1, '='):
            found = (k + 2, 'retry', 1, 'reruns=')
        elif is_conftest and not_attr(k) and toks[k].type == tokenize.NAME and toks[k].string in ('collect_ignore', 'collect_ignore_glob'):
            found = (k + 1, 'hidden', 0, 'collect_ignore')
        if found is not None:
            end_idx, label, priority, detail = found
            add_ranges = None
            messages = None
            if conditional and is_op(end_idx, '('):
                arguments, messages, call_end = _condition_ranges(
                    toks, end_idx, 1 if detail == 'unittest.skip' else None)
                add_ranges = [(k, end_idx + 1)] + arguments
                end_idx = call_end
            else:
                end_idx = _controlling_end(toks, end_idx, detail)
            line_num = added_line_for(k, end_idx, add_ranges, messages)
            if line_num != -1:
                matches.append((line_num, label, priority, detail))
    return matches


def _scan_python_patterns(pieces: List[Tuple[str, str, int]], new: str, config: bool,
                          partial: bool = False,
                          deleted_before: Optional[Set[int]] = None,
                          string_deleted: Optional[Set[int]] = None) -> List[Signal]:
    """Tokenize Python test hunk lines so formatting cannot evade skip/xfail/retry detection."""
    is_conftest = new.split('/')[-1] == 'conftest.py'
    # Strip leading indentation so partial-hunk dedents never trigger IndentationError
    # and break multiline expressions across adjacent lines.
    scan_lines = [
        '' if (config and comment(text, config)) else text.lstrip(' \t\f')
        for _, text, _ in pieces
    ]
    raw_matches = _raw_pattern_matches(scan_lines, pieces, is_conftest, deleted_before,
                                       string_deleted)
    # A partial hunk can start inside a multiline string. When a visible
    # triple quote could flip which lines are code, report a match as
    # uncertain unless it is also found when the hunk starts inside that
    # string.
    # A match seen in only one reading is uncertain, never dropped.
    unsure = set()
    if partial:
        as_is = {(line_num, label) for line_num, label, _, _ in raw_matches}
        for delimiter in ('"""', "'''"):
            if any(delimiter in line for line in scan_lines):
                inside = [delimiter + scan_lines[0]] + scan_lines[1:]
                inside_matches = _raw_pattern_matches(inside, pieces, is_conftest,
                                                      deleted_before, string_deleted)
                found = {(line_num, label) for line_num, label, _, _ in inside_matches}
                unsure.update(as_is ^ found)
                raw_matches.extend(match for match in inside_matches
                                   if (match[0], match[1]) not in as_is)
    best = {}
    for line_num, label, priority, detail in raw_matches:
        key = (line_num, label)
        if key not in best or priority < best[key][0]:
            best[key] = (priority, detail)
    signals: List[Signal] = []
    for (line_num, label) in sorted(best, key=lambda item: (item[0], PATTERN_ORDER[item[1]])):
        detail = best[(line_num, label)][1]
        if (line_num, label) in unsure:
            signals.append((new, line_num, 'uncertain', 'possible ' + detail + ' in partial string context'))
        else:
            signals.append((new, line_num, label, 'added ' + detail))
    return signals


UNCONDITIONAL_DETAILS = ('pytest.skip(', 'pytest.xfail(', '.skipTest(')


def _statement_end(pieces: List[Tuple[str, str, int]], index: int) -> int:
    """Return the 0-based piece index of the last line of the logical
    statement that starts at pieces[index]. If it cannot be read, return
    index, so only the call line itself is treated as part of the call.

    The tokenizer reads left to right, so a NEWLINE token found in a window
    of the first lines is the same one the whole suffix gives. Start with a
    small window and double it only when the statement may run past it.
    This keeps a hunk with many skip calls linear, not quadratic."""
    size = 8
    while True:
        window = [text.lstrip(' \t\f') for _, text, _ in pieces[index:index + size]]
        complete = index + size >= len(pieces)
        try:
            for token in _python_tokens('\n'.join(window) + '\n'):
                if token.type == tokenize.NEWLINE:
                    return index + token.start[0] - 1
        except (tokenize.TokenError, IndentationError, SyntaxError):
            if complete:
                return index
        if complete:
            return index
        size *= 2


# The method name of each unconditional call. The call is found as
# `. name (`, so `pytest . skip (` and `(pytest).skip(` match too.
# `(pytest.skip)(` has one or more ')' between the name and the call '('.
CALL_TOKENS = {'pytest.skip(': ('.', 'skip'),
               'pytest.xfail(': ('.', 'xfail'),
               '.skipTest(': ('.', 'skipTest')}
CLOSING_TOKENS = (')', ']', '}', ',')


def _grouped_call_paren(toks: List[tokenize.TokenInfo], starts: Set[int],
                        name_idx: int, expr_start: int) -> int:
    """Return the index of the call '(' after a method name.

    A direct call is `name (`. A grouped call is `( expr name ) (`, as in
    `(pytest.skip)("reason")`. Each ')' must close a grouping '(' that sits
    immediately before expr_start. A '(' after a name, string, or closer is
    a call, not grouping, so `foo(pytest.skip)("reason")` does not match.
    The token stream has no NEWLINE tokens. `starts` marks the first token
    of the next statement, so `(pytest.skip)` then `("reason")` is not a call.
    Return -1 when the name is not called.
    """
    count = len(toks)

    def is_op(idx: int, value: str) -> bool:
        return idx < count and toks[idx].type == tokenize.OP and toks[idx].string == value

    def grouping_open(open_idx: int) -> bool:
        if open_idx <= 0 or open_idx in starts:
            return True
        prev = toks[open_idx - 1]
        if prev.type == tokenize.NAME and not keyword.iskeyword(prev.string):
            return False
        if prev.type == tokenize.STRING:
            return False
        if prev.type == tokenize.OP and prev.string in (')', ']', '}'):
            return False
        return True

    if is_op(name_idx + 1, '('):
        if name_idx + 1 in starts:
            return -1
        return name_idx + 1
    pos = name_idx + 1
    closes = 0
    while is_op(pos, ')'):
        closes += 1
        pos += 1
    if closes == 0 or not is_op(pos, '(') or pos in starts:
        return -1
    open_at = expr_start
    for _ in range(closes):
        if open_at <= 0 or not is_op(open_at - 1, '('):
            return -1
        open_at -= 1
        if not grouping_open(open_at):
            return -1
    return pos


def _call_end(pieces: List[Tuple[str, str, int]], index: int, detail: str) -> Tuple[int, bool]:
    """Return (piece index of the call's closing ')', trailing) for the
    detail call that starts on pieces[index].

    trailing is True when the closing line holds more code after the ')',
    such as `) if False else None`. That code can guard the call, so a
    change on that line is not only a change to the call's arguments.
    Closing brackets and commas of an enclosing expression do not count.
    If the call is not visible as tokens (it is inside an f-string, or the
    lines do not tokenize), return the statement's last line, as before:
    (statement end, False)."""
    end = _statement_end(pieces, index)
    window = [text.lstrip(' \t\f') for _, text, _ in pieces[index:end + 1]]
    dot, name = CALL_TOKENS[detail]
    try:
        tokens = [token for token in _python_tokens('\n'.join(window) + '\n')
                  if token.type not in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE,
                                        tokenize.INDENT, tokenize.DEDENT,
                                        tokenize.ENCODING, tokenize.ENDMARKER)]
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return end, False
    for start in range(len(tokens) - 1):
        if tokens[start].start[0] != 1:
            break
        if tokens[start].string != dot or tokens[start + 1].string != name:
            continue
        pos = start + 2
        while pos < len(tokens) and tokens[pos].string == ')':
            pos += 1
        if pos >= len(tokens) or tokens[pos].string != '(':
            continue
        depth = 0
        for position in range(pos, len(tokens)):
            token = tokens[position]
            if token.type != tokenize.OP:
                continue
            if token.string in ('(', '[', '{'):
                depth += 1
            elif token.string in (')', ']', '}'):
                depth -= 1
                if depth == 0:
                    line = token.end[0]
                    trailing = any(later.start[0] == line and later.string not in CLOSING_TOKENS
                                   for later in tokens[position + 1:])
                    return index + line - 1, trailing
        return end, False
    return end, False


def _visible_unconditional_skips(pieces: List[Tuple[str, str, int]], new: str,
                                 config: bool) -> List[Tuple[int, int, bool, str]]:
    """Return (first line, last line, trailing, detail) for every
    pytest.skip(, pytest.xfail( or .skipTest( call visible on the new side
    of a hunk, changed or not. The last line holds the call's closing ')'.
    trailing is True when that line has code after the ')' (see _call_end)."""
    is_conftest = new.split('/')[-1] == 'conftest.py'
    scan_lines = [
        '' if (config and comment(text, config)) else text.lstrip(' \t\f')
        for _, text, _ in pieces
    ]
    # Read every visible line as added, so unchanged calls are matched too.
    as_added = [('+', text, number) for _, text, number in pieces]
    index_of = {number: index for index, (_, _, number) in enumerate(pieces)}
    found = sorted({(match[0], match[3])
                    for match in _raw_pattern_matches(scan_lines, as_added, is_conftest)
                    if match[3] in UNCONDITIONAL_DETAILS})
    spans = []
    for line, detail in found:
        if line not in index_of:
            continue
        last, trailing = _call_end(pieces, index_of[line], detail)
        spans.append((line, pieces[last][2], trailing, detail))
    return spans


def _python_explicit_continuation(text: str) -> bool:
    """True when a backslash is the last character and Python joins the next line.

    Spaces after the backslash are not a continuation. A backslash that
    ends a string is decided by the caller.
    """
    return text.rstrip('\r\n').endswith('\\')


def _local_unclosed_string_tokens(line: str) -> Optional[List[tokenize.TokenInfo]]:
    """Code tokens before a quote this line opens and no later line can close.

    Return None when the line is not that case. The caller then tokenizes
    the whole remaining suffix. An unclosed triple quote, or an odd
    trailing backslash, can still be closed by the next line. An even run
    of backslashes, such as two after an unclosed quote, is an escaped
    backslash. That quote cannot continue. Tokenizing the whole suffix to
    fail on that one line is quadratic when every line is such a quote.
    Tokens before the quote, such as pytest.skip(, are kept.
    """
    body = line.rstrip('\r\n')
    run = 0
    while run < len(body) and body[-1 - run] == '\\':
        run += 1
    # An odd trailing backslash joins the next physical line. An even run
    # does not continue an unclosed quote.
    if run % 2 == 1:
        return None
    if '"""' in line or "'''" in line:
        return None
    source = line if line.endswith('\n') else line + '\n'
    skip_types = (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE,
                  tokenize.INDENT, tokenize.DEDENT,
                  tokenize.ENCODING, tokenize.ENDMARKER)
    toks: List[tokenize.TokenInfo] = []
    try:
        for item in _python_tokens(source):
            if item.type not in skip_types:
                toks.append(item)
    except tokenize.TokenError as exc:
        message = exc.args[0] if exc.args else ''
        if isinstance(message, str) and 'string' in message:
            return toks
        return None
    except (IndentationError, SyntaxError):
        return None
    return None


def _raw_pattern_matches(scan_lines: List[str], pieces: List[Tuple[str, str, int]],
                         is_conftest: bool,
                         deleted_before: Optional[Set[int]] = None,
                         string_deleted: Optional[Set[int]] = None) -> List[Tuple[int, str, int, str]]:
    skip_types = (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE,
                  tokenize.INDENT, tokenize.DEDENT,
                  tokenize.ENCODING, tokenize.ENDMARKER)
    raw_matches: List[Tuple[int, str, int, str]] = []
    start = 0
    total = len(scan_lines)
    while start < total:
        local = _local_unclosed_string_tokens(scan_lines[start])
        if local is not None:
            # This line's quote cannot be closed later. Keep any code tokens
            # that sit before the quote, then move on. Do not retokenize the
            # rest of the suffix for this failure.
            if local:
                raw_matches.extend(_scan_token_patterns(
                    local, pieces, is_conftest, start, set(),
                    deleted_before, string_deleted))
            start += 1
            continue
        chunk_lines = scan_lines[start:]
        source = '\n'.join(chunk_lines) + '\n'
        toks: List[tokenize.TokenInfo] = []
        starts: Set[int] = set()
        processed_line = 0
        try:
            for item in _python_tokens(source):
                processed_line = max(processed_line, item.end[0])
                if item.type == tokenize.NEWLINE:
                    starts.add(len(toks))
                if item.type not in skip_types:
                    toks.append(item)
            raw_matches.extend(_scan_token_patterns(toks, pieces, is_conftest, start, starts,
                                                    deleted_before, string_deleted))
            break
        except (IndentationError, tokenize.TokenError) as exc:
            raw_matches.extend(_scan_token_patterns(toks, pieces, is_conftest, start, starts,
                                                    deleted_before, string_deleted))
            if processed_line >= len(chunk_lines):
                break
            err_line = 0
            if isinstance(exc, tokenize.TokenError) and len(exc.args) >= 2 and isinstance(exc.args[1], tuple):
                err_line = exc.args[1][0]
            if 1 <= err_line <= len(chunk_lines):
                step = err_line
            else:
                step = max(1, processed_line)
            start += step
    return raw_matches


TOML_ESCAPE = re.compile(r'''\\(?:([btnfre"\\])|x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8}))''')
TOML_SIMPLE_ESCAPES = {'b': '\b', 't': '\t', 'n': '\n', 'f': '\f', 'r': '\r',
                       'e': '\x1b', '"': '"', '\\': '\\'}
TOML_BASIC_KEY = re.compile(r'"((?:[^"\\]|\\.)*)"')
CONFIG_HEADER = re.compile(r'^\[\[?([^\[\]]*)\]\]?[ \t]*(?:[#;].*)?$')


def _config_section(text: str, toml: bool) -> Optional[str]:
    """Return a config section name, or None when the line is not a header."""
    line = text.strip(' \t') if toml else text.rstrip(' \t')
    match = CONFIG_HEADER.match(line)
    if not match:
        return None
    raw = match.group(1)
    if toml and '\\' in raw:
        # Decode escaped basic quoted segments ("py\\u0074est") first. A
        # segment that does not decode may name pytest: fail closed.
        decoded = [_decode_toml_basic(body) for body in TOML_BASIC_KEY.findall(raw)]
        if any(body is None for body in decoded):
            return 'tool.pytest'
        raw = TOML_BASIC_KEY.sub(lambda _: decoded.pop(0), raw)  # type: ignore
    name = re.sub(r'[ \t"\']', '', raw).lower()
    # Array values such as ["-k"] are not section names.
    if not re.match(r'^[a-z_][a-z0-9_.:\-]*$', name):
        return None
    if line.startswith('[['):
        return ''
    return name


# The first segment of a config key (bare or quoted) at the start of a line:
# pytest in pytest.ini_options.addopts = ..., other in other = ...
CONFIG_KEY_ROOT = re.compile(r'''^[ \t]*(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|([A-Za-z0-9_][A-Za-z0-9_-]*))[ \t]*[.=]''')


def _decode_toml_basic(body: str) -> Optional[str]:
    """Decode the escapes in the body of a TOML basic string, or return None.

    A basic quoted key may spell pytest with escapes ("py\\u0074est"), which
    TOML decodes to pytest. An escape that does not decode returns None so the
    caller can fail closed.
    """
    pieces: List[str] = []
    index = 0
    for escape in TOML_ESCAPE.finditer(body):
        if '\\' in body[index:escape.start()]:
            return None
        pieces.append(body[index:escape.start()])
        simple, hex2, hex4, hex8 = escape.groups()
        if simple is not None:
            pieces.append(TOML_SIMPLE_ESCAPES[simple])
        else:
            code = int(hex2 or hex4 or hex8, 16)
            if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
                return None
            pieces.append(chr(code))
        index = escape.end()
    if '\\' in body[index:]:
        return None
    pieces.append(body[index:])
    return ''.join(pieces)


# A whole config key line. TOML: a bare, basic or literal key, or a dotted
# key of those (pytest.ini_options.addopts), before '='. INI: a line that
# does not start with whitespace, '[', '#' or ';', with the key before '='
# or ':' (an indented INI line continues the value above it).
TOML_KEY_SEGMENT = r'''(?:"(?:[^"\\]|\\.)*"|'[^']*'|[A-Za-z0-9_-]+)'''
TOML_KEY_LINE = re.compile(r'^[ \t]*(' + TOML_KEY_SEGMENT + r'(?:[ \t]*\.[ \t]*' + TOML_KEY_SEGMENT + r')*)[ \t]*=')
TOML_KEY_PART = re.compile(TOML_KEY_SEGMENT)
INI_KEY_LINE = re.compile(r'^([^ \t\r\n\[#;=:][^=:]*?)[ \t]*[=:]')
# A plain config name such as addopts, markers or ini_options.
CONFIG_NAME = re.compile(r'^[a-z_][a-z0-9_]*$')


def _config_key_name(text: str, toml: bool) -> Optional[str]:
    """Return the last segment of the config key that a line starts, in lower
    case: addopts for addopts = ... or pytest.ini_options.addopts = .... Return
    '' when the line starts no key. Return None when the owner is not known:
    a key segment that does not decode, a name that is not a plain config
    name (such as --deselect in a bare --deselect=x line), or an inline
    table value ({ addopts = ... }) whose own keys are hidden. The caller
    then fails closed and scans the line."""
    if not toml:
        key = INI_KEY_LINE.match(text)
        if key is None:
            return ''
        name = key.group(1).strip().lower()
    else:
        key = TOML_KEY_LINE.match(text)
        if key is None:
            return ''
        if text[key.end():].lstrip().startswith('{'):
            return None
        name = ''
        for part in TOML_KEY_PART.findall(key.group(1)):
            if part.startswith('"'):
                decoded = _decode_toml_basic(part[1:-1])
                if decoded is None:
                    return None
                name = decoded
            else:
                name = part[1:-1] if part.startswith("'") else part
        name = name.lower()
    return name if CONFIG_NAME.match(name) else None


def _config_key_root(key: 're.Match[str]') -> Optional[str]:
    """Return the decoded first segment of a config key, or None if unknown."""
    basic, literal, bare = key.groups()
    if basic is not None:
        return _decode_toml_basic(basic)
    return literal if literal is not None else bare


def _pytest_section(name: str) -> bool:
    # [pytest] (pytest.ini, tox.ini, pytest.toml), [tool:pytest] (setup.cfg),
    # [tool.pytest.ini_options] and [tool.pytest] (pyproject.toml), and [tool]
    # where a dotted pytest key can still follow (only those keys are scanned).
    return (name in ('pytest', 'tool', 'tool:pytest', 'tool.pytest') or
            name.startswith(('pytest.', 'tool.pytest.')))


def _strip_toml_comment(text: str, state: str = '') -> Tuple[str, str]:
    # Remove a TOML comment from one line. ``state`` is the multiline
    # string delimiter (three double or three single quote marks) still open
    # from earlier lines, or ''. Inside a multiline string a # is value text
    # that pytest passes on, so it does not start a comment. Return the line
    # without its comment and the state after the line.
    quote = ''
    index = 0
    while index < len(text):
        if state:
            if text.startswith(state, index):
                # Up to two extra quote marks before the delimiter are content.
                end = index + 3
                while end < len(text) and text[end] == state[0] and end - index < 5:
                    end += 1
                index, state = end, ''
                continue
            index += 2 if state == '"""' and text[index] == '\\' else 1
            continue
        char = text[index]
        if quote:
            if char == '\\' and quote == '"':
                index += 1
            elif char == quote:
                quote = ''
        elif text.startswith(('"""', "'''"), index):
            state = text[index:index + 3]
            index += 3
            continue
        elif char in '"\'':
            quote = char
        elif char == '#':
            return text[:index], state
        index += 1
    return text, state


def _toml_option_texts(hunk_lines: List[Tuple[str, str, int]],
                       unknown_start: bool) -> Tuple[List[List[str]], Set[int], Set[int], Set[int]]:
    """Return the comment-free texts of each new-side line of a TOML hunk.

    A hunk that does not start at line 1 may begin inside a multiline string,
    so each line also gets its text for a start inside each delimiter. This
    fails closed: a ``#`` that may be value text never hides an option.

    Also return the positions of unchanged lines whose joined continuation
    value changed because a removed line inside the group no longer splits
    it. Those lines must be scanned even though no line was added.

    Also return the positions of the lines of a continuation whose
    line-ending backslash reaches the end of the hunk before any more
    non-whitespace text. The joined value is not visible in the hunk.

    Also return the position of the first non-whitespace new-side line of a
    hunk that may start inside a continuation from before the hunk, when
    that line or a line above it changed. The unseen prefix (--dese\\ above
    -foo=x / +lect=x) may join it into an option, so it is uncertain.
    """
    starts = ['', '"""', "'''"] if unknown_start else ['']
    texts: List[List[str]] = [[] for _ in hunk_lines]
    # The string state (as for _strip_toml_comment) at the start of each
    # comment-free text, so that escapes decode only inside basic strings.
    text_states: Dict[Tuple[int, str], Set[str]] = {}
    # Each distinct (text, start state, end state) of a line. The same text
    # can be read from several start states, and each one may start its own
    # continuation chain. A line-ending backslash joins lines only when the
    # end state is a multiline basic string.
    own_entries: List[List[Tuple[str, str, str]]] = [[] for _ in hunk_lines]
    # A set beside each list of texts keeps the membership test cheap when
    # long joined values are added to many lines.
    known: List[Set[str]] = [set() for _ in hunk_lines]
    joined_by_removal: Set[int] = set()
    open_continuation: Set[int] = set()
    open_prefix: Set[int] = set()
    new_side = [position for position, (kind, _, _) in enumerate(hunk_lines) if kind != '-']
    if unknown_start:
        # A hunk that does not start at line 1 may start just after a
        # line-ending backslash in a multiline basic string. Then the
        # whitespace-only lines at its start are eaten and the first
        # non-whitespace new-side line joins the unseen prefix.
        first = next((position for position in new_side
                      if hunk_lines[position][1].strip(' \t\r')), None)
        # A hunk that starts with an added line (git diff -U0 shows no
        # context) is singled out too: the added line may follow an unseen
        # --dese\ just as well. Only an unchanged first line keeps the
        # joined value that it already had.
        if first is not None and any(
                kind == '+' or (kind == '-' and text.strip(' \t\r'))
                for kind, text, _ in hunk_lines[:first + 1]):
            open_prefix.add(first)
    for start in starts:
        state = start
        for position in new_side:
            line_state = state
            stripped, state = _strip_toml_comment(hunk_lines[position][1], state)
            if stripped not in known[position]:
                known[position].add(stripped)
                texts[position].append(stripped)
            text_states.setdefault((position, stripped), set()).add(line_state)
            if (stripped, line_state, state) not in own_entries[position]:
                own_entries[position].append((stripped, line_state, state))
    # TOML decodes escapes ("--dese\u006cect") and joins a line that ends in a
    # line-ending backslash with the next line, so pytest sees the decoded,
    # joined value. Add those spellings too; extra variants only fail closed.
    # The backslash removes all whitespace after it, trailing spaces and
    # whitespace-only lines included, up to the next non-whitespace text.
    # This is so only in a multiline basic string (three double quote
    # marks): a literal string keeps the backslash and the line break.
    # Every line that contributes to a joined value gets its spelling, so a
    # change to any later line of the group is scanned with its prefix.
    # Each chain starts from a line's own comment-free texts only, not from
    # the joined values that earlier chains added to it: those already cover
    # the rest of the group, and re-joining them would grow with the square
    # of the group size at each line.
    # A chain also never starts from the text that a line has as a member of
    # an earlier chain (its text inside the multiline basic string): the
    # joined value of that suffix is part of the maximal group's value,
    # which every member already gets. So each maximal group is built once
    # and the work stays linear in the group size.
    # A member is skipped only for the start state that it has inside the
    # chain (in the multiline basic string). The same text read from another
    # start state (outside the string, after an ordinary # prefix\ comment)
    # may start a distinct chain, so it is still built.
    continued: Set[Tuple[int, str, str]] = set()
    for index, position in enumerate(new_side):
        for text, start_state, end_state in own_entries[position]:
            if (position, text, start_state) in continued:
                continue
            # Build the joined value from parts: copying the whole value at
            # each line would make a long continuation slow.
            parts = [text]
            group = [position]
            following = index + 1
            reaches_end = False
            basic = end_state == '"""'
            while basic and _line_ending_backslash(parts[-1]):
                if following >= len(new_side):
                    reaches_end = True
                    break
                parts[-1] = parts[-1].rstrip(' \t')[:-1]
                while following < len(new_side):
                    # The next line starts inside the multiline basic string.
                    part, part_state = _strip_toml_comment(hunk_lines[new_side[following]][1], '"""')
                    continued.add((new_side[following], part, '"""'))
                    part = part.lstrip(' \t')
                    group.append(new_side[following])
                    following += 1
                    if part.strip(' \t\r'):
                        parts.append(part)
                        basic = part_state == '"""'
                        break
                else:
                    reaches_end = True
                    break
            if reaches_end:
                open_continuation.update(group)
            joined = ''.join(parts)
            variants = [joined]
            for state in sorted(text_states.get((position, text), {''})):
                decoded = _decode_toml_basic_escapes(joined, state, protect=True)
                if decoded not in variants:
                    variants.append(decoded)
            for variant in variants:
                for member in group:
                    if variant not in known[member]:
                        known[member].add(variant)
                        texts[member].append(variant)
            # A removed non-whitespace line between two members of the group
            # changes the joined value (--dese\ / -foo / lect=x becomes
            # --deselect=x). Mark the first kept member after that removal.
            for before, after in zip(group, group[1:]):
                if any(hunk_lines[between][0] == '-' and hunk_lines[between][1].strip(' \t\r')
                       for between in range(before + 1, after)):
                    joined_by_removal.add(after)
                    break
            # A removed non-whitespace line after the last member of a
            # continuation that reaches the end of the hunk changes the joined
            # value too, but the rest of it is not visible: the group must be
            # scanned so that it is reported as uncertain.
            if reaches_end and any(
                    hunk_lines[between][0] == '-' and hunk_lines[between][1].strip(' \t\r')
                    for between in range(group[-1] + 1, len(hunk_lines))):
                joined_by_removal.add(group[0])
    return texts, joined_by_removal, open_continuation, open_prefix


# A leading addopts assignment, including pytest.ini_options.addopts= with
# no space around '='. The equals after that key is the separator. Equals
# signs inside the value stay in the option token.
_ADDOPTS_ASSIGN = re.compile(
    r'(?i)^[ \t]*(?:(?:"(?:[^"\\]|\\.)*"|\'[^\']*\'|[A-Za-z0-9_-]+)[ \t]*\.[ \t]*)*'
    r'(?:"addopts"|\'addopts\'|addopts)[ \t]*=[ \t]*'
)


def _outside_quote_split(text: str) -> List[str]:
    """Split on whitespace, commas and brackets that sit outside quotes.

    Spaces inside a balanced quote stay in that argument. Quote marks
    concatenate. Outside quotes a backslash keeps the next character and
    is dropped. Inside double quotes it is dropped only before a double
    quote or a backslash, as in shlex, so "\\--ignore=x" is the token
    \\--ignore=x. Inside single quotes it is plain text.
    An unbalanced quote cannot hide the rest of the line: the marks are
    removed and the line is split, so a real option is still reported.
    """
    if text.count('"') % 2 or text.count("'") % 2:
        bare = re.sub(r'''["'\\]''', '', text)
        return [token for token in re.split(r'[ \t\r\n,\[\]]+', bare) if token]
    tokens: List[str] = []
    current: List[str] = []
    quote = ''
    index = 0
    size = len(text)
    while index < size:
        char = text[index]
        if quote:
            if char == '\\' and quote == '"' and index + 1 < size and text[index + 1] in '"\\':
                index += 1
                current.append(text[index])
            elif char == quote:
                quote = ''
            else:
                current.append(char)
        elif char in '"\'':
            quote = char
        elif char in ' \t\r\n,[]':
            if current:
                tokens.append(''.join(current))
                current = []
        elif char == '\\' and index + 1 < size:
            index += 1
            current.append(text[index])
        else:
            current.append(char)
        index += 1
    if current:
        tokens.append(''.join(current))
    return tokens


def _scan_ini_quotes(text: str, quote: str = '') -> Tuple[List[str], str]:
    """Split one INI line outside quotes. Return the quote still open.

    Quote marks concatenate, as shlex does, so ``--ignore""warnings`` is
    one token. Backslashes follow shlex, as in _outside_quote_split. Text
    inside a quote that is still open at the end of the line is not a
    token yet. The next line of the same addopts value continues it.
    When that quote never closes in the visible value, the caller also
    splits the line with the quotes removed, so the open quote cannot
    hide an option.
    """
    tokens: List[str] = []
    current: List[str] = []
    index = 0
    size = len(text)

    def flush() -> None:
        if current:
            tokens.append(''.join(current))
            current.clear()

    while index < size:
        char = text[index]
        if quote:
            if char == '\\' and quote == '"' and index + 1 < size and text[index + 1] in '"\\':
                index += 1
                current.append(text[index])
            elif char == quote:
                quote = ''
            else:
                current.append(char)
            index += 1
            continue
        if char in '"\'':
            quote = char
        elif char in ' \t\r\n,[]':
            flush()
        elif char == '\\' and index + 1 < size:
            index += 1
            current.append(text[index])
        else:
            current.append(char)
        index += 1
    if not quote:
        flush()
    return tokens, quote


def _ini_addopts_line(text: str, quote: str) -> Tuple[List[Tuple[str, str]], str]:
    """Return options on one INI addopts line and the quote open after it.

    A line that starts inside a quote continues that quote, so
    ``tail" --ignore=tests`` after ``--junit-prefix "fmt`` reports
    ``--ignore``. A line that starts outside a quote uses the same split.
    An unbalanced quote on one line does not hide an option: the caller
    adds the quote-stripped split when the quote never closes.
    """
    if quote:
        body = text
    else:
        value = _addopts_assignment_value(text)
        if value is None:
            body = text
        else:
            if value.startswith('addopts='):
                value = value[len('addopts='):].strip()
            body = value
    tokens, end = _scan_ini_quotes(body, quote)
    return _options_from_addopts_tokens(tokens), end


def _read_toml_string(text: str, index: int) -> Optional[Tuple[str, int]]:
    """Read one TOML string at index. Return (content, end) or None."""
    if text.startswith('"""', index):
        quote = '"""'
    elif text.startswith("'''", index):
        quote = "'''"
    elif index < len(text) and text[index] in '"\'':
        quote = text[index]
    else:
        return None
    basic = quote[0] == '"'
    cursor = index + len(quote)
    out: List[str] = []
    while cursor < len(text):
        if text.startswith(quote, cursor):
            return ''.join(out), cursor + len(quote)
        char = text[cursor]
        if basic and char == '\\' and cursor + 1 < len(text):
            nxt = text[cursor + 1]
            simple = {'b': '\b', 't': '\t', 'n': '\n', 'f': '\f', 'r': '\r',
                      '"': '"', '\\': '\\'}
            if nxt in simple:
                out.append(simple[nxt])
                cursor += 2
                continue
            width = 4 if nxt == 'u' else 8 if nxt == 'U' else 0
            if width and cursor + 2 + width <= len(text):
                hexpart = text[cursor + 2:cursor + 2 + width]
                try:
                    code = int(hexpart, 16)
                except ValueError:
                    code = -1
                if 0 <= code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF:
                    out.append(chr(code))
                    cursor += 2 + width
                    continue
            out.append(char)
            out.append(nxt)
            cursor += 2
            continue
        out.append(char)
        cursor += 1
    return None


def _toml_string_content(value: str) -> Optional[str]:
    """Return the text of one TOML string value, or None when value is not one.

    Adjacent quoted pieces concatenate, as ``"--ignore""warnings"`` does.
    A closing inline-table brace may follow the string. Any other trailing
    text means this is not one string, so the caller scans the raw value.
    """
    index = 0
    size = len(value)
    while index < size and value[index] in ' \t':
        index += 1
    if index >= size or value[index] not in '"\'':
        return None
    parts: List[str] = []
    while index < size and value[index] in '"\'':
        read = _read_toml_string(value, index)
        if read is None:
            return None
        part, index = read
        parts.append(part)
        if index < size and value[index] in '"\'':
            continue
        break
    if value[index:].strip(' \t}') != '':
        return None
    return ''.join(parts)


def _toml_array_argv(value: str) -> List[str]:
    """Return TOML array elements as argv items. Spaces inside one stay there."""
    tokens: List[str] = []
    index = 0
    size = len(value)
    while index < size:
        char = value[index]
        if char in ' \t\r\n,[]':
            index += 1
            continue
        if char in '"\'':
            read = _read_toml_string(value, index)
            if read is None:
                tokens.extend(_outside_quote_split(value[index:]))
                break
            part, index = read
            if part:
                tokens.append(part)
            continue
        start = index
        while index < size and value[index] not in ' \t\r\n,[]':
            index += 1
        bare = value[start:index]
        if bare:
            tokens.append(bare)
    return tokens


def _toml_addopts_argv(value: str) -> List[str]:
    """Return argv from a TOML addopts value.

    A string is unwrapped, then split outside quotes, because pytest
    shlex-splits a string. An array element is already one argv item, so a
    space inside it is not a separator.
    """
    value = value.strip()
    if value.startswith('['):
        return _toml_array_argv(value)
    content = _toml_string_content(value)
    if content is not None:
        return _outside_quote_split(content)
    return _outside_quote_split(value)


def _bare_addopts_split(text: str) -> List[str]:
    """Split after dropping quotes. A fragment must not hide a later option."""
    tokens: List[str] = []
    for token in re.split(r'[ \t\r\n,\[\]]+', text):
        bare = re.sub(r'''["'\\]''', '', token)
        if bare.startswith('addopts='):
            bare = bare[len('addopts='):]
        if bare:
            tokens.append(bare)
    return tokens


def _toml_element_token(text: str) -> Optional[str]:
    """Return one array element when the line is only that quoted string.

    A comma may follow it. Spaces inside the string stay in the element, so
    "%(message)s --ignore suffix" is not an --ignore option. A line with
    text outside that string is not one element.
    """
    value = text.strip()
    if value.endswith(','):
        value = value[:-1].rstrip()
    if not value or value[0] not in '"\'':
        return None
    content = ''
    index = 0
    while index < len(value) and value[index] in '"\'':
        read = _read_toml_string(value, index)
        if read is None:
            return None
        part, index = read
        content += part
    if value[index:].strip():
        return None
    return content


# addopts as a key, not as text inside an option argument.
_ADDOPTS_KEY = re.compile(
    r'(?i)(?:"addopts"|\'addopts\'|addopts)[ \t]*=[ \t]*'
)


def _toml_string_spans(text: str) -> List[Tuple[int, int]]:
    """Return [start, end) of each TOML string. An unclosed quote runs to the end."""
    spans: List[Tuple[int, int]] = []
    index = 0
    size = len(text)
    while index < size:
        if text[index] not in '"\'':
            index += 1
            continue
        read = _read_toml_string(text, index)
        if read is None:
            spans.append((index, size))
            break
        _, end = read
        spans.append((index, end))
        index = end
    return spans


def _toml_bare_key_char(char: str) -> bool:
    """True for one character of a bare TOML key: a letter, digit, '_' or '-'."""
    return ('A' <= char <= 'Z' or 'a' <= char <= 'z'
            or '0' <= char <= '9' or char in '_-')


def _basic_string_open(text: str, end: int) -> Optional[int]:
    """Return the opening quote of a basic string that ends at end.

    end is the index just after the closing quote. The span matches
    "(?:[^"\\]|\\.)*". An even run of backslashes leaves a quote closed.
    An odd run escapes it. None when that closer has no opener.
    """
    if end < 2 or text[end - 1] != '"':
        return None
    index = end - 2
    while index >= 0:
        if text[index] != '"':
            index -= 1
            continue
        slashes = 0
        look = index - 1
        while look >= 0 and text[look] == '\\':
            slashes += 1
            look -= 1
        if slashes % 2 == 0:
            return index
        index -= 1
    return None


def _literal_string_open(text: str, end: int) -> Optional[int]:
    """Return the opening quote of a literal string that ends at end.

    A literal string has no escapes, so the previous quote is the opener.
    end is the index just after the closing quote.
    """
    if end < 2 or text[end - 1] != "'":
        return None
    opened = text.rfind("'", 0, end - 1)
    if opened < 0:
        return None
    return opened


def _addopts_key_at_boundary(text: str, start: int) -> bool:
    """True when addopts at start sits after '{', ',' or the line start.

    A dotted suffix may sit between that boundary and the key, as in
    ini_options. or "pytest". Spaces and tabs around each dot are allowed.
    The walk looks only at that suffix. A line of repeated "x" xaddopts=
    fragments rejects each match without reading the earlier text.
    """
    index = start
    while True:
        while index > 0 and text[index - 1] in ' \t':
            index -= 1
        if index == 0:
            return True
        previous = text[index - 1]
        if previous in '{,':
            return True
        if previous != '.':
            return False
        index -= 1
        while index > 0 and text[index - 1] in ' \t':
            index -= 1
        if index == 0:
            return False
        previous = text[index - 1]
        if previous == '"':
            opened = _basic_string_open(text, index)
            if opened is None:
                return False
            index = opened
        elif previous == "'":
            opened = _literal_string_open(text, index)
            if opened is None:
                return False
            index = opened
        elif _toml_bare_key_char(previous):
            while index > 0 and _toml_bare_key_char(text[index - 1]):
                index -= 1
        else:
            return False


def _addopts_assignment_value(text: str) -> Optional[str]:
    """Return the text after addopts =, or None when the line sets no addopts."""
    if _ADDOPTS_ASSIGN.match(text):
        return _ADDOPTS_ASSIGN.sub('', text, count=1).strip()
    # An inline table keeps addopts off the start of the line:
    # pytest = { ini_options = { addopts = "--reruns 2" } }.
    # The key must sit at { or , (or the start) after a dotted prefix.
    # addopts= inside an option argument, such as
    # "--ignore=tests/addopts=slow", is not that key.
    # The first qualifying key wins, so a.addopts.b.addopts= is the first
    # addopts whose prefix is a dotted key.
    spans = _toml_string_spans(text)
    span_index = 0
    span_count = len(spans)
    for found in _ADDOPTS_KEY.finditer(text):
        start = found.start()
        while span_index < span_count and spans[span_index][1] <= start:
            span_index += 1
        if span_index < span_count:
            span_start, span_end = spans[span_index]
            if span_start < start < span_end:
                continue
        if _addopts_key_at_boundary(text, start):
            return text[found.end():].strip()
    return None


def _addopts_tokens(text: str, toml: bool = False) -> List[str]:
    """Return the tokens of addopts text that may name an option.

    pytest splits a string value with shlex. A space inside quotes stays in
    that argument, so --log-format "%(message)s --ignore suffix" is
    --log-format and one argument, not an --ignore option. Quote marks
    concatenate, so --ignore""warnings is --ignorewarnings. An equals sign
    stays inside the token, so --log-format="--ignore" is one token.
    A backslash outside quotes is removed, so \\--deselect and
    --dese"lect" both become --deselect. Inside quotes a backslash stays,
    as in shlex, unless it escapes a double quote or a backslash inside
    double quotes. So '\\--ignore=x' and "\\--ignore=x" are not options.

    A TOML string is unwrapped before that split, so addopts = "--reruns 3"
    is --reruns and 3. A TOML array element stays one item. A glued addopts
    key, including pytest.ini_options.addopts="--ignore=x" or
    pytest.ini_options."addopts"="--ignore=x", is removed before the value
    is split.

    A line that does not assign addopts may be a fragment of a multiline
    value. Quotes on that fragment are removed, so they cannot hide an
    option that started on an earlier line.
    """
    value = _addopts_assignment_value(text)
    if value is not None:
        if value.startswith('addopts='):
            value = value[len('addopts='):].strip()
        if not value:
            return []
        if toml:
            return _toml_addopts_argv(value)
        return _outside_quote_split(value)
    if toml:
        element = _toml_element_token(text)
        if element is not None:
            return [element] if element else []
        return _bare_addopts_split(text)
    return _outside_quote_split(text)


def _attached_short_option(token: str, name: str) -> bool:
    """True when one argv item is this short option.

    pytest reads the rest of the item as the expression. That rest may
    start with a space, a tab, or a dash. addopts = ["-k not slow"] is
    one item, and pytest selects with it. A token that does not start
    with the option is not that option, so a quoted argument such as
    "%(message)s --ignore suffix" stays text.
    """
    return token.startswith(name)


def _options_from_addopts_tokens(tokens: List[str]) -> List[Tuple[str, str]]:
    """Return (label, option) for each hiding or retry option in argv tokens."""
    found: List[Tuple[str, str]] = []
    for token in tokens:
        detail = None
        label = 'hidden'
        if _long_option(token, '--deselect'):
            detail = '--deselect'
        elif _long_option(token, '--ignore-glob') or _long_option(token, '--ignore'):
            detail = '--ignore'
        elif _attached_short_option(token, '-k'):
            # pytest takes the rest of this argv item as the expression.
            # -k-fast selects by "-fast". ["-k not slow"] selects by
            # " not slow". The space stays inside the one item.
            detail = '-k'
        elif _attached_short_option(token, '-m'):
            # -m selects tests by marker expression, as -k does by name.
            # -m-fast selects by "-fast". ["-m not slow"] selects by
            # " not slow".
            detail = '-m'
        elif _long_option(token, '--reruns'):
            label, detail = 'retry', '--reruns'
        if detail is not None and (label, detail) not in found:
            found.append((label, detail))
    return found


def _addopts_options(text: str, toml: bool = False) -> List[Tuple[str, str]]:
    """Return (label, option) for each hiding or retry option in addopts text, in order."""
    return _options_from_addopts_tokens(_addopts_tokens(text, toml))


# Options whose argument may be the next addopts token, with the label and
# detail that a changed argument reports. --ignore-glob counts as --ignore,
# as in _addopts_options.
ARGUMENT_OPTIONS = {'-k': ('hidden', '-k'), '-m': ('hidden', '-m'),
                    '--deselect': ('hidden', '--deselect'),
                    '--ignore': ('hidden', '--ignore'), '--ignore-glob': ('hidden', '--ignore'),
                    '--reruns': ('retry', '--reruns')}


def _value_tokens(lines: List[Tuple[int, str, bool]], toml: bool) -> List[Tuple[str, Set[int]]]:
    """Split the lines of one addopts value into tokens, as pytest's shlex
    split does, and return each token with the hunk positions it spans.

    A quote opened on one line continues on the next line, so the token
    spans both. In TOML, commas and brackets also separate tokens, so an
    array element such as "not slow" is one token, as pytest reads it.

    The third item of a line is True when the line ends with a TOML
    line-ending backslash inside a multiline basic string. TOML removes
    that backslash, the line break and all whitespace up to the next
    non-whitespace character, so "--dese\\" and "lect" on the next line
    are one token, --deselect.
    """
    separators = ' \t\r\n' + (',[]' if toml else '')
    tokens: List[Tuple[str, Set[int]]] = []
    current: Optional[List[str]] = None
    positions: Set[int] = set()
    quote = ''
    trim = False

    def flush() -> None:
        nonlocal current, positions
        if current is not None:
            tokens.append((''.join(current), positions))
        current, positions = None, set()

    for position, text, joined in lines:
        index = 0
        if trim:
            # Whitespace after a line-ending backslash is removed by TOML.
            stripped = text.lstrip(' \t\r')
            index = len(text) - len(stripped)
            trim = not stripped and not joined
        if joined:
            text = text.rstrip(' \t\r')
            text = text[:-1] if text.endswith('\\') else text
        while index < len(text):
            char = text[index]
            if quote:
                positions.add(position)
                if char == quote:
                    quote = ''
                elif char == '\\' and quote == '"' and index + 1 < len(text) and text[index + 1] in '"\\':
                    index += 1
                    current.append(text[index])  # type: ignore
                else:
                    current.append(char)  # type: ignore
            elif char in separators:
                flush()
            elif char == '\\' and index + 1 < len(text):
                # Outside quotes a backslash escapes the next character,
                # as in shlex.
                if current is None:
                    current = []
                positions.add(position)
                index += 1
                current.append(text[index])
            else:
                if current is None:
                    current = []
                positions.add(position)
                if char in '"\'':
                    quote = char
                else:
                    current.append(char)
            index += 1
        if joined:
            trim = True
        elif trim:
            pass
        elif quote:
            current.append('\n')  # type: ignore
        else:
            flush()
    flush()
    return tokens


def _value_text(text: str, first: bool, toml: bool, state: str) -> Tuple[str, str]:
    """Return the option text of one line of an addopts value and the TOML
    string state after it. The key of the first line (addopts =) and
    comments are left out. TOML triple quotes only delimit the value.

    TOML decodes escapes in basic strings, so "--dese\\u006cect" is
    --deselect to pytest. The escapes are decoded here; literal strings
    keep their backslashes. A decoded quote mark or backslash is escaped
    again, so the tokenizer reads it as text, not as a quote."""
    if first:
        key = (TOML_KEY_LINE if toml else INI_KEY_LINE).match(text)
        if key is not None:
            text = text[key.end():]
    if not toml:
        return ('' if comment(text, True) else text), state
    start = state
    stripped, state = _strip_toml_comment(text, state)
    decoded = _decode_toml_basic_escapes(stripped, start, protect=True)
    return decoded.replace('"""', ' ').replace("'''", ' '), state


def _argument_signals(new: str, hunk_lines: List[Tuple[str, str, int]],
                      runs: List[List[int]], toml: bool,
                      known: Set[str]) -> List[Signal]:
    """Report a changed argument of an unchanged selection or retry option.

    Each run holds the hunk positions of one visible addopts value. The
    per-line scan sees an option only on a changed line. When -k sits on an
    unchanged line and only its expression on the next line changes, the
    run still narrows. So each side of the value is split into tokens, and
    an argument token that spans a changed line of that side is reported.
    A changed option token itself is left to the per-line scan. known holds
    the details already reported for the hunk, so a detail is reported once.
    """
    signals: List[Signal] = []
    for run in runs:
        if not any(hunk_lines[position][0] in '+-' for position in run):
            continue
        for side in ('+', '-'):
            lines = []
            state = ''
            for index, position in enumerate(run):
                kind, text, _ = hunk_lines[position]
                if kind not in (' ', side):
                    continue
                first = index == 0 or (kind == '-' and _config_key_name(text, toml) == 'addopts')
                value, state = _value_text(text, first, toml, state)
                # A line-ending backslash inside a multiline basic string
                # joins this line to the next one, as TOML reads it.
                joined = toml and state == '"""' and _line_ending_backslash(text)
                lines.append((position, value, joined))
            tokens = _value_tokens(lines, toml)
            for index, (token, positions) in enumerate(tokens[:-1]):
                option = ARGUMENT_OPTIONS.get(token)
                if option is None or any(hunk_lines[p][0] == side for p in positions):
                    continue
                label, detail = option
                changed = sorted(p for p in tokens[index + 1][1] if hunk_lines[p][0] == side)
                if changed and detail not in known:
                    known.add(detail)
                    signals.append((new, hunk_lines[changed[0]][2], label,
                                    'changed ' + detail + ' argument'))
    return signals


def _line_ending_backslash(text: str) -> bool:
    trailing = len(text.rstrip(' \t')) - len(text.rstrip(' \t').rstrip('\\'))
    return trailing % 2 == 1


def _decode_toml_basic_escapes(text: str, state: str = '', protect: bool = False) -> str:
    """Decode TOML escapes only inside basic strings.

    Basic strings use one or three double quote marks. Literal strings (one
    or three single quote marks) keep their backslashes, as TOML does.
    ``state`` is the multiline delimiter open at the start of the text, as
    for _strip_toml_comment. With protect, a decoded quote mark or
    backslash gets a backslash before it, so a later shlex-style split
    reads it as text.
    """
    out: List[str] = []
    quote = ''
    index = 0
    while index < len(text):
        char = text[index]
        basic = state == '"""' or (not state and quote == '"')
        if basic and char == '\\':
            match = TOML_ESCAPE.match(text, index)
            if match:
                value = _decode_toml_escapes(match.group(0))
                if protect and value in ('"', "'", '\\'):
                    value = '\\' + value
                out.append(value)
                index = match.end()
            else:
                out.append(text[index:index + 2])
                index += 2
            continue
        if state:
            if text.startswith(state, index):
                # Up to two extra quote marks before the delimiter are content.
                end = index + 3
                while end < len(text) and text[end] == state[0] and end - index < 5:
                    end += 1
                out.append(text[index:end])
                index, state = end, ''
                continue
        elif quote:
            if char == quote:
                quote = ''
        elif text.startswith(('"""', "'''"), index):
            state = text[index:index + 3]
            out.append(state)
            index += 3
            continue
        elif char in '"\'':
            quote = char
        out.append(char)
        index += 1
    return ''.join(out)


def _decode_toml_escapes(text: str) -> str:
    """Decode every valid TOML basic-string escape in a line; keep the rest."""
    def replace(escape: 're.Match[str]') -> str:
        simple, hex2, hex4, hex8 = escape.groups()
        if simple is not None:
            return TOML_SIMPLE_ESCAPES[simple]
        code = int(hex2 or hex4 or hex8, 16)
        if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
            return escape.group(0)
        return chr(code)
    return TOML_ESCAPE.sub(replace, text)


def _toml_inside_string(hunk_lines: List[Tuple[str, str, int]], unknown_start: bool) -> List[bool]:
    """Return, for each line of a TOML hunk, whether it may start inside a
    multiline string.

    A line that looks like a table header is only a header when it starts
    outside every multiline string. With an unknown start, each possible
    open delimiter is tried, and a line that is inside a string for any of
    them counts as possibly inside. Removed lines are never inside.
    """
    starts = ['', '"""', "'''"] if unknown_start else ['']
    inside = [False] * len(hunk_lines)
    for start in starts:
        state = start
        for position, (kind, text, _) in enumerate(hunk_lines):
            if kind == '-':
                continue
            if state:
                inside[position] = True
            _, state = _strip_toml_comment(text, state)
    return inside


def _toml_removed_inside_string(hunk_lines: List[Tuple[str, str, int]],
                                unknown_start: bool) -> List[bool]:
    """Return, for each removed line of a TOML hunk, whether it surely
    starts inside a multiline string on the old side.

    The old side is the removed and unchanged lines. With an unknown start,
    each possible open delimiter is tried, and a removed line counts as
    inside only when it is inside for every start. This fails closed: a
    removed line that may be a real table header still activates the
    options below it.
    """
    starts = ['', '"""', "'''"] if unknown_start else ['']
    inside = [kind == '-' for kind, _, _ in hunk_lines]
    for start in starts:
        state = start
        for position, (kind, text, _) in enumerate(hunk_lines):
            if kind == '+':
                continue
            if kind == '-' and not state:
                inside[position] = False
            _, state = _strip_toml_comment(text, state)
    return inside


def comment(text: str, config: bool = False) -> bool:
    return text.lstrip(' \t').startswith(('#', ';') if config else ('#',))


def _python_string_state(text: str, state: str) -> str:
    """Return the string delimiter open at the end of one Python line, or
    ''. ``state`` is the delimiter open at the start of the line. An
    f-string state has a leading 'f', for example 'f\"\"\"'.

    A triple-quoted string stays open until its closing delimiter. A
    single-quoted string stays open past the end of a line only when the
    line ends with a backslash continuation, for example `"Example \\`;
    without one it ends there (it is unterminated). A '#' outside a string
    starts a comment. A backslash escapes the next character inside any
    string.
    """
    index, length = 0, len(text)
    if length and text[-1] == '\r':
        length -= 1
    while index < length:
        if state:
            delimiter = state.lstrip('f')
            if text[index] == '\\':
                index += 2
                if index > length and len(delimiter) == 1:
                    return state
            elif text.startswith(delimiter, index):
                index += len(delimiter)
                state = ''
            else:
                index += 1
            continue
        char = text[index]
        if char == '#':
            break
        opener = STRING_OPENER.match(text, index) if char in '"\'rRbBuUfF' else None
        if opener is not None and (index == 0 or not (text[index - 1].isalnum()
                                                      or text[index - 1] == '_')):
            quote = opener.group(1)
            index = opener.end()
            # An f-string state is marked with a leading 'f': its
            # replacement fields hold executable code.
            state = ('f' + quote if 'f' in opener.group(0)[:-len(quote)].lower()
                     else quote)
        else:
            index += 1
    # A single-quoted string not continued by a backslash ends here.
    return state if len(state.lstrip('f')) == 3 else ''


def _python_inside_string(hunk_lines: List[Tuple[str, str, int]]) -> List[str]:
    """Return, for each line of a Python hunk, the multiline string delimiter
    open at its start on its own side of the diff, or '' when it starts in
    code.

    Removed lines are read with the old side (removed and unchanged lines),
    added lines with the new side (added and unchanged lines). The hunk is
    read as if it starts in code, the same baseline as the pattern scan.
    """
    inside = [''] * len(hunk_lines)
    for side in ('-', '+'):
        state = ''
        for position, (kind, text, _) in enumerate(hunk_lines):
            if kind not in (' ', side):
                continue
            if kind == side and state:
                inside[position] = state
            state = _python_string_state(text, state)
    return inside


def _changed_string_states(hunk_lines: List[Tuple[str, str, int]], initial: str,
                           side: str) -> List[Tuple[str, int, str]]:
    """State at the start of each changed line on one side of a hunk.

    ``side`` is ``-`` or ``+``. Context lines belong to both sides. The
    other side's lines are skipped and do not move the string state.
    """
    state = initial
    found: List[Tuple[str, int, str]] = []
    for kind, text, number in hunk_lines:
        if kind not in (' ', side):
            continue
        if kind == side:
            found.append((text, number, state))
        state = _python_string_state(text, state)
    return found


def _hidden_removed_assertion(hunk_lines: List[Tuple[str, str, int]]) -> Optional[int]:
    """Return the line of a removed assertion hidden by a partial hunk.

    A partial hunk is read as code. A closing delimiter then looks like an
    opener, so an assertion after it is treated as string text and the
    weakened count stays at zero. Try each triple-quote delimiter the hunk
    contains. A removal counts only when that reading sees more hidden
    assertions removed than added. A replacement such as ``-assert old()``
    / ``+assert new()`` after the closer keeps equal counts and stays clean.
    """
    blob = '\n'.join(text for _, text, _ in hunk_lines)
    initials = [quote for quote in ('"""', "'''") if quote in blob]
    if not initials:
        return None

    def hidden(side: str, initial: str) -> List[int]:
        base = _changed_string_states(hunk_lines, '', side)
        alt = _changed_string_states(hunk_lines, initial, side)
        lines: List[int] = []
        for (text, number, base_state), (_, _, alt_state) in zip(base, alt):
            if not assertion(text, base_state) and assertion(text, alt_state):
                lines.append(number)
        return lines

    for initial in initials:
        removed = hidden('-', initial)
        added = hidden('+', initial)
        if len(removed) > len(added):
            return removed[0]
    return None


def _after_string(text: str, delimiter: str) -> Optional[str]:
    """Return the text after the string with the given delimiter (a triple
    quote, or a single quote continued from an earlier line) closes on this
    line, or None when it stays open. A backslash escapes the next character
    inside the string, as in _python_string_state."""
    index = 0
    while index < len(text):
        if text[index] == '\\':
            index += 2
        elif text.startswith(delimiter, index):
            return text[index + len(delimiter):]
        else:
            index += 1
    return None


def assertion(text: str, in_string: Union[bool, str] = False) -> bool:
    """Return whether a line holds an assertion statement. ``in_string`` is
    the delimiter of a multiline string opened on an earlier line that the
    line starts inside, or True when that delimiter is not known. Text up to
    the closing delimiter is string text, so an assertion in it, such as
    docstring text `self.assertTrue(ok)`, does not count. Only code after
    the string closes is checked. With True, the whole line is string text.
    """
    if isinstance(in_string, str) and in_string.startswith('f'):
        # A line inside a multiline f-string may be code in a replacement
        # field, for example `f"""{` / `self.assertTrue(ok)` / `}"""`.
        # Fail closed: check the whole line as code.
        in_string = False
    if in_string:
        rest = (_after_string(text, in_string)
                if isinstance(in_string, str) and len(in_string) in (1, 3) else None)
        if rest is None:
            return False
        text = rest
    if comment(text):
        return False
    stripped = text.strip()
    code = _code_text(stripped)
    if (ASSERTION.search(stripped) or UNITTEST_ASSERTION.search(code)
            or _pytest_fail_call(code) or _unittest_grouped_call(code)):
        return True
    if ';' not in stripped and ':' not in stripped:
        return False
    # Find an assert statement after a ';' separator, for example
    # `prepare(); assert ok()`, or after the ':' of a one-line compound
    # statement suite, for example `if ready: assert ok()`. Tokenize so a
    # ';' or ':' inside a string or a trailing comment is not a separator,
    # and count only a ':' outside brackets (a slice or dict ':' cannot
    # start a statement). A line that does not tokenize alone stops at the
    # open bracket or string; the tokens before that point are still
    # checked, and text inside an unclosed string is not.
    after_separator = False
    depth = 0
    try:
        for tok in tokenize.generate_tokens(io.StringIO(stripped + '\n').readline):
            if tok.type == tokenize.OP and (tok.string == ';' or (tok.string == ':' and depth == 0)):
                after_separator = True
            elif tok.type in (tokenize.NEWLINE, tokenize.NL, tokenize.COMMENT):
                continue
            else:
                if after_separator and tok.type == tokenize.NAME and tok.string == 'assert':
                    return True
                after_separator = False
                if tok.type == tokenize.OP and tok.string in '([{':
                    depth += 1
                elif tok.type == tokenize.OP and tok.string in ')]}':
                    depth = max(0, depth - 1)
        return False
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return False


def _inside_non_fstring(inside: Optional[List[str]], index: int) -> bool:
    """Return whether ``index`` starts inside a non-f-string literal."""
    return inside is not None and bool(inside[index]) and not inside[index].startswith('f')


def _implicit_call_tail(lines: List[Tuple[str, str, int]], index: int,
                        side: str, inside: Optional[List[str]]) -> Optional[int]:
    """Return the line that opens the call of an assertion head at index on side.

    Inside brackets Python joins lines without a backslash, so
    `(` / `self.assertEqual` / `(x, y)` / `)` is one call. The head line
    holds only the method reference. The next non-trivia line of `side`, or a
    context line, starts with the '(' that calls it. Lines of the other side
    and blank or `#` comment lines are skipped. Outside brackets those two
    lines are two statements; the hunk cannot show the bracket depth, so that
    rare form fails closed.
    """
    head = _code_text(lines[index][1].rstrip('\r\n')).rstrip()
    if not head or assertion(head) or not assertion(head + '('):
        return None
    other = '+' if side == '-' else '-'
    cursor = index + 1
    while cursor < len(lines):
        line_kind = lines[cursor][0]
        if line_kind == other:
            cursor += 1
            continue
        if line_kind not in (side, ' '):
            return None
        if _inside_non_fstring(inside, cursor):
            return None
        stripped = lines[cursor][1].strip()
        if not stripped or stripped.startswith('#'):
            cursor += 1
            continue
        break
    if cursor >= len(lines):
        return None
    if not lines[cursor][1].lstrip().startswith('('):
        return None
    return cursor


def _continued_assertion_groups(
        lines: List[Tuple[str, str, int]],
        inside: Optional[List[str]],
) -> Tuple[Dict[int, str], Set[int]]:
    """Join an assertion whose '(' is on a later continued line.

    self.assertEqual and pytest.fail require '(' on the receiver line.
    An explicit backslash puts that '(' on the next physical line. Each
    line alone is not an assertion, so deleting the whole call was silent.
    A context line is on the same side as the head. A line of the other
    side is not, so the join skips it and still takes the context tail.
    Return (head index -> joined text, tail indexes already counted).
    """
    heads: Dict[int, str] = {}
    tails: Set[int] = set()
    count = len(lines)
    index = 0
    while index < count:
        kind, text, _number = lines[index]
        if _inside_non_fstring(inside, index):
            index += 1
            continue
        if kind == ' ':
            if not _python_explicit_continuation(text):
                old_tail = _implicit_call_tail(lines, index, '-', inside)
                new_tail = _implicit_call_tail(lines, index, '+', inside)
                old_changed = old_tail is not None and lines[old_tail][0] == '-'
                new_changed = new_tail is not None and lines[new_tail][0] == '+'
                head_code = _code_text(text.rstrip('\r\n')).rstrip()
                if old_changed and new_tail is None:
                    if old_tail not in heads and old_tail not in tails:
                        heads[old_tail] = head_code + lines[old_tail][1].strip()
                elif new_changed and old_tail is None:
                    if new_tail not in heads and new_tail not in tails:
                        heads[new_tail] = head_code + lines[new_tail][1].strip()
                elif old_changed and new_changed:
                    if old_tail not in heads and old_tail not in tails:
                        heads[old_tail] = head_code + lines[old_tail][1].strip()
                    if new_tail not in heads and new_tail not in tails:
                        heads[new_tail] = head_code + lines[new_tail][1].strip()
            index += 1
            continue
        if kind not in '+-':
            index += 1
            continue
        if not _python_explicit_continuation(text):
            implicit = _implicit_call_tail(lines, index, kind, inside)
            if implicit is not None:
                heads[index] = _code_text(text.rstrip('\r\n')).rstrip() + lines[implicit][1].strip()
                tails.add(implicit)
            index += 1
            continue
        head_body = text.rstrip('\r\n')[:-1]
        # The receiver line has no call yet. Appending '(' is the call the
        # next physical line opens. A line that is already an assertion
        # stays on the per-line count.
        if assertion(head_body) or not assertion(head_body + '('):
            index += 1
            continue
        parts = [head_body]
        included: List[int] = []
        cursor = index + 1
        while cursor < count:
            line_kind = lines[cursor][0]
            # '-' joins old lines and context. '+' joins new lines and
            # context. The opposite marker belongs to the other side.
            if kind == '-' and line_kind not in '- ':
                if line_kind != '+':
                    break
                cursor += 1
                continue
            if kind == '+' and line_kind not in '+ ':
                if line_kind != '-':
                    break
                cursor += 1
                continue
            if _inside_non_fstring(inside, cursor):
                break
            piece = lines[cursor][1]
            included.append(cursor)
            if _python_explicit_continuation(piece):
                parts.append(piece.rstrip('\r\n')[:-1])
                cursor += 1
                continue
            parts.append(piece)
            break
        if not included:
            index += 1
            continue
        heads[index] = ''.join(parts)
        for tail in included:
            tails.add(tail)
        # A same-side tail is part of this call. Do not start another
        # group on it. A line of the other side can still be a head.
        index += 1
        while index < count and index in tails and lines[index][0] == kind:
            index += 1
    return heads, tails


def _python_tokens(source: str):
    """Normalize Python 3.12+ f-string token sequences into one STRING token."""
    start_type = getattr(tokenize, 'FSTRING_START', None)
    end_type = getattr(tokenize, 'FSTRING_END', None)
    if start_type is None or end_type is None:
        yield from tokenize.generate_tokens(io.StringIO(source).readline)
        return
    # The tokenizer's readline splits only on LF. splitlines() also splits
    # Unicode separators that may occur inside a valid string literal.
    offsets = [0]
    for line in source.split('\n')[:-1]:
        offsets.append(offsets[-1] + len(line) + 1)
    depth = 0
    first = None
    for item in tokenize.generate_tokens(io.StringIO(source).readline):
        if item.type == start_type:
            if depth == 0:
                first = item
            depth += 1
            continue
        if depth:
            if item.type == end_type:
                depth -= 1
                if depth == 0:
                    start = offsets[first.start[0] - 1] + first.start[1]
                    end = offsets[item.end[0] - 1] + item.end[1]
                    yield tokenize.TokenInfo(tokenize.STRING, source[start:end],
                                             first.start, item.end, first.line)
                    first = None
            continue
        yield item


def _direct_pytest_call(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == 'importorskip'
            and isinstance(node.func.value, ast.Name) and node.func.value.id == 'pytest')


def _removed_old_call(old_source: str, old_kinds: List[str]):
    """Return whether a visible old call overlaps removed lines, or None."""
    if len(old_source) > 131072:
        return None
    try:
        tree = _parse(old_source)
        for count, node in enumerate(ast.walk(tree)):
            if count >= 4096:
                return None
            if not _direct_pytest_call(node):
                continue
            first = node.func.value.lineno
            last = min(node.end_lineno, len(old_kinds))
            if any(old_kinds[line - 1] == '-' for line in range(first, last + 1)):
                return True
        return False
    except (SyntaxError, ValueError, SystemError, RecursionError, MemoryError, OverflowError):
        return None


def _provably_new_nested_call(old_source: str, new_source: str,
                              pieces: List[Tuple[str, str, int]],
                              old_positions: List[int], new_positions: List[int]) -> set:
    """Identify only a complete, uniquely nested insertion; otherwise abstain."""
    if len(old_source) > 131072 or len(new_source) > 131072:
        return set()
    try:
        old_tree, new_tree = _parse(old_source), _parse(new_source)
        def calls(tree: ast.AST) -> list:
            found = []
            for count, node in enumerate(ast.walk(tree)):
                if count >= 4096:
                    return []
                if _direct_pytest_call(node):
                    found.append(node)
            return found
        old_calls, new_calls = calls(old_tree), calls(new_tree)
        if len(old_calls) != 1 or len(new_calls) != 2:
            return set()
        for outer in new_calls:
            nested = next((node for node in ast.walk(outer)
                           if node is not outer and _direct_pytest_call(node)), None)
            if nested is None:
                continue
            if ast.dump(old_calls[0], include_attributes=False) == ast.dump(nested, include_attributes=False):
                return set()
            outer_line = outer.func.value.lineno
            nested_line = nested.func.value.lineno
            old_line = old_calls[0].func.value.lineno
            if not (1 <= outer_line <= len(pieces) and 1 <= nested_line <= len(pieces)
                    and 1 <= old_line <= len(old_positions)):
                return set()
            # The same unchanged hunk line must be executable as the old
            # outer call and the new outer call. It might be old string text.
            if old_positions[old_line - 1] != new_positions[outer_line - 1]:
                return set()
            # The outer callable must be unchanged context. The nested
            # callable must appear on an added line.
            if pieces[outer_line - 1][0] != ' ' or pieces[nested_line - 1][0] != '+':
                return set()
            return {(nested_line, nested.func.value.col_offset)}
    except (SyntaxError, ValueError, SystemError, RecursionError, MemoryError, OverflowError):
        pass
    return set()


def scan(sections: List[Section]) -> List[Signal]:
    result: List[Signal] = []
    for section in sections:
        old, new = section.old, section.new
        # A rename that leaves tests/ or keeps the file under tests/ with a name
        # pytest no longer collects (tests/test_api.py -> tests/api.py) drops
        # the whole module from the run.
        if old is not None and is_test(old) and (new is None or not is_test(new) or
                                                 (is_collected(old) and not is_collected(new)) or
                                                 (new is not None and unittest_moved_under_unimportable(old, new))):
            detail = 'test file deleted' if new is None else 'test file renamed to ' + new
            result.append((old, 0, 'deleted', detail))
            continue
        if new is None:
            continue
        test, config = is_test(new), is_config(new)
        # A deleted receiver or method in another hunk may be the same call.
        removed_hunks = [test and (
            any(kind == '-' and re.search(r'\b(?:pytest|importorskip)\b', text)
                for kind, text, _ in hunk.lines)
            or (any(kind == '-' for kind, text, _ in hunk.lines)
                and any(kind != '+' and re.search(r'\b(?:pytest|importorskip)\b', text)
                        for kind, text, _ in hunk.lines))) for hunk in section.hunks]
        removed_hunk_count = sum(removed_hunks)
        changed_hunks = []
        for position, candidate in enumerate(section.hunks):
            changed = next((number for kind, text, number in candidate.lines
                            if kind in '+-'), None)
            if changed is not None:
                changed_hunks.append((position, changed))
                if len(changed_hunks) == 2:
                    break
        toml = new.endswith('.toml')
        for hunk_index, hunk in enumerate(section.hunks):
            other_hunks_removed_call = removed_hunk_count > int(removed_hunks[hunk_index])
            hunk_result_start = len(result)
            removed = added = 0
            # None: the hunk has not shown a section header, so the section
            # is unknown and options are still reported.
            in_pytest_section = None
            # True after an added (or removed) header line changes which
            # section the following unchanged option lines belong to. Those
            # lines become active pytest options without a + line.
            section_activated = False
            # Under a generic [tool] header only dotted keys rooted at pytest
            # (pytest.ini_options.addopts = ...) configure pytest. tool_root
            # is the root of the key that owns the current line, or None
            # while unknown (fail closed: the line is scanned).
            generic_tool = False
            tool_root: Optional[str] = None
            # True after an added key line under a generic [tool] header that
            # is rooted at pytest (or whose root is unknown) until the next key
            # or header line. The unchanged value lines below such a key, for
            # example a multiline addopts list, become active pytest options
            # without a + line, the same as after an added section header.
            key_activated = False
            # The key that owns the current new-side line, such as addopts
            # or markers, or None while unknown (a partial hunk, or a line
            # that may be multiline string text): fail closed and scan it.
            # Collection and retry options act only in addopts, so the value
            # of another key, such as a markers description that names
            # --ignore, is not an option.
            option_key: Optional[str] = None
            toml_texts, toml_joined_by_removal, toml_open_continuation, toml_open_prefix = (
                _toml_option_texts(hunk.lines, hunk.start > 1)
                if config and toml else (None, set(), set(), set()))
            open_continuation_reported = False
            option_cache: Dict[str, List[Tuple[str, str]]] = {}
            toml_inside = (_toml_inside_string(hunk.lines, hunk.start > 1)
                           if config and toml else None)
            toml_removed_inside = (_toml_removed_inside_string(hunk.lines, hunk.start > 1)
                                   if config and toml else None)
            python_inside = (_python_inside_string(hunk.lines)
                             if test and new.endswith('.py') else None)
            assertion_heads, assertion_tails = (
                _continued_assertion_groups(hunk.lines, python_inside)
                if test else ({}, set()))
            # The visible addopts values of the hunk, as runs of positions.
            # A header or a line outside an addopts value ends a run. A new
            # key line starts one. Removed lines join the current run.
            value_runs: List[List[int]] = []
            value_run: List[int] = []
            # Quote still open in the new-side INI addopts value. A quote
            # opened on one line continues on the next line of that value.
            # ini_open_at is the line that opened a quote that is still open.
            ini_quote = ''
            ini_open_at: Optional[int] = None
            ini_ready: Dict[int, List[Tuple[str, str]]] = {}
            ini_bodies: Dict[int, str] = {}
            ini_emit: List[int] = []

            def fail_close_ini(start: Optional[int]) -> None:
                # An open quote that never closes in this value cannot hide
                # an option. Add the quote-stripped split for those lines.
                if start is None:
                    return
                for spot, body in ini_bodies.items():
                    if spot < start:
                        continue
                    merged = list(ini_ready.get(spot, []))
                    for item in _addopts_options(body, False):
                        if item not in merged:
                            merged.append(item)
                    ini_ready[spot] = merged
            for position, (kind, text, number) in enumerate(hunk.lines):
                header_line = False
                starts_value = False
                if config and kind == '-' and in_pytest_section is not False:
                    # Removing a header merges the options below it into the
                    # section above it. When that section is unknown (the
                    # hunk shows no earlier header), it may be the pytest
                    # section, so fail closed. A removed line that is surely
                    # text inside an old multiline TOML string is no header.
                    if (_config_section(text, toml) is not None and
                            not (toml_removed_inside is not None
                                 and toml_removed_inside[position])):
                        section_activated = True
                if config and kind != '-':
                    header = _config_section(text, toml)
                    if header is not None:
                        if toml_inside is not None and toml_inside[position]:
                            # The line may be multiline string text, not a
                            # header. Fail closed: it may enter the pytest
                            # section but never leave it.
                            if _pytest_section(header):
                                if in_pytest_section is not True:
                                    # An uncertain header never narrows scanning.
                                    generic_tool = False
                                in_pytest_section = True
                                section_activated = section_activated or kind == '+'
                        else:
                            in_pytest_section = _pytest_section(header)
                            section_activated = kind == '+'
                            generic_tool = header == 'tool'
                            tool_root = None
                        key_activated = False
                        header_line = True
                        option_key = None
                    else:
                        header_line = False
                        name = _config_key_name(text, toml)
                        if name != '':
                            if not (toml_inside is not None and toml_inside[position]):
                                option_key = name
                                starts_value = True
                            elif hunk.start > 1:
                                # The line may be a key or multiline string text.
                                option_key = None
                            if kind == '+' and name == 'addopts':
                                # A changed key that becomes addopts, such as
                                # markers renamed to addopts, makes its
                                # unchanged value lines below active options.
                                key_activated = True
                    key = CONFIG_KEY_ROOT.match(text) if generic_tool and not header_line else None
                    if key is not None:
                        if not (toml_inside is not None and toml_inside[position]):
                            tool_root = _config_key_root(key)
                            key_activated = kind == '+' and tool_root in ('pytest', None)
                        elif hunk.start > 1:
                            # The line may be a key or multiline string text,
                            # so the owning key is unknown: fail closed.
                            tool_root = None
                            key_activated = key_activated or kind == '+'
                if config:
                    # A header that may be multiline string text does not
                    # end the value: fail closed.
                    in_value = (not (header_line and not (toml_inside is not None
                                                          and toml_inside[position]))
                                and in_pytest_section is not False
                                and not (generic_tool and tool_root is not None
                                         and tool_root != 'pytest')
                                and option_key in (None, 'addopts'))
                    if (kind == '-' and in_value
                            and not (toml_removed_inside is not None and toml_removed_inside[position])
                            and (_config_section(text, toml) is not None
                                 or _config_key_name(text, toml) not in ('', None, 'addopts'))):
                        # A removed header or another key's line ends the
                        # old addopts value; it is not part of it.
                        in_value = False
                    if starts_value or not in_value:
                        if value_run:
                            value_runs.append(value_run)
                        value_run = []
                    if in_value:
                        value_run.append(position)
                    if not toml:
                        # A real new key ends the previous value. A continuation
                        # that contains '=' is not a key: its owner is unknown
                        # (option_key is None) and an open quote still applies.
                        if starts_value and option_key is not None:
                            if ini_quote:
                                fail_close_ini(ini_open_at)
                            ini_quote = ''
                            ini_open_at = None
                        if kind != '-' and in_value and (ini_quote or not comment(text, True)):
                            before = ini_quote
                            ini_ready[position], ini_quote = _ini_addopts_line(text, ini_quote)
                            ini_bodies[position] = text
                            if before == '' and ini_quote:
                                ini_open_at = position
                            elif not ini_quote:
                                ini_open_at = None
                        elif kind != '-':
                            if ini_quote:
                                fail_close_ini(ini_open_at)
                            ini_quote = ''
                            ini_open_at = None
                # A TOML line that starts with # may be multiline string text;
                # the comment-aware texts below decide what is an option.
                if comment(text, config) and toml_texts is None:
                    continue
                in_string = python_inside[position] if python_inside is not None else ''
                if position in assertion_tails:
                    line_assertion = False
                elif position in assertion_heads:
                    line_assertion = assertion(assertion_heads[position], in_string)
                else:
                    line_assertion = assertion(text, in_string)
                if test and kind == '-' and line_assertion:
                    removed += 1
                if kind != '+':
                    if not (config and kind != '-'
                            and (section_activated or key_activated
                                 or position in toml_joined_by_removal
                                 or position in toml_open_prefix)
                            and in_pytest_section is not False):
                        continue
                elif test and line_assertion:
                    added += 1
                if (config and in_pytest_section is not False
                        and not (generic_tool and tool_root is not None and tool_root != 'pytest')
                        and option_key in (None, 'addopts')):
                    option_texts = toml_texts[position] if toml_texts is not None else [text]
                    if position in toml_open_continuation and not open_continuation_reported:
                        # The joined value continues past the hunk, so the
                        # option that it builds is not visible: fail closed.
                        open_continuation_reported = True
                        result.append((new, number, 'uncertain',
                                       'TOML line continuation continues past the hunk'))
                    if position in toml_open_prefix:
                        # The line may continue a value from before the hunk,
                        # so the option that it builds is not visible.
                        result.append((new, number, 'uncertain',
                                       'TOML line continuation may start before the hunk'))
                    seen_details = set()
                    # Decoded TOML escapes (\n, \r) produce whitespace that
                    # pytest's shlex-based addopts split treats as a
                    # separator. A form feed or vertical tab is not a
                    # separator there, so it stays inside one token.
                    # A long joined continuation value is shared by every
                    # line of its group: find its options only once.
                    for option_text in option_texts:
                        if not toml and position in ini_ready:
                            # Emit after the value ends, so an unclosed quote
                            # can still add the quote-stripped split.
                            ini_emit.append(position)
                            break
                        found = option_cache.get(option_text)
                        if found is None:
                            found = option_cache[option_text] = _addopts_options(option_text, toml)
                        for label, detail in found:
                            if detail not in seen_details:
                                seen_details.add(detail)
                                result.append((new, number, label, 'added ' + detail))
            if ini_quote:
                fail_close_ini(ini_open_at)
            emitted_ini: Set[int] = set()
            for spot in ini_emit:
                if spot in emitted_ini or spot not in ini_ready:
                    continue
                emitted_ini.add(spot)
                spot_number = hunk.lines[spot][2]
                seen_ini: Set[str] = set()
                for label, detail in ini_ready[spot]:
                    if detail not in seen_ini:
                        seen_ini.add(detail)
                        result.append((new, spot_number, label, 'added ' + detail))
            if config:
                if value_run:
                    value_runs.append(value_run)
                known_details = {signal[3][len('added '):] for signal in result[hunk_result_start:]
                                 if signal[3].startswith('added ')}
                result.extend(_argument_signals(new, hunk.lines, value_runs, toml, known_details))
            if test:
                # Tokenize the new side of the hunk, including unchanged context.
                # Keep tokens emitted before an incomplete fragment raises an error.
                pieces = [(kind, text, number) for kind, text, number in hunk.lines
                          if kind != '-']
                # 1-based piece numbers of kept lines that directly follow a
                # removed code line. A removal between two kept lines of a
                # skip/xfail/collect_ignore construct changes it without a
                # + line. Removed blank and comment lines change nothing.
                # A removed block of only reason= string lines changes no
                # condition, so it does not mark the next kept line.
                # string_deleted holds the marks whose removed block is only
                # plain strings inside a reason that is constant concatenation.
                # That block changes only the message. A call or operator on
                # the reason, such as .format(), can turn an error into a skip.
                deleted_before: Set[int] = set()
                string_deleted: Set[int] = set()
                removed_block: List[str] = []
                reason_only = True
                kept = 0
                hunk_lines = hunk.lines
                index = 0
                while index < len(hunk_lines):
                    kind, text, _ = hunk_lines[index]
                    if kind == '-':
                        if text.strip() and not comment(text):
                            removed_block.append(text)
                            reason_only = reason_only and bool(REASON_LINE.match(text))
                        index += 1
                        continue
                    kept += 1
                    if removed_block and not reason_only:
                        deleted_before.add(kept)
                        # A removed trailing comma can separate the reason
                        # from a later positional argument. Look past blank
                        # lines, comments and an added replacement to see it.
                        start = index
                        if _string_only_block(
                                removed_block,
                                lambda: _removed_comma_merges(hunk_lines, start),
                                _neighbor_code(hunk_lines, start, 'before'),
                                _neighbor_code(hunk_lines, start, 'after'),
                                hunk_lines,
                                start):
                            string_deleted.add(kept)
                    removed_block = []
                    reason_only = True
                    index += 1
                result.extend(_scan_python_patterns(pieces, new, config, hunk.start > 1,
                                                    deleted_before, string_deleted))
                # An unchanged pytest.skip(, pytest.xfail( or .skipTest( runs
                # only when the code around it lets it. A code change in the
                # same hunk, such as `if False:` to `if True:` above it, can
                # activate it without touching the call. Report uncertainty,
                # as for pytest.importorskip.
                # A change inside the call's own arguments (such as its
                # reason text) does not count: the call skips either way.
                # A change to the rest of its statement does count, as in
                # `pytest.skip("x") if (` / `False` / `) else None`.
                code_changes = [(kind, number) for kind, text, number in hunk.lines
                                if kind in '+-' and text.strip() and not comment(text)]
                if code_changes:
                    reported = {signal[1] for signal in result[hunk_result_start:]}
                    for first, last, trailing, detail in _visible_unconditional_skips(pieces, new, config):
                        if first in reported:
                            continue
                        # A removed line carries the number of the next new
                        # line, so a removal right above the call is outside,
                        # and a removal just before the closing line is inside.
                        # An added closing line with code after its ')' is
                        # outside: that code may be a guard.
                        outside = [number for kind, number in code_changes
                                   if not (first < number < last
                                           or (first < number == last
                                               and (kind == '-' or not trailing))
                                           or (kind == '+' and number == first))]
                        if outside:
                            result.append((new, outside[0], 'uncertain',
                                           'nearby change may affect existing ' + detail))
                            break
                piece_positions = [i for i, (kind, _, _) in enumerate(hunk.lines) if kind != '-']
                removed_positions = [i for i, (kind, text, _) in enumerate(hunk.lines)
                                     if kind == '-' and not comment(text)]
                changed_positions = [i for i, (kind, _, _) in enumerate(hunk.lines) if kind in '+-']
                source = '\n'.join(text for _, text, _ in pieces) + '\n'
                # Without earlier lines, the hunk may start inside a string.
                ambiguous_string_context = hunk.start > 1
                tokens = []
                statement_boundaries = set()
                incomplete = False
                processed_line = 0
                try:
                    for item in _python_tokens(source):
                        processed_line = max(processed_line, item.end[0])
                        if item.type == tokenize.ERRORTOKEN and not item.string.isspace():
                            incomplete = True
                        if item.type == tokenize.NEWLINE:
                            statement_boundaries.add(len(tokens))
                        if item.type not in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE,
                                             tokenize.INDENT, tokenize.DEDENT,
                                             tokenize.ENCODING, tokenize.ENDMARKER):
                            tokens.append(item)
                except (IndentationError, tokenize.TokenError):
                    incomplete = True
                boundary_positions = sorted(statement_boundaries)
                # Precompute call ends and added-token positions in linear time.
                stack = []
                closes = {}
                for position, item in enumerate(tokens):
                    if item.string == '(':
                        stack.append(position)
                    elif item.string == ')' and stack:
                        closes[stack.pop()] = position
                added_by_position = {}
                for position, item in enumerate(tokens):
                    for index in range(max(1, item.start[0]), min(item.end[0], len(pieces)) + 1):
                        if pieces[index - 1][0] == '+':
                            added_by_position[position] = pieces[index - 1][2]
                            break
                added_positions = list(added_by_position)
                # Pair replacements by contiguous edit blocks. Removed lines
                # share a new-file cursor and cannot be paired by line number.
                removed_call_lines = set()
                # The old side includes unchanged context. Tokenizing it avoids
                # claiming a call is new when only part of it was replaced.
                old_source = '\n'.join(text for kind, text, _ in hunk.lines if kind != '+') + '\n'
                old_tokens = []
                old_incomplete = False
                try:
                    for item in _python_tokens(old_source):
                        if item.type == tokenize.ERRORTOKEN and not item.string.isspace():
                            old_incomplete = True
                        if item.type not in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE,
                                             tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER):
                            old_tokens.append(item.string)
                except (IndentationError, tokenize.TokenError):
                    old_incomplete = True
                old_positions = [position for position, (kind, _, _) in enumerate(hunk.lines)
                                 if kind != '+']
                provably_new_nested = _provably_new_nested_call(old_source, source, pieces,
                                                               old_positions, piece_positions)
                old_text = ' '.join(old_tokens)
                old_visible = bool(re.search(r'\bpytest(?:\s|\))*\.\s*importorskip\b', old_text))
                if not old_visible:
                    old_visible = bool(re.search(r'\bpytest(?:\s|\))*\.\s*importorskip\b', old_source))
                if not old_visible:
                    # Parser versions may not understand newer f-string syntax.
                    # Ambiguous old text must not be declared a new call.
                    old_visible = (bool(re.search(r'\bpytest\b', old_source))
                                   and bool(re.search(r'\bimportorskip\b', old_source)))
                if not old_visible and old_incomplete:
                    old_visible = bool(re.search(r'\bimportorskip\b', old_source))
                old_kinds = [kind for kind, _, _ in hunk.lines if kind != '+']
                removed_old_call = _removed_old_call(old_source, old_kinds)
                # On incomplete fragments, preserve uncertainty when a visible
                # old call cannot be associated with the removed lines.
                old_call_modified = removed_old_call is True or (removed_old_call is None and old_visible)
                edit_block = []
                def collect_replacements() -> None:
                    removed_text = '\n'.join(text for kind, text, _ in edit_block
                                             if kind == '-' and not comment(text))
                    if re.search(r'\bpytest(?:[\s\\]|\))*\.[\s\\]*importorskip\b', removed_text):
                        removed_call_lines.update(number for kind, _, number in edit_block if kind == '+')
                for edit in hunk.lines:
                    if edit[0] == ' ':
                        collect_replacements()
                        edit_block = []
                    else:
                        edit_block.append(edit)
                collect_replacements()
                removed_delimiter = any(kind == '-' and ('"""' in text or "'''" in text)
                                        for kind, text, _ in hunk.lines)
                matched_tokens = set()
                matched_pytest = set()
                visible_call = False
                unreported_positions = []
                reported_ranges = []
                for index, token in enumerate(tokens):
                    if (token.type != tokenize.NAME or token.string != 'pytest'
                            or (index and tokens[index - 1].string == '.')):
                        continue
                    end = index + 1
                    opening = index - 1
                    wraps_name = True
                    while end < len(tokens) and tokens[end].string == ')':
                        if (opening < 0 or tokens[opening].string != '('
                                or closes.get(opening) != end):
                            wraps_name = False
                        elif opening > 0:
                            before = tokens[opening - 1]
                            if (opening not in statement_boundaries and
                                    ((before.type == tokenize.NAME and not keyword.iskeyword(before.string))
                                     or before.string in (')', ']'))):
                                wraps_name = False
                        opening -= 1
                        end += 1
                    if [t.string for t in tokens[end:end + 2]] != ['.', 'importorskip']:
                        continue
                    if not wraps_name:
                        # The receiver is the result of a call, not pytest.
                        matched_tokens.add(end + 1)
                        matched_pytest.add(index)
                        continue
                    open_index = end + 2
                    wraps_callable = True
                    while open_index < len(tokens) and tokens[open_index].string == ')':
                        if (opening < 0 or tokens[opening].string != '('
                                or closes.get(opening) != open_index):
                            wraps_callable = False
                        elif opening > 0:
                            before = tokens[opening - 1]
                            if (opening not in statement_boundaries and
                                    ((before.type == tokenize.NAME and not keyword.iskeyword(before.string))
                                     or before.string in (')', ']'))):
                                wraps_callable = False
                        opening -= 1
                        open_index += 1
                    if not wraps_callable:
                        matched_tokens.add(end + 1)
                        matched_pytest.add(index)
                        continue
                    if open_index >= len(tokens) or tokens[open_index].string != '(':
                        changed = next((added_by_position[p] for p in range(index, end + 2)
                                        if p in added_by_position), None)
                        if changed is not None:
                            result.append((new, changed, 'uncertain',
                                           'pytest.importorskip callable in partial hunk'))
                        matched_tokens.add(end + 1)
                        continue
                    matched_tokens.add(end + 1)
                    matched_pytest.add(index)
                    visible_call = True
                    call_result_start = len(result)
                    added_line = next((added_by_position[p] for p in range(index, open_index + 1)
                                       if p in added_by_position), None)
                    if added_line is not None:
                        boundary = bisect.bisect_right(boundary_positions, index)
                        crosses_statement = (boundary < len(boundary_positions)
                                             and boundary_positions[boundary] <= open_index)
                        proven_nested = False
                        if provably_new_nested and not other_hunks_removed_call:
                            token_line, token_column = token.start
                            byte_column = len(pieces[token_line - 1][1][:token_column].encode('utf-8'))
                            proven_nested = (token_line, byte_column) in provably_new_nested
                        if (incomplete or ambiguous_string_context or (not proven_nested and (other_hunks_removed_call or added_line in removed_call_lines
                                or (old_visible and old_call_modified))) or crosses_statement):
                            result.append((new, added_line, 'uncertain', 'modified or partial pytest.importorskip call'))
                        else:
                            result.append((new, added_line, 'skip', 'added pytest.importorskip('))
                    else:
                        close = closes.get(open_index, len(tokens) - 1)
                        pos = bisect.bisect_left(added_positions, open_index + 1)
                        if pos < len(added_positions) and added_positions[pos] <= close:
                            changed_line = added_by_position[added_positions[pos]]
                            result.append((new, changed_line, 'uncertain',
                                           'modified pytest.importorskip call'))
                        elif pieces:
                            start_pos = piece_positions[token.start[0] - 1]
                            last_token_line = min(tokens[close].end[0], len(pieces))
                            last_pos = piece_positions[last_token_line - 1]
                            removed_pos = bisect.bisect_left(removed_positions, start_pos)
                            if removed_pos < len(removed_positions) and removed_positions[removed_pos] <= last_pos:
                                changed_line = hunk.lines[removed_positions[removed_pos]][2]
                                result.append((new, changed_line, 'uncertain',
                                               'modified pytest.importorskip call'))
                            elif removed_delimiter:
                                result.append((new, pieces[token.start[0] - 1][2], 'uncertain',
                                               'removed multiline string delimiter near pytest.importorskip'))
                    if len(result) == call_result_start:
                        unreported_positions.append(piece_positions[token.start[0] - 1])
                    else:
                        close = closes.get(open_index, len(tokens) - 1)
                        end_line = min(tokens[close].end[0], len(pieces))
                        reported_ranges.append((piece_positions[token.start[0] - 1],
                                                piece_positions[end_line - 1]))
                # A receiver may change while the rest of its call lies outside
                # a zero-context hunk.
                for index, token in enumerate(tokens):
                    if (index not in matched_pytest and token.type == tokenize.NAME
                            and token.string == 'pytest'
                            and 0 < token.start[0] <= len(pieces)
                            and pieces[token.start[0] - 1][0] == '+'
                            and not (index + 2 < len(tokens) and tokens[index + 1].string == '.'
                                     and tokens[index + 2].type == tokenize.NAME
                                     and tokens[index + 2].string != 'importorskip')
                            and (hunk.start > 1 or incomplete
                                 or pieces[token.start[0] - 1][1].split('#', 1)[0].strip() == 'pytest'
                                 or pieces[token.start[0] - 1][1].split('#', 1)[0].rstrip().endswith(('\\', '.')))):
                        result.append((new, pieces[token.start[0] - 1][2], 'uncertain',
                                       'pytest receiver in partial hunk'))
                # A zero-context diff can omit the receiver of an added call.
                for index, token in enumerate(tokens):
                    if (index in matched_tokens or token.type != tokenize.NAME
                            or token.string != 'importorskip' or index < 1
                            or tokens[index - 1].string != '.'
                            or (index >= 2 and tokens[index - 2].type == tokenize.NAME)):
                        continue
                    candidates = [token]
                    if index + 1 < len(tokens) and tokens[index + 1].string == '(':
                        candidates.append(tokens[index + 1])
                    for candidate in candidates:
                        line = candidate.start[0]
                        if 0 < line <= len(pieces) and pieces[line - 1][0] == '+':
                            result.append((new, pieces[line - 1][2], 'uncertain',
                                           'importorskip receiver outside partial hunk'))
                            matched_tokens.add(index)
                            break
                # A zero-context hunk can omit a continued receiver and dot.
                if hunk.start > 1:
                    for index, token in enumerate(tokens):
                        if (index in matched_tokens or token.type != tokenize.NAME
                                or token.string != 'importorskip'):
                            continue
                        candidates = [token]
                        if index + 1 < len(tokens) and tokens[index + 1].string == '(':
                            candidates.append(tokens[index + 1])
                        for candidate in candidates:
                            line = candidate.start[0]
                            if 0 < line <= len(pieces) and pieces[line - 1][0] == '+':
                                result.append((new, pieces[line - 1][2], 'uncertain',
                                               'importorskip receiver outside partial hunk'))
                                break
                # Hunk boundaries can hide a triple-quoted string's opening
                # delimiter. Treat candidates inside such strings as uncertain.
                for token in tokens:
                    if token.type != tokenize.STRING:
                        continue
                    line = token.start[0]
                    end_line = min(token.end[0], len(pieces))
                    if re.match(r'(?i)^[rub]*f', token.string):
                        try:
                            if len(token.string) > 131072:
                                raise ValueError('f-string exceeds inspection limit')
                            expression = _parse(token.string, 'eval')
                        except (SyntaxError, ValueError, SystemError, RecursionError, MemoryError, OverflowError):
                            for index in range(line, end_line + 1):
                                if pieces[index - 1][0] == '+':
                                    result.append((new, pieces[index - 1][2], 'uncertain', 'cannot inspect f-string'))
                                    break
                            else:
                                if 'importorskip' in token.string:
                                    for kind, text, number in hunk.lines:
                                        if kind in '+-':
                                            result.append((new, number, 'uncertain', 'cannot inspect f-string'))
                                            break
                            continue
                        for node in ast.walk(expression):
                            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                                    and node.func.attr == 'importorskip'
                                    and isinstance(node.func.value, ast.Name)
                                    and node.func.value.id == 'pytest'):
                                visible_call = True
                                call_result_start = len(result)
                                call_line = line + node.lineno - 1
                                last_line = min(line + node.end_lineno - 1, len(pieces))
                                if pieces[line - 1][0] == '+' and line < call_line:
                                    result.append((new, pieces[line - 1][2], 'uncertain', 'added f-string prefix or delimiter'))
                                for index in range(call_line, last_line + 1):
                                    if pieces[index - 1][0] == '+':
                                        func_end = line + node.func.end_lineno - 1
                                        changed_line = pieces[index - 1][2]
                                        if (not incomplete and not ambiguous_string_context and not other_hunks_removed_call and index <= func_end and changed_line not in removed_call_lines
                                                and not (old_visible and old_call_modified)):
                                            result.append((new, pieces[index - 1][2], 'skip', 'added pytest.importorskip('))
                                        else:
                                            result.append((new, pieces[index - 1][2], 'uncertain', 'modified pytest.importorskip call'))
                                        break
                                else:
                                    removed_pos = bisect.bisect_left(removed_positions, piece_positions[call_line - 1])
                                    if removed_pos < len(removed_positions) and removed_positions[removed_pos] <= piece_positions[last_line - 1]:
                                        changed_line = hunk.lines[removed_positions[removed_pos]][2]
                                        result.append((new, changed_line, 'uncertain', 'modified pytest.importorskip call'))
                                    elif removed_delimiter:
                                        result.append((new, pieces[call_line - 1][2], 'uncertain',
                                                       'removed multiline string delimiter near pytest.importorskip'))
                                if len(result) == call_result_start:
                                    # Lines beginning with # can be f-string text,
                                    # including executable replacement expressions.
                                    token_start = piece_positions[line - 1]
                                    token_end = piece_positions[end_line - 1]
                                    changed_index = bisect.bisect_left(changed_positions, token_start)
                                    if changed_index < len(changed_positions) and changed_positions[changed_index] <= token_end:
                                        changed_line = hunk.lines[changed_positions[changed_index]][2]
                                        result.append((new, changed_line, 'uncertain',
                                                       'changed f-string may affect pytest.importorskip'))
                                    else:
                                        unreported_positions.append(piece_positions[call_line - 1])
                                if len(result) != call_result_start:
                                    reported_ranges.append((piece_positions[call_line - 1],
                                                            piece_positions[last_line - 1]))
                    elif line == end_line and '{' in token.string and 'importorskip' in token.string:
                        if 0 < line <= len(pieces) and pieces[line - 1][0] == '+':
                            result.append((new, pieces[line - 1][2], 'uncertain', 'possible f-string expression in partial hunk'))
                    elif line != end_line:
                        for index in range(line, end_line + 1):
                            kind, text, number = pieces[index - 1]
                            if kind == '+' and re.search(r'\bimportorskip\b', text):
                                result.append((new, number, 'uncertain', 'importorskip within multiline string or partial hunk'))
                # Any nearby edit can change whether a visible call executes.
                # Report uncertainty rather than asserting the call is new.
                if visible_call and not any('importorskip' in signal[3]
                                            for signal in result[hunk_result_start:]):
                    for kind, text, number in hunk.lines:
                        if kind in '+-':
                            result.append((new, number, 'uncertain',
                                           'nearby change may affect pytest.importorskip'))
                            break
                # A newly reported call can itself have side effects. Do not
                # assume its changed lines cannot affect another visible call.
                if unreported_positions and reported_ranges:
                    for kind, text, number in hunk.lines:
                        if kind in '+-':
                            result.append((new, number, 'uncertain',
                                           'nearby change may affect another pytest.importorskip'))
                            break
                # A change elsewhere in the same file can affect a visible
                # existing call, such as a module-level guard read by a test.
                if unreported_positions:
                    for changed_hunk, number in changed_hunks:
                        if changed_hunk != hunk_index:
                            result.append((new, number, 'uncertain',
                                           'change in another hunk may affect pytest.importorskip'))
                            break
                if incomplete:
                    # Unread context can contain the call whose arguments changed.
                    unread = pieces[max(0, processed_line - 1):]
                    if any(re.search(r'\bimportorskip\b', text)
                           for _, text, _ in unread):
                        for kind, text, number in hunk.lines:
                            if kind in '+-':
                                result.append((new, number, 'uncertain',
                                               'unparsed importorskip in partial hunk'))
                                break
                # A partial hunk may start inside a multiline f-string, where
                # a hash-prefixed line can contain executable expressions.
                if hunk.start > 1:
                    signaled_lines = {signal[1] for signal in result[hunk_result_start:]
                                      if 'importorskip' in signal[3]}
                    has_change = any(kind in '+-' for kind, _, _ in hunk.lines)
                    for kind, text, number in hunk.lines:
                        if (kind in '+ ' and has_change and comment(text) and re.search(r'\bimportorskip\b', text)
                                and number not in signaled_lines):
                            result.append((new, number, 'uncertain',
                                           'possible importorskip in partial string context'))
                            signaled_lines.add(number)
            if test and hunk.start > 1 and new.endswith('.py'):
                hidden = _hidden_removed_assertion(hunk.lines)
                if hidden is not None:
                    result.append((new, hidden, 'uncertain',
                                   'partial hunk may start inside a multiline string'))
            if test and removed > added:
                result.append((new, hunk.start, 'weakened',
                               'removed {} assertion line(s), added {}'.format(removed, added)))
    return result
