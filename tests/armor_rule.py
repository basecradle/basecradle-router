r"""A private key's armor in the fleet's scrub (basecradle-router#573), from its pieces.

The fleet's one definition is basecradle-harness `docs/secret-shapes.md` → `private_key_armor`, as
the release that added it wrote it (v0.221.0, issue basecradle-harness#1039) and as v0.223.0 reads
it through JSON's escapes (basecradle-harness#1053, basecradle-router#576): **a private key in its
armor is recognised by what it is, whatever name stands in front of it, or none.** An armor line is
`-----BEGIN ` or `-----END `, then the label, then `-----`. Its five fields are this module's
constants, each named as the file names it, and three readings take an armor:

1. **Closed.** From a BEGIN line to the first END line after it, whole, whatever stands between,
   when that END line ends within `MAXIMUM_LENGTH` characters of the BEGIN line's first dash and
   no other BEGIN line stands first. The END line's label need not be the BEGIN line's.
2. **Opens and never closes.** The BEGIN line, its header lines (at most `HEADER_LINES`, each
   after exactly one line break, raw or escaped, a CR LF counted once: a `HEADER` name, a colon, a
   blank and the rest of that line; taken only when a body line follows them), and after them each
   line of at least `MINIMUM_BODY_LINE` body characters, after a separator (`SEP`).
3. **Closes and never opened.** The END line, the line just before it of any length (and when that
   one is an OpenPGP checksum, `CHECKSUM`, the line before it too, of any length), and each line
   before that of at least `MINIMUM_BODY_LINE`, read back across separators, no further than
   `MAXIMUM_LENGTH` characters. A line read back never starts inside a JSON escape. A lone END line
   goes too.

Each reading also takes the escaped line breaks right after the armor (`\n` and `\r` only, as a
JSON string ends a key with one), so a marker inside a JSON string stands before its closing quote.

**Through JSON's escapes (v0.223.0).** No field moved; the readings did. A body character is a
`BODY` character or a `/` written escaped after any number of backslashes, which go with it
(`BODY_UNIT`), counted once toward `MINIMUM_BODY_LINE`: PHP's `json_encode` writes every `/` so. A
separator is a gap character, or `\n`, `\r`, `\t` or `\f` after any number of backslashes (`SEP`);
`\b` is not one. A line read back starts at the first place of its run that is not inside a JSON
escape, right after a backslash or right after a `\u` and up to three hexadecimal digits, every run
of backslashes read alike (no parity). That check reads up to `CONTEXT` characters before the
reach, as context only: a body never starts before the reach, but one read back to its full reach
can stop right after a backslash, and reading the reach as the text's start split the escape there.

**Two statements of one definition.** `spans` is the definition read as the harness's document
states it, line by line in Python, and the oracle the suite holds the box to
(`tests/test_armor_rule.py`). The box's reading (`tests/scrub_block.py`) is the same three readings
as patterns for Rust's regex under VRL, which has no lookaround and no backreferences, and they are
also RE2's: the closed reading's first END line found per BEGIN line, the open reading anchored at
the BEGIN line's end, and the reading back one pattern anchored at the END line (`BACK`), read
with `CONTEXT` characters before its window. The suite holds the two to the same bytes on every
text of its corpus. The reach is in characters, as the
definition's is, though VRL's offsets are bytes: the closed reading counts the characters of the
armor it found, and the reading back starts its window `MAXIMUM_LENGTH` characters before the END
line wherever that is not as many bytes.
"""

from __future__ import annotations

import re

from basecradle_router.logfmt import value_gap_class
from credential_rule import GAP

# --- the definition's fields, as basecradle-harness writes them (v0.221.0; v0.223.0 kept them) ---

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

#: One character of a body line (v0.223.0): a `BODY` character, or a `/` written escaped after any
#: number of backslashes, which go with it; either counts once toward `MINIMUM_BODY_LINE`.
BODY_UNIT = rf"(?:{BODY}|\\+/)"

#: The document's "at most eight" header lines, and its OpenPGP checksum line: `=` and four base64
#: characters other than `=`, a `/` among them written escaped or not (v0.223.0).
HEADER_LINES = 8
CHECKSUM = r"=(?:[A-Za-z0-9+/]|\\+/){4}"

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

#: The letters of JSON's escapes for a whitespace character (v0.223.0), each a separator written
#: escaped. `\b` is not one: a backspace is no blank a writer joins lines with.
ESCAPED_GAP_LETTERS = "nrtf"
#: What separates two lines of a body: a gap character (`credential_rule.GAP`, the harness's own
#: set, held to it by a test), or one written escaped after any number of backslashes.
SEP = f"(?:{GAP}|\\\\+[{ESCAPED_GAP_LETTERS}])"
#: The body after a BEGIN line or its headers: each line a run of at least `MINIMUM_BODY_LINE`.
BODY_AFTER = f"(?:{SEP}+{BODY_UNIT}{{{MINIMUM_BODY_LINE},}})*"

#: The body before an END line, to the END line's first dash (`\z`): lines of at least
#: `MINIMUM_BODY_LINE`, then the line beside the END line of any length, or a checksum there and
#: the line before it of any length.
_LINES = f"(?:{BODY_UNIT}{{{MINIMUM_BODY_LINE},}}{SEP}+)*{BODY_UNIT}+{SEP}+(?:{CHECKSUM}{SEP}+)?"

#: How many characters before a place say whether it is inside a JSON escape: a backslash, a `u`
#: and three hexadecimal digits. The reading back's window carries this many before its floor: the
#: text's own, or before the text's start blanks, which stand inside no escape.
CONTEXT = 5
_HEX = "[0-9A-Fa-f]"
#: `CONTEXT` characters that leave the place after them outside every JSON escape, told by the
#: last of them: neither a backslash, a `u` nor a digit; a `u` after anything but a backslash; one
#: to three digits after anything but a `u`, or after a `u` no backslash stands before; or four
#: digits, a whole `\uXXXX`. Any five characters are these, or inside an escape, never both.
NOT_IN_AN_ESCAPE = (
    rf"(?:[\s\S]{{4}}[^\\u0-9A-Fa-f]"
    rf"|[\s\S]{{3}}[^\\]u"
    rf"|[\s\S]{{3}}[^u0-9A-Fa-f]{_HEX}"
    rf"|[\s\S]{{2}}[^\\]u{_HEX}"
    rf"|[\s\S]{{2}}[^u0-9A-Fa-f]{_HEX}{{2}}"
    rf"|[\s\S][^\\]u{_HEX}{{2}}"
    rf"|[\s\S][^u0-9A-Fa-f]{_HEX}{{3}}"
    rf"|[^\\]u{_HEX}{{3}}"
    rf"|[\s\S]{_HEX}{{4}})"
)
#: The body read back, in `CONTEXT` characters and then the text from the floor to the END line's
#: first dash: from the leftmost place past the context that stands inside no escape and from which
#: the lines run on to the END line. So the first line starts at the first place of its run inside
#: no escape, and the body never reaches back past a line shorter than its least, nor past anything
#: but a separator, as `_body_before` reads it.
BACK = rf"{NOT_IN_AN_ESCAPE}(?P<body>{_LINES})\z"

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
_SEP = f"(?:{_GAP}|\\\\+[{ESCAPED_GAP_LETTERS}])"
_BEGIN = re.compile(BEGIN)
_END = re.compile(END)
_HEADERS = re.compile(HEADERS)
_BODY_AFTER = re.compile(f"(?:{_SEP}+{BODY_UNIT}{{{MINIMUM_BODY_LINE},}})*")
_BODY_CHAR = re.compile(BODY)
_GAP_CHAR = re.compile(_GAP)
_CHECKSUM = re.compile(CHECKSUM)
_ESCAPED_BREAKS = re.compile(ESCAPED_BREAKS)
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _breaks_after(text: str, at: int) -> int:
    return _ESCAPED_BREAKS.match(text, at).end()


def _separators_before(text: str, at: int, floor: int) -> int:
    """Where the run of separators ending at `at` starts, read back no further than `floor`."""
    while at > floor:
        if _GAP_CHAR.match(text, at - 1):
            at -= 1
        elif text[at - 1] in ESCAPED_GAP_LETTERS and at - 1 > floor and text[at - 2] == "\\":
            at -= 2
            while at > floor and text[at - 1] == "\\":
                at -= 1
        else:
            break
    return at


def _inside_an_escape(text: str, at: int) -> bool:
    """Whether `at` stands inside a JSON escape: right after a backslash, or right after a
    backslash, a `u` and up to three hexadecimal digits, whatever stands before that backslash.
    It reads up to `CONTEXT` characters before `at`, past the reach where need be."""
    if at > 0 and text[at - 1] == "\\":
        return True
    digits = at
    while digits > 0 and at - digits < 4 and text[digits - 1] in _HEX_DIGITS:
        digits -= 1
    return at - digits < 4 and digits >= 2 and text[digits - 2 : digits] == "\\u"


def _line_before(text: str, line_end: int, floor: int) -> tuple[int, int]:
    """Where the body line ending at `line_end` starts, read back no further than `floor`, and how
    many body characters it holds: its run of body characters, an escaped `/` one of them with its
    backslashes, from the first place of the run that is not inside a JSON escape."""
    starts = []
    at = line_end
    while at > floor and _BODY_CHAR.match(text, at - 1):
        at -= 1
        if text[at] == "/":
            while at > floor and text[at - 1] == "\\":
                at -= 1
        starts.append(at)
    for length in range(len(starts), 0, -1):
        if not _inside_an_escape(text, starts[length - 1]):
            return starts[length - 1], length
    return line_end, 0


def _body_before(text: str, at: int) -> int:
    """Where the body read back from an END line at `at` starts (reading 3)."""
    floor = max(0, at - MAXIMUM_LENGTH)
    start, least, beside = at, 1, True
    while True:
        line_end = _separators_before(text, start, floor)
        if line_end == start:
            return start
        line_start, length = _line_before(text, line_end, floor)
        if length < least:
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
