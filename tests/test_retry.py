"""A temporarily failed wake is retried at about 1, 5 and 30 minutes; a success ends it (#527).

On 2026-11-02 two wakes died on a vendor's 429 and the reply never came: the router's three
attempts fell inside ten seconds, and the outage outlasted them. These pin the job queue's
rule that replaced them, through the real pipeline with the wake mocked at its boundary and
the timers fired by hand, so nothing waits:

- only exit 75 (``EX_TEMPFAIL``) earns the schedule, leaving the quick retry at once; every
  other exit keeps its three quick tries and its ``outcome=failed``;
- each delivery has its own schedule, its attempts at about 1, 5 and 30 minutes, the last
  one's failure the delivery's failure;
- a success cancels the retries left: the retry's own, by scheduling nothing more, and a
  newer delivery's, by covering the waiting retry so it collapses at dispatch;
- the wake is told which attempt it is; a stop ends the schedule; and a schedule survives a
  restart;
- a wake lock pauses a delivery, a first wake as much as a retry: it waits in silence,
  spends no attempt, runs once when the lock clears, and is never dropped by the breaker on
  the way back; and an operator's discard throws away what waits, and only that (#570).

Cast: Nova Digital (``nova``), a harness agent, woken for John Doe's (``john``) messages on
her timeline. Every id is a fabricated, well-formed UUIDv7.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType

import pytest

from basecradle_router.breaker import BreakerConfig, WakeRateBreaker
from basecradle_router.config import Config
from basecradle_router.evidence import EvidenceStore
from basecradle_router.models import Agent, Event, EventKind, IssueRef, Recipient, WakeKind
from basecradle_router.pipeline import Outcome, Pipeline, PipelineResult, Stage
from basecradle_router.retry import DEFAULT_DELAYS, RetrySchedule
from basecradle_router.retry import _Clock as _DaemonClock
from basecradle_router.routes import RouteRegistry
from basecradle_router.wake import (
    ATTEMPT_ENV,
    ATTEMPTS_ENV,
    HomeServerWaker,
    SubprocessWaker,
    WakeAttempt,
    WakeError,
    WakeInvocation,
    WakeResult,
    WakeStopped,
    WakeTempFailed,
    WakeTry,
)
from basecradle_router.wakelock import WakeLockDecision, WakeLockState

#: The first of three quick tries (#533).
FIRST_TRY = WakeTry(1, 3)

NOVA = Agent(
    key="nova",
    os_user="nova",
    clone_path="/home/nova/harness",
    wake_kind=WakeKind.HARNESS,
    recipient_uuid="01a161c5-9ff1-76f8-a04c-c476e36c30b7",
    wake_bin="/home/nova/venv/bin/basecradle-harness-wake",
)
TIMELINE = "0192aaaa-bbbb-7ccc-8ddd-eeeeffff0001"
START = datetime(2026, 11, 2, 3, 0, 0, tzinfo=timezone.utc)

_ids = itertools.count(1)


def _event(*, at: datetime = START, source: str = "basecradle", timeline: str = TIMELINE) -> Event:
    return Event(
        source=source,
        kind=EventKind.PLATFORM_EVENT,
        recipient=Recipient(by="recipient_uuid", value=NOVA.recipient_uuid or ""),
        wake_arg=timeline,
        delivery_id=f"0192f3a4-5b6c-7d8e-9f01-{next(_ids):012x}",
        occurred_at=at,
        event_type="message.created",
        timeline=timeline,
    )


def _tempfail() -> WakeTempFailed:
    return WakeTempFailed("wake of nova exited 75: rate limited", exit_code=75)


class _Clock:
    """The wall clock the pipeline and the schedule share; a test moves it."""

    def __init__(self) -> None:
        self.at = START

    def __call__(self) -> datetime:
        return self.at


class _Timers:
    """The schedule's :data:`~basecradle_router.retry.Arm`: records each arming, fires by hand."""

    def __init__(self) -> None:
        self.armed: list[tuple[float, Callable[[], None], list[bool]]] = []

    def __call__(self, delay: float, fire: Callable[[], None]) -> Callable[[], None]:
        cancelled = [False]
        self.armed.append((delay, fire, cancelled))
        return lambda: cancelled.__setitem__(0, True)

    @property
    def live(self) -> list[float]:
        return [delay for delay, _, cancelled in self.armed if not cancelled[0]]

    def fire_next(self) -> None:
        for _delay, fire, cancelled in self.armed:
            if not cancelled[0]:
                cancelled[0] = True
                fire()
                return
        raise AssertionError("no retry is armed")


class _Waker:
    """Answers each wake from ``script`` in order (an exception is raised); records attempts."""

    def __init__(self, *script: object) -> None:
        self.script = list(script)
        self.calls: list[tuple[str, WakeAttempt | None]] = []

    def wake(
        self, agent: Agent, event: Event, attempt: WakeAttempt | None = None, *, quick_try: WakeTry
    ) -> WakeResult:
        self.calls.append((event.delivery_id, attempt))
        answer = self.script.pop(0) if self.script else WakeResult(0)
        if isinstance(answer, BaseException):
            raise answer
        assert isinstance(answer, WakeResult)
        return answer


class _Lock:
    """A wake-lock guard that is held while ``held`` is set."""

    def __init__(self) -> None:
        self.held = False

    def check(
        self, agent: str, *, source: str | None = None, refuses: bool = True
    ) -> WakeLockDecision:
        return self.inspect(agent)

    def inspect(self, agent: str) -> WakeLockDecision:
        if self.held:
            return WakeLockDecision(
                WakeLockState.HELD,
                detail="wake_lock_held until 2026-11-02T04:00:00+00:00",
                lock_reason="wake_hold",
                expires_at="2026-11-02T04:00:00+00:00",
            )
        return WakeLockDecision(WakeLockState.ABSENT)


class _Rig:
    """The pipeline, its schedule and its queue, with every boundary in the test's hand."""

    def __init__(
        self, waker: _Waker, *, path: str | None = None, breaker: WakeRateBreaker | None = None
    ) -> None:
        self.clock = _Clock()
        self.timers = _Timers()
        self.waker = waker
        self.lock = _Lock()
        self.results: list[PipelineResult] = []
        self.retries = self.schedule(path)
        self.pipeline = Pipeline(
            registry=RouteRegistry(),
            config=Config(
                agents=MappingProxyType({NOVA.key: NOVA}),
                enabled_routes=frozenset({"basecradle"}),
                webhook_secrets=MappingProxyType({}),
            ),
            waker=waker,  # type: ignore[arg-type]
            wake_lock=self.lock,  # type: ignore[arg-type]
            retries=self.retries,
            evidence=EvidenceStore(None),
            sleep=lambda _s: None,
            now=self.clock,
            **({} if breaker is None else {"breaker": breaker}),
        )

    def schedule(self, path: str | None) -> RetrySchedule:
        schedule = RetrySchedule(
            path, resolve=lambda _e: NOVA, arm=self.timers, now=lambda: self.clock.at
        )
        schedule.start(self.dispatch, held=lambda _agent: self.lock.held)
        return schedule

    def dispatch(self, agent: Agent, event: Event) -> None:
        """What the scheduler does with a submit: run the slow half, here and now."""
        result = PipelineResult()
        self.results.append(result)
        self.pipeline.execute(agent, event, result)

    def deliver(self, event: Event) -> PipelineResult:
        self.dispatch(NOVA, event)
        return self.results[-1]

    def after(self, seconds: float) -> PipelineResult:
        """Let ``seconds`` pass, fire the next armed timer, and return its first dispatch.

        A retry's timer dispatches one delivery; an agent's lock poll, once the lock has
        cleared, dispatches every delivery paused for that agent (:meth:`released`).
        """
        return self.released(seconds)[0]

    def released(self, seconds: float) -> list[PipelineResult]:
        """Let ``seconds`` pass, fire the next armed timer, and return every dispatch it made."""
        self.clock.at += timedelta(seconds=seconds)
        before = len(self.results)
        self.timers.fire_next()
        assert len(self.results) > before, "the retry was never dispatched"
        return self.results[before:]

    def poll(self, seconds: float = 10.0) -> None:
        """Let ``seconds`` pass and fire the next armed timer, which dispatches nothing."""
        self.clock.at += timedelta(seconds=seconds)
        before = len(self.results)
        self.timers.fire_next()
        assert len(self.results) == before, "a paused delivery was dispatched under the lock"


def _wake_stage(result: PipelineResult) -> tuple[Stage, Outcome]:
    return result.stages[-1]


def _lines(caplog: pytest.LogCaptureFixture, head: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if head in r.getMessage()]


# --- the schedule ---------------------------------------------------------------------------


def test_a_temporary_failure_is_retried_at_about_1_5_and_30_minutes_then_given_up() -> None:
    rig = _Rig(_Waker(_tempfail(), _tempfail(), _tempfail(), _tempfail()))
    first = rig.deliver(_event())
    assert _wake_stage(first) == (Stage.WAKE, Outcome.DEFERRED)
    assert rig.timers.live == [60.0]

    second = rig.after(60)
    assert _wake_stage(second) == (Stage.WAKE, Outcome.DEFERRED)
    assert rig.timers.live == [300.0]
    third = rig.after(300)
    assert _wake_stage(third) == (Stage.WAKE, Outcome.DEFERRED)
    assert rig.timers.live == [1800.0]

    last = rig.after(1800)
    assert _wake_stage(last) == (Stage.WAKE, Outcome.FAILED)
    assert "attempts=4" in last.records[-1].detail
    assert rig.timers.live == []
    assert rig.retries.waiting() == []
    assert [attempt for _, attempt in rig.waker.calls] == [
        WakeAttempt(1, 4),
        WakeAttempt(2, 4),
        WakeAttempt(3, 4),
        WakeAttempt(4, 4),
    ]
    assert DEFAULT_DELAYS == (60.0, 300.0, 1800.0)


def test_a_temporary_failure_leaves_the_quick_retry_at_once() -> None:
    # Three tries in ten seconds is exactly what an outage outlasts: exit 75 is tried once.
    rig = _Rig(_Waker(_tempfail()))
    rig.deliver(_event())
    assert len(rig.waker.calls) == 1


def test_any_other_failure_keeps_its_three_quick_tries_and_its_failure() -> None:
    crash = WakeError("wake of nova exited 1: boom", exit_code=1)
    rig = _Rig(_Waker(crash, crash, crash))
    result = rig.deliver(_event())
    assert _wake_stage(result) == (Stage.WAKE, Outcome.FAILED)
    assert len(rig.waker.calls) == 3
    assert rig.retries.waiting() == [] and rig.timers.live == []


def test_the_retry_that_succeeds_ends_its_schedule_and_marks_its_delivery_done() -> None:
    rig = _Rig(_Waker(_tempfail(), WakeResult(0)))
    event = _event()
    rig.deliver(event)
    retried = rig.after(60)
    assert _wake_stage(retried) == (Stage.WAKE, Outcome.OK)
    assert rig.retries.waiting() == [] and rig.timers.live == []
    # Done means done: the same delivery again is a duplicate, never a second reply.
    again = rig.deliver(event)
    assert _wake_stage(again) == (Stage.DEDUP, Outcome.IGNORED)
    assert len(rig.waker.calls) == 2


def test_a_newer_deliverys_success_cancels_the_retries_left(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The waiting retry's work is done once a later wake on its timeline succeeds: the session
    # started after its event, so it read it. It is cancelled then, never run.
    caplog.set_level(logging.INFO, logger="basecradle_router")
    rig = _Rig(_Waker(_tempfail(), WakeResult(0)))
    waiting = _event(at=START)
    rig.deliver(waiting)
    rig.clock.at = START + timedelta(seconds=30)
    newer = _event(at=START + timedelta(seconds=20))
    assert _wake_stage(rig.deliver(newer)) == (Stage.WAKE, Outcome.OK)
    assert rig.retries.waiting() == [] and rig.timers.live == []
    assert len(rig.waker.calls) == 2
    (line,) = [m for m in _lines(caplog, "decision=coalesced") if waiting.delivery_id in m]
    assert f"into={newer.delivery_id}" in line


def test_a_success_cancels_only_what_it_read() -> None:
    # Another timeline's retry, and one whose event came after the session started, stand.
    rig = _Rig(_Waker(_tempfail(), _tempfail(), WakeResult(0)))
    other = Event(
        source="basecradle",
        kind=EventKind.PLATFORM_EVENT,
        recipient=Recipient(by="recipient_uuid", value=NOVA.recipient_uuid or ""),
        wake_arg="0192aaaa-bbbb-7ccc-8ddd-eeeeffff0002",
        delivery_id="0192f3a4-5b6c-7d8e-9f01-0000000000bb",
        occurred_at=START,
    )
    later = _event(at=START + timedelta(seconds=40))
    rig.deliver(other)
    rig.deliver(later)
    rig.clock.at = START + timedelta(seconds=30)
    rig.deliver(_event(at=START + timedelta(seconds=10)))
    assert sorted(d for _, d, _, _ in rig.retries.waiting()) == sorted(
        [other.delivery_id, later.delivery_id]
    )


def test_a_cancelled_retry_stays_cancelled_across_a_restart(tmp_path: Path) -> None:
    path = str(tmp_path / "wake-retries.json")
    rig = _Rig(_Waker(_tempfail(), WakeResult(0)), path=path)
    rig.deliver(_event(at=START))
    rig.clock.at = START + timedelta(seconds=30)
    rig.deliver(_event(at=START + timedelta(seconds=20)))
    rig.retries.stop()
    assert rig.schedule(path).waiting() == []


def test_a_duplicate_of_a_waiting_delivery_collapses_into_its_schedule() -> None:
    # Two Apps, one GUID: the duplicate never wakes into the same outage, and never restarts
    # the waiting delivery's schedule.
    rig = _Rig(_Waker(_tempfail(), WakeResult(0)))
    event = _event()
    rig.deliver(event)
    duplicate = rig.deliver(event)
    assert duplicate.stages[-1] == (Stage.DEDUP, Outcome.IGNORED)
    assert "reason=retry_pending" in duplicate.records[-1].detail
    assert len(rig.waker.calls) == 1
    assert [(n, at) for _, _, n, at in rig.retries.waiting()] == [(2, START + timedelta(minutes=1))]
    assert _wake_stage(rig.after(60)) == (Stage.WAKE, Outcome.OK)
    assert rig.waker.calls[-1][1] == WakeAttempt(2, 4)


def test_a_retry_that_could_not_be_submitted_is_armed_again_at_the_next_start() -> None:
    timers = _Timers()
    schedule = RetrySchedule(arm=timers, now=lambda: START)

    def broken(_agent: Agent, _event: Event) -> None:
        raise RuntimeError("cannot schedule new futures after shutdown")

    schedule.start(broken)
    event = _event()
    schedule.schedule(NOVA, event, WakeAttempt(1, 4))
    timers.fire_next()
    assert schedule.begin(NOVA.harness_key, event).attempt == WakeAttempt(1, 4)  # not due
    fired: list[Event] = []
    schedule.start(lambda _a, e: fired.append(e))
    timers.fire_next()
    assert fired == [event]


def test_each_delivery_has_its_own_schedule() -> None:
    rig = _Rig(_Waker(_tempfail(), _tempfail()))
    a, b = _event(), _event()
    rig.deliver(a)
    rig.deliver(b)
    assert [(d, n) for _, d, n, _ in rig.retries.waiting()] == [
        (a.delivery_id, 2),
        (b.delivery_id, 2),
    ]
    assert rig.timers.live == [60.0, 60.0]


def test_a_stopped_retry_ends_the_schedule() -> None:
    stop = WakeStopped("stopped by SIGTERM", signal="TERM", exit_code=-15)
    rig = _Rig(_Waker(_tempfail(), stop))
    rig.deliver(_event())
    stopped = rig.after(60)
    assert _wake_stage(stopped) == (Stage.WAKE, Outcome.STOPPED)
    assert rig.retries.waiting() == [] and rig.timers.live == []


def test_a_retry_crashing_ends_the_schedule_with_todays_failure() -> None:
    crash = WakeError("wake of nova exited 1: boom", exit_code=1)
    rig = _Rig(_Waker(_tempfail(), crash, crash, crash))
    rig.deliver(_event())
    failed = rig.after(60)
    assert _wake_stage(failed) == (Stage.WAKE, Outcome.FAILED)
    assert rig.retries.waiting() == [] and rig.timers.live == []


# --- a wake lock pauses: the wake waits and runs when it clears (#570) ---------------------


def _probe() -> Event:
    return Event(
        source="probe",
        kind=EventKind.SYNTHETIC_PROBE,
        recipient=Recipient(by="harness_key", value="nova"),
        wake_arg="BCNOC1 nonce " + "a" * 64,
        delivery_id=f"0192f3a4-5b6c-7d8e-9f01-{next(_ids):012x}",
    )


def test_a_first_wake_under_the_lock_waits_and_runs_once_after_the_clear() -> None:
    # The opposite, by name, of the test that held the drop: a first wake under the lock
    # was refused and dropped (test_a_first_wake_under_the_lock_is_refused_as_it_always_was).
    rig = _Rig(_Waker())
    rig.lock.held = True
    event = _event()
    paused = rig.deliver(event)
    assert _wake_stage(paused) == (Stage.WAKE_LOCK, Outcome.PAUSED)
    assert rig.waker.calls == []
    assert rig.retries.paused() == [(NOVA.key, event.delivery_id, START)]
    assert [n for _, _, n, _ in rig.retries.waiting()] == [1]
    assert rig.timers.live == [10.0]

    for _ in range(6):
        rig.poll()  # a minute under the lock: read every 10 s, dispatched never
    rig.lock.held = False
    ran = rig.after(10)
    assert _wake_stage(ran) == (Stage.WAKE, Outcome.OK)
    assert rig.waker.calls == [(event.delivery_id, WakeAttempt(1, 4))]
    assert rig.retries.waiting() == [] and rig.timers.live == []


def test_an_expired_lock_ends_the_pause_as_a_removed_one_does(tmp_path: Path) -> None:
    # The lock's own expires_at bounds the wait: read through the daemon's real guard.
    from basecradle_router.wakelock import WakeLockGuard

    rig = _Rig(_Waker())
    guard = WakeLockGuard(lock_dir=str(tmp_path), now=lambda: rig.clock.at)
    object.__setattr__(rig.pipeline, "wake_lock", guard)
    rig.retries.start(rig.dispatch, held=rig.pipeline.lock_held)
    (tmp_path / "nova.lock").write_text(
        json.dumps(
            {
                "agent": "nova",
                "reason": "converge -> 0.230.0",
                "acquired_at": "2026-11-02T02:59:00Z",
                "expires_at": "2026-11-02T03:00:30Z",
            }
        )
    )
    assert _wake_stage(rig.deliver(_event())) == (Stage.WAKE_LOCK, Outcome.PAUSED)
    rig.poll()  # 03:00:10, held
    rig.poll()  # 03:00:20, held
    ran = rig.after(10)  # 03:00:30, expired: the lock no longer holds
    assert _wake_stage(ran) == (Stage.WAKE, Outcome.OK)
    assert (tmp_path / "nova.lock").exists()  # the router reads the lock and never touches it


def test_under_the_wake_lock_a_retry_pauses_and_is_never_dropped() -> None:
    rig = _Rig(_Waker(_tempfail(), WakeResult(0)))
    rig.deliver(_event())
    rig.lock.held = True
    held = rig.after(60)
    assert _wake_stage(held) == (Stage.WAKE_LOCK, Outcome.PAUSED)
    assert len(rig.waker.calls) == 1
    assert rig.timers.live == [10.0]
    assert [n for _, _, n, _ in rig.retries.waiting()] == [2]

    rig.poll()
    rig.lock.held = False
    ran = rig.after(10)
    assert _wake_stage(ran) == (Stage.WAKE, Outcome.OK)
    assert rig.waker.calls[-1][1] == WakeAttempt(2, 4)


def test_a_pause_never_spends_an_attempt() -> None:
    # An hour under the lock, then an outage: the delivery still has its whole schedule,
    # and a retry paused in the middle of it runs as the attempt it was.
    rig = _Rig(_Waker(_tempfail(), _tempfail(), _tempfail(), _tempfail()))
    rig.lock.held = True
    rig.deliver(_event())
    for _ in range(360):
        rig.poll()
    rig.lock.held = False
    failed = rig.after(10)
    assert _wake_stage(failed) == (Stage.WAKE, Outcome.DEFERRED)
    assert rig.waker.calls[-1][1] == WakeAttempt(1, 4)
    assert rig.retries.paused() == []  # a retry now, waiting out its step
    assert [n for _, _, n, _ in rig.retries.waiting()] == [2] and rig.timers.live == [60.0]

    rig.after(60)  # attempt 2 fails: attempt 3 at 300 s
    rig.lock.held = True
    assert _wake_stage(rig.after(300)) == (Stage.WAKE_LOCK, Outcome.PAUSED)
    rig.poll()
    rig.lock.held = False
    rig.after(10)  # attempt 3, unspent by its pause, fails: attempt 4 at 1800 s
    assert rig.waker.calls[-1][1] == WakeAttempt(3, 4)
    assert rig.timers.live == [1800.0]
    last = rig.after(1800)
    assert rig.waker.calls[-1][1] == WakeAttempt(4, 4)
    assert _wake_stage(last) == (Stage.WAKE, Outcome.FAILED)


def test_while_the_lock_holds_a_paused_wake_writes_nothing_and_never_queues(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Silent, and never dispatched, so never among the wakes the NOC's idle waits read.
    rig = _Rig(_Waker())
    rig.lock.held = True
    rig.deliver(_event())
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        for _ in range(30):
            rig.poll()  # asserts nothing was dispatched
    assert caplog.records == []


def test_a_pause_is_one_line_when_it_begins_and_one_when_it_runs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rig = _Rig(_Waker())
    rig.lock.held = True
    event = _event()
    with caplog.at_level(logging.INFO):
        rig.deliver(event)
        for _ in range(3):
            rig.poll()
        rig.lock.held = False
        rig.after(10)
    paused = _lines(caplog, "event=wake_paused")
    resumed = _lines(caplog, "event=wake_resumed")
    assert len(paused) == 1 and len(resumed) == 1
    assert paused[0].endswith(
        f"event=wake_paused delivery={event.delivery_id} agent=nova source=basecradle "
        f"timeline={TIMELINE} attempt=1/4 reason=wake_lock_held "
        "lock_reason=wake_hold expires_at=2026-11-02T04:00:00Z"
    )
    assert resumed[0].endswith(
        f"event=wake_resumed delivery={event.delivery_id} agent=nova source=basecradle "
        f"timeline={TIMELINE} attempt=1/4 "
        "paused_at=2026-11-02T03:00:00Z paused_for=40.0s"
    )
    assert _lines(caplog, "event=wake_refused") == []
    assert _lines(caplog, "event=wake_retry") == []


def test_a_success_ends_every_paused_delivery_it_read(caplog: pytest.LogCaptureFixture) -> None:
    # Many deliveries for one conversation during a pause become one wake after it.
    rig = _Rig(_Waker())
    rig.lock.held = True
    events = [_event(at=START + timedelta(seconds=n)) for n in range(3)]
    for event in events:
        rig.deliver(event)
    # One poll for the agent, however many deliveries wait on its lock.
    assert rig.timers.live == [10.0]
    rig.lock.held = False
    with caplog.at_level(logging.INFO):
        released = rig.released(10)
    assert len(released) == 3
    assert len(rig.waker.calls) == 1
    assert rig.retries.waiting() == [] and rig.timers.live == []
    assert len(_lines(caplog, "decision=coalesced")) == 2


def test_a_paused_wake_survives_a_restart(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = str(tmp_path / "wake-retries.json")
    rig = _Rig(_Waker(), path=path)
    rig.lock.held = True
    event = _event()
    rig.deliver(event)
    saved = json.loads(Path(path).read_text())["retries"]
    assert [(r["attempt"], r["paused_at"]) for r in saved] == [(1, "2026-11-02T03:00:00Z")]
    rig.retries.stop()

    # A new daemon, half an hour on: its poll is overdue, so it reads the lock at once.
    rig.clock.at += timedelta(minutes=30)
    rig.retries = rig.schedule(path)
    object.__setattr__(rig.pipeline, "retries", rig.retries)
    assert rig.retries.paused() == [(NOVA.key, event.delivery_id, START)]
    assert rig.timers.live == [0.0]
    rig.poll(0)
    rig.lock.held = False
    with caplog.at_level(logging.INFO):
        ran = rig.after(10)
    assert _wake_stage(ran) == (Stage.WAKE, Outcome.OK)
    assert rig.waker.calls == [(event.delivery_id, WakeAttempt(1, 4))]
    [resumed] = _lines(caplog, "event=wake_resumed")
    assert f"timeline={TIMELINE} " in resumed  # the conversation is still named (#605)
    assert json.loads(Path(path).read_text())["retries"] == []


def test_a_retry_file_from_before_the_pause_still_restores(tmp_path: Path) -> None:
    # An entry with no paused_at is a retry, read exactly as #527 wrote it; and a paused
    # entry's attempt 1 is legal only because it is paused.
    path = tmp_path / "wake-retries.json"
    rig = _Rig(_Waker(_tempfail()), path=str(path))
    rig.deliver(_event())
    rig.retries.stop()
    document = json.loads(path.read_text())
    assert "paused_at" not in document["retries"][0]
    document["retries"][0]["attempt"] = 1
    path.write_text(json.dumps(document))
    assert rig.schedule(str(path)).waiting() == []  # a retry is never on attempt 1


def test_a_probe_never_waits() -> None:
    rig = _Rig(_Waker())
    rig.lock.held = True
    result = rig.deliver(_probe())
    assert _wake_stage(result) == (Stage.WAKE_LOCK, Outcome.IGNORED)
    assert rig.retries.waiting() == [] and rig.timers.live == []


def test_a_resumed_wake_that_is_stopped_ends_its_schedule() -> None:
    # stop-wake is unchanged: it ends the running wake and its delivery, nothing follows.
    stop = WakeStopped("stopped by SIGTERM", signal="TERM", exit_code=-15)
    rig = _Rig(_Waker(stop))
    rig.lock.held = True
    rig.deliver(_event())
    rig.lock.held = False
    assert _wake_stage(rig.after(10)) == (Stage.WAKE, Outcome.STOPPED)
    assert rig.retries.waiting() == [] and rig.timers.live == []


# --- a resumed wake meets the wake-rate breaker, and is never dropped by it ----------------

TIMELINES = [f"0192aaaa-bbbb-7ccc-8ddd-eeeeffff{n:04x}" for n in range(2, 12)]


def test_paused_conversations_all_run_after_the_clear_none_refused() -> None:
    # After a roll an agent with several conversations waiting gets several wakes close
    # together; under the default breaker every one runs.
    rig = _Rig(_Waker())
    rig.lock.held = True
    events = [_event(timeline=timeline) for timeline in TIMELINES[:5]]
    for event in events:
        rig.deliver(event)
    rig.lock.held = False
    results = rig.released(10)
    assert [_wake_stage(r) for r in results] == [(Stage.WAKE, Outcome.OK)] * len(events)
    assert all(Stage.BREAKER not in [s for s, _ in r.stages] for r in results)
    assert sorted(d for d, _ in rig.waker.calls) == sorted(e.delivery_id for e in events)


def test_a_resumed_wake_the_breaker_refuses_waits_for_it_and_is_never_dropped() -> None:
    # More resumed wakes than the cap: the breaker decides as it always did, and the ones it
    # refuses wait out its cooldown, their attempts unspent, then run. None is dropped.
    beat = [0.0]
    breaker = WakeRateBreaker(
        BreakerConfig(max_wakes=2, window=60.0, cooldown=60.0, stream_max_wakes=0),
        clock=lambda: beat[0],
    )
    rig = _Rig(_Waker(), breaker=breaker)
    rig.lock.held = True
    events = [_event(timeline=timeline) for timeline in TIMELINES[:4]]
    for event in events:
        rig.deliver(event)
    rig.lock.held = False
    first = rig.released(10)
    assert [_wake_stage(r) for r in first] == [
        (Stage.WAKE, Outcome.OK),
        (Stage.WAKE, Outcome.OK),
        (Stage.BREAKER, Outcome.PAUSED),
        (Stage.BREAKER, Outcome.PAUSED),
    ]
    assert " reason=breaker_open detail=" in first[2].records[-1].detail
    assert rig.timers.live == [60.0, 60.0]
    assert len(rig.retries.paused()) == 2

    beat[0] = 61.0  # the cooldown has passed
    second = [rig.after(60 if n == 0 else 0) for n in range(2)]
    assert [_wake_stage(r) for r in second] == [(Stage.WAKE, Outcome.OK)] * 2
    assert sorted(d for d, _ in rig.waker.calls) == sorted(e.delivery_id for e in events)
    assert {a for _, a in rig.waker.calls} == {WakeAttempt(1, 4)}
    assert rig.retries.waiting() == []


def test_a_fresh_delivery_the_breaker_refuses_is_still_dropped() -> None:
    # Only a paused delivery was promised it would run: the backstop is otherwise unchanged.
    breaker = WakeRateBreaker(BreakerConfig(max_wakes=1, window=60.0, cooldown=60.0))
    rig = _Rig(_Waker(), breaker=breaker)
    rig.deliver(_event(timeline=TIMELINES[0]))
    refused = rig.deliver(_event(timeline=TIMELINES[1]))
    assert _wake_stage(refused) == (Stage.BREAKER, Outcome.IGNORED)
    assert rig.retries.waiting() == []


# --- discard is an action: deliberate, once, logged (#570) ---------------------------------

JT = Agent(
    key="jt",
    os_user="jt",
    clone_path="/home/jt/harness",
    wake_kind=WakeKind.HARNESS,
    recipient_uuid="01a161c5-9ff1-76f8-a04c-c476e36c30b8",
    wake_bin="/home/jt/venv/bin/basecradle-harness-wake",
)


def _paused(rig: _Rig, count: int) -> list[Event]:
    rig.lock.held = True
    events = [_event(timeline=timeline) for timeline in TIMELINES[:count]]
    for event in events:
        assert _wake_stage(rig.deliver(event)) == (Stage.WAKE_LOCK, Outcome.PAUSED)
    return events


def test_discard_throws_away_what_waits_and_nothing_else() -> None:
    rig = _Rig(_Waker(_tempfail()))
    retry = _event(timeline=TIMELINES[9])
    rig.deliver(retry)  # a scheduled retry
    paused = _paused(rig, 2)  # and two paused deliveries
    rig.retries.pause(JT, _event(timeline=TIMELINES[8]), WakeAttempt(1, 4))  # another agent's

    report = rig.pipeline.discard("nova", reason="flush after the roll", by="john")
    assert sorted(item.event.delivery_id for item in report.discarded) == sorted(
        e.delivery_id for e in (retry, *paused)
    )
    assert {(item.paused, str(item.attempt)) for item in report.discarded} == {
        (False, "2/4"),
        (True, "1/4"),
    }
    assert [agent for agent, _, _, _ in rig.retries.waiting()] == ["jt"]
    assert rig.timers.live == [10.0]  # jt's poll; every one of nova's timers is cancelled


def test_a_read_says_what_a_discard_would_take_and_changes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # #627: the same deliveries, the timers, the file and every wake left as they were.
    path = tmp_path / "wake-retries.json"
    rig = _Rig(_Waker(_tempfail()), path=str(path))
    retry = _event(timeline=TIMELINES[9])
    rig.deliver(retry)
    paused = _paused(rig, 2)
    rig.retries.pause(JT, _event(timeline=TIMELINES[8]), WakeAttempt(1, 4))  # another agent's

    def state() -> tuple:
        return rig.retries.waiting(), rig.retries.paused(), rig.timers.live, path.read_bytes()

    before = state()
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        reports = [rig.pipeline.waiting("nova") for _ in range(2)]
    assert caplog.records == []
    assert state() == before
    assert reports[0] == reports[1]
    assert {(w.event.delivery_id, w.paused, str(w.attempt)) for w in reports[0].waiting} == {
        (retry.delivery_id, False, "2/4"),
        *((event.delivery_id, True, "1/4") for event in paused),
    }

    rig.lock.held = False  # and what waited runs at release, as it would have
    ran = [*rig.released(60.0), *rig.released(10.0)]  # the retry's timer, then the lock's poll
    assert [_wake_stage(result) for result in ran] == [(Stage.WAKE, Outcome.OK)] * 3
    assert rig.pipeline.waiting("nova").waiting == ()


def test_a_read_and_a_discard_name_the_same_deliveries() -> None:
    rig = _Rig(_Waker(_tempfail()))
    rig.deliver(_event(timeline=TIMELINES[9]))
    _paused(rig, 2)
    read = rig.pipeline.waiting("nova")
    thrown = rig.pipeline.discard("nova", reason="flush after the roll", by="john")
    assert read.waiting == thrown.discarded
    assert rig.pipeline.waiting("nova").waiting == ()


def test_a_read_never_counts_a_running_wake_as_waiting() -> None:
    rig = _Rig(_Waker())
    [event] = _paused(rig, 1)
    rig.retries.start(lambda _agent, _event: None)  # the queue holds it, unstarted
    rig.timers.fire_next()
    [item] = rig.pipeline.waiting("nova", queued=lambda _a: [event]).waiting
    assert item.queued is True
    rig.retries.begin(NOVA.harness_key, event)
    assert rig.pipeline.waiting("nova").waiting == ()


def test_a_read_counts_a_waiting_delivery_in_the_queue_once() -> None:
    # One that pauses between the two reads is in both, and is waiting, never queued too.
    rig = _Rig(_Waker())
    event, behind = _event(), _event(timeline=TIMELINES[5])

    def queued(_agent: str) -> list[Event]:
        rig.retries.pause(NOVA, event, WakeAttempt(1, 4))  # it paused just after this read
        return [event, behind]

    report = rig.pipeline.waiting("nova", queued=queued)
    assert [item.event for item in report.waiting] == [event]
    assert report.queued == 1


def test_a_read_after_a_discard_never_counts_what_was_thrown_away() -> None:
    # Discarded in the queue, behind a running wake: it stays there until its turn ends it.
    rig = _Rig(_Waker())
    [event] = _paused(rig, 1)
    rig.retries.start(lambda _agent, _event: None)
    rig.timers.fire_next()
    behind = _event(timeline=TIMELINES[5])
    rig.pipeline.discard("nova", reason="flush after the roll", by="john")
    report = rig.pipeline.waiting("nova", queued=lambda _a: [event, behind])
    assert (report.waiting, report.queued) == ((), 1)


def test_discard_never_takes_a_running_wake() -> None:
    timers = _Timers()
    schedule = RetrySchedule(arm=timers, now=lambda: START)
    submitted: list[Event] = []
    schedule.start(lambda _agent, event: submitted.append(event))
    event = _event()
    schedule.pause(NOVA, event, WakeAttempt(1, 4))
    timers.fire_next()  # its time came: submitted
    assert submitted == [event]
    schedule.begin(NOVA.harness_key, event)  # and its dispatch began: it is running
    assert schedule.discard(NOVA.harness_key) == []
    assert [d for _, d, _, _ in schedule.waiting()] == [event.delivery_id]


def test_a_delivery_discarded_in_the_queue_ends_unrun() -> None:
    rig = _Rig(_Waker())
    [event] = _paused(rig, 1)
    queued: list[tuple[Agent, Event]] = []
    rig.retries.start(lambda agent, e: queued.append((agent, e)), held=lambda _a: False)
    rig.timers.fire_next()  # the lock cleared: onto the agent's queue, not started
    report = rig.pipeline.discard("nova", reason="flush after the roll", by="john")
    assert [item.queued for item in report.discarded] == [True]

    result = PipelineResult()
    rig.pipeline.execute(*queued[0], result)
    assert result.stages[-1] == (Stage.DISCARD, Outcome.IGNORED)
    assert rig.waker.calls == []
    # Its tombstone is spent: the same delivery arriving again is a delivery like any other.
    rig.lock.held = False
    assert _wake_stage(rig.deliver(event)) == (Stage.WAKE, Outcome.OK)


def test_a_duplicate_never_spends_a_queued_discards_tombstone() -> None:
    rig = _Rig(_Waker())
    [event] = _paused(rig, 1)
    queued: list[tuple[Agent, Event]] = []
    rig.retries.start(lambda agent, e: queued.append((agent, e)), held=lambda _a: False)
    rig.timers.fire_next()
    rig.pipeline.discard("nova", reason="flush after the roll", by="john")
    rig.lock.held = False
    duplicate = Event(**{f: getattr(event, f) for f in event.__dataclass_fields__})
    assert _wake_stage(rig.deliver(duplicate)) == (Stage.WAKE, Outcome.OK)  # a delivery again
    result = PipelineResult()
    rig.pipeline.execute(*queued[0], result)
    assert result.stages[-1] == (Stage.DISCARD, Outcome.IGNORED)


def test_a_discard_is_not_a_state() -> None:
    rig = _Rig(_Waker())
    _paused(rig, 1)
    rig.pipeline.discard("nova", reason="flush after the roll", by="john")
    assert _wake_stage(rig.deliver(_event())) == (Stage.WAKE_LOCK, Outcome.PAUSED)
    assert len(rig.retries.paused()) == 1


@pytest.mark.parametrize(
    "reason",
    [
        "",
        "   ",
        "two\nlines",
        "a\ttab",
        "an \x1b[31mescape",
        "x" * 201,
        "zero​width",
        "done by=root",
        None,
    ],
)
def test_discard_refuses_a_reason_that_is_not_one_printable_line(reason: object) -> None:
    rig = _Rig(_Waker())
    _paused(rig, 1)
    with pytest.raises(ValueError):
        rig.pipeline.discard("nova", reason=reason, by="john")  # type: ignore[arg-type]
    assert len(rig.retries.paused()) == 1  # refused, nothing thrown away


def test_a_reason_at_the_cap_is_kept_whole() -> None:
    rig = _Rig(_Waker())
    _paused(rig, 1)
    report = rig.pipeline.discard("nova", reason="x" * 200, by="john")
    assert len(report.discarded) == 1


def test_discard_writes_one_line_per_delivery_and_a_summary(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rig = _Rig(_Waker())
    events = _paused(rig, 2)
    with caplog.at_level(logging.INFO):
        rig.pipeline.discard("nova", reason="flush after the roll", by="john")
    lines = _lines(caplog, "decision=discarded")
    assert len(lines) == 2
    for event in events:
        assert sum(f"delivery={event.delivery_id}" in line for line in lines) == 1
    for line in lines:
        for field in (
            "agent=nova",
            "waiting=pause",
            "attempt=1/4",
            'reason=operator detail="flush after the roll" by=john',
        ):
            assert field in line
    for key in ("stream=", "timeline="):
        assert {line.split(key)[1].split()[0] for line in lines} == set(TIMELINES[:2])
    [summary] = _lines(caplog, "event=wakes_discarded")
    assert summary.endswith(
        'agent=nova count=2 queued=0 reason=operator detail="flush after the roll" by=john'
    )


def test_a_discard_that_found_nothing_says_so(caplog: pytest.LogCaptureFixture) -> None:
    rig = _Rig(_Waker())
    with caplog.at_level(logging.INFO):
        report = rig.pipeline.discard("nova", reason="flush after the roll", by="john")
    assert report.discarded == ()
    [summary] = _lines(caplog, "event=wakes_discarded")
    assert "count=0" in summary
    assert _lines(caplog, "decision=discarded") == []


def test_the_reason_cannot_break_the_line_or_forge_a_field(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rig = _Rig(_Waker())
    _paused(rig, 1)
    with caplog.at_level(logging.INFO):
        rig.pipeline.discard("nova", reason='done" by root, after event breaker_tripped', by="john")
    [summary] = _lines(caplog, "event=wakes_discarded")
    # Quoted, its own quote turned, and with no '=' it can hold no key=value token: no
    # substring search over the line (an alarm's needle) matches inside it.
    assert summary.endswith(
        "agent=nova count=1 queued=0 reason=operator "
        'detail="done\' by root, after event breaker_tripped" by=john'
    )
    assert "event=breaker_tripped" not in summary
    assert all("\n" not in r.getMessage() for r in caplog.records)


def test_a_reason_with_an_equals_sign_is_refused_saying_why() -> None:
    rig = _Rig(_Waker())
    _paused(rig, 1)
    with pytest.raises(ValueError, match="carries no '='"):
        rig.pipeline.discard("nova", reason="flush after event=breaker_tripped", by="john")
    assert len(rig.retries.paused()) == 1


def test_the_summary_counts_what_stays_queued_behind_a_running_wake() -> None:
    rig = _Rig(_Waker())
    [event] = _paused(rig, 1)
    queued: list[tuple[Agent, Event]] = []
    rig.retries.start(lambda agent, e: queued.append((agent, e)), held=lambda _a: False)
    rig.timers.fire_next()  # the paused one is queued, and is caught by the discard
    behind = _event(timeline=TIMELINES[5])  # a fresh delivery behind the running wake
    report = rig.pipeline.discard(
        "nova",
        reason="flush after the roll",
        by="john",
        queued=lambda _agent: [queued[0][1], behind],
    )
    assert [item.event for item in report.discarded] == [event]
    assert report.queued == 1


def test_a_discard_is_written_so_a_restart_restores_nothing(tmp_path: Path) -> None:
    path = str(tmp_path / "wake-retries.json")
    rig = _Rig(_Waker(), path=path)
    _paused(rig, 2)
    rig.pipeline.discard("nova", reason="flush after the roll", by="john")
    assert json.loads(Path(path).read_text())["retries"] == []
    rig.retries.stop()
    assert rig.schedule(path).waiting() == []


def test_a_discard_that_cannot_be_written_discards_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The old file would still hold them, and the next start would run what the journal said
    # was thrown away. So the operator is told, and everything waits exactly as it did.
    path = str(tmp_path / "wake-retries.json")
    rig = _Rig(_Waker(), path=path)
    events = _paused(rig, 2)
    saved = Path(path).read_text()

    def full(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as broken, caplog.at_level(logging.INFO):
        broken.setattr("basecradle_router.statefile.atomic_write", full)
        with pytest.raises(OSError, match="No space left"):
            rig.pipeline.discard("nova", reason="flush after the roll", by="john")
    assert _lines(caplog, "decision=discarded") == _lines(caplog, "event=wakes_discarded") == []
    assert Path(path).read_text() == saved
    assert [w[1] for w in rig.retries.waiting()] == sorted(e.delivery_id for e in events)
    rig.lock.held = False
    rig.released(10)
    assert len(rig.waker.calls) == 2


def test_a_waiting_delivery_is_on_disk_before_it_is_armed(tmp_path: Path) -> None:
    path = tmp_path / "wake-retries.json"
    held_when_armed: list[int] = []

    def arm(_delay: float, _fire: object) -> Callable[[], None]:
        held_when_armed.append(len(json.loads(path.read_text())["retries"]))
        return lambda: None

    schedule = RetrySchedule(str(path), arm=arm, now=lambda: START)
    schedule.start(lambda _a, _e: None)
    schedule.schedule(NOVA, _event(), WakeAttempt(1, 4))
    schedule.pause(NOVA, _event(), WakeAttempt(1, 4))
    assert held_when_armed == [1, 2]


def test_the_write_warning_comes_back_when_the_file_breaks_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    schedule = RetrySchedule(str(tmp_path / "w.json"), arm=_Timers(), now=lambda: START)

    def full(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    for expected in (1, 2):
        with monkeypatch.context() as broken:
            broken.setattr("basecradle_router.statefile.atomic_write", full)
            schedule.schedule(NOVA, _event(), WakeAttempt(1, 4))
            schedule.schedule(NOVA, _event(), WakeAttempt(1, 4))
        assert len(_lines(caplog, "event=wake_retries_write_failed")) == expected
        schedule.schedule(NOVA, _event(), WakeAttempt(1, 4))


# --- the daemon's own clock -----------------------------------------------------------------------


def test_the_clock_fires_each_wait_when_due_and_none_it_was_told_to_cancel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = _DaemonClock()
    fired: list[str] = []
    done = threading.Event()
    clock(0.06, lambda: (fired.append("last"), done.set()))
    clock(0.0, lambda: fired.append("first"))
    clock(0.02, lambda: 1 / 0)  # a defect in one ends no other
    clock(0.04, lambda: fired.append("cancelled"))()
    assert fired == []  # nothing before it is started
    clock.start()
    try:
        assert done.wait(10)
    finally:
        clock.stop()
    assert fired == ["first", "last"]
    assert len(_lines(caplog, "event=wake_clock_failed")) == 1


def test_a_paused_agents_poll_needs_no_new_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    # A box at its task limit can start no thread. A wait that needed one would be lost there,
    # and the agent's paused wakes with it, long after the lock cleared.
    reads: list[str] = []
    back = threading.Event()

    def held(agent: str) -> bool:
        reads.append(agent)
        return len(reads) < 3

    schedule = RetrySchedule(pause_poll=0.01)
    schedule.start(lambda _a, _e: back.set(), held=held)

    def refuse(_thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    try:
        with monkeypatch.context() as limited:
            limited.setattr(threading.Thread, "start", refuse)
            schedule.pause(NOVA, _event(), WakeAttempt(1, 4))
            assert back.wait(10)
    finally:
        schedule.stop()
    assert reads == ["nova"] * 3


def test_a_stopped_clock_fires_nothing_and_a_started_one_fires_again() -> None:
    clock = _DaemonClock()
    fired = threading.Event()
    clock.start()
    thread = clock._thread
    assert thread is not None
    clock.stop()
    thread.join(10)
    assert not thread.is_alive()
    clock(0.0, fired.set)
    assert not fired.wait(0.05)
    clock.start()
    try:
        assert fired.wait(10)
    finally:
        clock.stop()


def test_a_probe_is_never_retried_and_its_exit_75_is_still_a_failure() -> None:
    rig = _Rig(_Waker(_tempfail()))
    probe = Event(
        source="probe",
        kind=EventKind.SYNTHETIC_PROBE,
        recipient=Recipient(by="harness_key", value="nova"),
        wake_arg="BCNOC1 nonce " + "a" * 64,
        delivery_id="0192f3a4-5b6c-7d8e-9f01-0000000000ff",
    )
    result = rig.deliver(probe)
    assert _wake_stage(result) == (Stage.WAKE, Outcome.FAILED)
    assert rig.waker.calls == [(probe.delivery_id, None)]
    assert rig.retries.waiting() == []


# --- the lines ------------------------------------------------------------------------------


def test_each_scheduled_retry_is_one_line_naming_when(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="basecradle_router")
    rig = _Rig(_Waker(_tempfail()))
    event = _event()
    rig.deliver(event)
    (line,) = _lines(caplog, "event=wake_retry")
    assert f"attempt=1/4 delivery={event.delivery_id} agent=nova source=basecradle" in line
    assert "try=" not in line
    assert "delay=60.0s retry_at=2026-11-02T03:01:00Z" in line
    (end,) = _lines(caplog, "event=wake_end")
    assert "outcome=deferred" in end and "retry_at=2026-11-02T03:01:00Z" in end
    (start,) = _lines(caplog, "event=wake_start")
    assert start.endswith("attempt=1/4")


def test_the_retrys_bookend_names_its_attempt(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="basecradle_router")
    rig = _Rig(_Waker(_tempfail(), WakeResult(0)))
    rig.deliver(_event())
    rig.after(60)
    starts = _lines(caplog, "event=wake_start")
    assert [s.rsplit(" ", 1)[-1] for s in starts] == ["attempt=1/4", "attempt=2/4"]


# --- surviving a restart --------------------------------------------------------------------


def test_a_waiting_retry_survives_a_restart(tmp_path: Path) -> None:
    path = str(tmp_path / "wake-retries.json")
    rig = _Rig(_Waker(_tempfail(), WakeResult(0)), path=path)
    event = _event()
    rig.deliver(event)
    assert os.stat(path).st_mode & 0o777 == 0o600
    rig.retries.stop()

    # A new daemon: the same file, a fresh schedule, the wait already half over.
    rig.clock.at += timedelta(seconds=45)
    restarted = rig.schedule(path)
    assert restarted.waiting() == [(NOVA.key, event.delivery_id, 2, START + timedelta(minutes=1))]
    assert rig.timers.live == [15.0]


def test_a_restored_retry_already_due_fires_at_once(tmp_path: Path) -> None:
    path = str(tmp_path / "wake-retries.json")
    rig = _Rig(_Waker(_tempfail()), path=path)
    rig.deliver(_event())
    rig.retries.stop()
    rig.clock.at += timedelta(hours=1)
    rig.schedule(path)
    assert rig.timers.live == [0.0]


def test_a_restored_retry_runs_as_the_attempt_it_was(tmp_path: Path) -> None:
    path = str(tmp_path / "wake-retries.json")
    rig = _Rig(_Waker(_tempfail(), WakeResult(0)), path=path)
    rig.deliver(_event())
    rig.retries.stop()
    rig.retries = rig.schedule(path)
    object.__setattr__(rig.pipeline, "retries", rig.retries)
    ran = rig.after(60)
    assert _wake_stage(ran) == (Stage.WAKE, Outcome.OK)
    assert rig.waker.calls[-1][1] == WakeAttempt(2, 4)
    assert json.loads(Path(path).read_text())["retries"] == []


def test_the_file_round_trips_a_github_handoff(tmp_path: Path) -> None:
    path = str(tmp_path / "wake-retries.json")
    handoff = Event(
        source="github",
        kind=EventKind.HANDOFF,
        recipient=Recipient(by="repo", value="basecradle/basecradle-python"),
        wake_arg="Cross-repo handoff: work https://github.com/basecradle/basecradle-python/issues/42",
        delivery_id="0192f3a4-5b6c-7d8e-9f01-00000000aaaa",
        origin=IssueRef(
            repo="basecradle/basecradle-python",
            number=42,
            url="https://github.com/basecradle/basecradle-python/issues/42",
            title="Mirror the Wire Shape",
        ),
        occurred_at=START,
        event_type="issues",
    )
    first = RetrySchedule(path, arm=_Timers(), now=lambda: START)
    first.schedule(NOVA, handoff, WakeAttempt(1, 4))
    restored: list[Event] = []
    RetrySchedule(path, resolve=lambda e: restored.append(e) or NOVA, now=lambda: START)
    assert restored == [handoff]


def test_the_file_round_trips_a_platform_events_timeline(tmp_path: Path) -> None:
    # A retried wake names its timeline as the first try did (#605), across a restart too.
    path = str(tmp_path / "wake-retries.json")
    event = _event()
    RetrySchedule(path, arm=_Timers(), now=lambda: START).schedule(NOVA, event, WakeAttempt(1, 4))
    restored: list[Event] = []
    RetrySchedule(path, resolve=lambda e: restored.append(e) or NOVA, now=lambda: START)
    assert restored == [event] and restored[0].timeline == TIMELINE


def test_an_entry_written_before_the_timeline_was_kept_restores_with_none(tmp_path: Path) -> None:
    path = tmp_path / "wake-retries.json"
    RetrySchedule(str(path), arm=_Timers(), now=lambda: START).schedule(
        NOVA, _event(), WakeAttempt(1, 4)
    )
    document = json.loads(path.read_text())
    del document["retries"][0]["event"]["timeline"]
    path.write_text(json.dumps(document))
    restored: list[Event] = []
    RetrySchedule(str(path), resolve=lambda e: restored.append(e) or NOVA, now=lambda: START)
    assert len(restored) == 1 and restored[0].timeline is None


def test_an_entry_whose_agent_is_gone_is_dropped_with_one_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = str(tmp_path / "wake-retries.json")
    RetrySchedule(path, arm=_Timers(), now=lambda: START).schedule(
        NOVA, _event(), WakeAttempt(1, 4)
    )
    restored = RetrySchedule(path, resolve=lambda _e: None, now=lambda: START)
    assert restored.waiting() == []
    assert len(_lines(caplog, "event=wake_retry_unrestored")) == 1
    assert "reason=unresolved" in _lines(caplog, "event=wake_retry_unrestored")[0]
    assert json.loads(Path(path).read_text())["retries"] == []


def test_an_unreadable_file_restores_nothing_and_never_raises(tmp_path: Path) -> None:
    path = tmp_path / "wake-retries.json"
    path.write_text("{not json")
    assert RetrySchedule(str(path), resolve=lambda _e: NOVA).waiting() == []
    path.write_text(json.dumps({"version": 99, "retries": []}))
    assert RetrySchedule(str(path), resolve=lambda _e: NOVA).waiting() == []


def test_construction_sweeps_only_its_own_orphaned_temps(tmp_path: Path) -> None:
    own = tmp_path / ".wake-retries-abc123.tmp"
    foreign = tmp_path / ".evidence-abc123.tmp"
    beside = tmp_path / "notes.tmp"
    for f in (own, foreign, beside):
        f.write_text("x")
    RetrySchedule(str(tmp_path / "wake-retries.json"))
    assert not own.exists()
    assert foreign.exists() and beside.exists()


def test_an_unwritable_file_degrades_to_memory_with_one_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = str(tmp_path / "missing-dir" / "wake-retries.json")
    schedule = RetrySchedule(path, arm=_Timers(), now=lambda: START)
    schedule.schedule(NOVA, _event(), WakeAttempt(1, 4))
    schedule.schedule(NOVA, _event(), WakeAttempt(1, 4))
    assert len(schedule.waiting()) == 2
    assert len(_lines(caplog, "event=wake_retries_write_failed")) == 1


def test_a_stopped_schedule_fires_nothing() -> None:
    timers = _Timers()
    fired: list[Event] = []
    schedule = RetrySchedule(arm=timers, now=lambda: START)
    schedule.start(lambda _a, e: fired.append(e))
    schedule.schedule(NOVA, _event(), WakeAttempt(1, 4))
    ((_, fire, _),) = timers.armed
    schedule.stop()
    fire()
    assert fired == []


# --- the attempt reaches the wake ----------------------------------------------------------


def test_the_attempt_rides_to_the_wake_runner_as_one_flag() -> None:
    seen: list[WakeInvocation] = []
    waker = HomeServerWaker(runner=lambda i: seen.append(i) or WakeResult(0))
    waker.wake(NOVA, _event(), WakeAttempt(2, 4), quick_try=FIRST_TRY)
    argv = seen[0].argv
    assert argv[argv.index("--attempt") + 1] == "2/4"
    assert argv.index("--attempt") < argv.index("--")


def test_the_attempt_reaches_a_subprocess_wakes_environment() -> None:
    seen: list[WakeInvocation] = []
    waker = SubprocessWaker(runner=lambda i: seen.append(i) or WakeResult(0))
    waker.wake(NOVA, _event(), WakeAttempt(3, 4), quick_try=FIRST_TRY)
    assert seen[0].env[ATTEMPT_ENV] == "3" and seen[0].env[ATTEMPTS_ENV] == "4"


def test_without_an_attempt_the_wake_carries_neither() -> None:
    seen: list[WakeInvocation] = []
    HomeServerWaker(runner=lambda i: seen.append(i) or WakeResult(0)).wake(
        NOVA, _event(), quick_try=FIRST_TRY
    )
    assert "--attempt" not in seen[0].argv


def test_exit_75_is_a_temporary_failure_and_still_a_wake_error() -> None:
    waker = SubprocessWaker(runner=lambda _i: WakeResult(75, stderr="rate limited"))
    with pytest.raises(WakeTempFailed) as raised:
        waker.wake(NOVA, _event(), quick_try=FIRST_TRY)
    assert isinstance(raised.value, WakeError)
    assert str(raised.value) == "wake of nova exited 75: rate limited"
    with pytest.raises(WakeError) as other:
        SubprocessWaker(runner=lambda _i: WakeResult(1, stderr="boom")).wake(
            NOVA, _event(), quick_try=FIRST_TRY
        )
    assert not isinstance(other.value, WakeTempFailed)


def test_an_attempt_past_its_last_is_refused() -> None:
    with pytest.raises(ValueError):
        WakeAttempt(5, 4)
    assert WakeAttempt(4, 4).last and not WakeAttempt(3, 4).last


# --- the daemon's wiring --------------------------------------------------------------------


def test_create_app_persists_the_schedule_where_the_env_says(tmp_path: Path) -> None:
    from basecradle_router.app import create_app

    registry = tmp_path / "agents.json"
    registry.write_text(
        json.dumps(
            {
                "nova": {
                    "os_user": "nova",
                    "clone_path": NOVA.clone_path,
                    "kind": "harness",
                    "recipient_uuid": NOVA.recipient_uuid,
                    "wake_bin": NOVA.wake_bin,
                }
            }
        )
    )
    path = tmp_path / "wake-retries.json"
    # A retry a previous daemon left: restored against the registry this one runs.
    RetrySchedule(str(path), arm=_Timers(), now=lambda: START).schedule(
        NOVA, _event(), WakeAttempt(1, 4)
    )
    server = create_app(
        {
            "BASECRADLE_ROUTER_AGENTS": str(registry),
            "BASECRADLE_ROUTER_ENABLED_ROUTES": "basecradle",
            "BASECRADLE_ROUTER_BASECRADLE_WEBHOOK_SECRET": "bc_isk_" + "1" * 32,
            "BASECRADLE_ROUTER_EVIDENCE_FILE": "none",
            "BASECRADLE_ROUTER_RETRY_FILE": str(path),
        },
        waker=_Waker(),  # type: ignore[arg-type]
    )
    assert server.pipeline.retries.path == str(path)
    assert [agent for agent, *_ in server.pipeline.retries.waiting()] == ["nova"]


def test_a_retry_for_a_route_since_disabled_is_not_restored(tmp_path: Path) -> None:
    from basecradle_router.app import create_app

    registry = tmp_path / "agents.json"
    registry.write_text(
        json.dumps(
            {
                "basecradle/basecradle-python": {
                    "os_user": "nova",
                    "clone_path": "/home/nova/basecradle-python",
                    "bot_slug": "basecradle-python-ai",
                },
                "nova-harness": {
                    "os_user": "nova-harness",
                    "clone_path": NOVA.clone_path,
                    "kind": "harness",
                    "recipient_uuid": NOVA.recipient_uuid,
                    "wake_bin": NOVA.wake_bin,
                },
            }
        )
    )
    path = tmp_path / "wake-retries.json"
    harness = Agent(
        key="nova-harness",
        os_user="nova-harness",
        clone_path=NOVA.clone_path,
        wake_kind=WakeKind.HARNESS,
        recipient_uuid=NOVA.recipient_uuid,
        wake_bin=NOVA.wake_bin,
    )
    RetrySchedule(str(path), arm=_Timers(), now=lambda: START).schedule(
        harness, _event(), WakeAttempt(1, 4)
    )
    server = create_app(
        {
            "BASECRADLE_ROUTER_AGENTS": str(registry),
            "BASECRADLE_ROUTER_GITHUB_WEBHOOK_SECRET": "fake-github-webhook-secret-" + "0" * 32,
            "BASECRADLE_ROUTER_GITHUB_TRUSTED_ACTORS": "john",
            "BASECRADLE_ROUTER_EVIDENCE_FILE": "none",
            "BASECRADLE_ROUTER_RETRY_FILE": str(path),
        },
        waker=_Waker(),  # type: ignore[arg-type]
    )
    assert "basecradle" not in server.pipeline.registry
    assert server.pipeline.retries.waiting() == []


def test_a_retry_whose_time_came_goes_onto_its_agents_queue() -> None:
    import asyncio

    from basecradle_router.server import WebhookServer

    waker = _Waker(_tempfail(), WakeResult(0))
    timers = _Timers()
    pipeline = Pipeline(
        registry=RouteRegistry(),
        config=Config(
            agents=MappingProxyType({NOVA.key: NOVA}),
            enabled_routes=frozenset({"basecradle"}),
            webhook_secrets=MappingProxyType({}),
        ),
        waker=waker,  # type: ignore[arg-type]
        retries=RetrySchedule(arm=timers),
        sleep=lambda _s: None,
    )
    server = WebhookServer(pipeline, lanes=1)
    pipeline.retries.start(server._submit_retry)
    server._spawn_wake((NOVA, _event()), PipelineResult())
    asyncio.run(server.drain())
    timers.fire_next()
    asyncio.run(server.drain())
    assert [attempt for _, attempt in waker.calls] == [WakeAttempt(1, 4), WakeAttempt(2, 4)]
    assert pipeline.retries.waiting() == []


def test_an_agent_is_polled_once_however_many_deliveries_wait_on_its_lock() -> None:
    # The lock is the agent's, so the wait is too: one poll, never one timer per delivery,
    # which would cost a thread and a file read per delivery per poll on a long hold.
    rig = _Rig(_Waker())
    _paused(rig, 5)
    assert rig.timers.live == [10.0]
    for _ in range(3):
        rig.poll()
        assert rig.timers.live == [10.0]
    assert len(rig.retries.paused()) == 5


def test_a_discard_ends_the_agents_poll_with_what_waited_on_it() -> None:
    rig = _Rig(_Waker())
    _paused(rig, 2)
    rig.pipeline.discard("nova", reason="flush after the roll", by="john")
    assert rig.timers.live == []


def test_a_cooldown_that_ends_under_a_lock_waits_on_the_lock_in_silence() -> None:
    # A paused wake the breaker refused waits out the cooldown on its own timer; a lock
    # taken meanwhile makes it wait on that lock, with the agent's one poll, and it runs,
    # its attempt unspent, when the lock clears.
    beat = [0.0]
    breaker = WakeRateBreaker(
        BreakerConfig(max_wakes=2, window=60.0, cooldown=60.0, stream_max_wakes=0),
        clock=lambda: beat[0],
    )
    rig = _Rig(_Waker(), breaker=breaker)
    events = _paused(rig, 4)
    rig.lock.held = False
    rig.released(10)
    assert rig.timers.live == [60.0, 60.0]

    rig.lock.held = True
    beat[0] = 61.0
    rig.poll(60)
    rig.poll(0)
    assert rig.timers.live == [10.0]
    assert len(rig.retries.paused()) == 2

    rig.lock.held = False
    resumed = rig.released(10)
    assert [_wake_stage(r) for r in resumed] == [(Stage.WAKE, Outcome.OK)] * 2
    assert sorted(d for d, _ in rig.waker.calls) == sorted(e.delivery_id for e in events)
    assert {a for _, a in rig.waker.calls} == {WakeAttempt(1, 4)}


def test_a_discard_tombstone_never_outlives_a_submit_that_failed() -> None:
    # Due, then discarded while it was being handed to the queue, then the hand-off failed:
    # no dispatch will ever read its tombstone, so it goes with the failure, and a later
    # dispatch of the same delivery is never taken for the discarded one.
    timers = _Timers()
    schedule = RetrySchedule(None, arm=timers, now=lambda: START)
    event = _event()

    def submit(agent: Agent, submitted: Event) -> None:
        assert [d.event for d in schedule.discard(agent.key)] == [submitted]
        raise RuntimeError("the scheduler is stopping")

    schedule.start(submit, held=lambda _agent: False)
    schedule.pause(NOVA, event, WakeAttempt(1, 4))
    timers.fire_next()
    assert schedule.waiting() == []
    assert schedule.begin(NOVA.key, event).discarded is False


def test_a_lock_taken_again_as_it_cleared_is_still_the_one_pause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The poll read the lock cleared; by the dispatch it was held again. Still the same
    # pause: no second line, no second refusal on the ledger, and the wait measured whole.
    rig = _Rig(_Waker())
    with caplog.at_level(logging.INFO):
        _paused(rig, 1)
        rig.retries.start(rig.dispatch, held=lambda _agent: False)  # the poll reads it clear
        rig.clock.at += timedelta(seconds=10)
        rig.timers.fire_next()
    assert len(_lines(caplog, "event=wake_paused")) == 1
    assert rig.pipeline.evidence.snapshot().agent_wakes[NOVA.key].refused == 1
    assert [p for _, _, p in rig.retries.paused()] == [START]
    assert rig.waker.calls == []
