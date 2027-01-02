"""The operator's one way into the running daemon: the wakes waiting for an agent, discarded
(#570) or only read (#627).

**Why a socket.** ``@origin`` ruled (2026-12-02): "Discard is an action. Someone deliberately
throws work away, once, and it is logged." The deliveries waiting for an agent, paused at a
wake lock or scheduled for a retry, live in the daemon's memory and in its state file, which
the daemon rewrites whole, so only the daemon can throw them away. ``deploy/bin/discard-wakes``,
run as root like ``stop-wake``, asks it over this Unix socket. A file the command edited would
be overwritten by the daemon's next write, and a route on the daemon's localhost port would be
reachable by every agent's session on the box.

**Root alone, by the kernel's word.** The socket sits in the unit's ``RuntimeDirectory=``
(``/run/basecradle-router``, ``0700``, owned by ``router``), and a connection is served only
when the kernel's credentials for the peer (``SO_PEERCRED``) say uid 0. The directory keeps
every agent out; the uid check keeps out the ``router`` account itself, which owns the
directory, so the account that dispatches every wake cannot also throw them away, the same
line ``stop-wake`` draws. A platform with no ``SO_PEERCRED`` serves no one.

**Two operations, one line in, one line out.** A request is one JSON object on one line, at most
:data:`MAX_REQUEST` bytes, within :data:`TIMEOUT` seconds:

- ``{"op": "discard", "agent": "<slug>", "reason": "<why>", "by": "<who>"}`` throws away what
  waits for the agent, once, logged.
- ``{"op": "waiting", "agent": "<slug>"}`` answers with what a discard would take, and changes
  and logs nothing. It is an operation of its own, never a flag on the act: a daemon too old to
  know it refuses it, and can never answer the question by discarding.

The answer is one JSON object on one line, and the connection closes. Anything else is answered
``{"ok": false, "error": ...}``, naming what was wrong, and changes nothing.

**What is logged is checked first.** The reason is an operator's free text bound for a log
line, so it is held to :func:`check_reason`: one line of printable characters, at most
:data:`MAX_REASON` of them. :func:`~basecradle_router.logfmt.log_fields` then renders it the
fleet's one way, quoting a value with a space, an ``=`` or a ``"`` and turning its ``"`` into
``'``, so it can neither break the line nor stand as a field of its own. ``by`` and the agent
are slugs (:func:`check_slug`), the same shape ``stop-wake`` holds them to.

**The instrument never breaks the daemon.** A socket that cannot be made (no runtime
directory on a laptop, a foreign file at its path) is one warning and a daemon without the
command; a request that fails is an error answer. The daemon removes its socket on shutdown,
and systemd removes the runtime directory with the unit.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import socket
import socketserver
import stat
import struct
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from basecradle_router.logfmt import log_fields

logger = logging.getLogger("basecradle_router.control")

#: Where the daemon listens: inside the unit's ``RuntimeDirectory=``.
DEFAULT_CONTROL_SOCKET = "/run/basecradle-router/control.sock"

#: The longest reason an operator may give, in characters. A sentence, never a document.
MAX_REASON = 200

#: The most a request may be, in bytes: three short strings and their keys.
MAX_REQUEST = 4096

#: Seconds a connection has to send its request.
TIMEOUT = 5.0

#: An agent's OS user, and the account behind ``sudo``: ``stop-wake``'s shape, spelled again
#: in ``deploy/bin/discard-wakes`` because it runs standalone, and pinned equal by a test.
_SLUG = re.compile(r"\A[a-z_][a-z0-9_-]{0,63}\Z")

#: Answers one discard: ``(agent, reason, by)`` → the JSON-ready answer.
Discard = Callable[[str, str, str], dict[str, Any]]
#: Answers one read of what waits: ``agent`` → the JSON-ready answer.
Waiting = Callable[[str], dict[str, Any]]
#: The peer's uid as the kernel reports it, or ``None`` when it cannot say.
PeerUid = Callable[[socket.socket], int | None]


def check_reason(reason: object) -> str:
    """``reason``, trimmed, when it is one printable line of at most :data:`MAX_REASON` characters.

    Raises :class:`ValueError` saying what is wrong with it otherwise. Printable is Python's
    :meth:`str.isprintable`: no control character (a newline, a tab, an ESC), no format or
    unassigned code point; a space is the only blank it keeps. It carries no ``=``: quoting
    already keeps it one field to a ``key=value`` reader, and without ``=`` it cannot hold a
    ``key=value`` token either, so no substring search over the daemon's lines (an alarm's
    needle) can match inside it.
    """
    if not isinstance(reason, str):
        raise ValueError("a reason is text")
    text = reason.strip()
    if not text:
        raise ValueError("a discard needs a reason")
    if len(text) > MAX_REASON:
        raise ValueError(f"a reason is at most {MAX_REASON} characters, this one is {len(text)}")
    if not text.isprintable():
        raise ValueError("a reason is one line of printable characters")
    if "=" in text:
        raise ValueError("a reason carries no '=': it is prose, never a field")
    return text


def check_slug(value: object, name: str) -> str:
    """``value`` when it is an account name; raises :class:`ValueError` naming ``name`` if not."""
    if not isinstance(value, str) or not _SLUG.match(value):
        raise ValueError(f"{name} is not an account name")
    return value


def kernel_peer_uid(sock: socket.socket) -> int | None:
    """The connecting process's uid, as the kernel vouches for it, or ``None``."""
    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:
        return None
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("3i"))
    except OSError:
        return None
    _pid, uid, _gid = struct.unpack("3i", raw)
    return uid


#: Each operation, and every key its request may carry.
_OPERATIONS = {
    "discard": frozenset({"op", "agent", "reason", "by"}),
    "waiting": frozenset({"op", "agent"}),
}


@dataclass(frozen=True, slots=True)
class Request:
    """One checked request. ``reason`` and ``by`` are a discard's, empty on a read."""

    op: str
    agent: str
    reason: str = ""
    by: str = ""


def parse_request(raw: bytes) -> Request:
    """The request on one line; raises :class:`ValueError` saying why it is not one."""
    try:
        request = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("a request is one JSON object on one line") from exc
    if not isinstance(request, dict):
        raise ValueError("a request is one JSON object on one line")
    op = request.get("op")
    if not isinstance(op, str) or op not in _OPERATIONS:
        raise ValueError("the operations are discard and waiting")
    unknown = set(request) - _OPERATIONS[op]
    if unknown:
        raise ValueError(f"unknown keys: {','.join(sorted(unknown))}")
    agent = check_slug(request.get("agent"), "agent")
    if op == "waiting":
        return Request(op, agent)
    by = check_slug(request.get("by"), "by")
    return Request(op, agent, check_reason(request.get("reason")), by)


class _Handler(socketserver.BaseRequestHandler):
    server: _Server

    def handle(self) -> None:
        sock: socket.socket = self.request
        sock.settimeout(TIMEOUT)
        uid = self.server.peer_uid(sock)
        if uid != 0:
            logger.warning("event=control_refused %s", log_fields(reason="not_root", uid=uid))
            # Taken and dropped, never parsed: hanging up on an unsent or unread request would
            # cost the caller the refusal (a broken pipe, or a reset).
            with contextlib.suppress(OSError, ValueError):
                _read_line(sock)
            self._answer({"ok": False, "error": "only root may discard or read what waits"})
            return
        try:
            request = parse_request(_read_line(sock))
        except (OSError, ValueError) as exc:
            self._answer({"ok": False, "error": str(exc)})
            return
        try:
            if request.op == "waiting":
                answer = self.server.waiting(request.agent)
            else:
                answer = self.server.discard(request.agent, request.reason, request.by)
        except Exception as exc:  # noqa: BLE001 — a defect is an answer, never a dead daemon
            logger.exception("event=control_failed %s", log_fields(agent=request.agent))
            failed = "read what waits" if request.op == "waiting" else "discard"
            self._answer({"ok": False, "error": f"the daemon could not {failed}: {exc}"})
            return
        self._answer({"ok": True, **answer})

    def _answer(self, answer: dict[str, Any]) -> None:
        # A caller that went away gets nothing; what was done is logged either way.
        with contextlib.suppress(OSError):
            self.request.sendall(json.dumps(answer, sort_keys=True).encode("utf-8") + b"\n")


def _read_line(sock: socket.socket) -> bytes:
    """One request line, at most :data:`MAX_REQUEST` bytes, or :class:`ValueError`."""
    data = b""
    while b"\n" not in data:
        chunk = sock.recv(MAX_REQUEST + 1 - len(data))
        if not chunk:
            break
        data += chunk
        if len(data) > MAX_REQUEST:
            raise ValueError(f"a request is at most {MAX_REQUEST} bytes")
    line, _, _ = data.partition(b"\n")
    return line


class _Server(socketserver.UnixStreamServer):
    def __init__(self, path: str, discard: Discard, waiting: Waiting, peer_uid: PeerUid) -> None:
        self.discard = discard
        self.waiting = waiting
        self.peer_uid = peer_uid
        super().__init__(path, _Handler)


class ControlSocket:
    """The daemon's end of ``discard-wakes``: serves one request at a time, on its own thread."""

    def __init__(
        self,
        path: str,
        discard: Discard,
        waiting: Waiting,
        *,
        peer_uid: PeerUid = kernel_peer_uid,
    ) -> None:
        self.path = path
        self._discard = discard
        self._waiting = waiting
        self._peer_uid = peer_uid
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None
        self._inode: int | None = None

    def start(self) -> bool:
        """Listen; ``False`` (with one warning) when the socket cannot be made."""
        server: _Server | None = None
        try:
            self._clear_stale()
            server = _Server(self.path, self._discard, self._waiting, self._peer_uid)
            os.chmod(self.path, 0o600)
            self._inode = os.stat(self.path).st_ino
        except (OSError, ValueError) as exc:
            if server is not None:
                # Bound, so the socket is ours: close it and remove it, never left listening.
                server.server_close()
                with contextlib.suppress(OSError):
                    os.unlink(self.path)
            logger.warning(
                "event=control_socket_unavailable %s "
                "(discard-wakes cannot reach this daemon; waiting wakes are unaffected)",
                log_fields(path=self.path, detail=exc),
            )
            return False
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever, name="control-socket", daemon=True
        )
        self._thread.start()
        logger.info("event=control_socket_listening %s", log_fields(path=self.path))
        return True

    def stop(self) -> None:
        """Stop serving and remove the socket this daemon made — never a file it did not."""
        server, self._server = self._server, None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=TIMEOUT)
        with contextlib.suppress(OSError):
            if os.lstat(self.path).st_ino == self._inode:
                os.unlink(self.path)

    def _clear_stale(self) -> None:
        """Remove a socket a killed daemon left at our path; refuse anything else there."""
        try:
            mode = os.lstat(self.path).st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(mode):
            raise ValueError(f"{self.path} exists and is not a socket; it is left alone")
        os.unlink(self.path)
