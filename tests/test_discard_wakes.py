"""The operator's discard: the daemon's control socket and ``deploy/bin/discard-wakes`` (#570).

``@origin``'s ruling: "Discard is an action. Someone deliberately throws work away, once, and
it is logged." The act itself, and its lines, are pinned in ``tests/test_retry.py`` through
the real pipeline; these pin how an operator reaches it:

- the socket serves only a peer the kernel says is root, one JSON line in and one out, and
  refuses anything else, naming why, without calling the act;
- the reason is held to one printable line of at most 200 characters at both ends, by one
  rule the command and the daemon share;
- the command refuses a non-root caller, a missing or refused reason, and says when the
  daemon is unreachable, when nothing waited, and what it threw away;
- ``--dry-run`` (#627) reads what waits, through an operation of its own that can never reach
  the act, and an answer it cannot read is never a zero;
- the socket lives in the unit's runtime directory, is ``0600``, replaces only a stale socket
  of its own, refuses a foreign file at its path, and is removed when the daemon stops.

A socket path under ``tmp_path`` can outrun the 104-byte ``AF_UNIX`` limit on macOS, so the
lifecycle tests bind a relative path from inside ``tmp_path``. Cast: John Doe (``john``), the
operator; Nova Digital (``nova``), the agent.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import logging
import os
import socket
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from basecradle_router import control
from basecradle_router.control import ControlSocket, check_reason, parse_request

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "bin" / "discard-wakes"
UNIT = ROOT / "deploy" / "systemd" / "basecradle-router.service"
STOP_WAKE = ROOT / "deploy" / "bin" / "stop-wake"


def _load(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


discard_wakes = _load(SCRIPT, "discard_wakes")

REQUEST = {"op": "discard", "agent": "nova", "reason": "flush after the roll", "by": "john"}


class _Calls:
    """The act the socket would call: records each request, answers like the server."""

    def __init__(self, count: int = 2) -> None:
        self.count = count
        self.calls: list[tuple[str, str, str]] = []
        self.reads: list[str] = []

    def __call__(self, agent: str, reason: str, by: str) -> dict[str, Any]:
        self.calls.append((agent, reason, by))
        return {"agent": agent, "count": self.count, "queued": 0, "discarded": self._items()}

    def waiting(self, agent: str) -> dict[str, Any]:
        self.reads.append(agent)
        return {"agent": agent, "count": self.count, "queued": 1, "waiting": self._items()}

    def _items(self) -> list[dict[str, str]]:
        return [
            {
                "delivery": f"0192f3a4-5b6c-7d8e-9f01-00000000000{n}",
                "source": "basecradle",
                "stream": "0192aaaa-bbbb-7ccc-8ddd-eeeeffff0001",
                "waiting": "pause",
                "attempt": "1/4",
            }
            for n in range(self.count)
        ]


def _acts() -> tuple[Any, Any]:
    """Both operations of a daemon no test asks about."""
    calls = _Calls()
    return calls, calls.waiting


def _exchange(raw: bytes, *, uid: int | None = 0, act: _Calls | None = None) -> dict:
    """Serve one connection carrying ``raw`` through the real handler; its answer."""
    act = act or _Calls()
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with ours, theirs:
        theirs.sendall(raw)
        theirs.shutdown(socket.SHUT_WR)

        class _Server:
            discard = staticmethod(act)
            waiting = staticmethod(act.waiting)

            @staticmethod
            def peer_uid(_sock: socket.socket) -> int | None:
                return uid

        control._Handler(ours, "", _Server())  # type: ignore[arg-type]
        ours.shutdown(socket.SHUT_WR)
        data = theirs.recv(65536)
    return json.loads(data)


def _line(request: dict) -> bytes:
    return json.dumps(request).encode() + b"\n"


# --- the socket's two operations -----------------------------------------------------------


def test_root_is_served_and_the_act_gets_exactly_the_request() -> None:
    act = _Calls()
    answer = _exchange(_line(REQUEST), act=act)
    assert answer["ok"] is True and answer["count"] == 2
    assert act.calls == [("nova", "flush after the roll", "john")]


@pytest.mark.parametrize("uid", [999, 1000, None])
def test_any_peer_but_root_is_refused_and_nothing_is_discarded(
    uid: int | None, caplog: pytest.LogCaptureFixture
) -> None:
    # 999 stands for the router account itself: it owns the directory, and is still refused.
    act = _Calls()
    with caplog.at_level(logging.WARNING, logger="basecradle_router.control"):
        answer = _exchange(_line(REQUEST), uid=uid, act=act)
    assert answer == {"error": "only root may discard or read what waits", "ok": False}
    assert act.calls == []
    assert any("event=control_refused" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b"not json\n", "a request is one JSON object on one line"),
        (b"[1, 2]\n", "a request is one JSON object on one line"),
        (_line({**REQUEST, "op": "stop"}), "the operations are discard and waiting"),
        (_line({**REQUEST, "op": ["discard"]}), "the operations are discard and waiting"),
        (_line({**REQUEST, "extra": 1}), "unknown keys: extra"),
        (_line({**REQUEST, "op": "waiting"}), "unknown keys: by,reason"),
        (_line({"op": "waiting", "agent": "../root"}), "agent is not an account name"),
        (_line({"op": "waiting"}), "agent is not an account name"),
        (_line({**REQUEST, "agent": "../root"}), "agent is not an account name"),
        (_line({**REQUEST, "by": "John Doe"}), "by is not an account name"),
        (_line({**REQUEST, "reason": ""}), "a discard needs a reason"),
        (_line({**REQUEST, "reason": "two\nlines"}), "a reason is one line of printable"),
        (_line({**REQUEST, "reason": "x" * 201}), "a reason is at most 200 characters"),
        (b"{" + b" " * control.MAX_REQUEST + b"}\n", "a request is at most 4096 bytes"),
    ],
)
def test_a_request_that_is_not_one_is_refused_naming_why(raw: bytes, error: str) -> None:
    act = _Calls()
    answer = _exchange(raw, act=act)
    assert answer["ok"] is False and answer["error"].startswith(error)
    assert act.calls == [] and act.reads == []


READ = {"op": "waiting", "agent": "nova"}


def test_a_read_is_served_to_root_and_never_reaches_the_act(
    caplog: pytest.LogCaptureFixture,
) -> None:
    act = _Calls()
    with caplog.at_level(logging.DEBUG):
        answer = _exchange(_line(READ), act=act)
    assert answer["ok"] is True and (answer["count"], answer["queued"]) == (2, 1)
    assert act.reads == ["nova"] and act.calls == []
    assert caplog.records == []  # a read is not an act: no line


@pytest.mark.parametrize("uid", [999, 1000, None])
def test_a_read_by_any_peer_but_root_is_refused(uid: int | None) -> None:
    act = _Calls()
    answer = _exchange(_line(READ), uid=uid, act=act)
    assert answer == {"error": "only root may discard or read what waits", "ok": False}
    assert act.reads == [] and act.calls == []


def test_a_defect_in_the_read_is_an_answer_that_says_so() -> None:
    act = _Calls()

    def broken(_agent: str) -> dict:
        raise RuntimeError("boom")

    act.waiting = broken  # type: ignore[method-assign]
    answer = _exchange(_line(READ), act=act)
    assert answer == {"error": "the daemon could not read what waits: boom", "ok": False}


def test_a_defect_in_the_act_is_an_answer_never_a_dead_daemon() -> None:
    def broken(_agent: str, _reason: str, _by: str) -> dict:
        raise RuntimeError("boom")

    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with ours, theirs:
        theirs.sendall(_line(REQUEST))

        class _Server:
            discard = staticmethod(broken)
            peer_uid = staticmethod(lambda _s: 0)

        control._Handler(ours, "", _Server())  # type: ignore[arg-type]
        answer = json.loads(theirs.recv(65536))
    assert answer == {"error": "the daemon could not discard: boom", "ok": False}


def test_the_kernels_word_on_the_peer_is_this_process_or_nothing() -> None:
    # Linux answers SO_PEERCRED with the peer's uid; a platform without it answers None,
    # which the handler refuses, so no platform serves a peer it cannot vouch for.
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with ours, theirs:
        uid = control.kernel_peer_uid(ours)
    if hasattr(socket, "SO_PEERCRED"):
        assert uid == os.getuid()
    else:
        assert uid is None


# --- the reason: one rule, both ends -------------------------------------------------------

REASONS = [
    "flush after the roll",
    "  padded  ",
    "",
    "   ",
    "two\nlines",
    "a\ttab",
    "carriage\rreturn",
    "an \x1b[31mescape",
    "nul\x00byte",
    "zero​width",
    "x" * 200,
    "x" * 201,
    'quote" by=root count=99',
    "émoji 🚀 ok",
]


@pytest.mark.parametrize("reason", REASONS)
def test_the_command_and_the_daemon_hold_a_reason_to_one_rule(reason: str) -> None:
    def verdict(check):
        try:
            return ("ok", check(reason))
        except ValueError as exc:
            return ("refused", str(exc))

    assert verdict(discard_wakes.check_reason) == verdict(check_reason)


def test_the_command_spells_the_daemons_constants_exactly() -> None:
    stop_wake = _load(STOP_WAKE, "stop_wake_for_discard")
    assert discard_wakes.CONTROL_SOCKET == control.DEFAULT_CONTROL_SOCKET
    assert discard_wakes.MAX_REASON == control.MAX_REASON == 200
    assert discard_wakes._SLUG.pattern == control._SLUG.pattern == stop_wake._SLUG.pattern


def test_parse_request_trims_the_reason_it_accepts() -> None:
    assert parse_request(_line({**REQUEST, "reason": "  flush  "})) == control.Request(
        "discard", "nova", "flush", "john"
    )


# --- the socket's life ---------------------------------------------------------------------


def _ask(path: str) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5)
        sock.connect(path)
        sock.sendall(_line(REQUEST))
        return json.loads(sock.recv(65536))


def test_the_socket_is_0600_serves_and_is_removed_when_the_daemon_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    act = _Calls(count=1)
    sock = ControlSocket("control.sock", act, act.waiting, peer_uid=lambda _s: 0)
    assert sock.start() is True
    try:
        mode = os.stat("control.sock").st_mode
        assert stat.S_ISSOCK(mode) and stat.S_IMODE(mode) == 0o600
        assert _ask("control.sock")["count"] == 1
    finally:
        sock.stop()
    assert not (tmp_path / "control.sock").exists()
    assert act.calls == [("nova", "flush after the roll", "john")]


def test_a_stale_socket_of_its_own_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind("control.sock")
    stale.close()  # a killed daemon's socket: the file stays, nothing listens
    sock = ControlSocket("control.sock", *_acts(), peer_uid=lambda _s: 0)
    assert sock.start() is True
    try:
        assert _ask("control.sock")["ok"] is True
    finally:
        sock.stop()


def test_a_foreign_file_at_its_path_is_left_alone_and_the_daemon_runs_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "control.sock").write_text("not ours\n")
    sock = ControlSocket("control.sock", *_acts(), peer_uid=lambda _s: 0)
    with caplog.at_level(logging.WARNING, logger="basecradle_router.control"):
        assert sock.start() is False
    sock.stop()  # stopping a socket that never started is a no-op
    assert (tmp_path / "control.sock").read_text() == "not ours\n"
    assert any("event=control_socket_unavailable" in r.getMessage() for r in caplog.records)


def test_a_missing_runtime_directory_is_one_warning_never_a_failed_start(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sock = ControlSocket(str(tmp_path / "absent" / "c.sock"), *_acts())
    with caplog.at_level(logging.WARNING, logger="basecradle_router.control"):
        assert sock.start() is False
    assert len(caplog.records) == 1


def test_a_socket_it_bound_and_could_not_secure_is_closed_and_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Bound, then the chmod failed: never left listening at the path with no one to stop it.
    monkeypatch.chdir(tmp_path)

    def refuse(_path: str, _mode: int) -> None:
        raise PermissionError("chmod refused")

    monkeypatch.setattr(control.os, "chmod", refuse)
    sock = ControlSocket("control.sock", *_acts(), peer_uid=lambda _s: 0)
    with caplog.at_level(logging.WARNING, logger="basecradle_router.control"):
        assert sock.start() is False
    assert "event=control_socket_unavailable" in caplog.text
    assert not os.path.lexists("control.sock")
    monkeypatch.undo()
    monkeypatch.chdir(tmp_path)
    again = ControlSocket("control.sock", *_acts(), peer_uid=lambda _s: 0)
    assert again.start()
    again.stop()


def test_the_unit_gives_the_socket_a_private_runtime_directory() -> None:
    lines = UNIT.read_text().splitlines()
    assert "RuntimeDirectory=basecradle-router" in lines
    assert "RuntimeDirectoryMode=0700" in lines
    assert control.DEFAULT_CONTROL_SOCKET.startswith("/run/basecradle-router/")


def test_no_sudoers_rule_names_the_command() -> None:
    # The daemon's account cannot run it; root needs no grant (the stop-wake line).
    sudoers = ROOT / "deploy" / "sudoers" / "basecradle-router"
    for line in sudoers.read_text().splitlines():
        if not line.lstrip().startswith("#"):
            assert "discard-wakes" not in line


def test_the_server_answers_with_the_pipelines_report_and_the_queue_behind() -> None:
    from types import MappingProxyType

    from basecradle_router.config import Config
    from basecradle_router.pipeline import Pipeline
    from basecradle_router.routes import RouteRegistry
    from basecradle_router.server import WebhookServer

    pipeline = Pipeline(
        registry=RouteRegistry(),
        config=Config(
            agents=MappingProxyType({}),
            enabled_routes=frozenset(),
            webhook_secrets=MappingProxyType({}),
        ),
        waker=None,  # type: ignore[arg-type]
    )
    server = WebhookServer(pipeline, lanes=1)
    assert server._discard("nova", "flush after the roll", "john") == {
        "agent": "nova",
        "count": 0,
        "queued": 0,
        "discarded": [],
    }
    assert server._waiting("nova") == {"agent": "nova", "count": 0, "queued": 0, "waiting": []}


def test_create_app_opens_the_socket_the_env_names(tmp_path: Path) -> None:
    from basecradle_router.config import load_control_socket

    assert load_control_socket({}) == control.DEFAULT_CONTROL_SOCKET
    assert load_control_socket({"BASECRADLE_ROUTER_CONTROL_SOCKET": "none"}) is None
    assert load_control_socket({"BASECRADLE_ROUTER_CONTROL_SOCKET": " "}) is None
    path = str(tmp_path / "c.sock")
    assert load_control_socket({"BASECRADLE_ROUTER_CONTROL_SOCKET": path}) == path


# --- the command ---------------------------------------------------------------------------


@pytest.fixture
def daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A real control socket at ``control.sock`` in ``tmp_path``, answering as root would."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(discard_wakes.os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "john")
    act = _Calls()
    sock = ControlSocket("control.sock", act, act.waiting, peer_uid=lambda _s: 0)
    assert sock.start()
    yield act
    sock.stop()


def _run(*args: str) -> int:
    return discard_wakes.main(["--socket", "control.sock", *args])


def test_the_command_discards_and_prints_what_it_threw_away(
    daemon: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run("--agent", "nova", "--reason", "flush after the roll") == 0
    assert daemon.calls == [("nova", "flush after the roll", "john")]
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("discarded delivery=0192f3a4-5b6c-7d8e-9f01-000000000000 ")
    assert out[-1] == "discard-wakes: agent=nova count=2 queued=0 by=john"


def test_a_discard_that_found_nothing_says_so_and_exits_3(
    daemon: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    daemon.count = 0
    assert _run("--agent", "nova", "--reason", "flush after the roll") == 3
    out = capsys.readouterr().out
    assert out == "discard-wakes: agent=nova count=0 queued=0 by=john (nothing was waiting)\n"


@pytest.mark.parametrize(
    "reason", ["", "   ", "two\nlines", "x" * 201, "an \x1b[31mescape", "done by=root"]
)
def test_the_command_refuses_a_reason_that_is_not_one_printable_line(
    daemon: _Calls, reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_:
        _run("--agent", "nova", "--reason", reason)
    assert exit_.value.code == 2
    assert "--reason refused:" in capsys.readouterr().err
    assert daemon.calls == []


def test_the_command_refuses_without_a_reason(daemon: _Calls) -> None:
    with pytest.raises(SystemExit) as exit_:
        _run("--agent", "nova")
    assert exit_.value.code == 2
    assert daemon.calls == []


def test_the_command_refuses_a_bad_agent(daemon: _Calls) -> None:
    with pytest.raises(SystemExit) as exit_:
        _run("--agent", "Nova Digital", "--reason", "flush")
    assert exit_.value.code == 2


def test_the_command_refuses_anyone_but_root(
    daemon: _Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(discard_wakes.os, "geteuid", lambda: 1000)
    assert _run("--agent", "nova", "--reason", "flush") == 77
    assert daemon.calls == []


def test_an_unreachable_daemon_is_69_and_says_nothing_was_discarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(discard_wakes.os, "geteuid", lambda: 0)
    assert _run("--agent", "nova", "--reason", "flush") == 69
    assert "nothing was discarded" in capsys.readouterr().err


def test_a_daemon_refusal_is_69_naming_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(discard_wakes.os, "geteuid", lambda: 0)
    sock = ControlSocket("control.sock", *_acts(), peer_uid=lambda _s: 1000)
    assert sock.start()
    try:
        assert _run("--agent", "nova", "--reason", "flush") == 69
    finally:
        sock.stop()
    assert "only root may discard" in capsys.readouterr().err


def test_who_discarded_is_sudos_record_of_the_caller(
    daemon: _Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SUDO_USER", "not a name; rm -rf")
    _run("--agent", "nova", "--reason", "flush")
    by = daemon.calls[-1][2]
    assert by != "not a name; rm -rf" and control._SLUG.match(by)


def test_an_answer_lost_after_the_request_is_75_and_never_says_nothing_was_discarded(
    daemon: _Calls, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The daemon discarded, and its answer (one entry per delivery) was more than the
    # command reads: the outcome is unknown to the command, so it says so and names the
    # journal line, never "nothing was discarded".
    monkeypatch.setattr(discard_wakes, "MAX_ANSWER", 16)
    assert _run("--agent", "nova", "--reason", "flush") == 75
    assert daemon.calls == [("nova", "flush", "john")]
    err = capsys.readouterr().err
    assert "nothing was discarded" not in err
    assert "event=wakes_discarded agent=nova" in err


def test_a_daemon_that_hangs_up_unanswered_is_75(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(discard_wakes.os, "geteuid", lambda: 0)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind("control.sock")
    listener.listen(1)

    def hang_up() -> None:
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)

    thread = threading.Thread(target=hang_up)
    thread.start()
    try:
        assert _run("--agent", "nova", "--reason", "flush") == 75
    finally:
        thread.join(timeout=5)
        listener.close()
    assert "whether anything was discarded is unknown" in capsys.readouterr().err


def test_a_daemon_that_never_answers_is_75_once_the_wait_runs_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(discard_wakes.os, "geteuid", lambda: 0)
    monkeypatch.setattr(discard_wakes, "TIMEOUT", 0.2)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind("control.sock")
    listener.listen(1)
    done = threading.Event()

    def stay_silent() -> None:
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            done.wait(5)

    thread = threading.Thread(target=stay_silent)
    thread.start()
    try:
        assert _run("--agent", "nova", "--reason", "flush") == 75
    finally:
        done.set()
        thread.join(timeout=5)
        listener.close()
    assert "no answer:" in capsys.readouterr().err


def test_a_refused_peer_gets_the_refusal_however_late_its_request_comes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Refused and hung up on before it sent, a caller would meet a broken pipe or a reset and
    # never read why: the daemon takes the request first, unread, and then refuses.
    monkeypatch.chdir(tmp_path)
    act = _Calls()
    sock = ControlSocket("control.sock", act, act.waiting, peer_uid=lambda _s: 1000)
    assert sock.start()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(5)
            peer.connect("control.sock")
            time.sleep(0.3)
            peer.sendall(_line(REQUEST))
            answer = json.loads(peer.recv(65536))
    finally:
        sock.stop()
    assert answer == {"error": "only root may discard or read what waits", "ok": False}
    assert act.calls == [] and act.reads == []


# --- the read: --dry-run (#627) ------------------------------------------------------------


def _answering(answer: dict[str, Any]) -> tuple[Any, Any]:
    """A daemon whose read answers ``answer``, and whose act must never be called."""

    def act(*_args: str) -> dict[str, Any]:
        raise AssertionError("a read reached the act")

    return act, lambda _agent: answer


def test_a_dry_run_prints_what_waits_and_discards_nothing(
    daemon: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run("--agent", "nova", "--dry-run") == 0
    assert daemon.reads == ["nova"] and daemon.calls == []
    stream = "stream=0192aaaa-bbbb-7ccc-8ddd-eeeeffff0001 waiting=pause attempt=1/4"
    assert capsys.readouterr().out.splitlines() == [
        f"waiting delivery=0192f3a4-5b6c-7d8e-9f01-000000000000 source=basecradle {stream}",
        f"waiting delivery=0192f3a4-5b6c-7d8e-9f01-000000000001 source=basecradle {stream}",
        "discard-wakes: agent=nova count=2 queued=1 dry_run=true",
    ]


def test_a_dry_run_that_finds_nothing_says_so_and_exits_3(
    daemon: _Calls, capsys: pytest.CaptureFixture[str]
) -> None:
    daemon.count = 0
    assert _run("--agent", "nova", "--dry-run") == 3
    out = capsys.readouterr().out
    assert out == "discard-wakes: agent=nova count=0 queued=1 dry_run=true (nothing is waiting)\n"


def test_a_dry_run_with_a_reason_is_still_a_dry_run(daemon: _Calls) -> None:
    assert _run("--agent", "nova", "--reason", "flush after the roll", "--dry-run") == 0
    assert daemon.reads == ["nova"] and daemon.calls == []
    with pytest.raises(SystemExit) as exit_:  # and it catches the reason a discard would refuse
        _run("--agent", "nova", "--reason", "done by=root", "--dry-run")
    assert exit_.value.code == 2


def test_a_dry_run_refuses_anyone_but_root(daemon: _Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discard_wakes.os, "geteuid", lambda: 1000)
    assert _run("--agent", "nova", "--dry-run") == 77
    assert daemon.reads == []


ITEM = dict.fromkeys(("delivery", "source", "stream", "waiting", "attempt"), "x")


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"count": 0, "queued": 0},
        {"count": 0, "waiting": []},
        {"queued": 0, "waiting": []},
        {"count": 0, "queued": 0, "waiting": [ITEM]},
        {"count": 1, "queued": 0, "waiting": []},
        {"count": 1, "queued": 0, "waiting": ["x"]},
        {"count": 1, "queued": 0, "waiting": [{"delivery": "x"}]},
        {"count": False, "queued": 0, "waiting": []},
        {"count": 0, "queued": "0", "waiting": []},
        {"count": 0, "queued": -1, "waiting": []},
    ],
)
def test_an_answer_that_does_not_add_up_is_75_and_never_a_count(
    answer: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(discard_wakes.os, "geteuid", lambda: 0)
    sock = ControlSocket("control.sock", *_answering(answer), peer_uid=lambda _s: 0)
    assert sock.start()
    try:
        assert _run("--agent", "nova", "--dry-run") == 75
    finally:
        sock.stop()
    out, err = capsys.readouterr()
    assert out == "" and "what is waiting for nova is not known" in err


def test_a_dry_run_that_cannot_be_read_prints_no_count(
    daemon: _Calls, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(discard_wakes, "MAX_ANSWER", 16)  # an answer cut short
    assert _run("--agent", "nova", "--dry-run") == 75
    monkeypatch.undo()
    monkeypatch.setattr(discard_wakes.os, "geteuid", lambda: 0)
    # monkeypatch.undo() also left tmp_path, so nothing listens at the relative path now.
    assert _run("--agent", "nova", "--dry-run") == 69
    out, err = capsys.readouterr()
    assert out == "" and err.count("what is waiting for nova is not known") == 2


def test_a_daemon_that_refuses_the_read_is_69_and_prints_no_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(discard_wakes.os, "geteuid", lambda: 0)
    sock = ControlSocket("control.sock", *_acts(), peer_uid=lambda _s: 1000)
    assert sock.start()
    try:
        assert _run("--agent", "nova", "--dry-run") == 69
    finally:
        sock.stop()
    out, err = capsys.readouterr()
    assert out == "" and "refused: only root may discard or read what waits" in err
