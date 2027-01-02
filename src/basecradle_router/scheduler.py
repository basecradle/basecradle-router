"""The wake scheduler: many inputs → a bounded, per-agent-fair pool of wakes.

This is the layer that decides *which* pending wake runs *when*, sitting between
the async webhook front-end (:mod:`~basecradle_router.server`) and the synchronous,
blocking slow half of the pipeline (:meth:`~basecradle_router.pipeline.Pipeline.execute`).
It exists because of a specific production failure (basecradle-router#182): the
router used to background each wake with :func:`asyncio.to_thread`, which runs on
the event loop's *implicit default executor* — ``min(32, os.cpu_count() + 4)``
threads, ≈6 on the 2-vCPU home server — and :meth:`Pipeline.execute`'s first act is
a **blocking** ``AgentLocks.guard(harness_key)``. Two design gaps compounded:

1. **A wake parked a pool thread just to wait on its agent's lock.** A deep queue of
   deliveries for one busy agent (a hot two-peer timeline) filled the pool with
   same-agent wakes that all blocked on that one agent's lock, doing nothing.
2. **No cross-agent fairness.** The default executor's queue is global FIFO, so a
   third agent's instant wake — including the NOC's synthetic transport probe —
   waited behind the entire backlog. In the incident an idle agent (@jt) got *zero*
   threads for 30+ minutes while two chatty agents monopolised the pool, and the
   starved probe looked exactly like a dead transport (Fleet Transport incident,
   2026-07-17).

The scheduler closes both gaps by making dispatch explicit rather than an artifact
of ``cpu_count`` and a blocking lock:

- **Per-agent FIFO queues, at most one wake in flight per agent.** The scheduler —
  not a blocking lock — is what serialises an agent's wakes: it never submits a
  second wake for an agent while one is running, so a worker thread is *never* spent
  waiting on an agent lock. This is the same single-ordered-stream-per-agent
  invariant the constitution's unified-identity rule requires (one harness instance
  per agent draining one ordered stream), now enforced by scheduling instead of by
  parking threads. The per-agent :class:`~basecradle_router.concurrency.AgentLocks`
  guard *stays* in :meth:`Pipeline.execute` as the last-line correctness net for that
  invariant — but because the scheduler guarantees single-in-flight, that guard is now
  always uncontended (it never blocks a thread).
- **An explicit, deliberately-sized pool.** ``lanes`` is the stated ceiling on
  *total* concurrent wakes across all agents — a
  :class:`~concurrent.futures.ThreadPoolExecutor` sized once, from config
  (``BASECRADLE_ROUTER_WAKE_LANES``), not from ``cpu_count``. Because a busy agent
  holds exactly one lane, ``lanes`` binds only when that many *distinct* agents are
  mid-wake at once; it is a capacity ceiling, not a per-agent limit.
- **Round-robin fairness across agents with pending work.** Agents ready to run are
  dispatched from a FIFO of agent keys; an agent that finishes and still has queued
  work re-enters at the *back*, behind any other agent that was waiting. So one hot
  timeline can never jump its own next wake ahead of a peer's first wake — the
  starvation from the incident cannot recur: an idle agent's wake waits behind at most
  the ``lanes`` currently-running wakes (one per busy agent), never behind a busy
  agent's whole backlog.

Thread-safety: all scheduling state is guarded by one :class:`threading.Condition`
held only for the microseconds of a dispatch decision — never across a wake, which
runs lock-free on a worker thread. The condition doubles as the drain signal
(:meth:`wait_idle`), so shutdown can block until every queued and in-flight wake has
drained. The scheduler is framework-free (pure :mod:`threading`), so it is driven
directly in offline tests without asyncio.

Queue-change notifications run *outside* that lock (an observer writes to disk and must
never stall dispatch), which leaves them needing two guarantees the lock would otherwise
have given for free, and both are supplied explicitly: they are delivered **in the order
their counts were read**, so the observer's last value is the current one rather than
whichever thread won; and a **drain waits for them**, so "idle" means the published state
says so too. Without the first, an agent can be left advertising a queued wake it does
not have; without the second, anyone who drains and then reads gets a torn view. See
:meth:`wait_idle`.
"""

from __future__ import annotations

import contextvars
import logging
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from basecradle_router.logfmt import log_fields
from basecradle_router.models import Agent, Event
from basecradle_router.pipeline import PipelineResult

logger = logging.getLogger("basecradle_router.scheduler")

#: The slow half the scheduler runs on a worker thread: the pipeline's
#: ``execute(agent, event, result)`` — never raises (it records failures itself),
#: so the scheduler treats it as a black box and only guards against a defect.
WakeRunner = Callable[[Agent, Event, PipelineResult], None]

#: Notified as ``(harness_key, pending)`` whenever an agent's pending-wake count
#: changes — where ``pending`` counts the agent's queued jobs plus the one in flight,
#: if any. The evidence store subscribes to this so an emitted wake-edge claim can say
#: whether a wake is queued *right now* (a live, if transient, wake edge) rather than
#: only that one happened once. Always called **outside** the scheduler's condition
#: lock: an observer that writes to disk must never be able to stall dispatch.
#:
#: It does hold back a *drain*, though, and deliberately — see :meth:`WakeScheduler.wait_idle`.
#: Dispatch has already happened by then (``_pump_locked`` runs inside the lock, before
#: delivery), so a slow observer delays only the answer to "is everything finished?",
#: which is the one question its own write is the evidence for.
#:
#: **An observer must not call back into the scheduler.** Deliveries for one agent are
#: serialised in ticket order, so a re-entrant ``submit`` for that same agent would wait
#: for a turn behind the delivery it is already inside. It is a sink for a count.
QueueObserver = Callable[[str, int], None]


@dataclass(frozen=True, slots=True)
class _Job:
    """One queued wake — the tuple :meth:`WakeScheduler.submit` was handed."""

    agent: Agent
    event: Event
    result: PipelineResult
    #: The submitting request's context, which the wake runs in, so every line the wake
    #: writes reads as the request's lines do: a request whose synthetic mark verified
    #: (#461) stays ``source=<synthetic>`` on the thread that runs its wake.
    context: contextvars.Context


class WakeScheduler:
    """Dispatch wakes across ``lanes`` threads, one in flight per agent, fairly.

    Construct with the ``run`` callable (the pipeline's ``execute``) and a lane
    count, then :meth:`submit` a wake per accepted webhook. The scheduler owns the
    thread pool and the per-agent queues; a wake runs off any caller's thread.
    :meth:`wait_idle` blocks until every queued and in-flight wake has finished (the
    server's drain), and :meth:`shutdown` tears the pool down on stop.

    The lock registry (per-agent queues) grows only by distinct agent — bounded in
    practice by the agent registry, like :class:`~basecradle_router.concurrency.AgentLocks`
    — and each agent's entry is dropped the moment its queue empties, so a burst
    leaves no residue.
    """

    def __init__(
        self, run: WakeRunner, *, lanes: int, on_queue_change: QueueObserver | None = None
    ) -> None:
        if lanes < 1:
            raise ValueError(f"lanes must be >= 1, got {lanes}")
        self._run = run
        self._lanes = lanes
        self._on_queue_change = on_queue_change
        # One lock for all scheduling state; it is also the drain condition's lock, so
        # a state change and the idle check can never interleave. Held only for a
        # dispatch decision (microseconds), never across a wake.
        self._cv = threading.Condition()
        # Per-agent FIFO of pending jobs; an agent key is present only while it has
        # queued work (removed when its queue drains).
        self._queues: dict[str, deque[_Job]] = {}
        # Agents with pending work that are NOT in flight, in the order they became
        # ready — the round-robin queue. The set mirrors the deque for O(1) membership,
        # so an agent is never enqueued twice.
        self._ready: deque[str] = deque()
        self._ready_set: set[str] = set()
        # Agents with a wake currently running — the single-in-flight guarantee: a key
        # here is never also in `_ready`, so its next wake is not dispatched until this
        # one finishes.
        self._inflight: set[str] = set()
        # Queue-change notifications decided but not yet DELIVERED to the observer.
        # Claimed under `_cv` at the moment the count is read, released once the
        # observer returns — so a drain cannot slip through the window in between.
        # It is a counter, not a flag: several agents' notifications can be in flight
        # at once (one per lane), and each must be settled before the box is idle.
        self._notifying = 0
        # Delivery order, PER AGENT. Each claim takes that agent's next `_notify_seq` as
        # its ticket while holding `_cv` (so tickets are issued in the same order the
        # counts were read), and delivers only once `_notify_turn` reaches it.
        #
        # Ordering is load-bearing, not tidiness: the observer records the LAST value it
        # is handed, so a `pending=1` delivered after its own `pending=0` leaves the
        # evidence document claiming a queued wake for an agent whose queue is empty —
        # a phantom wake edge that survives until that agent is next woken. Both
        # notifications for one agent genuinely can be in flight at once (an instant
        # wake — a breaker refusal, a dedup hit — finishes while the submit that
        # scheduled it is still inside the observer), so the race is reachable rather
        # than theoretical.
        #
        # Keyed by agent rather than global BECAUSE `submit` runs on the event loop, and
        # its notification is on the ack path (`server._spawn_wake` precedes the 202). A
        # global order would make one agent's disk write able to delay another agent's
        # ack — buying an ordering guarantee only ever needed within a single agent at
        # the cost of coupling every agent to every other. Two agents never contend.
        #
        # Bounded like `_queues`: an agent's pair is dropped the moment its last
        # outstanding notification is delivered, so a burst leaves no residue.
        self._notify_seq: dict[str, int] = {}
        self._notify_turn: dict[str, int] = {}
        # The number of wakes running == the number of lanes in use is exactly
        # `len(self._inflight)`: single-in-flight-per-agent means an agent key occupies
        # one lane while present here, so there is no separate active counter to keep in
        # step (and drift out of step) with this set.
        #
        # Whether every lane is busy with an agent still waiting — logged on the
        # transition only, so saturation is a visible capacity signal without per-wake
        # noise (the invisible starvation of #182 made loud, without crying wolf).
        self._saturated = False
        self._executor = ThreadPoolExecutor(max_workers=lanes, thread_name_prefix="wake")

    @property
    def lanes(self) -> int:
        """The configured concurrent-wake ceiling — read by the startup banner."""
        return self._lanes

    def submit(self, agent: Agent, event: Event, result: PipelineResult) -> None:
        """Enqueue a wake for ``agent`` and dispatch whatever the free lanes allow.

        Returns at once — the wake runs on a worker thread. The webhook has already
        been fast-acked by the time this is called, so nothing here is on the request
        path. Serialisation is by the agent's
        :attr:`~basecradle_router.models.Agent.harness_key` (its harness instance),
        deliberately not its repo, so every input source for one agent converges on
        one ordered stream.
        """
        key = agent.harness_key
        with self._cv:
            job = _Job(agent, event, result, contextvars.copy_context())
            self._queues.setdefault(key, deque()).append(job)
            # Newly schedulable iff it has work, is not already running, and is not
            # already queued to run — otherwise it is left where it is (FIFO order and
            # the single-in-flight rule both preserved).
            if key not in self._inflight and key not in self._ready_set:
                self._ready.append(key)
                self._ready_set.add(key)
            self._pump_locked()
            pending = self._pending_locked(key)
            ticket = self._claim_notification_locked(key)
        self._deliver_queue_change(key, pending, ticket)

    def _pump_locked(self) -> None:
        """Dispatch ready agents onto free lanes, most-fair first. Caller holds ``_cv``.

        One wake per ready agent per pass: an agent moves from ``_ready`` to
        ``_inflight`` and its head job goes to the pool. Stops when lanes are full or
        no agent is ready. Fairness is the FIFO pop from ``_ready``.
        """
        while len(self._inflight) < self._lanes and self._ready:
            key = self._ready.popleft()
            self._ready_set.discard(key)
            queue = self._queues[key]  # a ready key always has a non-empty queue
            job = queue.popleft()
            if not queue:
                # Tidy the registry the instant an agent's queue drains; it is
                # recreated on the next submit for that agent. Keeps `_queues` bounded
                # by *active* agents, not by every agent ever seen.
                del self._queues[key]
            self._inflight.add(key)  # now occupies a lane until _run_job's finally
            self._executor.submit(self._run_job, key, job)
        self._note_saturation_locked()

    def _run_job(self, key: str, job: _Job) -> None:
        """Run one wake on a worker thread, then release its lane and re-dispatch.

        The wake itself runs *outside* ``_cv`` — the lock is taken only for the
        microseconds of the post-wake bookkeeping. ``run`` (the pipeline's ``execute``)
        never raises; the ``except`` is a last-resort guard so a defect there can
        never leak the lane or wedge the scheduler — the ``finally`` always frees the
        lane, re-queues the agent if it has more work, and re-pumps.
        """
        try:
            job.context.run(self._run, job.agent, job.event, job.result)
        except Exception:  # noqa: BLE001 — pipeline.execute never raises; guard a defect
            logger.exception(
                "wake run raised for %s (lane freed regardless)",
                job.context.run(
                    log_fields,
                    agent=key,
                    delivery=job.event.delivery_id,
                    source=job.event.source,
                    timeline=job.event.timeline,
                ),
            )
        finally:
            with self._cv:
                self._inflight.discard(key)  # frees the lane
                # More work for this agent? Re-enter at the BACK — behind any peer that
                # was already waiting — so a busy agent takes turns and never starves
                # an idle one (the fairness guarantee, and the #182 fix).
                if self._queues.get(key) and key not in self._ready_set:
                    self._ready.append(key)
                    self._ready_set.add(key)
                self._pump_locked()
                pending = self._pending_locked(key)
                ticket = self._claim_notification_locked(key)
                # Wake any drain() waiter: this completion may have made us idle. It
                # will re-check and keep waiting until the notification below lands,
                # because `_notifying` is part of the idle predicate.
                self._cv.notify_all()
            self._deliver_queue_change(key, pending, ticket)

    def queued(self, key: str) -> list[Event]:
        """The deliveries in ``key``'s queue that have not started yet — a snapshot.

        Its running wake is not among them. Read by an operator's discard (#570) and its dry
        run (#627), to say how many deliveries sit behind that wake, not yet waiting on
        anything.
        """
        with self._cv:
            return [job.event for job in self._queues.get(key, ())]

    def _pending_locked(self, key: str) -> int:
        """This agent's queued jobs plus its in-flight one. Caller holds ``_cv``.

        The single-in-flight rule makes the running wake worth exactly one, so this
        is the whole of what is still owed to the agent — the number a wake-edge
        claim reports as its transient ``queued-wake`` edge.
        """
        return len(self._queues.get(key, ())) + (1 if key in self._inflight else 0)

    def _claim_notification_locked(self, key: str) -> int:
        """Reserve ``key``'s next delivery slot and return its ticket. Holds ``_cv``.

        Claiming here — in the same critical section that read ``pending`` — is what ties
        the two together: the ticket order is the order the counts were taken, so
        delivering in ticket order delivers the counts in the order they were true.
        """
        ticket = self._notify_seq.get(key, 0)
        self._notify_seq[key] = ticket + 1
        self._notifying += 1
        return ticket

    def _deliver_queue_change(self, key: str, pending: int, ticket: int) -> None:
        """Wait for this ticket's turn, deliver it, then settle the drain accounting.

        The caller has already claimed the slot under ``_cv``; this releases it in a
        ``finally`` so a broken observer cannot wedge a drain — nor this agent's delivery
        line behind it — forever. Same posture as :meth:`_notify_queue_change`'s own
        guard, one level out.

        The wait is on ``_cv`` but *releases* it (``wait_for``), so a thread waiting its
        turn holds nothing and blocks no dispatch. Only same-agent deliveries serialise.
        """
        with self._cv:
            self._cv.wait_for(lambda: self._notify_turn.get(key, 0) == ticket)
        try:
            self._notify_queue_change(key, pending)
        finally:
            with self._cv:
                turn = ticket + 1
                if turn == self._notify_seq.get(key):
                    # Nothing else outstanding for this agent — drop the pair rather
                    # than leave a counter per agent ever scheduled.
                    del self._notify_seq[key]
                    self._notify_turn.pop(key, None)
                else:
                    self._notify_turn[key] = turn
                self._notifying -= 1
                self._cv.notify_all()

    def _notify_queue_change(self, key: str, pending: int) -> None:
        """Tell the observer an agent's pending count changed. Never holds ``_cv``.

        Guarded because the observer writes to disk: a slow or broken observer must
        cost that one caller a moment, never the scheduler's ability to dispatch, and
        a defect in it must not leak a lane or wedge a drain.
        """
        if self._on_queue_change is None:
            return
        try:
            self._on_queue_change(key, pending)
        except Exception:  # noqa: BLE001 — observability must never break scheduling
            logger.exception(
                "queue observer raised for %s (scheduling unaffected)", log_fields(agent=key)
            )

    def _note_saturation_locked(self) -> None:
        """Log the saturated↔not-saturated transition. Caller holds ``_cv``.

        Saturated = every lane busy *and* at least one agent still waiting for one.
        Logged only on the edge, so an operator sees when capacity is the bottleneck
        (raise ``BASECRADLE_ROUTER_WAKE_LANES``) without a line per wake. This is the
        capacity signal the incident lacked — but it is INFO, not an error: with the
        per-agent fairness rule, an idle agent is no longer *starved* by saturation,
        only briefly delayed behind the currently-running wakes.
        """
        saturated = len(self._inflight) >= self._lanes and bool(self._ready)
        if saturated and not self._saturated:
            logger.info(
                "wake scheduler saturated: all %d lane(s) busy, %d agent(s) waiting; "
                "raise BASECRADLE_ROUTER_WAKE_LANES if this persists",
                self._lanes,
                len(self._ready),
            )
        elif not saturated and self._saturated:
            logger.info("wake scheduler no longer saturated: a lane freed")
        self._saturated = saturated

    def _idle_locked(self) -> bool:
        """True when nothing is running, nothing is queued, and every observer was told.

        Caller holds ``_cv``.
        """
        # No lane in use and nothing ready implies every `_queues` entry is drained: a
        # pending agent is always either in `_ready` or `_inflight`, so neither can hide
        # queued work once both are empty.
        #
        # `_notifying` is the third term, and it is what makes a drain mean the wake is
        # *observable* as finished rather than merely finished. A queue-change observer
        # runs outside `_cv` (below), so without it `wait_idle` could return in the
        # window between a wake completing and its `pending -> 0` notification being
        # delivered — and the evidence store IS that observer. A reader that drained
        # first could then see a `queued-wake` edge for an agent with nothing queued,
        # and on shutdown that phantom edge is what gets persisted.
        return not self._inflight and not self._ready and not self._notifying

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Block until every queued and in-flight wake has finished; the server's drain.

        Returns ``True`` when idle, ``False`` if ``timeout`` elapsed first. Does *not*
        shut the pool down — it may be called repeatedly (each webhook test drains,
        then submits again), and on shutdown :meth:`shutdown` closes the pool after a
        final drain.

        **"Finished" includes the queue-change notification.** A wake's last observable
        act is telling the observer its agent is back to ``pending=0``, and that runs
        outside ``_cv`` — so returning at lane-release would hand back a scheduler whose
        published state still says a wake is queued. Anything that drains and then reads
        the evidence document (the shutdown path, the claims emitter, every test that
        asserts after a drain) would be reading a torn view. Waiting the extra
        microseconds costs a drain nothing and makes "drained" mean what it says.
        """
        with self._cv:
            return self._cv.wait_for(self._idle_locked, timeout=timeout)

    def shutdown(self, *, wait: bool = True) -> None:
        """Tear the thread pool down — called once, after the final drain, on stop."""
        self._executor.shutdown(wait=wait)
