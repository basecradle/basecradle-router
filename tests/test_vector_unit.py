r"""The shipped Vector config's VRL, run by `vector test` (#380, #398).

`ai_scrub` is VRL, and its output is the exact line Better Stack receives, so no Python reading of
the YAML can prove it. This runs the real thing: `vector test` executes the transform over the
fabricated events in every suite under `tests/vector/` and asserts the bytes. It runs every suite
against every host's shipped `vector.yaml`, on the Vector release the boxes run (deploy/README →
`VECTOR_VERSION`), so a VRL behaviour that changed between releases cannot pass here and fail on a
box.

The suites:

* `ai_scrub.yaml` — the redaction every shipped line passes: the literal rules before the prefix
  rules, and the harness's word rule (#398). Python's `re` cannot stand in for it: it has no
  `\p{L}` classes, and the word rule is a closure, so the real engine is the only test.
* `ai_credentials.yaml` — the credential-named assignment rule (#494): every credential-named
  assignment's value, in every field, for every writer, ships as the box's marker, and a
  marker already there passes untouched.
* `ai_writers.yaml` — the writer check (#484): a line under a fleet identifier is kept as it is
  only when its `_UID` is one the `fleet_writers` map lists for that identifier, and is otherwise
  marked `UNVERIFIED uid=<n>` under a renamed identifier.

Every suite runs against the host's shipped file with ONE change: the `fleet_writers` table reads
a map under `tmp_path` instead of `/etc/vector/fleet-writers.csv`, which exists only on a box. That
map is written by the real `deploy/bin/fleet-writers`, from a fabricated registry and account
database, so the generator and the check that reads its output are proven together.

CI installs that release (ci.yml → "Install Vector"), so there the binary is required. A
laptop without it, or with a different release, skips: point `VECTOR_BIN` at the pinned
release to run it locally.

Every run carries the environment the boxes' `vector.service` runs under (#441): from Vector 0.57
a config's placeholders are filled only when `VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION` is
on, and the boxes switch it on with a fixed drop-in. Off, a placeholder loads as its own literal
text and every check here would still pass, so a run without it would prove a load the unit
never performs. Each host's file is also validated as the unit loads it, and a run with a sink
token withheld must fail, so the switch is shown to be live, never assumed.

No network, model or agent: `vector test` runs transforms only, never a source or a sink, and
`vector validate --no-environment` builds the topology without a component or health check. The
one running topology here (the no-warning start, #494) reads stdin and writes to a blackhole.
"""

from __future__ import annotations

import base64
import json
import os
import random
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from conftest import BOX_REDACTED_VALUE
from fleet_writers_box import ACCOUNTS, REGISTRY, fw

REPO = Path(__file__).resolve().parents[1]
README = REPO / "deploy" / "README.md"
CI_WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
HOSTS_DIR = REPO / "deploy" / "hosts"
SUITES = sorted((REPO / "tests" / "vector").glob("*.yaml"))
HOSTS = sorted(p.name for p in HOSTS_DIR.iterdir() if p.is_dir())
#: The table's path line, as every host's vector.yaml carries it exactly once.
MAP_LINE = f'      path: "{fw.MAP}"\n'


def _under_test(host: str, tmp_path: Path) -> Path:
    """The host's shipped vector.yaml, its `fleet_writers` table read from a map under `tmp_path`
    that the real writer built from the fabricated box. Nothing else is changed."""
    found, left_out = fw.rows(REGISTRY, ACCOUNTS.get)
    assert not left_out, left_out
    writers = tmp_path / "fleet-writers.csv"
    writers.write_text(fw.render(found))
    text = (HOSTS_DIR / host / "vector.yaml").read_text()
    assert text.count(MAP_LINE) == 1, f"{host} must read the map from {fw.MAP} exactly once"
    config = tmp_path / "vector.yaml"
    config.write_text(text.replace(MAP_LINE, f'      path: "{writers}"\n'))
    return config


#: The switch the boxes' unit sets, in its drop-in
#: `/etc/systemd/system/vector.service.d/20-env-interpolation.conf`.
INTERPOLATION = "VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION"

#: A fabricated value for every variable a shipped vector.yaml names: every host's Better Stack
#: token, and the Axiom token of ubuntu-1's owner destination (#442). None leaves the process:
#: neither `vector test` nor `vector validate --no-environment` builds a sink.
SINK_TOKENS = {
    "AXIOM_INGEST_TOKEN": "fabricated-axiom-token",
    "BETTERSTACK_AI_SOURCE_TOKEN": "fabricated-test-token",
}


#: The variables each host's unit supplies, declared here rather than read off the file under
#: test: a host's file that starts reading a variable its unit does not carry fails to load on the
#: box, so it must fail here until this contract (and the box) says the unit carries it. Every
#: host's unit carries its Better Stack token; ubuntu-1's also carries its owner's Axiom token,
#: which the NOC places on that box before #442's config may reach it.
UNIT_VARIABLES = {
    "ai.basecradle.com": ["BETTERSTACK_AI_SOURCE_TOKEN"],
    "red.basecradle.com": ["BETTERSTACK_AI_SOURCE_TOKEN"],
    "ubuntu-1.landfill.click": ["AXIOM_INGEST_TOKEN", "BETTERSTACK_AI_SOURCE_TOKEN"],
}


def _named(host: str) -> list[str]:
    """The variables a host's vector.yaml reads."""
    text = (HOSTS_DIR / host / "vector.yaml").read_text()
    return sorted(set(re.findall(r"\$\{(\w+)\}", text)))


def _tokens(host: str) -> dict[str, str]:
    """The variables the host's unit carries, each with its fabricated value."""
    return {name: SINK_TOKENS[name] for name in UNIT_VARIABLES[host]}


def _env(variables: dict[str, str]) -> dict[str, str]:
    """The unit's environment: interpolation on, plus exactly the variables given."""
    return {"PATH": os.environ.get("PATH", ""), "NO_COLOR": "1", INTERPOLATION: "true", **variables}


def _pinned_version() -> str:
    match = re.search(r"^VECTOR_VERSION=(\S+)$", README.read_text(), re.MULTILINE)
    assert match, "deploy/README.md must pin VECTOR_VERSION — the release the boxes install"
    return match.group(1)


def _vector() -> str:
    """The pinned Vector binary; required in CI, a skip anywhere else."""
    binary = os.environ.get("VECTOR_BIN") or shutil.which("vector")
    if binary is None:
        assert not os.environ.get("CI"), "Vector is missing on the CI runner"
        pytest.skip("vector is not installed (set VECTOR_BIN to the pinned release)")
    got = subprocess.run([binary, "--version"], capture_output=True, text=True, check=False)
    pinned = _pinned_version()
    if not got.stdout.startswith(f"vector {pinned} "):
        assert not os.environ.get("CI"), f"CI runs {got.stdout.strip()!r}, not Vector {pinned}"
        pytest.skip(f"{got.stdout.strip()!r} is not the boxes' Vector {pinned}")
    return binary


def test_ci_installs_the_release_the_boxes_run() -> None:
    # The proof below is only as good as the Vector it runs on. A CI pin that drifted from the
    # boxes' would green VRL the box's release rejects, or renders differently.
    pinned = _pinned_version()
    assert f'VECTOR_VERSION: "{pinned}"' in CI_WORKFLOW.read_text()


def test_every_suite_is_run() -> None:
    # The glob below is the whole list: a suite named here and missing from disk, or the scrub's
    # suite renamed out of the glob, would otherwise leave the redaction untested and green.
    assert {suite.name for suite in SUITES} >= {
        "ai_credentials.yaml",
        "ai_scrub.yaml",
        "ai_writers.yaml",
    }


def test_the_readme_recipe_switches_interpolation_on_as_the_unit_does() -> None:
    # The recipe is how a box gets the drop-in; one that drifted from these bytes would install
    # a unit that loads its placeholders as text, and a validate run without the switch would pass
    # it. The NOC's guard reads the drop-in back by these same bytes.
    recipe = README.read_text()
    dropin = "/etc/systemd/system/vector.service.d/20-env-interpolation.conf"
    dropin_step = (
        f"printf '[Service]\\nEnvironment={INTERPOLATION}=true\\n' \\\n  | sudo tee {dropin}"
    )
    assert dropin_step in recipe
    # Every command line in a bash block that runs `vector validate`, however it is indented or
    # wrapped; a comment line naming the command is prose, not a run.
    commands = [
        line.strip()
        for block in re.findall(r"^```bash\n(.*?)^```$", recipe, re.MULTILINE | re.DOTALL)
        for line in block.splitlines()
        if not line.strip().startswith("#")
    ]
    validates = [line for line in commands if "vector validate" in line]
    assert validates, "deploy/README.md must validate the config before starting Vector"
    for line in validates:
        assert f"{INTERPOLATION}=true vector validate" in line, line


def test_the_readme_recipe_verifies_the_package_and_lets_vector_read_the_journal() -> None:
    # Two first-install steps that fail silently when missing (provision-server §5): an
    # unverified .deb installs whatever the download returned, and a `vector` user outside
    # `systemd-journal` reads an empty journal while validate passes and health stays green.
    # (The group is Vector's, never the router daemon's.)
    recipe = README.read_text()
    assert "| sha256sum -c -" in recipe
    assert recipe.index("sha256sum -c -") < recipe.index("sudo apt-get install -y")
    assert "\nsudo usermod -aG systemd-journal vector\n" in recipe


def _validate(
    vector: str, host: str, variables: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [vector, "validate", "--no-environment", str(HOSTS_DIR / host / "vector.yaml")],
        capture_output=True,
        text=True,
        check=False,
        env=_env(variables),
    )


@pytest.mark.parametrize("host", HOSTS)
def test_a_hosts_config_loads_as_the_unit_loads_it(host: str) -> None:
    got = _validate(_vector(), host, _tokens(host))
    assert got.returncode == 0, got.stdout + got.stderr
    assert "Validated" in got.stdout, got.stdout + got.stderr


def test_every_host_declares_its_units_variables() -> None:
    assert set(UNIT_VARIABLES) == set(HOSTS)
    declared = {name for names in UNIT_VARIABLES.values() for name in names}
    assert declared == set(SINK_TOKENS), "SINK_TOKENS must fabricate exactly the declared variables"


@pytest.mark.parametrize("host", HOSTS)
def test_a_hosts_file_reads_exactly_what_its_unit_carries(host: str) -> None:
    # Offline, before Vector: one the file reads and the unit lacks is a load failure on the box;
    # one the unit carries and the file never reads is a stale contract.
    assert _named(host) == UNIT_VARIABLES[host]


@pytest.mark.parametrize(
    ("host", "withheld"), [(host, name) for host in HOSTS for name in UNIT_VARIABLES[host]]
)
def test_interpolation_is_live_in_every_run(host: str, withheld: str) -> None:
    # With interpolation off, a withheld variable loads as its placeholder's text and validates
    # (measured on 0.61.0, #441); so only a refusal here proves the switch above is really on,
    # and that the host's file reads the variable the unit supplies.
    variables = {name: value for name, value in _tokens(host).items() if name != withheld}
    got = _validate(_vector(), host, variables)
    assert got.returncode != 0, got.stdout + got.stderr
    assert f'Missing environment variable in config. name = "{withheld}"' in got.stdout + got.stderr


@pytest.mark.parametrize("suite", SUITES, ids=lambda suite: suite.stem)
@pytest.mark.parametrize("host", HOSTS)
def test_the_shipped_transforms_pass_every_suite(host: str, suite: Path, tmp_path: Path) -> None:
    vector = _vector()
    got = subprocess.run(
        [vector, "test", str(_under_test(host, tmp_path)), str(suite)],
        capture_output=True,
        text=True,
        check=False,
        env=_env(_tokens(host)),
    )
    report = got.stdout + got.stderr
    assert got.returncode == 0, report
    # Every declared test ran and passed: a test Vector silently skipped would pass vacuously.
    declared = re.findall(r'^  - name: "(.+)"$', suite.read_text(), re.MULTILINE)
    assert declared, f"tests/vector/{suite.name} declares no tests"
    for name in declared:
        assert f"test {name} ... passed" in report, f"{name!r} did not pass:\n{report}"


# --- the prefix pass's cost: its compiled size and its time (#423) -------------------------------
#
# The fix for a key glued after a narrow run (#423, the harness's fix for basecradle-harness#858)
# repeats the whole-key alternation once per narrow rule, so the prefix pattern grew about twelve
# times over. Two costs follow, and both are measured on the real engine, never estimated:
#
# * SIZE. VRL compiles a regex literal when the program loads, under the regex engine's default
#   size limit, and a pattern over it is a load error: the transform never runs, and the NOC's
#   pre-install validation refuses the apply. Measured at #423 on Vector 0.56.0: the limit is
#   10,485,760 bytes, 38 copies of the then prefix pattern (ten whole-key alternations) compile
#   and 40 do not, so it was about 1/39 of the limit. #425 took one alternation out (`xai-`'s run
#   became wide), so the shipped pattern is smaller and the headroom only grew. The check
#   asserts that 16 copies still compile, so the shipped pattern stays under 1/16 of it, and
#   that 128 copies fail with the engine's size error, so the check can tell the two apart and
#   never passes vacuously.
# * TIME. The glued alternative's lazy run is what keeps the pass linear; a backtracking engine
#   would be quadratic on a long space-free run. Rust's regex, under VRL, is not, and the
#   check proves it on the shipped program: every adversarial 200,000-character space-free text
#   (the harness's length) is scrubbed in well under the bound, where a quadratic pass would take
#   minutes.

_SIZE_LIMIT_ERROR = "Compiled regex exceeds size limit"
_HEADROOM = 16
_FAR_OVER = 128
_LONG = 200_000
_TIME_BOUND_SECONDS = 10.0


def _scrub_vrl(host: str) -> str:
    """The `ai_scrub` remap's VRL, exactly as the host's vector.yaml ships it."""
    return scrub_vrl_of((HOSTS_DIR / host / "vector.yaml").read_text())


def scrub_vrl_of(text: str) -> str:
    """The `ai_scrub` remap's VRL in a vector.yaml's `text` (a YAML literal block, taken to the
    first line indented less than its own)."""
    component = text.index("\n  ai_scrub:\n")
    start = text.index("    source: |\n", component) + len("    source: |\n")
    lines = []
    for line in text[start:].splitlines():
        if line.strip() and not line.startswith(" " * 6):
            break
        lines.append(line[6:])
    source = "\n".join(lines) + "\n"
    # Never a vacuous slice: the remap's first rule and its last statement are both inside it.
    assert 'del(."_CMDLINE")' in source and source.rstrip().endswith(".dt = del(.timestamp)")
    return source


#: The writer check's opening line in the dedented VRL, and its block's close.
_WRITER_CHECK_OPEN = 'if starts_with(ident, "basecradle-wake-")'


def _without_the_writer_check(source: str) -> str:
    """The scrub with the writer check's one block taken out, for `vector vrl`, which runs a
    program with no enrichment tables and so cannot compile the table lookup. The check is one
    table lookup per line, not a scan of it, so the timing below measures what it always did:
    the redaction. The check itself runs in ai_writers.yaml, on the whole shipped program."""
    start = source.index(_WRITER_CHECK_OPEN)
    assert source.count(_WRITER_CHECK_OPEN) == 1 and source[start - 1] == "\n"
    end = source.index("\n}\n", start) + len("\n}\n")
    cut = source[:start] + source[end:]
    assert '"fleet_writers"' not in cut and '"fleet_writers"' in source[start:end]
    return cut


def _prefix_body(host: str) -> str:
    source = _scrub_vrl(host)
    opener = r"replace_with(scrub_text, r'(?x)(?P<pre>[\s\S]*?)(?:"
    start = source.index(opener + "(?P<before>") + len(opener)
    return source[start : source.index(")') -> |key| {", start)]


def _compile_copies(
    vector: str, tmp_path: Path, body: str, copies: int
) -> subprocess.CompletedProcess[str]:
    # Each copy's captures are renamed, because the regex allows no name twice.
    alternation = "|".join(
        "(?:" + re.sub(r"\(\?P<(\w+)>", rf"(?P<\g<1>_{i}>", body) + ")" for i in range(copies)
    )
    program = tmp_path / f"copies-{copies}.vrl"
    program.write_text(f"replace_with(\"\", r'(?x){alternation}') -> |m| {{ m.string }}\n")
    event = tmp_path / "event.json"
    event.write_text("{}\n")
    return subprocess.run(
        [vector, "vrl", "-q", "-i", str(event), "-p", str(program)],
        capture_output=True,
        text=True,
        check=False,
        env=_env({}),
    )


@pytest.mark.parametrize("host", HOSTS)
def test_the_prefix_pattern_stays_far_under_the_regex_size_limit(host: str, tmp_path: Path) -> None:
    vector = _vector()
    body = _prefix_body(host)
    fits = _compile_copies(vector, tmp_path, body, _HEADROOM)
    assert fits.returncode == 0, fits.stdout + fits.stderr
    over = _compile_copies(vector, tmp_path, body, _FAR_OVER)
    assert over.returncode != 0
    assert _SIZE_LIMIT_ERROR in over.stdout + over.stderr, over.stdout + over.stderr


def _fill(unit: str) -> str:
    return (unit * (_LONG // len(unit) + 1))[:_LONG]


#: Long space-free texts aimed at each rule's run: a narrow run with no glued key, one that keeps
#: nearly starting one, a chain of glued keys, a text of nothing but prefixes, a lowercase word,
#: and the literal rules' own anchors repeated.
_LONG_TEXTS = {
    "narrow run": "hf_" + _fill("Ab3"),
    "near-glued run": "hf_" + _fill("Ab3ghp"),
    "glued chain": _fill("hf_" + "Ab3" * 7 + "ghp_" + "Cd4" * 7),
    "prefixes": _fill("hf_"),
    "lowercase word": "x" + _fill("hf_abcdefghijklmnopqrstughp"),
    "schemes": _fill("http://") + "/heartbeat/",
    "heartbeats": _fill("/heartbeat/"),
    "quotes": _fill('"'),
    "x-api-key": _fill("x-api-key:"),
    "assignments": _fill("api_key=Bearer"),
    "bearers": _fill("Bearer"),
    # The credential-named assignment rule (#494): names back to back, one name of 200,000
    # capitals (quadratic for the canary's own spelling in a backtracking engine), and a value
    # that keeps opening a quote, an escaped quote, a bearer word or a glued one.
    "credential names": _fill("A_TOKEN="),
    "credential capitals": _fill("A") + "_TOKEN=x",
    "credential single quotes": "A_TOKEN=" + _fill("'"),
    "credential escaped quotes": "A_TOKEN=" + _fill('\\"'),
    "credential bearer words": "A_TOKEN=" + _fill("Bearer\t"),
    "credential glued bearers": "A_TOKEN=" + _fill("xbearer"),
    # Values the every-field block's first reading leaves to the gap reading, each read for it
    # within a window (#561): a field of them costs a bounded time.
    "credential gaps after inner names": "A_TOKEN=" + _fill("xB_TOKEN= A_TOKEN="),
    "credential gaps before an open quote": _fill('A_TOKEN=Bearer\n"'),
    "credential runs of scheme words": "A_TOKEN=" + _fill("xBearer\tBearer "),
    # Lead words before a scheme word a tab glues to a value (#502), names behind tabs, and bare
    # names with the one tail (#504).
    "credential lead words": "A_TOKEN=" + _fill("x\t"),
    "credential quoted lead words": "A_TOKEN=" + _fill("'q'\t`a`\t"),
    "credential glued scheme words": "A_TOKEN=" + _fill("x\tBearer "),
    "credential names behind tabs": _fill("A_TOKEN=\t"),
    "credential bare names": _fill("KEY_BASE="),
    "credential names inside a value": "A_TOKEN=" + _fill("x'q'A_TOKEN="),
    "credential substitutions after tabs": "A_TOKEN=" + _fill("${x\t"),
    # The bearer header (#507): tokens that keep opening a quote or a substitution, and runs of
    # middle words, glued, quoted and escaped, in the bearer rule and the two rules that carry it.
    "bearer single quotes": _fill("Bearer '"),
    "bearer double quotes": _fill('Bearer "'),
    "bearer escaped quotes": _fill('Bearer \\"'),
    "bearer substitutions": _fill("Bearer $("),
    "bearer quoted middle words": "Bearer " + _fill('"q"bearer '),
    "bearer escaped middle words": "Bearer " + _fill('\\"Bearer '),
    "bearer open middle words": "Bearer " + _fill("'q'Bearer x\"bearer "),
    "bearer unclosed middle words": "Bearer " + _fill("'q'`Bearer $(\"\tBearer "),
    "x-api-key glued bearers": _fill("x-api-key: KBearer '"),
    "api-key glued bearers": _fill('api_key=KBearer "'),
    "heartbeat glued bearers": _fill("/heartbeat/K9xBearer "),
    # A private key's armor (#573): BEGIN and END lines past `scrub_most` (the pass fails closed
    # before it reads one), and under it, each line's reading in its window: a body to the text's
    # end, header values that hold the next BEGIN line, bodies read back from each END line across
    # gaps of more than one byte, and one BEGIN line followed by END lines under the most.
    "armor begin lines": _fill("-----BEGIN PRIVATE KEY-----"),
    "armor end lines": _fill("-----END PRIVATE KEY-----"),
    "armor one long body": "-----BEGIN PRIVATE KEY-----" + _fill("\nMIIEvQIBADANBgkqhkiG9w0BAQEF"),
    "armor header values": _fill("-----BEGIN PRIVATE KEY-----\nComment: " + "c" * 200),
    "armor bodies read back": _fill(
        " MIIEvQIBADANBgkqhkiG9w0BAQEF" * 6 + "\n-----END PRIVATE KEY-----"
    ),
    "armor end lines after one begin line": "-----BEGIN PRIVATE KEY-----"
    + _fill("\nMIIEvQIBADANBgkqhkiG9w0BAQEF" * 30 + "-----END PRIVATE KEY-----"),
}


@pytest.mark.parametrize("shape", sorted(_LONG_TEXTS))
def test_the_scrub_is_linear_on_a_long_space_free_text(shape: str, tmp_path: Path) -> None:
    vector = _vector()
    program = tmp_path / "scrub.vrl"
    program.write_text(_without_the_writer_check(_scrub_vrl("ai.basecradle.com")))
    event = tmp_path / "event.json"
    # In the message, and in a field of its own, which the every-field block reads (#561).
    line = {"SYSLOG_IDENTIFIER": "nova", "message": _LONG_TEXTS[shape], "NOTE": _LONG_TEXTS[shape]}
    event.write_text(json.dumps(line) + "\n")
    started = time.monotonic()
    got = subprocess.run(
        [vector, "vrl", "-q", "-o", "-i", str(event), "-p", str(program)],
        capture_output=True,
        text=True,
        check=False,
        timeout=_TIME_BOUND_SECONDS * 6,
        env=_env({}),
    )
    elapsed = time.monotonic() - started
    assert got.returncode == 0, got.stdout + got.stderr
    # `vector vrl -o` prints VRL's display of the event, not JSON, so read it as text.
    assert '"message": "[nova] ' in got.stdout, got.stdout[:400]
    assert '"NOTE": ' in got.stdout, got.stdout[:400]
    assert elapsed < _TIME_BOUND_SECONDS, f"{shape}: {elapsed:.1f}s"


# --- what the box's scrub does to a line, over seeded text ---------------------------------------


def _scrub_lines(vector: str, tmp_path: Path, lines: list[str]) -> list[str]:
    """Each line's message after the shipped scrub, its `[identifier] ` prefix taken off."""
    program = tmp_path / "scrub.vrl"
    body = _without_the_writer_check(_scrub_vrl("ai.basecradle.com"))
    program.write_text(body + "encode_base64(.message)\n")
    events = tmp_path / "events.json"
    events.write_text(
        "".join(json.dumps({"SYSLOG_IDENTIFIER": "x", "message": line}) + "\n" for line in lines)
    )
    got = subprocess.run(
        [vector, "vrl", "-q", "-i", str(events), "-p", str(program)],
        capture_output=True,
        text=True,
        check=False,
        env=_env({}),
    )
    assert got.returncode == 0, got.stdout + got.stderr
    out = [base64.b64decode(json.loads(row)).decode() for row in got.stdout.splitlines() if row]
    assert len(out) == len(lines), got.stdout
    assert all(row.startswith("[x] ") for row in out), out
    return [row[len("[x] ") :] for row in out]


def test_a_closed_quoted_value_goes_whatever_came_before_it(tmp_path: Path) -> None:
    # Quote parity is the fleet's reading of a well-formed line, and a foreign line need not be one:
    # a stray `"` earlier (an inch mark, a `'"'` in a traceback, a quote opened on a line above)
    # flips it, and a quoted value then reads as a close. So a double-quoted value closed on its
    # line before a word's end goes whatever the parity, and this holds it independently of the
    # parity model: seeded junk of every kind before it.
    rng = random.Random(1877)
    junk = ['"', "'", '\\"', "\n", '5" wide', "KeyError: '\"'", "a=", " ", "x", "\\", "`"]
    secret = "Fab1catedQuotedSecret"
    lines = [
        "".join(rng.choice(junk) for _ in range(rng.randint(0, 12)))
        + f' X_TOKEN="{secret} value"'
        + rng.choice(["", " next=1", "\n", ",", "}", "\tz"])
        for _ in range(3000)
    ]
    box = _scrub_lines(_vector(), tmp_path, lines)
    leaked = [(line, got) for line, got in zip(lines, box, strict=True) if secret in got]
    assert not leaked, leaked[:5]


# --- a bearer header's token is taken whole, quoted or not (#507) --------------------------------
#
# The fleet's definition (basecradle-harness docs/telemetry.md → Credential Scrubbing, #929): the
# scheme word is `bearer` in any case glued to anything before it; the token is a run of token
# characters, or the whole shell word a quote or substitution opens, or an escaped quote and the
# rest of its word; while the word read as the token ends in `bearer`, the next word is the token.
# Every line below is a bearer header built by that definition, so where its token stands is known
# by construction, and the token is the fabricated secret: it must never ship. Seeded fuzz over
# every context a header reaches the box in, outside a credential-named assignment's value.

_BEARER_SECRET = "eyJFab1catedSig"

#: Words ending in a scheme word: bare in every case, glued to token characters, to a closed
#: quote, a substitution, a bracket, or an escaped quote; and a word whose quoted piece is left
#: open, or closed and followed by one left open, glued before it (#507: the NOC's differential).
_GLUED_SCHEME_WORDS = [
    "Bearer",
    "bearer",
    "BEARER",
    "KBearer",
    "x.Bearer",
    "a=Bearer",
    "abc-bearer",
    '"q"bearer',
    "'q'Bearer",
    "`q`Bearer",
    '\\"Bearer',
    "\\'Bearer",
    "(a)Bearer",
    "$(x)Bearer",
    "[x]Bearer",
]
_OPEN_PIECES = ["'", '"', "`", "$(", "${", "$'", '\\"', "'q'", '"q"', "`q`", '""K)', '$("\t)']
_SCHEME_WORDS = _GLUED_SCHEME_WORDS + [
    first + second + "Bearer" for first in _OPEN_PIECES for second in ["", *_OPEN_PIECES[:3]]
]
_SCHEME_BLANKS = [" ", "\t", "  ", " \t"]

#: The token, holding the secret: bare, in every quote and substitution, escaped, left open,
#: glued after a closing quote, with escapes inside, and with text glued after it.
_TOKENS = [
    _BEARER_SECRET,
    f"{_BEARER_SECRET}==",
    f"'{_BEARER_SECRET}'",
    f'"{_BEARER_SECRET}"',
    f"`{_BEARER_SECRET}`",
    f"$'{_BEARER_SECRET}'",
    f"$({_BEARER_SECRET})",
    "${" + _BEARER_SECRET + "}",
    f'\\"{_BEARER_SECRET}\\"',
    f"\\'{_BEARER_SECRET}",
    f'\\\\"{_BEARER_SECRET}\\\\"',
    f"'a {_BEARER_SECRET} b'",
    f'"a {_BEARER_SECRET} b"',
    f"'{_BEARER_SECRET}",
    f'"{_BEARER_SECRET}',
    f'"x"{_BEARER_SECRET}',
    f"'x'{_BEARER_SECRET}",
    f'"a\\"{_BEARER_SECRET}\\""',
    f"$'a\\'{_BEARER_SECRET}'",
    f'"{_BEARER_SECRET}"next',
]

#: Where a header stands: prose, a header dump, compact JSON, the two literal rules that carry it,
#: and after a heartbeat run, with the scheme word put back or written in its place.
_HEADER_CONTEXTS = [
    "",
    "x",
    "auth: ",
    "Authorization: ",
    '{"auth":"',
    "x-api-key: ",
    '"x-api-key": "',
    "api_key=",
    "?api_key=",
    "https://h.example.com/heartbeat/K9&auth=",
    "https://h.example.com/heartbeat/K9x",
    "uptime.example.com/heartbeat/K9 ",
]

_HEADER_ENDS = ["", " next=1", '"}', "\nnext", " | other", "'", '"']


def _bearer_header(rng: random.Random, contexts: list[str], scheme_words: list[str]) -> str:
    words = [rng.choice(scheme_words) for _ in range(rng.choice([1, 1, 2, 2, 3, 4]))]
    header = rng.choice(contexts) + words[0]
    for word in words[1:]:
        header += rng.choice(_SCHEME_BLANKS) + word
    return header + rng.choice(_SCHEME_BLANKS) + rng.choice(_TOKENS) + rng.choice(_HEADER_ENDS)


def test_no_bearer_header_ships_its_token(tmp_path: Path) -> None:
    rng = random.Random(507)
    lines = [_bearer_header(rng, _HEADER_CONTEXTS, _SCHEME_WORDS) for _ in range(4000)]
    box = _scrub_lines(_vector(), tmp_path, lines)
    leaked = [(line, got) for line, got in zip(lines, box, strict=True) if "Fab1cated" in got]
    assert not leaked, leaked[:5]


#: What the box did not take while its literal rules ran one after another (basecradle-router#510),
#: each closed by the union (#516), with what the box ships now: every rule reads the
#: line as it came.
#:
#: 1. The issue's three reproductions: a credential value ending in a word that the fleet's
#:    definition reads as a scheme word (any word ending in `bearer`). The bearer rule reads every
#:    such word, and the credential value and the header after it are one merged span.
#: 2. A credential value opening with a `,` or a `}`: the wide run reads it.
#: 3. An `x-api-key` header whose value is an `api_key=` assignment with a quoted token: the
#:    assignment rule reads the line as it came, so the header rule no longer takes its label.
#: 4. An `api_key=` value opening with an escaped quote (#515): the value opens at a quote
#:    escaped to any depth.
#: 5. A scheme word glued after a piece the word leaves open: the credential rule pairs that quote
#:    with a later one, the bearer rule opens the token's quote, and the union takes both.
_LIMIT = {
    "A_TOKEN=abc-bearer eyJFab1catedSig.e30.sig next=1": f"A_TOKEN={BOX_REDACTED_VALUE} next=1",
    "A_TOKEN=Bearer x\"q\"bearer 'eyJFab1catedSig' next=1": f"A_TOKEN={BOX_REDACTED_VALUE} next=1",
    "X_API_KEY=(a)Bearer eyJFab1catedSig next=1": f"X_API_KEY={BOX_REDACTED_VALUE} next=1",
    "A_TOKEN=,K9Fab1catedSecret01 next=1": f"A_TOKEN={BOX_REDACTED_VALUE} next=1",
    "x-api-key: api_key=\"K9Fab1catedSecret03' next=1": "x-api-key: [REDACTED] next=1",
    'api_key=\\"K9Fab1catedSecret07\\" next=1': 'apiKey=[REDACTED]\\" next=1',
    "SECRET_KEY_BASE='q''Bearer\t'a eyJFab1catedSig b'": f"SECRET_KEY_BASE={BOX_REDACTED_VALUE}",
    'X_API_KEY="Bearer\t"a eyJFab1catedSig b" next=1': f"X_API_KEY={BOX_REDACTED_VALUE} next=1",
}


def test_the_boxs_former_limits_are_closed(tmp_path: Path) -> None:
    assert _scrub_lines(_vector(), tmp_path, list(_LIMIT)) == list(_LIMIT.values())


@pytest.mark.parametrize("host", HOSTS)
def test_the_shipped_scrub_compiles_without_a_warning(host: str, tmp_path: Path) -> None:
    # A VRL compilation warning fails no check (`vector validate` and `vector test` print none),
    # yet a running Vector logs it on every start, into the box's own journal: noise an operator
    # learns to skim past (basecradle#414). The first deploy of #494 did exactly that with a dead
    # `!` on an infallible call. So every shipped transform runs here as the box runs it, a stdin
    # source in place of journald and a blackhole for the sinks, over one fabricated record, and
    # must start with no warning of any kind. No network: neither component reaches one.
    vector = _vector()
    text = _under_test(host, tmp_path).read_text()
    transforms = text[
        text.index("\ntransforms:\n") + len("\ntransforms:") : text.index("\nsinks:\n")
    ]
    journald_input = 'inputs:\n      - "ai_journald"'
    assert transforms.count(journald_input) == 1
    config = tmp_path / "running.yaml"
    config.write_text(
        f'data_dir: "{tmp_path}"\n'
        + text[text.index("enrichment_tables:") : text.index("\nsources:\n")]
        + '\nsources:\n  stdin_in:\n    type: "stdin"\n    decoding:\n      codec: "json"\n'
        + "transforms:"
        + transforms.replace(journald_input, 'inputs:\n      - "stdin_in"')
        + '\nsinks:\n  out:\n    type: "blackhole"\n    inputs: ["ai_scrub"]\n'
        + "    print_interval_secs: 0\n"
    )
    record = {"SYSLOG_IDENTIFIER": "basecradle-router", "_UID": "999", "message": "started"}
    got = subprocess.run(
        [vector, "--config", str(config)],
        input=json.dumps(record) + "\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=_env({}),
    )
    report = got.stdout + got.stderr
    assert got.returncode == 0, report
    assert "Vector has started" in report, report
    assert "warning[" not in report and " WARN " not in report, report
