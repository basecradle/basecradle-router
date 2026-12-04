"""The harness's own scrub, read out of its published wheel, for the differential (#516).

Run by an interpreter the harness supports (it needs Python 3.11 or later; the router runs on
3.10), never imported by the router's tests:

    python tests/harness_scrub.py <wheel> <sha256>  < lines.json  > readings.json

It reads a JSON list of texts on stdin and writes one JSON object: `scrub`, every text through
the harness's `scrub` (all its rules, as a harness record carries them), and `credentials`, every
text through its `redact_credentials` (the credential-named rule alone, the print site's peer).
With `--spans` after the two arguments it writes, for each text, what each of the harness's rules
takes on its own, which the differential's table reads to say which rule a difference is in.

The wheel's bytes must hash to `sha256` before anything in it runs. Only two modules of it run,
`_redaction` (the harness's scrub since its rules moved out of `_observability`) and the one
sibling it imports, `_secret`, served from the verified zip with the package's data files beside
them: `_redaction` reads its rules from `data/secret-shapes.json` through `importlib.resources`,
and the loader answers that the documented way, with a resource reader over the same verified zip.
The package's `__init__` (which imports every adapter and the platform SDK) is never executed, and
nothing is installed. So the harness is a pinned, verified input to the suite and never a
dependency of the router: it is not in `uv.lock`, and nothing here reaches the box (`uv sync
--locked` installs the development group there).

Standard library only, so it runs under any interpreter with no environment of its own. It reads
with its environment emptied (`main`): the harness's `scrub` also blanks the value of every
credential-named environment variable (`_value_spans`), and a reading that changed with the machine
running it would be no pin.
"""

from __future__ import annotations

import hashlib
import importlib.abc
import importlib.machinery
import importlib.resources.abc
import importlib.util
import io
import json
import os
import sys
import types
import zipfile

PACKAGE = "basecradle_harness"


class _WheelModules(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Serves `basecradle_harness` as an empty package and its top-level modules from one verified
    wheel, nothing else (the NOC's loader for the same wheel, `harness_price._WheelModules`), and
    the package's data files through `get_resource_reader`, the loader's documented answer to
    `importlib.resources.files`."""

    def __init__(self, wheel: zipfile.ZipFile) -> None:
        self._wheel = wheel
        self._names = set(wheel.namelist())

    def _member(self, fullname: str) -> str | None:
        if fullname == PACKAGE:
            return ""
        head, _, tail = fullname.partition(".")
        if head != PACKAGE or not tail or "." in tail:
            return None
        member = f"{PACKAGE}/{tail}.py"
        return member if member in self._names else None

    def find_spec(
        self, fullname: str, path: object = None, target: object = None
    ) -> importlib.machinery.ModuleSpec | None:
        member = self._member(fullname)
        if member is None:
            return None
        return importlib.util.spec_from_loader(fullname, self, is_package=member == "")

    def get_resource_reader(self, fullname: str) -> importlib.resources.abc.TraversableResources:
        """The package's files, read out of the verified zip (`_WheelResources`)."""
        return _WheelResources(self._wheel)

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> None:
        return None

    def exec_module(self, module: types.ModuleType) -> None:
        member = self._member(module.__name__)
        if not member:
            module.__path__ = []
            return
        module.__file__ = f"<{member} from the verified wheel>"
        source = self._wheel.read(member).decode("utf-8")
        exec(compile(source, module.__file__, "exec"), module.__dict__)  # noqa: S102


class _WheelResources(importlib.resources.abc.TraversableResources):
    """`basecradle_harness`'s files as the verified zip holds them: what `importlib.resources`
    serves `_redaction` when it reads `data/secret-shapes.json`."""

    def __init__(self, wheel: zipfile.ZipFile) -> None:
        self._wheel = wheel

    def files(self) -> zipfile.Path:
        return zipfile.Path(self._wheel, f"{PACKAGE}/")


def load(wheel_path: str, sha256: str) -> types.ModuleType:
    """The harness's `_redaction`, from the wheel at `wheel_path` once its bytes hash to
    `sha256`."""
    with open(wheel_path, "rb") as handle:
        body = handle.read()
    got = hashlib.sha256(body).hexdigest()
    if got != sha256:
        raise SystemExit(f"{wheel_path} hashes to {got}, not the pinned {sha256}")
    wheel = zipfile.ZipFile(io.BytesIO(body))  # the bytes just verified, never the path again
    sys.meta_path.insert(0, _WheelModules(wheel))
    return importlib.import_module(f"{PACKAGE}._redaction")


def rule_spans(redaction: types.ModuleType, text: str) -> dict[str, list[list[int]]]:
    """What each of the harness's rules takes of `text` on its own: the spans `scrub` merges
    (`_redaction._spans`, in its order) and the two readings it adds over them (`_added`: a
    private key's armor, and a credential's quoted value read across lines). These are the module's
    private names at the pinned release, so a harness roll that renames one fails here, loudly.

    The agent's configured secrets (`_value_spans`) are not a rule here: `main` empties the
    environment first, so there are none."""
    r = redaction
    values: set[int] = set()
    credential = []
    for _, start, end in r._assignments(text):
        values.add(start)
        if end > start:
            credential.append((start, end))
    spans = {
        "credential": credential,
        "heartbeat": [r._heartbeat_span(m) for m in r._HEARTBEAT_RUN.finditer(text)],
        "x-api-key": list(r._literal_spans(r._X_API_KEY, text, values)),
        "query": list(r._literal_spans(r._QUERY, text, values)),
        "api_key": list(r._literal_spans(r._API_KEY, text, values)),
        "quoted-x-api-key": list(r._whole_value_spans(r._QUOTED_X_API_KEY, text, values)),
        "quoted-api_key": list(r._whole_value_spans(r._QUOTED_API_KEY, text, values)),
        "expanded-api_key": list(r._whole_value_spans(r._EXPANDED_API_KEY, text, values)),
        "member": list(r._member_spans(text)),
        "bearer": list(r._bearer_spans(text)),
        "prefix": [m.span() for m in r._PREFIX_RULES.finditer(text) if not r._is_word(m)],
        "armor": list(r._armor_spans(text)),
        "quoted": list(r._quoted_spans(text, values)),
    }
    return {name: [list(span) for span in found] for name, found in spans.items()}


def main() -> None:
    if len(sys.argv) not in (3, 4) or sys.argv[3:] not in ([], ["--spans"]):
        raise SystemExit("usage: harness_scrub.py <wheel> <sha256> [--spans]")
    wheel_path, sha256 = sys.argv[1], sys.argv[2]
    os.environ.clear()  # no configured secret: the harness's reading of the text alone
    redaction = load(wheel_path, sha256)
    texts = json.load(sys.stdin)
    if sys.argv[3:] == ["--spans"]:
        json.dump([rule_spans(redaction, text) for text in texts], sys.stdout)
        return
    json.dump(
        {
            "scrub": [redaction.scrub(text) for text in texts],
            "credentials": [redaction.redact_credentials(text) for text in texts],
        },
        sys.stdout,
    )


if __name__ == "__main__":
    main()
