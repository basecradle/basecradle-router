"""Every host's log scrub is the one approved block, byte for byte (#588).

The log forwarder is the edge where a secret is stopped on its way off a server
(`constitution.md` → Security and Responsibility, "Secrets are stopped at two edges"). @origin
approved the block's bytes, and a merge that changes a host's file is installed on that server by
the NOC's next `auto-converge` tick, so no rule is added, dropped or edited by accident: the digest
here moves in the same change, on purpose, with every host's file.

The servers move to the block one at a time. A host in `PINS` is still on the old one, and its
checksum is the only thing that holds it; moving it takes its line out.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

HOSTS = Path(__file__).resolve().parents[1] / "deploy" / "hosts"

#: The sha256 of each file still on the old block, as of `e209b79`.
PINS = {
    "red.basecradle.com": "2cb5c176e4ef69115e0e23328d76c7eefa7f11e481a0c4e56f31b0c66f057a54",
    "ubuntu-1.landfill.click": "62e9bfa7900a4a58f4562c0f36230fb7d912a948acdd2d17d249fdc2ac53fec4",
}

#: Every host whose file carries the block.
MOVED = sorted({path.parent.name for path in HOSTS.glob("*/vector.yaml")} - set(PINS))

#: The sha256 of the approved block: its 19 lines, each ending in a line feed.
BLOCK = "6ab8e37339121bd26519c89d8b8f990068fbfec32b9a14758b22c97c2b57be06"

#: The kept lines the block stands between. All that is between them is the block.
BEFORE = '      del(."_CMDLINE")\n'
AFTER = "      # PRESENTATION — "


@pytest.mark.parametrize("host", sorted(PINS))
def test_a_file_still_on_the_old_block_is_its_pinned_bytes(host: str) -> None:
    assert hashlib.sha256((HOSTS / host / "vector.yaml").read_bytes()).hexdigest() == PINS[host]


@pytest.mark.parametrize("host", MOVED)
def test_every_moved_file_carries_the_approved_block(host: str) -> None:
    text = (HOSTS / host / "vector.yaml").read_bytes().decode()
    assert text.count(BEFORE) == 1 and text.count(AFTER) == 1
    block = text[text.index(BEFORE) + len(BEFORE) : text.index(AFTER)]
    assert hashlib.sha256(block.encode()).hexdigest() == BLOCK, (
        "a host's scrub is not the approved block. Its bytes are @origin's decision: a changed or "
        "added rule is raised on an issue, then lands in every host's file with this digest."
    )
    # And nothing outside it rewrites the message before the line is joined.
    rest = text.replace(block, "")
    assert not re.search(r"^\s*msg\b.*=", rest, re.MULTILINE)
    assert rest.count(".message = ") == 1
