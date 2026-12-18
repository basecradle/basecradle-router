"""The wake-runner hands a wake its attempt (#527) and its quick try (#533), run for real.

The router retries a wake that exited 75 at about 1, 5 and 30 minutes, and tells each wake
which attempt it is, so the last one can say so on its timeline. On the home server that
crosses ``sudo`` as ``--attempt <n>/<of>``, and the agent script, after the privilege drop,
exports it as ``BASECRADLE_WAKE_ATTEMPT`` and ``BASECRADLE_WAKE_ATTEMPTS``. Inside one attempt
it runs any other failure again at once, and tells each wake which of those quick tries it is
the same way: ``--try <n>/<of>``, exported as ``BASECRADLE_WAKE_TRY`` and
``BASECRADLE_WAKE_TRIES``.

These run the EXACT shipped agent script, extracted from ``deploy/bin/wake-runner``, in a
clean bash as an unprivileged stand-in for the agent, with ``env`` as the wake's binary: what
it prints is the environment the wake would have had. Cast: Nova Digital (``nova``).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from basecradle_router.handling import HANDLING_DIR
from basecradle_router.wake import (
    ATTEMPT_ENV,
    ATTEMPTS_ENV,
    DELIVERY_ID_ENV,
    HANDLING_DIR_ENV,
    TRIES_ENV,
    TRY_ENV,
)

WAKE_RUNNER = Path(__file__).resolve().parents[1] / "deploy" / "bin" / "wake-runner"
DELIVERY = "0192f3a4-5b6c-7d8e-9f01-23456789abcd"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")


def _agent_script() -> str:
    match = re.search(r"^AGENT_SCRIPT='\n(.*?)\n'$", WAKE_RUNNER.read_text(), re.S | re.M)
    assert match, "AGENT_SCRIPT not found"
    return match.group(1)


def _wake_env(
    tmp_path: Path,
    attempt: str,
    attempts: str,
    agent_env: str = "",
    *,
    try_number: str = "",
    tries: str = "",
    delivery: str = DELIVERY,
    handling_dir: str = "",
) -> dict[str, str]:
    home = tmp_path / "home"
    (home / ".config" / "basecradle").mkdir(parents=True)
    (home / ".config" / "basecradle" / "agent.env").write_text(agent_env)
    clone = tmp_path / "clone"
    clone.mkdir()
    proc = subprocess.run(
        ["bash", "-c", _agent_script(), "wake-runner", str(clone), delivery, attempt, attempts]
        + [
            try_number,
            tries,
            handling_dir,
            "",
            "",
            "",
            "",
            "",
            shutil.which("env") or "/usr/bin/env",
            "-0",
        ],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(home)},
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return dict(pair.split("=", 1) for pair in proc.stdout.split("\0") if "=" in pair)


def test_the_wake_is_told_its_attempt_and_the_router_wins(tmp_path: Path) -> None:
    # A stale value left in agent.env never stands: the router's is exported after it.
    env = _wake_env(tmp_path, "2", "4", agent_env=f"{ATTEMPT_ENV}=9\n{ATTEMPTS_ENV}=9\n")
    assert env[ATTEMPT_ENV] == "2"
    assert env[ATTEMPTS_ENV] == "4"
    assert env[DELIVERY_ID_ENV] == DELIVERY


def test_without_an_attempt_neither_variable_is_set(tmp_path: Path) -> None:
    env = _wake_env(tmp_path, "", "")
    assert ATTEMPT_ENV not in env and ATTEMPTS_ENV not in env
    assert env[DELIVERY_ID_ENV] == DELIVERY


def test_the_flag_is_parsed_strictly_and_refused_beside_a_probe() -> None:
    # The parse runs as root on the box, past the EUID check, so it is pinned as written:
    # two bounded integers, the first never past the second, and never on a probe.
    text = WAKE_RUNNER.read_text()
    assert "[[ $2 =~ ^([1-9][0-9]{0,2})/([1-9][0-9]{0,2})$ ]] ||" in text
    assert (
        '((attempt <= attempts)) || die "refusing: --attempt $2 is past its last attempt"' in text
    )
    assert '[[ -z $attempt ]] || die "refusing: --probe takes no --attempt"' in text
    assert re.match(r"^([1-9][0-9]{0,2})/([1-9][0-9]{0,2})$", "2/4")
    for bad in ("0/4", "2", "2/4/6", "-1/4", "1000/1000", "2/ 4", "2/4\n"):
        assert not re.fullmatch(r"([1-9][0-9]{0,2})/([1-9][0-9]{0,2})", bad), bad


# --- the quick try (#533) -----------------------------------------------------------------


def test_the_wake_is_told_its_quick_try_and_the_router_wins(tmp_path: Path) -> None:
    env = _wake_env(
        tmp_path,
        "1",
        "4",
        agent_env=f"{TRY_ENV}=9\n{TRIES_ENV}=9\n",
        try_number="2",
        tries="3",
    )
    assert env[TRY_ENV] == "2" and env[TRIES_ENV] == "3"
    # The two pairs are separate positions: neither is read as the other.
    assert env[ATTEMPT_ENV] == "1" and env[ATTEMPTS_ENV] == "4"


def test_a_probes_one_try_reaches_it_beside_no_attempt(tmp_path: Path) -> None:
    env = _wake_env(tmp_path, "", "", try_number="1", tries="1")
    assert env[TRY_ENV] == "1" and env[TRIES_ENV] == "1"
    assert ATTEMPT_ENV not in env and ATTEMPTS_ENV not in env


def test_without_a_try_neither_try_variable_is_set(tmp_path: Path) -> None:
    # An older router sends none: the harness then reads "no try follows", never a guess.
    env = _wake_env(tmp_path, "2", "4")
    assert TRY_ENV not in env and TRIES_ENV not in env
    assert env[ATTEMPT_ENV] == "2"


def test_the_try_flag_is_parsed_strictly_and_a_probe_takes_only_one_of_one() -> None:
    text = WAKE_RUNNER.read_text()
    block = re.search(r"\t--try\)\n(.*?)\n\t\t;;\n", text, re.S)
    assert block, "the --try case is gone"
    assert "[[ $2 =~ ^([1-9][0-9]{0,2})/([1-9][0-9]{0,2})$ ]] ||" in block.group(1)
    assert '((try_number <= tries)) || die "refusing: --try $2 is past its last try"' in (
        block.group(1)
    )
    assert "[[ -z $try_number || $try_number/$tries == 1/1 ]] ||" in text
    assert 'die "refusing: --probe takes only --try 1/1"' in text
    # Handed to the agent script in its own two positions, after the attempt's.
    assert '"$attempt" "$attempts" "$try_number" "$tries" "$handling_dir" "$scrub"' in text


# --- a stale value in agent.env never stands in for the router's none (#605) ---------------


def test_a_stale_delivery_attempt_or_try_in_agent_env_is_unset_when_the_router_sends_none(
    tmp_path: Path,
) -> None:
    # The builder's translator stamps every line with BASECRADLE_DELIVERY_ID: a leftover would
    # put this run's spend under another delivery's id.
    stale = "".join(
        f"{name}={value}\n"
        for name, value in (
            (DELIVERY_ID_ENV, "0192f3a4-5b6c-7d8e-9f01-0000000001d0"),
            (ATTEMPT_ENV, "3"),
            (ATTEMPTS_ENV, "4"),
            (TRY_ENV, "2"),
            (TRIES_ENV, "3"),
        )
    )
    env = _wake_env(tmp_path, "", "", agent_env=stale, delivery="")
    assert not {DELIVERY_ID_ENV, ATTEMPT_ENV, ATTEMPTS_ENV, TRY_ENV, TRIES_ENV} & set(env)


# --- where the handling instructions are kept (#609) ----------------------------------------------


def test_the_wake_is_told_the_handling_directory_and_the_router_wins(tmp_path: Path) -> None:
    env = _wake_env(
        tmp_path,
        "2",
        "4",
        agent_env=f"{HANDLING_DIR_ENV}=/home/nova/mine\n",
        try_number="1",
        tries="3",
        handling_dir=HANDLING_DIR,
    )
    assert env[HANDLING_DIR_ENV] == HANDLING_DIR
    assert env[ATTEMPT_ENV] == "2" and env[TRY_ENV] == "1"


def test_a_wake_with_no_handling_directory_has_none_set(tmp_path: Path) -> None:
    env = _wake_env(tmp_path, "1", "4", agent_env=f"{HANDLING_DIR_ENV}=/home/nova/mine\n")
    assert HANDLING_DIR_ENV not in env


def test_only_a_basecradle_harness_agents_real_wake_is_given_the_directory() -> None:
    text = WAKE_RUNNER.read_text()
    harness = re.search(r"^harness\)\n(.*?)^\t;;\n", text, re.S | re.M)
    assert harness
    assert "[[ -n $probe ]] || handling_dir=$HANDLING_DIR/$user\n" in harness.group(1)
    # Cleared with the other flags, set there, and nowhere else: never from the caller's argv.
    assert re.findall(r"\bhandling_dir=\S*", text) == [
        'handling_dir=""',
        "handling_dir=$HANDLING_DIR/$user",
    ]
