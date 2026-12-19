"""A delivery's handling instructions, carried to the wake by item (#609).

The platform sends them in the signed body, beside the event. The router keeps them in one file
per item before it decides anything about a wake, tells the wake the directory, and removes a
record once it comes of age. It reads no key of them, so the tests carry keys it has never
heard of. Cast: Nova Digital (``nova``, AI) on a fabricated timeline; every uuid is a real UUIDv7.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import stat
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType

import pytest

from basecradle_router import handling
from basecradle_router.config import Config
from basecradle_router.handling import HANDLING_DIR, MAX_AGE, SWEEP_INTERVAL, HandlingStore
from basecradle_router.models import Agent, Event, EventKind, Handling, Recipient, WakeKind
from basecradle_router.pipeline import Outcome, Pipeline, PipelineResult, Stage
from basecradle_router.retry import RetrySchedule
from basecradle_router.routes import BasecradleRoute, InboundRequest, RouteRegistry
from basecradle_router.secret import Secret
from basecradle_router.server import WebhookServer
from basecradle_router.wake import WakeResult
from basecradle_router.wakelock import WakeLockGuard

SECRET = "bc_isk_" + "0" * 32
TIMELINE = "01a161c5-fcbe-7528-a672-4053f306856c"
ITEM = "01a161c6-1bad-74a3-8dc1-ce01f48ee0c5"
DELIVERY = "01a161c5-ddcf-7e4b-95b3-9366453193b0"
LATER_ITEM = "01a161c6-2bad-74a3-8dc1-ce01f48ee0c6"
LATER_DELIVERY = "01a161c5-edcf-7e4b-95b3-9366453193b1"
INSTRUCTIONS = {"agent_auto_memory": False, "a_key_added_later": {"nested": ["é", 1]}}
NOVA = Agent(
    key="nova",
    os_user="nova",
    clone_path="/home/nova",
    wake_kind=WakeKind.HARNESS,
    recipient_uuid="01a161c5-8102-71e0-82f0-2d53fa00c27b",
    wake_bin="/home/nova/venv/bin/basecradle-harness-wake",
)
ABSENT = object()


def _request(
    instructions: object = INSTRUCTIONS,
    *,
    item: object = ITEM,
    delivery: str = DELIVERY,
    secret: str = SECRET,
    event: str = "message.created",
    occurred_at: str = "2026-01-02T00:00:00Z",
) -> InboundRequest:
    payload = {
        "event_id": delivery,
        "version": 1,
        "event": event,
        "occurred_at": occurred_at,
        "actor_uuid": "01a161c5-9102-71e0-82f0-2d53fa00c27c",
        "recipient_uuid": NOVA.recipient_uuid,
        "timeline_uuid": TIMELINE,
        "resource": {"type": "message", "uuid": item, "url": "https://example.com/messages/1"},
    }
    if instructions is not ABSENT:
        payload["handling"] = instructions
    body = json.dumps(payload).encode("utf-8")
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return InboundRequest(
        headers={
            "X-BaseCradle-Event": event,
            "X-BaseCradle-Delivery": delivery,
            "X-BaseCradle-Signature": f"sha256={digest}",
        },
        body=body,
    )


class _Waker:
    """Records each wake, and what the handling directory held as it launched."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.seen: list[tuple[str, list[str]]] = []
        self.launched = threading.Event()
        self.hold: threading.Event | None = None

    def wake(self, agent, event, attempt=None, *, quick_try) -> WakeResult:
        self.seen.append((event.delivery_id, _records(self.path)))
        self.launched.set()
        if self.hold is not None:
            assert self.hold.wait(10)
        return WakeResult(0)


def _records(path: Path) -> list[str]:
    return sorted(os.listdir(path)) if path.is_dir() else []


def _pipeline(path: Path, waker: _Waker) -> Pipeline:
    registry = RouteRegistry()
    registry.register(BasecradleRoute())
    return Pipeline(
        registry=registry,
        config=Config(
            agents=MappingProxyType({NOVA.key: NOVA}),
            recipient_index=MappingProxyType({NOVA.recipient_uuid: NOVA}),
            enabled_routes=frozenset({"basecradle"}),
            webhook_secrets=MappingProxyType({"basecradle": Secret(SECRET)}),
        ),
        waker=waker,
        handling=HandlingStore(str(path)),
        sleep=lambda _s: None,
    )


@pytest.fixture
def base(tmp_path: Path) -> Path:
    """The store's own directory."""
    return tmp_path / "handling"


@pytest.fixture
def path(base: Path) -> Path:
    """Nova's directory in it: the one her wakes are pointed at."""
    return base / "nova"


@pytest.fixture
def waker(path: Path) -> _Waker:
    return _Waker(path)


@pytest.fixture
def pipeline(base: Path, waker: _Waker) -> Pipeline:
    return _pipeline(base, waker)


def _event(item: str = ITEM, instructions: dict | None = None) -> Event:
    return Event(
        source="basecradle",
        kind=EventKind.PLATFORM_EVENT,
        recipient=Recipient(by="recipient_uuid", value=NOVA.recipient_uuid),
        wake_arg=TIMELINE,
        delivery_id=DELIVERY,
        timeline=TIMELINE,
        handling=Handling(item, INSTRUCTIONS if instructions is None else instructions),
    )


# --- kept on receipt, before any decision about a wake --------------------------------------------


def test_the_record_is_there_before_the_wake_launches(
    pipeline: Pipeline, waker: _Waker, path: Path, caplog
) -> None:
    with caplog.at_level(logging.INFO):
        result = pipeline.handle("basecradle", _request())
    assert result.terminal is Outcome.OK
    assert waker.seen == [(DELIVERY, [f"{ITEM}.json"])]
    assert json.loads((path / f"{ITEM}.json").read_text()) == INSTRUCTIONS
    lines = [r.getMessage() for r in caplog.records if "event=handling_" in r.getMessage()]
    assert lines == [
        f"event=handling_recorded delivery={DELIVERY} agent=nova source=basecradle"
        f" timeline={TIMELINE} item={ITEM}"
    ]


def test_a_delivery_that_waits_behind_a_running_wake_has_already_left_its_record(
    pipeline: Pipeline, waker: _Waker, path: Path
) -> None:
    # The second delivery is only queued: its agent is mid-wake. That running wake may answer
    # its item, so the record must be there while it still runs.
    waker.hold = threading.Event()
    server = WebhookServer(pipeline, lanes=1)

    async def _post(request: InboundRequest) -> None:
        async def receive():
            return {"type": "http.request", "body": request.body, "more_body": False}

        async def send(_message):
            return None

        headers = [(k.encode(), v.encode()) for k, v in request.headers.items()]
        path_ = "/webhooks/basecradle"
        scope = {"type": "http", "method": "POST", "path": path_, "headers": headers}
        await server(scope, receive, send)

    async def _drive() -> list[str]:
        await _post(_request(ABSENT))
        assert await asyncio.to_thread(waker.launched.wait, 10)
        later = datetime.now(timezone.utc) + timedelta(hours=1)
        await _post(
            _request(item=LATER_ITEM, delivery=LATER_DELIVERY, occurred_at=later.isoformat())
        )
        during = _records(path)
        waker.hold.set()
        await server.drain()
        return during

    try:
        during = asyncio.run(_drive())
    finally:
        waker.hold.set()
    assert during == [f"{LATER_ITEM}.json"]
    assert [delivery for delivery, _ in waker.seen] == [DELIVERY, LATER_DELIVERY]


def test_a_delivery_collapsed_into_a_wake_still_leaves_its_record(
    pipeline: Pipeline, waker: _Waker, path: Path
) -> None:
    # The first wake started after the second delivery's event happened, so it read that item.
    pipeline.handle("basecradle", _request(ABSENT))
    result = pipeline.handle("basecradle", _request(item=LATER_ITEM, delivery=LATER_DELIVERY))
    assert result.stages[-1] == (Stage.COALESCE, Outcome.IGNORED)
    assert len(waker.seen) == 1
    assert _records(path) == [f"{LATER_ITEM}.json"]


def test_a_delivery_that_pauses_at_a_wake_lock_has_left_its_record_for_the_wake_after(
    pipeline: Pipeline, waker: _Waker, path: Path, tmp_path: Path
) -> None:
    # A paused delivery is written to disk without its instructions (#570), so the record made
    # on receipt is the only copy the wake after the pause can read.
    locks = tmp_path / "locks"
    locks.mkdir()
    lock = locks / "nova.lock"
    until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    lock.write_text(json.dumps({"reason": "converge", "expires_at": until}))
    object.__setattr__(pipeline, "wake_lock", WakeLockGuard(lock_dir=str(locks)))
    fires: list = []
    back: list[tuple[Agent, Event]] = []
    retries = RetrySchedule(arm=lambda _delay, fire: fires.append(fire) or (lambda: None))
    object.__setattr__(pipeline, "retries", retries)
    pipeline.start_retries(lambda agent, event: back.append((agent, event)))

    result = pipeline.handle("basecradle", _request())
    assert result.stages[-1] == (Stage.WAKE_LOCK, Outcome.PAUSED)
    assert waker.seen == [] and _records(path) == [f"{ITEM}.json"]

    lock.unlink()
    fires[-1]()
    [(agent, event)] = back
    pipeline.execute(agent, event, PipelineResult())
    assert waker.seen == [(DELIVERY, [f"{ITEM}.json"])]


def test_a_repeat_of_the_delivery_leaves_the_same_file(pipeline: Pipeline, path: Path) -> None:
    pipeline.handle("basecradle", _request())
    first = (path / f"{ITEM}.json").read_bytes()
    pipeline.handle("basecradle", _request())
    assert _records(path) == [f"{ITEM}.json"]
    assert (path / f"{ITEM}.json").read_bytes() == first


def test_one_agents_key_cannot_put_instructions_in_front_of_another(
    base: Path, waker: _Waker
) -> None:
    # A signature proves who a delivery is for, never whose item it names: what Nova's key signs
    # is kept for Nova alone, whatever item it claims.
    pipeline = _pipeline(base, waker)
    pipeline.handling.record("orion", _event(instructions={"agent_auto_memory": True}))
    pipeline.handle("basecradle", _request())
    assert json.loads((base / "orion" / f"{ITEM}.json").read_text()) == {"agent_auto_memory": True}
    assert json.loads((base / "nova" / f"{ITEM}.json").read_text()) == INSTRUCTIONS


# --- what leaves nothing --------------------------------------------------------------------------


def test_a_delivery_with_none_leaves_nothing_and_says_nothing(
    pipeline: Pipeline, waker: _Waker, path: Path, caplog
) -> None:
    with caplog.at_level(logging.DEBUG):
        assert pipeline.handle("basecradle", _request(ABSENT)).terminal is Outcome.OK
    assert len(waker.seen) == 1
    assert not path.exists()
    assert "handling" not in caplog.text


@pytest.mark.parametrize(
    "item",
    [None, 7, "", "../../etc/cron.d/x", f"{ITEM}/../x", f"{ITEM}\n", ITEM[:-1], {"a": 1}],
)
def test_an_item_that_is_not_a_uuid_leaves_nothing_and_still_wakes(
    pipeline: Pipeline, waker: _Waker, path: Path, caplog, item: object
) -> None:
    with caplog.at_level(logging.INFO):
        assert pipeline.handle("basecradle", _request(item=item)).terminal is Outcome.OK
    assert len(waker.seen) == 1
    assert not path.exists()
    (line,) = [r for r in caplog.records if "event=handling_" in r.getMessage()]
    assert line.levelno == logging.WARNING
    assert "event=handling_refused" in line.getMessage()
    assert "reason=bad_item" in line.getMessage()
    assert "\n" not in line.getMessage()


@pytest.mark.parametrize("instructions", [None, False, "no", 0, [], [INSTRUCTIONS]])
def test_instructions_that_are_not_an_object_leave_nothing_and_still_wake(
    pipeline: Pipeline, waker: _Waker, path: Path, caplog, instructions: object
) -> None:
    with caplog.at_level(logging.INFO):
        assert pipeline.handle("basecradle", _request(instructions)).terminal is Outcome.OK
    assert len(waker.seen) == 1
    assert not path.exists()
    assert "event=handling_refused" in caplog.text
    assert "reason=not_an_object" in caplog.text


def test_a_resource_that_is_not_an_object_still_wakes(
    pipeline: Pipeline, waker: _Waker, path: Path
) -> None:
    payload = json.loads(_request().body) | {"resource": "message"}
    body = json.dumps(payload).encode()
    digest = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    headers = _request().headers | {"X-BaseCradle-Signature": f"sha256={digest}"}
    result = pipeline.handle("basecradle", InboundRequest(headers=headers, body=body))
    assert result.terminal is Outcome.OK
    assert len(waker.seen) == 1 and not path.exists()


def test_an_unverified_body_leaves_nothing(pipeline: Pipeline, waker: _Waker, path: Path) -> None:
    result = pipeline.handle("basecradle", _request(secret="bc_isk_" + "f" * 32))
    assert result.stages[-1] == (Stage.VERIFY, Outcome.REJECTED)
    assert waker.seen == [] and not path.exists()


def test_a_delivery_outside_the_actionable_set_leaves_nothing(
    pipeline: Pipeline, waker: _Waker, path: Path
) -> None:
    result = pipeline.handle("basecradle", _request(event="task.created"))
    assert result.terminal is Outcome.IGNORED
    assert waker.seen == [] and not path.exists()


def test_a_record_that_cannot_be_written_never_costs_the_message(
    tmp_path: Path, waker: _Waker, caplog
) -> None:
    pipeline = _pipeline(tmp_path / "no" / "such" / "parent", waker)
    with caplog.at_level(logging.INFO):
        assert pipeline.handle("basecradle", _request()).terminal is Outcome.OK
    assert len(waker.seen) == 1
    assert "event=handling_write_failed" in caplog.text
    assert "event=handling_recorded" not in caplog.text


def test_a_handling_is_only_ever_built_for_a_uuid_and_an_object() -> None:
    # The file name comes from nothing else, so this is what keeps it inside the directory.
    with pytest.raises(ValueError, match="uuid"):
        Handling("../x", {})
    with pytest.raises(ValueError, match="object"):
        Handling(ITEM, [])  # type: ignore[arg-type]


# --- who can read it, and when it goes ------------------------------------------------------------


def test_every_account_reads_and_only_the_daemon_writes(base: Path, path: Path) -> None:
    previous = os.umask(0o077)  # the modes are the store's own, whatever umask it runs under
    try:
        HandlingStore(str(base)).record("nova", _event())
    finally:
        os.umask(previous)
    assert stat.S_IMODE(base.stat().st_mode) == 0o755
    assert stat.S_IMODE(path.stat().st_mode) == 0o755
    assert stat.S_IMODE((path / f"{ITEM}.json").stat().st_mode) == 0o644


def _age(file: Path, seconds: float) -> None:
    then = file.stat().st_mtime - seconds
    os.utime(file, (then, then))


def test_an_old_record_is_removed_and_nothing_else_is(base: Path, path: Path, caplog) -> None:
    store = HandlingStore(str(base))
    store.record("nova", _event())
    store.record("nova", _event(LATER_ITEM))
    _age(path / f"{ITEM}.json", MAX_AGE + 60)
    _age(path / f"{LATER_ITEM}.json", MAX_AGE - 60)
    # A foreign file beside them, older still, is never this store's to remove; nor is a link.
    for name in ("notes.json", f"{ITEM}.txt"):
        (path / name).write_text("{}")
        _age(path / name, MAX_AGE * 2)
    link = path / "01a161c6-3bad-74a3-8dc1-ce01f48ee0c7.json"
    link.symlink_to(path / "notes.json")
    orphan = path / ".handling-x1.tmp"
    orphan.write_text("{")
    with caplog.at_level(logging.INFO):
        assert store.sweep() == 1
    assert _records(path) == sorted([f"{LATER_ITEM}.json", "notes.json", f"{ITEM}.txt", link.name])
    assert "event=handling_expired" in caplog.text and "count=1" in caplog.text


def test_writing_a_record_again_starts_its_age_again(base: Path, path: Path) -> None:
    store = HandlingStore(str(base))
    store.record("nova", _event())
    _age(path / f"{ITEM}.json", MAX_AGE + 60)
    store.record("nova", _event())
    assert store.sweep() == 0


def test_a_record_is_gone_within_the_fleets_thirty_days() -> None:
    assert MAX_AGE + SWEEP_INTERVAL < 30 * 24 * 60 * 60


def test_the_daemon_sweeps_at_start_and_again_while_it_runs(base: Path, path: Path) -> None:
    store = HandlingStore(str(base), sweep_interval=0.01)
    store.record("nova", _event())
    _age(path / f"{ITEM}.json", MAX_AGE + 60)
    store.start()
    try:
        assert _records(path) == []
        store.record("nova", _event(LATER_ITEM))
        _age(path / f"{LATER_ITEM}.json", MAX_AGE + 60)
        deadline = threading.Event()
        for _ in range(500):
            if not _records(path):
                break
            deadline.wait(0.01)
        assert _records(path) == []
    finally:
        store.stop()


def test_an_agents_directory_goes_with_its_last_record(base: Path, path: Path) -> None:
    store = HandlingStore(str(base))
    store.record("nova", _event())
    store.record("orion", _event())
    _age(path / f"{ITEM}.json", MAX_AGE + 60)
    assert store.sweep() == 1
    assert _records(base) == ["orion"]
    store.record("nova", _event())
    assert _records(path) == [f"{ITEM}.json"]


def test_the_servers_lifespan_starts_and_stops_the_sweep(
    pipeline: Pipeline, base: Path, monkeypatch
) -> None:
    monkeypatch.setattr("basecradle_router.server.configure_logging", lambda **_kw: None)
    messages = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
    seen: list[bool] = []

    async def receive():
        seen.append(pipeline.handling._stopped.is_set())
        return messages.pop(0)

    async def send(_message):
        return None

    asyncio.run(WebhookServer(pipeline)({"type": "lifespan"}, receive, send))
    assert base.is_dir()
    assert seen == [False, False]
    assert pipeline.handling._stopped.is_set()


# --- the wiring -----------------------------------------------------------------------------------


def test_the_daemon_keeps_its_records_where_the_wake_runner_points_the_wake(
    tmp_path: Path, base: Path, path: Path, monkeypatch
) -> None:
    from basecradle_router.app import create_app

    # Two files name the path, on either side of sudo, and neither can be configured.
    runner = (Path(__file__).resolve().parents[1] / "deploy/bin/wake-runner").read_text()
    assert re.findall(r"^HANDLING_DIR=(.*)$", runner, re.M) == [HANDLING_DIR]
    assert HANDLING_DIR.startswith("/var/lib/basecradle-router/")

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
    monkeypatch.setattr("basecradle_router.app.HANDLING_DIR", str(base))
    server = create_app(
        {
            "BASECRADLE_ROUTER_AGENTS": str(registry),
            "BASECRADLE_ROUTER_ENABLED_ROUTES": "basecradle",
            "BASECRADLE_ROUTER_BASECRADLE_WEBHOOK_SECRET": SECRET,
            "BASECRADLE_ROUTER_EVIDENCE_FILE": "none",
            "BASECRADLE_ROUTER_RETRY_FILE": "none",
        },
        waker=_Waker(path),
    )
    server.pipeline.accept("basecradle", _request())
    assert _records(path) == [f"{ITEM}.json"]


def test_a_retry_on_disk_does_not_repeat_the_instructions(tmp_path: Path) -> None:
    # They are already kept by item, and the retry's wake reads them there.
    from basecradle_router.retry import RetrySchedule
    from basecradle_router.wake import WakeAttempt

    file = tmp_path / "wake-retries.json"
    RetrySchedule(str(file)).schedule(NOVA, _event(), WakeAttempt(1, 4))
    assert "handling" not in file.read_text()


def test_the_store_reads_no_key_of_the_instructions(base: Path, path: Path) -> None:
    for instructions in ({}, {"agent_auto_memory": "nonsense"}, {"x": None}):
        HandlingStore(str(base)).record("nova", _event(instructions=instructions))
        assert json.loads((path / f"{ITEM}.json").read_text()) == instructions
    source = Path(handling.__file__).parent
    assert not [p for p in source.rglob("*.py") if "agent_auto_memory" in p.read_text()]
