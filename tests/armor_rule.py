r"""A private key's armor in the fleet's scrub (basecradle-router#573), from its pieces.

The fleet's one definition is basecradle-harness `docs/secret-shapes.md` → `private_key_armor`, at
the release that added it (v0.221.0, issue basecradle-harness#1039): **a private key in its armor
is recognised by what it is, whatever name stands in front of it, or none.** An armor line is
`-----BEGIN ` or `-----END `, then the label, then `-----`. Its five fields are this module's
constants, each named as the file names it, and three readings take an armor:

1. **Closed.** From a BEGIN line to the first END line after it, whole, whatever stands between,
   when that END line ends within `MAXIMUM_LENGTH` characters of the BEGIN line's first dash and
   no other BEGIN line stands first. The END line's label need not be the BEGIN line's.
2. **Opens and never closes.** The BEGIN line, its header lines (at most `HEADER_LINES`, each
   after exactly one line break, raw or escaped, a CR LF counted once: a `HEADER` name, a colon, a
   blank and the rest of that line; taken only when a body line follows them), and after them each
   line of at least `MINIMUM_BODY_LINE` characters of `BODY`, after a gap or an escaped line break.
3. **Closes and never opened.** The END line, the line just before it of any length (and when that
   one is an OpenPGP checksum, `CHECKSUM`, the line before it too, of any length), and each line
   before that of at least `MINIMUM_BODY_LINE`, read back across raw and escaped line breaks, no
   further than `MAXIMUM_LENGTH` characters. A lone END line goes too.

Each reading also takes the escaped line breaks right after the armor (`\n`, as a JSON string ends
a key with one), so a marker inside a JSON string stands before its closing quote.

**Two statements of one definition.** `spans` is the definition read as the harness's document
states it, line by line in Python, and the oracle the suite holds the box to
(`tests/test_armor_rule.py`). The box's reading (`tests/scrub_block.py`) is the same three readings
as patterns for Rust's regex under VRL, which has no lookaround and no backreferences, and they are
also RE2's: the closed reading's first END line found per BEGIN line, the open reading anchored at
the BEGIN line's end, and the reading back one pattern anchored at the END line (`BACK`). The suite
holds the two to the same bytes on every text of its corpus. The reach is in characters, as the
definition's is, though VRL's offsets are bytes: the closed reading counts the characters of the
armor it found, and the reading back starts its window `MAXIMUM_LENGTH` characters before the END
line wherever that is not as many bytes.
"""

from __future__ import annotations

import re

from basecradle_router.logfmt import value_gap_class
from credential_rule import GAP

# --- the definition's fields, as basecradle-harness v0.221.0 writes them -----------------------

#: The armor's label: every label ending in `PRIVATE KEY`, or in `PRIVATE KEY BLOCK` (OpenPGP).
LABEL = r"(?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?"
#: How far an armor reaches, in characters, from its BEGIN line's first dash to its END line's end.
MAXIMUM_LENGTH = 16384
#: The characters of an armor's body: base64, and OpenPGP's checksum.
BODY = "[A-Za-z0-9+/=]"
#: The shortest body line read where an armor's other line is missing.
MINIMUM_BODY_LINE = 16
#: The names of the header lines an armor may carry right after its BEGIN line.
HEADER = "(?:Proc-Type|DEK-Info|Comment|Version|Hash|Charset|MessageID)"

#: The document's "at most eight" header lines, and its OpenPGP checksum line: `=` and four base64
#: characters other than `=`.
HEADER_LINES = 8
CHECKSUM = "=[A-Za-z0-9+/]{4}"

#: Every field as `secret-shapes.json` carries it, so a reader can hold this module to a release's
#: file (`tests/test_armor_rule.py`).
FIELDS = {
    "label": LABEL,
    "maximum_length": MAXIMUM_LENGTH,
    "body": BODY,
    "minimum_body_line": MINIMUM_BODY_LINE,
    "header": HEADER,
}

# --- the pieces, as Rust's regex (and RE2) read them -------------------------------------------

BEGIN = f"-----BEGIN {LABEL}-----"
END = f"-----END {LABEL}-----"

#: A line break, raw or escaped at any depth, a CR LF counted once, before a header line.
LINE_BREAK = r"(?:\r\n|[\r\n]|\\+r\\+n|\\+[nr])"
#: A header line's value: up to a line break, raw or escaped; a backslash before anything else is
#: its text.
HEADER_VALUE = r"(?:[^\r\n\\]|\\+[^\\nr\r\n])*"
HEADER_LINE = f"{LINE_BREAK}{HEADER}:[ \\t]{HEADER_VALUE}"
HEADERS = f"(?:{HEADER_LINE}){{0,{HEADER_LINES}}}"

#: What separates two lines of a body: a gap character (`credential_rule.GAP`, the harness's own
#: set, held to it by a test), or a line break written escaped at any depth.
SEP = f"(?:{GAP}|\\\\+[nr])"
#: The body after a BEGIN line or its headers: each line a run of at least `MINIMUM_BODY_LINE`.
BODY_AFTER = f"(?:{SEP}+{BODY}{{{MINIMUM_BODY_LINE},}})*"

#: The body before an END line, the pattern anchored at the END line's first dash (`\z`): lines of
#: at least `MINIMUM_BODY_LINE`, then the line beside the END line of any length, or a checksum
#: there and the line before it of any length.
_LINES = f"(?:{BODY}{{{MINIMUM_BODY_LINE},}}{SEP}+)*{BODY}+{SEP}+(?:{CHECKSUM}{SEP}+)?"
#: The same lines when a backslash stands right before them: the first line never opens on an `n`
#: or an `r`, which is that backslash's escaped line break. The first line is either one of at
#: least `MINIMUM_BODY_LINE`, or the one beside the END line (or before its checksum).
_NOT_A_BREAK = "[A-Za-mo-qs-z0-9+/=]"
_LINES_AFTER_A_BACKSLASH = (
    f"{_NOT_A_BREAK}(?:{BODY}{{{MINIMUM_BODY_LINE - 1},}}{SEP}+"
    f"(?:{BODY}{{{MINIMUM_BODY_LINE},}}{SEP}+)*{BODY}+|{BODY}*){SEP}+(?:{CHECKSUM}{SEP}+)?"
)
#: The body is `body` when no backslash stands before it (or nothing does, `\A`), and `after` when
#: one does.
BACK = rf"(?:(?:\A|[^\\])(?P<body>{_LINES})|\\(?P<after>{_LINES_AFTER_A_BACKSLASH}))\z"

#: The escaped line breaks an armor takes after it.
ESCAPED_BREAKS = r"(?:\\+[nr])*"

#: Every text the open reading's body or headers could still be reading on through at a window's
#: end (a superset of the prefixes of `HEADERS` + `BODY_AFTER`), so a window that matches it is read
#: again, wider: whole header lines, then a header line cut anywhere, or the body's characters,
#: then one U+FFFD where the window cut a character in two.
_HEADER_CUT = rf"(?:\r|\\+(?:r\\*)?|{LINE_BREAK}[A-Za-z-]*(?::(?:[ \t]{HEADER_VALUE}\\*)?)?)"
OPEN_MAY_READ_ON = (
    rf"\A(?:{HEADER_LINE}){{0,{HEADER_LINES}}}(?:{_HEADER_CUT}|(?:{GAP}|\\|{BODY})*)\x{{FFFD}}?\z"
)
#: The same for the escaped line breaks after an armor.
BREAKS_MAY_READ_ON = r"\A(?:\\+[nr])*\\*\x{FFFD}?\z"

# --- the definition, read in Python (the oracle) -----------------------------------------------

_GAP = value_gap_class(lambda point: re.escape(chr(point)))
_SEP = f"(?:{_GAP}|\\\\+[nr])"
_BEGIN = re.compile(BEGIN)
_END = re.compile(END)
_HEADERS = re.compile(HEADERS)
_BODY_AFTER = re.compile(f"(?:{_SEP}+{BODY}{{{MINIMUM_BODY_LINE},}})*")
_BODY_CHAR = re.compile(BODY)
_GAP_CHAR = re.compile(_GAP)
_CHECKSUM = re.compile(CHECKSUM)
_ESCAPED_BREAKS = re.compile(ESCAPED_BREAKS)


def _breaks_after(text: str, at: int) -> int:
    return _ESCAPED_BREAKS.match(text, at).end()


def _separators_before(text: str, at: int, floor: int) -> int:
    """Where the run of separators ending at `at` starts, read back no further than `floor`."""
    while at > floor:
        if _GAP_CHAR.match(text, at - 1):
            at -= 1
        elif text[at - 1] in "nr" and at - 1 > floor and text[at - 2] == "\\":
            at -= 2
            while at > floor and text[at - 1] == "\\":
                at -= 1
        else:
            break
    return at


def _body_before(text: str, at: int) -> int:
    """Where the body read back from an END line at `at` starts (reading 3)."""
    floor = max(0, at - MAXIMUM_LENGTH)
    start, least, beside = at, 1, True
    while True:
        line_end = _separators_before(text, start, floor)
        if line_end == start:
            return start
        line_start = line_end
        while (
            line_start > floor
            and _BODY_CHAR.match(text, line_start - 1)
            and not (
                text[line_start - 1] in "nr"
                and line_start - 1 > floor
                and text[line_start - 2] == "\\"
            )
        ):
            line_start -= 1
        if line_end - line_start < least:
            return start
        checksum = beside and _CHECKSUM.fullmatch(text, line_start, line_end) is not None
        start, least, beside = line_start, 1 if checksum else MINIMUM_BODY_LINE, False


def spans(text: str) -> list[tuple[int, int]]:
    """Every span the definition takes in `text`, by its three readings, sorted."""
    if "-----" not in text:
        return []
    found = []
    begins = list(_BEGIN.finditer(text))
    for k, begin in enumerate(begins):
        reach = begin.start() + MAXIMUM_LENGTH
        if k + 1 < len(begins):
            reach = min(reach, begins[k + 1].start())
        close = _END.search(text, begin.end(), max(begin.end(), reach))
        if close is not None:
            found.append((begin.start(), _breaks_after(text, close.end())))
            continue
        headers = _HEADERS.match(text, begin.end()).end()
        body = _BODY_AFTER.match(text, headers).end()
        if body == headers:  # no body line: no headers either
            body = _BODY_AFTER.match(text, begin.end()).end()
        found.append((begin.start(), _breaks_after(text, body)))
    for end in _END.finditer(text):
        found.append((_body_before(text, end.start()), _breaks_after(text, end.end())))
    return sorted(found)


def redact(text: str, marker: str) -> str:
    """`text` with `spans` merged where they overlap or touch, each merged span one `marker`."""
    out, done, open_from, open_to = [], 0, -1, -1
    for start, end in spans(text):
        if open_from >= 0 and start <= open_to:
            open_to = max(open_to, end)
            continue
        if open_from >= 0:
            out += [text[done:open_from], marker]
            done = open_to
        open_from, open_to = start, end
    if open_from >= 0:
        out += [text[done:open_from], marker]
        done = open_to
    return "".join(out) + text[done:]
