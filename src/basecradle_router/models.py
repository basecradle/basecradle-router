"""The core's source-agnostic vocabulary.

A route module's only job is to turn one event source's raw payload into an
:class:`Event` — "wake agent X with argument Y". The core pipeline consumes
``Event`` and knows nothing about GitHub, BaseCradle, or any other source, so
no source-specific field may appear here.

The vocabulary is deliberately keyed on **the agent**, not the repo. A repo is a
GitHub-shaped notion a non-GitHub input (a BaseCradle platform event) need not
carry; every input, whatever its source, resolves to an agent. So an event names
its agent through a source-tagged :class:`Recipient` the core resolves without
knowing any source's specifics, and an :class:`Agent` carries a stable ``key``
(its slug) plus a :class:`WakeKind` that says how to wake it — a builder's
``claude -p`` or a harness agent's own wake CLI.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from basecradle_router.marker import nonce_of, redact


class EventKind(Enum):
    """What a normalized event asks the core to do.

    Each event source adds a member rather than reshaping :class:`Event`:
    ``HANDOFF`` is a GitHub handoff issue; ``PLATFORM_EVENT`` is a BaseCradle
    timeline event (a new message on a timeline the agent views);
    ``SYNTHETIC_PROBE`` is the router's own signed test delivery, fired at the
    real path to prove the wake edge without any real work to do.
    """

    HANDOFF = "handoff"
    PLATFORM_EVENT = "platform_event"
    SYNTHETIC_PROBE = "synthetic_probe"


#: The event kinds that are **synthetic** — deliberately manufactured to exercise the
#: wake edge, never a real unit of work. One frozenset rather than an ``is`` check
#: scattered through the core, because the property every consumer actually asks about
#: is *"was this real traffic?"* and it must have exactly one definition: the evidence
#: store tags what it records with it (so a synthetic proof can never masquerade as an
#: accepted production delivery), and the pipeline reads it to decide the retry policy.
_SYNTHETIC_KINDS = frozenset({EventKind.SYNTHETIC_PROBE})


class WakeKind(Enum):
    """How an agent's one harness instance is woken.

    ``CLAUDE`` — a builder agent's headless Claude Code: ``claude -p "<arg>"``.
    ``HARNESS`` — a non-builder harness agent's own wake CLI, invoked as
    ``<wake_bin> --timeline "<arg>"``. The single event value (the trigger, or
    the timeline uuid) rides as one inert argv element either way.
    """

    CLAUDE = "claude"
    HARNESS = "harness"


_UUID_RE = re.compile(
    r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)


def is_uuid(value: object) -> bool:
    """Whether ``value`` is a uuid-shaped string, and so safe in a log line or a file name."""
    return isinstance(value, str) and _UUID_RE.match(value) is not None


def _require(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_repo(value: str, label: str) -> str:
    _require(value, label)
    owner, _, name = value.partition("/")
    if not owner or not name or "/" in name:
        raise ValueError(f"{label} must be 'owner/name', got {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class IssueRef:
    """The issue an event originated from — where the woken agent reports back."""

    repo: str
    number: int
    url: str
    title: str

    def __post_init__(self) -> None:
        _require_repo(self.repo, "IssueRef.repo")
        if not isinstance(self.number, int) or self.number <= 0:
            raise ValueError(f"IssueRef.number must be a positive int, got {self.number!r}")
        _require(self.url, "IssueRef.url")
        _require(self.title, "IssueRef.title")


@dataclass(frozen=True, slots=True)
class Recipient:
    """How the core resolves which agent to wake — a source-tagged registry lookup.

    ``by`` names the index to look in (``"repo"`` for a GitHub handoff's target
    repo, ``"recipient_uuid"`` for a BaseCradle delivery's recipient user);
    ``value`` is the key within it. The route sets the tag for its source and the
    core dispatches on it without ever naming GitHub or BaseCradle — the seam
    that keeps resolution source-agnostic now that an event need not carry a repo.
    """

    by: str
    value: str

    def __post_init__(self) -> None:
        _require(self.by, "Recipient.by")
        _require(self.value, "Recipient.value")


@dataclass(frozen=True, slots=True)
class Agent:
    """A fleet agent the router can wake.

    ``key`` is the agent's stable slug — its identity in the registry and the
    target of resolution. For a GitHub builder it is the ``owner/name`` repo it
    captains; for a harness agent it is its bare slug (e.g. ``nova``). The
    home-server fields (``os_user``, ``clone_path``) describe *where* to run the
    wake; ``wake_kind`` describes *how*. The router only ever delivers a trigger —
    it never becomes the agent.

    Source-specific fields are optional and carried only for the kind that needs
    them: ``bot_slug`` (a builder's GitHub App bot identity); ``recipient_uuid``
    (a harness agent's BaseCradle user uuid, the key its events resolve by);
    ``wake_bin`` (a harness agent's wake CLI, the only command the home-server
    wrapper will launch for it).
    """

    key: str
    os_user: str
    clone_path: str
    wake_kind: WakeKind = WakeKind.CLAUDE
    bot_slug: str | None = None
    recipient_uuid: str | None = None
    wake_bin: str | None = None

    def __post_init__(self) -> None:
        _require(self.key, "Agent.key")
        _require(self.os_user, "Agent.os_user")
        _require(self.clone_path, "Agent.clone_path")
        if not isinstance(self.wake_kind, WakeKind):
            raise ValueError(f"Agent.wake_kind must be a WakeKind, got {self.wake_kind!r}")
        if self.wake_kind is WakeKind.CLAUDE:
            _require(self.bot_slug, "Agent.bot_slug")
        if self.wake_kind is WakeKind.HARNESS:
            _require(self.wake_bin, "Agent.wake_bin")
            _require(self.recipient_uuid, "Agent.recipient_uuid")

    @property
    def harness_key(self) -> str:
        """The identity of this agent's one harness instance — the serialization key.

        The constitution makes an agent's identity **unified across every input
        path**: every channel that can address the agent (a GitHub event, a
        BaseCradle message, any future source) converges on a single
        identity-and-memory locus — today, one harness instance running as this
        agent's own OS user, against its own home and memory. The router enforces
        that convergence by serializing *every* input for the agent on this one
        key, so two sources can never fan into two parallel sessions writing the
        same memory (the split-brain the principle exists to prevent).

        The OS user *is* that instance's identity — slug == OS user == home, one
        agent to one harness instance — so it is the key. It is deliberately
        **not** the repo: a repo is a GitHub-shaped notion a non-GitHub input
        need not carry, whereas every input resolves to an agent. Keying on the
        repo only happens to work while GitHub is the sole source; keying on the
        agent is correct for all of them.
        """
        return self.os_user


@dataclass(frozen=True, slots=True)
class Handling:
    """The handling instructions a delivery carried for its item (#609).

    ``item`` is the uuid of the one thing the instructions are about, and ``instructions`` the
    object exactly as it was delivered. The router carries it and reads no key of it. The item
    becomes a file name (:mod:`basecradle_router.handling`), so one that is not uuid-shaped
    cannot be built.
    """

    item: str
    instructions: dict[str, Any]

    def __post_init__(self) -> None:
        if not is_uuid(self.item):
            raise ValueError("Handling.item must be a uuid")
        if not isinstance(self.instructions, dict):
            raise ValueError("Handling.instructions must be an object")


@dataclass(frozen=True, slots=True)
class Event:
    """A normalized, source-agnostic event: wake ``recipient``'s agent.

    ``recipient`` is the source-tagged key the core resolves to an agent;
    ``wake_arg`` is the single inert value handed to that agent's wake command (a
    GitHub handoff's trigger prompt, or a BaseCradle event's timeline uuid).
    ``origin`` records where the agent reports back when the source has such a
    place (a GitHub issue) — informational, and ``None`` for sources that don't
    (a harness agent replies on its timeline itself).

    ``occurred_at`` is when the source says the event happened — timezone-aware, and
    no later than the truth. It is what lets the core collapse a delivery into a wake
    that already covered it (:mod:`basecradle_router.coalesce`): an event that happened
    before a successful wake on its stream *started* is one that session read. A route
    **opts its streams into that collapse by stamping it**, so ``None`` — every source
    that does not — keeps the one-delivery-one-wake behaviour exactly as it was
    (basecradle-router#272).

    ``event_type`` is the source's own name for what kind of delivery this was
    (github's ``X-GitHub-Event``). The core never reasons over it; it is carried so a
    decision the core makes about this delivery *later* — coalesced, or dropped at
    dispatch — is logged in the same vocabulary as the route's own first decision line
    about it, rather than as a line that names everything but what arrived.

    ``timeline`` is the uuid of the BaseCradle timeline the delivery is for, stamped by a
    route whose source has one. The core never reasons over it: every line about the
    delivery carries it (the telemetry contract's "a line about a delivery for a timeline
    carries ``timeline``"), so a wake reads off its timeline as it reads off its delivery. A
    delivery from GitHub is for none, and ``None`` writes nothing.

    ``handling`` is the handling instructions the delivery carried, or ``None`` for almost
    every one. The core keeps them by item the moment the delivery is accepted, so nothing
    after that reads them here, and a retry written to disk does not repeat them.
    """

    source: str
    kind: EventKind
    recipient: Recipient
    wake_arg: str
    delivery_id: str
    origin: IssueRef | None = None
    occurred_at: datetime | None = None
    event_type: str | None = None
    timeline: str | None = None
    # Out of the hash: it holds a dict, and an event without one hashes as it always did.
    handling: Handling | None = field(default=None, hash=False)

    def __post_init__(self) -> None:
        _require(self.source, "Event.source")
        if not isinstance(self.kind, EventKind):
            raise ValueError(f"Event.kind must be an EventKind, got {self.kind!r}")
        if not isinstance(self.recipient, Recipient):
            raise ValueError(f"Event.recipient must be a Recipient, got {self.recipient!r}")
        _require(self.wake_arg, "Event.wake_arg")
        _require(self.delivery_id, "Event.delivery_id")
        if self.origin is not None and not isinstance(self.origin, IssueRef):
            raise ValueError(f"Event.origin must be an IssueRef or None, got {self.origin!r}")
        # Aware, or not at all: it is compared against the router's own UTC clock, and
        # comparing a naive datetime with an aware one raises mid-dispatch.
        if self.occurred_at is not None and (
            not isinstance(self.occurred_at, datetime) or self.occurred_at.tzinfo is None
        ):
            raise ValueError(
                f"Event.occurred_at must be a timezone-aware datetime or None, "
                f"got {self.occurred_at!r}"
            )
        if self.event_type is not None:
            _require(self.event_type, "Event.event_type")
        if self.timeline is not None:
            _require(self.timeline, "Event.timeline")
        if self.handling is not None and not isinstance(self.handling, Handling):
            raise ValueError(f"Event.handling must be a Handling or None, got {self.handling!r}")

    @property
    def synthetic(self) -> bool:
        """Whether this event is a manufactured probe rather than real traffic.

        The one question every recorder asks about an event's provenance, answered
        from the event's own ``kind`` so it can never be set independently of what
        the event *is*. It is the flag that keeps a synthetic proof from masquerading
        as production traffic in the evidence (basecradle-router#208): the store
        records it beside every outcome it writes, and the emitter surfaces it on the
        claim, so a reader never has to know which route names happen to be synthetic.

        It is recorded at **write** time rather than derived at read time on purpose.
        Deriving it would mean asking the registry, at emit time, whether the route
        that produced a past wake is synthetic — and a route since disabled or renamed
        answers ``False``, silently turning a synthetic proof into an apparently real
        one. That is the exact green-while-absent shape this instrument exists to
        close, one level up.
        """
        return self.kind in _SYNTHETIC_KINDS

    @property
    def dedup_key(self) -> str:
        """A stable, globally-unique id for *this exact delivery* — the dedup key.

        The delivery-dedup cache keys on this to collapse a duplicate webhook
        delivery (the same logical event arriving more than once — e.g. two fleet
        Apps on one repo) into a single wake (basecradle-router#133). It joins the
        ``source``, the ``recipient``, and the source's delivery id (a github
        ``X-GitHub-Delivery`` GUID, a basecradle ``X-BaseCradle-Delivery`` id), so it
        is identical across the duplicate deliveries of one event to one recipient yet
        unique per genuine delivery — and the ``source`` prefix keeps two sources'
        id-spaces from ever colliding. Core vocabulary, like :attr:`stream_key`, so
        dedup stays source-agnostic.

        **A delivery is one event to one recipient, so the recipient is in the key**
        (basecradle-router#312). The platform mints one ``event_id`` per event and
        *shares it across every recipient* of that event, and its delivery id is that
        ``event_id`` — the platform's own contract says to dedupe on ``(event_id,
        recipient_uuid)``. Keyed on the id alone, one message on a timeline two agents
        view was two deliveries under one key: the first agent's wake marked it, and
        the other agent's delivery was collapsed as its "duplicate" and never woke that
        agent. A github GUID resolves to the one repo it was sent for, so the recipient
        changes nothing there.
        """
        return f"{self.source}:{self.recipient.value}:{self.delivery_id}"

    @property
    def stream_key(self) -> str:
        """A stable id for the finest-grained wake sub-stream this event belongs to.

        The per-(agent, stream) wake-rate breaker keys on this, so one looping
        timeline or issue trips even while the agent's overall rate stays under the
        per-agent cap. A source that reports an ``origin`` (a github handoff issue)
        keys on the issue ``url``; one that does not (a basecradle timeline event)
        keys on its ``wake_arg`` (the timeline uuid). Both are stable across a loop's
        repeated wakes and compact enough to log — and both are core vocabulary, so
        this stays source-agnostic.

        **A probe's stream is its nonce, never its marker** (basecradle-router#529). The
        key is logged on every breaker line and carried into the refusal reason the
        evidence store keeps, and a probe's ``wake_arg`` is a whole signed ``BCNOC1``
        marker. Only a replay ever trips a probe's stream (each nonce is a stream of
        one), so keyed on the marker, the one line that could ship a complete signed
        marker was written exactly when someone was replaying one. The nonce keys the
        same window, since a replay repeats it, and is the correlation id the NOC
        already logs. A malformed marker, which only a caller that bypassed the probe
        route can carry, keys on its redaction (:func:`~basecradle_router.marker.redact`).
        """
        if self.kind is EventKind.SYNTHETIC_PROBE:
            return nonce_of(self.wake_arg) or redact(self.wake_arg)
        return self.origin.url if self.origin is not None else self.wake_arg
