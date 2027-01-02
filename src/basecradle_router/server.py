"""The ASGI webhook front-end: receive a POST, hand it to the core pipeline.

A deliberately tiny, framework-free ASGI app — one endpoint shape,
``POST /webhooks/<source>`` — so the box that holds the fleet's credentials runs
the smallest surface we can manage: Python stdlib, no web framework.

The app is async but the pipeline is synchronous and blocking (the threaded
model: a wake is a minutes-long subprocess). The bridge is the
:class:`~basecradle_router.scheduler.WakeScheduler` — an explicitly-sized,
per-agent-fair thread pool that runs each wake off the event loop. It replaced a
naive :func:`asyncio.to_thread` hand-off onto the *implicit default executor*,
whose ``cpu_count``-derived size and global-FIFO queue let one busy agent's
backlog starve every other agent's wakes — including the NOC's transport probe
(basecradle-router#182). The scheduler serialises an agent's wakes by *scheduling*
(one in flight per agent) rather than by parking a pool thread on a blocking lock,
and dispatches fairly across agents, so a hot timeline can no longer monopolise the
pool. See its module docstring for the full incident and design.

**Fast-ack.** A wake takes minutes; GitHub abandons a webhook after ~10s. So the
server runs only the pipeline's fast :meth:`~basecradle_router.pipeline.Pipeline.accept`
half (route → verify → normalize → resolve — microseconds, run inline) on the
request path, answers immediately, and runs the slow
:meth:`~basecradle_router.pipeline.Pipeline.execute` half (lock → wake)
as a *background task* on the thread pool. The HTTP response therefore reflects
the **accept** stage:
``202`` accepted-and-now-processing, ``401`` bad signature, ``404`` no such
source, ``413`` a body over the route's cap, ``400`` malformed payload, ``200``
ignored or logged-failure. The wake's
own outcome is not in the response — it lands in the structured log, and the
woken agent reports separately by commenting on the issue.

**The body is read last, and bounded** (#427). Everything a request can be refused for
from its path — a source with no registered route — is answered before a byte of its
body is read, and a registered route's body is read only up to that route's
:attr:`~basecradle_router.routes.base.Route.max_body_bytes`: refused at once on a
declared ``Content-Length`` over it, and cut off at the cap when the length is not
declared. The webhook path is unauthenticated until ``verify`` runs, and the body is
the one thing a caller can make the daemon hold before then. The edge's
``request_body max_size`` stays as the outer fence.

In-flight and queued wakes are owned by the scheduler, so
:meth:`WebhookServer.drain` awaits *its* idle rather than tracking asyncio tasks —
the drain the shutdown lifespan (and the tests) rely on to let a wake finish.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys

from basecradle_router import __version__
from basecradle_router.config import DEFAULT_WAKE_LANES
from basecradle_router.control import ControlSocket
from basecradle_router.logfmt import (
    LOG_FORMAT,
    active_synthetic_origin,
    log_fields,
    synthetic_origin,
)
from basecradle_router.models import Agent, Event
from basecradle_router.pipeline import Outcome, Pipeline, PipelineResult, Stage
from basecradle_router.retry import WaitingDelivery
from basecradle_router.routes import InboundRequest
from basecradle_router.routes.base import route_boot_summary, route_warm
from basecradle_router.scheduler import WakeScheduler
from basecradle_router.selftest import log_freeze_selftest, run_freeze_selftest
from basecradle_router.synthetic import MARK_HEADER

WEBHOOK_PREFIX = "/webhooks/"

# The package logger every router log line descends from — the pipeline's per-stage
# records and the routes' ignore-vs-act decision lines (#91) all log under it.
_ROOT_LOGGER = "basecradle_router"

#: uvicorn's HTTP access logger — the one we filter ``/up`` and the synthetic routes'
#: webhooks out of (see :class:`_SuppressAccessLog`). Not our package, so it is configured by
#: uvicorn and only *adjusted* here.
_ACCESS_LOGGER = "uvicorn.access"

logger = logging.getLogger("basecradle_router.server")

#: Where the NOC stamps the commit it put live on this box (world-readable
#: ``0644``, part of the on-box contract in ``deploy/README.md`` — the same file
#: ``drift-check.sh`` reads). The startup banner quotes it, so the log *itself* says
#: which bytes the running daemon is: the merged≠live gap (#54) made visible at boot.
DEPLOYED_SHA_FILE = "/etc/basecradle-router/deployed-sha"


def deployed_sha(path: str = DEPLOYED_SHA_FILE) -> str:
    """The deployed commit from the stamp file, or ``"unknown"``.

    Never raises: the daemon runs on a laptop and in tests too, where the stamp does
    not exist, and no observability nicety may be able to stop the daemon booting.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip() or "unknown"
    except OSError:
        return "unknown"


def _source_of(path: str, prefix: str) -> str:
    """The source a webhook ``path`` under ``prefix`` names — the one reading of it.

    Shared by the request path and the access-log filter, so the filter can never
    disagree with the server about which source a request was for.
    """
    return path[len(prefix) :].strip("/")


class _SuppressAccessLog(logging.Filter):
    """Drop uvicorn's access line for ``GET /up`` and for a synthetic route's ``POST``.

    **``/up``** (#170): Better Stack's uptime monitor probes it about once a minute,
    forever, so its access lines are the single largest source of volume in the journal
    and in Live Tail — pure noise that buries the lines an operator actually reads.

    **A synthetic route's webhook** (#459): every line the fleet's own instrumentation
    manufactures carries ``source=probe``, so one filter hides all of it. uvicorn's
    access line cannot carry the tag — its formatter renders a fixed shape from the
    record's arguments — and it says nothing the pipeline's own lines for the same
    request do not: every ``POST`` to a registered route is answered after
    :meth:`~basecradle_router.pipeline.Pipeline.admit` has logged a ``stage=route`` line
    naming its ``source=``, and every later stage says the rest. So it is dropped. Which
    sources those are is the registry's answer (:attr:`Route.synthetic`), never a source
    named here; the path is read to its source exactly as :class:`WebhookServer` reads
    it, so no spelling the server routes to a synthetic source escapes the filter; and
    only ``POST`` is dropped: any other method is answered ``404`` before the pipeline
    logs a word about it, so its access line is the only trace and stays.

    **A request carrying a verified synthetic mark** (#461) is the fleet's own test
    traffic, every pipeline line for it reads ``source=<synthetic> via=<route>``, and its
    access line could carry neither, so it is dropped for the same reason. uvicorn writes
    the line from inside the app's own ``send``, in the request's context, so the filter
    reads the verdict the server set there (:func:`~basecradle_router.logfmt.synthetic_origin`).

    Every *other* access line is kept. uvicorn logs access as ``('%s - "%s %s
    HTTP/%s" %d', client, method, path, ver, status)``, so the method is ``args[1]`` and
    the path ``args[2]``. If that shape ever changes the filter **keeps the record**
    rather than guessing — the fail-direction for a log filter is to log too much,
    never to silently swallow.
    """

    def __init__(
        self, synthetic_sources: frozenset[str] = frozenset(), *, prefix: str = WEBHOOK_PREFIX
    ) -> None:
        super().__init__()
        self.synthetic_sources = synthetic_sources
        self.prefix = prefix

    def filter(self, record: logging.LogRecord) -> bool:
        if active_synthetic_origin() is not None:
            return False
        args = record.args
        if not isinstance(args, tuple) or len(args) < 3 or not isinstance(args[2], str):
            return True
        path = args[2].split("?", 1)[0]
        if path == LIVENESS_PATH:
            return False
        if args[1] != "POST" or not path.startswith(self.prefix):
            return True
        return _source_of(path, self.prefix) not in self.synthetic_sources


def configure_logging(
    level: int = logging.INFO,
    *,
    stream=None,
    synthetic_sources: frozenset[str] = frozenset(),
    prefix: str = WEBHOOK_PREFIX,
) -> None:
    """Route the daemon's own loggers to stdout at ``level`` (systemd → journald).

    Without this the observability was *silent on the deployed box* (#91): uvicorn
    configures only its ``uvicorn.*`` loggers, so our ``basecradle_router.*``
    loggers inherit the root's default ``WARNING`` — which dropped every INFO
    record (the per-stage pipeline log *and* the ignore-vs-act decision lines)
    while WARNING rejections still surfaced. The very signal meant to kill
    "green-while-dead" was itself green-while-dead. Attaching a stdout handler to
    the package logger at INFO is what makes those lines actually reach the
    operator's journal.

    Also installs the access-log filter on uvicorn's access logger (``/up``, and the
    webhooks of the ``synthetic_sources`` the server names from its registry) — done
    here because this is the one function that runs inside the *live* daemon, after
    uvicorn has built its loggers, and never in a unit test.

    Called from the ASGI lifespan startup, so it configures the *running daemon*
    and never the unit tests (which drive the HTTP path, never lifespan). It is
    idempotent — a second startup re-uses the existing handler instead of stacking
    a duplicate — and leaves ``propagate`` on, so a caplog-based test still sees
    records through the root.
    """
    _suppress_access_log(synthetic_sources, prefix)
    pkg = logging.getLogger(_ROOT_LOGGER)
    pkg.setLevel(level)
    for existing in pkg.handlers:
        if getattr(existing, "_basecradle_router", False):
            existing.setLevel(level)
            return
    handler = logging.StreamHandler(sys.stdout if stream is None else stream)
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handler._basecradle_router = True  # tag our own handler so re-config is idempotent
    pkg.addHandler(handler)


def _suppress_access_log(synthetic_sources: frozenset[str], prefix: str) -> None:
    """Attach :class:`_SuppressAccessLog` to uvicorn's access logger, once.

    Tagged and re-checked so a second lifespan startup does not stack a duplicate
    filter, exactly as the stdout handler above is; a filter already attached is handed
    this startup's sources, so it always answers for the registry now serving.
    """
    access = logging.getLogger(_ACCESS_LOGGER)
    for existing in access.filters:
        if getattr(existing, "_basecradle_router", False):
            existing.synthetic_sources = synthetic_sources
            existing.prefix = prefix
            return
    log_filter = _SuppressAccessLog(synthetic_sources, prefix=prefix)
    log_filter._basecradle_router = True
    access.addFilter(log_filter)


# The fleet-uniform liveness path (constitution → Operational Baselines). Served
# from the app itself — so a green ``GET /up`` proves *uvicorn* is up (true service
# health), not merely that Caddy or the host replied. The status, body, and
# content type match Rails' ``Rails::HealthController`` output verbatim, so
# ``basecradle.com/up`` (the Rails platform) and ``ai.basecradle.com/up`` (this
# service) are indistinguishable to any checker — one path, checked the same way
# everywhere. It is the single public liveness contract: there is deliberately no
# competing ``/healthz``.
LIVENESS_PATH = "/up"
LIVENESS_BODY = b'<!DOCTYPE html><html><body style="background-color: green"></body></html>'


class WebhookServer:
    """An ASGI application wrapping a :class:`~basecradle_router.pipeline.Pipeline`."""

    def __init__(
        self,
        pipeline: Pipeline,
        *,
        prefix: str = WEBHOOK_PREFIX,
        lanes: int = DEFAULT_WAKE_LANES,
        control_path: str | None = None,
    ) -> None:
        self.pipeline = pipeline
        self.prefix = prefix
        # The operator's discard (#570), and the read of what it would take (#627), reach this
        # daemon here, root alone; ``None`` (the default, and
        # ``BASECRADLE_ROUTER_CONTROL_SOCKET=none``) opens no socket.
        self._control = (
            None
            if control_path is None
            else ControlSocket(control_path, self._discard, self._waiting)
        )
        # The wake scheduler owns the thread pool and the per-agent queues: it runs the
        # pipeline's slow half fairly, one wake in flight per agent, on `lanes` threads
        # (basecradle-router#182). `lanes` is injected from config by the app factory;
        # the default keeps a bare WebhookServer(pipeline) runnable in tests. Its queue
        # depths feed the evidence store, so an emitted wake-edge claim can report a
        # wake that is queued right now as the live edge it is.
        self._scheduler = WakeScheduler(
            pipeline.execute, lanes=lanes, on_queue_change=pipeline.evidence.record_queue_depth
        )

    async def __call__(self, scope: dict, receive, send) -> None:
        scope_type = scope["type"]
        if scope_type == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope_type != "http":  # websockets etc. are not part of this surface
            return

        # Liveness probe: a tiny, unauthenticated GET answered before the webhook
        # dispatch and entirely outside the pipeline — no body read, no signature,
        # no route/verify machinery. A health check must stay cheap and never look
        # like traffic the core has to reason about.
        if scope["method"] == "GET" and scope["path"] == LIVENESS_PATH:
            await self._send_liveness(send)
            return

        if scope["method"] != "POST" or not scope["path"].startswith(self.prefix):
            await self._send(send, 404, {"error": "not found"})
            return

        # The fleet's own test traffic says so with a mark only the fleet can make (#461).
        # Checked first, from the headers alone, for every webhook POST, because some are
        # answered from the path alone and their lines must read as what they are too, and
        # a mark that rode a request is spent whatever the answer. A mark changes what is
        # logged about the request, and keeps it off a real route's delivery sink (#464),
        # and nothing else: everything after runs exactly as it would without one.
        source = _source_of(scope["path"], self.prefix)
        headers = self._headers(scope)
        mark = InboundRequest(headers=headers, body=b"").header(MARK_HEADER)
        origin = self.pipeline.mark_origin(source, mark)
        with synthetic_origin(origin):
            await self._serve_webhook(receive, send, scope, source, headers)

    async def _serve_webhook(
        self, receive, send, scope: dict, source: str, headers: dict[str, str]
    ) -> None:
        """Admit, read, accept and answer one ``POST`` for ``source``, spawning its wake."""
        if not source or "/" in source:
            await self._send(send, 404, {"error": "no route in path"})
            return

        # Everything before this and this admission is decided from the path alone. The body is
        # the one thing an unauthenticated caller can make the daemon hold, so nothing
        # reads it until the path has named a registered route, and then no more of it
        # than that route can legitimately send (#427). The edge's own cap stays the
        # outer fence; this is the one that knows which source is asking.
        admission = self.pipeline.admit(source)
        if admission.route is None:
            await self._send(send, _status_for(admission.result), _summary(admission.result))
            return
        limit = admission.route.max_body_bytes
        declared = _declared_length(scope)
        if declared is not None and declared > limit:
            body = None  # announced over the cap: refused without reading a byte of it
        else:
            try:
                body = await self._read_body(receive, limit)
            except _ClientGone:
                # The caller left mid-body. A truncated body is not a delivery to verify:
                # hashing it would only record a signature failure that never happened,
                # and there is no one left to answer.
                return
        if body is None:
            self.pipeline.refuse_body(admission, declared=declared)
            await self._send(send, _status_for(admission.result), _summary(admission.result))
            return
        request = InboundRequest(headers=headers, body=body)

        # Fast-ack: the accept half (HMAC verify + JSON normalize + a dict lookup)
        # is microseconds, so run it inline and answer at once; hand only the
        # minutes-long wake to a background task. Keeping accept off the thread
        # pool is deliberate — if wakes saturate the pool, acks must not queue
        # behind them, or fast-ack would defeat itself under load.
        accepted = self.pipeline.accept(source, request, admission=admission)
        if accepted.pending is not None:
            # Snapshot the accept-half summary *before* spawning the wake: the wake
            # appends to this same result object, and the ack must reflect only what
            # was decided synchronously. (Today's evaluation order makes spawn-then-
            # read safe too, but reading first is robust to any future edit.)
            summary = _summary(accepted.result)
            self._spawn_wake(accepted.pending, accepted.result)
            await self._send(send, 202, summary)
        else:
            await self._send(send, _status_for(accepted.result), _summary(accepted.result))

    def _spawn_wake(self, pending: tuple[Agent, Event], result: PipelineResult) -> None:
        """Hand the slow ``execute`` half to the scheduler; it runs it off the loop.

        Returns at once — the scheduler enqueues the wake and dispatches it onto a free
        lane, one in flight per agent, so the ack (already sent) never waits and a busy
        agent's backlog never parks the pool.
        """
        agent, event = pending
        self._scheduler.submit(agent, event, result)

    def _submit_retry(self, agent: Agent, event: Event) -> None:
        """A retry whose time came, onto its agent's queue as a delivery of its own."""
        self._scheduler.submit(agent, event, PipelineResult())

    def _discard(self, agent: str, reason: str, by: str) -> dict:
        """One ``discard-wakes`` request: the pipeline's act, answered as the command prints it."""
        report = self.pipeline.discard(agent, reason=reason, by=by, queued=self._scheduler.queued)
        return {
            "agent": report.agent,
            "count": len(report.discarded),
            "queued": report.queued,
            "discarded": [_waiting_json(item) for item in report.discarded],
        }

    def _waiting(self, agent: str) -> dict:
        """One ``discard-wakes --dry-run`` request: what waits, and nothing done to it (#627)."""
        report = self.pipeline.waiting(agent, queued=self._scheduler.queued)
        return {
            "agent": report.agent,
            "count": len(report.waiting),
            "queued": report.queued,
            "waiting": [_waiting_json(item) for item in report.waiting],
        }

    async def drain(self) -> None:
        """Await all queued and in-flight wakes — called on shutdown, and by tests.

        Blocks (off the event loop) until the scheduler is idle. Idempotent: it does
        not close the pool, so a caller may drain then submit again (the tests do); the
        shutdown lifespan closes the pool after its final drain.
        """
        await asyncio.to_thread(self._scheduler.wait_idle)

    def log_startup_banner(self) -> None:
        """State, in one INFO line, what config this running router booted with (#170).

        The config a *live* router is running under was previously unknowable from its
        logs: which routes it accepts, how long it dedups, where the breaker trips,
        and — the one that matters most — *which commit it is*. All of it had to be
        inferred from the box. So the daemon now says it at boot, read from the live
        collaborators (not restated defaults), which makes the banner the natural first
        thing to read when a Live Tail looks wrong: it is either absent (the daemon did
        not start), stale (`sha=` is not the merged one — the #54 merged≠live gap), or
        it disagrees with what you expected to be configured.
        """
        breaker = self.pipeline.breaker.config
        logger.info(
            "event=startup %s",
            log_fields(
                version=__version__,
                sha=deployed_sha(),
                routes=",".join(sorted(self.pipeline.config.enabled_routes)),
                dedup_ttl=f"{self.pipeline.deduper.ttl:.0f}s",
                wake_lanes=self._scheduler.lanes,
                wake_attempts=self.pipeline.wake_attempts,
                breaker_max=breaker.max_wakes,
                breaker_stream_max=breaker.stream_max_wakes,
                breaker_window=f"{breaker.window:.0f}s",
                breaker_cooldown=f"{breaker.cooldown:.0f}s",
                # Both load-bearing and both previously invisible: a router reading a
                # different wake-lock directory than the NOC writes has a freeze that
                # silently never fires, and one whose evidence is memory-only reports
                # every proven capability as never-proven after a restart.
                wake_lock_dir=self.pipeline.wake_lock.lock_dir,
                evidence=self.pipeline.evidence.path or "(in-memory)",
            ),
        )
        self._log_route_config()

    def _log_route_config(self) -> None:
        """One line per route that has source-specific config worth stating at boot.

        The banner above is the core's own config and stays route-agnostic; a route's
        settings are the route's to describe (:func:`route_boot_summary`). Same reason
        the banner exists at all: a setting nobody can read off a running daemon is one
        nobody can tell has drifted — and for a security control like the basecradle
        route's shared signing fallback, "armed" and "retired" look identical in
        ordinary traffic.
        """
        for route in self.pipeline.registry.routes():
            summary = route_boot_summary(route)
            if summary:
                logger.info("event=route_config %s", log_fields(source=route.name) + f" {summary}")

    def run_boot_selftest(self) -> None:
        """Prove the freeze control surface is readable, at boot, and say so loudly.

        The daemon's half of the green-while-absent instrument (instance 2: the
        control that existed but could not be read). It **does not abort startup**,
        and that is deliberate: the wake-lock guard's whole fail-direction is to keep
        waking when a lock cannot be read, because wedging every wake on a
        permissions typo would be far worse than the interlock being temporarily
        disabled. A boot check that refused to start would silently invert that
        decision. Refusing to proceed is the *converge's* job — the NOC runs this
        same probe at Layer 1 and turns the converge red — so the two layers compose:
        loud here, fail-closed there.

        Never raises. The result is also recorded as the freeze claim's evidence, so
        a box that has booted has an age-of-proof even before the NOC exercises it.
        """
        try:
            result = run_freeze_selftest(
                self.pipeline.wake_lock,
                {agent.harness_key for agent in self.pipeline.config.agents.values()},
            )
            log_freeze_selftest(result)
            self.pipeline.evidence.record_freeze_selftest(result.status, result.summary())
        except Exception as exc:  # noqa: BLE001 — a self-test must never stop the daemon
            # exc_info: this branch only fires on a defect in the self-test itself, and
            # the traceback is the whole diagnosis.
            logger.error(
                "event=freeze_selftest status=error %s", log_fields(detail=exc), exc_info=True
            )

    def warm_routes(self) -> None:
        """Let each route rebuild what a restart emptied, before the first delivery (#370).

        uvicorn binds its socket only after the lifespan startup completes, so whatever a
        route warms here is in place before any delivery can arrive — the github route's
        ledger of open handoff issues, without which a merge delivered just after a deploy
        would find no issue to wake its captain on. Each route bounds and logs its own
        warm-up; :func:`route_warm` keeps any one of them from stopping the daemon.
        """
        for route in self.pipeline.registry.routes():
            route_warm(route)

    def synthetic_sources(self) -> frozenset[str]:
        """Every registered route that declares itself synthetic, by name.

        Whose webhook ``POST`` the access-log filter drops (see :class:`_SuppressAccessLog`).
        Read from the registry, so the server names no source and a synthetic route
        added later is covered on arrival.
        """
        return frozenset(route.name for route in self.pipeline.registry.routes() if route.synthetic)

    async def _lifespan(self, receive, send) -> None:
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                # Configure logging here — when the daemon actually starts serving —
                # so the running process emits its INFO observability to journald,
                # without mutating global logging state during unit tests (which
                # drive the HTTP path, never the lifespan protocol). See #91.
                configure_logging(synthetic_sources=self.synthetic_sources(), prefix=self.prefix)
                # Strictly after configure_logging, or the banner would be the one
                # line the daemon drops on the floor at the root's default WARNING.
                self.log_startup_banner()
                # Then prove the freeze surface is readable — for the same reason the
                # banner exists: state it at boot rather than discover it mid-incident.
                self.run_boot_selftest()
                # And clear the handling records that came of age, now and once a day (#609).
                self.pipeline.handling.start()
                # Last, and off the event loop (a route may read the network): until the
                # startup completes, uvicorn accepts no connection, so no delivery can
                # arrive ahead of what the routes warm.
                await asyncio.to_thread(self.warm_routes)
                # Then fire the retries a previous daemon left waiting (#527), once the
                # routes a retry's recheck reads are warm. A retry is a delivery again, so it
                # goes to the scheduler like one.
                # Each paused one polls the wake lock and comes back when it clears (#570).
                try:
                    self.pipeline.start_retries(self._submit_retry)
                except Exception as exc:  # noqa: BLE001 — no clock, no waiting wake ever runs
                    # Said in the protocol, never raised: uvicorn reads an exception here as an
                    # app with no lifespan and serves on, and every wake that waits would wait
                    # for good. Told so, it exits, and systemd starts the daemon again.
                    logger.exception("event=startup_failed")
                    await send({"type": "lifespan.startup.failed", "message": str(exc)})
                    return
                # Then open the operator's discard: what it throws away is now armed.
                if self._control is not None:
                    self._control.start()
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                # No discard and no retry into a pool that is going away; what waits stays
                # on disk, and the next daemon fires it.
                if self._control is not None:
                    # Off the loop: it waits for the socket's serving thread to finish.
                    await asyncio.to_thread(self._control.stop)
                self.pipeline.retries.stop()
                self.pipeline.handling.stop()
                # Let in-flight wakes finish before we go down, so a deploy/restart
                # never severs an agent mid-task. (Wakes are unbounded, #389, so the
                # service's stop timeout is what bounds how long this can take.) uvicorn has
                # already stopped accepting connections, so no new wake is submitted
                # between the drain and the pool teardown that follows it.
                await self.drain()
                await asyncio.to_thread(self._scheduler.shutdown)
                await send({"type": "lifespan.shutdown.complete"})
                return

    @staticmethod
    async def _read_body(receive, limit: int) -> bytes | None:
        """The whole raw body, or ``None`` the moment it exceeds ``limit`` bytes.

        Raises :class:`_ClientGone` when the client disconnects before the body is
        complete, so a partial body is never mistaken for the delivery.

        Collected whole before verifying, because the signature is over the exact bytes
        and a partial read would reject a valid request. Bounded, because this runs
        before anything about the caller is known (#427): reading stops at the first
        chunk that crosses the cap, so a chunked body that declared no length is held to
        at most ``limit`` plus one chunk, and a declared length over the cap is refused
        by the caller before this is reached at all.
        """
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.request":
                body += message.get("body", b"")
                if len(body) > limit:
                    return None
                if not message.get("more_body", False):
                    break
            elif message["type"] == "http.disconnect":
                raise _ClientGone
        return bytes(body)

    @staticmethod
    def _headers(scope: dict) -> dict[str, str]:
        # ASGI delivers header names/values as latin-1 bytes; InboundRequest does
        # the case-insensitive lookup, so we keep them as decoded strings. First
        # value wins on a duplicated name, so a trailing injected header (e.g. a
        # second X-Hub-Signature-256) can never shadow the legitimate leading one.
        headers: dict[str, str] = {}
        for key, value in scope["headers"]:
            headers.setdefault(key.decode("latin-1"), value.decode("latin-1"))
        return headers

    @staticmethod
    async def _send_liveness(send) -> None:
        # Verbatim Rails health output (status + body + content type) so the fleet's
        # liveness check is uniform across the Rails platform and this service.
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/html; charset=utf-8")],
            }
        )
        await send({"type": "http.response.body", "body": LIVENESS_BODY})

    @staticmethod
    async def _send(send, status: int, body: dict) -> None:
        payload = json.dumps(body).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": payload})


def _waiting_json(item: WaitingDelivery) -> dict:
    """One waiting delivery as ``discard-wakes`` prints it, read and discarded alike."""
    return {
        "delivery": item.event.delivery_id,
        "source": item.event.source,
        "stream": item.event.stream_key,
        "waiting": "pause" if item.paused else "retry",
        "attempt": str(item.attempt),
    }


def _status_for(result: PipelineResult) -> int:
    """Map a *non-actionable* accept terminal to an HTTP status.

    Called only when ``accept`` produced no wake to run (the actionable case is
    answered ``202`` in ``__call__``). The contract is the webhook convention: a
    request that fails verification or parsing is a client error (4xx); an event
    that is well-formed but not actionable — ignored, or a misconfiguration we
    log (no agent for the repo, no secret for the route) — is *accepted* (200),
    because returning 5xx would only invite a retry storm that cannot help.

    The one ``FAILED`` that is not accepted is a route raising on a verified delivery
    (#434): that is a router bug, so it is answered ``500``. A 400 would blame the
    sender and a 200 would say the delivery was handled — the silent drop. GitHub
    redelivers no status on its own; the BaseCradle platform retries any non-2xx, a
    400 included, so a 500 costs it nothing a 400 does not.
    """
    if not result.records:
        return 500  # never happens — accept() always records at least the route
    last = result.records[-1]
    if (last.stage, last.outcome) == (Stage.NORMALIZE, Outcome.FAILED):
        return 500  # a route bug on a verified delivery, never the sender's fault

    if last.outcome is Outcome.REJECTED:
        if last.stage is Stage.VERIFY:
            return 401  # bad or missing signature
        if last.stage is Stage.ROUTE:
            return 404  # no such webhook source
        if last.stage is Stage.BODY:
            return 413  # a body larger than the route's source can send (#427)
        return 400  # malformed payload
    return 200  # IGNORED, or an internally-logged FAILED — the event is accepted


class _ClientGone(Exception):
    """The client disconnected before its request body was complete."""


def _declared_length(scope: dict) -> int | None:
    """The request's declared ``Content-Length``, or ``None`` when it declares none.

    Read so a body the caller has *announced* is over the cap is refused before a byte of
    it is read (#427). The HTTP server has already refused a malformed or conflicting
    length (h11 answers it ``400`` before the app is called), but this does not lean on
    that: only digits are a length here (``int`` alone would also take ``+5``, `` 5 ``
    and ``1_000``), and anything else is treated as no declaration. The streaming cap
    in :meth:`WebhookServer._read_body` still binds, so a value this does not read can
    only cost a read, never widen one.
    """
    for key, value in scope["headers"]:
        if key.lower() == b"content-length":
            return int(value) if value.isdigit() else None
    return None


def _summary(result: PipelineResult) -> dict:
    """A compact, machine-readable record of the trip — the response body."""
    return {
        "outcome": result.terminal.value if result.terminal else "none",
        "stages": [[stage.value, outcome.value] for stage, outcome in result.stages],
    }
