"""Scheduled retries: a wake that failed for a temporary reason is tried again later (#527).

**The incident.** On 2026-11-02 two wakes died on a vendor's 429 and the reply never came.
The router did retry them, but its three attempts all fell inside about ten seconds, and a
rate limit or a short outage outlasts that, so every attempt met the same refusal and the
User who wrote saw nothing.

**The rule, a job queue's** (``@origin``, 2026-11-20). A wake that gives up on an outage
exits :data:`~basecradle_router.wake.TEMPFAIL_EXIT`, and its delivery is tried again at
about 1, 5 and 30 minutes (:data:`DEFAULT_DELAYS`). Each delivery has its own schedule, as a
job queue gives each failed job its own retries, and nothing carries from one delivery to
the next. A schedule ends when its delivery's work is done or its attempts are spent. Any
other non-zero exit is the crash it always was: three quick tries, then ``outcome=failed``.

**A success cancels the retries that are left.** The retry that succeeds schedules nothing
more. A retry whose work a newer delivery's successful wake read is cancelled the moment that
wake succeeds, by the one rule coverage already holds
(:mod:`basecradle_router.coalesce`): the waiting delivery's event happened before the
successful session started, so that session read it (:meth:`RetrySchedule.cancel_covered`).
The cancellation is written to the file, so it holds across a restart, which the in-memory
coverage would not; a retry that slips past it while queued still collapses at dispatch.

**A retry is a delivery, dispatched again.** When its time comes it is submitted to the
agent's queue like any delivery and passes every gate a delivery passes, in the same order. A
github issue closed in the wait is dropped by its route's recheck. A wake that an operator
stops ends its schedule, as a stop ends its delivery. A duplicate of a delivery whose retry
is waiting (two Apps sending one GUID) collapses into that schedule rather than waking into
the same outage.

**A wake lock pauses; it never drops** (issue #570, ``@origin``, 2026-12-02: "Pause is a
state. Jobs wait. Nothing is lost."). A delivery that meets a held wake lock, a first wake as
much as a retry, is *paused* here: it waits in this same schedule, keeps the attempt it was
(a pause spends none), and runs when the lock clears, removed or expired. The lock is the
agent's, so the wait is too: **one poll per paused agent**, however many deliveries wait,
reads the lock every :data:`DEFAULT_PAUSE_POLL` seconds through the guard's non-logging read
(``held``) and, once it no longer holds, sends every delivery paused for that agent back to
its queue at once. Until then nothing goes back through the queue: a long hold writes no line
and records nothing, and a paused delivery is never counted among the router's pending wakes,
which the NOC's idle waits read. A held lock's own ``expires_at`` bounds the wait; an
unparseable lock holds until it is fixed or removed (or a reboot clears ``/run``), as it
always held every wake, and each delivery that meets it says so on its own pause line. No
timer here gives up on a paused delivery. A success on its stream cancels it like any waiting
retry, so many deliveries for one conversation during a pause become one wake after it.

**Discard is an action** (:meth:`RetrySchedule.discard`): an operator throws away every
delivery waiting for one agent, paused and scheduled alike, once. A delivery whose time came
and that sits in the agent's queue is caught too, by a tombstone its own dispatch reads; a
running wake never is.

**What this module holds is only what a queue must remember:** which deliveries are waiting,
which attempt each is on, and when it is due. The pipeline asks it which attempt a dispatch
is (:meth:`RetrySchedule.attempt`) and tells it how the dispatch ended; the lines about it
are the pipeline's.

**A scheduled retry survives a restart.** Every change is written to
:data:`DEFAULT_RETRY_FILE`, and a daemon that starts re-arms what the last one left, a retry
already due firing at once. A NOC deploy restarts the daemon on every merge to ``main``, so a
30-minute wait spans one often; a schedule kept only in memory would lose exactly the
deliveries this exists for. The file is replaced whole, by the evidence store's writer
(:func:`~basecradle_router.statefile.atomic_write`), and its one by-product, the temp file
of a write killed before its swap, is swept at construction, never later. An entry whose
agent the registry no longer resolves is dropped with one line. A file that cannot be
written degrades to memory with one warning, so a broken state dir costs a restart's
retries, never a wake.
"""

from __future__ import annotations

import contextvars
import heapq
import itertools
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from basecradle_router import statefile
from basecradle_router.logfmt import log_fields
from basecradle_router.models import Agent, Event, EventKind, IssueRef, Recipient
from basecradle_router.wake import WakeAttempt

logger = logging.getLogger("basecradle_router.retry")

#: The waits after the first wake, then after each retry, in seconds: about 1, 5 and 30
#: minutes. A delivery gets one attempt more than there are waits.
DEFAULT_DELAYS: tuple[float, ...] = (60.0, 300.0, 1800.0)

#: Where the waiting deliveries are kept across a restart. ``/var/lib`` for the reason the
#: evidence document is there: the unit's ``StateDirectory=`` makes it, owned by the daemon.
DEFAULT_RETRY_FILE = "/var/lib/basecradle-router/wake-retries.json"

#: Bump only on an incompatible reshape; a version this reader does not know is read as
#: no file, so a downgrade drops the waiting retries rather than misreading them.
RETRY_VERSION = 1

#: The temp name every write of the file carries in its directory, swept at construction.
_TEMP_PREFIX = ".wake-retries-"

#: How often a paused delivery reads the wake lock again, in seconds. The lock is a local file
#: and the read is the guard's own, so a short poll costs nothing and a cleared lock wakes the
#: agent within it.
DEFAULT_PAUSE_POLL = 10.0

#: Submit a delivery to its agent's queue; the server binds the scheduler's own submit.
Submit = Callable[[Agent, Event], None]
#: Run ``fire`` after ``delay`` seconds, and return what cancels it. A test fires by hand.
Arm = Callable[[float, Callable[[], None]], Callable[[], None]]
#: The agent a restored delivery is for now, or ``None`` when the registry has no such agent.
Resolve = Callable[[Event], Agent | None]
#: Whether an agent's wake lock still holds, read without a line. The pipeline binds its guard.
Held = Callable[[str], bool]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _instant(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class _Clock:
    """The daemon's :data:`Arm`: one thread that fires everything waiting, each when it is due.

    One thread for the life of the schedule, never one per wait. A wait armed on a thread of
    its own is lost when that thread cannot start (the unit's task limit also counts every
    wake's processes), and a paused agent whose poll is lost waits for good, with nothing to
    say so. Here an arming starts nothing, so it cannot fail. It is a daemon thread, so a wait
    never holds up exit. What it fires is short: a lock read, and a hand-off to a queue.
    """

    def __init__(self) -> None:
        self._due: list[tuple[float, int, Callable[[], None]]] = []
        self._live: set[int] = set()
        self._ids = itertools.count()
        self._changed = threading.Condition()
        self._thread: threading.Thread | None = None

    def __call__(self, delay: float, fire: Callable[[], None]) -> Callable[[], None]:
        with self._changed:
            number = next(self._ids)
            heapq.heappush(self._due, (time.monotonic() + delay, number, fire))
            self._live.add(number)
            self._changed.notify_all()
        return lambda: self._cancel(number)

    def _cancel(self, number: int) -> None:
        with self._changed:
            self._live.discard(number)
            self._changed.notify_all()

    def start(self) -> None:
        """Begin firing. Raises when the thread cannot start, and the daemon's boot then fails."""
        with self._changed:
            if self._thread is not None:
                return
            thread = threading.Thread(target=self._run, name="wake-clock", daemon=True)
            thread.start()  # it waits for this lock, and so reads the next line's value
            self._thread = thread

    def stop(self) -> None:
        """Fire nothing more until the next :meth:`start`."""
        with self._changed:
            self._thread = None
            self._changed.notify_all()

    def _run(self) -> None:
        me = threading.current_thread()
        while True:
            with self._changed:
                while True:
                    if self._thread is not me:
                        return
                    while self._due and self._due[0][1] not in self._live:
                        heapq.heappop(self._due)  # cancelled
                    wait = self._due[0][0] - time.monotonic() if self._due else None
                    if wait is not None and wait <= 0:
                        break
                    self._changed.wait(wait)
                _, number, fire = heapq.heappop(self._due)
                self._live.discard(number)
            try:
                fire()
            except Exception:  # noqa: BLE001 — one wait's defect must never end the others
                logger.exception("event=wake_clock_failed")


@dataclass(frozen=True, slots=True)
class Scheduled:
    """A retry the schedule has just armed: the attempt it will be, and when."""

    attempt: WakeAttempt
    delay: float
    retry_at: datetime


@dataclass(frozen=True, slots=True)
class Dispatch:
    """What the schedule knows about a dispatch as it begins (:meth:`RetrySchedule.begin`).

    ``attempt`` is the delivery's attempt; ``paused_at`` is when it began to wait at the wake
    lock, set only when this dispatch is a paused delivery coming back; ``discarded`` says an
    operator threw this very dispatch away after it was queued, so it ends unrun.
    """

    attempt: WakeAttempt
    paused_at: datetime | None = None
    discarded: bool = False


@dataclass(frozen=True, slots=True)
class WaitingDelivery:
    """One delivery that waits, or that a discard threw away: what it is, and waiting as what."""

    event: Event
    attempt: WakeAttempt
    paused: bool
    #: Its time came and it was submitted to the agent's queue, where it has not started yet.
    #: A discard leaves it a tombstone, which ends it there.
    queued: bool


@dataclass(slots=True)
class _Waiting:
    agent: Agent
    event: Event
    #: The attempt this retry will be when it runs.
    number: int
    retry_at: datetime
    #: When it began to wait at the wake lock; ``None`` for a retry waiting out its step.
    paused_at: datetime | None = None
    #: Waiting on its agent's lock, read by the agent's one poll, with no timer of its own.
    at_lock: bool = False
    #: Set when its time came and it was submitted, until the dispatch says how it ended.
    due: bool = False
    #: Set when that dispatch began: a running wake is never waiting, so no discard takes it.
    running: bool = False
    cancel: Callable[[], None] | None = None
    #: The scheduling dispatch's context, which the retry is submitted in, so a line about it
    #: renders as that dispatch's did. Never persisted: a restored retry renders as itself.
    context: contextvars.Context | None = None


class RetrySchedule:
    """The deliveries waiting for a retry — see the module docstring.

    Thread-safe: consulted and changed from the wake threads and fired from the clock's thread,
    under one lock held for a dictionary operation and the file write, never across a wake.
    Keyed by the agent and :attr:`~basecradle_router.models.Event.dedup_key`, so a delivery
    is one schedule however many agents a platform event reaches.
    """

    def __init__(
        self,
        path: str | None = None,
        *,
        delays: tuple[float, ...] = DEFAULT_DELAYS,
        resolve: Resolve | None = None,
        arm: Arm | None = None,
        now: Callable[[], datetime] = _utcnow,
        pause_poll: float = DEFAULT_PAUSE_POLL,
    ) -> None:
        if any(delay < 0 for delay in delays):
            raise ValueError(f"a retry delay is never negative, got {delays}")
        if pause_poll <= 0:
            raise ValueError(f"a pause poll is positive, got {pause_poll}")
        self.path = path
        self._delays = delays
        #: The daemon's own clock, or ``None`` when a test fires what is armed by hand.
        self._clock = _Clock() if arm is None else None
        self._arm: Arm = arm or self._clock  # type: ignore[assignment]
        self._now = now
        self._pause_poll = pause_poll
        self._lock = threading.Lock()
        self._waiting: dict[tuple[str, str], _Waiting] = {}
        #: Deliveries a discard caught after they were submitted: their dispatch ends unrun.
        #: Memory only, by event identity, so a duplicate (a new object) is never caught.
        self._discarded: dict[tuple[str, str], Event] = {}
        self._submit: Submit | None = None
        self._held: Held | None = None
        #: The one lock poll of each agent with deliveries paused at its lock: its cancel.
        self._polls: dict[str, Callable[[], None]] = {}
        self._write_failed = False
        if path:
            removed = statefile.remove_orphaned_temps(path, prefix=_TEMP_PREFIX)
            if removed:
                logger.warning(
                    "event=wake_retries_orphaned_temps_removed %s",
                    log_fields(dir=statefile.directory_of(path), removed=",".join(removed)),
                )
            self._restore(path, resolve)

    @property
    def attempts(self) -> int:
        """How many attempts a delivery gets: the first wake, then one per wait."""
        return len(self._delays) + 1

    def pending(self, agent_key: str, event: Event) -> str | None:
        """How ``event``'s delivery waits when it is waiting and not yet due, else ``None``.

        ``"pause"`` for a delivery paused at the wake lock, ``"retry"`` for a scheduled retry.
        """
        with self._lock:
            waiting = self._waiting.get((agent_key, event.dedup_key))
            if waiting is None or waiting.due:
                return None
            return "pause" if waiting.paused_at is not None else "retry"

    def cancel_covered(self, agent_key: str, event: Event, started_at: datetime) -> list[Event]:
        """A wake of ``event``'s stream succeeded from ``started_at``: end what it covered.

        The coverage rule, applied to what is waiting: a waiting delivery of the same agent's
        same stream whose event happened before the successful session started was read by
        it, so its work is done. A retry already due is left to its dispatch, which collapses
        it the same way. Returns the deliveries cancelled, for their lines.
        """
        if event.occurred_at is None:
            return []
        with self._lock:
            covered = [
                key
                for key, waiting in self._waiting.items()
                if key[0] == agent_key
                and not waiting.due
                and waiting.event.stream_key == event.stream_key
                and waiting.event.occurred_at is not None
                and waiting.event.occurred_at < started_at
            ]
            cancelled = []
            for key in covered:
                waiting = self._waiting.pop(key)
                if waiting.cancel is not None:
                    waiting.cancel()
                cancelled.append(waiting.event)
            if cancelled:
                self._reap_poll_locked(agent_key)
                self._flush_locked()
        return cancelled

    def begin(self, agent_key: str, event: Event) -> Dispatch:
        """A dispatch of ``event`` begins: which attempt it is, and whether it comes back.

        A due delivery is now running, so no discard takes it from here on. A dispatch a
        discard caught in the queue is answered ``discarded`` once, and its tombstone is gone.
        """
        key = (agent_key, event.dedup_key)
        with self._lock:
            if self._discarded.get(key) is event:
                del self._discarded[key]
                return Dispatch(WakeAttempt(1, self.attempts), discarded=True)
            waiting = self._waiting.get(key)
            if waiting is None or not waiting.due:
                return Dispatch(WakeAttempt(1, self.attempts))
            waiting.running = True
            return Dispatch(WakeAttempt(waiting.number, self.attempts), waiting.paused_at)

    def schedule(self, agent: Agent, event: Event, failed: WakeAttempt) -> Scheduled | None:
        """``failed`` ended temporarily: arm the next attempt, or ``None`` when none is left."""
        number = failed.number + 1
        if number > self.attempts:
            return None
        return self._arm_next(agent, event, number, self._delays[failed.number - 1])

    def pause(
        self,
        agent: Agent,
        event: Event,
        attempt: WakeAttempt,
        *,
        since: datetime | None = None,
        delay: float | None = None,
    ) -> datetime:
        """``attempt`` cannot run yet: it waits, keeping its number, and runs when it can.

        A pause spends no attempt: the delivery runs as ``attempt`` when it comes back, with
        its whole schedule still ahead of it. Without ``delay`` it waits on its agent's lock,
        read by the agent's one poll. With ``delay`` (the caller knows how long the thing it
        waits on lasts: the breaker's cooldown) it waits that long on a timer of its own, and
        then on the lock if the lock has been taken meanwhile. ``since`` is when it first
        began to wait, kept across every re-arm so the wait is measured whole. Returns that
        moment.
        """
        paused_at = since if since is not None else self._now()
        wait = self._pause_poll if delay is None else max(delay, 0.0)
        self._arm_next(
            agent, event, attempt.number, wait, paused_at=paused_at, at_lock=delay is None
        )
        return paused_at

    def waiting_for(self, agent_key: str) -> list[WaitingDelivery]:
        """Every delivery waiting for ``agent_key``: exactly what :meth:`discard` would take.

        A read: nothing is armed, cancelled, marked or written.
        """
        with self._lock:
            return [self._as_waiting(w) for w in self._waiting_locked(agent_key).values()]

    def thrown_in_queue(self, agent_key: str) -> list[Event]:
        """The deliveries a discard took that are still in the agent's queue, to end unrun there."""
        with self._lock:
            return [event for key, event in self._discarded.items() if key[0] == agent_key]

    def _waiting_locked(self, agent_key: str) -> dict[tuple[str, str], _Waiting]:
        """The one rule for what waits for an agent: its deliveries, but never a running wake."""
        return {
            key: waiting
            for key, waiting in self._waiting.items()
            if key[0] == agent_key and not waiting.running
        }

    def _as_waiting(self, waiting: _Waiting) -> WaitingDelivery:
        return WaitingDelivery(
            waiting.event,
            WakeAttempt(waiting.number, self.attempts),
            paused=waiting.paused_at is not None,
            queued=waiting.due,
        )

    def discard(self, agent_key: str) -> list[WaitingDelivery]:
        """Throw away every delivery waiting for ``agent_key``, once — an operator's act.

        Paused deliveries and scheduled retries alike, and one whose time came and sits in the
        agent's queue (its tombstone ends its dispatch unrun). A running wake is not waiting
        and is never taken; nor is anything of another agent. Nor is a dispatch already under
        way when it runs, which has not met the lock yet: like a delivery queued behind a
        running wake, it pauses if it meets a held lock, and a discard after that takes it.

        The file is written once, and first: when it cannot be written this raises
        :class:`OSError` and nothing is discarded. A discard the file does not hold would come
        back at the next start, after the journal said it was thrown away.
        """
        with self._lock:
            taken = self._waiting_locked(agent_key)
            if not taken:
                return []
            before = self._waiting
            self._waiting = {key: w for key, w in before.items() if key not in taken}
            try:
                self._write_locked()
            except OSError:
                self._waiting = before
                raise
            thrown: list[WaitingDelivery] = []
            for key, waiting in taken.items():
                if waiting.cancel is not None:
                    waiting.cancel()
                    waiting.cancel = None
                if waiting.due:
                    self._discarded[key] = waiting.event
                thrown.append(self._as_waiting(waiting))
            self._reap_poll_locked(agent_key)
        return thrown

    def settle(self, agent_key: str, event: Event) -> None:
        """The due delivery ``event`` has been dispatched and ended: its schedule is over.

        Called on every way out of a dispatch; a delivery the schedule does not hold as due
        is left alone. One that ended temporarily again, or was paused again, was re-armed
        in the meantime and is no longer due; anything else (a success, a collapse into a
        wake that covered it, a drop, a refusal, a crash, a stop, the last attempt spent)
        ends the schedule here.
        """
        with self._lock:
            key = (agent_key, event.dedup_key)
            waiting = self._waiting.get(key)
            if waiting is None or not waiting.due:
                return
            del self._waiting[key]
            self._flush_locked()

    def start(self, submit: Submit, *, held: Held | None = None) -> None:
        """Begin firing retries into ``submit``, the restored ones included.

        ``held`` answers whether an agent's wake lock still holds, without a line: an agent's
        poll reads it and keeps its paused deliveries out of the queue while it is true.
        Without it, a paused delivery is submitted at each poll and its dispatch pauses it
        again. An agent with deliveries paused at its lock is polled at once.
        """
        if self._clock is not None:
            self._clock.start()
        with self._lock:
            self._submit = submit
            self._held = held
            for key, waiting in self._waiting.items():
                if waiting.due:
                    continue
                if waiting.at_lock:
                    self._poll_locked(key[0], 0.0)
                elif waiting.cancel is None:
                    self._arm_locked(key, waiting)

    def stop(self) -> None:
        """Fire nothing more. What is waiting stays in the file for the next start."""
        if self._clock is not None:
            self._clock.stop()
        with self._lock:
            self._submit = None
            for waiting in self._waiting.values():
                if waiting.cancel is not None:
                    waiting.cancel()
                    waiting.cancel = None
            for cancel in self._polls.values():
                cancel()
            self._polls.clear()

    def waiting(self) -> list[tuple[str, str, int, datetime]]:
        """``(agent, delivery, attempt, retry_at)`` for each waiting retry — for tests."""
        with self._lock:
            return sorted(
                (agent, w.event.delivery_id, w.number, w.retry_at)
                for (agent, _), w in self._waiting.items()
            )

    def paused(self) -> list[tuple[str, str, datetime]]:
        """``(agent, delivery, paused_at)`` for each paused delivery — for tests."""
        with self._lock:
            return sorted(
                (agent, w.event.delivery_id, w.paused_at)
                for (agent, _), w in self._waiting.items()
                if w.paused_at is not None
            )

    def _arm_next(
        self,
        agent: Agent,
        event: Event,
        number: int,
        delay: float,
        *,
        paused_at: datetime | None = None,
        at_lock: bool = False,
    ) -> Scheduled:
        key = (agent.harness_key, event.dedup_key)
        retry_at = self._now() + timedelta(seconds=delay)
        with self._lock:
            known = self._waiting.get(key)
            if known is not None and known.cancel is not None:
                known.cancel()
            waiting = _Waiting(
                agent,
                event,
                number,
                retry_at,
                paused_at=paused_at,
                at_lock=at_lock,
                context=contextvars.copy_context(),
            )
            self._waiting[key] = waiting
            self._flush_locked()  # on disk first, so nothing after this can lose it
            if self._submit is not None:
                if at_lock:
                    self._poll_locked(key[0], self._pause_poll)
                else:
                    self._arm_locked(key, waiting)
        return Scheduled(WakeAttempt(number, self.attempts), delay, retry_at)

    def _arm_locked(self, key: tuple[str, str], waiting: _Waiting) -> None:
        delay = max(0.0, (waiting.retry_at - self._now()).total_seconds())
        waiting.cancel = self._arm(delay, lambda: self._fire(key, waiting))

    def _poll_locked(self, agent_key: str, delay: float) -> None:
        """Arm ``agent_key``'s one lock poll, unless it is armed. Caller holds ``_lock``."""
        if agent_key in self._polls or self._submit is None:
            return
        token: list[Callable[[], None]] = []
        cancel = self._arm(delay, lambda: self._fire_poll(agent_key, token))
        token.append(cancel)
        self._polls[agent_key] = cancel

    def _reap_poll_locked(self, agent_key: str) -> None:
        """Cancel ``agent_key``'s poll when nothing waits on its lock. Caller holds ``_lock``."""
        if any(
            key[0] == agent_key and waiting.at_lock and not waiting.due
            for key, waiting in self._waiting.items()
        ):
            return
        cancel = self._polls.pop(agent_key, None)
        if cancel is not None:
            cancel()

    def _fire_poll(self, agent_key: str, token: list[Callable[[], None]]) -> None:
        """Read ``agent_key``'s lock once; once it clears, send all it held to the queue."""
        with self._lock:
            # Only the poll this timer belongs to may fire: one cancelled, replaced or
            # stopped since leaves this one with nothing to do.
            if self._polls.get(agent_key) is not token[0] or self._submit is None:
                return
            held = self._held
        # Outside the schedule's lock: it is a file read.
        still_held = held is not None and self._still_held(held, agent_key)
        with self._lock:
            if self._polls.get(agent_key) is not token[0] or self._submit is None:
                return
            del self._polls[agent_key]
            ready = [
                (key, waiting)
                for key, waiting in self._waiting.items()
                if key[0] == agent_key and waiting.at_lock and not waiting.due
            ]
            if not ready:
                return
            if still_held:
                # Silent, and nothing goes to the queue: never pending while it only waits.
                self._poll_locked(agent_key, self._pause_poll)
                return
            for _key, waiting in ready:
                waiting.due = True
            submit = self._submit
        for key, waiting in ready:
            self._submit_one(key, waiting, submit)

    def _fire(self, key: tuple[str, str], waiting: _Waiting) -> None:
        with self._lock:
            # Only the arming this timer belongs to may fire: a retry re-armed since, or
            # finished, or a schedule stopped, leaves this one with nothing to do.
            if self._waiting.get(key) is not waiting or self._submit is None:
                return
            held = self._held if waiting.paused_at is not None else None
        # A paused delivery whose own wait is over (the breaker's cooldown) reads the lock
        # first, outside the schedule's lock (it is a file read): a lock taken meanwhile
        # makes it wait on that lock, with the agent's poll, in silence.
        still_held = held is not None and self._still_held(held, key[0])
        with self._lock:
            if self._waiting.get(key) is not waiting or self._submit is None:
                return
            waiting.cancel = None
            if still_held:
                waiting.at_lock = True
                self._poll_locked(key[0], self._pause_poll)
                return
            waiting.due = True
            submit = self._submit
        self._submit_one(key, waiting, submit)

    def _submit_one(self, key: tuple[str, str], waiting: _Waiting, submit: Submit) -> None:
        """Hand one due delivery to the agent's queue, in its scheduling dispatch's context."""
        context = waiting.context or contextvars.Context()
        try:
            context.run(submit, waiting.agent, waiting.event)
        except Exception:  # noqa: BLE001 — a timer thread must never die on a defect
            with self._lock:
                # Never dispatched, so never due: it stays in the file, and the next start
                # (this daemon's, or the next one's) arms it again. A discard that caught it
                # in the meantime left a tombstone no dispatch will ever read: gone with it.
                if self._waiting.get(key) is waiting:
                    waiting.due = False
                if self._discarded.get(key) is waiting.event:
                    del self._discarded[key]
            logger.exception(
                "event=wake_retry_unsubmitted %s",
                log_fields(
                    delivery=waiting.event.delivery_id,
                    agent=key[0],
                    source=waiting.event.source,
                    timeline=waiting.event.timeline,
                ),
            )

    @staticmethod
    def _still_held(held: Held, agent_key: str) -> bool:
        """``held``'s answer; a defect in it reads as cleared, and the dispatch decides."""
        try:
            return held(agent_key)
        except Exception:  # noqa: BLE001 — a timer thread must never die on a defect
            logger.exception("event=wake_pause_unread %s", log_fields(agent=agent_key))
            return False

    def _restore(self, path: str, resolve: Resolve | None) -> None:
        entries = _load(path)
        for raw in entries:
            try:
                event = _event_from_json(raw["event"])
                agent_key = str(raw["agent"])
                number = int(raw["attempt"])
                retry_at = datetime.fromisoformat(str(raw["retry_at"]).replace("Z", "+00:00"))
                paused_raw = raw.get("paused_at")
                paused_at = (
                    None
                    if paused_raw is None
                    else datetime.fromisoformat(str(paused_raw).replace("Z", "+00:00"))
                )
                # A pause spends no attempt, so a paused delivery may still be on its first.
                first = 1 if paused_at is not None else 2
                if not first <= number <= self.attempts or retry_at.tzinfo is None:
                    raise ValueError(f"attempt {number} or retry_at {retry_at} is not one")
                if paused_at is not None and paused_at.tzinfo is None:
                    raise ValueError(f"paused_at {paused_at} is not one")
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning(
                    "event=wake_retry_unrestored %s",
                    log_fields(path=path, reason="unreadable", error=exc),
                )
                continue
            agent = resolve(event) if resolve is not None else None
            if agent is None or agent.harness_key != agent_key:
                # The registry no longer wakes this agent for this delivery: there is no
                # one to retry it for, and guessing at another would wake the wrong agent.
                logger.warning(
                    "event=wake_retry_unrestored %s",
                    log_fields(
                        delivery=event.delivery_id,
                        agent=agent_key,
                        source=event.source,
                        timeline=event.timeline,
                        reason="unresolved",
                    ),
                )
                continue
            # A paused delivery comes back waiting on its agent's lock, whatever it waited on
            # before: a restart forgets the breaker's window, and the lock is read at once.
            self._waiting[(agent_key, event.dedup_key)] = _Waiting(
                agent, event, number, retry_at, paused_at=paused_at, at_lock=paused_at is not None
            )
        if self._waiting:
            logger.info(
                "event=wake_retries_restored %s", log_fields(path=path, count=len(self._waiting))
            )
        if len(entries) != len(self._waiting):
            # What could not be restored is gone from the file too, never read again.
            with self._lock:
                self._flush_locked()

    def _flush_locked(self) -> None:
        """Write what is waiting, whole. Caller holds ``_lock``. Never raises."""
        try:
            self._write_locked()
        except OSError as exc:
            if not self._write_failed:
                self._write_failed = True
                logger.warning(
                    "event=wake_retries_write_failed %s "
                    "(waiting retries are now in memory only, and a restart loses them)",
                    log_fields(path=self.path, detail=exc),
                )

    def _write_locked(self) -> None:
        """:meth:`_flush_locked`, raising :class:`OSError` when the file cannot be written."""
        if self.path is None:
            return
        document = {
            "version": RETRY_VERSION,
            "retries": [
                {
                    "agent": agent,
                    "attempt": waiting.number,
                    "retry_at": _instant(waiting.retry_at),
                    "event": _event_json(waiting.event),
                    # Only on a paused delivery, so a retry is written exactly as #527 wrote
                    # it. A daemon from before #570 restores a paused retry (attempt 2 on) as
                    # a plain retry and drops a paused first wake, with one line each.
                    **(
                        {}
                        if waiting.paused_at is None
                        else {"paused_at": _instant(waiting.paused_at)}
                    ),
                }
                for (agent, _), waiting in sorted(self._waiting.items())
            ],
        }
        # 0600: it names timelines and triggers, and nothing but this daemon reads it.
        statefile.atomic_write(
            self.path,
            json.dumps(document, indent=2, sort_keys=True),
            prefix=_TEMP_PREFIX,
            mode=0o600,
        )
        self._write_failed = False  # so a file that breaks again says so again


def _load(path: str) -> list[dict]:
    """The waiting entries in ``path``, or none. Never raises."""
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        logger.warning(
            "event=wake_retry_unrestored %s", log_fields(path=path, reason="unreadable", error=exc)
        )
        return []
    if not isinstance(document, dict) or document.get("version") != RETRY_VERSION:
        logger.warning(
            "event=wake_retry_unrestored %s",
            log_fields(path=path, reason="unknown_version"),
        )
        return []
    retries = document.get("retries")
    if not isinstance(retries, list):
        return []
    return [entry for entry in retries if isinstance(entry, dict)]


def _event_json(event: Event) -> dict:
    origin = event.origin
    return {
        "source": event.source,
        "kind": event.kind.value,
        "recipient": {"by": event.recipient.by, "value": event.recipient.value},
        "wake_arg": event.wake_arg,
        "delivery_id": event.delivery_id,
        "origin": None
        if origin is None
        else {
            "repo": origin.repo,
            "number": origin.number,
            "url": origin.url,
            "title": origin.title,
        },
        "occurred_at": None if event.occurred_at is None else _instant(event.occurred_at),
        "event_type": event.event_type,
        "timeline": event.timeline,
    }


def _event_from_json(raw: object) -> Event:
    if not isinstance(raw, dict):
        raise ValueError("an event is an object")
    origin = raw.get("origin")
    occurred_at = raw.get("occurred_at")
    recipient = raw["recipient"]
    if not isinstance(recipient, dict):
        raise ValueError("a recipient is an object")
    return Event(
        source=raw["source"],
        kind=EventKind(raw["kind"]),
        recipient=Recipient(by=recipient["by"], value=recipient["value"]),
        wake_arg=raw["wake_arg"],
        delivery_id=raw["delivery_id"],
        origin=None
        if origin is None
        else IssueRef(
            repo=origin["repo"], number=origin["number"], url=origin["url"], title=origin["title"]
        ),
        occurred_at=None
        if occurred_at is None
        else datetime.fromisoformat(str(occurred_at).replace("Z", "+00:00")),
        event_type=raw.get("event_type"),
        timeline=raw.get("timeline"),
    )
