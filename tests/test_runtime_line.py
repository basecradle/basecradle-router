"""The line between the two runtimes, held from the router's side (basecradle-router#602).

``constitution.md`` → The Ecosystem → *Two runtimes, one router*: the BaseCradle Harness and the
Claude Code Harness are separate products, neither one's code powers, configures or is a
dependency of the other, the BaseCradle Router runs both, and every repository guards its own side
of the line in its own CI. The router's side is two facts, and each test here fails when one is
crossed:

1. Nothing in this repository imports the BaseCradle Harness's package or depends on it.
2. A builder's wake launches ``claude`` and the router's own code, and nothing else.

Cast: Nova Digital (``nova``, AI) captains basecradle-python. No network, no model, no agent.
"""

import ast
import re
import subprocess
from pathlib import Path

from basecradle_router.models import Agent, Event, EventKind, IssueRef, Recipient
from basecradle_router.wake import wake_command

REPO = Path(__file__).resolve().parents[1]

#: The BaseCradle Harness's import name. Never imported here, so it is only ever a string.
HARNESS_MODULE = "basecradle_harness"

#: Its distribution name in any spelling packaging accepts (PEP 503 treats ``-``, ``_`` and ``.``
#: alike, and case not at all).
HARNESS_DISTRIBUTION = re.compile(r"basecradle[-_.]+harness", re.IGNORECASE)

#: A first line that runs the file under Python: the rule `lint-python-scripts.sh` discovers by.
PYTHON_SHEBANG = re.compile(r"^#!.*[^A-Za-z0-9_]python[0-9.]*([^A-Za-z0-9_.]|$)")


def _python_files() -> list[Path]:
    """Every Python file in the working tree that git would carry: tracked, or new and not ignored.

    New files count, so a crossing is caught before it is committed, and the ignored ones
    (``.venv`` above all) are someone else's code.
    """
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=REPO,
        capture_output=True,
        check=True,
    ).stdout.decode()
    found = []
    for name in filter(None, listed.split("\0")):
        path = REPO / name
        if not path.is_file():
            continue  # deleted in the working tree but still in the index
        if path.suffix == ".py":
            found.append(path)
            continue
        with path.open("rb") as handle:
            first = handle.readline(256).decode(errors="replace")
        if PYTHON_SHEBANG.match(first):
            found.append(path)
    return found


def _imported(node: ast.AST) -> list[str]:
    """The modules ``node`` imports: by statement, or by name through ``__import__`` or
    ``importlib.import_module`` called with a literal."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        return [node.module] if node.level == 0 and node.module else []
    if (
        isinstance(node, ast.Call)
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "__import__")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "import_module")
        )
    ):
        return [node.args[0].value]
    return []


def _imports_harness(tree: ast.AST) -> list[int]:
    """The lines in ``tree`` that import the BaseCradle Harness's package."""
    return [
        node.lineno
        for node in ast.walk(tree)
        if any(module.split(".")[0] == HARNESS_MODULE for module in _imported(node))
    ]


def test_the_file_scan_finds_the_routers_own_python() -> None:
    # A scan that finds nothing passes everything. These four are the package, the builder's
    # translator (Python with no `.py`), the tests, and this file.
    found = {path.relative_to(REPO).as_posix() for path in _python_files()}
    assert {
        "src/basecradle_router/wake.py",
        "src/basecradle_router/claude_stream.py",
        "deploy/bin/claude-stream-translate",
        "tests/test_runtime_line.py",
    } <= found


def test_no_python_file_imports_the_basecradle_harness() -> None:
    crossings = [
        f"{path.relative_to(REPO)}:{line}"
        for path in _python_files()
        for line in _imports_harness(ast.parse(path.read_bytes(), filename=str(path)))
    ]
    assert crossings == [], (
        f"these lines import {HARNESS_MODULE}, the BaseCradle Harness's code, and the router "
        f"may not run on it (constitution.md → Two runtimes, one router): {crossings}"
    )


def test_no_dependency_on_the_basecradle_harness_package() -> None:
    # pyproject.toml is what is declared, uv.lock what is resolved, transitive dependencies and
    # a git or path source included, and what the box's `uv sync --locked` installs.
    for name in ("pyproject.toml", "uv.lock"):
        text = (REPO / name).read_text()
        named = [
            f"{name}:{number}: {line.strip()}"
            for number, line in enumerate(text.splitlines(), 1)
            if HARNESS_DISTRIBUTION.search(line)
        ]
        assert named == [], (
            "the router may not depend on the BaseCradle Harness "
            f"(constitution.md → Two runtimes, one router): {named}"
        )


def test_a_builders_wake_command_is_claude() -> None:
    nova = Agent(
        key="basecradle/basecradle-python",
        os_user="nova",
        clone_path="/home/nova/basecradle-python",
        bot_slug="basecradle-python-ai",
    )
    url = "https://github.com/basecradle/basecradle-python/issues/42"
    event = Event(
        source="github",
        kind=EventKind.HANDOFF,
        recipient=Recipient(by="repo", value=nova.key),
        wake_arg=f"Cross-repo handoff: work {url}",
        delivery_id="0192f3a4-5b6c-7d8e-9f01-23456789abcd",
        origin=IssueRef(repo=nova.key, number=42, url=url, title="Mirror the wire-shape change"),
    )
    assert wake_command(nova, event) == ("claude", "-p", event.wake_arg)


def test_wake_runner_launches_a_builder_on_claude_and_the_routers_own_translator() -> None:
    # The root-owned wrapper is where a builder's wake is actually launched: its `github)` branch
    # resolves every program the wake runs. Those are claude, and the router's translator with
    # the three tools it runs on (python3 to run it, jq and cat to keep the reply if it dies).
    runner = (REPO / "deploy" / "bin" / "wake-runner").read_text()
    branch = re.search(r"^github\)\n(.*?)^harness\)\n", runner, re.MULTILINE | re.DOTALL)
    assert branch, "wake-runner has no `github)` branch ahead of its `harness)` one"
    resolved = set(re.findall(r"command -v (\S+?)\)", branch.group(1)))
    assert resolved == {"claude", "python3", "jq", "cat"}
    assert not HARNESS_DISTRIBUTION.search(branch.group(1))
    assert re.search(
        r"^STREAM_TRANSLATE=/opt/basecradle-router/bin/claude-stream-translate$",
        runner,
        re.MULTILINE,
    )


def test_the_translator_loads_only_the_routers_own_modules() -> None:
    # It refuses every import but these (its package has no search path), so this list is
    # the whole of the code a builder's wake runs beside claude.
    translator = (REPO / "deploy" / "bin" / "claude-stream-translate").read_text()
    assert re.search(r'^APP_SRC = "/opt/basecradle-router/app/src"$', translator, re.MULTILINE)
    assert re.search(r'^PACKAGE = "basecradle_router"$', translator, re.MULTILINE)
    modules = re.search(r"^MODULES = \(([^)]*)\)$", translator, re.MULTILINE)
    assert modules, "claude-stream-translate has no MODULES tuple"
    for name in re.findall(r'"([^"]+)"', modules.group(1)):
        assert (REPO / "src" / "basecradle_router" / f"{name}.py").is_file(), name
