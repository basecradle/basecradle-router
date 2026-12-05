"""A builder's wake is a pipe: ``claude … | claude-stream-translate`` (basecradle-router#481).

wake-runner itself gates on root, a real agent account and the root-owned registry, so it is
not runnable offline (see ``test_wake_runner_journal.py``). This pins what it decides
structurally, against the shipped bytes, and runs the pipe itself (``run_stream``, extracted from
the shipped agent script between its markers) for real, against a stub ``claude``, the real
translator launcher, a crashing one, real ``jq`` and real ``cat``.
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WAKE_RUNNER = ROOT / "deploy" / "bin" / "wake-runner"
LAUNCHER = ROOT / "deploy" / "bin" / "claude-stream-translate"
FIXTURES = Path(__file__).parent / "fixtures" / "claude_stream"


def _script() -> str:
    return WAKE_RUNNER.read_text()


def _agent_script() -> str:
    match = re.search(r"^AGENT_SCRIPT='\n(.*?)\n'$", _script(), re.S | re.M)
    assert match, "AGENT_SCRIPT not found"
    return match.group(1)


def _run_stream() -> str:
    match = re.search(r"# >>> run_stream >>>\n(.*?)\n\t# <<< run_stream <<<", _agent_script(), re.S)
    assert match, "run_stream marker block not found in the agent script"
    return "\n".join(line.removeprefix("\t") for line in match.group(1).splitlines())


# --- what root decides ---------------------------------------------------------------------------


def test_the_translator_and_the_flags_are_constants_root_names() -> None:
    script = _script()
    assert "\nSTREAM_TRANSLATE=/opt/basecradle-router/bin/claude-stream-translate\n" in script
    assert (
        "\nSTREAM_FLAGS=(--output-format stream-json --verbose --include-partial-messages)\n"
        in script
    )


def test_a_builders_command_must_be_exactly_claude_p_trigger() -> None:
    # The caller's whole say is the trigger: before #481 anything after `claude` passed through.
    assert re.search(
        r'\[\[ \$# -eq 3 && "\$2" == -p \]\] \|\|\n\t\tdie "refusing: a builder\'s command must be'
        r" exactly 'claude -p <trigger>'",
        _script(),
    )


def test_a_trigger_that_is_itself_an_option_is_refused() -> None:
    assert re.search(
        r'\[\[ "\$3" != -\* \]\] \|\|\n\t\tdie "refusing: a builder\'s trigger may not begin with',
        _script(),
    )


def test_the_flags_are_appended_by_root_and_only_for_a_builders_real_wake() -> None:
    assert re.search(
        r'shift # drop argv\[1\].*\n\t# .*\n\t\[\[ -z \$stream_translate \]\] \|\| set -- "\$@"'
        r' "\$\{STREAM_FLAGS\[@\]\}"',
        _script(),
    )


@pytest.mark.parametrize("helper", ["python3", "jq", "cat"])
def test_every_stream_helper_is_resolved_off_the_trusted_path(helper: str) -> None:
    assert re.search(
        rf'stream_{"python" if helper == "python3" else helper}="\$\(PATH="\$TRUSTED_PATH"'
        rf" command -v {helper}\)\"",
        _script(),
    ), helper


def test_a_missing_translator_refuses_the_wake_rather_than_run_it_unlogged() -> None:
    # The same posture as systemd-cat: a wake that cannot be recorded fails, loudly.
    assert re.search(r"\[\[ -x \$STREAM_TRANSLATE \]\] \|\|\n\t+die ", _script())


def test_the_stream_helpers_ride_into_the_drop_as_inert_positionals() -> None:
    assert re.search(
        r'drop=\(runuser -u "\$user" -- /bin/bash -c "\$AGENT_SCRIPT" wake-runner "\$real_cwd"'
        r' "\$delivery"\n\t"\$attempt" "\$attempts" "\$try_number" "\$tries" "\$scrub"'
        r' "\$stream_python"'
        r' "\$stream_translate" "\$stream_jq" "\$stream_cat" "\$launch_bin" "\$@"\)',
        _script(),
    )


def test_a_builders_claude_is_execed_with_its_stdout_into_the_translator() -> None:
    # runuser's child must be claude itself, as for every wake: a shell in between would die of
    # runuser's relayed TERM at once, and the router would read the wake as over while claude ran.
    assert re.search(
        r'\texec "\$@" > >\(\n(?:\t\t#[^\n]*\n)*\t\tfor _name in "\$\{!LD_@\}"; do\n'
        r'\t\t\tunset "\$_name"\n\t\tdone\n\t\t"\$python" -I "\$translate" "\$\$" \|\| \{\n',
        _run_stream(),
    )


def test_every_wake_but_a_builders_still_execs_its_binary() -> None:
    assert re.search(
        r'if \[\[ -z \$stream_translate \]\]; then\n\t\texec "\$@"\n\tfi\n\trun_stream ',
        _agent_script(),
    )


def test_the_agent_script_parses_and_holds_no_single_quote() -> None:
    body = _agent_script()
    assert "'" not in body, "a single quote ends the single-quoted agent script early"
    subprocess.run(["bash", "-n"], input=body, text=True, check=True)


# --- the pipe, run for real ----------------------------------------------------------------------

needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")

#: A stand-in `claude`: the fixture's stream, with `padding` lines before its final `result`
#: line, so a reader that dies early dies far from the reply; then the given exit status.
CLAUDE = """#!/usr/bin/env python3
import sys
lines = open(sys.argv[1]).read().splitlines(keepends=True)
sys.stdout.writelines(lines[:-1])
for n in range(int(sys.argv[3])):
    sys.stdout.write('{"type": "system", "subtype": "status", "status": "padding %d"}\\n' % n)
sys.stdout.write(lines[-1])
sys.stdout.flush()
sys.exit(int(sys.argv[2]))
"""

ECHO = """import sys
for line in sys.stdin:
    sys.stdout.write("T " + line)
"""

CRASH = """import sys
sys.stdin.readline()
sys.exit(1)
"""

#: A translator that dies before reading anything: what an interpreter that cannot start does.
DEAD = """import sys
sys.exit(1)
"""


def stream(
    tmp_path: Path,
    translator: Path,
    *,
    exit_code: int = 0,
    padding: int = 0,
    jq: str | None = None,
    fixture: str = "tools",
    raw: bool = False,
    claude_body: str = CLAUDE,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    claude = tmp_path / "claude"
    claude.write_text(claude_body)
    claude.chmod(0o755)
    program = f'set -euo pipefail\n{_run_stream()}\nrun_stream "$@"\n'
    return subprocess.run(
        [
            "bash",
            "-c",
            program,
            "wake-runner",
            sys.executable,
            str(translator),
            jq or shutil.which("jq") or "/nonexistent/jq",
            shutil.which("cat"),
            str(claude),
            str(FIXTURES / f"{fixture}.jsonl"),
            str(exit_code),
            str(padding),
        ],
        capture_output=True,
        text=not raw,  # raw: bytes as journald reads them, a `\r` never a line break
        timeout=60,
        env=env,
    )


def _helper(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body)
    return path


def test_the_wakes_status_is_claudes_and_the_translator_reads_every_line(tmp_path: Path) -> None:
    done = stream(tmp_path, _helper(tmp_path, "echo.py", ECHO), exit_code=3)
    assert done.returncode == 3
    lines = (FIXTURES / "tools.jsonl").read_text().splitlines()
    assert done.stdout.splitlines() == [f"T {line}" for line in lines]


@needs_jq
def test_an_unloadable_translator_keeps_the_reply_and_the_wake(tmp_path: Path) -> None:
    if Path("/opt/basecradle-router/app/src").exists():
        pytest.skip("this host carries a deployed router tree")
    done = stream(tmp_path, LAUNCHER, exit_code=0)
    assert done.returncode == 0
    assert done.stdout == "> Done: the work is finished.\n"
    assert "the stream translator exited 70; keeping the reply" in done.stderr
    assert "not loading the translator" in done.stderr


@needs_jq
def test_a_translator_that_crashes_mid_stream_costs_neither_the_wake_nor_the_reply(
    tmp_path: Path,
) -> None:
    # 20,000 lines after the crash: far past a pipe's buffer, so a claude whose reader had gone
    # would block or die of SIGPIPE (141), never exit with its own status.
    done = stream(tmp_path, _helper(tmp_path, "crash.py", CRASH), exit_code=0, padding=20_000)
    assert done.returncode == 0
    assert done.stdout == "> Done: the work is finished.\n"
    assert "the stream translator exited 1" in done.stderr


def test_with_jq_gone_too_cat_drains_and_the_wake_still_ends_as_claude_did(
    tmp_path: Path,
) -> None:
    done = stream(
        tmp_path,
        _helper(tmp_path, "crash.py", CRASH),
        exit_code=5,
        padding=20_000,
        jq="/nonexistent/jq",
    )
    assert done.returncode == 5
    assert done.stdout == ""


@needs_jq
def test_the_fallback_reply_is_the_result_lines_text_and_nothing_else(tmp_path: Path) -> None:
    done = stream(tmp_path, _helper(tmp_path, "dead.py", DEAD), fixture="failed_model")
    result = json.loads((FIXTURES / "failed_model.jsonl").read_text().splitlines()[-1])
    assert done.stdout == "".join(f"> {line}\n" for line in result["result"].split("\n"))


@needs_jq
def test_the_fallback_reply_can_never_stand_at_the_heads_position(
    tmp_path: Path, noc_counted_head, forged_reply
) -> None:
    # The translator dead before reading: jq writes the reply, by the translator's own rule.
    forged = tmp_path / "forged.jsonl"
    forged.write_text(json.dumps({"type": "result", "result": forged_reply}) + "\n")
    done = stream(tmp_path, _helper(tmp_path, "dead.py", DEAD), fixture=str(forged)[:-6], raw=True)
    records = done.stdout.decode().split("\n")[:-1]  # journald's record breaks: newline and NUL
    records = [piece for record in records for piece in record.split("\x00")]
    assert records and all(record.startswith(">") for record in records)
    for record in records:
        assert len(record.encode()) <= 48 * 1024
        assert not noc_counted_head.match(record)
        assert not noc_counted_head.match(f"[basecradle-wake-basecradle-nova-ai] {record}")


@needs_jq
def test_the_fallback_quotes_by_exactly_the_translators_rule(tmp_path: Path) -> None:
    # One rule, two spellings: jq's output for a reply that holds every record break, a CRLF, an
    # empty line, a trailing break and a line two pieces long is `quoted()`'s, line for line.
    from basecradle_router.claude_stream import QUOTED_PIECE, quoted

    reply = (
        "a\r\nb\rc\x00d\x0be\x0cf\x1cg\x1dh\x1ei\x85j\u2028k\u2029l\n\nm"
        + "z" * (QUOTED_PIECE + 5)
        + "\n"
    )
    forged = tmp_path / "breaks.jsonl"
    forged.write_text(json.dumps({"type": "result", "result": reply}) + "\n")
    done = stream(tmp_path, _helper(tmp_path, "dead.py", DEAD), fixture=str(forged)[:-6], raw=True)
    assert done.stdout.decode() == "".join(line + "\n" for line in quoted(reply))


# --- the fallback redacts credential-named assignments (#491) ------------------------------------

#: A fabricated GitHub App installation token, and the mint line every builder command opens with.
_FAKE_TOKEN = "ghs_FABRICATEDnovaDigitalToken0000000000"
_MINT = (
    'GH_TOKEN="$(~/Documents/claude-workspace/shared/fleet-identity/gh-app-token'
    ' basecradle-nova-ai)" || exit 1'
)

#: Every common shape the fallback's one-level reading takes exactly as the translator's nesting
#: one does: the two spellings must agree here, line for line.
_AGREED = "\n".join(
    [
        f"Done. I ran {_MINT}; export GH_TOKEN",
        f"GH_TOKEN={_FAKE_TOKEN} gh api",
        "A_TOKEN='a b c' tail",
        'A_TOKEN="a \\" b" tail',
        "A_TOKEN=$(gh-app-token nova) tail",
        "A_TOKEN=`gh-app-token nova` tail",
        "A_TOKEN=a\\ b tail",
        "x=1 A_KEY=1 y=2 B_SECRET=2 C_PASSWORD_FILE=kept gh_token=kept API_KEY_ID=kept",
        # A bare word names a credential, and `_BASE` is the one tail (#504).
        "PASSWORD=gone KEY=gone SECRET_KEY_BASE=gone",
        "A_TOKEN=",
        "B_TOKEN=\tsecretsecret",
        "C_TOKEN='<a redacted value>' twice",
        "A_KEY=(sk1 sk2secretsecret) x",
        "GH_TOKEN=don't do that.",
        # A bearer value goes with its token (#497): any case, glued, doubled, in any order.
        "AUTH_TOKEN=Bearer eyJhbGciOiJIUzI1NiJ9.e30.fabricatedSig next=1",
        "X_API_KEY=KBearer eyJhbGciOiJIUzI1NiJ9 next=1",
        "A_TOKEN=Bearer Bearer eyJabc next=1 | B_TOKEN=bearer\tBEARER eyJabc next=2",
        "C_TOKEN=Bearer KBearer eyJabc next=1 | D_TOKEN=x.Bearer Bearer eyJabc next=2",
        'E_TOKEN=Bearer "a b" next=1 | F_TOKEN=abc-bearer next=2 | G_TOKEN=Bearer',
        "H_TOKEN=Bearer ",
        'I_TOKEN=Bearer\t"a b" next=1 | J_TOKEN=a\\ Bearer eyJabc next=2',
        # A scheme word a tab glues to a value goes with its token (#502): the issue's three lines,
        # several lead words, every lead piece, and a quoted value holding a tab, which is one word.
        "A_TOKEN=x\tBearer eyJhbGciOiJIUzI1NiJ9.e30.fabricatedSig next=1",
        "A_TOKEN=\tBearer eyJhbGciOiJIUzI1NiJ9.e30.fabricatedSig next=1",
        "A_TOKEN='q'\tKBearer eyJhbGciOiJIUzI1NiJ9.e30.fabricatedSig next=1",
        "B_TOKEN=x\tbearer\tBEARER eyJabc next=1 | C_TOKEN=a\\'b\t`c`\tBearer eyJabc next=2",
        "D_TOKEN='a\tBearer b' next=1 | E_TOKEN=a\t'b c' next=2 | F_KEY=abc\tdefghijk x",
        "G_TOKEN=x\t next=1 | H_TOKEN=x\t,y next=2 | I_TOKEN=\t next=3",
        'J_TOKEN=x\t"a b" next=1 | K_TOKEN=\t"a b" next=2',
        # A credential name inside a value takes its own value with it (#504's review), and a name
        # inside a quote is the quote's text.
        "AUTH_TOKEN=x,DB_PASSWORD=\thunter2hunter2 next=1",
        "A_TOKEN='a b'B_TOKEN=\tsecretsecret next=1 | C_TOKEN=x'q'D=x'q'E_TOKEN=Bearer eyJ next=2",
        "F_TOKEN=\t'q'G_PASSWORD=Bearer eyJabc next=1",
        "H_TOKEN=Bearer ;I_KEY=:KBearer :\tBearer eyJabc x",
        "J_TOKEN=x,K_TOKEN= next=1 | L_TOKEN=x,M_TOKEN=\t next=2 | N_TOKEN='O_TOKEN=x' next=3 o=1",
        "P_TOKEN='<a redacted value>',next=1 | Q_TOKEN='<a redacted value>' twice",
        # A backslash before a tab is its word's last character, so a scheme word after the tab is
        # the value's; and a scheme word's token is a word on its own record (the review of #502).
        "R_TOKEN=a\\\tBearer eyJabc next=1 | S_TOKEN=Bearer ,next=1 | T_TOKEN=Bearer \\\t}x",
        "U_TOKEN=(a)\tBearer eyJabc next=1 | V_TOKEN=f(x)\tKBearer eyJabc next=2",
        # A gap before a value is the value's (#561): blanks, controls and line breaks after a
        # name's `=`; a marker after one is the whole value. After an inner name's `=` and after a
        # scheme word, the fallback reads the value past the gap as the translator does, within the
        # same window (#578), and a gap longer than the window never hides the value after it.
        "A_TOKEN= secretsecret1 | B_TOKEN=  secretsecret2 | C_TOKEN=\t secretsecret3",
        "D_TOKEN=\xa0secretsecret4 | E_TOKEN=\x1bsecretsecret5 | F_TOKEN=\x00secretsecret6",
        "G_TOKEN=\nsecretsecret7 next=1 | H_TOKEN=\r\nsecretsecret8 next=2",
        "I_TOKEN=\n  secretsecret9 next=1 | J_TOKEN=Bearer\neyJabc next=2",
        "K_TOKEN=x,L_TOKEN= secretsecret next=1 | M_TOKEN= '<a redacted value>' twice",
        "N_TOKEN= ,x next=1 | O_TOKEN=\t\u2028\tsecretsecret next=2 | P_TOKEN=Bearer \x00eyJ x",
        "A_TOKEN=x,B_TOKEN=\t K9fab next=1 | C_TOKEN=Bearer\t\n K9fab next=2",
        "D_TOKEN=x,E_TOKEN=\t,y | F_TOKEN=Bearer\t,y",
        "G_TOKEN=aH_TOKEN=" + " " * 5_000 + "secretsecret next=1",
        # A quote the gap reading opens before a name never cuts the marker the first reading
        # wrote for it (#578): the marker is one piece of the quote, and the quote's span goes
        # whole. A reply that already holds U+FDD0 is read with the marker itself, as before.
        "A_TOKEN=\n'q B_TOKEN=fabricatedSecret01 next=1",
        "A_TOKEN= 'q B_TOKEN=fabricatedSecret01 next=1",
        "A_TOKEN= 'q B_TOKEN=x\tz next=1 | C_TOKEN= `q D_TOKEN=x next=2",
        "A_TOKEN= 'q B_TOKEN=fabricatedSecret01 next=1 \ufdd0",
        "A_TOKEN= 'q B_TOKEN=fabricatedSecret01 next=1 \n \ufdd0",
        # A JSON-escaped value goes whole, at every depth, or opens nothing where it holds what the
        # shell word opens on (#580).
        '{"m":"API_KEY=\\"a b\\"","n":"keep"} | {"cmd": "export API_KEY=\\"K9abc\\"", "rc": 0}',
        '{"cmd": "export OPENAI_API_KEY=\\"K9abc K9def\\"", "rc": 0, "note": "keep this"}',
        'A_TOKEN=\\\\\\"a b\\\\\\" x | B_TOKEN=\\"a b\\",x next=1 | C_TOKEN=\\"a b next=1',
        'D_TOKEN=\\"a b\\"c d | E_TOKEN=\\"a \\\\\\"b\\\\\\" c\\" next=1 | F_TOKEN=\\"a "b\\" c',
        'G_TOKEN=\\"a ${b} c\\" next=1 | H_TOKEN=\\"a (b) c\\" n=1 | I_TOKEN=\\"a $b c\\" n=1',
        "",
        "The rest of the reply.",
    ]
)


def fallback_quoted(reply: str) -> list[str]:
    """What the fallback writes, by its stated reading (`tests/fallback_rule.py`): the translator's,
    its two readings included (#561), the first leaving to the gap reading every value of gap
    characters alone and every value that reading reaches farther within its window (#578)."""
    from basecradle_router import claude_stream

    return claude_stream.quoted(reply)


def _fallback(tmp_path: Path, reply: str) -> list[str]:
    forged = tmp_path / "secret.jsonl"
    forged.write_text(json.dumps({"type": "result", "result": reply}) + "\n")
    done = stream(tmp_path, _helper(tmp_path, "dead.py", DEAD), fixture=str(forged)[:-6], raw=True)
    assert done.returncode == 0
    return done.stdout.decode().splitlines()


@needs_jq
def test_the_fallback_redacts_by_the_translators_rule(tmp_path: Path, canary) -> None:

    out = _fallback(tmp_path, _AGREED)
    assert out == fallback_quoted(_AGREED)
    assert not any(_FAKE_TOKEN in line or canary.search(line) for line in out)
    assert "> Done. I ran GH_TOKEN='<a redacted value>' || exit 1; export GH_TOKEN" in out


@needs_jq
def test_the_fallback_never_leaves_a_line_the_canary_reads(tmp_path: Path, canary) -> None:
    # Where the one-level reading stops short of the translator's, what is left is still no value
    # the canary reads.
    reply = "\n".join(
        [
            'A_TOKEN="$(gh-app-token "a b" $(x y))" tail',
            "A_TOKEN=$'a\\'b c' tail",
            "A_KEY=abc\tdefghijk x",
            'A_TOKEN="never closed and the rest',
            "Z_TOKEN=" + "x" * 50,
            # A quote open at a record break other than a newline ends the translator's value
            # there; the fallback's word reads on through the break (#578).
            "A_TOKEN= 'q B_TOKEN=fabricatedSecret01 next=1 \x00 \ufdd0",
        ]
    )
    out = _fallback(tmp_path, reply)
    assert out and not any(canary.search(line) for line in out)


@needs_jq
def test_the_fallback_reads_a_long_run_of_capitals_in_linear_time(tmp_path: Path) -> None:
    # The canary's own pattern took jq 30 s on 50,000 capitals, and the fallback reads the pipe
    # `claude` writes into: a stall there is a hung wake. `stream` times out at 60 s.
    out = _fallback(tmp_path, "A" * 200_000 + "=x " + "_" * 200_000 + "TOKEN=x")
    assert out[0].startswith("> AAAA")


#: The pieces of a fuzzed reply: credential names, every form of scheme word, tokens, blanks, and
#: lead words a tab glues to a scheme word (#502), a canary stop after one included. No piece the
#: fallback reads one level deep (a quote that never closes, a parenthesis): there its reading is
#: the degraded one, which is not this rule's.
_SCHEME_PIECES = [
    "A_TOKEN=", "MY_API_KEY=", "PASSWORD=", "Bearer ", "Bearer\t", "BEARER ", "bearer ",
    "KBearer ", "x.Bearer ", "abc-bearer ", "eyJabc", "abc", " ", "=", ".", ":", "next=1",
    "\t", "x\t", "\tBearer ", "'q'\t", "`a`\t", "\\\t", ",", "}",
    "DB_PASSWORD=", "x,", "'q'", "(a)\t", "(a)Bearer ", "'q'Bearer ", "\\Bearer ",
    'x"q"bearer ',
]  # fmt: skip


@needs_jq
def test_the_fallback_reads_scheme_words_as_the_translator_does(tmp_path: Path) -> None:
    # Seeded fuzz, 600 lines: on every run of scheme words the two spellings agree (#497).

    rng = random.Random(497)
    reply = "\n".join(
        "".join(rng.choice(_SCHEME_PIECES) for _ in range(rng.randint(1, 16))) + " end"
        for _ in range(600)
    )
    assert _fallback(tmp_path, reply) == fallback_quoted(reply)


#: The pieces of a fuzzed reply around a gap before a value (#561): names, every kind of gap, a
#: marker, a scheme word and the words a value is read from.
_GAP_PIECES = [
    "A_TOKEN=", "DB_PASSWORD=", "x,", " ", "  ", "\t", "\t ", "\xa0", "\x1b", "\x00", "\n",
    "\r\n", "\n  ", "\r", "\u2028", "Bearer", "Bearer ", "abc", "y" * 9,
    ",", "}", "'q'", "x\t", "=", "B_TOKEN=",
]  # fmt: skip


@needs_jq
@pytest.mark.parametrize("seed", [561, 562])
def test_the_fallback_reads_a_gap_before_a_value_as_the_translator_does(seed: int) -> None:
    # Seeded fuzz, 2,000 replies of up to 20 pieces, read by the shipped program in one jq run:
    # wherever a gap stands before a value, the two spellings agree, a value that is a gap alone to
    # the reply's end included.
    import fallback_rule

    rng = random.Random(seed)
    replies = [
        "".join(rng.choice(_GAP_PIECES) for _ in range(rng.randint(1, 20))) for _ in range(2_000)
    ]
    jq = shutil.which("jq")
    assert jq
    out = subprocess.run(
        [jq, "-R", "-r", fallback_rule.PROGRAM_JQ],
        input="".join(json.dumps({"type": "result", "result": r}) + "\n" for r in replies),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")[:-1]
    expected = [line for reply in replies for line in fallback_quoted(reply)]
    if out != expected:
        at = 0
        for reply in replies:
            lines = fallback_quoted(reply)
            assert out[at : at + len(lines)] == lines, repr(reply)
            at += len(lines)
    assert out == expected


@needs_jq
def test_the_fallback_reads_farther_in_the_translators_window() -> None:
    # The window a value is read farther in (#578, `logfmt._reaches_farther`): the whole gap at the
    # value's end, however long it runs, then `FARTHER_WINDOW` characters, and none after no gap.
    import fallback_rule
    from basecradle_router.logfmt import FARTHER_WINDOW

    jq = shutil.which("jq")
    assert jq
    program = (
        f'[match("(?<u>x)" + "{fallback_rule.WINDOW}")]'
        ' | [.[0].captures[] | select(.name == "w" and .offset >= 0) | .string | length]'
    )
    for text, window in (
        ("x" + " " * 5_000 + "y" * 5_000, [5_000 + FARTHER_WINDOW]),
        ("x\t\n y", [4]),
        ("xy" + " y" * 3_000, []),
    ):
        out = subprocess.run(
            [jq, "-c", program], input=json.dumps(text), capture_output=True, text=True, check=True
        ).stdout
        assert json.loads(out) == window, text[:20]


@needs_jq
def test_a_window_past_the_retry_limit_reads_no_farther() -> None:
    # A gap reading of a window that exhausts jq's retry limit reads as reaching no farther, as the
    # fallback read every value before #578, and never fails the program.
    import fallback_rule

    jq = shutil.which("jq")
    assert jq
    value = '\\"a\\\\' * 90_000
    pattern = fallback_rule.with_own("\\\\A(?:" + fallback_rule.VALUE + ")", "$r")
    program = (
        f'fromjson | "{fallback_rule.MARKER}" as $r | {fallback_rule.FARTHER} . as $t'
        f" | [($t | farther(1)), (try ($t | match({pattern}) | true) catch .)]"
    )
    out = subprocess.run(
        [jq, "-R", "-c", program],
        input=json.dumps(value) + "\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert json.loads(out) == [False, "Regex failure: retry-limit-in-match over"]


#: The texts of #578's differential the fallback ships more of than before it read farther, its
#: stated costs (decided on #578), each with what ships. In two it ships what the translator ships,
#: whose own reading leaves a scheme word's token a record past it (the review of #502); in
#: the third its quotes, one level deep and never across a record break (#491), end a value at the
#: break that the translator's quote carries on, and a later name's own reading no longer hides it.
_FARTHER_COSTS = [
    (
        "x,A_TOKEN= `q \tBearer API_KEY=\x1ebearer \u2028ghs_FABRICATEDnovaDigitalToken0000000000"
        "Bearer abc-bearer ;\t {\n  \n",
        "ghs_FABRICATEDnovaDigitalToken",
        True,
    ),
    (
        "'\x85\u2028\x1e\\\\\\\"KEY'q'xB_TOKEN=\x85 .(x.Bearer x\"q\"bearer {A_TOKEN=\r\x1bBearer"
        "\t\x1dyyyyyyyyyK9fab",
        "K9fab",
        True,
    ),
    (
        "AAAAx,B_TOKEN=\\\\\\\\\\\\\\\";'q'Bearer \x0c'q `a`\t  yyyyyyyyyA_TOKEN= ]'q'Bearer"
        "eyJabcBEARER \n  K9fabx,B_TOKEN=\xa0x.Bearer AAAAB_TOKEN=",
        "K9fab",
        False,
    ),
]


@needs_jq
@pytest.mark.parametrize(("reply", "token", "translator_ships"), _FARTHER_COSTS)
def test_the_fallback_ships_its_stated_farther_costs_and_no_more(
    reply: str, token: str, translator_ships: bool
) -> None:
    import fallback_rule
    from basecradle_router.claude_stream import quoted

    jq = shutil.which("jq")
    assert jq
    out = subprocess.run(
        [jq, "-R", "-r", fallback_rule.PROGRAM_JQ],
        input=json.dumps({"type": "result", "result": reply}) + "\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert sum(token in line for line in out) == 1
    assert any(token in line for line in quoted(reply)) is translator_ships


#: The pieces of a fuzzed reply around a quote the gap reading opens before a name (#578): a gap
#: after a name, a single quote or a backquote left open, and the words a value is read from. No
#: record break, and no `"` or `$(` left open: there the fallback's one-level reading is the
#: degraded one, which is not this rule's.
_WHOLE_PIECES = [
    "A_TOKEN=", "B_TOKEN=", "DB_PASSWORD=", "x,", " ", "  ", "\t", "\xa0", "\x1b", "'q ", "`q ",
    "'q'", "abc", "y" * 9, "Bearer ", "Bearer\t", "x\t", ",", "}", "=", "next=1",
    "A_TOKEN= ", "B_TOKEN=abc ",
]  # fmt: skip


@needs_jq
@pytest.mark.parametrize("seed", [578, 579])
def test_the_fallback_writes_every_marker_whole_as_the_translator_does(seed: int) -> None:
    # Seeded fuzz, 3,000 replies, read by the shipped program in one jq run: the two spellings
    # agree, every marker the fallback writes is whole, and the fuzz holds replies the reading
    # before #578 cut a marker in.
    import fallback_rule
    from basecradle_router import logfmt
    from test_credential_redaction import whole

    rng = random.Random(seed)
    replies = [
        "".join(rng.choice(_WHOLE_PIECES) for _ in range(rng.randint(1, 16))) for _ in range(3_000)
    ]
    jq = shutil.which("jq")
    assert jq
    out = subprocess.run(
        [jq, "-R", "-r", fallback_rule.PROGRAM_JQ],
        input="".join(json.dumps({"type": "result", "result": r}) + "\n" for r in replies),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")[:-1]
    assert out == [line for reply in replies for line in fallback_quoted(reply)]
    assert all(whole(line) for line in out)
    before = [logfmt._redacted(logfmt._redacted(r, gap=False), gap=True) for r in replies]
    assert sum(not whole(text) for text in before) >= 20


#: The pieces of a fuzzed reply around a JSON-escaped value (#580): escaped quotes at every depth,
#: the closes a word's end follows, and the words a value is read from. No bare `"` and no record
#: break, where the fallback's one-level reading is the degraded one, and no reply ends in a lone
#: backslash, which the fallback leaves and the translator reads (both as before #580).
_ESCAPED_PIECES = [
    "A_TOKEN=", "API_KEY=", "x,", " ", '\\"', '\\\\\\"', "\\" * 7 + '"', ",", "}", "]", ";",
    "abc", "y" * 9, "\\", "\\n", "\t", "Bearer ", "'q'", "next=1",
]  # fmt: skip


@needs_jq
@pytest.mark.parametrize("seed", [580, 581])
def test_the_fallback_reads_a_json_escaped_value_as_the_translator_does(seed: int) -> None:
    # Seeded fuzz, 3,000 replies, read by the shipped program in one jq run: wherever an escaped
    # quote opens a piece, closes it or opens nothing, the two spellings agree.
    import fallback_rule

    rng = random.Random(seed)
    replies = [
        "".join(rng.choice(_ESCAPED_PIECES) for _ in range(rng.randint(1, 16))) + " end"
        for _ in range(3_000)
    ]
    jq = shutil.which("jq")
    assert jq
    out = subprocess.run(
        [jq, "-R", "-r", fallback_rule.PROGRAM_JQ],
        input="".join(json.dumps({"type": "result", "result": r}) + "\n" for r in replies),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")[:-1]
    assert out == [line for reply in replies for line in fallback_quoted(reply)]


def _jq_spans(program: str, *args: object) -> object:
    jq = shutil.which("jq")
    assert jq
    named = [x for i, arg in enumerate(args) for x in ("--argjson", f"a{i}", json.dumps(arg))]
    out = subprocess.run(
        [jq, "-n", "-c", *named, program], capture_output=True, text=True, check=True
    ).stdout
    return json.loads(out)


@needs_jq
def test_the_fallback_reads_a_gap_readings_span_back_as_the_translator_does() -> None:
    # The cases `logfmt._back`'s own test holds, read by the fallback's `back`.
    import fallback_rule
    from basecradle_router import logfmt

    first = [[2, 5], [8, 9]]
    for own in (1, 3):
        for spans in (
            [[2, 3]], [[3, 5]], [[0, 7]], [[7, 8]], [[0, 1], [3, 4], [7, 9]], [[0, 2]],
            [[6, 7]], [[3, 6]], [[6, 9]], [[5, 12]],
        ):  # fmt: skip
            want = [list(span) for span in logfmt._back(map(tuple, spans), first, own)]
            got = _jq_spans(f"{fallback_rule.BACK} $a0 | back($a1; $a2)", spans, first, own)
            assert got == want, (own, spans)


@needs_jq
def test_the_fallback_unites_spans_as_the_translator_does() -> None:
    import fallback_rule
    from basecradle_router import logfmt

    spans = [[9, 10], [0, 2], [3, 4], [1, 3], [6, 8], [7, 7]]
    want = [list(span) for span in logfmt._union(sorted(map(tuple, spans)))]
    assert (
        _jq_spans(f"{fallback_rule.UNION} $a0 | union", spans) == want == [[0, 4], [6, 8], [9, 10]]
    )


@needs_jq
def test_the_fallback_makes_each_pass_whole() -> None:
    import fallback_rule
    from test_credential_redaction import _WHOLE_PASS

    jq = shutil.which("jq")
    assert jq
    out = subprocess.run(
        [jq, "-R", "-r", fallback_rule.PROGRAM_JQ],
        input=json.dumps({"type": "result", "result": _WHOLE_PASS}) + "\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")[:-1]
    assert out == fallback_quoted(_WHOLE_PASS) == ["> B_TOKEN='<a redacted value>'"]


@needs_jq
def test_the_fallback_reads_mains_pass_on_every_reply() -> None:
    # The harness's two texts and the quote the whole marker closes no more (#578): one marker
    # each, as the translator writes it, and no token, with no `\\"` in the third.
    import fallback_rule
    from test_credential_redaction import _OVER_A_LATER_NAME, _UNDER_AN_OPEN_QUOTE

    replies = [*_OVER_A_LATER_NAME, *_UNDER_AN_OPEN_QUOTE]
    jq = shutil.which("jq")
    assert jq
    out = subprocess.run(
        [jq, "-R", "-r", fallback_rule.PROGRAM_JQ],
        input="".join(json.dumps({"type": "result", "result": r}) + "\n" for r in replies),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")[:-1]
    assert out == [line for r in replies for line in fallback_quoted(r)]
    assert not any("K9leaked" in line for line in out)
    assert out[0] == out[1] == out[4] == "> A_TOKEN='<a redacted value>'"


#: What stands before and after the shape of a value a piece lengthens over a later name (#578).
_LATER_NAME_GLUE = ["", "x", "abc", " ", ",", "next=1 ", "Bearer ", "\t", "'q'"]


@needs_jq
@pytest.mark.parametrize("seed", [1058, 1059])
def test_the_fallback_hides_what_either_pass_hides_as_the_translator_does(
    seed: int, monkeypatch
) -> None:
    # Seeded fuzz, 3,000 replies of the shape (basecradle-harness#1058): a value a JSON-escaped
    # piece lengthens, then a quote over a later name and its value. The fallback makes both of its
    # passes, with the piece and as `main` did, and hides what either hides, as the translator does;
    # and the shape bites (replies the pass with the piece alone reads otherwise).
    import fallback_rule
    from test_credential_redaction import _LATER_NAME_SHAPE, _TOKENS

    rng = random.Random(seed)

    def reply() -> str:
        value, glue, opener, close, blank = (rng.choice(each) for each in _LATER_NAME_SHAPE)
        return (
            f"{rng.choice(_LATER_NAME_GLUE)}A_TOKEN={value}{glue}{opener}B_TOKEN={close}{blank}"
            f"{rng.choice(_TOKENS)}{rng.choice(_LATER_NAME_GLUE)} end"
        )

    replies = [reply() for _ in range(3_000)]
    jq = shutil.which("jq")
    assert jq
    out = subprocess.run(
        [jq, "-R", "-r", fallback_rule.PROGRAM_JQ],
        input="".join(json.dumps({"type": "result", "result": r}) + "\n" for r in replies),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")[:-1]
    assert out == [line for r in replies for line in fallback_quoted(r)]
    from test_credential_redaction import _the_pass_alone

    _the_pass_alone(monkeypatch, pieces=True)
    assert out != [line for r in replies for line in fallback_quoted(r)]


@needs_jq
@pytest.mark.parametrize(
    ("run", "left"),
    [
        ("Bearer ", ""),
        ("Bearer\t", ""),
        ("xBearer", ""),
        ("A_TOKEN=Bearer", ""),
        ("xbearer", ""),
        # Lead words before a scheme word a tab glues to a value (#502), and tabs alone.
        ("x\t", " x"),
        ("'q'\t", " x"),
        ("`a`\t", " x"),
        ("x\tBearer ", ""),
        # A gap before a value, tabs and then the blank before `x` (#561): `x` is the value's.
        ("\t", ""),
        # After an inner name's gap the fallback reads on to `x`, as the translator does (#578).
        ("\tA_TOKEN=", ""),
        # Credential names inside a value (#504's review): each one item, read once.
        ("x,A_TOKEN=", ""),
        ("x'q'A_TOKEN=\t", ""),
        ("x,A_TOKEN=Bearer ", ""),
    ],
)
def test_the_fallback_reads_a_long_run_of_scheme_words_in_linear_time(
    tmp_path: Path, run: str, left: str
) -> None:
    # A backtracking engine reads the scheme words before a value: none of these may stall it. A
    # run of scheme words takes the word after it, and so does a word ending in one (#510).
    reply = "A_TOKEN=" + run * 40_000 + " x"
    started = time.monotonic()
    out = _fallback(tmp_path, reply)
    assert time.monotonic() - started < 15.0
    assert out == ["> A_TOKEN='<a redacted value>'" + left]

    assert out == fallback_quoted(reply)


@needs_jq
@pytest.mark.parametrize(
    "assignment",
    [
        "A_TOKEN=x ",
        "A_TOKEN=x,B=\t",
        "GH_TOKEN=Bearer eyJabc next=1 ",
        "x=1 MY_API_KEY='a b'\n",
    ],
)
def test_the_fallback_reads_many_assignments_in_seconds(tmp_path: Path, assignment: str) -> None:
    # `gsub` cost the text's length for each assignment: 4,000 took over a second, 40,000 minutes
    # (#505). The redaction reads 256 a search, and `stream` times out at 60 s. Each value a gap
    # follows costs a compiled gap reading of its window (#578): 15 to 19 s a pass, where it was
    # 3 to 5, and every reply is read in two passes, with the piece and as `main` read it (#578):
    # 28 to 32 s here, a cost the capital accepted on #578. The reading past every gap (#578,
    # harness 0.225.0) reads the raw reply once more: 1.4 to 2.2 s more, side by side on a loaded
    # laptop.
    reply = assignment * 40_000
    started = time.monotonic()
    out = _fallback(tmp_path, reply)
    assert time.monotonic() - started < 45.0
    assert out == fallback_quoted(reply)


@needs_jq
def test_sparse_assignments_cost_neither_time_nor_memory(tmp_path: Path) -> None:
    # 3,000 assignments 300 characters apart, a megabyte. A search reads one only while they are
    # further apart than its gap, and a loop holding a copy of the text for each search held 1.45 GB
    # of this, `gsub` 41 MB (#505's review). The peak is jq's own, read in a process of its own.
    import fallback_rule

    reply = ("A_TOKEN=x " + "y" * 290 + " ") * 3_000
    forged = tmp_path / "sparse.jsonl"
    forged.write_text(json.dumps({"type": "result", "result": reply}) + "\n")
    measure = (
        "import resource, subprocess, sys\n"
        "out = subprocess.run(sys.argv[1:], capture_output=True, check=True).stdout\n"
        "peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss\n"
        "peak = peak if sys.platform == 'darwin' else peak * 1024\n"  # bytes there, KiB on Linux
        "sys.stdout.buffer.write(str(peak).encode() + b'\\n' + out)\n"
    )
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-I", "-c", measure, shutil.which("jq") or "jq", "-R", "-r"]
        + [fallback_rule.PROGRAM_JQ, str(forged)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert time.monotonic() - started < 15.0
    peak, _, out = done.stdout.partition("\n")
    assert int(peak) < 256 * 1024 * 1024
    assert out.splitlines() == fallback_quoted(reply)


@needs_jq
def test_a_search_that_exhausts_the_retry_limit_is_made_again_for_fewer(tmp_path: Path) -> None:
    # Short assignments let a search read 256, and the long ones after them take it past its retry
    # limit, which a quarter as many are not. Their values are escapes, a piece that costs retries:
    # a plain character costs none (#509).

    reply = "A_TOKEN=x " * 1_000 + ("A_TOKEN=" + "\\x" * 5_000 + " ") * 100
    assert _fallback(tmp_path, reply) == fallback_quoted(reply)


@needs_jq
@pytest.mark.parametrize(
    ("piece", "count"),
    [
        ("x", 3_000_000),  # a plain character, the first piece tried: no retry at all
        ("\\x", 350_000),  # an escape, the piece tried last
        ("\t", 3_000_000),  # tabs, read possessively: a gap before `after`, which is the value's
        ("SE=", 130_000),  # a costly one: some 440,000 characters exhaust it
        ('\\"a\\\\', 75_000),  # the costliest: under the some 400,000 the program's comment states
    ],
)
def test_one_value_of_millions_of_characters_stays_under_the_retry_limit(
    tmp_path: Path, piece: str, count: int
) -> None:
    # Each piece tried before a value's own costs a retry when it fails, and the engine allows
    # 10,000,000 in one search: one value of some 600,000 plain characters exhausted them, jq
    # failed, and the reply was lost (#509).

    reply = "A_TOKEN=" + piece * count + " after"
    out = _fallback(tmp_path, reply)
    left = "" if piece == "\t" else " after"  # a gap before a value is the value's (#561)
    assert out == fallback_quoted(reply) == ["> A_TOKEN='<a redacted value>'" + left]


#: Every piece the fuzz below writes a reply from: the scheme words' pieces, and every opener,
#: closer, escape, record break, marker and name character a value or a name is read across.
_EVERY_PIECE = _SCHEME_PIECES + [
    "SECRET_KEY_BASE=", "=\t", "A_TOKEN=\t", '"', "'", "`", "(", ")", "$(", "\\", "\r\n",
    "\n", "\r", "\x00", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " ",
    "'<a redacted value>'", "AAAA", "_", "KEY", "x", "y" * 9, "é", "{",
]  # fmt: skip

#: Where a search can end against what follows it: a value ending in a name character, a quote,
#: a tab or an `=`, and a name right after, glued or not (#505's review).
_SEARCH_ENDS = [
    "A_TOKEN=xB_TOKEN=y", "A_TOKEN=x B_TOKEN=y", "A_TOKEN='q'B_TOKEN=y", "A_TOKEN=\tB_TOKEN=y",
    "A_TOKEN=B_TOKEN=", "KEY=" * 9, "A_TOKEN=x" + "_TOKEN=y" * 5, "A_TOKEN=x" + "\nB_KEY=y" * 5,
]  # fmt: skip


@needs_jq
@pytest.mark.parametrize("seed", [505, 506])
def test_the_fallback_writes_exactly_what_it_wrote_before_505(seed: int) -> None:
    # Seeded fuzz: the shipped program, and the same reading 2 to 4 assignments a search with gaps
    # of 0 to 16 characters, so a search ends almost everywhere, all write what one `gsub` search
    # an assignment and one `splits` a record wrote. Nothing it redacts can narrow.
    import fallback_rule

    rng = random.Random(seed)
    lines = (
        "".join(
            json.dumps(
                {
                    "type": "result",
                    "result": "".join(rng.choice(_EVERY_PIECE) for _ in range(rng.randint(0, 60))),
                }
            )
            + "\n"
            for _ in range(1_000)
        )
        + json.dumps({"type": "result", "result": ("A_TOKEN=x " + "y" * 9_000 + "\n") * 3})
        + "\n"
        + "".join(json.dumps({"type": "result", "result": end}) + "\n" for end in _SEARCH_ENDS)
    )

    def run(program: str) -> str:
        jq = shutil.which("jq")
        assert jq
        return subprocess.run(
            [jq, "-R", "-r", program], input=lines, capture_output=True, text=True, check=True
        ).stdout

    expected = run(fallback_rule.BEFORE_JQ)
    assert expected.count("<a redacted value>") > 1_000
    for units, gap in [(2, 0), (3, 2), (4, 16), (fallback_rule.UNITS, fallback_rule.GAP)]:
        assert run(fallback_rule.program_jq(units, gap)) == expected, (units, gap)


def test_the_fallback_is_its_generated_program_byte_for_byte() -> None:
    # The program is spelled three times over (regex, jq string, bash string), so it is generated
    # from the translator's own constants (`tests/fallback_rule.py`), never written by hand: a piece
    # is changed in one place, and the shipped line is held to it here.
    import fallback_rule

    assert fallback_rule.shipped(WAKE_RUNNER.read_text()) == fallback_rule.PROGRAM, (
        "rewrite it with `uv run python tests/fallback_rule.py`"
    )


def test_the_fallback_names_a_credential_by_the_translators_spelling() -> None:
    import fallback_rule
    from basecradle_router.logfmt import CREDENTIAL_NAME, LEAD_OPENERS, REDACTED_VALUE, SCHEME_WORD

    script = _run_stream()
    assert f'\\"{CREDENTIAL_NAME}\\" as \\$n' in script
    marker = REDACTED_VALUE.replace("'", "\\\\u0027")
    assert f'\\"{marker}\\" as \\$r' in script
    # Every piece the value reads is the translator's (#497, #502, #504's review), one spelling.
    program = fallback_rule.PROGRAM_JQ
    assert f"{fallback_rule.CLOSED_PIECE}*+(?:{fallback_rule.A_NAMES_EQ}" in fallback_rule.ITEM
    assert f"(?<={SCHEME_WORD}){fallback_rule.VALUE_GAP}++" in program
    assert fallback_rule.run_char("\t" + LEAD_OPENERS + "=") in fallback_rule.LEAD
    assert all(f"(?<={s})" in program and f"(?<!{s})" in program for s in fallback_rule.SPELLINGS)


# --- what the translator inherits (#538) ---------------------------------------------------------

#: A translator that records the loader names it was started with, then reads the stream through.
ENV_DUMP = """import os, sys
with open(__file__ + ".env", "w") as out:  # argv[1] is claude's pid
    out.write(" ".join(sorted(name for name in os.environ if name.startswith("LD_"))))
for line in sys.stdin:
    pass
"""

#: The fake claude, which first records the loader names it was started with.
CLAUDE_ENV = CLAUDE.replace(
    "import sys\n",
    "import os, sys\n"
    'open(os.path.join(os.path.dirname(sys.argv[0]), "claude.env"), "w").write(\n'
    '    " ".join(sorted(n for n in os.environ if n.startswith("LD_"))))\n',
    1,
)


def test_the_translator_runs_without_the_agents_loader_names_and_claude_keeps_them(
    tmp_path: Path,
) -> None:
    # The loader names the agent's env file set are dropped in the translator's subshell alone:
    # the root-owned program run as the agent loads none of the agent's code, and claude's own
    # environment is what it always was. Inert names, so nothing is preloaded on any platform.
    translator = _helper(tmp_path, "dump.py", ENV_DUMP)
    marked = {**os.environ, "LD_PROOF_MARK": "1", "LD_PROOF_SECOND": "1"}
    done = stream(tmp_path, translator, claude_body=CLAUDE_ENV, env=marked)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "claude.env").read_text() == "LD_PROOF_MARK LD_PROOF_SECOND"
    assert (tmp_path / "dump.py.env").read_text() == ""
