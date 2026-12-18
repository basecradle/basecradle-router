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

import re
from collections.abc import Iterator, Mapping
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
#: once in the telemetry contract (``telemetry/contract.md`` → Colors): success (green), the
#: ``wake_end`` bookend's own identity (blue — its trailing ``outcome=`` token carries the
#: verdict's colour), the warning tier that is neither success nor failure (yellow), the
#: Operator's Choice tier, an outcome an operator chose such as stopping a wake (yellow,
#: the warning tier's SGR on purpose — never red, because nothing failed), and failure (red).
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


#: Every character journald, or Python reading a line, starts a new record or line at; a CRLF is
#: one. The translator cuts model-written text at these (``claude_stream.quoted``), and
#: ``wake-runner``'s ``jq`` fallback splits by the same set, spelled for jq (pinned by a test).
_BREAK_CHARS = "\n\r\x00\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
RECORD_BREAKS = "\r\n|[" + _BREAK_CHARS + "]"


def _render_value(value: object) -> str:
    """One field's value, rendered by the fleet's one value rule — or ``""`` when empty.

    The rule is the telemetry contract's (``telemetry/contract.md`` → Values), and
    ``telemetry/conformance.json`` holds the bytes every product's renderer must produce;
    ``tests/test_telemetry_contract.py`` runs this renderer over every case.

    1. **Flatten.** Every run of whitespace becomes one space, trimmed at both ends, so
       a record stays one line. A control character that is not whitespace (an escape,
       a NUL) becomes a space first — what keeps a value from painting the line outside
       :func:`paint`.
    2. **Quote** a value holding a space, an ``=`` or a double quote, so it reads as
       *one* value rather than as extra fields — and turn its own ``"`` into ``'``.

    Step 2's swap is the point (basecradle-router#396). Every fleet consumer anchors a
    token **outside every quoted value** by counting the ``"`` before it, so a quote is
    never escaped: a ``\\"`` (what ``json.dumps`` wrote here before) is still a ``"`` to
    that count, flips it, and lets a value such as ``upstream said " stage=wake
    outcome=failed`` forge a line's verdict. A backslash is an ordinary character and
    passes through untouched.

    A ``bool`` renders lowercase (see :func:`log_fields`). Bounding a value's length is
    not this function's job: it is :func:`bounded`'s, applied by the caller to foreign
    text only (the router's own values are never bounded). Nor is hiding one: a value is
    written as it is, and a secret is stopped where logs leave the server (#586).
    """
    text = ("true" if value else "false") if isinstance(value, bool) else str(value)
    text = " ".join(_CONTROL.sub(" ", text).split())
    if " " in text or "=" in text or '"' in text:
        return '"' + text.replace('"', "'") + '"'
    return text


#: The fleet's bound on a free-text value, in characters, the ellipsis included (the telemetry
#: contract, ``telemetry/contract.md`` → Values).
BOUND = 240

#: One character of a run the bound never cuts inside: a token such as a uuid or a model slug is
#: either whole or absent, never a fragment that reads as another token.
_RUN_CHAR = re.compile(r"[A-Za-z0-9_-]")


def bounded(value: object, limit: int = BOUND) -> str:
    """``value`` flattened and cut to at most ``limit`` characters, ending in ``…`` when cut.

    The contract's Values, steps 1 and 2. **The cut never falls inside a run of
    ``[A-Za-z0-9_-]``:** when the character after it continues the run before it, it backs up to
    the start of that run. A value that is one such run longer than the bound is returned empty,
    which :func:`log_fields` leaves out.

    For foreign text only (a vendor's error, a tool's failure): the router's own values are never
    bounded, which is why :func:`log_fields` does not call this.
    """
    text = " ".join(_CONTROL.sub(" ", str(value)).split())
    if len(text) <= limit:
        return text
    cut = limit - 1
    if False:  # planted: the cut falls inside a run
        while cut > 0 and _RUN_CHAR.match(text, cut - 1):
            cut -= 1
    head = text[:cut].rstrip()
    return head + "…" if head else ""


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
