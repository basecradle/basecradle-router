"""The handling instructions a delivery carried, kept by item where a wake can read them (#609).

A message can carry instructions for whoever receives its delivery: how to treat that one
message, as distinct from what it says. They arrive in the signed body beside the event,
never in the message. The router carries them from the verified delivery to the wake and
**understands none of them**: no code here, or anywhere in the router, reads a key.

**By item, never by the delivery that started the wake.** A BaseCradle Harness wake answers
every unseen item on its timeline, whatever delivery woke it, and a delivery can be collapsed
into a wake that already read its item (:mod:`basecradle_router.coalesce`). Instructions that
rode with the starting delivery alone would be lost for every other item that wake answers. So
each is written to ``<dir>/<agent>/<item uuid>.json`` on receipt, before anything decides
whether the delivery wakes, waits or is collapsed, and the wake is told only its own agent's
directory
(:data:`~basecradle_router.wake.HANDLING_DIR_ENV`).

**Each agent has its own.** A delivery is signed with its recipient's own key, which proves it is
for that recipient and proves nothing about the item it names. So what it carries is kept for
that recipient's wakes alone: one agent's key can never put instructions in front of another.

**The daemon writes, every agent reads.** Each directory is ``0755`` and each record ``0644``,
owned by the daemon's account: an agent's account can read a record and can neither write one
nor remove one. Nothing in a record is secret.

**Keeping a record never costs a message.** A record that cannot be written is logged, and the
delivery goes on to its wake as one with no instructions would.

**Whatever creates, cleans up.** A record is removed :data:`MAX_AGE` after it was last written,
by a sweep at every daemon start and one a day after that.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from contextlib import suppress

from basecradle_router import statefile
from basecradle_router.logfmt import log_fields
from basecradle_router.models import Event, is_uuid

logger = logging.getLogger("basecradle_router.handling")

#: Where the records live on the box, in one directory per agent named by its OS user.
#: **Deliberately not configurable**: ``wake-runner`` is root-owned and names the same path
#: itself rather than take one from the router, so a setting here could only ever point the two
#: at different directories, silently.
HANDLING_DIR = "/var/lib/basecradle-router/handling"

#: How long a record is kept after it was last written: 28 days, in seconds. An item can wait
#: unseen for as long as its agent is held, stopped or failing, and a record gone before the
#: item is answered turns a marked message into an ordinary one with nothing to say so, so the
#: age is as long as the fleet's 30-day limit on anything left behind allows. The two days
#: under it are the sweep's: it runs once a day, so a record is gone by its 29th day.
MAX_AGE = 28 * 24 * 60 * 60.0

#: How often a running daemon sweeps, in seconds.
SWEEP_INTERVAL = 24 * 60 * 60.0

_SUFFIX = ".json"
_TEMP_PREFIX = ".handling-"


def agent_dir(path: str, agent_key: str) -> str:
    """Where ``agent_key``'s records are, under ``path``."""
    return os.path.join(path, agent_key)


class HandlingStore:
    """The records under ``path``, one file per agent and item. ``None`` keeps none, offline."""

    def __init__(
        self,
        path: str | None = None,
        *,
        max_age: float = MAX_AGE,
        sweep_interval: float = SWEEP_INTERVAL,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self._max_age = max_age
        self._sweep_interval = sweep_interval
        self._now = now
        # Held across a write and across a sweep, so a sweep can never judge a record by its
        # old age and then remove the one just written over it.
        self._lock = threading.Lock()
        self._stopped = threading.Event()

    def record(self, agent_key: str, event: Event) -> None:
        """Keep ``event``'s handling instructions, if any, for ``agent_key``; never raises.

        The instructions are written as they were delivered, and a repeat of the delivery
        writes the same bytes again.
        """
        handling = event.handling
        if handling is None or self.path is None:
            return
        about = {
            "delivery": event.delivery_id,
            "agent": agent_key,
            "source": event.source,
            "timeline": event.timeline,
            "item": handling.item,
        }
        try:
            with self._lock:
                directory = agent_dir(self.path, agent_key)
                self._ensure_dir(self.path)
                self._ensure_dir(directory)
                statefile.atomic_write(
                    os.path.join(directory, handling.item + _SUFFIX),
                    json.dumps(handling.instructions),
                    prefix=_TEMP_PREFIX,
                )
        except Exception as exc:  # noqa: BLE001 — an instruction must never cost a message
            logger.warning("event=handling_write_failed %s", log_fields(**about, error=exc))
            return
        logger.info("event=handling_recorded %s", log_fields(**about))

    def start(self) -> None:
        """Make the directory, sweep it, and keep sweeping until :meth:`stop`; never raises."""
        if self.path is None:
            return
        try:
            self._ensure_dir(self.path)
        except OSError as exc:
            logger.warning("event=handling_write_failed %s", log_fields(dir=self.path, error=exc))
        self.sweep()
        self._stopped = stopped = threading.Event()

        def keep_sweeping() -> None:
            while not stopped.wait(self._sweep_interval):
                self.sweep()

        threading.Thread(target=keep_sweeping, name="handling-sweep", daemon=True).start()

    def stop(self) -> None:
        """Sweep no more. The next daemon's start sweeps whatever came of age meanwhile."""
        self._stopped.set()

    def sweep(self) -> int:
        """Remove every record past its age; return how many. Never raises.

        Only what this store wrote is touched: a regular file named ``<uuid>.json`` in an
        agent's directory, a temp of its own that a killed write left there, and the directory
        itself once its last record has gone. Anything else is left alone.
        """
        if self.path is None:
            return 0
        oldest = self._now() - self._max_age
        removed = 0
        try:
            with self._lock:
                with os.scandir(self.path) as entries:
                    agents = [e.path for e in entries if e.is_dir(follow_symlinks=False)]
                for directory in agents:
                    statefile.remove_orphaned_temps(
                        os.path.join(directory, ""), prefix=_TEMP_PREFIX
                    )
                    expired = self._expired(directory, oldest)
                    for path in expired:
                        os.unlink(path)
                        removed += 1
                    if expired:
                        with suppress(OSError):  # it still holds something
                            os.rmdir(directory)
        except FileNotFoundError:
            pass  # no directory, so no record
        except OSError as exc:
            logger.warning("event=handling_sweep_failed %s", log_fields(dir=self.path, error=exc))
        if removed:
            logger.info("event=handling_expired %s", log_fields(dir=self.path, count=removed))
        return removed

    @staticmethod
    def _expired(directory: str, oldest: float) -> list[str]:
        with os.scandir(directory) as entries:
            return [
                entry.path
                for entry in entries
                if entry.name.endswith(_SUFFIX)
                and is_uuid(entry.name.removesuffix(_SUFFIX))
                and entry.is_file(follow_symlinks=False)
                and entry.stat(follow_symlinks=False).st_mtime <= oldest
            ]

    @staticmethod
    def _ensure_dir(path: str) -> None:
        """Make ``path``, readable by every account and writable by this one alone.

        Never the state directory above them all: that is systemd's ``StateDirectory``, and where
        it is missing there is no box to keep a record on.
        """
        with suppress(FileExistsError):
            os.mkdir(path)
            os.chmod(path, 0o755)
