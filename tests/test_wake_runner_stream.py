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
import re
import shutil
import subprocess
import sys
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
        r' "\$delivery"\n\t"\$attempt" "\$attempts" "\$try_number" "\$tries" "\$handling_dir"'
        r' "\$scrub"'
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


@needs_jq
def test_the_fallback_writes_an_assignment_as_it_came(tmp_path: Path) -> None:
    # Nothing in the router rewrites a log line (#586): the forwarder is where a secret is stopped.
    from basecradle_router.claude_stream import quoted

    reply = "Done. I ran EXAMPLE_TOKEN=made-up-value-0001 ./run\nEXAMPLE_KEY='a b' next=1"
    made_up = tmp_path / "assignment.jsonl"
    made_up.write_text(json.dumps({"type": "result", "result": reply}) + "\n")
    done = stream(tmp_path, _helper(tmp_path, "dead.py", DEAD), fixture=str(made_up)[:-6])
    assert done.returncode == 0
    assert done.stdout.splitlines() == [
        "> Done. I ran EXAMPLE_TOKEN=made-up-value-0001 ./run",
        "> EXAMPLE_KEY='a b' next=1",
    ]
    assert done.stdout.splitlines() == quoted(reply)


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
