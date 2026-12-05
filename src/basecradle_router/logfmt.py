"""The shape and the colour of one journal line — the router's log grammar, in one place.

Two concerns live here because they are the same concern seen twice: **what a log
line says** (:func:`log_fields`, the one ``key=value`` renderer) and **how it reads
at a glance** (:func:`paint`, the fleet ANSI palette). Both are the journal's
*presentation* boundary, and both must be applied in exactly one place or the
surfaces drift apart.

It is a module of its own, below the pipeline rather than inside it, because the
renderer is shared by layers the pipeline *imports* — the breaker and the wake-lock
guard log their own lines — and a renderer that lived in :mod:`basecradle_router.pipeline`
could only be shared by duplicating it, which is the drift its docstring forbids.

**The token-integrity rule.** A colour wraps a whole ``key=value`` token and nothing
smaller::

    \\x1b[32mevent=wake_start\\x1b[0m delivery=…      # right
    event=\\x1b[32mwake_start\\x1b[0m delivery=…      # WRONG

Escape bytes between the ``=`` and the value break every substring search for
``event=wake_start`` — in Better Stack Live Tail, in ``journalctl | grep``, in a
ClickHouse ``match()``. So the palette is keyed by the **whole token**: there is no
call shape that can put an escape inside one, and a token with no entry is returned
untouched (``outcome=ignored``, ``event=delivery_decision``). Note the rule protects
one *token*, not a multi-token *phrase*: a consumer matching ``stage=wake outcome=``
across the space between two tokens sees the escape and must be updated — which is a
cross-repo fact about the NOC's extraction, recorded on basecradle-router#228.

**Colour is presentation, never data.** It is added at the moment a line is handed to
the logger, and never enters :class:`~basecradle_router.pipeline.StageRecord` or any
admin/status payload: the in-memory record and the journal still agree on every *value*
they carry — the journal line merely paints some of them. ``tests/test_logfmt.py`` pins
both halves.

The palette itself is fleet law, decided by @origin on 2026-08-17 and carried on the
harness's and the NOC's journald surfaces too, so a colour means the same thing in a
Live Tail whichever daemon emitted the line.
"""

from __future__ import annotations

import heapq
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType

#: The record envelope every router line is formatted with — ``asctime level name
#: message``. It lives here beside the renderer and the palette because it is the third
#: half of the same concern: the NOC lifts its ``level`` column out of the **message
#: text** with ``extract(…, ' (CRITICAL|ERROR|WARNING|INFO|DEBUG) ')``, so this envelope
#: is part of the log grammar rather than a detail of how the daemon happens to boot. It
#: is shared by the daemon's stdout handler and by the log-grammar probe, which must
#: format the bytes it puts in the journal exactly as the daemon formats its own
#: (basecradle-router#232).
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"

#: ANSI SGR colours, and the reset that must follow each painted token.
GREEN = "\x1b[32m"
BLUE = "\x1b[34m"
YELLOW = "\x1b[33m"
RED = "\x1b[31m"
RESET = "\x1b[0m"

#: Whole ``key=value`` token → its colour. Keyed by the token rather than by the key
#: so the colour can depend on the *value* (``outcome=ok`` green, ``outcome=failed``
#: red) and so the escape can never land inside a token. The tiers are the fleet's, defined
#: once in basecradle-harness ``docs/telemetry.md`` → The Palette: success (green), the
#: ``wake_end`` bookend's own identity (blue — its trailing ``outcome=`` token carries the
#: verdict's colour), the warning tier that is neither success nor failure (yellow), the
#: Operator's Choice tier, an outcome an operator chose such as stopping a wake (yellow,
#: the warning tier's SGR on purpose — never red, because nothing failed;
#: basecradle-harness#799), and failure (red).
PALETTE: Mapping[str, str] = MappingProxyType(
    {
        # success
        "event=wake_start": GREEN,
        "outcome=ok": GREEN,
        "event=breaker_reset": GREEN,
        # the bookend's identity
        "event=wake_end": BLUE,
        # warning tier — a wake that did not run, or has not run yet
        "event=wake_retry": YELLOW,
        "event=wake_refused": YELLOW,
        "event=wake_lock_stale": YELLOW,
        "outcome=deferred": YELLOW,
        # Operator's Choice tier — an operator stopped the wake; nothing failed
        "event=wake_stopped": YELLOW,
        "outcome=stopped": YELLOW,
        # failure
        "outcome=failed": RED,
        "outcome=rejected": RED,
        "event=breaker_tripped": RED,
        "event=wake_lock_unreadable": RED,
    }
)


def paint(token: str) -> str:
    """``token`` wrapped whole in its palette colour — or returned untouched.

    The only way colour enters a log line. ``token`` is a complete ``key=value``
    string, so the escape bytes can only ever bracket it (see the module docstring's
    token-integrity rule), and a token the palette does not name is passed through
    rather than guessed at.
    """
    colour = PALETTE.get(token)
    return f"{colour}{token}{RESET}" if colour else token


#: One C0 or C1 control character, or DEL — Unicode's ``Cc`` category exactly.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


# --- credential-named assignments (basecradle-router#491) -------------------------------------
#
# A line this repository renders never carries a credential-named assignment: the name stays,
# the value becomes REDACTED_VALUE, whatever the value looks like and whatever quoting surrounds
# it. "Names a credential" is the NOC's log-store canary's definition, its `credential_assignment`
# rule (basecradle-noc `observability/log-canary.json`), never a list of this repository's own:
#
#     [A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE)(_BASE)?=[ ]*[^ ",}]{8,}
#
# (widened by @origin on 2026-11-17, basecradle-noc#1547: a bare word is a name, and `_BASE` is the
# one tail after the word, basecradle-router#504; and by the NOC on 2026-11-28, basecradle-noc#1849:
# a run of spaces may stand between the `=` and the value, basecradle-router#561).
#
# `tests/conftest.py` holds that pattern byte for byte, and the tests hold the pieces below to
# it: the words, the blanks it reads past, the value's stop characters and its floor must spell it
# exactly, and the canary's own pattern is the oracle every redacted line is checked against.

#: The words that make a name a credential's, in the canary's order.
CREDENTIAL_WORDS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSPHRASE")

#: The canary reads past a run of these after the ``=`` (#561): the redaction reads past every gap
#: (:data:`VALUE_GAP_RANGES`), which holds it.
CANARY_BLANKS = "[ ]*"

#: The canary reads a value as a run of anything but these, at least :data:`CANARY_VALUE_FLOOR`
#: characters long, from the character after the ``=`` and its blanks.
CANARY_VALUE_STOPS = ' ",}'
CANARY_VALUE_FLOOR = 8

#: The one tail the canary allows after a credential word, before the ``=`` (``SECRET_KEY_BASE=``).
#: No other: ``GH_TOKEN_FILE=``, ``API_KEY_ID=`` and ``MAX_TOKENS=`` name no credential.
CREDENTIAL_TAIL = "_BASE"

#: A credential name, up to the ``=`` it is assigned with. The canary's own name pattern,
#: ``[A-Z0-9_]*(…)(_BASE)?=``, run unanchored in a backtracking engine (Python's ``re``, jq's
#: Oniguruma) tries every start inside a long run of capitals and is quadratic in it: 50,000 of
#: them took jq 30 seconds, and a translator that stalls stops reading the pipe ``claude`` writes
#: into, which hangs the wake. This spelling matches before exactly the same ``=``s (pinned against
#: the canary's pattern by a test), and is linear: it starts only where a run of name characters
#: starts and extends lazily to a credential word and its tail. ``wake-runner``'s ``jq`` fallback
#: carries the same spelling.
CREDENTIAL_NAME = (
    r"(?<![A-Z0-9_])[A-Z0-9_]*?(?:" + "|".join(CREDENTIAL_WORDS) + f")(?:{CREDENTIAL_TAIL})?="
)
_CREDENTIAL_NAME = re.compile(CREDENTIAL_NAME)

#: What stands where a credential's value stood. It must read as one value to the redactor and as
#: no value to the canary: a single-quoted word, so redacting it again (bounded, then rendered)
#: leaves it as it is, with a space at its fourth character, so the canary's run after the ``=``
#: is ``'<a``, far under its floor, whatever follows, and still under it when a bound cuts the
#: marker and adds its ``…``. ``<redacted>`` alone is ten characters the canary reads as a value,
#: so ``GH_TOKEN=<redacted>`` would be the finding it replaced.
REDACTED_VALUE = "'<a redacted value>'"

#: What the first reading writes where the marker goes, until the gap reading writes it (#578): one
#: character, so the gap reading reads a marker the first wrote as one whole piece of a word and can
#: never open or close a quote on it, cut it, or read on from it. U+FDD0 is a noncharacter, which
#: Unicode reserves for a program's own use; the box writes the same one where its own marker goes
#: (``tests/credential_rule.py``, ``OWN``, #566). A text that already holds one is read with the
#: marker itself, as before #578, and the marker that goes over what it hid is still whole
#: (:func:`_back`).
OWN = "\ufdd0"

#: Every character journald, or Python reading a line, starts a new record or line at; a CRLF is
#: one. The translator cuts model-written text at these (``claude_stream.quoted``), and
#: ``wake-runner``'s ``jq`` fallback splits by this pattern, spelled for jq (pinned by a test).
_BREAK_CHARS = "\n\r\x00\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
RECORD_BREAKS = "\r\n|[" + _BREAK_CHARS + "]"

#: What may stand between a separator and the value it anchors (#561): a run of whitespace or
#: control characters, line breaks included (`A_TOKEN=<NEWLINE>value`, `A_TOKEN=  value`). Every
#: value rule reads past it, and the redacted span takes it with the value, so the marker stands
#: directly after the name (the NOC counts a marker only there). Unicode's whitespace and its
#: ``Cc`` category exactly, as ranges of code points (pinned by a test), so each engine spells one
#: set: :func:`value_gap_class` for Python's ``re``, ``tests/credential_rule.py`` for the box's
#: Rust regex. Over-redacting a word of prose after ``NAME= `` is the accepted cost; a credential
#: written in full is not.
VALUE_GAP_RANGES = (
    (0x00, 0x20),
    (0x7F, 0xA0),
    (0x1680, 0x1680),
    (0x2000, 0x200A),
    (0x2028, 0x2029),
    (0x202F, 0x202F),
    (0x205F, 0x205F),
    (0x3000, 0x3000),
)


def value_gap_class(spell: Callable[[int], str]) -> str:
    """The gap's character class, each code point written by ``spell``."""
    return (
        "["
        + "".join(spell(a) + ("-" + spell(b) if b > a else "") for a, b in VALUE_GAP_RANGES)
        + "]"
    )


#: The gap, as Python's ``re`` reads it.
_GAP_CLASS = value_gap_class(lambda point: re.escape(chr(point)))
_VALUE_GAP = re.compile(_GAP_CLASS + "*")
_GAP_CHAR = re.compile(_GAP_CLASS)
_GAP_ONLY = re.compile(_GAP_CLASS + "+")


#: The canary's value run, where it ends in every record the text can be written into: at one of
#: the canary's own stops, or at a record break, since no record holds a run across one.
_CANARY_RUN = re.compile("[^" + re.escape(CANARY_VALUE_STOPS + _BREAK_CHARS) + "]*")

#: The same run in a text that holds :data:`OWN` where a marker goes (#578): one that reaches it
#: takes it and ends there, as the canary's run ends inside the marker, at its space; so a value the
#: run carries to it takes the marker whole, and the run never reads on from a marker.
_CANARY_RUN_TO_OWN = re.compile(
    "[^" + re.escape(CANARY_VALUE_STOPS + _BREAK_CHARS + OWN) + "]*" + re.escape(OWN) + "?"
)

#: The characters that end an unquoted shell word: the shell's blanks and its newline.
_SHELL_BLANKS = " \t\n"


#: The end of a credential name, its ``=`` included: a credential word, the one tail, the ``=``. The
#: canary's name is unanchored, so whatever comes before the word, this is a name's end.
_NAME_END = re.compile("(?:" + "|".join(CREDENTIAL_WORDS) + f")(?:{CREDENTIAL_TAIL})?=\\Z")
_NAME_END_REACH = max(len(word) for word in CREDENTIAL_WORDS) + len(CREDENTIAL_TAIL) + 1


#: The runs of backslashes an escaped double quote is read after, ``2**d - 1`` at depth ``d``: what
#: a JSON writer leaves before a quote it escapes, once and up to three times over (#580). The
#: fleet's depths: the harness's ``_QUOTE_DEPTHS``, and the box's ``api[-_]?key=`` and ``x-api-key``
#: readings (#564).
_ESCAPED_QUOTE_RUNS = frozenset(2**depth - 1 for depth in (1, 2, 3, 4))

#: What may follow an escaped quote's close, so that it closes there: a word's end (a blank, a
#: ``,``, ``}``, ``)``, ``]`` or ``;``, a record break) or the close of the string it stands in (a
#: ``"`` or a backslash), as the fleet reads a close after any opener but a raw ``"`` (#564).
_ESCAPED_CLOSE_ENDS = frozenset(' \t,})];"\\' + _BREAK_CHARS)

#: What an escaped quote's piece never holds (#580): a record break, a bare ``"``, and what opens a
#: context in the shell word outside every quote (``'``, a backquote, ``(``, which ``$'`` and ``$(``
#: begin with; ``${`` is the other), so that reading never reads on past the piece's close.
_ESCAPED_SHUT = frozenset("\"'`(" + _BREAK_CHARS)


def _escaped_quote_end(text: str, at: int) -> int | None:
    """Where the piece an escaped double quote opens at ``at`` ends, past its close; or ``None``
    when nothing opens there (#580).

    A whole run of ``2**d - 1`` backslashes (no backslash before it) and a ``"`` opens a
    JSON-escaped piece at depth ``d``, and a quote after exactly that run closes it, where a word's
    end or the string's close follows. Inside it, a backslash run before anything but a quote is the
    piece's, and so is a quote escaped deeper than its own (an odd run longer than the opener's). It
    never crosses a bare ``"``, the line's own, a quote escaped less deeply, or a record break; nor
    anything the shell word would open there (:data:`_ESCAPED_SHUT`, ``${``, a quote after an even
    run): so the shell word, read as before #580, only ever ends inside the piece at a blank the
    piece crosses, and leaves its close where the piece does, and the value is never shorter than
    before. One that meets any of them before its close opens nothing, and the backslash is read as
    an escape, as before. A run's tail opens nothing (``\\\\\\"`` is no depth-1 quote after an
    escaped backslash), so every place a piece of a depth opens stops every reading of that depth:
    each place is crossed by at most one failed reading per depth, and the reading is linear, in a
    backtracking engine too."""
    if at and text[at - 1] == "\\":
        return None
    n = len(text)
    j = at
    while j < n and text[j] == "\\":
        j += 1
    run = j - at
    if run not in _ESCAPED_QUOTE_RUNS or j >= n or text[j] != '"':
        return None
    j += 1
    while j < n:
        c = text[j]
        if c in _ESCAPED_SHUT or text.startswith("${", j):
            return None
        if c != "\\":
            j += 1
            continue
        k = j
        while k < n and text[k] == "\\":
            k += 1
        if k < n and text[k] == '"':
            if k - j > run and (k - j) % 2:
                j = k + 1  # a quote escaped deeper than its own: the piece's
                continue
            if k - j == run and (k + 1 == n or text[k + 1] in _ESCAPED_CLOSE_ENDS):
                return k + 1
            return None
        j = k  # a run before no quote: the piece's
    return None


def _shell_word_end(text: str, start: int, *, pieces: bool = True) -> tuple[int, bool]:
    """Where the shell word from ``start`` ends: at a blank outside every quote, or the end.

    One word as the shell reads it, so a value is taken whole whatever surrounds it: a single- or
    double-quoted string, an ANSI-C ``$'…'``, a ``$(…)``, ``${…}`` or ``(…)`` (each nesting as the
    shell's does, quotes inside included), a backquoted command, and a backslash escape (but of a
    tab outside every quote: the backslash is then the word's last character, since the canary's
    run crosses the tab and a scheme word after it is the value's, #502's review). Only a
    space, a tab or a newline ends an unquoted word, as in the shell, so no other character can cut
    a value short. Outside every quote, a JSON-escaped double quote (``\\"``, at any of the fleet's
    depths) opens a piece that goes to its close (:func:`_escaped_quote_end`, #580), so a value a
    JSON writer escaped (``API_KEY=\\"a b\\"``) goes whole; the word goes on after the close, as a
    shell word, so a ``"`` there (the close of the string the piece stands in) opens a quote, as
    before, and the record after it goes with the value: never shorter than before. A piece that
    never closes, or that holds what the word would open, opens nothing; and with ``pieces``
    false, none opens at all, as before #580 (:func:`_hidden` reads every value both ways). A
    quote or a substitution still open at a record break ends there: it is prose (an apostrophe, a
    markdown backquote) far more often than a value that spans lines, and read on it would hide the
    rest of a reply. Iterative, with its own stack, so no depth of nesting can exhaust the
    interpreter's.

    The word also ends just past a credential name's ``=`` that stands outside every quote and
    substitution in it (``x,DB_PASSWORD=…``), and then says so: the rest of the word is that name's
    value (#504's review, from basecradle-harness#928). A name inside a quote is the quote's text.
    Returns where the word ends, and whether it ends at a name's ``=``.
    """
    stack: list[str] = []  # what closes each open context: ' " ` ) } and $' for ANSI-C
    i = start
    n = len(text)
    while i < n:
        c = text[i]
        top = stack[-1] if stack else ""
        if top and c in _BREAK_CHARS:
            return i, False
        if top == "'":
            if c == "'":
                stack.pop()
            i += 1
        elif top == "$'":
            if c == "\\":
                i += 2
                continue
            if c == "'":
                stack.pop()
            i += 1
        elif c == "\\":
            if pieces and not top and (escaped := _escaped_quote_end(text, i)) is not None:
                i = escaped
                continue
            if not top and text.startswith("\t", i + 1):
                # A backslash before a tab is the word's last character (#502's review).
                return i + 1, False
            i += 2
        elif top == "`":
            if c == "`":
                stack.pop()
            i += 1
        elif top == '"':
            if c == '"':
                stack.pop()
                i += 1
            elif text.startswith(("$(", "${"), i):
                stack.append(")" if text[i + 1] == "(" else "}")
                i += 2
            else:
                if c == "`":
                    stack.append("`")
                i += 1
        else:  # outside every quote: the word itself, or inside a ( ), $( ) or ${ }
            if not top and c in _SHELL_BLANKS:
                break
            if (
                not top
                and c == "="
                and _NAME_END.search(text, max(start, i + 1 - _NAME_END_REACH), i + 1)
            ):
                return i + 1, True
            if top and c == top:
                stack.pop()
                i += 1
            elif text.startswith("$'", i):
                stack.append("$'")
                i += 2
            elif text.startswith(("$(", "${"), i):
                stack.append(")" if text[i + 1] == "(" else "}")
                i += 2
            else:
                if c in "'\"`":
                    stack.append(c)
                elif c == "(" and top != "}":
                    stack.append(")")  # an array, a subshell, arithmetic
                i += 1
    return min(i, n), False


#: A bearer header's scheme word, which is never a credential's whole value: the token after it is
#: (#497). The fleet's one definition is basecradle-harness ``docs/telemetry.md`` → Credential
#: Scrubbing (basecradle-harness#929): ``bearer`` in any case, glued to anything before it, followed
#: by whitespace. So a word is a scheme word when it ends in these six letters as written, whatever
#: comes before them: ``Bearer``, ``abc-bearer``, ``x"q"bearer``, ``(a)Bearer`` (#510). The box's
#: rule (``tests/credential_rule.py``, ``SCHEME``) and ``wake-runner``'s ``jq`` fallback build their
#: scheme word's end from this one spelling (pinned by a test).
_SCHEME_LETTERS = "bearer"
SCHEME_WORD = f"(?i:{_SCHEME_LETTERS})"
_SCHEME_WORD = re.compile(SCHEME_WORD)
_SCHEME_WORD_LENGTH = len(_SCHEME_LETTERS)

#: What stands between a scheme word and its token: blanks, never a newline, in the first reading;
#: the gap (:data:`VALUE_GAP_RANGES`, #561) in the gap reading, as the box reads it.
_SCHEME_BLANKS = re.compile("[ \t]+")
_SCHEME_GAP = re.compile(_GAP_CLASS + "+")

#: The characters, beyond a blank, a canary stop and a record break, that a word may not hold
#: unquoted before the tab ahead of a bearer scheme word (#502): a quote's opener, a backslash's
#: escape and a parenthesis, whose reading a regular expression cannot nest. Each of the three
#: copies builds its lead word from this one spelling: the print site's :data:`_LEAD_WORD`, the
#: box's rule (``tests/credential_rule.py``, ``LEAD_WORD``) and ``wake-runner``'s ``jq`` fallback
#: (pinned by a test).
LEAD_OPENERS = "'`\\("


def _run_char(but: str = "") -> str:
    """A character of the canary's run (a tab is one), and none of ``but``."""
    return "[^" + re.escape(CANARY_VALUE_STOPS + _BREAK_CHARS + but) + "]"


#: A word the canary's run crosses whole, and the tabs after it: what stands before a scheme word
#: that a tab glues to a value (``x<TAB>Bearer``, ``'q'<TAB>KBearer``), so the token after that
#: scheme word goes with the value. Its pieces each close inside the run: a bare character, a
#: backslash and the character after it, a single-quoted piece and a backquoted one (in which a
#: backslash escapes), so each piece has one reading and the word one end in every engine, the
#: shell word's. A backslash before the tab is the word's last character, as the shell reading has
#: it here (``a\<TAB>Bearer``: the canary's run crosses the tab). A word holding a quote that never
#: closes there, a ``"``, a ``(``, a blank or a stop is no lead word, and no scheme word after it is
#: read as one: that is the definition, in all three copies alike.
_LEAD_PIECE = (
    "(?:"
    + "|".join(
        [
            _run_char("\t" + LEAD_OPENERS),  # a bare character: neither a tab nor an opener
            "\\\\" + _run_char("\t"),  # an escape, of a quote or a backslash included
            "'" + _run_char("'") + "*'",  # single-quoted: no escape inside
            "`(?:" + _run_char("`\\") + "|\\\\" + _run_char() + ")*`",  # backquoted
            "\\(" + _run_char("()'`\\") + "*\\)",  # a parenthesis, closed, one level, no quote
        ]
    )
    + ")"
)
_LEAD_WORD = re.compile(f"(?:{_LEAD_PIECE}+\\\\?|\\\\)\t+")

#: The tabs a value may open with: the canary's run crosses them to its first word.
_TABS = re.compile("\t*")


#: Where a marker at a value's head ends it: a blank, a canary stop or a record break after it (the
#: canary's own run ends inside the marker, at its space), as the box's rule keeps one
#: (``tests/credential_rule.py``, ``MARKER_END``), so a value redacted where it is bounded and again
#: where it is rendered stays one marker.
_MARKER_ENDS = frozenset("\t" + CANARY_VALUE_STOPS + _BREAK_CHARS)

#: What a word after a tab may not start with, to be reached across it: a blank, a ``,`` or a ``}``
#: (the canary's stops, which end its run and are structure on a JSON line) and a record break, so
#: no word the value reaches this way starts in the next record. A ``"`` may: it opens the word's
#: quoted piece, as the box's parity reading takes it.
_UNREACHED = frozenset(CANARY_VALUE_STOPS.replace('"', "") + _BREAK_CHARS)


def _reached(text: str, at: int) -> bool:
    return at < len(text) and text[at] not in _UNREACHED


def _token_after_a_scheme_word(
    text: str, floor: int, end: int, gap: bool = False, wide: bool = False
) -> int | None:
    """Where the token starts, when what was read from ``floor`` ends at ``end`` in a bearer scheme
    word (:data:`_SCHEME_WORD`), with a word on its record after its blanks; else ``None``. A value
    never ends between a scheme word and its token, whatever the scheme word is glued to: a word
    the shell reads (``x"q"bearer``), or one a tab glues to the value (``(a)<TAB>Bearer``, the
    canary's run taking the scheme word, the review of #502). In the gap reading (``gap``, #561) the
    scheme word stands before any gap characters its word ends in (a carriage return or a NUL is no
    shell blank, so ``Bearer<CR>`` is one word): they are its gap's, and so is every blank or break
    after them."""
    stem = end
    while gap and stem > floor and _GAP_CHAR.fullmatch(text, stem - 1, stem):
        stem -= 1
    if stem - floor < _SCHEME_WORD_LENGTH or not _SCHEME_WORD.fullmatch(
        text, stem - _SCHEME_WORD_LENGTH, stem
    ):
        return None
    blanks = (_SCHEME_GAP if gap else _SCHEME_BLANKS).match(text, stem)
    if blanks is None or not (blanks.end() < len(text) if wide else _reached(text, blanks.end())):
        return None
    return blanks.end()


def _kept_end(text: str, at: int, own: str) -> int | None:
    """Where a marker at ``at`` ends, when the canary's run would end after it: the marker, or the
    character the first reading wrote in its place (``own``, :data:`OWN`); else ``None``."""
    for marker in (REDACTED_VALUE, own):
        if text.startswith(marker, at):
            after = at + len(marker)
            if after == len(text) or text[after] in _MARKER_ENDS:
                return after
    return None


def _value_end(
    text: str,
    start: int,
    gap: bool = False,
    past: int | None = None,
    own: str = REDACTED_VALUE,
    *,
    pieces: bool = True,
    wide: bool = False,
) -> int:
    """Where a credential's value from ``start`` ends: past every word the value reaches, each read
    whole as a shell word, and past the canary's run.

    In the gap reading (``gap``, #561) the value reaches its first word past the gap it opens with
    (:data:`VALUE_GAP_RANGES`), after the name's ``=`` and after an inner name's alike, so a line
    break or a blank between a name's ``=`` and its value never leaves the value; and a scheme word
    reaches its token across a gap (:func:`_token_after_a_scheme_word`). A value that is nothing but
    a gap to the text's end is the canary's run alone. With ``past``, the walk stops as soon as the
    value reaches past it: all :func:`_reaches_farther` asks. With ``pieces`` false, every word is
    read with no JSON-escaped piece (:func:`_shell_word_end`).

    With ``wide`` (with ``gap``, #578), the gap reading as basecradle-harness 0.225.0 reads it: past
    a gap the value opens at anything but the text's end, a ``,`` or a ``}`` included, and so does
    a scheme word's token past its gap; and a marker is kept only where it stands before the gap,
    so one after a gap is the value's first word. :func:`_read_twice` makes this reading beside the
    other two, never in their place.

    A value reaches its first word, after any tabs it opens with, unless it opens with a marker
    where the canary's run would end after it, which is the whole value: :data:`REDACTED_VALUE`,
    or ``own``, the character the first reading writes in its place (:data:`OWN`, #578). From a
    word it reaches:

    1. **Across a tab** to the next word, while the word is a lead word (:data:`_LEAD_WORD`): the
       canary's run crosses a tab, so a word after one is still the value's (#502). The next word
       must start where a run could go on (:func:`_reached`).
    2. **Across blanks** to the next word, while the word ends in a bearer scheme word
       (:data:`_SCHEME_WORD`, glued to anything before it, #510), so a doubled scheme word goes with
       the token after both (#497), and wherever the value would end just after one, a scheme word
       a tab glues to it included (:func:`_token_after_a_scheme_word`). A scheme word with nothing
       after it on its record is the value alone.
    3. **Into a value of its own** at a credential name's ``=`` outside every quote in the word
       (``x,DB_PASSWORD=<TAB>…``): the redactor's next search starts past that ``=``, so the name's
       value is read here, by this same reading, and goes with this one (#504's review).

    Each word is read once, the canary's run once from each place the value goes on past it, and the
    walk stops where a word's shell reading runs past its lead word's tab (a ``${`` the lead word
    reads as plain text): the value already reaches that far. So the value is linear in its
    length."""
    canary_run = _CANARY_RUN if own == REDACTED_VALUE else _CANARY_RUN_TO_OWN
    run_end = canary_run.match(text, start).end()
    end = run_end
    at = start
    while True:  # a value from `at`
        if past is not None and end > past:
            return end
        if wide and (kept := _kept_end(text, at, own)) is not None:
            return max(end, kept)
        if gap:
            at = _VALUE_GAP.match(text, at).end()  # the gap before it is the value's (#561)
            if at >= len(text) if wide else not _reached(text, at):
                # Nothing but a gap, or a gap before a `,`, a `}` or the text's end, as after a
                # scheme word's gap: the canary's run is the whole value.
                return end
            if at >= run_end:  # the canary's run from where the value starts, past its gap
                run_end = canary_run.match(text, at).end()
                end = max(end, run_end)
        floor = at
        if not wide and (kept := _kept_end(text, at, own)) is not None:
            return max(end, kept)
        if not gap and (tabs := _TABS.match(text, at).end()) > at:
            if not _reached(text, tabs):
                return end  # nothing after the tabs is the value's: a blank, a stop or a break
            at = tabs
        while True:  # the words it reaches
            if past is not None and end > past:
                return end
            word_end, at_a_name = _shell_word_end(text, at, pieces=pieces)
            end = max(end, word_end)
            if at_a_name:
                break  # a credential name's `=`: its value is read as one from here
            if (token := _token_after_a_scheme_word(text, at, word_end, gap, wide)) is not None:
                at = token  # a word after the blanks, on the same record
                if at >= run_end:
                    run_end = canary_run.match(text, at).end()
                    end = max(end, run_end)
                continue
            lead = _LEAD_WORD.match(text, at)
            if lead is None or word_end > lead.end() or not _reached(text, lead.end()):
                # No lead word, one the shell reads past, or nothing after its tabs: the value ends,
                # unless it ends just after a scheme word.
                if (token := _token_after_a_scheme_word(text, floor, end, gap, wide)) is None:
                    return end
                at = floor = token
                if at >= run_end:
                    run_end = canary_run.match(text, at).end()
                    end = max(end, run_end)
                continue
            at = lead.end()
        at = word_end
        if at >= run_end:
            run_end = canary_run.match(text, at).end()
            end = max(end, run_end)


def redact_credentials(text: str) -> str:
    """``text`` with every credential-named assignment's value replaced by :data:`REDACTED_VALUE`.

    The name stays. The value (:func:`_value_end`) is every shell word it reaches from the
    character after the ``=`` (:func:`_shell_word_end`), so a quoted value, a ``"$(…)"`` or a value
    a JSON writer escaped (``\\"a b\\"``, #580) goes whole, and the canary's own run, so whatever
    the canary would read as the value is gone in every record the text is written into, a prose
    line that keeps a tab included. It reaches across a tab after a lead word (#502), past a
    bearer scheme word to its token (#497: any word ending in one, #510), and into the value of a
    credential name standing in it outside a quote (#504's review).
    A gap of whitespace or control characters before a value, line breaks included, is the value's
    and is taken with it, so the marker stands directly after the name (#561): read by a second
    reading after the first, on what the first left. A word of prose after ``NAME= `` is the
    accepted cost. An empty value (nothing but spaces and record breaks before the text's end, a
    ``,`` or a ``}``) has nothing to hide and is left as it is; a run the canary would read there
    (a tab, an escape) is still redacted.
    Linear in ``text``, and idempotent: a marker where the canary's run would end after it is a
    whole value, so a value redacted where it is bounded and again where it is rendered stays one
    marker. Every marker is written whole (#578): the first reading writes one character in its
    place (:data:`OWN`), which the gap reading reads as one piece, never cut. Both readings are
    made once with a JSON-escaped piece and once without one, and every character either pass
    hides is hidden (:func:`_hidden`).
    """
    if "=" not in text:
        return text
    return _read_twice(text)


def _read_twice(text: str) -> str:
    """``text`` read by the first reading, then by the gap reading on what it left, each marker the
    first wrote whole.

    Two readings, the gap reading after the first and on what it left (#561), never in its place:
    read in place, a value past a gap held a later name its reading took as text (inside a quote),
    and that name's own value shipped. The gap reading only writes a marker over what the first
    left, so the redaction never takes less than the first reading did alone, but for a value of
    gap characters alone the first leaves to it and it reads as empty (``B_KEY=<NUL><TAB>}``),
    which holds nothing to hide. The first leaves to it every value of gap characters alone, and
    every value the gap reading reaches farther from the same ``=`` (a marker there would be one the
    gap reading keeps), going on past that value as it always did. ``wake-runner``'s ``jq`` fallback
    reads farther by the same window (``tests/fallback_rule.py``, basecradle-router#578).

    The first reading writes :data:`OWN` where its marker goes (#578). The gap reading visits every
    name the first reading marked and keeps its :data:`OWN` as it keeps a marker, writing the marker
    over it where it stands; one a quote or a value runs over goes whole with that span. So no
    :data:`OWN` is left once both readings are done. Written as the marker itself, it was text the
    gap reading read again: a quote that reading opened before a name (``A_TOKEN= 'q B_TOKEN=…``)
    closed on the marker's opening ``'``, its value ended inside the marker, and the marker's tail
    shipped behind the gap reading's own. A text that already holds :data:`OWN` is read with the
    marker itself, as before #578.

    Both readings make one pass (:func:`_hidden`), and two passes are made on every text: this
    one, and ``main``'s before #578, without a JSON-escaped piece and with the marker written where
    it stands. The marker goes over every character either pass hides, written from the spans each
    reading marks, so it is written once over what both hid, and whole, and the redaction never
    keeps a character ``main`` took (#578): a piece only lengthens a value, but the word a value
    it lengthened reads on with can open a quote over a later name (``A_TOKEN=\\"a b\\",'B_TOKEN='
    K9…``), and the marker written whole closes no quote the gap reading opened before a name
    (``A_TOKEN=<TAB> 'q B_TOKEN=x C_TOKEN=<LF>K9…``, where the cut marker's ``'`` closed it and
    ``C_TOKEN=`` was read): in each, that name is text and never searched in this pass, and its
    value is hidden by ``main``'s.

    A third reading is made beside the two passes, never in their place (#578): the gap reading as
    basecradle-harness 0.225.0 reads it (:func:`_value_end`'s ``wide``), on the text as it came,
    where a value past a gap opens at anything, a ``,`` or a ``}`` included
    (``DB_PASSWORD=<TAB>}…``, ``A_TOKEN=Bearer ,eyJ…``). Widened in place, the passes' value past a
    gap could take a later name inside its quote as text and that name's value shipped
    (``A_TOKEN= ,'B_TOKEN=' K9…``); beside them, the union keeps every character the two passes
    took. It is one reading, with no first reading and no window read farther, so it costs a
    reading of the text, not a pass.
    """
    own = REDACTED_VALUE if OWN in text else OWN
    spans = heapq.merge(
        _hidden(text, own, pieces=True),
        _hidden(text, REDACTED_VALUE, pieces=False),
        _marked(text, gap=True, own=own, pieces=True, wide=True),
    )
    return _written(text, list(_union(spans)), REDACTED_VALUE)


def _hidden(text: str, own: str, *, pieces: bool) -> list[tuple[int, int]]:
    """Where both readings, the first and then the gap reading on what it left, hide ``text``: the
    spans the first marks, and the gap reading's spans read back into ``text`` (:func:`_back`), in
    order, every two that overlap or touch made one.

    :func:`_read_twice` makes the two readings twice, with a JSON-escaped piece
    (:func:`_escaped_quote_end`) and ``own``, and as ``main`` made them, without one (``pieces``)
    and with the marker itself, and hides every character either pass hides (#578, from
    basecradle-harness#1058). Each pass is whole, both of its readings made one way: united reading
    by reading instead, a value the first reading leaves to the gap reading in one pass
    (:func:`_reaches_farther`) is marked short by the other, and the gap reading keeps that mark,
    so the redaction took less than either pass alone."""
    first = list(_marked(text, gap=False, own=own, pieces=pieces))
    middle = _written(text, first, own)
    gap = _marked(middle, gap=True, own=own, pieces=pieces)
    return list(_union(heapq.merge(first, _back(gap, first, len(own)))))


def _back(
    spans: Iterable[tuple[int, int]], first: list[tuple[int, int]], own: int
) -> Iterator[tuple[int, int]]:
    """``spans``, read in the text the first reading wrote (``own`` characters over each of the
    ``first`` spans), each read back into the text it read, in order. A span that starts or ends
    inside a mark the first wrote takes that mark's whole span: so a gap reading that cuts a marker
    the text already held (a text holding :data:`OWN` is read with the marker itself) hides the
    whole value it stood for."""
    i = 0
    shift = 0  # how much farther a place in the text stands than in what the first wrote
    starts: list[int] = []  # where each of the first's marks stands in what it wrote
    for start, end in first:
        starts.append(start - shift)
        shift += end - start - own

    def read_back(at: int, *, ends: bool) -> int:
        nonlocal i
        while i < len(first) and starts[i] + own <= at:
            i += 1
        if i < len(first) and (starts[i] < at if ends else starts[i] <= at):
            return first[i][1] if ends else first[i][0]
        if i == 0:
            return at
        return at + first[i - 1][1] - (starts[i - 1] + own)

    for start, end in spans:
        yield read_back(start, ends=False), read_back(end, ends=True)


def _written(text: str, spans: Iterable[tuple[int, int]], marker: str) -> str:
    """``text`` with ``marker`` over each of ``spans``, which are in order and apart."""
    out: list[str] = []
    pos = 0
    for start, end in spans:
        out.append(text[pos:start])
        out.append(marker)
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _redacted(text: str, *, gap: bool, own: str = REDACTED_VALUE) -> str:
    """``text`` with each value one reading marks (:func:`_marked`, with a JSON-escaped piece) made
    a marker where it stands: the gap reading's :data:`REDACTED_VALUE`, the first reading's
    ``own``. Each reading wrote its markers in place so before #578, and the tests read the marker
    that cut by it; the reading is otherwise today's (the piece, the farther reading), so a test
    measures the place a marker is written, never the reading before #580 or #578's window."""
    return _written(
        text, _marked(text, gap=gap, own=own, pieces=True), REDACTED_VALUE if gap else own
    )


def _marked(
    text: str, *, gap: bool, own: str, pieces: bool, wide: bool = False
) -> Iterator[tuple[int, int]]:
    """Where one reading marks each value, in order: the span from the character after a credential
    name's ``=`` to the value's end (:func:`_value_end`), the next name searched for past it. The
    first reading (not ``gap``) leaves a value of gap characters alone to the gap reading, and every
    value that reading reaches farther (:func:`_read_twice`), and an empty value marks nothing. With
    ``wide`` (and ``gap``), the gap reading past every gap (:func:`_value_end`'s ``wide``, #578)."""
    pos = 0
    while (match := _CREDENTIAL_NAME.search(text, pos)) is not None:
        start = match.end()
        end = _value_end(text, start, gap, own=own, pieces=pieces, wide=wide)
        if end > start and (
            gap
            or not (
                _GAP_ONLY.fullmatch(text, start, end)
                or _reaches_farther(text, start, end, pieces=pieces)
            )
        ):
            yield start, end
        pos = end


def _union(spans: Iterable[tuple[int, int]]) -> Iterator[tuple[int, int]]:
    """``spans``, in order of their starts, with every two that overlap or touch made one."""
    current: tuple[int, int] | None = None
    for start, end in spans:
        if current is not None and start <= current[1]:
            current = (current[0], max(current[1], end))
            continue
        if current is not None:
            yield current
        current = (start, end)
    if current is not None:
        yield current


#: How far past a value the gap reading is read to say whether it reaches farther (#561): a reading
#: that reaches the window's end is farther. Bounded, so the first reading stays linear however
#: far a quote left open would carry the gap reading; the box reads its own by the same window
#: (``tests/credential_rule.py`` ``FARTHER_WINDOW``).
FARTHER_WINDOW = 4096


def _reaches_farther(text: str, start: int, end: int, *, pieces: bool = True) -> bool:
    """Whether the gap reading of the value from ``start`` reaches past ``end``, the first reading's
    end, read within :data:`FARTHER_WINDOW` characters past it and no farther than it must, with a
    JSON-escaped piece or without one as the first reading was (``pieces``). Only a first reading
    that ends at a gap character can be read farther: the gap reading reads past a gap only at a
    value's start, after an inner name's ``=`` and after a scheme word, and the first reading ends
    at each of those right before the gap."""
    if end >= len(text) or not _GAP_CHAR.match(text, end):
        return False
    # The window starts past the gap at the first reading's end, however long it runs, so a gap
    # longer than the window never hides the value after it.
    gap_end = _VALUE_GAP.match(text, end).end()
    window = text[start : gap_end + FARTHER_WINDOW]
    return _value_end(window, 0, gap=True, past=end - start, pieces=pieces) > end - start


def _render_value(value: object) -> str:
    """One field's value, rendered by the fleet's one value rule — or ``""`` when empty.

    The rule is basecradle-harness ``docs/telemetry.md`` → The Grammar, the one
    definition (the harness's ``_observability._value``); this is the router's copy of
    it. (The ``detail=`` remap in ``vector.yaml`` that was once a third copy retired with
    the builders' telemetry receiver, #486.)

    1. **Flatten.** Every run of whitespace becomes one space, trimmed at both ends, so
       a record stays one line. A control character that is not whitespace (an escape,
       a NUL) becomes a space first, as the harness's ``_flatten`` does (harness
       0.177.0, so the fleet's renderers flatten the same bytes) — what keeps a value
       from painting the line outside :func:`paint`.
    2. **Quote** a value holding a space, an ``=`` or a double quote, so it reads as
       *one* value rather than as extra fields — and turn its own ``"`` into ``'``.

    Step 2's swap is the point (basecradle-router#396). Every fleet consumer anchors a
    token **outside every quoted value** by counting the ``"`` before it, so a quote is
    never escaped: a ``\\"`` (what ``json.dumps`` wrote here before) is still a ``"`` to
    that count, flips it, and lets a value such as ``upstream said " stage=wake
    outcome=failed`` forge a line's verdict. A backslash is an ordinary character and
    passes through untouched, as in the harness.

    Before either step, a credential-named assignment's value is redacted
    (:func:`redact_credentials`, #491), on the text as it came, so a quoted value that
    spans lines is still read as one. Every field of every line both writers render
    passes here, so no field, now or added later, can carry one.

    A ``bool`` renders lowercase (see :func:`log_fields`). Two of the harness's ``kv``
    jobs are not this function's: bounding a value's length (240 characters there),
    which is a separate job from quoting and is :func:`bounded`'s, applied by the caller
    to foreign text only (the router's own values are never bounded), and every other
    credential shape, which is the box's ``ai_scrub``, run over every journald line.
    """
    text = ("true" if value else "false") if isinstance(value, bool) else str(value)
    text = " ".join(_CONTROL.sub(" ", redact_credentials(text)).split())
    if " " in text or "=" in text or '"' in text:
        return '"' + text.replace('"', "'") + '"'
    return text


#: The fleet's bound on a free-text value, in characters (basecradle-harness ``docs/telemetry.md`` →
#: The Grammar), the ellipsis included.
BOUND = 240

#: One character of the run every length-gated credential rule on the box matches. A cut never falls
#: inside such a run: a credential cut short of its rule's minimum would match no rule and ship.
_CREDENTIAL_CHAR = re.compile(r"[A-Za-z0-9_-]")
_TRAILING_CREDENTIAL_RUN = re.compile(r"[A-Za-z0-9_-]*\Z")


def bounded(value: object, limit: int = BOUND) -> str:
    """``value`` flattened and cut to at most ``limit`` characters, ending in ``…`` when cut.

    For foreign text only (a vendor's error, a tool's failure): the router's own values are never
    bounded, which is why :func:`log_fields` does not call this. It is the harness's ``bounded``
    (#385): the cut backs off to the last character outside a ``[A-Za-z0-9_-]`` run, so a token
    is either whole, and so redactable by the box's ``ai_scrub`` after it, or absent. A value that
    is one such run past the bound is returned empty, and :func:`log_fields` then drops the field.

    A credential-named assignment's value is redacted first (:func:`redact_credentials`, #491),
    so the bound is spent on what a reader may see, and a value the cut would have halved is gone
    whole. The harness's ``bounded`` scrubs in its caller, ``kv``, before the cut, to the same end.
    An assignment is one token to the cut, too: one the cut would reach (a marker it would halve,
    a marker or an ``=`` the ``…`` would be glued to) goes whole, name and all. Otherwise the
    renderer, redacting again, reads the cut marker or the ``…`` as a value and writes a whole
    marker in its place, past the bound and with no ``…`` to say the text was cut.
    """
    text = " ".join(_CONTROL.sub(" ", redact_credentials(str(value))).split())
    if len(text) <= limit:
        return text
    head = text[: limit - 1]
    if _CREDENTIAL_CHAR.fullmatch(text[limit - 1]):
        head = _TRAILING_CREDENTIAL_RUN.sub("", head)
    head = head.strip()
    while (name := _last_name(text, len(head))) is not None:
        if _value_end(text, name.end(), gap=True) < len(head):
            break  # the last assignment before the cut ends before it: nothing reaches the cut
        head = _TRAILING_CREDENTIAL_RUN.sub("", text[: name.start()]).strip()
    return f"{head}…" if head else ""


def _last_name(text: str, end: int) -> re.Match[str] | None:
    """The last credential name in ``text`` whose ``=`` lies before ``end``, or ``None``."""
    last = None
    for last in _CREDENTIAL_NAME.finditer(text, 0, end):  # noqa: B007 — the loop keeps the last
        pass
    return last


def log_fields(**pairs: object) -> str:
    """Render ``pairs`` as a ``key=value`` run, dropping the empty ones.

    The one renderer behind every line the router logs, so a stage line, a retry
    warning, a breaker trip, and the startup banner cannot drift apart in shape. Each
    value is rendered by :func:`_render_value`, the fleet's one value rule: a value
    carrying whitespace, an ``=`` or a quote — an error message, always — is
    double-quoted with its own ``"`` turned into ``'``, so it stays a *single* field
    and a grep for the field after it still matches; a ``None`` value, or one that
    renders empty (``""``, whitespace only), is dropped rather than logged as ``key=``
    (``0`` is a value, and is kept).

    A ``bool`` renders lowercase — ``key=true``, never Python's ``True`` — and ``False``
    is a value like ``0``, never dropped as empty. No field passes a bool today
    (basecradle-router#222 retired the one that did), but this is the *renderer's*
    contract rather than that field's: a log value is a label a metric extractor lifts
    and a dashboard filters on literally, so it must be spelled the way every other
    structured surface in the fleet spells it (JSON evidence, logfmt, the NOC's queries)
    rather than the way ``str()`` happens to render a Python object — and a key whose
    ``false`` was dropped as empty would leave a filter matching nothing, silently. Both
    are pinned by their own test, so the next bool field is correct on arrival instead
    of re-deriving this.

    It renders *values*, never colour: a painted token is assembled by :func:`paint` at
    the call site, so no field's value can smuggle an escape into the middle of a token.

    **Inside a marked request, ``source=`` names the synthetic route that vouched for it**
    (:func:`synthetic_origin`, #461): ``source=github`` renders ``source=probe
    via=github``, so every line the daemon writes for the fleet's own test traffic carries
    the fleet's one synthetic tag, from whichever layer writes it. A ``source`` that
    already is the synthetic route renders unchanged.
    """
    origin = _SYNTHETIC_ORIGIN.get()
    parts = []
    for key, value in pairs.items():
        if value is None:
            continue
        text = _render_value(value)
        if not text:
            continue
        if key == "source" and origin is not None and text != origin:
            parts.append(f"source={origin}")
            parts.append(f"via={text}")
        else:
            parts.append(f"{key}={text}")
    return " ".join(parts)


#: The synthetic route that vouched for the request being served, or ``None``. Set only by
#: :func:`synthetic_origin`, around one request, after its mark has verified.
_SYNTHETIC_ORIGIN: ContextVar[str | None] = ContextVar(
    "basecradle_router_synthetic_origin", default=None
)


@contextmanager
def synthetic_origin(source: str | None) -> Iterator[None]:
    """Render every ``source=`` logged in this context as ``source``'s, ``via`` its own.

    ``source`` is the synthetic route whose secret verified the request's mark
    (:mod:`basecradle_router.synthetic`); ``None``, for a request with no verified mark,
    changes nothing. A context variable rather than a parameter because the lines about one
    request are written by the server, the pipeline, every route, the wake-lock guard and
    the breaker, and a parameter threaded through all of them is one a new line forgets:
    here a line written later carries the tag by construction. It holds for the request's
    task, and the wake scheduler carries it onto the thread that runs the request's wake.
    """
    if source is None:
        yield
        return
    token = _SYNTHETIC_ORIGIN.set(source)
    try:
        yield
    finally:
        _SYNTHETIC_ORIGIN.reset(token)


def active_synthetic_origin() -> str | None:
    """The synthetic route vouching for the request being served, or ``None``."""
    return _SYNTHETIC_ORIGIN.get()
