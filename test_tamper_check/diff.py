import re
from typing import List, Optional, Tuple

from .paths import is_collected, is_config, is_test


class DiffError(Exception):
    pass


class Hunk:
    def __init__(self, start: int) -> None:
        self.start = start
        self.lines: List[Tuple[str, str, int]] = []


class Section:
    def __init__(self) -> None:
        self.old: Optional[str] = None
        self.new: Optional[str] = None
        self.hunks: List[Hunk] = []


HEADER = ('deleted file mode', 'new file mode', 'index ', 'similarity index',
          'dissimilarity index', 'rename from ', 'rename to ', 'old mode',
          'new mode', 'copy from ', 'copy to ', 'Binary files ')
HUNK = re.compile(r'^@@ -([0-9]+)(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@')
BINARY_BLOCK = re.compile(r'^(?:literal|delta) [0-9]+$')
BASE85_LINE = re.compile(r'^[A-Za-z][0-9A-Za-z!#$%&()*+\-;<=>?@^_`{|}~]+$')
NO_NEWLINE = '\\ No newline at end of file'
# Git's empty blob for each supported object format.
# SHA-1 names are 40 hex digits. SHA-256 names are 64. A diff index line has
# no object-format field. A prefix of either empty blob is also a legal
# abbreviation of a different blob in the other format (Codex r4807226094,
# r4807365722).
_SHA1_HEXSZ = 40
_SHA1_EMPTY = 'e69de29bb2d1d6434b8b29ae775ad8c2e48c5391'
_SHA256_EMPTY = '473a0f4c3be8a93681a267e3b1e9a7dcda1185436fe141f7749120a303721813'
_INDEX_PAIR = re.compile(r'^index ([0-9a-f]+)\.\.([0-9a-f]+)(?: [0-7]+)?$')


def fail(line: int, message: str) -> None:
    raise DiffError('line {}: {}'.format(line, message))


def symlink_mode(line: str) -> bool:
    """True when a Git header records file mode 120000."""
    if line.startswith('index '):
        parts = line.split(' ')
        return len(parts) >= 3 and parts[-1] == '120000'
    if line.startswith(('deleted file mode ', 'new file mode ', 'old mode ', 'new mode ')):
        return line.rsplit(' ', 1)[-1] == '120000'
    return False


def rename_path(path: str, number: int) -> str:
    if not path.startswith('"'):
        if not path:
            fail(number, 'bad rename path')
        return path
    if len(path) < 2 or not path.endswith('"'):
        fail(number, 'bad rename path')
    decoded = bytearray()
    escapes = {'a': 7, 'b': 8, 't': 9, 'n': 10, 'v': 11, 'f': 12, 'r': 13, '"': 34, '\\': 92}
    i = 1
    while i < len(path) - 1:
        char = path[i]
        if char != '\\':
            if char == '"':
                fail(number, 'bad rename path')
            decoded.extend(char.encode('utf-8'))
            i += 1
            continue
        i += 1
        if i >= len(path) - 1:
            fail(number, 'bad rename path')
        char = path[i]
        if char in escapes:
            decoded.append(escapes[char])
            i += 1
        elif i + 2 < len(path) - 1 and re.fullmatch(r'[0-7]{3}', path[i:i+3]):
            value = int(path[i:i+3], 8)
            if value > 255:
                fail(number, 'bad rename path')
            decoded.append(value)
            i += 3
        else:
            fail(number, 'bad rename path')
    try:
        value = decoded.decode('utf-8')
    except UnicodeDecodeError:
        fail(number, 'bad rename path')
    if not value:
        fail(number, 'bad rename path')
    return value


def _take_git_path(body: str, number: int) -> Tuple[str, str]:
    """Return one Git path token and the text after it.

    A quoted token uses Git's C-style quotes. `/dev/null` and an unquoted
    path end at the next space.
    """
    if body.startswith('"'):
        index = 1
        while index < len(body):
            if body[index] == '\\':
                index += 2
                continue
            if body[index] == '"':
                token = body[:index + 1]
                return rename_path(token, number), body[index + 1:]
            index += 1
        fail(number, 'bad binary marker')
    if body == '/dev/null' or body.startswith('/dev/null '):
        return '/dev/null', body[len('/dev/null'):]
    space = body.find(' ')
    if space < 0:
        if not body:
            fail(number, 'bad binary marker')
        return body, ''
    return body[:space], body[space:]


def binary_marker_paths(line: str, number: int, expect_left: Optional[str] = None,
                         expect_right: Optional[str] = None) -> Tuple[str, str]:
    """The old and new paths in `Binary files <old> and <new> differ`.

    Git leaves this line unquoted when a path contains spaces. The two
    paths are the header paths joined by ` and `, so a path may itself
    contain ` and `. The header paths select that split.
    """
    prefix = 'Binary files '
    suffix = ' differ'
    if not line.startswith(prefix) or not line.endswith(suffix):
        fail(number, 'bad binary marker')
    body = line[len(prefix):-len(suffix)]
    if (expect_left is not None and expect_right is not None
            and body == expect_left + ' and ' + expect_right):
        return expect_left, expect_right
    left, rest = _take_git_path(body, number)
    if not rest.startswith(' and '):
        fail(number, 'bad binary marker')
    right, tail = _take_git_path(rest[len(' and '):], number)
    if tail:
        fail(number, 'bad binary marker')
    return left, right


def path_line(line: str, prefix: str, number: int) -> Optional[str]:
    path = line[4:]
    if path.endswith('\t'):
        path = path[:-1]
    if path == '/dev/null':
        return None
    if path.startswith('"'):
        path = rename_path(path, number)
    if not path.startswith(prefix) or len(path) == len(prefix):
        fail(number, 'bad path')
    return path[len(prefix):]


def diff_paths_match(raw: str, old: Optional[str], new: Optional[str], number: int) -> bool:
    """Bind file headers to the diff header, including Git-quoted paths."""
    left_path = old if old is not None else new
    right_path = new if new is not None else old
    if left_path is None or right_path is None:
        return False
    left, right = 'a/' + left_path, 'b/' + right_path
    if raw == left + ' ' + right:
        return True
    quoted = r'"(?:[^"\\]|\\.)*"'
    if raw.startswith('"'):
        match = re.match('(' + quoted + r') (.*)\Z', raw)
        if not match or rename_path(match.group(1), number) != left:
            return False
        remainder = match.group(2)
    elif raw.startswith(left + ' '):
        remainder = raw[len(left) + 1:]
    else:
        return False
    if remainder.startswith('"'):
        return bool(re.fullmatch(quoted, remainder) and rename_path(remainder, number) == right)
    return remainder == right


def _index_pair(line: str, number: int) -> Tuple[str, str]:
    """The two blob ids on an `index` header, or an input error."""
    match = _INDEX_PAIR.fullmatch(line)
    if match is None:
        fail(number, 'bad index line')
    return match.group(1), match.group(2)


def _proves_sha256(token: str, sibling: str) -> bool:
    """True when an index id is too long to be a SHA-1 object name."""
    return len(token) > _SHA1_HEXSZ or len(sibling) > _SHA1_HEXSZ


def _empty_blob(token: str, sibling: str) -> bool:
    """True when token names the empty blob for a format this index line proves.

    An id longer than 40 hex digits proves SHA-256, so only a SHA-256 empty
    prefix counts. Otherwise the format is ambiguous. A proper prefix of the
    SHA-1 empty blob, such as `e69d`, is then a legal SHA-256 abbreviation of
    a different blob (Codex r4807365722). Count the SHA-1 empty blob only as
    its full 40-hex name. A SHA-256 prefix such as `473a` stays rejected here.
    """
    if len(token) < 4:
        return False
    if _proves_sha256(token, sibling):
        return _SHA256_EMPTY.startswith(token)
    return token == _SHA1_EMPTY


def _absent_blob(token: str) -> bool:
    """True when token is Git's all-zero id for a missing side."""
    return len(token) >= 4 and not token.strip('0')


def _require_content_free(created: bool, deleted: bool, saw_old_mode: bool,
                          saw_new_mode: bool, index_line: Optional[str],
                          binary: bool, number: int) -> None:
    """Reject a section that has no `---`/`+++` body unless the headers prove
    there is no hidden text.

    A binary marker, a mode-only change with the same blob on both sides,
    or an empty-file creation or deletion is complete. An `index` line
    alone, `new file mode` with a non-empty blob, or `old mode`/`new mode`
    with no index line can omit a hunk that removes assertions or adds skips.
    """
    if binary:
        return
    if saw_old_mode and saw_new_mode and not created and not deleted:
        # Git prints `index` after `old mode`/`new mode` when the blob
        # changes. Stopping before that line is not a pure mode change
        # (Codex r4807565702). Equal ids are the proof the blob is unchanged.
        if index_line is None:
            fail(number, 'truncated diff')
        left, right = _index_pair(index_line, number)
        if left != right:
            fail(number, 'truncated diff')
        return
    if index_line is not None and (created or deleted):
        left, right = _index_pair(index_line, number)
        if created and not deleted and _absent_blob(left) and _empty_blob(right, left):
            return
        if deleted and not created and _empty_blob(left, right) and _absent_blob(right):
            return
    fail(number, 'truncated diff')


def parse(text: str) -> List[Section]:
    if text.startswith('\ufeff'):
        raise DiffError('UTF-8 BOM is not allowed')
    if not text.strip():
        raise DiffError('empty diff')
    lines = text.split('\n')
    if lines[-1] == '':
        lines.pop()
    lines = [line[:-1] if line.endswith('\r') else line for line in lines]
    sections: List[Section] = []
    i = 0
    while i < len(lines):
        if not lines[i].startswith('diff --git '):
            fail(i + 1, 'expected diff --git')
        diff_path = lines[i][11:]
        section = Section()
        sections.append(section)
        i += 1
        rename_old: Optional[str] = None
        rename_new: Optional[str] = None
        copy_old: Optional[str] = None
        copy_new: Optional[str] = None
        deleted = False
        created = False
        binary = False
        symlink = False
        binary_marker_text: Optional[str] = None
        binary_marker_line = 0
        index_line: Optional[str] = None
        saw_old_mode = False
        saw_new_mode = False
        similarity: Optional[int] = None
        while i < len(lines) and lines[i].startswith(HEADER):
            if symlink_mode(lines[i]):
                symlink = True
            if lines[i].startswith('index '):
                if index_line is not None:
                    fail(i + 1, 'bad index line')
                index_line = lines[i]
            elif lines[i].startswith('old mode '):
                saw_old_mode = True
            elif lines[i].startswith('new mode '):
                saw_new_mode = True
            if lines[i].startswith('Binary files '):
                if binary_marker_text is not None:
                    fail(i + 1, 'bad binary marker')
                binary_marker_text = lines[i]
                binary_marker_line = i + 1
                binary = True
            if lines[i].startswith('rename from '):
                rename_old = rename_path(lines[i][12:], i + 1)
            elif lines[i].startswith('rename to '):
                rename_new = rename_path(lines[i][10:], i + 1)
            elif lines[i].startswith('copy from '):
                copy_old = rename_path(lines[i][10:], i + 1)
            elif lines[i].startswith('copy to '):
                copy_new = rename_path(lines[i][8:], i + 1)
            elif lines[i].startswith('similarity index '):
                match = re.fullmatch(r'similarity index (100|[1-9]?[0-9])%', lines[i])
                if match is not None and similarity is None:
                    similarity = int(match.group(1))
            elif lines[i].startswith('deleted file mode '):
                deleted = True
            elif lines[i].startswith('new file mode '):
                created = True
            i += 1
        if deleted and created:
            fail(i + 1, 'conflicting file modes')
        if (rename_old is not None or rename_new is not None) and (copy_old is not None or copy_new is not None):
            fail(i + 1, 'conflicting rename and copy metadata')
        if (copy_old is not None or copy_new is not None) and (deleted or created):
            fail(i + 1, 'conflicting copy metadata and file mode')
        if i < len(lines) and lines[i] == 'GIT binary patch':
            binary = True
            i += 1
            blocks = 0
            while i < len(lines) and BINARY_BLOCK.match(lines[i]):
                blocks += 1
                i += 1
                payload = 0
                while i < len(lines) and BASE85_LINE.match(lines[i]):
                    payload += 1
                    i += 1
                if payload == 0:
                    fail(i + 1, 'bad binary patch')
                if i < len(lines):
                    if lines[i] != '':
                        fail(i + 1, 'bad binary patch')
                    i += 1
            if blocks == 0:
                fail(i + 1, 'bad binary patch')
        if i < len(lines) and lines[i].startswith('--- '):
            section.old = path_line(lines[i], 'a/', i + 1)
            i += 1
            if i >= len(lines) or not lines[i].startswith('+++ '):
                fail(i + 1, 'expected +++ path')
            section.new = path_line(lines[i], 'b/', i + 1)
            i += 1
            if not diff_paths_match(diff_path, section.old, section.new, i):
                fail(i, 'diff and file header paths differ')
            # `deleted file mode` names a removal, so `+++` is `/dev/null`.
            # `new file mode` names an add, so `---` is `/dev/null`. A real
            # path on the other side is an ordinary edit and can hide the
            # deletion or the new file.
            if deleted and section.new is not None:
                fail(i, 'deleted file mode with a destination path')
            if created and section.old is not None:
                fail(i, 'new file mode with a source path')
            # Unequal paths with no rename or copy metadata are not an ordinary
            # edit. Unchanged skip, xfail, or config text at a test or config
            # path is absent from the diff. git diff --no-index can produce the
            # same shape between two other files, so only those paths fail closed.
            path_changed = (section.old is not None and section.new is not None
                            and section.old != section.new)
            no_move = (rename_old is None and rename_new is None
                       and copy_old is None and copy_new is None)
            if path_changed and no_move and (
                    is_test(section.old) or is_config(section.old)
                    or is_test(section.new) or is_config(section.new)):
                fail(i, 'path change without rename or copy metadata')
            while i < len(lines) and lines[i].startswith('@@'):
                match = HUNK.match(lines[i])
                if not match:
                    fail(i + 1, 'bad hunk header')
                try:
                    old_left = int(match.group(2) or '1')
                    new_left = int(match.group(4) or '1')
                    new_line = int(match.group(3))
                    int(match.group(1))  # The old start must convert too.
                except ValueError:
                    # Python limits integer-string conversion length; a count
                    # that long is malformed input, not a crash.
                    fail(i + 1, 'bad hunk header')
                hunk = Hunk(new_line)
                section.hunks.append(hunk)
                i += 1
                # Git writes the no-newline marker only directly after the
                # last line of a side: after '-' for the old file, after '+'
                # for the new file, after ' ' for both. Any other backslash
                # line, or a later line on a side that has ended, is malformed.
                ended = {'old': False, 'new': False}
                previous_kind = None

                def no_newline_marker(index: int, kind: Optional[str]) -> None:
                    if lines[index] != NO_NEWLINE or kind is None:
                        fail(index + 1, 'bad no-newline marker')
                    if kind in ' -':
                        ended['old'] = True
                    if kind in ' +':
                        ended['new'] = True

                while old_left or new_left:
                    if i >= len(lines):
                        fail(i + 1, 'short hunk')
                    line = lines[i]
                    if line.startswith('\\'):
                        no_newline_marker(i, previous_kind)
                        previous_kind = None
                        i += 1
                        continue
                    if not line or line[0] not in ' +-':
                        fail(i + 1, 'bad hunk body')
                    kind = line[0]
                    if (kind in ' -' and ended['old']) or (kind in ' +' and ended['new']):
                        fail(i + 1, 'line after no-newline marker')
                    previous_kind = kind
                    hunk.lines.append((kind, line[1:], new_line))
                    if kind in ' -':
                        old_left -= 1
                    if kind in ' +':
                        new_left -= 1
                        new_line += 1
                    if old_left < 0 or new_left < 0:
                        fail(i + 1, 'bad hunk count')
                    i += 1
                if i < len(lines) and lines[i].startswith('\\'):
                    no_newline_marker(i, previous_kind)
                    i += 1
                # A zero-length hunk such as @@ -1,0 +1,0 @@ has no body.
                # It can hide the same truncated section as a missing hunk.
                if not hunk.lines:
                    fail(i + 1, 'empty hunk')
            # ---/+++ with no hunk is a truncated textual diff. It can hide
            # the test changes, so it is an input error, not a clean result.
            if not section.hunks:
                fail(i + 1, 'missing hunk')
        else:
            if rename_old is not None and rename_new is not None:
                section.old, section.new = rename_old, rename_new
                # Codex r4807312104: stopping after `rename to` hides the hunk.
                # 100% similarity, or a binary body, is the proof there is none.
                if not binary and similarity != 100:
                    fail(i + 1, 'truncated diff')
            elif copy_old is not None and copy_new is not None:
                section.old, section.new = copy_old, copy_new
                if not binary and similarity != 100:
                    fail(i + 1, 'truncated diff')
            else:
                # Equal sides allow spaces in an otherwise unambiguous path.
                if diff_path.startswith('"'):
                    quoted = re.fullmatch(r'("(?:[^"\\]|\\.)*") ("(?:[^"\\]|\\.)*")', diff_path)
                    if not quoted:
                        fail(i + 1, 'ambiguous diff paths')
                    left, right = (rename_path(part, i + 1) for part in quoted.groups())
                else:
                    if not diff_path.startswith('a/') or len(diff_path) < 7:
                        fail(i + 1, 'ambiguous diff paths')
                    length = len(diff_path)
                    if length % 2 != 1:
                        fail(i + 1, 'ambiguous diff paths')
                    half = (length - 1) // 2
                    left, right = diff_path[:half], diff_path[half + 1:]
                    if diff_path[half] != ' ':
                        fail(i + 1, 'ambiguous diff paths')
                if not left.startswith('a/') or not right.startswith('b/') or left[2:] != right[2:] or not left[2:]:
                    fail(i + 1, 'ambiguous diff paths')
                section.old = None if created else left[2:]
                section.new = None if deleted else left[2:]
                # No ---/+++ and no rename or copy. The headers must prove
                # the change has no text body. Otherwise a missing hunk can
                # hide a removed assertion or an added skip.
                _require_content_free(created, deleted, saw_old_mode, saw_new_mode,
                                      index_line, binary, i + 1)
        if binary_marker_text is not None:
            # The marker names the files Git compared. A marker that names
            # other paths than this section would hide a binary test change
            # behind an unrelated diff header. Git does not quote spaces here,
            # so the header paths choose the ` and ` split.
            expect_left = '/dev/null' if section.old is None else 'a/' + section.old
            expect_right = '/dev/null' if section.new is None else 'b/' + section.new
            binary_marker = binary_marker_paths(
                binary_marker_text, binary_marker_line, expect_left, expect_right)
            if binary_marker != (expect_left, expect_right):
                fail(binary_marker_line, 'binary marker paths differ from diff header')
        if i < len(lines) and not lines[i].startswith('diff --git '):
            fail(i + 1, 'unexpected line')
        # A binary section (for example a test file marked binary in
        # .gitattributes) hides its content, so skip/xfail calls or removed
        # assertions cannot be seen. A Python test module, conftest.py or
        # pytest config that still exists after the change must fail closed.
        # A deletion stays a 'deleted' signal; a non-Python fixture is data.
        # A copy leaves its source unchanged, so only its destination counts.
        if binary and section.new is not None:
            copied = copy_old is not None or copy_new is not None
            binary_paths = (section.new,) if copied else (section.old, section.new)
            for binary_path in binary_paths:
                if binary_path is not None and (
                        is_config(binary_path) or
                        (is_test(binary_path) and binary_path.endswith('.py'))):
                    fail(i, 'binary change to test or pytest config file cannot be inspected')
        # A mode-120000 diff is the link target, not the file that runs.
        # Changing that target replaces the executed test or config with
        # unseen content, so the text hunk cannot be scanned. A deletion
        # still reports the path as deleted.
        if symlink and section.new is not None:
            copied = copy_old is not None or copy_new is not None
            symlink_paths = (section.new,) if copied else (section.old, section.new)
            for symlink_path in symlink_paths:
                if symlink_path is not None and (
                        is_test(symlink_path) or is_config(symlink_path)):
                    fail(i, 'symlink change at a test or config path')
        if rename_old is not None or rename_new is not None:
            if (rename_old is None or rename_new is None or
                    section.old != rename_old or section.new != rename_new or
                    not diff_paths_match(diff_path, rename_old, rename_new, i)):
                fail(i + 1, 'diff and rename paths differ')
            # A rename diff shows only changed lines, so unchanged options or
            # skip/xfail code that the new path newly activates are never seen.
            if is_config(rename_new):
                fail(i + 1, 'rename into pytest config cannot be fully inspected')
            # A conftest.py applies to its whole directory, so any rename to a
            # conftest.py (even from another conftest.py) changes which tests
            # its unchanged hooks and collect_ignore settings reach.
            new_name = rename_new.split('/')[-1]
            if is_test(rename_new) and (
                    not is_test(rename_old) or
                    (is_collected(rename_new) and not is_collected(rename_old)) or
                    new_name == 'conftest.py'):
                fail(i + 1, 'rename into test file cannot be fully inspected')
        if copy_old is not None or copy_new is not None:
            if (copy_old is None or copy_new is None or
                    section.old != copy_old or section.new != copy_new or
                    not diff_paths_match(diff_path, copy_old, copy_new, i)):
                fail(i + 1, 'diff and copy paths differ')
            # A copy diff shows only changed lines against the source, so
            # unchanged copied options or skip/xfail code are never seen.
            if is_config(copy_new):
                fail(i + 1, 'copy into pytest config cannot be fully inspected')
            if is_test(copy_new):
                fail(i + 1, 'copy into test file cannot be fully inspected')
            # A copy leaves its source in place: only the destination changed,
            # so source-side removals are not lost assertions or options.
            section.old = None
            for hunk in section.hunks:
                hunk.lines = [entry for entry in hunk.lines if entry[0] != '-']
    return sections
