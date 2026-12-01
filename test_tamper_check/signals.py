import ast
import bisect
import io
import keyword
import re
import tokenize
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
        tree = ast.parse(old_source)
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
    except (SyntaxError, ValueError, RecursionError, MemoryError, OverflowError):
        return None


def _provably_new_nested_call(old_source: str, new_source: str,
                              pieces: List[Tuple[str, str, int]],
                              old_positions: List[int], new_positions: List[int]) -> set:
    """Identify only a complete, uniquely nested insertion; otherwise abstain."""
    if len(old_source) > 131072 or len(new_source) > 131072:
        return set()
    try:
        old_tree, new_tree = ast.parse(old_source), ast.parse(new_source)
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
    except (SyntaxError, ValueError, RecursionError, MemoryError, OverflowError):
        pass
    return set()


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
        for hunk_index, hunk in enumerate(section.hunks):
            other_hunks_removed_call = removed_hunk_count > int(removed_hunks[hunk_index])
            hunk_result_start = len(result)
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
            if test:
                # Tokenize the new side of the hunk, including unchanged context.
                # Keep tokens emitted before an incomplete fragment raises an error.
                pieces = [(kind, text, number) for kind, text, number in hunk.lines
                          if kind != '-']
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
                removed_delimiter = any(kind == '-' and ('"""' in text or "\'\'\'" in text)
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
                            expression = ast.parse(token.string, mode='eval')
                        except (SyntaxError, ValueError, RecursionError, MemoryError, OverflowError):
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
            if test and removed > added:
                result.append((new, hunk.start, 'weakened',
                               'removed {} assertion line(s), added {}'.format(removed, added)))
    return result
