"""A private key's armor in the fleet's scrub (basecradle-router#573).

The definition is basecradle-harness `docs/secret-shapes.md` → `private_key_armor` (v0.221.0, read
through JSON's escapes at v0.223.0, #576), and
`tests/armor_rule.py` states it twice: line by line in Python (`armor_rule.spans`, the oracle) and
as the box's patterns. Here the box's reading, run alone by the boxes' Vector, is held to the
oracle byte for byte on the differential's armor stream and on the shapes the definition names; the
whole block is held to take every secret the oracle takes; and the reading's bounds fail closed.

Vector is required in CI and a skip elsewhere, as in `tests/test_vector_unit.py`.
"""

from __future__ import annotations

import itertools
import json
import random
import re
from pathlib import Path

import pytest

import armor_rule
import scrub_block
import scrub_differential as sd
import test_vector_unit as tvu
from basecradle_router.logfmt import VALUE_GAP_RANGES

MARK = scrub_block.MARKS["p"]
SECRET = sd.SECRET

#: A body line, fabricated, with the secret in it.
LINE = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" + SECRET + "BKcwggSjAgEAAoIB"
KEY = "\n".join([LINE, "AQDFab1catedQ7ZkW9xDiffVq3Lm8Rt0", "q3Lm8Rt"]) + "\n"


@pytest.fixture(scope="module")
def vector() -> str:
    return tvu._vector()


def _alone(vector: str, texts: list[str], tmp_path: Path) -> list[str]:
    """Each text through the block with the armor's statements and no other rule's."""
    return sd._run_vrl(vector, scrub_block.alone("armor") + ".message = msg\n", texts, tmp_path)


def _whole(vector: str, texts: list[str], tmp_path: Path) -> list[list[str]]:
    """Each text through every host's whole `ai_scrub` (`scrub_sources`), the writer check taken
    out: one list of readings per distinct source."""
    return [sd.box_readings(vector, source, texts, tmp_path) for source in sd.scrub_sources()]


# --- the oracle -----------------------------------------------------------------------------------


def test_the_oracle_reads_the_harness_s_gap_and_the_definition_s_fields() -> None:
    # The gap between an armor's lines is the harness's own `[\s\x00-\x1f\x7f-\x9f]`, the set the
    # router's value gap already holds (`VALUE_GAP_RANGES`, held to the harness on #561), and the
    # five fields are the release's, as `secret-shapes.json` spells them.
    harness_gap = {
        point
        for point in range(0x110000)
        if not 0xD800 <= point < 0xE000 and armor_rule._GAP_CHAR.fullmatch(chr(point))
    }
    assert harness_gap == {p for a, b in VALUE_GAP_RANGES for p in range(a, b + 1)}
    assert armor_rule.FIELDS == {
        "label": "(?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?",
        "maximum_length": 16384,
        "body": "[A-Za-z0-9+/=]",
        "minimum_body_line": 16,
        "header": "(?:Proc-Type|DEK-Info|Comment|Version|Hash|Charset|MessageID)",
    }


def test_the_box_s_context_is_exactly_the_places_inside_no_escape() -> None:
    # `NOT_IN_AN_ESCAPE` is the box's spelling of `_inside_an_escape` over the five characters
    # before a place (#576): over every five characters of a backslash, a `u`, a digit, a letter
    # that is one and a letter that is none, it matches exactly where the place is inside none.
    pattern = re.compile(armor_rule.NOT_IN_AN_ESCAPE)
    for chars in itertools.product("\\u0Fx", repeat=armor_rule.CONTEXT):
        text = "".join(chars)
        inside = armor_rule._inside_an_escape(text, len(text))
        assert (pattern.fullmatch(text) is None) == inside, text


def test_the_oracle_reads_the_escapes_as_the_definition_s_v0_223_0() -> None:
    # The readings v0.223.0 moved (basecradle-harness#1053), in the router's names: `\t` and `\f`
    # are separators beside `\n` and `\r`, an escaped `/` is a body character, the escaped line
    # breaks taken after an armor stay `\n` and `\r`.
    assert armor_rule.ESCAPED_GAP_LETTERS == "nrtf"
    assert armor_rule.BODY_UNIT == r"(?:[A-Za-z0-9+/=]|\\+/)"
    assert armor_rule.CHECKSUM == r"=(?:[A-Za-z0-9+/]|\\+/){4}"
    assert armor_rule.ESCAPED_BREAKS == r"(?:\\+[nr])*"
    assert armor_rule.LINE_BREAK == r"(?:\r\n|[\r\n]|\\+r\\+n|\\+[nr])"


#: The shapes the definition names, and what the oracle leaves of each (`None`: all of it).
SHAPES = [
    # The document's own example: whatever stands between a BEGIN and an END line goes.
    (
        "A PEM starts with -----BEGIN PRIVATE KEY-----, then base64,"
        " then -----END PRIVATE KEY-----.",
        "A PEM starts with {m}.",
    ),
    # Closed, raw and escaped, the escaped line breaks after it taken, so a JSON string's
    # closing quote stays.
    ("x -----BEGIN RSA PRIVATE KEY-----\n" + KEY + "-----END RSA PRIVATE KEY----- y", "x {m} y"),
    (
        '{"k":"-----BEGIN PRIVATE KEY-----\\n' + LINE + '\\n-----END PRIVATE KEY-----\\n"}',
        '{"k":"{m}"}',
    ),
    # Never closed: the BEGIN line and the body after it; the text after the body is kept.
    ("-----BEGIN EC PRIVATE KEY-----\n" + LINE + "\nshort\nprose after", "{m}\nshort\nprose after"),
    # Never opened: the END line, the line beside it of any length, and each line of at least
    # sixteen before it.
    ("resumed: " + KEY + "-----END PRIVATE KEY----- after", "resumed: {m} after"),
    # An OpenPGP armor: its headers, its blank line and its checksum.
    (
        "-----BEGIN PGP PRIVATE KEY BLOCK-----\nVersion: GnuPG v2\nComment: x\n\n"
        + LINE
        + "\n=AbCd\n-----END PGP PRIVATE KEY BLOCK-----",
        "{m}",
    ),
    # A checksum beside the END line takes the short line before it too.
    ("abc\n" + "AB\n=AbCd\n-----END PGP PRIVATE KEY BLOCK-----", "abc\n{m}"),
    # A public key and a certificate are no secret: their armor is never taken.
    ("-----BEGIN PUBLIC KEY-----\n" + KEY + "-----END PUBLIC KEY-----", None),
    ("-----BEGIN CERTIFICATE-----\n" + KEY + "-----END CERTIFICATE-----", None),
    # Not matched at all, as the definition states: four dashes, URL-encoded.
    ("---- BEGIN SSH2 ENCRYPTED PRIVATE KEY ----\n" + KEY, None),
    ("-----BEGIN%20PRIVATE%20KEY-----\n" + KEY, None),
    ("-----BEGIN private key-----\n" + KEY, None),
    # Every label ending in PRIVATE KEY, and an END line's label need not be its BEGIN line's.
    ("-----BEGIN OPENSSH PRIVATE KEY-----\n" + KEY + "-----END OPENSSH PRIVATE KEY-----", "{m}"),
    ("-----BEGIN RSA PRIVATE KEY-----\n" + LINE + "\n-----END EC PRIVATE KEY----- x", "{m} x"),
    # The reach, 16,384 characters from the BEGIN line's first dash to the END line's end: at it,
    # closed; one past it, each line is read alone.
    ("-----BEGIN PRIVATE KEY----- " + "." * 16330 + " -----END PRIVATE KEY-----", "{m}"),
    (
        "-----BEGIN PRIVATE KEY----- " + "." * 16331 + " -----END PRIVATE KEY-----",
        "{m} " + "." * 16331 + " {m}",
    ),
    # Read back no further than 16,384 characters: here the floor is a line's first character.
    (
        "." + ("A" * 63 + "\n") * 300 + "-----END PRIVATE KEY-----",
        "." + ("A" * 63 + "\n") * 44 + "{m}",
    ),
    # Eight header lines, then the body; a ninth is no header, so the BEGIN line goes alone.
    ("-----BEGIN PRIVATE KEY-----" + "\nComment: a" * 8 + "\n" + LINE + "\nx", "{m}\nx"),
    (
        "-----BEGIN PRIVATE KEY-----" + "\nComment: a" * 9 + "\n" + LINE,
        "{m}" + "\nComment: a" * 9 + "\n" + LINE,
    ),
    # Header lines after escaped line breaks, as a flattened journal line carries them.
    ("-----BEGIN PRIVATE KEY-----\\nComment: a\\r\\nVersion: 1\\n" + LINE + " tail", "{m} tail"),
    # A body line of sixteen is read after a BEGIN line, one of fifteen is not.
    ("-----BEGIN PRIVATE KEY-----\n" + "A" * 16 + "\nprose", "{m}\nprose"),
    ("-----BEGIN PRIVATE KEY-----\n" + "A" * 15 + "\nprose", "{m}\n" + "A" * 15 + "\nprose"),
    # Line breaks escaped twice, between the lines and after the body.
    ("-----BEGIN PRIVATE KEY-----\\\\n" + LINE + "\\\\nend", "{m}end"),
    # Through JSON's escapes (v0.223.0, #576). An escaped `\t` or `\f` separates lines, forward and
    # back; a `\b` does not. An escaped `/` is a body character, its backslashes with it, counted
    # once, so a key PHP wrote and cut before its END line goes whole.
    ("-----BEGIN PRIVATE KEY-----\\t" + LINE + "\\t" + LINE + "\\tmore", "{m}\\tmore"),
    ("-----BEGIN PRIVATE KEY-----\\f" + LINE + "\\b" + LINE, "{m}\\b" + LINE),
    (
        '{"k":"-----BEGIN PRIVATE KEY-----\\n' + LINE[:20] + "\\/" + LINE[20:] + '"}',
        '{"k":"{m}"}',
    ),
    ("-----BEGIN PRIVATE KEY-----\n" + "A\\\\\\/" * 8 + " x", "{m} x"),
    ("-----BEGIN PRIVATE KEY-----\n" + "A\\/" * 7 + "A x", "{m}\n" + "A\\/" * 7 + "A x"),
    ("-----BEGIN PRIVATE KEY-----\n" + "A\\/" * 8 + " x", "{m} x"),
    # A line read back never starts inside a JSON escape, so the line stays JSON: `x\t` and
    # `\u00e9` are kept whole, as are `\b` and `\"`; after `\\` the body's first character is kept
    # (the definition's stated cost); a cut `\u00` keeps the character after it; `\\\/` goes with
    # the line it is glued to.
    ('{"k": "x\\t' + LINE + '\\n-----END PRIVATE KEY-----"}', '{"k": "x\\t{m}"}'),
    ('{"k": "caf\\u00e9' + LINE + '\\n-----END PRIVATE KEY-----"}', '{"k": "caf\\u00e9{m}"}'),
    ('{"k": "\\b' + LINE + '\\n-----END PRIVATE KEY-----"}', '{"k": "\\b{m}"}'),
    ('{"k": "\\"' + LINE + '\\n-----END PRIVATE KEY-----"}', '{"k": "\\"{m}"}'),
    ('{"k": "\\\\' + LINE + '\\n-----END PRIVATE KEY-----"}', '{"k": "\\\\M{m}"}'),
    ('{"k": "\\u00' + LINE + '\\n-----END PRIVATE KEY-----"}', '{"k": "\\u00M{m}"}'),
    ('{"k": "\\\\\\/' + LINE + '\\n-----END PRIVATE KEY-----"}', '{"k": "{m}"}'),
    # An escaped line break between lines is still read across, and a line under the least before
    # it is not: the body starts past that break.
    ("a\\n" + LINE + "\\n" + LINE + "\\n-----END PRIVATE KEY-----", "a\\n{m}"),
]


@pytest.mark.parametrize(("text", "want"), SHAPES)
def test_the_oracle_reads_the_definition_s_shapes(text: str, want: str | None) -> None:
    assert armor_rule.redact(text, MARK) == (text if want is None else want.replace("{m}", MARK))


# --- the box against the oracle -------------------------------------------------------------------

#: Shapes at the readings' edges, each read by the box exactly as by the oracle.
EDGES = [
    # The two shapes #573 found the definition read short, read through at v0.223.0 (#576): a body
    # read back from just after a JSON escape other than a line break's, and a body whose lines
    # hold a `\/` or are separated by a `\t`.
    '{"k": "x\\t' + LINE + '\\n-----END PRIVATE KEY-----"}',
    '{"k": "caf\\u00e9' + LINE + '\\n-----END PRIVATE KEY-----"}',
    '{"k":"-----BEGIN PRIVATE KEY-----\\n' + LINE[:20] + "\\/" + LINE[20:] + '"}',
    "-----BEGIN PRIVATE KEY-----\\t" + LINE + "\\tmore",
    # The reach's edge in a run of escapes (#576): a key read back to its full reach can stop
    # right after a backslash, and the window's context keeps the line from starting there. Each
    # run is shifted so the floor falls at every place in its unit.
    *(
        "x" * pad + unit * (16384 // len(unit) + 3) + tail
        for unit in ("\\/", "\\\\\\/", "\\u00e9", "\\\\u00e9", "\\t", "A\\/", "\\\\")
        for pad in range(7)
        for tail in (
            "AAAAAAAAAAAAAAAAAAAA\\n-----END PRIVATE KEY-----",
            "\\n-----END PRIVATE KEY-----",
        )
    ),
    # The context is in characters too: a character of more than one byte at the floor.
    "é" * 3 + ("\\u00e9" + "A" * 26) * 600 + "\\n-----END PRIVATE KEY-----",
    "\u2028\\" + "/A" * 9000 + "\\n-----END PRIVATE KEY-----",
    # A body read back to the text's start: blanks stand before it, inside no escape.
    "u00e9" + LINE + "\\n-----END PRIVATE KEY-----",
    "9" + LINE + "\\n-----END PRIVATE KEY-----",
    # The reach is in characters: an armor of more than 16,384 bytes and no more characters is
    # read closed; one of more characters is read forward and back instead.
    "-----BEGIN PRIVATE KEY-----\n"
    + "\u00a0".join(["é" * 20] * 600)
    + "\n"
    + LINE
    + "\n-----END PRIVATE KEY-----",
    "-----BEGIN PRIVATE KEY-----\n" + "\n".join([LINE] * 300) + "\nx\n-----END PRIVATE KEY-----",
    # Reading back past 16,384 bytes of a body with gaps of more than one byte: the window starts
    # 16,384 characters back, never bytes.
    "head " + "\u2028".join([LINE] * 300) + "\u2028-----END PRIVATE KEY-----",
    "head " + "\u00a0".join([LINE] * 300) + "\u00a0-----END PRIVATE KEY-----",
    "head " + "\n".join([LINE] * 300) + "\n-----END PRIVATE KEY-----",
    # A BEGIN line inside a header's value, and an END line sharing a BEGIN line's dashes.
    "-----BEGIN PRIVATE KEY-----\nComment: x -----BEGIN PRIVATE KEY----- y\n" + LINE,
    "-----BEGIN PRIVATE KEY-----END PRIVATE KEY-----END PRIVATE KEY-----",
    # Headers taken only before a body; nine headers are one too many; an escaped value's `\n`.
    "-----BEGIN PRIVATE KEY-----\nComment: a\nComment: b\nprose",
    "-----BEGIN PRIVATE KEY-----" + "\nComment: a" * 9 + "\n" + LINE,
    "-----BEGIN PRIVATE KEY-----\nComment: C:\\new\n" + LINE,
    # A line after a backslash that is no escaped line break is read; one after one is not.
    '{"k":"x\\t' + LINE + '  -----END PRIVATE KEY-----"}',
    "a\\nAAAAAAAAAAAAAAA\\n" + LINE + "\n-----END PRIVATE KEY-----",
    # A body cut by a window: 4 KiB and 64 KiB into the open reading, in a header and in a line.
    "-----BEGIN PRIVATE KEY-----\n" + "\n".join([LINE] * 70) + "\n" + "x" * 10,
    "-----BEGIN PRIVATE KEY-----\nComment: " + "c" * 5000 + "\n" + LINE + "\nkept",
    "-----BEGIN PRIVATE KEY-----" + "\\n" * 3000 + LINE,
    "-----BEGIN PRIVATE KEY-----\n" + "\n".join([LINE] * 1100) + "\nkept after",
    # Escaped line breaks after an armor, past a window.
    "-----BEGIN PRIVATE KEY-----\n" + LINE + "\n-----END PRIVATE KEY-----" + "\\n" * 2500 + "x",
]


def test_the_box_reads_the_definition_s_shapes_as_the_oracle_does(
    vector: str, tmp_path: Path
) -> None:
    texts = [*EDGES]
    texts += [text for text, _ in SHAPES]
    for text, got in zip(texts, _alone(vector, texts, tmp_path), strict=True):
        assert got == armor_rule.redact(text, MARK), text[:200]


def test_the_box_reads_every_armor_of_the_corpus_as_the_oracle_does(
    vector: str, tmp_path: Path
) -> None:
    # The differential's two armor streams, as written and as a JSON writer escapes them (#576), at
    # CI's seed and three more: byte for byte, every span the oracle takes the box takes, and
    # nothing else.
    texts = []
    for seed in (sd.SEED, 1, 2, 3):
        rng, escaped = random.Random(f"armor:{seed}"), random.Random(f"armor-escaped:{seed}")
        texts += [sd._armor_text(rng) for _ in range(sd.LINES // 10)]
        texts += [sd._armor_escaped_text(escaped) for _ in range(sd.LINES // 10)]
    taken = sum(SECRET not in armor_rule.redact(text, MARK) for text in texts)
    assert taken > len(texts) // 2  # it reads armors, not only what no reading takes
    differ = [
        (text, got)
        for text, got in zip(texts, _alone(vector, texts, tmp_path), strict=True)
        if got != armor_rule.redact(text, MARK)
    ]
    assert not differ, differ[:3]


def test_the_whole_block_takes_every_secret_the_definition_takes(
    vector: str, tmp_path: Path
) -> None:
    # A server must redact at least what the definition does: beside every other rule, the
    # armor's spans are in the union, so no secret the oracle takes ships.
    rng, escaped = random.Random(f"armor:{sd.SEED}"), random.Random(f"armor-escaped:{sd.SEED}")
    texts = [sd._armor_text(rng) for _ in range(sd.LINES // 10)] + EDGES
    texts += [sd._armor_escaped_text(escaped) for _ in range(sd.LINES // 10)]
    texts = [text for text in texts if SECRET not in armor_rule.redact(text, MARK)]
    left = [
        (text, got)
        for readings in _whole(vector, texts, tmp_path)
        for text, got in zip(texts, readings, strict=True)
        if sd.leaks(got)
    ]
    assert not left, left[:3]


def test_a_credential_named_value_holding_an_armor_keeps_its_name(
    vector: str, tmp_path: Path
) -> None:
    # Where the armor is a credential's value, the span starts where the value does and is written
    # as the credential's marker, the name kept; inside a JSON string the line stays JSON.
    line = json.dumps(
        {"env": 'PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\n' + KEY + '-----END PRIVATE KEY-----"'}
    )
    for (got,) in _whole(vector, [line], tmp_path):
        assert json.loads(got) == {"env": "PRIVATE_KEY='<a value the box redacted>'"}, got


def test_more_armor_lines_than_the_most_ship_the_failure_marker(
    vector: str, tmp_path: Path
) -> None:
    # Each BEGIN and END line is recorded before it is read: past `scrub_most` of either the pass
    # has failed, so the work a message can cost is bounded, and it fails closed.
    program = sd.scrub_sources()[0].replace("scrub_most = 1024\n", "scrub_most = 2\n")
    assert program != sd.scrub_sources()[0]
    many = "-----BEGIN PRIVATE KEY----- " * 3 + LINE
    few = "-----BEGIN PRIVATE KEY-----\n" + LINE
    got = sd.box_readings(vector, program, [many, few], tmp_path)
    assert got == [scrub_block.FAILED, MARK]


def test_the_armor_reading_is_its_own_rule_in_the_differential() -> None:
    # `rules_alone` reads every rule of the block on its own, the armor's included.
    assert "armor" in scrub_block.RULES
    assert scrub_block.alone("armor").count("-----BEGIN ") == 1


def test_the_patterns_have_no_lookaround_and_no_backreference() -> None:
    # RE2's syntax and VRL's: the definition allows for neither, and RE2 has neither.
    for pattern in (
        armor_rule.BEGIN,
        armor_rule.END,
        armor_rule.HEADERS,
        armor_rule.BODY_AFTER,
        armor_rule.BACK,
        armor_rule.ESCAPED_BREAKS,
        armor_rule.OPEN_MAY_READ_ON,
        armor_rule.BREAKS_MAY_READ_ON,
    ):
        assert (
            "(?=" not in pattern
            and "(?!" not in pattern
            and "(?<" not in pattern.replace("(?P<", "")
        ), pattern
        assert not any(f"\\{n}" in pattern for n in range(1, 10)), pattern
