"""No line this repository renders carries a credential-named assignment (basecradle-router#491).

The NOC's log-store canary pages on a credential-named ``KEY=VALUE`` whatever the value is, and the
builders' wake translator quoted a refused command's text, ``export GH_TOKEN="$(gh-app-token …)"``,
into a tool line's ``error=``: no credential, and a page all the same. The redaction is
:func:`basecradle_router.logfmt.redact_credentials`, applied to every value the renderer writes,
to every bounded text and to every quoted line. These tests hold its definition of a credential's
name to the canary's own pattern (``conftest.NOC_CREDENTIAL_ASSIGNMENT``) and use that pattern as
the oracle every redacted line is checked against.
"""

from __future__ import annotations

import itertools
import json
import random
import re
import time
from collections.abc import Callable

import pytest

from basecradle_router import logfmt
from basecradle_router.claude_stream import Translator, quoted
from basecradle_router.logfmt import (
    CANARY_VALUE_FLOOR,
    CANARY_VALUE_STOPS,
    CREDENTIAL_NAME,
    CREDENTIAL_TAIL,
    CREDENTIAL_WORDS,
    REDACTED_VALUE,
    bounded,
    log_fields,
    redact_credentials,
)
from conftest import NOC_CREDENTIAL_ASSIGNMENT

#: A fabricated GitHub App installation token: `ghs_` and 36 characters, the shape every bot mints.
FAKE_TOKEN = "ghs_FABRICATEDnovaDigitalToken0000000000"

#: The row the canary matched (basecradle/basecradle#875), as the issue quotes it: the refused
#: command's text, cut where the issue cuts it. Claude Code wrote the quote as `"`; the renderer
#: turned it into the `'` the row shows.
INCIDENT_TEXT = (
    '<tool_use_error>Blocked: sleep 45 followed by: cd … export GH_TOKEN="$(gh-app-token …'
)
INCIDENT_LINE = (
    'WARNING tool name=Bash error="<tool_use_error>Blocked: sleep 45 followed by: cd … export'
    " GH_TOKEN='<a redacted value>'\""
)

#: The whole command a builder's mint line is, as the skill gives it.
MINT = (
    'GH_TOKEN="$(~/Documents/claude-workspace/shared/fleet-identity/gh-app-token'
    ' basecradle-nova-ai)" || exit 1; [ -n "$GH_TOKEN" ] || exit 1; export GH_TOKEN'
)


def silent(canary: re.Pattern[str], *lines: str) -> bool:
    return not any(canary.search(line) for line in lines)


# --- one definition: the canary's -------------------------------------------------------------


def test_the_pieces_spell_the_canarys_rule_byte_for_byte() -> None:
    words, tail, stops = "|".join(CREDENTIAL_WORDS), CREDENTIAL_TAIL, CANARY_VALUE_STOPS
    blanks = logfmt.CANARY_BLANKS
    spelled = f"[A-Z0-9_]*({words})({tail})?={blanks}[^{stops}]{{{CANARY_VALUE_FLOOR},}}"
    assert spelled == NOC_CREDENTIAL_ASSIGNMENT


def _canary_name_ends(text: str) -> set[int]:
    """Every `=` the canary's own name pattern ends at (overlapping starts included)."""
    name = re.compile(NOC_CREDENTIAL_ASSIGNMENT.split("=")[0] + "=")
    return {m.end() for start in range(len(text)) if (m := name.match(text, start))}


def _linear_name_ends(text: str) -> set[int]:
    return {m.end() for m in re.finditer(CREDENTIAL_NAME, text)}


@pytest.mark.parametrize(
    "text",
    [
        "GH_TOKEN=",
        "export GH_TOKEN=x",
        "NOC_FLEET_GH_TOKEN=x",
        "AKEY=x KEY=x TOKEN=x _TOKEN=x _9TOKEN=x 9ATOKEN=x xGH_TOKEN=x",
        "KEYKEY=x PASSPHRASE=x A_PASSPHRASE=x APASSWORD=x A_SECRET_KEY=x",
        "gh_token=x Gh_TOKEN=x GH_TOKEN_FILE=x GH_TOKENS=x A_KEY==x",
        "A_TOKEN=B_TOKEN=C_TOKEN=x",
        # The one tail (#504): after a word, and nowhere else.
        "SECRET_KEY_BASE=x KEY_BASE=x _TOKEN_BASE=x TOKEN_BASE_BASE=x KEY_BASEX=x _BASE=x",
        "API_KEY_ID=x MAX_TOKENS=x GIT_CONFIG_KEY_0=x A_SECRET_FALLBACK=x x.KEY=x $TOKEN=x",
    ],
)
def test_the_linear_spelling_names_exactly_the_canarys_credentials(text: str) -> None:
    assert _linear_name_ends(text) == _canary_name_ends(text)


def test_the_linear_spelling_agrees_with_the_canary_on_random_text() -> None:
    rng = random.Random(491)
    alphabet = ["A", "B", "K", "E", "Y", "T", "O", "N", "S", "_", "9", "a", "=", " ", "_BASE"]
    alphabet += list(CREDENTIAL_WORDS)
    for _ in range(4000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 14)))
        assert _linear_name_ends(text) == _canary_name_ends(text), text


def test_a_bare_word_and_the_base_tail_name_a_credential_because_the_canarys_do(canary) -> None:
    # @origin widened the canary on 2026-11-17 (basecradle-noc#1547): the word alone is a name,
    # and `_BASE` is the one tail after it (`SECRET_KEY_BASE`, the Rails master secret). One
    # definition: what the canary pages on is redacted, and nothing else is.
    for text in ("PASSWORD=hunter2hunter2", "TOKEN=abcdefghij", "$KEY=abcdefghij", "_TOKEN=x"):
        name = text[: text.index("=") + 1]
        assert redact_credentials(text) == name + REDACTED_VALUE
    for text in ("SECRET_KEY_BASE=fabricatedRailsSecret0001", "env -i KEY_BASE=FABRICATEDCANARY0"):
        assert canary.search(text)
        assert silent(canary, redact_credentials(text)), text
        assert redact_credentials(text).endswith("_BASE=" + REDACTED_VALUE)


@pytest.mark.parametrize(
    "text",
    [
        "gh_token=abcdefghij",
        "GH_TOKEN_FILE=/run/fabricated",
        "API_KEY_ID=abcdefghij",
        "MAX_TOKENS=1000000000",
        "GIT_CONFIG_KEY_0=credential.helper",
        "A_SECRET_FALLBACK=abcdefghij",
        "KEY_BASEX=abcdefghij",
    ],
)
def test_a_name_the_canary_does_not_read_is_kept(text: str, canary) -> None:
    # A lowercase name, and every tail but `_BASE`: none is a credential's name to the canary.
    assert not canary.search(text)
    assert redact_credentials(text) == text


#: The longest one reading of a long text may take. Linear, each takes milliseconds to a third of a
#: second; quadratic, tens of seconds. A bound per reading, never per test, so a case added to a
#: test never wears down the margin of the cases already in it, and any one reading slower by more
#: than 1.2 s fails, where the old 5.0 s sum let 1.5 s spread across them pass.
_LINEAR_SECONDS = 1.5


def _linear(read: Callable[[str], object], text: str) -> None:
    started = time.monotonic()
    read(text)
    elapsed = time.monotonic() - started
    assert elapsed < _LINEAR_SECONDS, (
        f"{read.__name__}: {elapsed:.2f}s reading {len(text):,} characters,"
        f" {text[:24]!r} … {text[-24:]!r}"
    )


def test_a_long_run_of_capitals_is_read_in_linear_time() -> None:
    # The canary's own pattern took jq 30 s on 50,000 capitals; a stalled translator hangs a wake.
    # Linear, this is milliseconds; quadratic, tens of seconds: the bound is far from both.
    _linear(redact_credentials, "A" * 50_000 + "=x")
    _linear(redact_credentials, "KEY" * 17_000 + "=x")
    _linear(redact_credentials, "_" * 50_000 + "TOKEN=x")
    _linear(redact_credentials, "KEY_BASE" * 10_000 + "_X=x")
    _linear(redact_credentials, "A_TOKEN" * 10_000 + "_BASEX=x")


def test_nesting_no_interpreter_stack_could_hold_is_read_whole() -> None:
    assert redact_credentials("A_TOKEN=" + "$(" * 100_000) == "A_TOKEN=" + REDACTED_VALUE


# --- the value, whatever it is and however it is quoted ---------------------------------------


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        (f"GH_TOKEN={FAKE_TOKEN} gh api", "GH_TOKEN='<a redacted value>' gh api"),
        ("A_TOKEN=short tail", "A_TOKEN='<a redacted value>' tail"),
        ('A_TOKEN="a b c" tail', "A_TOKEN='<a redacted value>' tail"),
        ("A_TOKEN='a b c' tail", "A_TOKEN='<a redacted value>' tail"),
        ('A_TOKEN="a \\" b" tail', "A_TOKEN='<a redacted value>' tail"),
        ("A_TOKEN=$'a\\'b c' tail", "A_TOKEN='<a redacted value>' tail"),
        ("A_TOKEN=$(gh-app-token nova) tail", "A_TOKEN='<a redacted value>' tail"),
        ('A_TOKEN="$(gh-app-token "a b" $(x y))" tail', "A_TOKEN='<a redacted value>' tail"),
        ("A_TOKEN=`gh-app-token nova` tail", "A_TOKEN='<a redacted value>' tail"),
        ("A_TOKEN=${SECRET:-a b} tail", "A_TOKEN='<a redacted value>' tail"),
        ("A_TOKEN=a\\ b tail", "A_TOKEN='<a redacted value>' tail"),
        ("A_KEY=(sk1 sk2secretsecret) x", "A_KEY='<a redacted value>' x"),
        ("A_TOKEN=a\x1cb\x85c\xa0d tail", "A_TOKEN='<a redacted value>' tail"),
        ("A_TOKEN=\tsecretsecret", "A_TOKEN='<a redacted value>'"),
        ('A_TOKEN="never closed and the rest', "A_TOKEN='<a redacted value>'"),
        # A quote still open at a record break ends there: prose, far more often than a value.
        (
            "GH_TOKEN=don't do that.\n\nThe rest of the reply.",
            "GH_TOKEN='<a redacted value>'\n\nThe rest of the reply.",
        ),
        (
            "Set `GH_TOKEN=xyz` first.\n\nThen `gh pr create`.",
            "Set `GH_TOKEN='<a redacted value>'\n\nThen `gh pr create`.",
        ),
        ('A_TOKEN="spans\na line" tail', "A_TOKEN='<a redacted value>'\na line\" tail"),
        (
            "x=1 A_KEY=1 y=2 B_SECRET=2",
            "x=1 A_KEY='<a redacted value>' y=2 B_SECRET='<a redacted value>'",
        ),
        (
            MINT,
            "GH_TOKEN='<a redacted value>' || exit 1; [ -n \"$GH_TOKEN\" ] || exit 1;"
            " export GH_TOKEN",
        ),
    ],
)
def test_the_name_stays_and_the_value_goes_whole(text: str, redacted: str, canary) -> None:
    assert redact_credentials(text) == redacted
    assert silent(canary, redact_credentials(text))


@pytest.mark.parametrize("text", ["GH_TOKEN=", "GH_TOKEN=  ", "GH_TOKEN= \n ", "no=credential"])
def test_an_empty_value_has_nothing_to_hide_and_is_left_alone(text: str) -> None:
    # Nothing but blanks and record breaks to the text's end: a gap before no value (#561).
    assert redact_credentials(text) == text


def test_the_marker_is_no_value_to_the_canary_whatever_follows_it(canary) -> None:
    # `<redacted>` would not do: ten characters the canary reads as a value.
    assert canary.search("GH_TOKEN=<redacted>")
    for after in ("", "x" * 20, "\tx" * 10, ",", "}", '"'):
        assert silent(canary, "GH_TOKEN=" + REDACTED_VALUE + after)


def test_a_record_break_is_defined_once() -> None:
    from basecradle_router import claude_stream

    assert claude_stream.RECORD_BREAKS is logfmt.RECORD_BREAKS


@pytest.mark.parametrize("brk", list(logfmt._BREAK_CHARS))
def test_the_canarys_run_ends_at_every_record_break(brk: str) -> None:
    # No record holds a run across a break, so the value read as the canary's run stops there. (A
    # break right after the `=` is a gap before the value, which goes with it: #561.)
    assert redact_credentials(f"A_TOKEN=x\t{brk}next") == f"A_TOKEN='<a redacted value>'{brk}next"


# --- a bearer value goes with its token (#497) ------------------------------------------------

#: A fabricated JWT: the token a bearer header carries, which no shape rule on the box matches.
FAKE_JWT = "eyJhbGciOiJIUzI1NiJ9.e30.fabricatedSig"


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        # The issue's reproductions: the scheme word alone, glued, and doubled.
        (f"AUTH_TOKEN=Bearer {FAKE_JWT} next=1", "AUTH_TOKEN='<a redacted value>' next=1"),
        (f"X_API_KEY=KBearer {FAKE_JWT} next=1", "X_API_KEY='<a redacted value>' next=1"),
        (f"A_TOKEN=Bearer Bearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        # Any case alone, any run of the two forms in any order, and a tab between them.
        (f"A_TOKEN=bearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=BEARER\t{FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=bearer\tBEARER {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=Bearer KBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=x.Bearer Bearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        # The token is a shell word like any value: quoted, it goes whole, after a tab too, where
        # the canary's run stops at the quote.
        ('A_TOKEN=Bearer "a b" next=1', "A_TOKEN='<a redacted value>' next=1"),
        ('A_TOKEN=Bearer\t"a b" next=1', "A_TOKEN='<a redacted value>' next=1"),
        ("A_TOKEN=Bearer\t'a b' next=1", "A_TOKEN='<a redacted value>' next=1"),
        # Glued to anything before it (#510, the fleet's one definition): any word ending in the
        # six letters as written is a scheme word, the issue's three reproductions included, and
        # an escaped blank is its word's. A scheme word inside a quoted piece is not its word's end.
        (f"A_TOKEN=abc-bearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=Bearer x\"q\"bearer '{FAKE_JWT}' next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"X_API_KEY=(a)Bearer {FAKE_JWT} next=1", "X_API_KEY='<a redacted value>' next=1"),
        (f"A_TOKEN=$(x)Bearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=\\Bearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        ("A_TOKEN=a\\ Bearer next=1", "A_TOKEN='<a redacted value>'"),
        ("A_TOKEN='a Bearer' next=1", "A_TOKEN='<a redacted value>' next=1"),
        ("A_TOKEN=Bear'er' next=1", "A_TOKEN='<a redacted value>' next=1"),
        # A scheme word with no word after it on its line is the value.
        ("A_TOKEN=Bearer", "A_TOKEN='<a redacted value>'"),
        ("A_TOKEN=Bearer ", "A_TOKEN='<a redacted value>' "),
        # A token across a gap, a line break in it included, is the scheme word's (#561).
        ("A_TOKEN=Bearer \nnext=1", "A_TOKEN='<a redacted value>'"),
        # A marker after a scheme word is the token, already redacted: one marker stands.
        ("A_TOKEN=Bearer '<a redacted value>' next=1", "A_TOKEN='<a redacted value>' next=1"),
    ],
)
def test_a_bearer_scheme_word_goes_with_its_token(text: str, redacted: str, canary) -> None:
    assert redact_credentials(text) == redacted
    assert redact_credentials(redacted) == redacted
    assert silent(canary, redacted)


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        # The issue's reproductions (#502): the canary's run crosses a tab, so a scheme word after
        # one is inside the value, and the token after it goes with it.
        (f"A_TOKEN=x\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN='q'\tKBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        # Any case, any run of tabs, several lead words, and after a token.
        (f"A_TOKEN=x\tbearer\t\tBEARER {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=a\tb\tc\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=Bearer x\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        # Every lead piece: an escape, a single-quoted and a backquoted piece, a tab inside one.
        (f"A_TOKEN=a\\'b\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=`a\tb`\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN='a\tb'\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        # A word after a lead word is read whole, a quoted one too, a double-quoted one included.
        ("A_TOKEN=a\t'b c' next=1", "A_TOKEN='<a redacted value>' next=1"),
        ('A_TOKEN=x\t"a b" next=1', "A_TOKEN='<a redacted value>' next=1"),
        ('A_TOKEN=\t"fabricated secret value" next=1', "A_TOKEN='<a redacted value>' next=1"),
        ('KEY=\t"', "KEY='<a redacted value>'"),
        (f'A_TOKEN=x\tBearer "{FAKE_JWT} y" next=1', "A_TOKEN='<a redacted value>' next=1"),
        # The shape #497 backed out: a quoted value holding a tab and a scheme word is one word,
        # and nothing after it goes.
        ("A_TOKEN='a\tBearer b' next=1 c=2", "A_TOKEN='<a redacted value>' next=1 c=2"),
        # A backslash before a tab is its word's last character: the canary's run crosses the tab,
        # so the scheme word after it is the value's (the review of #502). An escaped space is still
        # its word's, and the run stops at it.
        (f"A_TOKEN=a\\\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=\\\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        # Whatever stands before the tab, a value never ends between a scheme word and its token
        # (the third review of #502): a parenthesis, a substitution, ANSI-C quoting, a nested one.
        (f"A_TOKEN=(a)\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=f(x)\tKBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=$(cat\tf)\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=$'a\\'b'\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        (f"A_TOKEN=a$(b$(c)\td)\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        # Where the definition ends: the canary's run stops inside a quoted value holding a blank,
        # so the value ends with that word and the scheme word after the tab is none. It stays in
        # sight, before its token, for the box's own bearer rule.
        (f"A_TOKEN='a b'\tBearer {FAKE_JWT}", f"A_TOKEN='<a redacted value>'\tBearer {FAKE_JWT}"),
    ],
)
def test_a_scheme_word_a_tab_glues_to_a_value_goes_with_its_token(
    text: str, redacted: str, canary
) -> None:
    assert redact_credentials(text) == redacted
    assert redact_credentials(redacted) == redacted
    assert silent(canary, redacted)


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        ("A_TOKEN=x\t,next=1", "A_TOKEN='<a redacted value>',next=1"),
        ("A_TOKEN=x\t\rnext=1", "A_TOKEN='<a redacted value>'\rnext=1"),
        ("A_TOKEN=x\t\u2028next=1", "A_TOKEN='<a redacted value>'\u2028next=1"),
    ],
)
def test_a_word_after_the_tabs_outside_the_canarys_run_is_not_the_values(
    text: str, redacted: str, canary
) -> None:
    # The canary's run ends at a `,`, a `}` or a record break, so a word starting there is not one
    # it reaches across the tab, and a value never runs into the next record. Read again, the
    # marker stands where the run would end after it, so it is the whole value and stays.
    assert redact_credentials(text) == redacted
    assert redact_credentials(redacted) == redacted
    assert silent(canary, redacted)


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        # Past the gap after a name's `=`, an inner name's `=` or a scheme word, a value opens at
        # anything, a `,` or a `}` included, as harness 0.225.0 reads it (#578).
        ("A_TOKEN=Bearer ,next=1 b=2", "A_TOKEN='<a redacted value>' b=2"),
        ("PASSWORD=bearer\t}K9fabricated b=1", "PASSWORD='<a redacted value>' b=1"),
        ("A_TOKEN=x,B_TOKEN=\t,next=1", "A_TOKEN='<a redacted value>'"),
        ("DB_PASSWORD=\t}K9fabricated next=1", "DB_PASSWORD='<a redacted value>' next=1"),
        ("A_TOKEN= =,K9fabricated\n next", "A_TOKEN='<a redacted value>'\n next"),
        # Read beside `main`'s readings, never in their place: widened in place, the value past the
        # gap took a later name inside its quote as text, and that name's value shipped.
        ("A_TOKEN= ,'B_TOKEN=' K9fabricated next=1", "A_TOKEN='<a redacted value>'"),
    ],
)
def test_a_value_past_a_gap_opens_at_anything(text: str, redacted: str, canary) -> None:
    assert redact_credentials(text) == redacted
    assert redact_credentials(redacted) == redacted
    assert silent(canary, redacted)


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        # The capital's shape (#504's task 6, from basecradle-harness#928): the first value's shell
        # word runs past the second name's `=`, and the redactor's next search starts past it.
        (
            "AUTH_TOKEN=x,DB_PASSWORD=\thunter2hunter2 next=1",
            "AUTH_TOKEN='<a redacted value>' next=1",
        ),
        ("A_TOKEN='a b'B_TOKEN=\tsecretsecret next=1", "A_TOKEN='<a redacted value>' next=1"),
        ("A_TOKEN=x}B_TOKEN=\tsecretsecret next=1", "A_TOKEN='<a redacted value>' next=1"),
        # The inner name's value is read as any value is: a scheme word takes its token, and so does
        # one in a token, or behind a nested name, or a lead word.
        (
            f"AUTH_TOKEN=x,DB_PASSWORD=Bearer {FAKE_JWT} next=1",
            "AUTH_TOKEN='<a redacted value>' next=1",
        ),
        (
            f"A_TOKEN=x'q'A=x'q'B_TOKEN=Bearer {FAKE_JWT} next=1",
            "A_TOKEN='<a redacted value>' next=1",
        ),
        (
            f"A_TOKEN=Bearer ;B_KEY=:KBearer :\tBearer {FAKE_JWT} x",
            "A_TOKEN='<a redacted value>' x",
        ),
        (f"A_TOKEN='q'B_TOKEN=x\tBearer {FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        # An inner name's value past its gap goes with it (#561); a gap alone to the end is none.
        ("A_TOKEN=x,B_TOKEN= next=1", "A_TOKEN='<a redacted value>'"),
        ("A_TOKEN=x,B_TOKEN=\t next=1", "A_TOKEN='<a redacted value>'"),
        ("A_TOKEN=x,B_TOKEN=\n  ", "A_TOKEN='<a redacted value>'\n  "),
        # A name inside a quote is the quote's text, not an assignment: nothing past the quote goes.
        ("A_TOKEN='B_TOKEN=x' next=1 other=2", "A_TOKEN='<a redacted value>' next=1 other=2"),
        ('A_TOKEN="B_TOKEN=x" next=1', "A_TOKEN='<a redacted value>' next=1"),
        ("A_TOKEN=$(B_TOKEN=x) next=1", "A_TOKEN='<a redacted value>' next=1"),
    ],
)
def test_a_credential_name_inside_a_value_takes_its_own_value_with_it(
    text: str, redacted: str, canary
) -> None:
    assert redact_credentials(text) == redacted
    assert redact_credentials(redacted) == redacted
    assert silent(canary, redacted)
    assert "hunter2" not in log_fields(detail=text) and FAKE_JWT not in bounded(text)


@pytest.mark.parametrize(
    "text",
    [
        "A_TOKEN='<a redacted value>',next=1",
        "A_TOKEN='<a redacted value>'\rnext=1",
        "A_TOKEN='<a redacted value>'\"x\" next=1",
        "A_TOKEN='<a redacted value>'\tBearer x",
    ],
)
def test_a_marker_where_the_run_would_end_is_the_whole_value(text: str) -> None:
    # The box keeps a marker the same way (`credential_rule.MARKER_END`), so a value redacted where
    # it is bounded and again where it is rendered stays one marker (the review of #502).
    assert redact_credentials(text) == text


def test_the_renderer_ships_no_token_after_a_marker() -> None:
    # The issue's line: the token was rendered after the marker, and left the box.
    line = log_fields(stage="wake", detail=f"curl -H AUTH_TOKEN=Bearer {FAKE_JWT}")
    assert line == "stage=wake detail=\"curl -H AUTH_TOKEN='<a redacted value>'\""


def test_no_run_of_scheme_words_lets_a_token_through(canary) -> None:
    rng = random.Random(497)
    words = ["Bearer", "bearer", "BEARER", "KBearer", "x.Bearer", "a=Bearer"]
    # A run of lead words before a scheme word, which a tab glues to it (#502).
    leads = ["", "x\t", "\t", "'q'\t", "`a`\t", "a\\'b\t", "a\tb\t", "(a)\t", "$(b\tc)\t"]
    for _ in range(3000):
        blanks = [" ", "\t", "  "]
        run = "".join(
            rng.choice(leads) + rng.choice(words) + rng.choice(blanks)
            for _ in range(rng.randint(1, 5))
        )
        head, tail = rng.choice(["", "x ", "curl -H "]), rng.choice(["", " next=1"])
        token = rng.choice([FAKE_JWT, f'"{FAKE_JWT} x"', f"'{FAKE_JWT} x'", f"x,{FAKE_JWT}"])
        text = f"{head}A_TOKEN={run}{token}{tail}"
        once = redact_credentials(text)
        assert FAKE_JWT not in once, repr(text)
        assert redact_credentials(once) == once, repr(text)
        assert FAKE_JWT not in bounded(text) and FAKE_JWT not in log_fields(detail=text), repr(text)
        assert silent(canary, once, *quoted(text))


def test_a_long_run_of_scheme_words_is_read_in_linear_time() -> None:
    _linear(redact_credentials, "A_TOKEN=" + "Bearer " * 50_000 + "x")
    _linear(redact_credentials, "A_TOKEN=" + "Bearer\t" * 50_000)
    _linear(redact_credentials, "A_TOKEN=" + "xbearer" * 50_000)
    _linear(redact_credentials, "A_TOKEN=" + "xBearer" * 50_000 + " x")
    # Lead words before a scheme word a tab glues to a value (#502), and tabs alone.
    for lead in ("x\t", "'q'\t", "`a`\t", "a\\'\t", "x\tBearer ", "\t", "${x\t", "$'a\\'\t"):
        _linear(redact_credentials, "A_TOKEN=" + lead * 40_000 + " x")
        _linear(redact_credentials, ("A_TOKEN=" + lead) * 20_000)
    # Credential names inside a value (#504's review), each read once however densely they come.
    for inner in ("x,A_TOKEN=", "x'q'A_TOKEN=", "x,A_TOKEN=\t", "x,A_TOKEN=Bearer "):
        _linear(redact_credentials, "A_TOKEN=" + inner * 30_000 + "x")
    _linear(bounded, "A_TOKEN=" + "Bearer " * 50_000 + "x")
    _linear(bounded, "A_TOKEN=" + "x\t" * 50_000 + "x")
    # A first reading the gap reading may read farther, before a quote left open (#561): the check
    # is read no farther than it must, so the reply stays linear.
    for piece in ('A_TOKEN=Bearer\n"', "A_TOKEN=Bearer\n`", "A_TOKEN=aB_TOKEN= x", "A_TOKEN=\t\n'"):
        _linear(redact_credentials, piece * 20_000)


def test_redacting_twice_is_redacting_once() -> None:
    once = redact_credentials(MINT)
    assert redact_credentials(once) == once
    assert redact_credentials(bounded(MINT)) == bounded(MINT)


def test_hostile_text_never_leaves_a_line_the_canary_reads(canary) -> None:
    rng = random.Random(875)
    pieces = [
        "GH_TOKEN=", "A_KEY=", "X_SECRET=", "P_PASSWORD=", "PASSPHRASE=", FAKE_TOKEN, "abcdefghij",
        '"', "'", "$(", ")", "`", "${", "}", "\\", " ", "\t", "\n", "\r", ",", "=", "$'",
        REDACTED_VALUE, "<redacted>", "\x00", "…",
    ]  # fmt: skip
    for _ in range(3000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 12)))
        assert silent(canary, log_fields(error=text), bounded(text), *quoted(text)), repr(text)


# --- every place a line carries foreign text --------------------------------------------------


def translate(events: list[dict]) -> list[str]:
    ticks = itertools.count()
    out: list[str] = []
    translator = Translator(write=out.append, clock=lambda: next(ticks) * 0.25)
    for event in events:
        translator.feed(json.dumps(event))
    translator.finish()
    return out


def tool_run(content: object, *, name: str = "Bash") -> list[dict]:
    use = {"type": "tool_use", "id": "toolu_01FabNova491Tool01", "name": name, "input": {}}
    result = {
        "type": "tool_result",
        "tool_use_id": "toolu_01FabNova491Tool01",
        "is_error": True,
        "content": content,
    }
    return [
        {"type": "assistant", "message": {"id": "msg_01FabNova491", "content": [use]}},
        {"type": "user", "message": {"content": [result]}},
    ]


def test_the_incidents_row_is_written_with_its_value_redacted(canary) -> None:
    out = translate(tool_run(INCIDENT_TEXT))
    assert INCIDENT_LINE in out
    assert silent(canary, *out)


def test_the_incidents_row_as_rendered_reads_the_same(canary) -> None:
    # The row as the canary read it, its quote already an apostrophe, redacts to the same line.
    out = translate(tool_run(INCIDENT_TEXT.replace('"', "'")))
    assert INCIDENT_LINE in out
    assert silent(canary, *out)


def test_a_refused_mint_line_keeps_its_command_and_loses_its_value(canary) -> None:
    text = f"<tool_use_error>Blocked: sleep 45 followed by: cd /home/basecradle-nova-ai && {MINT}"
    (line,) = [line for line in translate(tool_run(text)) if line.startswith("WARNING tool")]
    assert line == (
        'WARNING tool name=Bash error="<tool_use_error>Blocked: sleep 45 followed by: cd'
        " /home/basecradle-nova-ai && GH_TOKEN='<a redacted value>' || exit 1; [ -n '$GH_TOKEN' ]"
        ' || exit 1; export GH_TOKEN"'
    )
    assert silent(canary, line)


def test_a_real_token_in_a_tool_error_never_reaches_the_line(canary) -> None:
    for content in (
        f"Exit code 1 GH_TOKEN={FAKE_TOKEN} gh api",
        [{"type": "text", "text": f"env: NOC_FLEET_GH_TOKEN='{FAKE_TOKEN}'"}],
    ):
        out = translate(tool_run(content))
        assert not any(FAKE_TOKEN in line for line in out)
        assert any("GH_TOKEN='<a redacted value>'" in line for line in out)
        assert silent(canary, *out)


def test_a_failed_calls_detail_is_redacted(canary) -> None:
    failure = {
        "type": "assistant",
        "message": {
            "model": "<synthetic>",
            "content": [{"type": "text", "text": f"API Error: X_API_KEY={FAKE_TOKEN} rejected"}],
        },
        "is_api_error_message": True,
        "api_error_status": 401,
    }
    for event in (failure, {**failure, "parent_tool_use_id": "toolu_01FabNova491Tool01"}):
        out = translate([event])
        (line,) = [line for line in out if "outcome=failed" in line]
        assert "detail=\"API Error: X_API_KEY='<a redacted value>' rejected\"" in line
        assert silent(canary, *out)


def test_the_reply_its_errors_and_plain_stdout_are_redacted(canary) -> None:
    result = {
        "type": "result",
        "subtype": "success",
        "result": f"Done. I ran:\n\n    {MINT}\n\nand PASSWORD_FILE=ok.",
        "errors": [f"A_SECRET={FAKE_TOKEN}"],
        "terminal_reason": "B_TOKEN=abcdefghijkl",
    }
    out = translate([result])
    stdout: list[str] = []
    Translator(write=stdout.append, clock=lambda: 0.0).feed(f"plain C_KEY={FAKE_TOKEN} line")
    assert (
        "> " + "    GH_TOKEN='<a redacted value>' || exit 1; [ -n \"$GH_TOKEN\" ] || exit 1;"
        " export GH_TOKEN" in out
    )
    assert "> A_SECRET='<a redacted value>'" in out
    assert "> and PASSWORD_FILE=ok." in out  # FILE names no credential
    assert stdout == ["> plain C_KEY='<a redacted value>' line"]
    assert not any(FAKE_TOKEN in line for line in out + stdout)
    assert silent(canary, *out, *stdout)


def test_a_field_that_is_not_free_text_is_redacted_too(canary) -> None:
    # A tool's name is the stream's, not the translator's: every rendered value passes the rule.
    out = translate(tool_run("failed", name=f"mcp__x__D_TOKEN={FAKE_TOKEN}"))
    assert not any(FAKE_TOKEN in line for line in out)
    assert silent(canary, *out)


@pytest.mark.parametrize(
    "tail",
    [
        MINT,
        "A_TOKEN=abc and more words",
        "A_TOKEN= then words",
        f"AUTH_TOKEN=Bearer {FAKE_JWT} and more words",
        f"A_TOKEN=Bearer KBearer {FAKE_JWT} and more words",
    ],
)
def test_a_bound_cuts_an_assignment_whole_or_not_at_all(tail: str, canary) -> None:
    # The renderer redacts again: a cut marker, or a `…` glued to a marker or an `=`, would be
    # read as a value and rebuilt as a whole marker, past the bound and with no `…`.
    for pad in range(150, 260):
        text = "x" * pad + " " + tail
        cut = bounded(text)
        assert len(cut) <= logfmt.BOUND
        assert redact_credentials(cut) == cut, (pad, cut[-40:])
        rendered = log_fields(error=cut)
        assert len(rendered) <= len(cut) + len('error=""')
        assert not cut.endswith("…") or rendered.rstrip('"').endswith("…")
        assert silent(canary, cut)


def test_the_daemons_fields_pass_the_same_rule(canary) -> None:
    # The router daemon renders through the same function: a wake's stderr in `error=` included.
    line = log_fields(stage="wake", outcome="failed", error=f"wake of nova exited 1: {MINT}")
    assert "GH_TOKEN='<a redacted value>'" in line
    assert silent(canary, line)


def test_the_module_states_its_marker_once() -> None:
    assert logfmt.REDACTED_VALUE == "'<a redacted value>'"


# --- the gap before a value (#561) ----------------------------------------------------------------


def test_the_gap_is_unicodes_whitespace_and_its_control_characters_exactly() -> None:
    # One set, spelled by every engine from these ranges: whitespace or a control character, line
    # breaks included, and nothing else (a `"`, a `,` or a letter after the `=` is the value's own).
    import unicodedata

    from basecradle_router.logfmt import VALUE_GAP_RANGES

    ranges = {point for a, b in VALUE_GAP_RANGES for point in range(a, b + 1)}
    expected = {
        point
        for point in range(0x110000)
        if chr(point).isspace() or unicodedata.category(chr(point)) == "Cc"
    }
    assert ranges == expected
    assert all(a <= b for a, b in VALUE_GAP_RANGES)
    assert sorted(VALUE_GAP_RANGES) == list(VALUE_GAP_RANGES)


#: The issue's table (#561), and the capital's rows: what stands between the `=` and the value.
GAPS = ["", " ", "  ", "\t", "\t ", "\xa0", "\x1b", "\x00", "\n", "\r\n", "\n  ", "\r", "\u2028"]
GAP_SECRET = "secretsecret12345"


@pytest.mark.parametrize("gap", GAPS)
def test_a_gap_before_a_value_is_redacted_through_every_writer(gap: str, canary) -> None:
    # Through the writer, never the function alone: the renderer's field, a bounded text, the
    # translator's quoted reply, and a tool's error line. The marker stands directly after the name.
    text = f"A_TOKEN={gap}{GAP_SECRET}"
    lines = [
        log_fields(detail=text),
        log_fields(detail=f"pre {text} post=1"),
        bounded(text),
        *quoted(text),
        *translate(tool_run(text)),
    ]
    assert not any(GAP_SECRET in line for line in lines), lines
    assert silent(canary, *lines)
    assert log_fields(detail=text) == "detail=\"A_TOKEN='<a redacted value>'\""
    assert quoted(text) == ["> A_TOKEN='<a redacted value>'"]
    assert redact_credentials(redact_credentials(text)) == redact_credentials(text)


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        # A word of prose after `NAME= ` is the accepted cost (#561).
        ("export GH_TOKEN=\necho done", "export GH_TOKEN='<a redacted value>' done"),
        # After an inner name's `=` and after a scheme word, the same gap.
        (
            "AUTH_TOKEN=x,DB_PASSWORD=\n  hunter2hunter2 next=1",
            "AUTH_TOKEN='<a redacted value>' next=1",
        ),
        (f"A_TOKEN=Bearer\r\n{FAKE_JWT} next=1", "A_TOKEN='<a redacted value>' next=1"),
        # A marker after a gap is the whole value, and stands directly after the name.
        ("A_TOKEN= '<a redacted value>' next=1", "A_TOKEN='<a redacted value>' next=1"),
        # A quoted value after a gap goes whole.
        ('A_TOKEN=\t "a b c" next=1', "A_TOKEN='<a redacted value>' next=1"),
    ],
)
def test_a_gap_is_read_after_every_separator(text: str, redacted: str, canary) -> None:
    assert redact_credentials(text) == redacted
    assert redact_credentials(redacted) == redacted
    assert silent(canary, redacted)


def test_the_print_site_and_the_box_read_farther_within_one_window() -> None:
    # The first reading leaves a value to the gap reading when that reading reaches farther, read
    # within a window past the first reading's end and its gap (#561): one size, both readers.
    import credential_rule

    assert logfmt.FARTHER_WINDOW == credential_rule.FARTHER_WINDOW


@pytest.mark.parametrize("gap", [" " * 5_000, "\n" * 5_000, "\t " * 3_000])
def test_a_gap_longer_than_the_window_never_hides_the_value_after_it(gap: str, canary) -> None:
    for text in (f"A_TOKEN=aB_TOKEN={gap}secrettoken1", f"A_TOKEN=Bearer{gap}secrettoken1"):
        out = log_fields(detail=text)
        assert "secrettoken1" not in out, out[-80:]
        assert "secrettoken1" not in "".join(quoted(text))


# --- every marker whole (#578) --------------------------------------------------------------------

#: The issue's two shapes (#578): a quote the gap reading opens before a name ran into the marker
#: the first reading wrote for that name, closed on its opening `'`, and the marker's tail shipped
#: behind the gap reading's own (`A_TOKEN='<a redacted value>' redacted value>' next=1`).
CUT_MARKER_SHAPES = [
    "A_TOKEN=\n'q B_TOKEN=fabricatedSecret01 next=1",
    "A_TOKEN= 'q B_TOKEN=fabricatedSecret01 next=1",
]

_MARKER_HEAD, _MARKER_TAIL = REDACTED_VALUE[:6], REDACTED_VALUE[-8:]


def whole(text: str) -> bool:
    """Whether every piece of the marker in ``text`` stands in a whole marker, and no
    :data:`logfmt.OWN` the first reading wrote is left."""
    count = text.count(REDACTED_VALUE)
    return (
        text.count(_MARKER_HEAD) == count
        and text.count(_MARKER_TAIL) == count
        and logfmt.OWN not in text
    )


def _before_578(text: str) -> str:
    """The print site as it read before #578: the first reading wrote the marker itself."""
    return logfmt._redacted(logfmt._redacted(text, gap=False), gap=True)


@pytest.mark.parametrize("text", CUT_MARKER_SHAPES)
def test_a_quote_the_gap_reading_opens_never_cuts_a_marker(text: str, canary) -> None:
    # The quote opened before `B_TOKEN=` runs to the text's end, as a quote left open does, and
    # takes the first reading's marker with it whole: one marker, directly after the first name.
    assert not whole(_before_578(text))
    assert redact_credentials(text) == "A_TOKEN='<a redacted value>'"
    lines = [log_fields(detail=text), bounded(text), *quoted(text), *translate(tool_run(text))]
    assert all(whole(line) for line in lines), lines
    assert not any("fabricatedSecret01" in line for line in lines), lines
    assert silent(canary, *lines)


def test_a_marker_the_first_reading_wrote_is_kept_as_a_marker_is() -> None:
    # The first reading's character is read where it stands as its marker is: the whole value, so
    # nothing after it is read on from it, a word after a tab included (#578).
    for text, redacted in [
        ('A_TOKEN="a b"\tz next=1', "A_TOKEN='<a redacted value>'\tz next=1"),
        ("A_TOKEN= 'q'B_TOKEN=x next=1", "A_TOKEN='<a redacted value>' next=1"),
        ("A_TOKEN= B_TOKEN=x next=1", "A_TOKEN='<a redacted value>' next=1"),
    ]:
        assert redact_credentials(text) == _before_578(text) == redacted, text


def test_a_run_that_carries_a_value_to_the_first_readings_character_takes_it_whole() -> None:
    # A word no lead reading crosses a tab from, so the canary's run carries the value on, to the
    # character where a later name's marker went: the value takes it whole, never ends before it
    # and leaves it in the line (#578's review).
    for text, redacted in [
        (
            "A_TOKEN= x(a'b')\tB_TOKEN=fabricatedSecret01 next=1",
            "A_TOKEN='<a redacted value>' next=1",
        ),
        ("A_TOKEN=\nx(a'b')\tB_TOKEN=abc", "A_TOKEN='<a redacted value>'"),
    ]:
        assert redact_credentials(text) == redacted, text
        assert redact_credentials(redacted) == redacted


def test_a_text_that_holds_the_first_readings_character_is_read_with_the_marker() -> None:
    # As before #578, and the character itself is left as it stands. The gap reading still cuts
    # the first reading's marker, but its span is read back into the text (`logfmt._back`), so
    # the marker is written once and whole; the reading past every gap (#578, harness 0.225.0)
    # reads the quote it opens to the text's end, as the harness does.
    for text in CUT_MARKER_SHAPES:
        held = f"{logfmt.OWN} {text}"
        assert (
            _before_578(held)
            == f"{logfmt.OWN} A_TOKEN='<a redacted value>' redacted value>' next=1"
        )
        assert redact_credentials(held) == f"{logfmt.OWN} A_TOKEN='<a redacted value>'"
    assert (
        redact_credentials(f"A_TOKEN=x {logfmt.OWN}")
        == f"A_TOKEN='<a redacted value>' {logfmt.OWN}"
    )


def test_no_writer_ever_ships_a_cut_marker(canary) -> None:
    # Seeded fuzz over names, gaps, quotes left open and closed, scheme words and record breaks:
    # every marker a writer ships is whole, no line is one the canary reads, and the fuzz holds
    # texts the reading before #578 cut a marker in.
    rng = random.Random(578)
    pieces = [
        "A_TOKEN=", "B_TOKEN=", "DB_PASSWORD=", "x,", " ", "  ", "\t", "\xa0", "\x1b", "\x00",
        "\n", "\r\n", "\u2028", "'q ", "`q ", '"q ', "$(q ", "'q'", "abc", "Bearer ", "Bearer\n",
        "x\t", ",", "}", "=", "next=1", "y" * 9, "x(a'b')", "(a'b')",
        # The issue's shape, weighted: a gap after a name, then a quote left open before a name.
        "A_TOKEN= ", "A_TOKEN=\n", "'q ", "`q ", "B_TOKEN=abc ",
    ]  # fmt: skip
    cut_before = 0
    for _ in range(6000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 16)))
        cut_before += not whole(_before_578(text))
        lines = [redact_credentials(text), log_fields(error=text), bounded(text), *quoted(text)]
        assert all(whole(line) for line in lines), (text, lines)
        assert silent(canary, *lines), (text, lines)
    assert cut_before >= 40, cut_before


# --- a JSON-escaped value (#580) ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        # The issue's three rows: the value goes whole, and the word goes on after its close as a
        # shell word: a `"` there opens a quote, as before #580, so the record after it goes too.
        ('{"m":"API_KEY=\\"a b\\"","n":"keep"}', '{"m":"API_KEY=\'<a redacted value>\''),
        (
            '{"cmd": "export OPENAI_API_KEY=\\"K9abc K9def\\"", "rc": 0, "note": "keep this"}',
            '{"cmd": "export OPENAI_API_KEY=\'<a redacted value>\' this"}',
        ),
        (
            '{"cmd": "export API_KEY=\\"K9abc\\"", "rc": 0}',
            '{"cmd": "export API_KEY=\'<a redacted value>\'',
        ),
        # Escaped twice: the piece's own depth, and a blank after it ends the word.
        (
            '{\\"m\\":\\"API_KEY=\\\\\\"a b\\\\\\" x\\",\\"n\\":1}',
            '{\\"m\\":\\"API_KEY=\'<a redacted value>\' x\\",\\"n\\":1}',
        ),
        (
            '{\\"m\\":\\"API_KEY=\\\\\\"a b\\\\\\"\\",\\"n\\":1}',
            '{\\"m\\":\\"API_KEY=\'<a redacted value>\'',
        ),
        # A close at a word's end; the word goes on past a `,` as a shell word does.
        ('A_TOKEN=\\"a b\\" next=1', "A_TOKEN='<a redacted value>' next=1"),
        ('A_TOKEN=\\"a b\\",x next=1', "A_TOKEN='<a redacted value>' next=1"),
        # A quote escaped deeper than its own is the piece's, and so is a `$` before no `{`.
        ('A_TOKEN=\\"a \\\\\\"b\\\\\\" c\\" next=1', "A_TOKEN='<a redacted value>' next=1"),
        ('A_TOKEN=\\"a $b c\\" next=1', "A_TOKEN='<a redacted value>' next=1"),
        # Nothing opens: no close, a close no word's end follows, a bare quote, a record break.
        ('A_TOKEN=\\"a b next=1', "A_TOKEN='<a redacted value>' b next=1"),
        ('A_TOKEN=\\"a b\\"c d', "A_TOKEN='<a redacted value>' b\\\"c d"),
        ('A_TOKEN=\\"a "b\\" c', "A_TOKEN='<a redacted value>' \"b\\\" c"),
        ('A_TOKEN=\\"a\nb\\" c', "A_TOKEN='<a redacted value>'\nb\\\" c"),
        # Nor where the shell word would open a context inside it, so it is never read shorter
        # than before: a `'`, a backquote, a `(`, a `${`, a quote after an even run.
        ('A_TOKEN=\\"it\'s a\\" next=1', "A_TOKEN='<a redacted value>'"),
        ('A_TOKEN=\\"a `b`\\" next=1', "A_TOKEN='<a redacted value>' `b`\\\" next=1"),
        ('A_TOKEN=\\"a (b)\\" next=1', "A_TOKEN='<a redacted value>' (b)\\\" next=1"),
        ('A_TOKEN=\\"a ${b}\\" next=1', "A_TOKEN='<a redacted value>' ${b}\\\" next=1"),
        ('A_TOKEN=\\"a \\\\"b\\" next=1', "A_TOKEN='<a redacted value>' \\\\\"b\\\" next=1"),
        # Inside a quote or a substitution `\\"` is the shell's escape, as before: a piece there
        # could cross the context's close, and the word would no longer leave it where it did.
        ('A_TOKEN=$(echo \\"a) b\\") next=1', "A_TOKEN='<a redacted value>' b\\\") next=1"),
    ],
)
def test_a_json_escaped_value_goes_whole(text: str, redacted: str, canary) -> None:
    assert redact_credentials(text) == redacted
    assert redact_credentials(redacted) == redacted
    assert silent(canary, redacted)


@pytest.mark.parametrize("depth", [1, 2, 3, 4])
def test_a_value_a_json_writer_escaped_goes_whole_at_every_depth(depth: int) -> None:
    # The value's every word goes, and where a blank follows its close the record still parses at
    # every depth with its other members, as `json.dumps` writes it once and then over again.
    value: object = {"cmd": 'export API_KEY="K9fabricated K9second" && next', "note": "keep"}
    for _ in range(depth):
        value = json.dumps(value)
    out = redact_credentials(str(value))
    assert "K9fabricated" not in out and "K9second" not in out, out
    for _ in range(depth):
        out = json.loads(out)
    assert out == {"cmd": "export API_KEY='<a redacted value>' && next", "note": "keep"}


def test_a_json_escaped_value_is_read_in_linear_time() -> None:
    # Each place is crossed by at most one failed reading per depth.
    for piece in (
        'A_TOKEN=\\"a ',
        '\\"a\\"a',
        '\\\\\\"a \\"',
        '\\\\\\\\\\\\\\"x\\\\\\"',
        '\\"a\\\\',
    ):
        _linear(redact_credentials, piece * 20_000)
    # A run's tail opens nothing, so no reading of one depth crosses the next opener of it: a
    # deeper quote's tail read as a depth-1 opener crossed every quote after it (#580's review).
    _linear(redact_credentials, "A_TOKEN=" + '\\\\\\"a' * 40_000)
    _linear(redact_credentials, "A_TOKEN=" + '\\"a\\\\' * 40_000)
    # A run of backslashes is read in pairs, never counted again at each (#580's review).
    _linear(redact_credentials, "A_TOKEN=x" + "\\" * 200_000)
    _linear(redact_credentials, "A_TOKEN=x" + "\\" * 200_001 + '"a b\\" n')


#: The pieces of a fuzzed text around a JSON-escaped value: escaped quotes at every depth, what the
#: shell word opens on, the closes' ends, and fabricated tokens to count.
_ESCAPED_TEXT_PIECES = [
    "A_TOKEN=", "API_KEY=", "Bearer ", '\\"', '\\\\\\"', "\\" * 7 + '"', '\\\\"', '"', "'", "`",
    "(", ")", "${", "}", "$", ",", ";", "]", " ", "\t", "\n", "\\", "x", "abc", FAKE_TOKEN,
]  # fmt: skip


def test_a_json_escaped_value_is_never_read_shorter_than_before(monkeypatch) -> None:
    # Seeded fuzz, 20,000 texts, half of them an escaped value's shape (a name, an opener at one
    # depth, fuzzed content, the close at a depth, fuzzed text after): no text shows a token the
    # reading before #580 hid, and the piece bites (a text it hides more of).
    rng = random.Random(580)

    def fuzz(count: int) -> str:
        return "".join(rng.choice(_ESCAPED_TEXT_PIECES) for _ in range(count))

    def quote() -> str:
        return "\\" * rng.choice([1, 3, 7]) + '"'

    texts = [fuzz(rng.randint(1, 20)) for _ in range(10_000)] + [
        f"{fuzz(rng.randint(0, 3))}API_KEY={quote()}{fuzz(rng.randint(0, 6))} {FAKE_TOKEN}"
        f"{fuzz(rng.randint(0, 3))}{quote()}{fuzz(rng.randint(0, 6))}"
        for _ in range(10_000)
    ]
    now = [redact_credentials(t) for t in texts]
    monkeypatch.setattr(logfmt, "_escaped_quote_end", lambda text, at: None)
    before = [redact_credentials(t) for t in texts]
    assert [
        t
        for t, a, b in zip(texts, now, before, strict=True)
        if a.count(FAKE_TOKEN) > b.count(FAKE_TOKEN)
    ] == []
    assert (
        sum(a.count(FAKE_TOKEN) < b.count(FAKE_TOKEN) for a, b in zip(now, before, strict=True))
        >= 500
    )


# --- a name a lengthened value reads as text (#578, from basecradle-harness#1058) -----------------

#: The harness's two texts (basecradle-harness#1058) and the same shape in a line and in a record:
#: a JSON-escaped piece lengthens the value, the word goes on after the piece's close and opens a
#: quote over a later name, and in the pass with the piece that name is text, never searched. The
#: pass without the piece ends the value inside the piece, reads the name, and hides its value.
_OVER_A_LATER_NAME = [
    "A_TOKEN=\\\"a b\\\",'B_TOKEN=' K9leakedsecret",
    'A_TOKEN=\\"a b\\"\\\\"B_TOKEN=" K9leakedsecret',
    "x A_TOKEN=\\\"a b\\\",'B_TOKEN=' K9leakedsecret next=1",
    '{"cmd": "A_TOKEN=\\"a b\\",\'B_TOKEN=\' K9leakedsecret", "rc": 0}',
]


#: A quote the gap reading opens before a name that the whole marker closes no more (#578): the cut
#: marker's `'` closed it on `main`, and the name after it was read; written whole, the name is text
#: in the pass with the piece, and `main`'s pass hides its value.
_UNDER_AN_OPEN_QUOTE = [
    "A_TOKEN=\t 'q B_TOKEN=x C_TOKEN=\nK9leakedsecret",
    "SECRET_KEY_BASE=\t 'q \xa0A_TOKEN=\\\"{\\\tB_TOKEN=\r\nK9leakedsecret",
]


def _the_pass_alone(patch: pytest.MonkeyPatch, *, pieces: bool) -> None:
    """Make the redaction read only one pass: with the piece, or ``main``'s (``pieces``). The pass
    past every gap (#578) is read in neither."""
    hidden, marked = logfmt._hidden, logfmt._marked
    patch.setattr(
        logfmt,
        "_hidden",
        lambda text, own, *, pieces=True, keep=pieces: (
            hidden(text, own, pieces=pieces) if pieces == keep else []
        ),
    )
    patch.setattr(
        logfmt,
        "_marked",
        lambda text, *, wide=False, **reading: iter(()) if wide else marked(text, **reading),
    )


@pytest.mark.parametrize("text", _OVER_A_LATER_NAME + _UNDER_AN_OPEN_QUOTE)
def test_a_value_after_a_name_a_lengthened_value_reads_as_text_is_hidden(
    text: str, canary, monkeypatch
) -> None:
    lines = [
        redact_credentials(text),
        log_fields(detail=text),
        bounded(text),
        *quoted(text),
        *translate(tool_run(text)),
    ]
    assert not any("K9leaked" in line for line in lines), lines
    assert all(whole(line) for line in lines), lines
    assert silent(canary, *lines)
    # The pass with the piece alone, as pull request 583 first read it, shipped the value.
    _the_pass_alone(monkeypatch, pieces=True)
    assert "K9leakedsecret" in redact_credentials(text)


def test_the_harnesss_two_texts_and_the_open_quote_redact_to_one_marker() -> None:
    for text in [*_OVER_A_LATER_NAME[:2], _UNDER_AN_OPEN_QUOTE[0]]:
        assert redact_credentials(text) == "A_TOKEN='<a redacted value>'", text


#: The pieces of a fuzzed text around a value a piece lengthens: escaped quotes at two depths, the
#: quotes and quoted names a word opens after a close, and four fabricated tokens to count apart.
_TOKENS = ["K9aaaa0001", "K9bbbb0002", "K9cccc0003", "K9dddd0004"]
_LATER_NAME_PIECES = [
    "A_TOKEN=", "API_KEY=", "x ", "x,", '\\"a b\\"', '\\"a\\"', '\\\\\\"a b\\\\\\"', ",", " ", "\t",
    "\n", "'B_TOKEN='", '"B_TOKEN="', "'B_TOKEN=", '"B_TOKEN=', '\\\\"B_TOKEN="', "'", '"', '\\"',
    "\\", "'q'", "}", "]", ";", "next=1", "Bearer ", "B_TOKEN= ", "x,B_TOKEN=", "$(", ")", "`",
    *_TOKENS,
]  # fmt: skip

#: The shape, piece by piece: a lengthened value, what its word goes on with after the close, the
#: opener of the quote over the later name, that quote's close, and what stands before the token.
_LATER_NAME_SHAPE = [
    ['\\"a b\\"', '\\"a\\"', '\\\\\\"a b\\\\\\"'],
    ["", ",", ";", "x", "]"],
    ["'", '"', '\\\\"', "`", "$("],
    ["'", '"', "`", ")", ""],
    [" ", "\t", ""],
]


def test_every_token_either_pass_hides_is_hidden(monkeypatch) -> None:
    # Seeded fuzz, 20,000 texts, half of them the shape (a name, a piece, what the word goes on
    # with after its close, a quoted later name, a token): no token shows that the pass with the
    # piece alone or `main`'s pass alone hides, and `main`'s bites (texts the first alone shows a
    # token of).
    rng = random.Random(1058)

    def fuzz(count: int) -> str:
        return "".join(rng.choice(_LATER_NAME_PIECES) for _ in range(count))

    def shape() -> str:
        value, glue, opener, close, blank = (rng.choice(each) for each in _LATER_NAME_SHAPE)
        return (
            f"{fuzz(rng.randint(0, 3))}A_TOKEN={value}{glue}{opener}B_TOKEN={close}{blank}"
            f"{rng.choice(_TOKENS)}{fuzz(rng.randint(0, 4))}"
        )

    texts = [fuzz(rng.randint(1, 16)) for _ in range(10_000)] + [shape() for _ in range(10_000)]
    both = [redact_credentials(t) for t in texts]
    with monkeypatch.context() as patch:
        _the_pass_alone(patch, pieces=True)
        with_the_piece = [redact_credentials(t) for t in texts]
    with monkeypatch.context() as patch:
        _the_pass_alone(patch, pieces=False)
        without_it = [redact_credentials(t) for t in texts]

    def shows(line: str) -> list[int]:
        return [line.count(token) for token in _TOKENS]

    assert [
        t
        for t, a, b, c in zip(texts, both, with_the_piece, without_it, strict=True)
        if any(x > min(y, z) for x, y, z in zip(shows(a), shows(b), shows(c), strict=True))
    ] == []
    assert all(whole(line) for line in both)
    assert sum(shows(a) != shows(b) for a, b in zip(both, with_the_piece, strict=True)) >= 200


def test_a_gap_readings_span_is_read_back_into_the_text() -> None:
    # The first reading marked 2..5 and 8..9. Written one character a mark, what it wrote reads
    # 0 1 | M | 5 6 7 | M | 9 …; written three, 0 1 | M M M | 5 6 7 | M M M | 9 ….
    first = [(2, 5), (8, 9)]
    for spans, back in [
        ([(2, 3)], [(2, 5)]),
        ([(3, 5)], [(5, 7)]),
        ([(0, 7)], [(0, 9)]),
        ([(7, 8)], [(9, 10)]),
        ([(0, 1), (3, 4), (7, 9)], [(0, 1), (5, 6), (9, 11)]),
        # Ending right before a mark leaves it; starting at one takes it from its start.
        ([(0, 2)], [(0, 2)]),
        ([(6, 7)], [(8, 9)]),
    ]:
        assert list(logfmt._back(spans, first, 1)) == back, spans
    # A span that starts or ends inside a mark takes the mark's whole span.
    assert list(logfmt._back([(3, 6)], first, 3)) == [(2, 6)]
    assert list(logfmt._back([(6, 9)], first, 3)) == [(6, 9)]
    assert list(logfmt._back([(5, 12)], first, 3)) == [(5, 10)]


#: A text where the pass without the piece reads otherwise only if its gap reading, too, is made
#: without the piece (found by the mutation run): each pass is whole, both its readings one way.
_WHOLE_PASS = (
    'B_TOKEN= Bearer\n\\A_TOKEN= \\"a b\\"\\\\"B_TOKEN="B_TOKEN= "B_TOKEN=\n\\"x,B_TOKEN= ;'
)


def test_each_pass_makes_both_its_readings_one_way() -> None:
    assert redact_credentials(_WHOLE_PASS) == "B_TOKEN='<a redacted value>'"


def test_spans_that_overlap_or_touch_are_one() -> None:
    assert list(logfmt._union([(0, 2), (1, 3), (3, 4), (6, 8), (7, 7), (9, 10)])) == [
        (0, 4),
        (6, 8),
        (9, 10),
    ]
