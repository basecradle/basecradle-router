"""The wake boundary: run a target agent's headless ``claude -p`` in its clone.

This is the single seam between the router and a live agent — the one place a
real model, agent, and the network are reached, and therefore the one place
tests mock. The router *delivers a trigger*; it never becomes the agent. The
woken ``claude`` is an independent, separately-chartered context running in the
agent's own repo clone under the agent's own identity.

Run-as-user is carried on every invocation, and two wakers consume it. The
deployed :class:`HomeServerWaker` escalates through the root-owned wake-runner,
which drops to the agent's own OS user and loads that agent's ``agent.env`` *after*
the drop. So the router passes no environment and never holds an agent credential.
The :class:`SubprocessWaker` does not drop privileges: it assembles and runs the
command directly, and it is the seam tests drive.
"""

from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import ClassVar, Protocol, runtime_checkable

from basecradle_router.handling import HANDLING_DIR, agent_dir
from basecradle_router.logfmt import log_fields
from basecradle_router.marker import is_marker, redact
from basecradle_router.models import Agent, Event, WakeKind

logger = logging.getLogger("basecradle_router.wake")

#: The delivery id is handed to the wake child in its environment under this name,
#: so the woken harness can stamp its *own* lifecycle lines with the same id the
#: router's stage lines carry (basecradle-router#170). One `delivery=<id>` grep then
#: spans the router's journal and the agent's — the two halves of one wake, which
#: are otherwise separate identifiers (`basecradle-router` and
#: `basecradle-wake-<slug>`) with nothing in common. The harness treats it as
#: optional-when-absent, so the two sides ship independently.
DELIVERY_ID_ENV = "BASECRADLE_DELIVERY_ID"

#: Which attempt at its delivery a wake is, and how many the delivery gets (#527). The
#: router retries a wake that failed for a temporary reason at about 1, 5 and 30 minutes
#: (:mod:`basecradle_router.retry`), so a wake can know when it is the last one and say so
#: on its timeline: the two are equal then. Set on every real wake, on either runtime,
#: and on no probe. Like :data:`DELIVERY_ID_ENV`, a wake that reads neither is unaffected.
ATTEMPT_ENV = "BASECRADLE_WAKE_ATTEMPT"
ATTEMPTS_ENV = "BASECRADLE_WAKE_ATTEMPTS"

#: Which quick try of its attempt a wake is, and how many quick tries the attempt gets (#533).
#: Inside one attempt the router runs a wake that failed with an exit other than
#: :data:`TEMPFAIL_EXIT` again at once, up to the bound (the pipeline's ``wake_attempts``, logged
#: ``try=``), so a wake can tell a try the router will repeat from the last one and write no
#: final failure for the first: when a wake fails with such an exit, another try follows
#: exactly when the try is below the bound. Set on every wake, a probe included at
#: ``1``/``1``, on either runtime. The pair is exact by construction: the try is the number the
#: quick retry itself hands its operation, and the bound is the one it honors. An exit 75 is
#: never tried again at once, so for it the attempt pair, not this one, says what follows.
TRY_ENV = "BASECRADLE_WAKE_TRY"
TRIES_ENV = "BASECRADLE_WAKE_TRIES"

#: The directory holding the handling instructions this agent's deliveries carried, one
#: ``<item uuid>.json`` per item (#609, :mod:`basecradle_router.handling`). A BaseCradle
#: Harness wake looks up each item it answers there, whatever delivery started it. Set on every
#: real wake of a BaseCradle Harness agent and on no other: a Claude Code Harness builder is
#: woken by GitHub, whose deliveries carry none.
HANDLING_DIR_ENV = "BASECRADLE_HANDLING_DIR"

#: The exit status a wake gives when it gave up for a temporary reason: a vendor's rate
#: limit, a vendor that is down, a dropped connection. ``EX_TEMPFAIL`` from
#: ``sysexits.h``, the status a mail transfer agent has always used for "try again later",
#: which is the whole of what it asks for here. Only this status earns the delivery its
#: retries at about 1, 5 and 30 minutes; every other non-zero exit is the crash it always
#: was (basecradle-router#527).
TEMPFAIL_EXIT = 75

# The delivery id is observability, never authority — but it *is* source-supplied,
# and on the home-server path it crosses a `sudo` boundary as an argv element. So
# it is shape-checked here, at the router's edge, and pinned to the inert charset
# every real source's id already lives in (a GitHub delivery GUID, a BaseCradle
# event id). The fail-direction is deliberate and asymmetric: an id that does not
# match is *dropped* (the wake still runs — see :func:`_delivery_args`), because an
# observability field must never be able to cost a wake; whereas the root-owned
# wake-runner, whose caller is by then guaranteed to send only a matching id,
# *refuses* one that does not — a mismatch there means the argv was tampered with.
_SAFE_DELIVERY_ID = re.compile(r"\A[A-Za-z0-9_.:-]{1,128}\Z")


def wake_command(agent: Agent, event: Event) -> tuple[str, ...]:
    """The agent-kind-specific command (binary + args) the wake launches.

    A builder runs ``claude -p "<trigger>"``; a harness agent runs its own
    ``<wake_bin> --timeline "<uuid>"``. Either way the single event value
    (:attr:`Event.wake_arg` — the trigger or the timeline uuid) rides as one inert
    argv element, never a shell string, so it is never re-interpreted. The home
    server's wake-runner independently pins the binary against the registry, so a
    compromised router cannot substitute a different command here.

    **A builder's command is exactly these three words, and the wrapper completes it**
    (basecradle-router#481): wake-runner appends ``--output-format stream-json --verbose
    --include-partial-messages`` and pipes the stream through the root-owned
    ``claude-stream-translate``, which writes the telemetry contract's lines beside the reply.
    The flags are root's, never assembled here, because they only work with the translator
    and the one file that runs the translator is the one that names them; wake-runner refuses
    a builder command with anything else in it.

    **A synthetic event has no command, and asking for one raises.** The fleet's one
    hard constraint is that nothing burns a token at rest, and a probe delivered to
    ``claude -p "<marker>"`` *is* a model call — the marker would be read as a prompt.
    So the impossibility is enforced structurally rather than remembered: there is no
    argv this function could return for a probe that would not start a session, so it
    returns none. A probe travels the wrapper's own ``--probe`` mode instead
    (:class:`HomeServerWaker`), where the model binary is never exec'd at all
    (basecradle-router#208).
    """
    if event.synthetic:
        raise WakeError(
            f"refusing to build a wake command for a synthetic {event.kind.value} event: "
            "a probe must never launch the agent's model — it travels the wake-runner's "
            "--probe mode, which acks after the privilege drop without exec'ing anything"
        )
    if agent.wake_kind is WakeKind.HARNESS:
        return (agent.wake_bin, "--timeline", event.wake_arg)
    return ("claude", "-p", event.wake_arg)


def _correlation_id(event: Event) -> str | None:
    """``event``'s delivery id if it is inert enough to hand the child, else ``None``.

    The single gate both wakers pass the id through, so the shape check and the
    warning cannot diverge between them. An unsafe id is *dropped*, loudly and never
    silently: the wake proceeds without the correlation value rather than failing
    over a field that exists only to be read in a log. Unreachable for every source
    shipped today (both mint UUID-shaped ids); it is the guard that keeps a future
    source's odd id-space from being able to cost a wake.
    """
    if _SAFE_DELIVERY_ID.match(event.delivery_id):
        return event.delivery_id
    logger.warning(
        "event=unsafe_delivery_id %s; omitting %s from the wake "
        "environment — correlation is lost for this wake, which still runs",
        log_fields(source=event.source, delivery=event.delivery_id, timeline=event.timeline),
        DELIVERY_ID_ENV,
    )
    return None


class WakeError(Exception):
    """A wake failed: the headless session exited non-zero or could not launch.

    Carries the process ``exit_code`` (``None`` if the subprocess never started)
    so the caller can report it. Whether a wake failure is worth retrying is the
    pipeline's policy, not this boundary's — hence this is a plain exception, not
    coupled to the retry machinery.
    """

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class WakeStopped(Exception):
    """A wake was stopped by a signal — an operator's stop, never a crash to retry.

    Deliberately **not** a :class:`WakeError`. Retrying a failure is the pipeline's
    policy for a *crash*; a wake killed by SIGTERM or SIGKILL is the one tool an
    operator has against a runaway session, and retrying it re-woke the agent the
    operator had just stopped, then, once the retries ran out, paged that operator
    with a *Wake Failed* alert (basecradle-router#386). A separate class means no
    ``except WakeError`` anywhere can mistake a stop for a failure.

    ``signal`` is the signal's short name (``TERM``, ``KILL``); ``exit_code`` is the
    raw status the router saw, which says *which layer* the signal reached — see
    :data:`STOP_SIGNALS`.
    """

    def __init__(self, message: str, *, signal: str, exit_code: int) -> None:
        super().__init__(message)
        self.signal = signal
        self.exit_code = exit_code


class WakeTempFailed(WakeError):
    """A wake gave up for a temporary reason, and said so by exiting :data:`TEMPFAIL_EXIT`.

    A :class:`WakeError` still, so every ``except WakeError`` that handled the exit before
    #527 handles it unchanged. The pipeline alone looks for this subclass: it is what gets
    a delivery its retries at about 1, 5 and 30 minutes instead of three tries in ten
    seconds, which is exactly the time a vendor's outage outlasts.
    """


@dataclass(frozen=True, slots=True)
class _NumberOf:
    """``number`` of ``of``, 1-based and never past its bound: the one shape both
    :class:`WakeAttempt` and :class:`WakeTry` are. Two types, never one, so a try can never be
    handed where an attempt is meant (they never compare equal either). The two subclass it
    plainly, adding no field: re-running ``dataclass(slots=True)`` on them would, on Python
    3.10, lay the base's two slots down a second time."""

    _noun: ClassVar[str] = "a count"

    number: int
    of: int

    def __post_init__(self) -> None:
        if not 1 <= self.number <= self.of:
            raise ValueError(f"{self._noun} is 1..{self.of}, got {self.number}")

    @property
    def last(self) -> bool:
        """Whether nothing follows this one, whatever it ends in."""
        return self.number == self.of

    def __str__(self) -> str:
        return f"{self.number}/{self.of}"


class WakeAttempt(_NumberOf):
    """Which attempt at its delivery a wake is: ``number`` of ``of`` (#527).

    The first wake of a delivery is attempt 1; each retry the router schedules after a
    temporary failure is the next. ``of`` is every attempt the delivery gets, so a wake
    can tell when it is the last one.
    """

    __slots__ = ()
    _noun: ClassVar[str] = "a wake attempt"


class WakeTry(_NumberOf):
    """Which quick try of its attempt a wake is: ``number`` of ``of`` (#533).

    The quick retry (:func:`~basecradle_router.concurrency.with_retry`) runs a wake that
    failed other than by :data:`TEMPFAIL_EXIT` again at once, inside the same attempt;
    ``of`` is its bound, ``1`` for a probe, so a try below it is one the router repeats on
    such a failure.
    """

    __slots__ = ()
    _noun: ClassVar[str] = "a quick try"


# The exit statuses that mean "this wake was stopped by a signal", and the signal each
# names. A wake reaches the router through `sudo -> wake-runner -> runuser -> <binary>`,
# and the router's direct child is `sudo`. Proven on Ubuntu 24.04's sudo and util-linux
# runuser (basecradle-router#386):
#
#   -15 / -9   `sudo` died by the signal. That happens only when a signal from OUTSIDE the
#              wake reached `sudo` or `runuser`: each relays it down and then re-raises it
#              on itself, `runuser` even when the binary trapped SIGTERM and exited 0. The
#              stop op (`deploy/bin/stop-wake`, which stops the whole wake: it signals
#              `runuser` and leaves `sudo` to die of its re-raise, #404) always lands
#              here, as did the 2026-11-03 `pkill -f`.
#
# Nothing else is a stop. A signal death *inside* the wake — the binary, or a process it
# ran, killed by the harness's own watchdog, by the kernel's OOM killer, or by a hand
# `kill <pid>` — reaches the router only as `runuser`'s exit 128+N (143, 137), the same
# encoding a wrapper passing a child's status through would produce. The router cannot
# tell an operator from a crash there, so those stay crashes: they keep their retry and
# their *Wake Failed* page, and an operator who wants a stop uses the stop op. So does
# every other status — a plain exit code, a Python traceback, a launch failure.
STOP_SIGNALS: Mapping[int, str] = MappingProxyType({-15: "TERM", -9: "KILL"})


@dataclass(frozen=True, slots=True)
class WakeInvocation:
    """The fully-assembled command for one wake — the runner's sole input.

    Bundling the pieces (``argv``, ``cwd``, ``env``, ``run_as_user``) makes the
    assembly a single testable object and keeps the runner seam narrow.

    **It carries no deadline, by design** (basecradle-router#389). A wake is
    unbounded, because the router holds no means of ending one whole. Every process
    below the ``sudo`` it spawns runs as root or as the agent, which the daemon cannot
    signal, so a runner-side expiry reaches ``sudo`` at most. SIGKILL there orphans
    the live session under the agent's account, and the expiry reads as a crash, so
    the retry starts a second session on the same memory store — split-brain. The
    one sanctioned way to end a wake is the root-only ``stop-wake`` op
    (``deploy/bin/stop-wake``), and the daemon is deliberately granted no sudoers
    rule for it (#386). So there is no field for a deadline to be set in.
    """

    argv: tuple[str, ...]
    cwd: str
    env: Mapping[str, str]
    run_as_user: str


@dataclass(frozen=True, slots=True)
class WakeResult:
    """The outcome of running a wake: exit code and captured output."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


# The runner seam: turn an assembled invocation into a result. The default runs a
# real subprocess; tests inject a fake so the boundary is never actually crossed.
Runner = Callable[[WakeInvocation], WakeResult]

# Per-agent environment provider for the SubprocessWaker; defaults to empty. The
# deployed HomeServerWaker takes none: the wake-runner loads the agent's own
# agent.env after the privilege drop, so no agent credential passes through the router.
EnvProvider = Callable[[Agent], Mapping[str, str]]


@runtime_checkable
class Waker(Protocol):
    """Wake an agent for an event. The pipeline depends only on this protocol."""

    def wake(
        self, agent: Agent, event: Event, attempt: WakeAttempt | None = None, *, quick_try: WakeTry
    ) -> WakeResult:
        """Run ``agent``'s headless ``claude`` for ``event``.

        ``attempt`` is which attempt at the delivery this is, handed to the wake as
        :data:`ATTEMPT_ENV` and :data:`ATTEMPTS_ENV`; ``None`` hands it neither.
        ``quick_try`` is which quick try of that attempt this is, handed to the wake as
        :data:`TRY_ENV` and :data:`TRIES_ENV` (#533). It has no default: no wake is launched
        without saying it.

        Returns a :class:`WakeResult` on a clean (exit 0) run; raises
        :class:`WakeStopped` when the wake was killed by a stop signal,
        :class:`WakeTempFailed` when it exited :data:`TEMPFAIL_EXIT`, and
        :class:`WakeError` on any other non-zero exit or a launch failure.
        """
        ...


def _empty_env(_agent: Agent) -> Mapping[str, str]:
    return {}


def _run_subprocess(invocation: WakeInvocation) -> WakeResult:
    """The v0 runner: run the command as a subprocess, capturing its output.

    Does **not** drop privileges — ``run_as_user`` is carried but not applied;
    the home-server runner will (via ``runuser``/setuid). With the default empty
    ``env`` it would run with no ``PATH``, so this default runner is a placeholder
    for the mocked v0, not a deployable path — the home server supplies the real
    per-user environment and privilege drop. Never invoked in tests.
    """
    try:
        completed = subprocess.run(
            list(invocation.argv),
            cwd=invocation.cwd,
            env=dict(invocation.env),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise WakeError(f"could not launch wake in {invocation.cwd!r}: {exc}") from exc
    return WakeResult(
        exit_code=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


def _result_or_raise(result: WakeResult, agent: Agent) -> WakeResult:
    """Return a clean (exit 0) result, or raise naming the agent.

    The shared tail of every waker, so both classify an exit identically: a stop
    signal's status (:data:`STOP_SIGNALS`) becomes a :class:`WakeStopped`;
    :data:`TEMPFAIL_EXIT` becomes a :class:`WakeTempFailed`; any other non-zero exit
    becomes a ``WakeError``. Both errors carry the exit code and the best available detail
    (stderr, then stdout, then a clear placeholder — never an empty message), in one
    message shape, so a reader of the recorded reason cannot tell the two apart by it."""
    if not result.ok:
        detail = result.stderr.strip() or result.stdout.strip() or "(no output)"
        stopped_by = STOP_SIGNALS.get(result.exit_code)
        if stopped_by is not None:
            raise WakeStopped(
                f"wake of {agent.key} stopped by SIG{stopped_by} "
                f"(exit {result.exit_code}): {detail}",
                signal=stopped_by,
                exit_code=result.exit_code,
            )
        error = WakeTempFailed if result.exit_code == TEMPFAIL_EXIT else WakeError
        raise error(
            f"wake of {agent.key} exited {result.exit_code}: {detail}",
            exit_code=result.exit_code,
        )
    return result


@dataclass(frozen=True, slots=True)
class SubprocessWaker:
    """A :class:`Waker` that runs ``claude -p "<trigger>"`` in the agent's clone.

    ``runner`` and ``env_provider`` are injectable seams: the defaults run a real
    subprocess with an empty environment, and tests replace them so no real
    model, agent, or network is ever reached. It is the non-deployable seam, and it
    takes no timeout either: with no ``sudo`` in the way an expiry would SIGKILL the
    session itself, but still not the tool processes it started, and it would still
    read as a crash and retry the work. See :class:`WakeInvocation` for the deployed
    path's reason.

    The child's environment is the provider's, plus the variables the *router*
    contributes, all of them position and none of them authority: :data:`DELIVERY_ID_ENV`,
    :data:`ATTEMPT_ENV` and :data:`ATTEMPTS_ENV` when the wake has an attempt (#527), and
    :data:`TRY_ENV` and :data:`TRIES_ENV` on every wake (#533), and :data:`HANDLING_DIR_ENV`
    for a BaseCradle Harness agent (#609). None carries a secret; the provider still owns
    everything that does.
    """

    runner: Runner = _run_subprocess
    env_provider: EnvProvider = _empty_env

    def invocation_for(
        self, agent: Agent, event: Event, attempt: WakeAttempt | None = None, *, quick_try: WakeTry
    ) -> WakeInvocation:
        """Assemble the command to wake ``agent`` for ``event`` — pure, no I/O."""
        env = dict(self.env_provider(agent))
        delivery = _correlation_id(event)
        if delivery is not None:
            env[DELIVERY_ID_ENV] = delivery
        if attempt is not None:
            env[ATTEMPT_ENV] = str(attempt.number)
            env[ATTEMPTS_ENV] = str(attempt.of)
        env[TRY_ENV] = str(quick_try.number)
        env[TRIES_ENV] = str(quick_try.of)
        if agent.wake_kind is WakeKind.HARNESS:
            env[HANDLING_DIR_ENV] = agent_dir(HANDLING_DIR, agent.harness_key)
        return WakeInvocation(
            argv=wake_command(agent, event),
            cwd=agent.clone_path,
            env=MappingProxyType(env),
            run_as_user=agent.os_user,
        )

    def wake(
        self, agent: Agent, event: Event, attempt: WakeAttempt | None = None, *, quick_try: WakeTry
    ) -> WakeResult:
        invocation = self.invocation_for(agent, event, attempt, quick_try=quick_try)
        return _result_or_raise(self.runner(invocation), agent)


# A probe's one quick try: it is never tried again (#533).
_PROBE_TRY = WakeTry(1, 1)

# The root-owned wrapper the home-server waker escalates through (see deploy/).
WAKE_RUNNER = "/opt/basecradle-router/bin/wake-runner"

#: The wrapper flag that selects probe mode — verify the marker as the agent and ack,
#: instead of exec'ing the agent's binary. One spelling, shared by the argv assembled
#: here and the wrapper that parses it.
PROBE_FLAG = "--probe"


def _mode_args(agent: Agent, event: Event) -> tuple[str, ...]:
    """The wrapper's mode-selecting tail: ``--probe <marker>``, or ``-- <wake command>``.

    The two modes are disjoint by construction — a probe never carries a command and a
    real wake never carries a marker — so the wrapper's own refusal of *both at once* is
    a defence against a caller this function cannot be, not a case it has to handle.

    The marker is re-checked here even though the route already refused a malformed one
    (:mod:`basecradle_router.marker`), because this is the last point before it becomes
    an ``argv`` element crossing ``sudo``. The fail-direction is a **refusal**, not the
    delivery id's silent drop: a probe with no carryable marker has nothing left to
    prove, and the one thing it must never do is degrade into something that wakes the
    model.
    """
    if not event.synthetic:
        return ("--", *wake_command(agent, event))
    if not is_marker(event.wake_arg):
        raise WakeError(
            f"refusing to wake {agent.key}: probe delivery {event.delivery_id} carries a "
            f"malformed BCNOC1 marker ({redact(event.wake_arg)!r})"
        )
    return (PROBE_FLAG, event.wake_arg)


@dataclass(frozen=True, slots=True)
class HomeServerWaker:
    """The deployable :class:`Waker` — runs the wake through the wake-runner wrapper.

    Assembles ``sudo <wrapper> --user <os_user> --cwd <clone> [--delivery <id>]
    [--attempt <n>/<of>] --try <n>/<of> -- <wake command>`` and runs it, where the wake
    command is the agent-kind-specific :func:`wake_command` (``claude -p "<trigger>"`` for a
    builder, ``<wake_bin> --timeline "<uuid>"`` for a harness agent). The root-owned wrapper
    validates the request, drops to the agent's own OS user, and (as the agent) sources that
    agent's ``agent.env`` — so the router itself passes **no** environment and never
    holds a secret. The event value rides as a single ``argv`` element, never a
    shell string, so it is never re-interpreted. ``runner`` is the same injectable
    seam tests replace; ``wrapper`` is overridable for tests.

    **It takes no timeout** (basecradle-router#389): the waker can reach at most the
    ``sudo`` at the top of the wake it launched, never the wake itself, so a deadline
    here would orphan the session and retry it into a second one. See
    :class:`WakeInvocation`. A wake that must end early is stopped with
    ``stop-wake``, which the router reads as a stop.

    ``--delivery`` is how the delivery id reaches the child *given* that the router
    passes no environment: the wrapper exports it as :data:`DELIVERY_ID_ENV` after
    the privilege drop. It sits before the ``--`` because everything after ``--`` is
    the inert wake command the wrapper pins against its registry. ``--attempt N/M``
    rides the same way for the same reason, exported as :data:`ATTEMPT_ENV` and
    :data:`ATTEMPTS_ENV` (#527); a probe never carries it, because a probe is never
    retried and never launches anything that could read it. ``--try N/M`` rides beside it,
    exported as :data:`TRY_ENV` and :data:`TRIES_ENV` (#533), and every wake carries it, a
    probe at ``1/1``: the wrapper refuses a probe any other, since a probe is never tried
    again. :data:`HANDLING_DIR_ENV` takes no flag: the wrapper names the directory itself, for a
    BaseCradle Harness agent's real wake, so nothing the router sends can point a wake elsewhere.

    **A synthetic probe takes the wrapper's ``--probe`` mode instead of a command.**
    The wrapper then performs every step a real wake performs — validate the request
    against the root-owned registry, resolve the exact binary that agent's kind
    sanctions, drop to the agent, load its ``agent.env``, enter its clone — and, as
    the agent, verifies the marker against that agent's own ``NOC_PROBE_SECRET`` and
    acks. It stops one step short of ``exec``, which is the only step it *must* skip:
    exec'ing the model is what the fleet's zero-token-at-rest constraint forbids. The
    two modes are mutually exclusive in the wrapper's own argv parsing, so a probe
    cannot carry a command and a wake cannot carry a marker
    (basecradle-router#208).
    """

    runner: Runner = _run_subprocess
    wrapper: str = WAKE_RUNNER

    def invocation_for(
        self, agent: Agent, event: Event, attempt: WakeAttempt | None = None, *, quick_try: WakeTry
    ) -> WakeInvocation:
        """Assemble the sudo+wrapper command — pure, no I/O."""
        delivery = _correlation_id(event)
        attempt_args = () if attempt is None or event.synthetic else ("--attempt", str(attempt))
        if event.synthetic and quick_try != _PROBE_TRY:
            # A probe is never tried again, so any other pair would be a lie the wrapper
            # refuses too. Refused here first, never corrected: a corrected pair is not exact.
            raise WakeError(
                f"refusing to wake {agent.key}: probe delivery {event.delivery_id} carries "
                f"quick try {quick_try}, and a probe has exactly one"
            )
        return WakeInvocation(
            argv=(
                "sudo",
                self.wrapper,
                "--user",
                agent.os_user,
                "--cwd",
                agent.clone_path,
                *(() if delivery is None else ("--delivery", delivery)),
                *attempt_args,
                "--try",
                str(quick_try),
                *_mode_args(agent, event),
            ),
            # The wrapper cd's into the clone as the agent; the router's own cwd is
            # irrelevant, and "/" is always present. Env is empty by design — the
            # wrapper supplies the agent's environment after the privilege drop.
            cwd="/",
            env=MappingProxyType({}),
            run_as_user=agent.os_user,
        )

    def wake(
        self, agent: Agent, event: Event, attempt: WakeAttempt | None = None, *, quick_try: WakeTry
    ) -> WakeResult:
        invocation = self.invocation_for(agent, event, attempt, quick_try=quick_try)
        return _result_or_raise(self.runner(invocation), agent)
