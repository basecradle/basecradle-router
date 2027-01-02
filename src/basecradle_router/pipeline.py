"""The source-agnostic core pipeline: the stages, in order, tied together.

One inbound webhook flows through fixed stages — **verify → normalize → resolve
→ lock → wake** — and the core knows nothing about any specific source: it asks
the registry for the route, and the route owns the GitHub-specific parts. Adding
a source never touches this file.

The stages split at the wake into a fast :meth:`Pipeline.accept` half
(route → verify → normalize → resolve — no subprocess, milliseconds) and a slow
:meth:`Pipeline.execute` half (lock → wake — a minutes-long ``claude``
subprocess). This is what lets the server *fast-ack*: answer the webhook from the
accept half and run the wake in the background. :meth:`Pipeline.handle` is simply
``accept`` then ``execute`` — the synchronous whole, unchanged for callers that
want it (the offline tests).

Every stage records a structured :class:`StageRecord` (the router's own log; the
*agent* reports separately by commenting on the issue). A non-handoff event
short-circuits cleanly as ``IGNORED``; a bad signature or malformed payload is
``REJECTED``; a stage that errors is ``FAILED`` and logged — the daemon never
crashes on one bad event.

**Every stage line is key=value, and carries the delivery id from the moment the
core knows it** (basecradle-router#170). Before that the trailing detail was one
bare positional value — ``stage=wake outcome=ok exit 0`` — which named neither the
agent nor the delivery, so two concurrent wakes interleaved ambiguously in Live
Tail and no line could be joined to any other. Now the delivery id (known from
``normalize`` onward) and the agent's slug (from ``resolve`` onward) ride as named
keys on every line that follows, so ``delivery=<id>`` selects one delivery's whole
trip through the router — and, because the wake child is handed the same id in its
environment (:data:`~basecradle_router.wake.DELIVERY_ID_ENV`), through the agent's
own journal too.

**And every line about a wake names the source that asked for it** (``source=``,
basecradle-router#222, a founder order). The router's own probe traverses this exact
path, so its wakes land on the same ``stage=wake`` lines a real handoff does — and
those lines are what a log-metric extractor lifts a per-wake metric from. Extraction
lifts only *low-cardinality* keys, so the probe's one previous marker — a ``probe-``
prefix typed into the high-cardinality ``delivery=`` id — was dropped on the floor,
and every duration chart and wake-rate alert built on the resulting metric silently
mixed the fleet's own test traffic with its real work. ``source=`` is the route the
delivery arrived on, said as a label: ``source=probe`` is the fleet probing itself,
anything else is traffic something outside it actually sent. Three properties are
deliberate:

- **It is the router's own existing vocabulary, carried through rather than invented.**
  The value is :attr:`~basecradle_router.models.Event.source` — the same string the
  fast half's stage lines already log, the same one the routes layer's
  ``event=delivery_decision`` line already logs, and the same one the evidence store
  records as ``route`` beside every outcome. The slow half was the only half that had
  dropped it; this restores it, so one key spans a delivery's whole trip and no
  surface can drift from another.
- **The kind marker is a field, never a prefix inside another field.** A delivery id
  identifies one delivery; typing a class into it makes a high-cardinality join key
  carry a low-cardinality fact that extraction cannot see, which is how the mixing
  went unnoticed. Whether a wake was manufactured is answered by ``source``, and by
  the route's own :attr:`~basecradle_router.routes.base.Route.synthetic` declaration
  behind it — never by reading characters off an id.
- **It is on every line of the slow half, not only the happy one.** A refused probe
  and a failed probe pollute a wake-failure count exactly as a successful one pollutes
  a duration chart, so the key rides in :func:`_who` alongside ``agent`` and
  ``delivery`` — which means a gate added later carries it by construction rather
  than by remembering to.

The key is deliberately *not* ``origin``: an :class:`~basecradle_router.models.Event`
already has one, meaning something else entirely (the issue the agent reports back on).

**A wake is bracketed for the human watching it** — ``event=wake_start`` before the
first attempt, ``event=wake_end`` when it resolves (basecradle-router#228, a founder
decision). The router used to be *silent at launch*: its first word about a wake was
the ``stage=wake`` line minutes later, at completion, so a Live Tail could not
distinguish an agent hard at work from an agent that was never woken at all — the
exact green-while-absent shape this repo exists to instrument against. The pair is
the human lifecycle surface and the ``stage=`` records are the pipeline machinery
serving :class:`StageRecord` and the status API; both stay, the same two-surface split
Rails draws between its ``Started``/``Completed`` request lines and its instrumentation
events. See :meth:`Pipeline._wake` for the two properties that make the bracket
trustworthy — it always closes, and both halves carry one field prefix.

**Colour is presentation the journal adds, and stops there.** The fleet ANSI palette
(:mod:`basecradle_router.logfmt`, @origin 2026-08-17) paints the verdict tokens as the
line is handed to the logger — green for ``outcome=ok``, red for ``outcome=failed`` —
around the *whole* ``key=value`` token, so every substring search still matches. It
never enters a :class:`StageRecord` or a status payload: those carry the data, the
journal line carries the data *and* its colour, and the two can never disagree about a
value.

**The pipeline ends at the wake — the router never merges.** Auto-merge of a
captain's own green PR (constitution → Earned Autonomy) is performed by **GitHub
native auto-merge**: during its wake the agent opens its PR and runs
``gh pr merge --auto --squash`` under its *own* bot identity, so the platform
merges the instant required checks pass. The router holds no GitHub credential by
design (the wake-runner sources each agent's ``agent.env`` only after the
privilege drop; the crown-jewels box carries no standing token), so a router-side
merger would have meant concentrating a merge-capable token there — declined in
favour of letting the platform do, for free and under the captain's identity,
exactly what a green-only merge policy would have. See issue #38 for the decision
and rationale.
"""

from __future__ import annotations

import logging
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

from basecradle_router.breaker import BREAKER_OPEN, WakeRateBreaker
from basecradle_router.coalesce import WakeCoverage
from basecradle_router.concurrency import (
    AgentLocks,
    RetryExhausted,
    TransientError,
    with_retry,
)
from basecradle_router.config import Config, ConfigError
from basecradle_router.control import check_reason, check_slug
from basecradle_router.dedup import DUPLICATE_DELIVERY, DeliveryDeduper
from basecradle_router.evidence import EvidenceStore, RefusalGate
from basecradle_router.handling import HandlingStore
from basecradle_router.logfmt import active_synthetic_origin, log_fields, paint
from basecradle_router.models import Agent, Event
from basecradle_router.resolve import resolve_agent
from basecradle_router.retry import Dispatch, RetrySchedule, Scheduled, WaitingDelivery
from basecradle_router.routes import (
    UNROUTED,
    DeliveryDecision,
    InboundRequest,
    PayloadError,
    Route,
    RouteRegistry,
    SignatureError,
    UnknownRouteError,
    UntrustedSenderError,
    log_delivery_decision,
    route_recheck,
    route_requires_secret,
)
from basecradle_router.secret import Secret
from basecradle_router.synthetic import SyntheticMarks
from basecradle_router.wake import (
    WakeAttempt,
    WakeError,
    Waker,
    WakeResult,
    WakeStopped,
    WakeTempFailed,
    WakeTry,
)
from basecradle_router.wakelock import WakeLockDecision, WakeLockGuard

logger = logging.getLogger("basecradle_router.pipeline")


def _seconds(elapsed: float) -> str:
    """A wall-clock duration as a log value: ``23.1s``."""
    return f"{elapsed:.1f}s"


def _utcnow() -> datetime:
    """The router's wall clock, UTC-aware — what a wake's start is compared on."""
    return datetime.now(timezone.utc)


def _instant(at: datetime | None) -> str | None:
    """A moment as a log value: ISO-8601 UTC, ``Z``-suffixed like the sources spell it."""
    if at is None:
        return None
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _lock_instant(value: str) -> str | None:
    """A lock's ``expires_at`` (the guard's ISO-8601 rendering) in the line's own spelling."""
    if not value:
        return None
    try:
        return _instant(datetime.fromisoformat(value))
    except ValueError:
        return value


def _why_held(decision: WakeLockDecision) -> dict[str, object]:
    """Why a wake waits at a wake lock: the verdict as a slug, and what the lock said.

    One mapping for the stage line and the ``event=wake_paused`` line beside it. ``reason`` is
    the telemetry contract's slug, never the guard's sentence; ``detail`` says what is wrong
    with a lock that cannot be parsed.
    """
    return {
        "reason": decision.code,
        "lock_reason": decision.lock_reason,
        "expires_at": _lock_instant(decision.expires_at),
        "detail": decision.reason,
    }


def _who(agent: Agent, event: Event) -> dict[str, object]:
    """The keys every line of the slow half carries: which delivery, which agent, which source.

    ``source`` is the route the delivery arrived on
    (:attr:`~basecradle_router.models.Event.source`) — the low-cardinality label a
    log-metric extractor can lift, and the one that says whether a wake was the fleet's
    own probe (``source=probe``) or real traffic (basecradle-router#222). The fast half
    has carried it all along; it rides *here* so the slow half carries it too, beside
    the identity keys rather than spelled onto each wake line, which means every line
    the slow half emits — the gates' refusals and the wake's failures as much as its
    successes — carries it, and a gate added later cannot forget to. See the module
    docstring for why the key is ``source`` and not ``origin``.

    ``agent`` is the OS-user slug (:attr:`~basecradle_router.models.Agent.harness_key`),
    deliberately not the registry key: it is the same slug the wake's *own* journal
    entries are tagged with (``basecradle-wake-<slug>``), so it is what makes the
    router's half of a wake and the agent's half joinable.

    **Ordered for the human reading the line, not the query reading the key**
    (basecradle-router#228, a founder decision): ``delivery`` first, then ``agent``,
    then ``source``. The order was labels-first before, on the reasoning that a query
    groups by the closed-set keys and joins on the unbounded id — but a query addresses
    a key *by name*, and no consumer of these lines has ever cared where in the line a
    key sits. A person tailing the journal does: the delivery id is the thing they copy
    to follow one wake through the router and on into the agent's own journal, so it
    leads, and the identity narrows from there. One order across every line this half
    emits — the wake bookends, ``wake_retry``, and each ``stage=`` line from ``lock``
    on, gates included — because a prefix that reads the same on every line is what
    makes an interleaved Live Tail scannable at all. (The wake-lock guard's and the
    breaker's own ``event=wake_refused`` lines are a different surface: they are handed
    a slug, never an event, so they carry no ``delivery``/``source`` to order.)

    ``timeline`` follows, for a delivery that is for one (:attr:`Event.timeline`): the
    telemetry contract's "a line about a delivery for a timeline carries ``timeline``"
    (#605), so a wake is read off its timeline as it is off its delivery. A GitHub
    delivery is for none, and its lines carry none.
    """
    return {
        "delivery": event.delivery_id,
        "agent": agent.harness_key,
        "source": event.source,
        "timeline": event.timeline,
    }


class Stage(Enum):
    """The ordered stages a webhook passes through."""

    ROUTE = "route"
    # The body cap (#427): after the route is known, before a body byte is verified.
    BODY = "body"
    VERIFY = "verify"
    NORMALIZE = "normalize"
    RESOLVE = "resolve"
    LOCK = "lock"
    # A dispatch an operator discarded after it was queued (#570): it ends here, unrun.
    DISCARD = "discard"
    DEDUP = "dedup"
    COALESCE = "coalesce"
    RECHECK = "recheck"
    WAKE_LOCK = "wake_lock"
    BREAKER = "breaker"
    WAKE = "wake"


class Outcome(Enum):
    """How a stage resolved."""

    OK = "ok"
    IGNORED = "ignored"  # well-formed but not actionable (not a handoff)
    REJECTED = "rejected"  # bad signature or malformed payload
    FAILED = "failed"  # the stage errored
    STOPPED = "stopped"  # the wake was stopped by a signal — an operator's act, not a fault
    DEFERRED = "deferred"  # the wake failed for a temporary reason; a retry is scheduled (#527)
    PAUSED = "paused"  # the wake waits — at a held wake lock — and runs when it clears (#570)


#: The outcomes a stage line and a wake's bookend are written at WARNING for.
_WARNING_OUTCOMES = frozenset({Outcome.REJECTED, Outcome.FAILED, Outcome.DEFERRED, Outcome.PAUSED})


@dataclass(frozen=True, slots=True)
class DiscardReport:
    """What one discard threw away, and what it left queued behind a running wake."""

    agent: str
    discarded: tuple[WaitingDelivery, ...]
    #: Deliveries in the agent's queue behind its running wake: not waiting on anything yet,
    #: so not discarded. Each pauses the moment it meets a held lock.
    queued: int


@dataclass(frozen=True, slots=True)
class WaitingReport:
    """What :meth:`Pipeline.waiting` read: the facts a :class:`DiscardReport` carries."""

    agent: str
    waiting: tuple[WaitingDelivery, ...]
    queued: int


@dataclass(frozen=True, slots=True)
class StageRecord:
    """One stage's outcome — the unit of the router's structured status log.

    ``detail`` is the rendered ``key=value`` run for this stage (``delivery=…
    agent=nova exit=0 duration=23.1s``) — the same string the log line carries, so
    the in-memory record and the journal can never disagree about what a stage
    said.

    They agree on the *data*; the journal line adds *presentation* the record does
    not carry (basecradle-router#228). ``stage``/``outcome`` ride on the line as their
    own tokens rather than inside ``detail``, and the outcome token is painted with
    the fleet ANSI colour for its verdict at the moment it is handed to the logger —
    so no escape byte can reach this record, the admin/status payload built from it,
    or anything else that reads the router's state rather than watches its journal.
    :mod:`basecradle_router.logfmt` holds the palette and the containment rule.
    """

    stage: Stage
    outcome: Outcome
    detail: str = ""


@dataclass(slots=True)
class PipelineResult:
    """The ordered record of a single webhook's trip through the pipeline."""

    records: list[StageRecord] = field(default_factory=list)
    event: Event | None = None
    agent: Agent | None = None

    @property
    def stages(self) -> list[tuple[Stage, Outcome]]:
        """The (stage, outcome) pairs in order — convenient for assertions."""
        return [(r.stage, r.outcome) for r in self.records]

    @property
    def terminal(self) -> Outcome | None:
        """The outcome of the last stage reached, or ``None`` if none ran."""
        return self.records[-1].outcome if self.records else None


@dataclass(frozen=True, slots=True)
class AcceptResult:
    """The outcome of the fast :meth:`Pipeline.accept` half.

    ``result`` carries the accept-stage records (route → resolve). ``pending`` is
    the ``(agent, event)`` to run through :meth:`Pipeline.execute` when the event
    is an actionable handoff, or ``None`` when it was rejected, ignored, or failed
    to resolve — i.e. when there is no wake to run.
    """

    result: PipelineResult
    pending: tuple[Agent, Event] | None


@dataclass(frozen=True, slots=True)
class Admission:
    """The outcome of :meth:`Pipeline.admit` — what the path alone decided (#427).

    ``route`` is the source's route, or ``None`` when the path named no registered
    route, in which case ``result`` carries the rejection and the caller answers it
    without reading the body. ``result`` is the trip's record from its first stage, so
    the stages that follow append to the same one.
    """

    source: str
    result: PipelineResult
    route: Route | None


#: How much of an unregistered source name the route-rejection line carries. The name
#: is the caller's own path segment, logged before anything about the caller is known,
#: so it is bounded: a route name is a short word, and a longer one is noise (#427).
_SHOWN_SOURCE_CHARS = 64


def _shown_source(source: str) -> str:
    """``source`` as the route-rejection line may carry it: whole if short, else cut."""
    if len(source) <= _SHOWN_SOURCE_CHARS:
        return source
    return f"{source[:_SHOWN_SOURCE_CHARS]}…(+{len(source) - _SHOWN_SOURCE_CHARS})"


#: A route bug's message can carry the sender's own bytes (a ``KeyError`` names the key it
#: missed), so it is bounded wherever it is written (#434), and its traceback is the frames
#: alone, the innermost of them, never the message again and never a whole deep recursion.
_SHOWN_CRASH_CHARS = 200
_SHOWN_CRASH_FRAMES = 30


def _shown_crash(exc: BaseException) -> str:
    """A route bug as its stage line and its ``event=normalize_crashed`` line carry it."""
    message = str(exc)
    if len(message) > _SHOWN_CRASH_CHARS:
        message = f"{message[:_SHOWN_CRASH_CHARS]}…(+{len(message) - _SHOWN_CRASH_CHARS})"
    return f"{type(exc).__name__}: {message}"


def _crash_frames(exc: BaseException) -> str:
    """Where the route bug was raised: the innermost frames, without the message."""
    return "".join(traceback.format_tb(exc.__traceback__, limit=-_SHOWN_CRASH_FRAMES))


@dataclass(frozen=True, slots=True)
class Pipeline:
    """Orchestrates the stages for one source's webhooks.

    All collaborators are injected so the whole pipeline is drivable offline:
    ``registry``/``config`` from the route + config layers, a ``waker`` (mocked
    in tests), per-agent ``locks``, a ``sleep`` used by the wake retry (injected
    as a no-op in tests so nothing really waits), a ``clock`` used to time the
    wake subprocess (injected in tests so a logged duration is deterministic), and a
    ``now`` wall clock stamping when a wake starts (injected so a test places a
    delivery's event before or after it exactly).
    """

    registry: RouteRegistry
    config: Config
    waker: Waker
    locks: AgentLocks = field(default_factory=AgentLocks)
    breaker: WakeRateBreaker = field(default_factory=WakeRateBreaker)
    deduper: DeliveryDeduper = field(default_factory=DeliveryDeduper)
    # Which successful wake already covered each agent's stream, and when it started — the
    # collapse of N queued deliveries for one issue or timeline into at most one
    # follow-up (#272, #311).
    coverage: WakeCoverage = field(default_factory=WakeCoverage)
    wake_lock: WakeLockGuard = field(default_factory=WakeLockGuard)
    # Which marks have verified, so each is honoured once (#461).
    marks: SyntheticMarks = field(default_factory=SyntheticMarks)
    # Durable proof of what this router has actually done, for the NOC's
    # claims-vs-evidence ledger (basecradle/basecradle#460). Defaults to an
    # in-memory store so a bare Pipeline stays constructible offline and no test
    # ever writes to the box's state dir; the app factory injects the real path.
    evidence: EvidenceStore = field(default_factory=lambda: EvidenceStore(None))
    # The deliveries waiting to be tried again after a temporary failure (#527). In memory
    # by default, like the evidence store; the app factory injects the persisted one.
    retries: RetrySchedule = field(default_factory=RetrySchedule)
    # The handling instructions deliveries carried, kept by item for the wakes to read (#609).
    # Keeps nothing by default; the app factory injects the box's directory.
    handling: HandlingStore = field(default_factory=HandlingStore)
    wake_attempts: int = 3
    sleep: Callable[[float], None] = time.sleep
    # Monotonic by design: the wake's duration must not jump if the wall clock is
    # stepped mid-wake (a wake runs for minutes; ntp can and does correct in that
    # window), and it is a *duration*, never a timestamp.
    clock: Callable[[], float] = time.monotonic
    # Wall clock, deliberately separate from `clock`: a wake's *start* is compared with
    # the time a source says its event happened, which only a wall clock can do.
    now: Callable[[], datetime] = _utcnow

    def handle(self, source: str, request: InboundRequest) -> PipelineResult:
        """Run ``request`` for ``source`` synchronously, end to end; never raises.

        The synchronous whole — :meth:`accept` then :meth:`execute` — used by
        callers that want the full trip in one call (the offline tests). The
        server uses the two halves separately so it can fast-ack. Returns a
        :class:`PipelineResult` whose ``records`` are the ordered stage outcomes;
        expected conditions resolve to records and unexpected errors are caught
        and recorded ``FAILED`` so one bad event cannot take down the daemon.
        """
        accepted = self.accept(source, request)
        if accepted.pending is not None:
            agent, event = accepted.pending
            self.execute(agent, event, accepted.result)
        return accepted.result

    def _named(self, source: str) -> dict[str, str]:
        """The fields naming the path's ``source`` on a line written before it is admitted.

        ``source=`` is the key the fleet filters its synthetic traffic on, and its value set
        is closed: the enabled route names, and :data:`~basecradle_router.routes.UNROUTED`
        (#462). A registered route's name is its own ``source=``. Anything else is only the
        caller's segment, so it gets the fixed token there and the segment, bounded, under
        ``requested=``, and a path such as ``/webhooks/probes`` or
        ``/webhooks/x%20source=probe`` never logs as the probe route. Every line written
        before admission names its source through this, the last-resort ones included, so a
        registered route that hit a bug still reads as itself. The test is a dict
        membership, which cannot be what raised.
        """
        if source in self.registry:
            return {"source": source}
        return {"source": UNROUTED, "requested": _shown_source(source)}

    def mark_origin(self, source: str, mark: str | None) -> str | None:
        """The synthetic route a request's ``mark`` proves it came from, or ``None``; never raises.

        Called by the server before :meth:`admit`, because a request for an unknown source
        is answered from its path alone and its lines need the verdict too (#461). The mark
        verifies under the secret of a registered route that declares itself
        :attr:`~basecradle_router.routes.base.Route.synthetic`, the registry's answer, so the
        core names no source. A mark that is present and does not verify is refused with
        one line saying why, and the request is then served exactly as if it carried none.
        """
        try:
            secrets = {
                route.name: secret
                for route in self.registry.routes()
                if route.synthetic
                and (secret := self.config.webhook_secrets.get(route.name)) is not None
            }
            verdict = self.marks.verify(mark, secrets)
        except Exception as exc:  # last-resort: a mark must never stop a request being served
            logger.error(
                "event=synthetic_mark_refused %s",
                log_fields(**self._named(source), reason="error", error=f"unexpected: {exc}"),
            )
            return None
        if verdict.refused is not None:
            logger.warning(
                "event=synthetic_mark_refused %s",
                log_fields(**self._named(source), reason=verdict.refused),
            )
        return verdict.source

    def admit(self, source: str) -> Admission:
        """The route stage alone, decided from the path before any body is read; never raises.

        The server calls this first, so a request for a source with no registered route —
        unknown, or a known source this box has not enabled, which the registry never
        holds — is answered without the daemon reading, buffering, or hashing a byte of
        its body (#427). An admitted route also says how much body it can legitimately
        send (:attr:`~basecradle_router.routes.base.Route.max_body_bytes`), which is the
        cap the server reads under.
        """
        result = PipelineResult()
        try:
            route: Route | None = self.registry.get(source)
        except UnknownRouteError:
            # The name is the caller's, so it never fills `source=`, whose value set is
            # closed (#462): it is shown bounded under `requested=`, and the registry's own
            # message — which repeats it whole — is not logged (#427). The registered
            # routes are, because they are what points at a source a box forgot to enable.
            self._record(
                result,
                Stage.ROUTE,
                Outcome.REJECTED,
                **self._named(source),
                known=",".join(sorted(self.registry.names())) or "(none)",
                error="no route registered for this source",
            )
            route = None
        except Exception as exc:  # last-resort: a stage bug must never crash the daemon
            self._record(
                result,
                Stage.ROUTE,
                Outcome.FAILED,
                **self._named(source),
                error=f"unexpected: {exc}",
            )
            route = None
        else:
            self._record(result, Stage.ROUTE, Outcome.OK, source=source)
        return Admission(source=source, result=result, route=route)

    def refuse_body(self, admission: Admission, *, declared: int | None = None) -> None:
        """Record that ``admission``'s body was refused for exceeding its route's cap.

        The server stops reading at the cap (or refuses on a declared ``Content-Length``
        over it without reading at all), then calls this, and answers ``413``. The
        ``BODY``/``REJECTED`` record is the one thing that answer depends on, so it is
        all this does: one WARNING line naming the route and its cap.

        **It records no evidence, deliberately.** The delivery-sink counters are the
        classification (no consumer parses a reason string), and ``rejected`` means a
        delivery that reached verification and failed it — the mismatched-secret signal
        the NOC reads off ``accepted=0 rejected=N``. A body over the cap never reached
        verification, and no source this router serves can send one: the github cap *is*
        GitHub's own payload ceiling, and a platform or probe delivery is fixed-shape
        metadata a hundred times smaller than its cap. So a ``413`` says nothing about
        whether a sink is armed, and counting it would let anyone blur that signal — and
        rewrite the evidence document — with a header and no body, exactly as an unknown
        source is kept out of it. Should a source ever outgrow its cap, the source sees
        the ``413`` on its own delivery log, and this line says so here.
        """
        route = admission.route
        limit = route.max_body_bytes if route is not None else None
        self._record(
            admission.result,
            Stage.BODY,
            Outcome.REJECTED,
            source=admission.source,
            limit=limit,
            declared=declared,
            error=f"body over the {limit}-byte cap",
        )

    def accept(
        self, source: str, request: InboundRequest, *, admission: Admission | None = None
    ) -> AcceptResult:
        """The fast half: route → verify → normalize → resolve; never raises.

        Returns an :class:`AcceptResult` whose ``pending`` is the ``(agent,
        event)`` to wake when the event is an actionable handoff, or ``None``
        otherwise (rejected, ignored, or failed to resolve). No wake runs here —
        this half is cheap enough to answer a webhook within its timeout.

        ``admission`` is the server's :meth:`admit` for this same request, taken before
        its body was read; without one the route stage runs here, which is the whole
        trip for a caller that already holds the body (the offline tests, :meth:`handle`).
        When one is given, its source is the one used throughout, so the route that
        verifies and the source the evidence and stage lines name can never differ.
        """
        if admission is None:
            admission = self.admit(source)
        source = admission.source
        result = admission.result
        if admission.route is None:
            return AcceptResult(result=result, pending=None)
        try:
            pending = self._accept(source, admission.route, request, result)
        except Exception as exc:  # last-resort: a stage bug must never crash the daemon
            self._record(
                result, Stage.ROUTE, Outcome.FAILED, source=source, error=f"unexpected: {exc}"
            )
            pending = None
        return AcceptResult(result=result, pending=pending)

    def execute(self, agent: Agent, event: Event, result: PipelineResult) -> None:
        """The slow half (lock, dedup, wake-lock, breaker, wake), into ``result``; never raises.

        Serialized per agent — by the agent's harness-instance identity, not its
        repo — so an agent never runs two concurrent sessions against its one
        home and memory (and so never two sessions sharing its clone). This is
        where the constitution's unified-identity rule lands in the core: every
        input source for an agent funnels through this one lock into a single
        ordered stream the lone harness instance drains, so a future input module
        can never fan a second parallel session onto the same agent. In production
        the :class:`~basecradle_router.scheduler.WakeScheduler` already guarantees a
        single in-flight wake per agent, so this guard is acquired *uncontended* — it
        is the last-line correctness net for the invariant, not the thing a thread
        blocks on (that blocking was basecradle-router#182's starvation).

        Inside the lock, **delivery dedup** is the first gate
        (basecradle-router#133): a single logical event can arrive as two webhook
        deliveries (e.g. two fleet Apps on one repo, both subscribed) carrying the
        *same* ``X-GitHub-Delivery`` GUID, and without dedup each one wakes the
        agent independently — N subscribed Apps cost N sessions for one event. The
        :class:`~basecradle_router.dedup.DeliveryDeduper` is a short-TTL
        "recently-*woke*" cache keyed on :attr:`Event.dedup_key`: a duplicate the
        router has *already successfully woken for* is recorded ``DEDUP``/``IGNORED``
        and no second wake runs. It is checked *before* the wake-lock and breaker so
        a duplicate consumes neither budget, and the key is marked **only after a
        successful wake** — so the lock (which serialises the duplicate behind the
        original) guarantees the duplicate observes the mark, while a *failed*
        original leaves the duplicate free to retry. See :mod:`basecradle_router.dedup`.

        Then two gates ask whether this delivery still needs a session of its own — both
        here, at dispatch, because a delivery can wait minutes behind its agent's running
        wake and the answer changes in that time (basecradle-router#272, one handoff that
        cost five sessions). **Coalesce** first: a delivery whose event happened before a
        *successful* wake of the same agent on the same stream started was read by that
        session, so it is collapsed into it — recorded ``COALESCE``/``IGNORED`` naming that
        wake, and counted as a dedup, because like one it is reachable only through a
        success. Every delivery that queued behind a running wake collapses into the first
        follow-up the same way, so a burst costs at most one more session. See
        :mod:`basecradle_router.coalesce`. Then **recheck**: the delivery's route is asked
        whether the work still stands — a github issue closed, or its ``handoff`` label
        gone, while the delivery waited — and a ``RECHECK``/``IGNORED`` drop launches
        nothing. It records no wake evidence, because it says nothing about the edge: the
        work ended, the agent was never gated. Each gate also logs the delivery's
        ``decision=coalesced``/``decision=dropped`` line, so ``delivery=<id>`` accounts for
        it the way ``decision=woke`` accounted for its arrival. The platform route stamps an
        event time but implements no ``recheck`` (#311), so its deliveries coalesce and are
        never dropped; the probe does neither, and passes both gates untouched.

        Then the **NOC wake-lock** is honoured (basecradle-router#120): while the
        NOC converges (upgrades) this agent's
        harness it holds a lock at ``/run/basecradle-noc/wake-locks/<slug>.lock``, and
        the router never lands a wake on a half-installed venv. **A held lock pauses the
        wake** (#570): it is recorded ``WAKE_LOCK``/``PAUSED``, writes one
        ``event=wake_paused`` line, and waits in the retry schedule, keeping its attempt,
        until the lock clears; then it comes back through every gate here and writes one
        ``event=wake_resumed`` line just before it runs. A probe never waits: it is refused
        and recorded ``WAKE_LOCK``/``IGNORED`` as before. A stale or absent lock falls
        through to the wake (the guard logs the stale case). It is checked *before* the
        breaker so a NOC-quiesced agent never consumes breaker budget. See
        :mod:`basecradle_router.wakelock` for every edge and its fail-direction.

        Then, immediately before the wake, the **wake-rate circuit
        breaker** gates the dispatch (basecradle-router#110): it counts the rate at
        which wakes actually fire for this agent (and this sub-stream) and, over a
        generous sanity cap, *refuses* the wake — a logged, visible decision and a
        loud escalation, the runaway-loop backstop. Because it sits inside the lock
        (which already serializes same-agent wakes one at a time), it measures true
        dispatch rate: a runaway fires back-to-back and trips, a legitimate burst of
        queued deliveries drains one slow wake at a time and never does. A refused
        wake is recorded ``BREAKER``/``IGNORED`` and no wake runs; an admitted one
        falls through to the wake unrecorded, so the happy path is unchanged. **A paused
        delivery coming back is never dropped here** (#570): refused, it waits again, for
        the breaker's cooldown, recorded ``BREAKER``/``PAUSED``. The breaker decides as it
        always did; only a resumed wake's answer to its refusal is to wait, because it was
        paused by a lock, never by a loop, and it was promised it would run.

        **A retry is dispatched through every one of these gates** (#527): a delivery whose
        wake failed for a temporary reason comes back here at about 1, 5 and 30 minutes, as
        its own delivery again, and a gate that ends it ends its schedule — a success, a
        collapse into a wake that already covered it, a recheck drop, a breaker refusal, a
        crash, a stop. A newer delivery's success has usually cancelled it already
        (:meth:`_cancel_covered`); the collapse here is the net for one that was queued when
        that success landed. A duplicate of a delivery whose retry waits collapses into the
        schedule. Under the NOC's wake lock a retry pauses like any delivery, its attempt
        unspent. An operator's discard (:meth:`discard`) that caught a delivery after it was
        queued ends its dispatch first, recorded ``DISCARD``/``IGNORED``. See
        :mod:`basecradle_router.retry`.

        Runs the minutes-long ``claude`` wake off the request path (in the
        background) after acking. The pipeline ends here: the woken agent opens its
        own PR and enables GitHub native auto-merge, so the router never merges (see
        the module docstring and issue #38).
        """
        # On every line the slow half logs — so two concurrent wakes are trivially
        # separable in Live Tail, which they were not before (#170).
        who = _who(agent, event)
        attempt: WakeAttempt | None = None
        try:
            with self.locks.guard(agent.harness_key):
                # Which attempt at its delivery this dispatch is (a due delivery's number,
                # else 1), and whether it is a paused one coming back. A probe is never
                # retried or paused, so it has none.
                dispatch: Dispatch | None = (
                    None if event.synthetic else self.retries.begin(agent.harness_key, event)
                )
                attempt = None if dispatch is None else dispatch.attempt
                self._record(result, Stage.LOCK, Outcome.OK, **who)
                if dispatch is not None and dispatch.discarded:
                    # An operator discarded it while it sat in the queue: its line was
                    # written then. No evidence: nothing about the edge was tried.
                    self._record(result, Stage.DISCARD, Outcome.IGNORED, **who)
                    return
                # Every non-wake outcome below is tagged with the event's own source
                # and provenance, so a probe stopped by a gate is never mistaken for a
                # production wake stopped by it (and vice versa) — see
                # :meth:`~basecradle_router.evidence.EvidenceStore.record_wake_refused`.
                # The ledger's `route` and the journal's `source=` (via `_who`) are the
                # same string read from the same event, so the two surfaces cannot
                # disagree about which route a wake came in on. One case is on purpose:
                # a request whose synthetic mark verified (#461) logs `source=<synthetic>
                # via=<route>`, while the ledger still records `route` and `synthetic` as
                # the route judged it: a mark keeps a delivery off a real route's sink
                # (#464, `_counts_on_sink`) and never touches a wake's record. The evidence
                # document keeps its own `synthetic` flag beside it because it is read
                # long after the fact, when the registry can no longer be asked which
                # routes were manufactured — a log line is read in place and needs no
                # such snapshot.
                provenance = {"route": event.source, "synthetic": event.synthetic}
                if self.deduper.seen(event.dedup_key):
                    # A duplicate delivery of an event we already woke for — a
                    # deliberate, visible collapse, never a silent drop. Checked
                    # ahead of the wake-lock and breaker so a duplicate consumes
                    # neither's budget.
                    #
                    # Recorded as a *dedup*, never a refusal (basecradle-router#218).
                    # The cache is marked only after a successful wake, so reaching
                    # here means the edge demonstrably worked moments ago — the exact
                    # opposite of what the gates below record, which is a wake that
                    # should have run and did not.
                    self.evidence.record_wake_deduped(agent.harness_key, **provenance)
                    self._record(
                        result, Stage.DEDUP, Outcome.IGNORED, **who, reason=DUPLICATE_DELIVERY
                    )
                    return
                waits = (
                    self.retries.pending(agent.harness_key, event)
                    if attempt is not None and attempt.number == 1
                    else None
                )
                if waits is not None:
                    # A duplicate of a delivery that is waiting, paused or for a retry (two
                    # Apps, one GUID): its schedule already owns the work, so it collapses
                    # into it rather than waking into the same outage (#527) or around the
                    # lock (#570). No evidence: the edge was not tried, and nothing gated it.
                    self._record(
                        result, Stage.DEDUP, Outcome.IGNORED, **who, reason=f"{waits}_pending"
                    )
                    return
                covering = self.coverage.covering(agent.harness_key, event)
                if covering is not None:
                    # A session already read this event: it started after the event and
                    # succeeded. Counted as a dedup for the reason the dedup is — only a
                    # success can produce it — and never as a refusal (#218).
                    self.evidence.record_wake_deduped(agent.harness_key, **provenance)
                    self._record(
                        result,
                        Stage.COALESCE,
                        Outcome.IGNORED,
                        **who,
                        into=covering.delivery,
                        occurred=_instant(event.occurred_at),
                        wake_started=_instant(covering.started_at),
                    )
                    self._decide(event, DeliveryDecision.COALESCED, into=covering.delivery)
                    return
                gone = self._recheck(event)
                if gone is not None:
                    # The work this delivery asked for ended while it waited. No wake
                    # evidence: nothing about the edge was tried, and nothing gated it.
                    self._record(result, Stage.RECHECK, Outcome.IGNORED, **who, reason=gone)
                    self._decide(event, DeliveryDecision.DROPPED, reason=gone)
                    return
                # A probe is refused by a held lock, and the guard logs that refusal; every
                # other wake pauses, and its one line is written here, with its delivery.
                decision = self.wake_lock.check(
                    agent.harness_key, source=event.source, refuses=dispatch is None
                )
                if not decision.should_wake:
                    # Not a failure: the converge lock working. A *probe* refused here is the
                    # freeze interlock working, and the honest answer for that cycle is "we
                    # never got an answer", not a dead edge — which is exactly what a refusal
                    # (never a failure) tells the ledger. A pause records it once, when it
                    # begins; a paused delivery that comes back to a lock taken again in the
                    # moment it was cleared is still the same pause.
                    resuming = dispatch is not None and dispatch.paused_at is not None
                    if not resuming:
                        self.evidence.record_wake_refused(
                            agent.harness_key,
                            decision.detail,
                            gate=RefusalGate.WAKE_LOCK,
                            **provenance,
                        )
                    if dispatch is None or attempt is None:
                        self._record(
                            result,
                            Stage.WAKE_LOCK,
                            Outcome.IGNORED,
                            **who,
                            reason=decision.detail,
                        )
                        return
                    # Pause is a state (#570): the wake waits, keeping its attempt, and runs
                    # when the lock clears. Nothing is lost.
                    self.retries.pause(agent, event, attempt, since=dispatch.paused_at)
                    why = _why_held(decision)
                    self._record(result, Stage.WAKE_LOCK, Outcome.PAUSED, **who, **why)
                    if not resuming:
                        logger.warning(
                            "%s %s",
                            paint("event=wake_paused"),
                            log_fields(**who, attempt=str(attempt), **why),
                        )
                    return
                outcome = self.breaker.admit(
                    agent.harness_key, event.stream_key, source=event.source
                )
                if not outcome.admitted:
                    # A trip/refusal is a deliberate, visible decision — recorded like the
                    # route's IGNORED decisions; the breaker already escalated loudly.
                    self.evidence.record_wake_refused(
                        agent.harness_key, outcome.detail, gate=RefusalGate.BREAKER, **provenance
                    )
                    if dispatch is not None and attempt is not None and dispatch.paused_at:
                        # A paused delivery was promised it would run, so the breaker makes it
                        # wait, never drops it (#570): again after the cooldown, its attempt
                        # unspent. Anything else the breaker refuses is dropped, as ever.
                        self.retries.pause(
                            agent,
                            event,
                            attempt,
                            since=dispatch.paused_at,
                            delay=self.breaker.config.cooldown,
                        )
                        self._record(
                            result,
                            Stage.BREAKER,
                            Outcome.PAUSED,
                            **who,
                            reason=BREAKER_OPEN,
                            detail=outcome.detail,
                        )
                        return
                    self._record(
                        result, Stage.BREAKER, Outcome.IGNORED, **who, reason=outcome.detail
                    )
                    return
                if dispatch is not None and attempt is not None and dispatch.paused_at:
                    self._log_resumed(who, attempt, dispatch.paused_at)
                if self._wake(agent, event, result, attempt):
                    # Remember the delivery *only* once it is done — woken, or stopped by
                    # an operator — so the duplicate serialised behind us collapses; a
                    # failed wake leaves the duplicate free to retry the work (see dedup
                    # module). A stop is a stop: its delivery is never re-dispatched (#386).
                    self.deduper.mark(event.dedup_key)
        except Exception as exc:  # last-resort: a stage bug must never crash the daemon
            self._record(result, Stage.WAKE, Outcome.FAILED, **who, error=f"unexpected: {exc}")
        finally:
            if attempt is not None:
                # However a due delivery's dispatch ended, its schedule is over, unless it was
                # armed again on the way out (a temporary failure with attempts left, or a
                # pause). A delivery the schedule does not hold is left alone. Never raises:
                # it is a dictionary pop and a file write.
                self.retries.settle(agent.harness_key, event)

    def lock_held(self, agent_key: str) -> bool:
        """Whether ``agent_key``'s wake lock holds now, read without a line (#570).

        What a paused delivery polls between dispatches: the guard's own read and decision,
        so a pause clears exactly when a dispatch would pass the gate.
        """
        return not self.wake_lock.inspect(agent_key).should_wake

    def start_retries(self, submit: Callable[[Agent, Event], None]) -> None:
        """Begin firing waiting deliveries into ``submit``, each paused one polling the lock."""
        self.retries.start(submit, held=self.lock_held)

    def discard(
        self,
        agent_key: str,
        *,
        reason: str,
        by: str,
        queued: Callable[[str], list[Event]] | None = None,
    ) -> DiscardReport:
        """Throw away every delivery waiting for ``agent_key``, once (#570). An operator's act.

        Paused deliveries and scheduled retries alike (:meth:`RetrySchedule.discard`); never
        a running wake, which is ``stop-wake``'s, and never a delivery of another agent. It
        is not a state: a delivery that arrives a moment later waits like any other.

        Logged, every delivery: one ``decision=discarded`` line each, naming the agent, the
        delivery, the issue or timeline it was for (``stream=``), the reason and who gave
        it, then one ``event=wakes_discarded`` summary with the count, ``count=0`` when
        nothing waited. The operator's words ride in ``detail=``, beside ``reason=operator``: the
        telemetry contract's ``reason`` is a slug and never a sentence, and ``detail`` is
        the sentence that explains it. ``queued`` reads the agent's queue after the discard,
        so the summary can say how many deliveries sit behind its running wake, not waiting
        on anything yet and so not discarded. ``reason`` and ``by`` are checked here as well
        as at the socket: this is the act, and it never logs text it has not checked.
        """
        agent_key = check_slug(agent_key, "agent")
        reason = check_reason(reason)
        by = check_slug(by, "by")
        why = {"reason": "operator", "detail": reason, "by": by}
        thrown = self.retries.discard(agent_key)
        for item in thrown:
            self._decide(
                item.event,
                DeliveryDecision.DISCARDED,
                agent=agent_key,
                stream=item.event.stream_key,
                waiting="pause" if item.paused else "retry",
                attempt=str(item.attempt),
                **why,
            )
        caught = [item.event for item in thrown if item.queued]
        behind = (
            0
            if queued is None
            else sum(1 for event in queued(agent_key) if not any(event is c for c in caught))
        )
        logger.warning(
            "%s %s",
            paint("event=wakes_discarded"),
            log_fields(agent=agent_key, count=len(thrown), queued=behind, **why),
        )
        return DiscardReport(agent=agent_key, discarded=tuple(thrown), queued=behind)

    def waiting(
        self, agent_key: str, *, queued: Callable[[str], list[Event]] | None = None
    ) -> WaitingReport:
        """What waits for ``agent_key``, discarding nothing (#627): what :meth:`discard` would take.

        A read, so it changes nothing and logs nothing. ``queued`` is read before the
        schedule: a delivery that leaves the queue and pauses between the two reads is then
        in both, and counted once as waiting, never missed by both. One a discard already
        threw away can sit in the queue until its turn ends it unrun: it is in neither count.
        """
        agent_key = check_slug(agent_key, "agent")
        in_queue = [] if queued is None else queued(agent_key)
        waiting = self.retries.waiting_for(agent_key)
        known = [item.event for item in waiting] + self.retries.thrown_in_queue(agent_key)
        behind = sum(1 for event in in_queue if not any(event is k for k in known))
        return WaitingReport(agent=agent_key, waiting=tuple(waiting), queued=behind)

    def _log_resumed(
        self, who: dict[str, object], attempt: WakeAttempt, paused_at: datetime
    ) -> None:
        """The one line a paused wake gets when it runs, written just before it does."""
        logger.info(
            "%s %s",
            paint("event=wake_resumed"),
            log_fields(
                **who,
                attempt=str(attempt),
                paused_at=_instant(paused_at),
                paused_for=_seconds(max((self.now() - paused_at).total_seconds(), 0.0)),
            ),
        )

    def _cancel_covered(self, agent: Agent, event: Event, started_at: datetime) -> None:
        """End the waiting retries a session that started at ``started_at`` read (#527).

        Each cancelled delivery gets the line its collapse at dispatch would have given it,
        ``decision=coalesced into=<this delivery>``, so ``delivery=<id>`` still reads its
        whole fate.
        """
        for cancelled in self.retries.cancel_covered(agent.harness_key, event, started_at):
            self._decide(cancelled, DeliveryDecision.COALESCED, into=event.delivery_id)

    def _log_retry(
        self,
        who: dict[str, object],
        attempt: WakeAttempt,
        scheduled: Scheduled,
        **detail: object,
    ) -> None:
        """The one line a scheduled retry gets: which attempt it follows, and when it runs.

        The same ``event=wake_retry`` the quick retry writes, because it says the same
        thing: an attempt ended in a temporary failure and a retry follows. ``retry_at``
        and ``delay`` are what tell the two apart, and say when to look for it.
        """
        logger.warning(
            "%s %s",
            paint("event=wake_retry"),
            log_fields(
                attempt=str(attempt),
                **who,
                **detail,
                delay=_seconds(scheduled.delay),
                retry_at=_instant(scheduled.retry_at),
            ),
        )

    def _accept(
        self, source: str, route: Route, request: InboundRequest, result: PipelineResult
    ) -> tuple[Agent, Event] | None:
        """Drive the stages after the route; return ``(agent, event)`` iff there is a wake to run.

        The route stage has already run, in :meth:`admit`. The core cannot know the
        delivery id yet — the header carrying it is the *source's* vocabulary, which only
        the route reads — so the stages ahead of normalize are keyed by ``source`` alone.
        That is the "from the point it is known" boundary; the route logs its own
        decision line with the id.
        """
        # Verify: the security boundary. A missing secret is our misconfiguration,
        # not a bad request — fail the stage rather than reject the caller.
        #
        # This is also the delivery-sink evidence boundary (basecradle/basecradle#460,
        # instance 5). Verification passing is what proves the integration is genuinely
        # armed — that the secret on this box matches the one at the source — so it is
        # `accepted`, whatever the route later decides to do with the payload. It is
        # recorded only for a *known* route, deliberately: the webhook path is
        # unauthenticated, and counting an unknown source would let anyone grow the
        # evidence document one bogus `/webhooks/<anything>` at a time.
        #
        # Nor is the fleet's own traffic counted on a real route's sink (#464): see
        # `_counts_on_sink`. Every `if counted:` below is that one decision, taken once.
        counted = self._counts_on_sink(route)
        try:
            route.verify(request, self._route_secret(route, source))
        except SignatureError as exc:
            if counted:
                self.evidence.record_delivery_rejected(source, str(exc))
            self._record(result, Stage.VERIFY, Outcome.REJECTED, source=source, error=str(exc))
            return None
        except ConfigError as exc:
            if counted:
                self.evidence.record_delivery_rejected(source, f"no secret configured: {exc}")
            self._record(result, Stage.VERIFY, Outcome.FAILED, source=source, error=str(exc))
            return None
        if counted:
            self.evidence.record_delivery_accepted(source)
        self._record(result, Stage.VERIFY, Outcome.OK, source=source)

        # Normalize: payload → Event, or a clean ignore. A malformed payload or a
        # handoff from an untrusted actor is a rejection (logged, no wake).
        try:
            event = route.normalize(request)
        except (PayloadError, UntrustedSenderError) as exc:
            self._record(result, Stage.NORMALIZE, Outcome.REJECTED, source=source, error=str(exc))
            return None
        except Exception as exc:  # a route bug, closed at the one boundary (#434)
            # Anything else a route's normalize raises on a *verified* delivery is a router
            # bug, never the sender's fault. Caught here, the one call every route's
            # normalize passes through, it is recorded at the stage it happened in and
            # answered 500, rather than escaping to `accept`'s last resort, which names the
            # wrong stage and answers 200: a delivery acknowledged and dropped. So an escape
            # from any helper normalize calls is closed without first being found. The
            # frames are the whole diagnosis of a bug.
            shown = _shown_crash(exc)
            logger.error(
                "event=normalize_crashed %s\n%s",
                log_fields(source=source, error=shown),
                _crash_frames(exc),
            )
            self._record(
                result, Stage.NORMALIZE, Outcome.FAILED, source=source, error=f"unexpected: {shown}"
            )
            return None
        if event is None:
            if counted:
                self.evidence.record_delivery_decision(source, woke=False)
            self._record(result, Stage.NORMALIZE, Outcome.IGNORED, source=source)
            return None
        if counted:
            self.evidence.record_delivery_decision(source, woke=True)
        result.event = event
        self._record(
            result,
            Stage.NORMALIZE,
            Outcome.OK,
            source=source,
            delivery=event.delivery_id,
            timeline=event.timeline,
            kind=event.kind.value,
        )

        # Resolve: which agent owns the target repo.
        try:
            agent = resolve_agent(event, self.config)
        except ConfigError as exc:
            self._record(
                result,
                Stage.RESOLVE,
                Outcome.FAILED,
                source=source,
                delivery=event.delivery_id,
                timeline=event.timeline,
                error=str(exc),
            )
            return None
        result.agent = agent
        self._record(
            result,
            Stage.RESOLVE,
            Outcome.OK,
            source=source,
            delivery=event.delivery_id,
            timeline=event.timeline,
            agent=agent.harness_key,
        )

        # Here, ahead of every decision about a wake: this delivery may wait behind a running
        # one, or be collapsed into it, and the wake that answers its item must find these.
        self.handling.record(agent.harness_key, event)
        return agent, event

    def _wake(
        self, agent: Agent, event: Event, result: PipelineResult, wake_attempt: WakeAttempt | None
    ) -> bool:
        """Dispatch the wake (with retry); return ``True`` iff its delivery is done.

        Done means woken or stopped. The boolean drives delivery dedup: the caller marks
        the delivery only when it is done, so a failed wake never suppresses the
        duplicate.

        **A wake stopped by a signal is a stop, never a crash** (basecradle-router#386).
        Killing a runaway wake (SIGTERM, or SIGKILL) is the one tool an operator has
        against it, and the router used to read the kill as a transient failure: it
        re-woke the agent on the same delivery, and after the last retry wrote the
        ``stage=wake outcome=failed`` line the NOC's *Wake Failed* alert pages on —
        paging the operator who had just used the tool. The waker raises
        :class:`~basecradle_router.wake.WakeStopped` instead, which is not a
        ``WakeError`` and so never enters the retry; it ends the wake on the spot with
        one ``event=wake_stopped`` WARNING, a ``stage=wake outcome=stopped`` record, and
        a ``wake_end outcome=stopped``. The delivery is marked done, and the stopped
        session covers its stream exactly as a successful one does, because it began
        reading everything before its start: re-dispatching those deliveries would
        re-run the work the operator stopped. It records **no** wake evidence — a stop
        is neither the edge failing nor a gate refusing, and it never learned whether
        the wake would have succeeded, so it is no ``ok`` either. It does clear the
        in-flight marker, which is a live reading rather than evidence.

        **Every attempt is marked in flight in the evidence document as it launches,
        and every way out of this method clears the mark** (basecradle-router#456): an
        ``ok`` or a ``failed`` in the same update as its outcome, and the ``finally``
        for everything else. Without it, the document moved only when a wake ended, so
        from outside the journal a long wake and a wedged lane read the same.

        Each attempt is timed, and ``duration`` is always *the last attempt's*
        wall-clock — the wake subprocess's own, never the retry backoff's — so the
        key means one thing on the OK line, the FAILED line, and every retry
        warning between them. A **transient failure is logged as it happens**
        (basecradle-router#170): the backoff used to swallow attempts 1..n-1
        entirely, so a flapping agent that eventually succeeded looked perfectly
        healthy, and one that did not showed a single failure where there had been
        three. Only exhaustion was ever visible.

        **A synthetic probe gets exactly one attempt** (basecradle-router#208). Retry
        exists so a flaky transport does not cost a real unit of work; a probe *is* the
        measurement, and a measurement that retries reports the best of N rather than
        the state of the system. Its two realistic failures argue the same way: an
        agent with no probe secret armed refuses identically every time, so retrying
        only triples the noise, and a genuinely transient fault is answered by the next
        scheduled cycle — which is the honest place to answer it.

        **The wake is bracketed for a human** (basecradle-router#228, a founder
        decision): ``event=wake_start`` immediately before the first attempt and
        ``event=wake_end`` when it resolves, whichever way it resolved. Until now the
        router said nothing at launch — its first word about a wake arrived minutes
        later, at completion — so a Live Tail could not tell an agent working from an
        agent never woken. The pair is the *human* lifecycle surface and the
        ``stage=wake`` record is the pipeline machinery behind it; both stay, the same
        two-surface split Rails draws between its ``Started``/``Completed`` request
        lines and its instrumentation events.

        Two properties are structural rather than remembered. **The bracket always
        closes** — ``wake_end`` is emitted from a ``finally``, so an unexpected error
        on its way out of this method closes the bracket before it propagates; an
        unclosed ``wake_start`` would read, forever, as a wake still running. And
        **both lines carry the same field prefix**, because both render the one
        :func:`_who` mapping — the verdict is appended to it, never spelled into a
        second, drifting order.

        **A temporary failure is retried later, never at once** (#527). A wake that exits
        :data:`~basecradle_router.wake.TEMPFAIL_EXIT` gave up on an outage its own retries
        could not outlast, and three more tries in ten seconds meet the same refusal, so it
        leaves the quick retry at once: its delivery is scheduled again at about 1, 5 and 30
        minutes (:mod:`basecradle_router.retry`), recorded ``stage=wake outcome=deferred``
        beside one ``event=wake_retry`` line naming when, and is not marked done. Like a
        stop it records no wake evidence, because it is not the end of anything; the last
        attempt's temporary failure is the delivery's failure, recorded and written as one,
        ``attempts=`` then counting every attempt the delivery got. ``wake_attempt`` is
        which attempt this is, handed to the wake; a probe has none, and its exit 75 (an
        agent with no probe secret) is the failure it always was.

        **Real wakes only.** A probe never launches the agent, so bracketing one would
        put a start and an end around nothing and blur the very signal the pair exists
        to show. The gate is :attr:`~basecradle_router.models.Event.synthetic` — the
        same property that already decides the attempt count above.
        """
        who = _who(agent, event)
        attempts = 1 if event.synthetic else self.wake_attempts
        last_duration = 0.0
        # When the attempt that ends up succeeding launched — the instant its session
        # began reading, and so the line coverage is drawn at (#272). The *last*
        # attempt's, never the first's: an earlier attempt that failed read nothing.
        last_started_at: datetime | None = None

        # A wake failure is retryable transient by policy here (the boundary
        # reports it as a plain WakeError); the bound stops a permanent fault. Each try is
        # told which one it is, by the quick retry's own count, and the bound that count
        # runs to (#533), so a wake can tell a try the router repeats from its last.
        def attempt(tried: int) -> WakeResult:
            nonlocal last_duration, last_started_at
            last_started_at = self.now()
            # What is running, durably, for a reader that cannot see this journal (#456):
            # stamped with the very instant coverage is drawn at, and cleared on every way
            # out of this method (see the `finally` below).
            self.evidence.record_wake_started(
                agent.harness_key,
                event.delivery_id,
                at=last_started_at,
                route=event.source,
                synthetic=event.synthetic,
            )
            started = self.clock()
            try:
                return self.waker.wake(
                    agent, event, wake_attempt, quick_try=WakeTry(tried, attempts)
                )
            except WakeTempFailed as exc:
                if wake_attempt is None:
                    raise TransientError(str(exc)) from exc
                raise
            except WakeError as exc:
                raise TransientError(str(exc)) from exc
            finally:
                last_duration = self.clock() - started

        def on_retry(failed: int, of: int, exc: Exception) -> None:
            # `try=`, never `attempt=`: an attempt is the delivery's (#527), and these quick
            # tries all happen inside one of them, under the bracket that names it.
            logger.warning(
                "%s %s",
                paint("event=wake_retry"),
                log_fields(
                    **{"try": f"{failed}/{of}"},
                    **who,
                    duration=_seconds(last_duration),
                    error=str(exc),
                ),
            )

        # The bracket's prefix: the slow half's own, then which attempt this is, so the close
        # mirrors the open on a retry exactly as it does on a first wake (#527).
        head = who if wake_attempt is None else {**who, "attempt": str(wake_attempt)}
        self._bookend(event, head, "wake_start")
        verdict: dict[str, object] | None = None
        try:
            try:
                woke = with_retry(attempt, attempts=attempts, sleep=self.sleep, on_retry=on_retry)
            except WakeStopped as exc:
                stop = {
                    "signal": exc.signal,
                    "exit": exc.exit_code,
                    "duration": _seconds(last_duration),
                }
                logger.warning("%s %s", paint("event=wake_stopped"), log_fields(**who, **stop))
                if last_started_at is not None:
                    self.coverage.record(agent.harness_key, event, last_started_at)
                    self._cancel_covered(agent, event, last_started_at)
                self._record(result, Stage.WAKE, Outcome.STOPPED, **who, **stop)
                verdict = {"outcome": Outcome.STOPPED.value, **stop}
                return True
            except WakeTempFailed as exc:
                if wake_attempt is None:  # unreachable: a probe's exit 75 is a TransientError
                    raise
                scheduled = self.retries.schedule(agent, event, wake_attempt)
                if scheduled is None:
                    # The delivery's last attempt: its failure, written as one.
                    error = str(exc)
                    self.evidence.record_wake_failed(
                        agent.harness_key, error, route=event.source, synthetic=event.synthetic
                    )
                    how = {
                        "attempts": wake_attempt.of,
                        "duration": _seconds(last_duration),
                        "error": error,
                    }
                    self._record(result, Stage.WAKE, Outcome.FAILED, **who, **how)
                    verdict = {"outcome": Outcome.FAILED.value, **how}
                    return False
                self._log_retry(who, wake_attempt, scheduled, duration=_seconds(last_duration))
                how = {
                    "attempt": str(wake_attempt),
                    "retry_at": _instant(scheduled.retry_at),
                    "duration": _seconds(last_duration),
                    "error": str(exc),
                }
                self._record(result, Stage.WAKE, Outcome.DEFERRED, **who, **how)
                del how["attempt"]  # the bracket's prefix already names it
                verdict = {"outcome": Outcome.DEFERRED.value, **how}
                return False
            except RetryExhausted as exc:
                error = str(exc.__cause__ or exc)
                self.evidence.record_wake_failed(
                    agent.harness_key, error, route=event.source, synthetic=event.synthetic
                )
                # One dict, two surfaces: the stage record's detail and the bookend's
                # verdict are the same fields under the same names, so the machinery
                # line and the human line cannot come to say different things.
                how = {
                    "attempts": attempts,
                    "duration": _seconds(last_duration),
                    "error": error,
                }
                self._record(result, Stage.WAKE, Outcome.FAILED, **who, **how)
                verdict = {"outcome": Outcome.FAILED.value, **how}
                return False
            # The evidence the whole wake-edge claim rests on: this agent was demonstrably
            # woken, at this time, by this delivery, **over this route**. Nothing else in
            # the router proves an agent is reachable rather than merely registered — and
            # without the route it proves only that *some* source reached the agent, which
            # would green a sibling route rejecting every delivery to that same agent.
            self.evidence.record_wake_ok(
                agent.harness_key,
                event.delivery_id,
                route=event.source,
                synthetic=event.synthetic,
            )
            # Only a success covers anything: a delivery behind a failed wake keeps its
            # own chance to wake the agent, exactly as a duplicate behind one does. (The
            # start is always set here — a success means an attempt ran.)
            if last_started_at is not None:
                self.coverage.record(agent.harness_key, event, last_started_at)
                self._cancel_covered(agent, event, last_started_at)
            how = {"exit": woke.exit_code, "duration": _seconds(last_duration)}
            self._record(result, Stage.WAKE, Outcome.OK, **who, **how)
            verdict = {"outcome": Outcome.OK.value, **how}
            return True
        finally:
            # Closed from `finally` so no exit path can leave the bracket open — not a
            # return added later, and not an unexpected exception on its way out to the
            # caller's last-resort handler, which is the one path that reaches here with
            # no verdict of its own.
            if verdict is None:
                verdict = {
                    "outcome": Outcome.FAILED.value,
                    "duration": _seconds(last_duration),
                    "error": "unexpected: the wake path raised",
                }
            try:
                # The net under every exit path for the in-flight marker (#456). A success
                # or a failure has already cleared it in the same update as its outcome,
                # so this writes nothing then; a stop (which records no outcome) and an
                # unexpected error are what it exists for.
                self.evidence.record_wake_ended(agent.harness_key)
            finally:
                self._bookend(event, head, "wake_end", **verdict)

    def _bookend(self, event: Event, who: dict[str, object], phase: str, **verdict: object) -> None:
        """Emit one half of the wake lifecycle bracket — ``wake_start`` or ``wake_end``.

        One emitter for both halves, so the end line mirrors the start line's field
        prefix by construction: both render the same ``who`` mapping, and only the
        verdict (``outcome``, ``exit``/``attempts``, ``duration``, ``error``) is
        appended. Nothing is emitted for a synthetic event — see :meth:`_wake`.

        The level follows the verdict, so a failed ``wake_end`` is as visible as the
        ``stage=wake outcome=failed`` record beside it: a bracket whose close was the
        one line filtered out of a WARNING view would be worse than no bracket.

        **And the colour follows it too** (basecradle-router#230). Blue names the
        bookend's *identity*; the verdict's colour is carried by the token that states
        the verdict, so ``outcome=`` is lifted out of the rendered run and painted whole
        — the same token :meth:`_record` already paints on the machinery line beside it.
        Lifting it here rather than teaching :func:`log_fields` about colour is what
        keeps the renderer emitting values only, so no field can smuggle an escape into
        the middle of a token; ``wake_start`` carries no verdict and so stays unpainted
        past its own identity.
        """
        if event.synthetic:
            return
        outcome = verdict.pop("outcome", None)
        warns = {o.value for o in _WARNING_OUTCOMES}
        level = logging.WARNING if outcome in warns else logging.INFO
        parts = [paint(f"event={phase}"), log_fields(**who)]
        if outcome:
            parts.append(paint(f"outcome={outcome}"))
        parts.append(log_fields(**verdict))
        # One empty-drop rule for the whole line, applied once: `log_fields` already
        # drops an empty *field*, and this drops an empty *run* of them, so an open
        # (no verdict at all) ends at its own field prefix rather than at a separator
        # left behind by a token that was not there.
        logger.log(level, "%s", " ".join(part for part in parts if part))

    def _recheck(self, event: Event) -> str | None:
        """Ask ``event``'s route whether its work still stands; ``None`` means wake.

        A route the registry does not hold has nothing to answer with, so the delivery
        wakes as it always did. In the daemon that cannot happen — the delivery was
        accepted through that very route — but :meth:`execute` is public, and a gate
        that turned a missing route into a failed wake would be a new way to fail.
        """
        try:
            route = self.registry.get(event.source)
        except UnknownRouteError:
            return None
        return route_recheck(route, event)

    def _decide(self, event: Event, decision: DeliveryDecision, **detail: object) -> None:
        """Log the core's later word on a delivery the route already classified ``woke``.

        The same ``event=delivery_decision`` line, in the same five leading keys, the
        route emitted when the delivery arrived — so one grep for ``delivery=<id>``
        reads its whole fate: ``woke``, then ``coalesced`` or ``dropped`` (#272). The
        ``stage=`` record beside it is the pipeline machinery; this is the accounting.
        """
        log_delivery_decision(
            event.source,
            event.event_type,
            decision,
            recipient=event.recipient.value,
            delivery=event.delivery_id,
            timeline=event.timeline,
            **detail,
        )

    @staticmethod
    def _counts_on_sink(route: Route) -> bool:
        """Whether the delivery being served is evidence on ``route``'s delivery sink (#464).

        A real route's sink is evidence about the *source*: an ``accepted`` proves the
        secret on this box matches the one the source signs with. A delivery whose
        synthetic mark verified is the fleet's own traffic, signed from this box's own
        ``router.env``, so it proves only that the file agrees with itself, and counting it
        would refresh ``last_accepted_at`` on every deploy whether or not the source can
        still reach us — the green-while-absent shape the sink exists to catch
        (basecradle/basecradle#460, instance 5). Its rejections would blur the
        ``accepted=0 rejected=N`` signal the same way. So it records nothing there: no
        accept, no rejection, no decision. The smoke test asserts on its responses.

        Three things are unchanged, on purpose. A request whose mark did **not** verify
        carries no verdict (:meth:`mark_origin`), so it is the internet's and counts in
        full. A *synthetic* route's own sink still counts a marked delivery, because it
        is already the fleet's and says so (``detail.synthetic``). And the request is
        judged exactly as before: only what the sink records changes.

        The verdict is the one the server set around this request
        (:func:`~basecradle_router.logfmt.synthetic_origin`), the same one every line
        about it is rendered from, so the log and the evidence can never disagree about
        which requests were the fleet's.
        """
        return route.synthetic or active_synthetic_origin() is None

    def _route_secret(self, route: Route, source: str) -> Secret | None:
        """The route-wide secret to hand ``route``'s verify, or ``None`` if it needs none.

        A route that needs one gets it through :meth:`Config.webhook_secret`, which raises
        a :class:`ConfigError` naming the variable — so a box that somehow lost it fails
        the stage loudly, as it always has. Boot already refuses that state; this keeps
        the failure named rather than letting a ``None`` stand in for it. A route that
        declared it needs none (#337) gets whatever the box holds, which it never reads.
        """
        if route_requires_secret(route):
            return self.config.webhook_secret(source)
        return self.config.webhook_secrets.get(source)

    def _record(
        self, result: PipelineResult, stage: Stage, outcome: Outcome, **detail: object
    ) -> None:
        rendered = log_fields(**detail)
        record = StageRecord(stage=stage, outcome=outcome, detail=rendered)
        result.records.append(record)
        level = logging.WARNING if outcome in _WARNING_OUTCOMES else logging.INFO
        logger.log(
            level,
            "%s %s%s",
            log_fields(stage=stage.value),
            # Painted here and nowhere else: `rendered` above is the record's own
            # bytes, so colour reaches the journal without ever reaching the record.
            paint(f"outcome={outcome.value}"),
            f" {rendered}" if rendered else "",
        )
