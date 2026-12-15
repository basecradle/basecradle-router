"""Every host's edge one is the one approved block, byte for byte (#588).

The log forwarder is the edge where a secret is stopped on its way off a server
(`constitution.md` → Security and Responsibility, "Secrets are stopped at two edges"). @origin
approved the block's bytes, and a merge that changes a host's file is installed on that server by
the NOC's next `auto-converge` tick, so no rule is added, dropped or edited by accident: the digest
here moves in the same change, on purpose, with every host's file.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

HOSTS = Path(__file__).resolve().parents[1] / "deploy" / "hosts"

#: The sha256 of the approved block: its 19 lines, each ending in a line feed.
BLOCK = "6ab8e37339121bd26519c89d8b8f990068fbfec32b9a14758b22c97c2b57be06"

#: The kept lines the block stands between. All that is between them is the block.
BEFORE = '      del(."_CMDLINE")\n'
AFTER = "      # PRESENTATION — "


@pytest.mark.parametrize("host", sorted(path.name for path in HOSTS.iterdir() if path.is_dir()))
def test_every_hosts_file_carries_the_approved_block(host: str) -> None:
    text = (HOSTS / host / "vector.yaml").read_bytes().decode()
    assert text.count(BEFORE) == 1 and text.count(AFTER) == 1
    block = text[text.index(BEFORE) + len(BEFORE) : text.index(AFTER)]
    assert hashlib.sha256(block.encode()).hexdigest() == BLOCK, (
        "a host's edge one is not the approved block. Its bytes are @origin's decision: a changed "
        "or added rule is raised on an issue, then lands in every host's file with this digest."
    )
    # And nothing outside it rewrites the message before the line is joined.
    rest = text.replace(block, "")
    assert not re.search(r"^\s*msg\b.*=", rest, re.MULTILINE)
    assert rest.count(".message = ") == 1
