"""The route contract: what every event-source module must implement.

A route owns exactly one source's specifics — verify its signature, normalize
its payload into a core :class:`~basecradle_router.models.Event`. The core
pipeline depends only on this protocol, so adding a source is implementing one
route, never forking the daemon.
"""

from __future__ import annotations

import hmac
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from hashlib import sha256
from typing import Any, Protocol, runtime_checkable

from basecradle_router.logfmt import log_fields
from basecradle_router.models import Event
from basecradle_router.secret import Secret

HMAC_SHA256_PREFIX = "sha256="

logger = logging.getLogger("basecradle_router.routes")


class RouteError(Exception):
    """Base for route-layer failures."""


class SignatureError(RouteError):
    """The request signature was missing or did not match the secret."""


class PayloadError(RouteError):
    """The payload was structurally malformed and could not be parsed."""


class UntrustedSenderError(RouteError):
    """A verified webhook asked for a wake, but its actor is not a trusted fleet member.

    Distinct from :class:`PayloadError` (which means *malformed*): the payload is
    well-formed and genuinely from the source, but the actor who triggered it
    (e.g. who applied the ``handoff`` label) is not on the route's allow-list.
    Defense-in-depth behind the source's own permission model — the core records
    it as a *rejection* and no agent is woken.
    """


@dataclass(frozen=True, slots=True)
class InboundRequest:
    """A transport-neutral inbound webhook: the raw body and its headers.

    The HTTP server builds this from the live request; routes operate only on it,
    so signature/normalize logic is testable with no real transport.
    """

    headers: Mapping[str, str]
    body: bytes

    def header(self, name: str) -> str | None:
        """Case-insensitive header lookup (HTTP header names are case-insensitive)."""
        target = name.lower()
        for key, value in self.headers.items():
            if key.lower() == target:
                return value
        return None


def verify_hmac_sha256(request: InboundRequest, secret: Secret | None, *, header: str) -> None:
    """Raise :class:`SignatureError` unless ``request`` carries a valid signature.

    The shared signature boundary for every HMAC-signed source (GitHub's
    ``X-Hub-Signature-256``, BaseCradle's ``X-BaseCradle-Signature``): both sign
    the **raw** request body with HMAC-SHA256 under a per-route shared secret and
    deliver the digest as ``sha256=<hexdigest>``. Valid means a present, correctly
    prefixed header whose digest equals the HMAC of the exact body bytes under
    ``secret``; the comparison is constant-time. One audited implementation keeps
    every route's security boundary identical and impossible to subtly diverge.

    It is also the one place a route's key is read in the clear: ``secret`` is
    revealed inside the HMAC expression and bound to no name, so no frame on the
    verify path holds the plaintext (basecradle-router#317).

    ``None`` — no key at all — never verifies. The core passes ``None`` only to a route
    that declared it needs no route-wide secret (:func:`route_requires_secret`), and boot
    refuses every other route without one, so this is unreachable on a daemon that
    started; it is here so that if that ever stops holding, the boundary fails closed
    rather than computing a digest under some stand-in key.
    """
    if secret is None:
        raise SignatureError(f"no signing key is configured to verify {header}")
    provided = request.header(header)
    if provided is None:
        raise SignatureError(f"missing {header} header")
    if not provided.startswith(HMAC_SHA256_PREFIX):
        raise SignatureError(f"malformed {header}: expected '{HMAC_SHA256_PREFIX}<hexdigest>'")

    digest = hmac.new(secret.reveal().encode("utf-8"), request.body, sha256).hexdigest()
    expected = HMAC_SHA256_PREFIX + digest

    # Compare as bytes: hmac.compare_digest raises TypeError on a str with
    # non-ASCII chars, and the header value is attacker-controlled.
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("ascii")):
        raise SignatureError(f"{header} does not match the request body")


def parse_json_object(body: bytes) -> dict[str, Any]:
    """Decode a webhook body into a JSON object, or raise :class:`PayloadError`.

    The shared body-parse boundary every JSON source uses, so a malformed body is
    a uniform, well-described :class:`PayloadError` (a 400) rather than a per-route
    re-implementation that could drift in its error shape.

    **Every way the decoder can refuse a body is a** :class:`PayloadError`, not only a
    decode error (basecradle-router#433). Three ordinary bodies break ``json.loads``
    without a :class:`json.JSONDecodeError`: an integer longer than the interpreter's
    digit limit (4300 digits by default, about 4.3 KB) raises a plain
    :class:`ValueError`; bytes that are not UTF-8 raise :class:`UnicodeDecodeError`,
    also a ``ValueError``; and deep nesting raises :class:`RecursionError`, which is not
    a ``ValueError`` at all. Each used to escape this boundary into the core's
    last-resort handler, which records ``stage=route outcome=failed`` and answers
    ``200``: a validly signed delivery was acknowledged and dropped, and GitHub never
    redelivers a ``200``. Raised here, inside ``normalize``, each is a ``stage=normalize
    outcome=rejected`` and a ``400``, like any other malformed body.

    Those three get their own message, naming the class, rather than "not valid JSON":
    a long integer or a deep nesting *is* valid JSON, refused only by the interpreter's
    limit, so an operator should look there and not at the sender's serializer.
    """
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise PayloadError(f"body is not valid JSON: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        raise PayloadError(
            f"body could not be decoded as JSON ({type(exc).__name__}): {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise PayloadError("webhook body must be a JSON object")
    return data


def parse_timestamp(value: object) -> datetime | None:
    """A source's ISO-8601 timestamp (``2026-09-19T03:14:07Z``) as an aware datetime.

    The shared reader for the moment a route stamps on
    :attr:`~basecradle_router.models.Event.occurred_at` — github's and the platform's
    timestamps are the same shape, so one parse means the two routes cannot disagree
    about what a time says.

    ``None`` for anything absent, unparseable, or without a zone — never a guess, and
    never an exception: an unparseable time only means the event is not collapsed (and,
    on github, the observation not recorded), which is the router's behaviour before
    either existed. The ``Z`` is spelled out as ``+00:00`` because
    :meth:`datetime.fromisoformat` only reads it from Python 3.11, and this package
    supports 3.10.
    """
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


class DeliveryDecision(Enum):
    """What the router decided to do with one *verified* inbound delivery.

    ``WOKE`` and ``IGNORED`` are the two **quiet** outcomes a route chooses between in
    ``normalize`` — the pair that used to be indistinguishable in the logs
    (basecradle-router#91): a deliberate ignore looked byte-identical to an event class
    silently falling on the floor, so a dead ``task.activated`` capability read as
    healthy until a human poked it. ``WOKE`` means the delivery was classified
    actionable and dispatched to the wake path (the server answers ``202``);
    ``IGNORED`` means it was well-formed but deliberately not actionable (the server
    answers ``200``). Loud outcomes — a bad signature, a malformed payload, an
    untrusted sender — are *rejections* the pipeline already logs at ``WARNING`` with
    their cause, so they are deliberately not part of this quiet set.

    ``COALESCED`` and ``DROPPED`` are the core's **later** word on a delivery the route
    classified ``WOKE`` — decided when it reaches the front of its agent's queue, not
    when it arrives (basecradle-router#272). ``COALESCED``: a successful wake of the same
    agent on the same stream already covered it (the line names that wake's delivery as
    ``into=``).
    ``DROPPED``: its route says the work it asked for has ended — the issue was closed,
    say — so no session is launched for it (the line carries ``reason=``).
    ``DISCARDED``: an operator threw it away while it waited — paused at a wake lock or
    scheduled for a retry — with ``discard-wakes`` (#570; the line carries
    ``reason=operator``, the operator's words in ``detail=``, and ``by=``). Each is its own
    line, so a delivery's whole fate reads off ``delivery=<id>``: one ``woke``, then at most
    one of these.
    """

    WOKE = "woke"
    IGNORED = "ignored"
    COALESCED = "coalesced"
    DROPPED = "dropped"
    DISCARDED = "discarded"


def log_delivery_decision(
    source: str,
    event_type: str | None,
    decision: DeliveryDecision,
    *,
    recipient: str | None = None,
    delivery: str | None = None,
    **detail: object,
) -> None:
    """Emit the one uniform, structured line recording a delivery's ignore-vs-act fate.

    One format for every route, so an operator (or a metric scraper over the logs)
    can answer *"did this event type wake an agent or get ignored, and for whom?"*
    from observability alone — the signal the silent ``task.activated`` drop lacked
    (basecradle-router#91). It is the **route** that emits the first one, because only
    the route knows its source's ``event_type`` for a delivery it chose to ignore (the
    core never learns the source's vocabulary); the core emits its later word on a
    ``WOKE`` delivery (``COALESCED``/``DROPPED``) with the ``event_type`` the route
    stamped on the :class:`~basecradle_router.models.Event`. The format is centralized
    here so the contract cannot drift route-to-route, or route-to-core. ``recipient``
    is logged when the route already knows it — the actionable path, where the body is
    parsed — and left ``<unknown>`` for an ignore that short-circuits before parsing, because
    the load-bearing field for spotting a silently-dropped *class* is the
    ``event_type``, not the per-delivery recipient (deliveries are already
    per-recipient). ``decision`` is the *router's* dispatch choice, not the wake's
    eventual exit code: a ``WOKE`` whose later resolve/wake fails is recorded
    loudly and separately by the pipeline.

    ``delivery`` is the source's per-delivery id, read from a *header* — so unlike
    ``recipient`` the route knows it even for an ignore that never parses the body,
    and it is logged on **every** decision line (basecradle-router#170). It is the
    same key the pipeline's stage lines carry, so ``delivery=<id>`` selects one
    delivery's whole trip — route decision, every stage, and the wake — out of a
    Live Tail of interleaved concurrent deliveries.

    ``detail`` is appended after the fixed prefix, as ``key=value``: the core's later
    decisions say *why* — ``into=`` for a coalesce, ``reason=`` for a drop — while the
    five leading keys stay in the same place on every decision line, whoever emits it.
    """
    logger.info(
        "event=delivery_decision %s",
        log_fields(
            source=source,
            event_type=event_type or "<none>",
            decision=decision.value,
            recipient=recipient or "<unknown>",
            delivery=delivery or "<unknown>",
            **detail,
        ),
    )


@runtime_checkable
class Route(Protocol):
    """One event source's module. ``name`` is the source key the registry uses.

    ``recipient_kind`` is the :attr:`~basecradle_router.models.Recipient.by` tag
    this route stamps on the events it normalizes — ``"repo"``, ``"recipient_uuid"``,
    or whatever a future source resolves by. It is declared here, on the route, so
    that asking *"can any enabled route reach this agent?"* stays a question the
    core can answer without naming a single source: the wake-edge claims emitter
    (:mod:`basecradle_router.claims`) reads it off the registry rather than
    carrying a hard-coded source→agent-kind map, which would have made adding a
    route touch the emitter. Adding a source is still implementing one route.

    ``synthetic`` says whether this route carries **manufactured** deliveries — a
    probe the fleet fires at itself — rather than real traffic. It is declared for
    the same reason ``recipient_kind`` is: the emitter must be able to leave a
    synthetic route out of an agent's *production* wake edges without knowing any
    route's name, or a probe would inflate ``edge_count`` and green the parked
    builder it exists to expose (basecradle-router#208). Every route states its own
    answer explicitly — there is no default, so the registry's ``isinstance`` gate
    rejects a route that forgot to, and no source can be synthetic by accident or
    real by omission.

    ``max_body_bytes`` is the largest request body this source can legitimately send,
    and the server reads no further (basecradle-router#427). The webhook path is
    unauthenticated until ``verify`` runs, and ``verify`` needs the whole body, so the
    body is the one thing a caller can make the daemon hold before it knows who the
    caller is. The route knows its source's payloads; the core does not, so the route
    states the bound and the core enforces it from the path alone, before a byte is
    read. Required, with no default, for the reason ``synthetic`` is: a default large
    enough for every source is the unbounded read this exists to end, and one small
    enough to matter would silently refuse a source's real deliveries.
    """

    name: str
    recipient_kind: str
    synthetic: bool
    max_body_bytes: int

    def verify(self, request: InboundRequest, secret: Secret | None) -> None:
        """Raise :class:`SignatureError` if the request is unsigned or tampered.

        ``secret`` is the route-wide signing secret from ``router.env``, or ``None`` when
        the box holds none — which boot allows only for a route that declared it needs
        none (see :func:`route_requires_secret`).
        """
        ...

    def normalize(self, request: InboundRequest) -> Event | None:
        """Normalize the payload into an :class:`Event`.

        Return ``None`` when the request is well-formed but not actionable (e.g. a
        non-handoff webhook) — that is an ignore, not an error. Raise
        :class:`PayloadError` only when the payload is malformed.
        """
        ...

    # A route MAY also define ``boot_summary() -> str``: a ``key=value`` run naming
    # the source-specific configuration it booted with, logged once beside the
    # startup banner (see :func:`route_boot_summary`). Deliberately *not* a member of
    # this protocol — it is optional, and a required member would make every route
    # implement one to satisfy the registry's ``isinstance`` gate whether it has
    # anything to say or not.
    #
    # A route MAY likewise define ``recheck(event) -> str | None``: asked at dispatch,
    # when a queued delivery reaches the front of its agent's queue, whether the work
    # it asked for still stands — ``None`` to wake, or a short reason to drop it (see
    # :func:`route_recheck`). Optional for the same reason.
    #
    # A route MAY likewise define ``warm() -> None``: run once at startup, before the
    # daemon accepts a delivery, to rebuild whatever per-source memory a restart emptied
    # (see :func:`route_warm`). Optional for the same reason.
    #
    # A route MAY likewise define ``requires_route_secret: bool``: whether, as configured,
    # it verifies anything with the route-wide secret the core holds for it. Absent means
    # yes — every route but one needs it — so only a route whose own config can retire
    # that secret says otherwise (see :func:`route_requires_secret`).


def route_boot_summary(route: object) -> str | None:
    """``route``'s own ``key=value`` boot statement, or ``None`` if it makes none.

    The banner states the *core's* config (routes, dedup, breaker, sha), which by
    construction cannot name a source-specific setting without the core learning a
    source's vocabulary. But some of those settings are exactly the kind that must be
    stated at boot rather than discovered mid-incident — the basecradle route's shared
    signing fallback is a security control whose *absence* and whose *presence* produce
    identical traffic once every agent is keyed, so nothing else in the log can
    distinguish "retired" from "we forgot to retire it".

    Read by duck-typing rather than through the :class:`Route` protocol so a route with
    nothing to say implements nothing, and a route that returns a blank summary is
    treated as having none.
    """
    summary = getattr(route, "boot_summary", None)
    if not callable(summary):
        return None
    text = summary()
    return text if isinstance(text, str) and text.strip() else None


def route_requires_secret(route: object) -> bool:
    """Whether ``route``, as configured, needs the route-wide secret the core holds for it.

    The core demands ``BASECRADLE_ROUTER_<ROUTE>_WEBHOOK_SECRET`` for an enabled route
    because that is the key it hands the route to verify with. But whether the route will
    ever *read* it is the route's own business: the basecradle route verifies each
    recipient under its own Integration Signing Key and consults the route-wide value only
    while its shared fallback is armed (#337). Once the fallback is retired the value can
    verify nothing, and demanding it anyway made every new host mint a secret for no
    purpose and carry it in a 0600 file forever. So the route states the answer, the core
    asks without learning why, and adding a route still touches only that route.

    Read by duck-typing, like :func:`route_boot_summary`, and **fails toward requiring**:
    an absent member, or one that is not literally ``False``, means the secret is needed —
    so no route can stop being demanded a key by accident.
    """
    return getattr(route, "requires_route_secret", True) is not False


def route_recheck(route: object, event: Event) -> str | None:
    """Why ``route`` says ``event`` should no longer wake anyone, or ``None`` to wake.

    The dispatch-time question only a source can answer (basecradle-router#272): a
    delivery can wait minutes behind its agent's running wake, and the work it asked
    for can end in that time — a github handoff issue closed, its ``handoff`` label
    removed. The core owns *when* to ask (the moment the delivery reaches the front of
    the queue) and never learns what an issue is; the route owns the answer.

    Read by duck-typing, like :func:`route_boot_summary`, so a route with nothing to
    re-check implements nothing — and its wakes run exactly as they always did. A
    blank answer is no answer.
    """
    recheck = getattr(route, "recheck", None)
    if not callable(recheck):
        return None
    reason = recheck(event)
    return reason if isinstance(reason, str) and reason.strip() else None


def route_warm(route: object) -> None:
    """Run ``route``'s startup warm-up, if it has one. Never raises.

    A route whose memory a restart empties — the github route's ledger of open handoff
    issues (basecradle-router#370) — rebuilds it here, before the first delivery, because
    nothing would otherwise refill it until that source happened to deliver again. The
    core owns *when* (the lifespan startup) and never learns what is warmed; the route
    owns *what*.

    Read by duck-typing, like :func:`route_boot_summary`, so a route with nothing to warm
    implements nothing. A warm-up is a convenience, never a precondition: one that raises
    is logged with its traceback and the daemon starts anyway.
    """
    warm = getattr(route, "warm", None)
    if not callable(warm):
        return
    try:
        warm()
    except Exception:  # noqa: BLE001 — a warm-up must never stop the daemon
        logger.error(
            "event=route_warm status=error %s",
            log_fields(source=getattr(route, "name", "?")),
            exc_info=True,
        )
