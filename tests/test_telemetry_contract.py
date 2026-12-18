"""The router's checks on `telemetry/contract.md`, the capital's page this repository carries byte
for byte (basecradle#864, #605): the rows of the page's *Keeping This Page True* → *The Checks That
Catch It* that run in each product's CI.

1. The shared lines the router writes are exactly the rows that name the router as a writer under
   *Who Uses Each Line*, and the router reads no other product's line, so no row names it as a
   reader. What the router writes is read off its code, never off a list kept beside it: a row
   whose head the code spells is a row the router writes or reads.
2. Every line only the router uses is in the router's documentation (`docs/log-lines.md`), and
   takes no name from the contract.
3. The router's one renderer, `logfmt`, produces the exact bytes of every case in
   `telemetry/conformance.json`.

The capital's own check is `test/lib/telemetry_contract_test.rb` there; the NOC's is its
`tests/test_telemetry_contract.py`. This takes their shape.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
from pathlib import Path

import pytest

from basecradle_router.logfmt import _render_value, bounded, log_fields

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "telemetry" / "contract.md"
CONFORMANCE = ROOT / "telemetry" / "conformance.json"
OWN_PAGE = ROOT / "docs" / "log-lines.md"
SELF = "router"

#: Where the router's code writes into the fleet's log: the daemon, the programs it installs, and
#: the forwarder's edge it ships. Tests and documentation are not code.
CODE = ("src/**/*.py", "deploy/bin/*", "deploy/*.sh", "deploy/hosts/*/vector.yaml")


# --- reading the two pages ----------------------------------------------------------------------


def _section(text: str, title: str) -> str:
    found = re.search(rf"^##+ {re.escape(title)}\n.*?(?=^## |\Z)", text, re.M | re.S)
    assert found, f"no section {title}"
    return found.group(0)


def _rows() -> dict[str, tuple[list[str], list[str]]]:
    """*Who Uses Each Line*: line → (writers, readers), parsed as the capital's own check does."""
    table = _section(PAGE.read_text(), "Who Uses Each Line")
    rows = re.findall(r"^\| `([^`]+)` \| ([^|]*?) ?\| ?([^|]*?) ?\|$", table, re.M)
    out = {line: (w.split(", ") if w else [], r.split(", ") if r else []) for line, w, r in rows}
    assert len(out) == len(rows) >= 15, "a row of Who Uses Each Line does not parse"
    return out


def _named(by_writer: bool) -> set[str]:
    return {line for line, (w, r) in _rows().items() if SELF in (w if by_writer else r)}


def _own_table(title: str) -> dict[str, str]:
    """A table of the router's page: each line its first cell names → the rest of its row."""
    out: dict[str, str] = {}
    for first, rest in re.findall(
        r"^\| ([^|]+) \| (.+) \|$", _section(OWN_PAGE.read_text(), title), re.M
    ):
        for line in re.findall(r"`([^`]+)`", first):
            out[line] = rest
    return out


def _own_lines() -> set[str]:
    """The lines the router's page defines as its own: every `event=` line under its heading."""
    return set(_own_table("The Router's `event=` Lines"))


def _words(line: str) -> str:
    """A row's line as a writer spells it: a placeholder such as `<n>` is not on the line."""
    return re.sub(r"<[^>]+>$", "", line)


# --- reading the router's code ------------------------------------------------------------------


def _code_files() -> list[Path]:
    tracked = subprocess.run(
        ["git", "ls-files", *CODE], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    return [ROOT / path for path in tracked if (ROOT / path).is_file()]


def _is_python(path: Path, text: str) -> bool:
    return path.suffix == ".py" or text.startswith("#!/usr/bin/python3")


def _code_strings(path: Path) -> list[str]:
    """A file's code, as a writer spells a line: a Python file's string constants, its docstrings
    left out, and the head each call of the one renderer opens with (`log_fields(stage=…)` writes
    `stage=`); any other file's lines that are not comments."""
    text = path.read_text()
    if not _is_python(path, text):
        return [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    tree = ast.parse(text)
    docs = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            out.append(node.value)
        elif (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", getattr(node.func, "attr", "")) == "log_fields"
            and node.keywords
            and node.keywords[0].arg
        ):
            out.append(f"{node.keywords[0].arg}=")
    return out


def _event_names(path: Path) -> set[str]:
    """Every `event=` line a file writes: spelled whole (`"event=wake_retry"`), handed to a
    renderer as `event="wake_stop_done"`, or a bookend's phase (`_bookend(…, "wake_start")`)."""
    names = {n for s in _code_strings(path) for n in re.findall(r"event=([a-z_]+)", s)}
    text = path.read_text()
    if _is_python(path, text):
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call):
                continue
            for keyword in node.keywords:
                if keyword.arg == "event" and isinstance(keyword.value, ast.Constant):
                    names.add(str(keyword.value.value))
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name == "_bookend" and len(node.args) >= 3:
                phase = node.args[2]
                if isinstance(phase, ast.Constant) and isinstance(phase.value, str):
                    names.add(phase.value)
    return names


def _spells(strings: list[str], line: str) -> bool:
    """Whether code spells a row's line where a record could carry it: at a string's start, or
    after a space, a quote or an opening bracket, and never as part of a longer word."""
    words = _words(line)
    tail = "" if words.endswith(("=", " ")) else r"(?![\w-])"
    pattern = re.compile(r"(?:^|[\s\"'(\[{>])" + re.escape(words) + tail)
    return any(pattern.search(s) for s in strings)


def _rows_in_code() -> dict[str, set[str]]:
    """Each row of the contract the router's code spells, with the files that spell it."""
    rows = _rows()
    out: dict[str, set[str]] = {}
    for path in _code_files():
        strings = _code_strings(path)
        events = _event_names(path)
        for line in rows:
            found = (
                line.removeprefix("event=") in events
                if line.startswith("event=")
                else _spells(strings, line)
            )
            if found:
                out.setdefault(line, set()).add(str(path.relative_to(ROOT)))
    return out


def _events_in_code() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for path in _code_files():
        for name in _event_names(path):
            out.setdefault(f"event={name}", set()).add(str(path.relative_to(ROOT)))
    return out


# --- 1. the router's rows -------------------------------------------------------------------------


def test_the_contract_copy_is_present_and_names_the_router() -> None:
    assert PAGE.is_file() and CONFORMANCE.is_file()
    assert _named(by_writer=True)


def test_the_rows_that_name_the_router_are_exactly_the_shared_lines_its_code_writes() -> None:
    """Both ways: a row naming the router that nothing here writes any more (a line that stopped
    being shared), and a shared line the code writes or reads that its row does not name the
    router for (a line that became shared, or a new reader of another product's line)."""
    spelled = _rows_in_code()
    assert set(spelled) == _named(by_writer=True), {
        "spelled, not named": {k: sorted(v) for k, v in spelled.items() if k not in _named(True)},
        "named, not spelled": sorted(_named(True) - set(spelled)),
    }


def test_the_router_reads_no_other_products_line() -> None:
    """The router's half of *Read By*: no row names it, because nothing here matches another
    product's line. A reader added later lands in the check above, as a row it spells."""
    assert _named(by_writer=False) == set()


def test_the_router_page_names_exactly_the_shared_lines_and_where_each_is_written() -> None:
    table = _own_table("What the Router Writes That Is Shared")
    assert set(table) == _named(by_writer=True)
    spelled = _rows_in_code()
    for line, written_by in table.items():
        files = re.findall(r"`((?:src|deploy)/[\w./<>-]+)`", written_by)
        assert files, line
        for name in files:
            if "<fqdn>" in name:
                assert any(re.fullmatch(name.replace("<fqdn>", "[^/]+"), f) for f in spelled[line])
            else:
                assert (ROOT / name).is_file(), name
                assert name in spelled[line] or name.startswith("deploy/bin/"), (line, name)


# --- 2. the router's own lines --------------------------------------------------------------------


def test_every_event_line_only_the_router_writes_is_on_its_own_page() -> None:
    """Every `event=` line the code writes is a contract row or a row of the router's page, and
    the page names no line the code does not write: no undocumented line, and none gone stale."""
    written = set(_events_in_code())
    shared = {line for line in _rows() if line.startswith("event=")}
    assert written - shared == _own_lines(), {
        "written, not documented": sorted(written - shared - _own_lines()),
        "documented, not written": sorted(_own_lines() - written),
    }


def test_no_line_of_the_routers_own_takes_a_name_from_the_contract() -> None:
    assert _own_lines() & set(_rows()) == set()
    heads = {_words(line).rstrip("= ").removeprefix("event=") for line in _rows()}
    for line in _own_lines():
        assert line.removeprefix("event=").replace("_", " ") not in heads, line


def test_the_wake_environment_on_the_page_is_what_the_router_sets() -> None:
    from basecradle_router import wake

    documented = set(_own_table("The Environment of a Wake"))
    assert documented == {
        wake.DELIVERY_ID_ENV,
        wake.ATTEMPT_ENV,
        wake.ATTEMPTS_ENV,
        wake.TRY_ENV,
        wake.TRIES_ENV,
        wake.HANDLING_DIR_ENV,
    }
    runner = (ROOT / "deploy" / "bin" / "wake-runner").read_text()
    exported = set(re.findall(r"^\s*export (BASECRADLE_[A-Z_]+)=", runner, re.M))
    exported |= set(re.findall(r" (BASECRADLE_[A-Z_]+)=\"\$2\"", runner))
    assert exported == documented


# --- 3. the router's renderer ---------------------------------------------------------------------


def _cases() -> list[dict]:
    cases = json.loads(CONFORMANCE.read_text())["cases"]
    assert len(cases) >= 40
    assert {c["kind"] for c in cases} == {"value", "foreign", "line"}
    assert len({c["name"] for c in cases}) == len(cases)
    return cases


def _render(case: dict) -> str:
    """One case through the router's renderer: a value as `log_fields` renders it, foreign text
    bounded first, as every site that writes another's text does, and a line as its pairs."""
    if case["kind"] == "value":
        return _render_value(case["input"])
    if case["kind"] == "foreign":
        return _render_value(bounded(case["input"]))
    return log_fields(**dict(case["input"]))


@pytest.mark.parametrize("case", _cases(), ids=lambda case: case["name"])
def test_the_renderer_produces_the_exact_bytes_of_every_conformance_case(case: dict) -> None:
    assert _render(case) == case["expected"]
